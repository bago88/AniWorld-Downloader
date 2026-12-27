"""Background download worker.

One global thread processes the queue a single item at a time, so downloads
never fight over ffmpeg or the captcha browser. With parallel downloads
enabled, it keeps a few episodes downloading at once, taken from the oldest
running item first and from the next queued items when that one runs dry.
"""

import json
import os
import threading
import time
from concurrent.futures import FIRST_COMPLETED, ThreadPoolExecutor, wait

from ..logger import get_logger
from ..models.common.common import progress_for_queue_item
from ..models.common.download_control import download_pause
from ..providers import normalize_url, resolve_provider
from . import db, eta, jellyfin, library, movie_fallback, paths, storage, webhook
from .media import mangafire_format

logger = get_logger(__name__)

_started = False
_start_lock = threading.Lock()

# How long to wait before looking at the queue again when it is empty.
IDLE_SECONDS = 3
PAUSE_POLL_SECONDS = 1

# Hosters throttle each stream, not the connection, so a few episodes at once
# multiply the throughput until the line itself is full.
PARALLEL_EPISODES = 2
MAX_PARALLEL_EPISODES = 6


def parallel_episode_count():
    """How many episodes run at once while parallel downloads are on."""
    try:
        count = int(os.getenv("ANIWORLD_PARALLEL_EPISODES", PARALLEL_EPISODES))
    except ValueError:
        return PARALLEL_EPISODES
    return min(max(count, 2), MAX_PARALLEL_EPISODES)


def _parallel_episodes():
    if os.getenv("ANIWORLD_PARALLEL_DOWNLOADS") != "1":
        return 1
    return parallel_episode_count()


def ensure_started():
    """Start the worker thread once per process."""
    global _started
    with _start_lock:
        if _started:
            return
        _started = True
    db.reset_stale_running()
    threading.Thread(target=_run, name="aniworld-queue", daemon=True).start()


def _claim_next():
    """Take the next queued item and mark it running, or None if busy/empty."""
    if db.get_running():
        return None
    item = db.get_next_queued()
    if not item:
        return None
    try:
        db.set_queue_status(item["id"], "running")
    except Exception:
        logger.exception("Could not mark queue item %s as running", item["id"])
        return None
    return item


def _run():
    finished = 0
    while True:
        if _parallel_episodes() > 1:
            finished = _after_item(None, finished + _run_in_parallel())
            time.sleep(IDLE_SECONDS)
            continue
        item = None
        status = None
        try:
            if download_pause.is_paused():
                time.sleep(IDLE_SECONDS)
                continue
            item = _claim_next()
            if not item:
                finished = _after_item(None, finished)
                time.sleep(IDLE_SECONDS)
                continue
            status = _process(item)
        except Exception:
            logger.exception("Queue worker error")
            if item:
                try:
                    db.set_queue_status(item["id"], "failed")
                except Exception:
                    pass
            time.sleep(IDLE_SECONDS)
        finished = _after_item(status, finished)


def _after_item(status, finished):
    """Call the webhook once the queue runs dry, if anything finished on the way.

    `finished` counts the items that completed since the queue was last empty.
    A queue that only held failed or cancelled items has nothing new on disk,
    so it does not call the webhook. Returns the new count. Never raises, the
    worker thread must survive anything that goes wrong here.
    """
    if status == "completed":
        finished += 1
    if not finished:
        return 0
    try:
        if db.get_next_queued() or db.get_running():
            return finished
    except Exception:
        logger.exception("Could not check whether the queue is empty")
        return finished
    webhook.queue_finished(finished)
    return 0


def _eta_enabled():
    # settings_store imports this module for the parallel episode limits
    from .settings_store import queue_eta_enabled

    return queue_eta_enabled()


def _eta_item_started(item):
    if _eta_enabled():
        eta.item_started(item, _parallel_episodes())


def _eta_item_finished(item, log=True):
    eta.item_finished(item["id"], log=log and _eta_enabled())


def _episode_request(entry):
    """Normalise a queued entry into (url, extra episode kwargs)."""
    if not isinstance(entry, dict):
        return str(entry), {}

    url = (entry.get("url") or "").strip()
    extra = {}
    if entry.get("selected_pages") is not None:
        extra["selected_pages"] = entry["selected_pages"]
    if entry.get("series_url"):
        extra["_series_url"] = entry["series_url"]
    extra["_format"] = entry.get("mangafire_format", mangafire_format())
    return url, extra


