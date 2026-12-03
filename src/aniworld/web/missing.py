"""Library series with released episodes that are not on disk yet.

Which series a folder holds comes from the queue history (the folder a
download went into, or a queued title matching the folder name) or from a
link set by hand on the missing page.

Checking a series reads its series page and every season page on AniWorld or
S.to. Those pages are slow and the sites guard against bots, so checks run in
one background thread, one series at a time with a pause in between, and the
result is kept per folder. What is on disk is compared again whenever the
folder or one of its season folders changes, which also covers a finished
download; the site itself is only asked again after CHECK_MAX_AGE.

Downloads keep running while a scan does. The scan only reads a few small
pages per series, but it shares the sites' rate limits with the episode pages
a download resolves, so it waits longer between series while one runs.
"""

import os
import re
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass
from pathlib import Path

from ..logger import get_logger
from ..providers import normalize_url, resolve_provider
from . import db, library, media, paths
from .settings_store import default_language, english_sub_disabled

logger = get_logger(__name__)

SITE_PROVIDERS = ("AniWorld", "SerienStream")
CHECK_MAX_AGE = 6 * 3600
ERROR_RETRY_AFTER = 30 * 60
SEASON_PAGE_READERS = 2
PAUSE_BETWEEN_SERIES = 2
PAUSE_WHILE_DOWNLOADING = 10

SEASON_PART = re.compile(r"/(?:staffel-\d+|filme)(?:/.*)?$")
LANGUAGE_BY_FOLDER = {folder: label for label, folder in paths.LANG_FOLDERS.items()}


class MissingError(ValueError):
    def __init__(self, message, status=400):
        super().__init__(message)
        self.status = status


@dataclass(frozen=True)
class SeriesCopy:
    """One series folder in one library location."""

    folder: Path
    custom_path_id: int | None
    lang_folder: str | None
    location: str

    @property
    def name(self):
        return self.folder.name

    @property
    def key(self):
        return f"{self.custom_path_id or 0}|{self.lang_folder or ''}|{self.name}"


# ---------------------------------------------------------------------------
# Library folders and the series they hold
# ---------------------------------------------------------------------------
def library_copies():
    """Every series folder of every library location, from the library cache."""
    copies = []
    for location in library.list_locations()["locations"]:
        if not location["exists"]:
            continue
        path_id, lang_folder = location["custom_path_id"], location["lang_folder"]
        name = location["label"] + (f" / {lang_folder}" if lang_folder else "")
        for title in library.list_titles_with_meta(path_id, lang_folder):
            if "series" in title["categories"]:
                copies.append(
                    SeriesCopy(
                        Path(location["path"]) / title["folder"],
                        path_id,
                        lang_folder,
                        name,
                    )
                )
    return copies


def site_series_url(url):
    """The AniWorld or S.to series page of a URL, or None for any other site."""
    try:
        url = normalize_url(str(url or "").strip())
        if resolve_provider(url).name not in SITE_PROVIDERS:
            return None
    except ValueError:
        return None
    return SEASON_PART.sub("", url).rstrip("/")


def _history_match(copy, history):
    for row in history:
        if not site_series_url(row["series_url"]):
            continue
        if row["series_folder"]:
            if Path(row["series_folder"]).name == copy.name:
                return row
            continue
        same_root = (row["custom_path_id"] or None) == copy.custom_path_id
        if same_root and media.folder_matches_title(copy.name, row["title"]):
            return row
    return None


def linked_series(copies):
    """{key: (series URL, language of the last download)} for the copies we can tell."""
    links = db.missing_links()
    history = db.series_download_history()
    found = {}
    for copy in copies:
        if copy.key in links:
            found[copy.key] = (links[copy.key], None)
            continue
        row = _history_match(copy, history)
        if row:
            found[copy.key] = (site_series_url(row["series_url"]), row["language"])
    return found


# ---------------------------------------------------------------------------
# Asking the site
# ---------------------------------------------------------------------------
def _listed_languages(season, episode):
    """The season page's language flags for an episode, None when it has none."""
    flags = getattr(season, "episode_languages", None) or {}
    if not flags:
        return None
    languages = flags.get(episode.url)
    if languages is None:
        number = getattr(episode, "season_episode_number", None)
        languages = flags.get(episode.episode_number if number is None else number)
    return None if languages is None else sorted(languages)


