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
from ..providers import normalize_url, resolve_provider
from . import db, paths
from .media import mangafire_format

logger = get_logger(__name__)

_started = False
_start_lock = threading.Lock()

# How long to wait before looking at the queue again when it is empty.
IDLE_SECONDS = 3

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
    while True:
        if _parallel_episodes() > 1:
            _run_in_parallel()
            time.sleep(IDLE_SECONDS)
            continue
        item = None
        try:
            item = _claim_next()
            if not item:
                time.sleep(IDLE_SECONDS)
                continue
            _process(item)
        except Exception:
            logger.exception("Queue worker error")
            if item:
                try:
                    db.set_queue_status(item["id"], "failed")
                except Exception:
                    pass
            time.sleep(IDLE_SECONDS)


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


def _build_episode(url, extra, item, selected_path):
    url = normalize_url(url)
    provider = resolve_provider(url)
    kwargs = {
        "url": url,
        "selected_language": item["language"],
        "selected_provider": item["provider"],
    }

    series = None
    if provider.name == "MangaFire":
        series_url = extra.get("_series_url") or url.rstrip("/").rsplit("/", 2)[0]
        series_url = normalize_url(series_url)
        try:
            series = provider.series_cls(url=series_url)
        except Exception:
            series = None
        kwargs["format"] = extra["_format"]

    # MegaKino episodes build their own series context internally
    if series is not None and provider.name != "MegaKino":
        kwargs["series"] = series
    if "selected_pages" in extra:
        kwargs["selected_pages"] = extra["selected_pages"]
    if selected_path:
        kwargs["selected_path"] = selected_path

    return provider, provider.episode_cls(**kwargs)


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


def _download_entry(queue_id, progress, entry, item, selected_path):
    """Download one queued episode; return its failure record or None."""
    from ..playwright import captcha

    url, extra = _episode_request(entry)
    provider = None
    try:
        db.update_queue_progress(queue_id, progress, url)
        provider, episode = _build_episode(url, extra, item, selected_path)
        # Tells the captcha module to stream its browser into this queue item
        captcha._local.queue_id = queue_id
        try:
            with progress_for_queue_item(queue_id):
                episode.download()
        finally:
            captcha._local.queue_id = None
    except Exception as exc:
        captcha._local.queue_id = None
        # A force cancel kills the download on purpose. Whatever it raised
        # on the way down is the cancel, not a failure worth showing.
        if db.cancel_flags(queue_id)[1]:
            logger.info("Download of %s stopped by force cancel", url)
            return None
        logger.error("Download failed for %s: %s", url, exc)
        failure = {"url": url, "error": str(exc)}
        page_url = _captcha_hint(provider, exc)
        if page_url:
            failure["captcha_url"] = page_url(url)
        return failure
    return None


def _process(item):
    queue_id = item["id"]
    entries = json.loads(item["episodes"])
    selected_path = paths.target_path(item["language"], item.get("custom_path_id"))
    errors = []

    for index, entry in enumerate(entries):
        failure = _download_entry(queue_id, index, entry, item, selected_path)
        if failure:
            errors.append(failure)
            db.update_queue_errors(queue_id, errors)

        cancelled, forced = db.cancel_flags(queue_id)
        if cancelled:
            # a forced stop killed this episode part way, it does not count
            _finish_cancelled(item, index if forced else index + 1, forced, errors)
            return

    _finish(item, errors)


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
        self.started = 0
        self.running = 0
        self.done = 0
        self.errors = []
        self.cancelled = self.forced = False

    def has_waiting(self):
        return not self.cancelled and self.started < len(self.entries)

    def next_entry(self):
        return self.entries[self.started]

    def is_finished(self):
        return self.running == 0 and not self.has_waiting()

    def refresh_cancel(self):
        self.cancelled, self.forced = db.cancel_flags(self.id)

    def finish(self):
        if self.cancelled:
            _finish_cancelled(self.item, self.done, self.forced, self.errors)
        else:
            _finish(self.item, self.errors)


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

    def run(self):
        """Download until nothing is running and nothing is queued."""
        while True:
            self._fill_slots()
            self._finish_done_jobs()
            if not self.downloads:
                return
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
        limit = _parallel_episodes()
        while len(self.downloads) < limit:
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
        try:
            self.jobs.append(_Job(item))
        except Exception:
            logger.exception("Could not start queue item %s", item["id"])
            db.set_queue_status(item["id"], "failed")
        return True

    def _start(self, job):
        entry = job.next_entry()
        future = self.pool.submit(
            _download_entry, job.id, job.done, entry, job.item, job.selected_path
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
        failure = future.result()
        if failure:
            job.errors.append(failure)
            db.update_queue_errors(job.id, job.errors)
        job.refresh_cancel()
        # a forced stop killed this episode part way, it does not count
        if not job.forced:
            job.done += 1

    def _finish_done_jobs(self):
        for job in [job for job in self.jobs if job.is_finished()]:
            job.finish()
            self.jobs.remove(job)


def _run_in_parallel():
    with ThreadPoolExecutor(
        MAX_PARALLEL_EPISODES, thread_name_prefix="aniworld-episode"
    ) as pool:
        scheduler = _EpisodeScheduler(pool)
        try:
            scheduler.run()
        except Exception:
            logger.exception("Queue worker error")
            scheduler.fail_unfinished()


def _finish_cancelled(item, done, forced, errors):
    queue_id = item["id"]
    logger.info(
        "Download %s for queue item %s",
        "force cancelled" if forced else "cancelled",
        queue_id,
    )
    db.update_queue_progress(queue_id, done, "")
    # asking to stop after the last episode still leaves everything on disk
    total = len(json.loads(item["episodes"]))
    everything_done = not forced and done >= total and not errors
    db.set_queue_status(queue_id, "completed" if everything_done else "cancelled")
    if everything_done and item.get("source") == "discord":
        _notify_discord(item)


def _finish(item, errors):
    queue_id = item["id"]
    total = len(json.loads(item["episodes"]))
    db.update_queue_progress(queue_id, total, "")
    status = "failed" if errors and len(errors) == total else "completed"
    db.set_queue_status(queue_id, status)

    if status == "completed" and item.get("source") == "discord":
        _notify_discord(item)


def _notify_discord(item):
    try:
        from .discord_bot import notify_completed

        media_type = "movie" if int(item.get("total_episodes") or 1) <= 1 else "series"
        notify_completed(
            item.get("title") or "Unknown",
            media_type,
            item.get("language") or "",
            item.get("discord_user_id"),
        )
    except Exception as exc:
        logger.info("Discord completion notice skipped: %s", exc)