# How each site derives the series and season page from an episode URL,
# the same way its episode class does when it is left to load them itself.
_CONTEXT_URLS = {
    "AniWorld": lambda url: (url.rsplit("/", 2)[0], url.rsplit("/", 1)[0]),
    "SerienStream": lambda url: (
        url.rsplit("/staffel-", 1)[0],
        url.rsplit("/episode-", 1)[0],
    ),
}


_shared_lock = threading.Lock()


def _one_per_url(shared, cls, url, **kwargs):
    """One lazily loaded page object per URL for the whole queue item.

    Parallel episodes of one item ask at the same time, so they must not each
    get their own copy.
    """
    key = (cls, url)
    with _shared_lock:
        if key not in shared:
            shared[key] = cls(url=url, **kwargs)
        return shared[key]


def _series_context(provider, url, shared):
    """Series and season every episode of one queue item reuses.

    Without this, each episode fetched the series page again and could land in
    a different folder if the site changed the year or IMDb id mid batch.
    """
    split = _CONTEXT_URLS.get(provider.name)
    if split is None:
        return {}
    series_url, season_url = split(url)
    try:
        series = _one_per_url(shared, provider.series_cls, series_url)
        season = _one_per_url(shared, provider.season_cls, season_url, series=series)
    except ValueError:
        return {}
    return {"series": series, "season": season}


def _build_episode(url, extra, item, selected_path, shared=None):
    shared = {} if shared is None else shared
    url = normalize_url(url)
    provider = resolve_provider(url)
    kwargs = {
        "url": url,
        "selected_language": item["language"],
        "selected_provider": item["provider"],
        **_series_context(provider, url, shared),
    }

    if provider.name == "MangaFire":
        series_url = extra.get("_series_url") or url.rstrip("/").rsplit("/", 2)[0]
        try:
            kwargs["series"] = _one_per_url(
                shared, provider.series_cls, normalize_url(series_url)
            )
        except Exception:
            pass
        kwargs["format"] = extra.get("_format") or mangafire_format()

    if "selected_pages" in extra:
        kwargs["selected_pages"] = extra["selected_pages"]
    if selected_path:
        kwargs["selected_path"] = selected_path
    # AutoSync fills the copy it found, not a folder the template renders anew
    if item.get("series_folder"):
        kwargs["series_folder"] = item["series_folder"]

    return provider, provider.episode_cls(**kwargs)


# Where `shared` collects the folders an item's episodes were written to
WRITTEN_FOLDERS = "written_folders"


def _remember_folder(shared, episode):
    """Note the series or movie folder a finished episode lies in, for Jellyfin."""
    if shared is None or not jellyfin.enabled():
        return
    try:
        folder = getattr(episode, "_base_folder", None)
    except Exception as exc:
        logger.info("Could not tell which folder %s went to: %s", episode, exc)
        return
    if folder:
        with _shared_lock:
            shared.setdefault(WRITTEN_FOLDERS, set()).add(str(folder))


def _tell_jellyfin(status, shared):
    """Let Jellyfin rescan the folders a completed item wrote to."""
    if status == "completed":
        jellyfin.folders_finished(shared.get(WRITTEN_FOLDERS, ()))


def _captcha_hint(provider, error):
    """Kinox guards downloads with a captcha every visitor gets.

    Attach the title page so the UI can offer a "solve it, then retry" button.
    """
    try:
        from ..models.kinox.series import KINOX_CAPTCHA_MARKER, kinox_captcha_page_url

        if provider and provider.name == "Kinox" and KINOX_CAPTCHA_MARKER in str(error):
            return kinox_captcha_page_url
    except Exception:
        pass
    return None


def _disk_full_error(item):
    """Why the item's disk is too full to start on, or None when it is fine.

    Only checked with the storage card switched on, which is what makes the
    user aware of the disks in the first place.
    """
    # settings_store imports this module for the parallel episode limits
    from .settings_store import library_storage_enabled

    if not library_storage_enabled():
        return None
    target = paths.base_for(item.get("custom_path_id"))
    free = storage.free_bytes(target)
    if free is None or free >= storage.MIN_FREE_TO_START:
        return None
    return (
        f"Not enough free space on {target}: {free / 1024**2:.0f} MB left, "
        f"at least {storage.MIN_FREE_TO_START / 1024**3:.0f} GB needed to start"
    )