def _load_season_pages(seasons):
    with ThreadPoolExecutor(SEASON_PAGE_READERS) as pool:
        list(pool.map(lambda season: season.episodes, seasons))


def fetch_series(url):
    """Title and every episode of a series as the site lists them."""
    series = resolve_provider(url).series_cls(url=url)
    seasons = series.seasons
    if not seasons:
        raise RuntimeError("The series page lists no seasons.")
    _load_season_pages(seasons)
    return {
        "title": series.title,
        "seasons": [
            {
                "number": season.season_number,
                "are_movies": bool(getattr(season, "are_movies", False)),
                "episodes": [
                    {
                        "url": episode.url,
                        "numbers": sorted(
                            {
                                episode.season_episode_number,
                                episode.listed_episode_number,
                            }
                        ),
                        "released": not media.unreleased(season, episode),
                        "languages": _listed_languages(season, episode),
                    }
                    for episode in season.episodes
                ],
            }
            for season in seasons
        ],
    }


def probe_language(copy):
    """The language the files of a folder are in, read from the first file."""
    from .autosync import _preferred, detect_languages

    found = detect_languages(copy.folder, copy.lang_folder)
    return _preferred(found) if found else None


# ---------------------------------------------------------------------------
# Comparing with the disk
# ---------------------------------------------------------------------------
_disk_cache = {}
_disk_lock = threading.Lock()


def _folder_signature(folder):
    """Changes when the folder or one of its season folders gets a file."""
    try:
        with os.scandir(folder) as entries:
            stamps = [
                (entry.name, entry.stat().st_mtime_ns)
                for entry in entries
                if entry.is_dir()
            ]
        return os.stat(folder).st_mtime_ns, tuple(sorted(stamps))
    except OSError:
        return None


def episodes_on_disk(copy):
    """(season, episode) numbers in this folder, read again only when it changed."""
    signature = _folder_signature(copy.folder)
    with _disk_lock:
        cached = _disk_cache.get(copy.key)
    if cached and signature is not None and cached[0] == signature:
        return cached[1]
    have = set(media.episode_files_in_folder(copy.folder))
    with _disk_lock:
        _disk_cache[copy.key] = (signature, have)
    return have


def missing_seasons(result, have, ignored_seasons=()):
    """Released episodes without a file, per season, leaving out ignored seasons."""
    seasons = []
    for season in result["seasons"]:
        number = season["number"]
        if number in ignored_seasons:
            continue
        episodes = [
            episode
            for episode in season["episodes"]
            if episode["released"]
            and not any((number, n) in have for n in episode["numbers"])
        ]
        if episodes:
            seasons.append({**season, "episodes": episodes})
    return seasons


def _out_in(episode, language):
    return episode["languages"] is None or language in episode["languages"]


def language_counts(seasons):
    """How many of the missing episodes are out in each language."""
    episodes = [episode for season in seasons for episode in season["episodes"]]
    labels = {label for episode in episodes for label in (episode["languages"] or ())}
    if english_sub_disabled():
        labels.discard("English Sub")
    order = {label: index for index, label in enumerate(media.BADGE_ORDER)}
    return {
        label: sum(1 for episode in episodes if _out_in(episode, label))
        for label in sorted(labels, key=lambda label: (order.get(label, 99), label))
    }


# ---------------------------------------------------------------------------
# What the page shows
# ---------------------------------------------------------------------------
def _ignored_by_folder():
    ignored = {}
    for row in db.missing_ignores():
        ignored.setdefault(row["folder"], set()).add(row["season"])
    return ignored


def _is_stale(check, url, now):
    if check is None or check["series_url"] != url:
        return True
    max_age = ERROR_RETRY_AFTER if check["error"] else CHECK_MAX_AGE
    return now - check["checked_at"] >= max_age


