"""Background download worker.

One global thread processes the queue a single item at a time, so downloads
never fight over ffmpeg or the captcha browser. With parallel downloads
enabled, episodes of that item are fetched two at a time.
"""

import json
import os
import threading
import time
from concurrent.futures import FIRST_COMPLETED, ThreadPoolExecutor, wait

from ..logger import get_logger
from ..providers import normalize_url, resolve_provider
from . import db, paths, webhook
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
    finished = 0
    while True:
        item = None
        status = None
        try:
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
        kwargs["format"] = extra.get("_format") or mangafire_format()

    # MegaKino episodes build their own series context internally
    if series is not None and provider.name != "MegaKino":
        kwargs["series"] = series
    if "selected_pages" in extra:
        kwargs["selected_pages"] = extra["selected_pages"]
    if selected_path:
        kwargs["selected_path"] = selected_path
    # AutoSync fills the copy it found, not a folder the template renders anew
    if item.get("series_folder"):
        kwargs["series_folder"] = item["series_folder"]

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


# What _download_entry returns for an episode a force cancel stopped part way
STOPPED = "stopped"


def _download_entry(queue_id, progress, entry, item, selected_path):
    """Download one queued episode.

    Returns (url, outcome): outcome is None once the episode is on disk,
    STOPPED after a force cancel, or else the failure record to show.
    """
    from ..playwright import captcha

    url, extra = _episode_request(entry)
    provider = None
    try:
        db.update_queue_progress(queue_id, progress, url)
        provider, episode = _build_episode(url, extra, item, selected_path)
        # Tells the captcha module to stream its browser into this queue item
        captcha._local.queue_id = queue_id
        try:
            episode.download()
        finally:
            captcha._local.queue_id = None
    except Exception as exc:
        captcha._local.queue_id = None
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


def _process(item):
    """Download every episode of a queue item. Returns its final status."""
    queue_id = item["id"]
    entries = json.loads(item["episodes"])
    selected_path = paths.target_path(item["language"], item.get("custom_path_id"))
    if _parallel_episodes() > 1 and len(entries) > 1:
        return _process_parallel(item, entries, selected_path)
    errors = _ItemErrors(item)

    for index, entry in enumerate(entries):
        errors.record(*_download_entry(queue_id, index, entry, item, selected_path))

        cancelled, forced = db.cancel_flags(queue_id)
        if cancelled:
            # a forced stop killed this episode part way, it does not count
            return _finish_cancelled(
                item, index if forced else index + 1, forced, errors
            )

    return _finish(item, errors)


def _process_parallel(item, entries, selected_path):
    """Download the item's episodes a few at a time."""
    queue_id = item["id"]
    workers = _parallel_episodes()
    pending = iter(entries)
    running = set()
    errors = _ItemErrors(item)
    done = 0
    cancelled = forced = False
    with ThreadPoolExecutor(workers, thread_name_prefix="aniworld-episode") as pool:
        while True:
            while not cancelled and len(running) < workers:
                entry = next(pending, None)
                if entry is None:
                    break
                running.add(
                    pool.submit(
                        _download_entry, queue_id, done, entry, item, selected_path
                    )
                )
            if not running:
                break
            finished, running = wait(running, return_when=FIRST_COMPLETED)
            for future in finished:
                errors.record(*future.result())
            cancelled, forced = db.cancel_flags(queue_id)
            # a forced stop killed these episodes part way, they do not count
            if not forced:
                done += len(finished)

    if cancelled:
        return _finish_cancelled(item, done, forced, errors)
    return _finish(item, errors)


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
    everything_done = not forced and done >= total and not errors.failed_urls
    status = "completed" if everything_done else "cancelled"
    db.set_queue_status(queue_id, status)
    if everything_done and item.get("source") == "discord":
        _notify_discord(item)
    return status


def _finish(item, errors):
    queue_id = item["id"]
    total = len(json.loads(item["episodes"]))
    db.update_queue_progress(queue_id, total, "")
    errors.drop_stale()
    failed = len(errors.failed_urls)
    # Some failed episodes still leave the rest on disk. The item stays
    # "completed" and its error list is what marks it as partly failed.
    status = "failed" if failed and failed == total else "completed"
    db.set_queue_status(queue_id, status)
    if status == "completed" and failed:
        logger.warning(
            "Queue item %s finished, %s of %s episodes failed",
            queue_id,
            failed,
            total,
        )

    if status == "completed" and item.get("source") == "discord":
        _notify_discord(item, failed=failed)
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