def _refused_for_disk_space(item):
    """Fail an item that would fill its disk; returns whether it was refused."""
    disk_full = _disk_full_error(item)
    if not disk_full:
        return False
    logger.error("Queue item %s not started: %s", item["id"], disk_full)
    db.update_queue_errors(item["id"], [{"url": "", "error": disk_full}])
    db.set_queue_status(item["id"], "failed")
    return True


# What _download_entry returns for an episode a force cancel stopped part way
STOPPED = "stopped"


def _download_entry(queue_id, progress, entry, item, selected_path, shared=None):
    """Download one queued episode.

    `shared` holds the series and season objects of the queue item, so its
    episodes load those pages once. Returns (url, outcome): outcome is None
    once the episode is on disk, STOPPED after a force cancel, or else the
    failure record to show.
    """
    from ..playwright import captcha
    from . import quality

    url, extra = _episode_request(entry)
    provider = None
    held = None
    try:
        db.update_queue_progress(queue_id, progress, url)
        # Before the episode is built: it would find the old file and skip
        held = quality.hold_for(entry, item)
        provider, episode = _build_episode(url, extra, item, selected_path, shared)
        # Tells the captcha module to stream its browser into this queue item
        captcha._local.queue_id = queue_id
        started = time.monotonic()
        try:
            with progress_for_queue_item(queue_id) as run:
                episode.download()
        finally:
            captcha._local.queue_id = None
        if run.transferred and _eta_enabled():
            eta.record_episode(item["provider"], time.monotonic() - started)
        if held:
            held.finish(_episode_file(episode))
        _remember_folder(shared, episode)
    except Exception as exc:
        captcha._local.queue_id = None
        if held:
            _put_back(held)
        # A force cancel kills the download on purpose. Whatever it raised
        # on the way down is the cancel, not a failure worth showing.
        if db.cancel_flags(queue_id)[1]:
            logger.info("Download of %s stopped by force cancel", url)
            return url, STOPPED
        logger.error("Download failed for %s: %s", url, exc)
        failure = {"url": url, "error": str(exc)}
        page_url = _captcha_hint(provider, exc)
        if page_url:
            failure["captcha_url"] = page_url(url)
        return url, failure
    return url, None


def _episode_file(episode):
    """Where the episode's file is now, None when that cannot be told."""
    try:
        return episode._episode_path
    except Exception:
        return None


def _put_back(held):
    try:
        held.restore()
    except OSError as exc:
        logger.error("Could not put back %s: %s", held.held, exc)


def _stored_errors(item):
    """The item's error list, with old plain string entries turned into dicts."""
    try:
        entries = json.loads(item.get("errors") or "[]")
    except (TypeError, ValueError):
        return []
    if not isinstance(entries, list):
        return []
    return [
        entry if isinstance(entry, dict) else {"error": str(entry)} for entry in entries
    ]


def _forget_errors_of(errors, url):
    """Drop the errors recorded for one episode. Returns whether any were."""
    kept = [entry for entry in errors if entry.get("url") != url]
    removed = len(kept) != len(errors)
    errors[:] = kept
    return removed


class _ItemErrors:
    """A queue item's error list, kept in step with its episodes' outcomes.

    Errors from an earlier run stay until their episode is reached again, so a
    retry that gets cancelled early still shows what is left to fix.
    """

    def __init__(self, item):
        self.queue_id = item["id"]
        self.entries = _stored_errors(item)
        self.failed_urls = []

    def record(self, url, outcome):
        if outcome == STOPPED:
            return
        changed = _forget_errors_of(self.entries, url)
        if outcome:
            self.entries.append(outcome)
            self.failed_urls.append(url)
            changed = True
        if changed:
            db.update_queue_errors(self.queue_id, self.entries)

    def drop_stale(self):
        """Every episode had its turn, so anything not failing this run is stale."""
        current = [e for e in self.entries if e.get("url") in self.failed_urls]
        if current != self.entries:
            self.entries = current
            db.update_queue_errors(self.queue_id, current)