def _series_entry(copy, url, check, ignored, queued_urls):
    entry = {
        "key": copy.key,
        "folder": copy.name,
        "location": copy.location,
        "series_url": url,
        "checked_at": check["checked_at"],
        "error": check["error"],
        "queued": url in queued_urls,
    }
    if check["error"]:
        return entry
    result = check["result"]
    seasons = missing_seasons(result, episodes_on_disk(copy), ignored)
    languages = language_counts(seasons)
    language = result.get("language") or default_language()
    entry.update(
        title=result["title"],
        language=language,
        languages={language: languages.get(language, 0), **languages},
        missing=sum(len(season["episodes"]) for season in seasons),
        seasons=[
            {
                "number": season["number"],
                "are_movies": season["are_movies"],
                "missing": len(season["episodes"]),
            }
            for season in seasons
        ],
    )
    return entry


def overview():
    copies = library_copies()
    links = linked_series(copies)
    checks = db.missing_checks()
    ignored = _ignored_by_folder()
    queued_urls = db.active_series_urls()
    now = time.time()

    series, unlinked, unchecked = [], [], 0
    for copy in copies:
        if copy.key not in links:
            unlinked.append(
                {"key": copy.key, "folder": copy.name, "location": copy.location}
            )
            continue
        url = links[copy.key][0]
        check = checks.get(copy.key)
        if check is None or check["series_url"] != url:
            unchecked += 1
            continue
        entry = _series_entry(
            copy, url, check, ignored.get(copy.name, set()), queued_urls
        )
        entry["stale"] = _is_stale(check, url, now)
        if entry["error"] or entry["missing"]:
            series.append(entry)

    series.sort(key=lambda entry: (entry.get("title") or entry["folder"]).lower())
    return {
        "series": series,
        "unlinked": unlinked,
        "ignored": db.missing_ignores(),
        "counts": {
            "folders": len(copies),
            "linked": len(links),
            "unchecked": unchecked,
        },
        "scan": scan_status(),
    }


def _find_copy(key):
    for copy in library_copies():
        if copy.key == key:
            return copy
    raise MissingError("This series folder is no longer in the library.", 404)


# ---------------------------------------------------------------------------
# Queueing
# ---------------------------------------------------------------------------
def _default_provider():
    from .autosync import _default_provider

    return _default_provider()


def queue_missing(key, language, username=None):
    """Queue the missing episodes of one series that are out in `language`."""
    copy = _find_copy(key)
    link = linked_series([copy]).get(key)
    check = db.missing_checks().get(key)
    if link is None or check is None or check["series_url"] != link[0]:
        raise MissingError("This series has not been checked yet.")
    if check["error"]:
        raise MissingError("The last check of this series failed.")
    if language == "English Sub" and english_sub_disabled():
        raise MissingError("English Sub downloads are disabled", 403)

    url = link[0]
    ignored = _ignored_by_folder().get(copy.name, set())
    seasons = missing_seasons(check["result"], episodes_on_disk(copy), ignored)
    episodes = [
        episode["url"]
        for season in seasons
        for episode in season["episodes"]
        if _out_in(episode, language)
    ]
    if not episodes:
        raise MissingError(f"No missing episode is out in {language}.")
    if db.is_copy_queued_or_running(url, language, copy.custom_path_id):
        raise MissingError("This series is already in the queue.", 409)

    # With language folders the existing folder only fits its own language
    keep_folder = not copy.lang_folder or (
        paths.lang_folder_for(language) == copy.lang_folder
    )
    title = check["result"]["title"]
    queue_id = db.add_to_queue(
        title=title,
        series_url=url,
        episodes=episodes,
        language=language,
        provider=_default_provider(),
        username=username,
        custom_path_id=copy.custom_path_id,
        source="missing",
        series_folder=str(copy.folder) if keep_folder else None,
        reject_duplicate=True,
    )
    if queue_id is None:
        raise MissingError("This series is already in the queue.", 409)
    logger.info(
        "Queued %d missing episodes of %s from missing page", len(episodes), title
    )

    from . import worker

    worker.ensure_started()
    return {"queue_id": queue_id, "episodes": len(episodes)}


