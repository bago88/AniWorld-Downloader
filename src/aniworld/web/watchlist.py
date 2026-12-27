"""Series put on the watchlist before their first episode is out.

Each entry names a series on AniWorld or S.to and the language to download
it in. Every few hours, and on demand, each entry's series page is read
again. Once episodes are out in that language they are all queued into the
location that holds most series of that site, and the entry leaves the list:
from then on the series has a folder, and Auto-Sync keeps it up to date like
any other.

Reading the series page itself rather than the new-episodes list means a
first episode is not missed while the app was off for a few days.
"""

import threading
import time

from ..logger import get_logger
from . import db, missing, recommendations
from .settings_store import english_sub_disabled, watchlist_enabled

logger = get_logger(__name__)

CHECK_EVERY = 48 * 3600
FIRST_CHECK_DELAY = 120

STATUS_WAITING = "waiting"
STATUS_OTHER_LANGUAGE = "other_language"
STATUS_ERROR = "error"


class WatchlistError(ValueError):
    def __init__(self, message, status=400):
        super().__init__(message)
        self.status = status


def entries():
    return db.watchlist_entries()


def watched_urls():
    return {entry["series_url"] for entry in db.watchlist_entries()}


def add(url, language, title=""):
    try:
        series_url = recommendations.series_url_of(url)
        recommendations.target_for(series_url)
    except recommendations.RecommendationError as exc:
        raise WatchlistError(str(exc), exc.status) from exc
    if not isinstance(language, str) or not language:
        raise WatchlistError("A language is required.")
    if language == "English Sub" and english_sub_disabled():
        raise WatchlistError("English Sub downloads are disabled", 403)
    if not title:
        meta = db.recommendation_metas().get(series_url)
        title = (meta and meta["data"] and meta["data"]["title"]) or ""
    db.add_watchlist_entry(series_url, str(title)[:200], language)
    logger.info("Watchlist: added %s in %s", title or series_url, language)
    return series_url


def remove(url):
    db.remove_watchlist_entry(str(url or "").strip())


# ---------------------------------------------------------------------------
# Checking
# ---------------------------------------------------------------------------
def _languages_out(result):
    found = set()
    for season in result["seasons"]:
        if season["are_movies"]:
            continue
        for episode in season["episodes"]:
            if episode["released"]:
                found.update(episode["languages"] or ())
    return sorted(found)


def check_entry(entry):
    """Queue the series if it is out in its language. Returns the new status."""
    url, language = entry["series_url"], entry["language"]
    site = recommendations.site_for(url)
    pace = missing._pacers[site.provider].wait if site else missing._no_pause
    try:
        result = missing.fetch_series(url, pace)
    except Exception as exc:
        logger.warning("Watchlist: %s could not be read: %s", url, exc)
        db.update_watchlist_entry(url, STATUS_ERROR, str(exc)[:200])
        return STATUS_ERROR

    title = result["title"] or entry["title"]
    episodes = recommendations.released_episodes(result, language)
    if not episodes:
        out_in = _languages_out(result)
        if out_in:
            db.update_watchlist_entry(url, STATUS_OTHER_LANGUAGE, ", ".join(out_in))
            return STATUS_OTHER_LANGUAGE
        db.update_watchlist_entry(url, STATUS_WAITING, "")
        return STATUS_WAITING

    try:
        _site, path_id = recommendations.target_for(url)
        if not db.is_copy_queued_or_running(url, language, path_id):
            recommendations.add_series_to_queue(
                title, url, episodes, language, path_id, None, "watchlist"
            )
    except recommendations.RecommendationError as exc:
        # Already in the library or the queue: nothing left to wait for
        logger.info("Watchlist: %s leaves the list: %s", title, exc)
    db.remove_watchlist_entry(url)
    logger.info("Watchlist: %s is out, %d episodes queued", title, len(episodes))
    return "queued"


_check_lock = threading.Lock()


def check_all():
    """Check every entry once. Returns {status: count}; skips if a check runs."""
    if not _check_lock.acquire(blocking=False):
        return None
    try:
        counts = {}
        for entry in db.watchlist_entries():
            status = check_entry(entry)
            counts[status] = counts.get(status, 0) + 1
        return counts
    finally:
        _check_lock.release()


def request_check():
    start_check_thread()


def start_check_thread():
    threading.Thread(target=check_all, name="aniworld-watchlist", daemon=True).start()


# ---------------------------------------------------------------------------
# Background schedule
# ---------------------------------------------------------------------------
_started = False
_start_lock = threading.Lock()


def _loop():
    time.sleep(FIRST_CHECK_DELAY)
    while True:
        try:
            if watchlist_enabled():
                check_all()
        except Exception:
            logger.exception("Watchlist: check failed")
        time.sleep(CHECK_EVERY)


def ensure_started():
    """Start the background schedule once per process."""
    global _started
    with _start_lock:
        if _started:
            return
        _started = True
    threading.Thread(
        target=_loop, name="aniworld-watchlist-schedule", daemon=True
    ).start()