def _cancelled_while_paused(queue_id):
    """Hold the next episode back while downloads are paused."""
    while download_pause.is_paused():
        if db.cancel_flags(queue_id)[0]:
            return True
        time.sleep(PAUSE_POLL_SECONDS)
    return False


def _process(item):
    """Download every episode of a queue item. Returns its final status."""
    shared = {}
    status = _download_item(item, shared)
    _tell_jellyfin(status, shared)
    return status


def _download_item(item, shared):
    queue_id = item["id"]
    entries = json.loads(item["episodes"])
    selected_path = paths.target_path(item["language"], item.get("custom_path_id"))
    errors = _ItemErrors(item)

    if _refused_for_disk_space(item):
        return "failed"
    _eta_item_started(item)

    for index, entry in enumerate(entries):
        if _cancelled_while_paused(queue_id):
            _, forced = db.cancel_flags(queue_id)
            return _finish_cancelled(item, index, forced, errors)
        errors.record(
            *_download_entry(queue_id, index, entry, item, selected_path, shared)
        )

        cancelled, forced = db.cancel_flags(queue_id)
        if cancelled:
            # a forced stop killed this episode part way, it does not count
            return _finish_cancelled(
                item, index if forced else index + 1, forced, errors
            )

    return _finish(item, errors)


def _output_key(entry):
    """Two downloads of the same episode URL would write the same file."""
    url, _ = _episode_request(entry)
    try:
        url = normalize_url(url)
    except Exception:
        pass
    return url.rstrip("/").lower()


class _Job:
    """A running queue item whose episodes share the parallel slots."""

    def __init__(self, item):
        self.item = item
        self.id = item["id"]
        self.entries = json.loads(item["episodes"])
        self.selected_path = paths.target_path(
            item["language"], item.get("custom_path_id")
        )
        # Series and season objects its episodes share, see _series_context
        self.shared = {}
        self.started = 0
        self.running = 0
        self.done = 0
        self.errors = _ItemErrors(item)
        self.cancelled = self.forced = False
        _eta_item_started(item)

    def has_waiting(self):
        return not self.cancelled and self.started < len(self.entries)

    def next_entry(self):
        return self.entries[self.started]

    def is_finished(self):
        return self.running == 0 and not self.has_waiting()

    def refresh_cancel(self):
        self.cancelled, self.forced = db.cancel_flags(self.id)

    def finish(self):
        """Store the final status and return it."""
        if self.cancelled:
            status = _finish_cancelled(self.item, self.done, self.forced, self.errors)
        else:
            status = _finish(self.item, self.errors)
        _tell_jellyfin(status, self.shared)
        return status


class _EpisodeScheduler:
    """Keeps up to the parallel limit of episodes downloading at once.

    Free slots go to the oldest running job first. Only once every running job
    has started all its episodes is the next queued item claimed, so a queue of
    single episode items still fills every slot.
    """

    def __init__(self, pool):
        self.pool = pool
        self.jobs = []
        self.downloads = {}
        self.busy_outputs = set()
        self.completed = 0

    def run(self):
        """Download until nothing is running and nothing is queued."""
        while True:
            self._fill_slots()
            self._finish_done_jobs()
            if not self.downloads:
                if not (self.jobs and download_pause.is_paused()):
                    return
                time.sleep(PAUSE_POLL_SECONDS)
                continue
            finished, _ = wait(
                self.downloads, timeout=IDLE_SECONDS, return_when=FIRST_COMPLETED
            )
            for future in finished:
                self._collect(future)
            self._finish_done_jobs()

    def fail_unfinished(self):
        """After a worker error, let started episodes end, then fail their jobs."""
        wait(self.downloads)
        for job in self.jobs:
            try:
                db.set_queue_status(job.id, "failed")
            except Exception:
                logger.exception("Could not mark queue item %s as failed", job.id)
        self.jobs = []

    def _fill_slots(self):
        if download_pause.is_paused():
            for job in self.jobs:
                job.refresh_cancel()
            return
        while True:
            # Read every round, so switching parallel downloads off claims
            # nothing new even while this loop is filling slots
            limit = _parallel_episodes()
            if len(self.downloads) >= limit:
                break
            job = self._next_startable_job()
            if job:
                self._start(job)
            elif limit == 1 or not self._claim_next_job():
                break

    def _next_startable_job(self):
        for job in self.jobs:
            if not job.has_waiting():
                continue
            job.refresh_cancel()
            if job.has_waiting() and not self._is_busy(job.next_entry()):
                return job
        return None

    def _is_busy(self, entry):
        return _output_key(entry) in self.busy_outputs

    def _claim_next_job(self):
        # A job held back by a busy output file still waits its turn. Claiming
        # past it would mark every queued item running.
        if any(job.has_waiting() for job in self.jobs):
            return False
        item = db.get_next_queued()
        if not item:
            return False
        db.set_queue_status(item["id"], "running")
        if _refused_for_disk_space(item):
            return True
        try:
            self.jobs.append(_Job(item))
        except Exception:
            logger.exception("Could not start queue item %s", item["id"])
            db.set_queue_status(item["id"], "failed")
        return True

    def _start(self, job):
        entry = job.next_entry()
        future = self.pool.submit(
            _download_entry,
            job.id,
            job.done,
            entry,
            job.item,
            job.selected_path,
            job.shared,
        )
        output = _output_key(entry)
        job.started += 1
        job.running += 1
        self.busy_outputs.add(output)
        self.downloads[future] = (job, output)

    def _collect(self, future):
        job, output = self.downloads.pop(future)
        self.busy_outputs.discard(output)
        job.running -= 1
        job.errors.record(*future.result())
        job.refresh_cancel()
        # a forced stop killed this episode part way, it does not count
        if not job.forced:
            job.done += 1

    def _finish_done_jobs(self):
        for job in [job for job in self.jobs if job.is_finished()]:
            if job.finish() == "completed":
                self.completed += 1
            self.jobs.remove(job)