# ---------------------------------------------------------------------------
# Links and ignores
# ---------------------------------------------------------------------------
def set_link(key, url):
    copy = _find_copy(key)
    series_url = site_series_url(url)
    if not series_url:
        raise MissingError("Only AniWorld and S.to series links can be used.")
    db.set_missing_link(copy.key, series_url)
    request_scan(keys={copy.key}, stale_only=False)
    return series_url


def ignore_season(folder, season, reason=""):
    db.add_missing_ignore(folder, int(season), reason.strip()[:200])


def unignore_season(folder, season):
    db.remove_missing_ignore(folder, int(season))


# ---------------------------------------------------------------------------
# Background scan
# ---------------------------------------------------------------------------
class _Scan:
    def __init__(self):
        self.lock = threading.Lock()
        self.pending = []
        self.running = False
        self.done = 0
        self.total = 0
        self.current = None
        self.started = None
        self.with_missing = 0
        self.finished_at = None


_scan = _Scan()


def scan_status():
    with _scan.lock:
        return {
            "running": _scan.running,
            "done": _scan.done,
            "total": _scan.total,
            "current": _scan.current,
            "finished_at": _scan.finished_at,
        }


def request_scan(keys=None, stale_only=True):
    """Queue series for a check: stale ones, all of them, or the given keys."""
    copies = library_copies()
    links = linked_series(copies)
    checks = db.missing_checks()
    now = time.time()
    wanted = []
    for copy in copies:
        if copy.key not in links or (keys is not None and copy.key not in keys):
            continue
        url, language = links[copy.key]
        if stale_only and not _is_stale(checks.get(copy.key), url, now):
            continue
        wanted.append((copy, url, language))

    with _scan.lock:
        queued = {job[0].key for job in _scan.pending}
        added = [job for job in wanted if job[0].key not in queued]
        _scan.pending.extend(added)
        start = not _scan.running and bool(_scan.pending)
        if start:
            _scan.running = True
            _scan.done = 0
            _scan.total = len(_scan.pending)
            _scan.with_missing = 0
            _scan.started = time.monotonic()
        else:
            _scan.total += len(added)
    if start:
        start_scan_thread()
    return scan_status()


def start_scan_thread():
    threading.Thread(target=run_scan, name="aniworld-missing-scan", daemon=True).start()


def run_scan():
    while True:
        with _scan.lock:
            if not _scan.pending:
                _finish_scan()
                return
            copy, url, language = _scan.pending.pop(0)
            _scan.current = copy.name
        try:
            has_missing = check_copy(copy, url, language)
        except Exception:
            logger.exception("Missing scan: checking %s failed", copy.name)
            has_missing = False
        with _scan.lock:
            _scan.done += 1
            _scan.with_missing += int(has_missing)
            more = bool(_scan.pending)
        if more:
            busy = db.get_running() is not None
            time.sleep(PAUSE_WHILE_DOWNLOADING if busy else PAUSE_BETWEEN_SERIES)


def _finish_scan():
    _scan.running = False
    _scan.current = None
    _scan.finished_at = time.time()
    logger.info(
        "Missing scan: %d series checked, %d with missing episodes in %.0f s",
        _scan.done,
        _scan.with_missing,
        time.monotonic() - _scan.started,
    )


def check_copy(copy, url, language=None):
    """Ask the site about one series and store the result. True if it misses any."""
    try:
        result = fetch_series(url)
    except Exception as exc:
        logger.warning("Missing scan: %s could not be checked: %s", copy.name, exc)
        db.save_missing_check(copy.key, url, time.time(), error=str(exc)[:200])
        return False
    result["language"] = (
        LANGUAGE_BY_FOLDER.get(copy.lang_folder) or language or probe_language(copy)
    )
    db.save_missing_check(copy.key, url, time.time(), result=result)
    ignored = _ignored_by_folder().get(copy.name, set())
    return bool(missing_seasons(result, episodes_on_disk(copy), ignored))


def reset():
    """Forget the scan state and cached disk reads. For tests."""
    global _scan
    _scan = _Scan()
    with _disk_lock:
        _disk_cache.clear()