def _run_in_parallel():
    """Download until the queue is empty; returns the items that completed."""
    with ThreadPoolExecutor(
        MAX_PARALLEL_EPISODES, thread_name_prefix="aniworld-episode"
    ) as pool:
        scheduler = _EpisodeScheduler(pool)
        try:
            scheduler.run()
        except Exception:
            logger.exception("Queue worker error")
            scheduler.fail_unfinished()
    return scheduler.completed


def _mark_library_changed(item):
    """Let the library look again at the location the item downloaded into."""
    try:
        library.mark_changed(paths.base_for(item.get("custom_path_id")), "a download")
    except Exception:
        logger.exception("Could not mark the library as changed")


def _finish_cancelled(item, done, forced, errors):
    queue_id = item["id"]
    _mark_library_changed(item)
    _eta_item_finished(item, log=False)
    logger.info(
        "Download %s for queue item %s",
        "force cancelled" if forced else "cancelled",
        queue_id,
    )
    db.update_queue_progress(queue_id, done, "")
    # asking to stop after the last episode still leaves everything on disk
    total = len(json.loads(item["episodes"]))
    everything_done = not forced and done >= total and not errors.failed_urls
    status = "completed" if everything_done else "cancelled"
    db.set_queue_status(queue_id, status)
    if everything_done and item.get("source") == "discord":
        _notify_discord(item)
    return status


def _finish(item, errors):
    queue_id = item["id"]
    _mark_library_changed(item)
    total = len(json.loads(item["episodes"]))
    db.update_queue_progress(queue_id, total, "")
    errors.drop_stale()
    failed = len(errors.failed_urls)
    # Some failed episodes still leave the rest on disk. The item stays
    # "completed" and its error list is what marks it as partly failed.
    status = "failed" if failed and failed == total else "completed"
    db.set_queue_status(queue_id, status)
    _eta_item_finished(item)
    if status == "completed" and failed:
        logger.warning(
            "Queue item %s finished, %s of %s episodes failed",
            queue_id,
            failed,
            total,
        )

    if status == "completed" and item.get("source") == "discord":
        _notify_discord(item, failed=failed)
    if status == "failed":
        movie_fallback.after_failure(item)
    return status


def _notify_discord(item, failed=0):
    try:
        from .discord_bot import notify_completed

        total = int(item.get("total_episodes") or 1)
        notify_completed(
            item.get("title") or "Unknown",
            "movie" if total <= 1 else "series",
            item.get("language") or "",
            item.get("discord_user_id"),
            failed=failed,
            total=total,
        )
    except Exception as exc:
        logger.info("Discord completion notice skipped: %s", exc)
