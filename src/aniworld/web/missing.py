"""Library series with released episodes that are not on disk yet.

Which series a folder holds comes from the queue history (the folder a
download went into, or a queued title matching the folder name), from a link
set by hand on the missing page, or from the source tag of a video file in
the folder.

Checking a series reads its series page and every season page on AniWorld or
S.to. Those pages are slow and the sites guard against bots, so each site gets
one worker that leaves a pause between its requests (longer while a download
runs); AniWorld and S.to are read side by side. The result is kept per folder.

A series is asked again when
- the site's new-episodes page lists it,
- its folder or one of its season folders changed on disk,
- its last check is older than recheck_after() (default 7 days).
On top of that the oldest checks are renewed a few at a time, about the whole
library per recheck_after(), so the checks spread out instead of all falling
due on the same day. A 5xx answer or a dropped connection is tried again
later instead of replacing the last good result.

What is on disk is compared again whenever the page is shown, so a finished
download leaves the list without asking the site.
"""

import hashlib
import os
import re
import threading
import time
from dataclasses import dataclass, field
from pathlib import Path
from urllib.parse import urlparse

from ..logger import get_logger
from ..providers import normalize_url, resolve_provider
from . import db, library, media, paths
from .net_errors import is_transient
from .settings_store import (
    default_language,
    english_sub_disabled,
    missing_auto_scan_enabled,
    missing_page_enabled,
    missing_recheck_days,
)

logger = get_logger(__name__)

SITE_PROVIDERS = ("AniWorld", "SerienStream")
DAY = 24 * 3600

# A check that failed for good is tried again after this
ERROR_RETRY_AFTER = 6 * 3600
# A 5xx answer or a dropped connection: try again after this, a few times,
# before the series counts as "could not be checked"
TRANSIENT_RETRY_AFTER = 30 * 60
TRANSIENT_RETRIES = 3
# After this many such failures in a row a site's worker stops for this scan
SITE_FAILURE_LIMIT = 3

# Seconds between two requests to the same site
REQUEST_PAUSE = 1.5
REQUEST_PAUSE_WHILE_DOWNLOADING = 6

# How often the new-episodes pages are read, and how often the background
# scan looks for series that are due (with ANIWORLD_MISSING_AUTO_SCAN)
FEED_REFRESH = 30 * 60
SCHEDULE_TICK = 30 * 60
# New-episodes entries seen right after a start may be old news: they only
# count for series not checked within this time
FIRST_FEED_GRACE = 12 * 3600
# Folders probed for a source tag per scan, for folders without a link
TAG_PROBES_PER_SCAN = 40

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


def recheck_after():
    """Seconds after which a checked series is due again."""
    return missing_recheck_days() * DAY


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


def _series_id(url):
    """The same series on any mirror of its site."""
    series_url = site_series_url(url)
    return urlparse(series_url).path.lower() if series_url else None


def _site_of(url):
    try:
        return resolve_provider(url).name
    except ValueError:
        return None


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


def _link_from_file(copy):
    """The series a video file in the folder was downloaded from, by its tag."""
    from ..models.common.numbering import episode_url_from_file

    for files in media.episode_files_in_folder(copy.folder).values():
        for file in files:
            url = site_series_url(episode_url_from_file(file))
            if url:
                return url
        # The first file says it; reading every file would take long
        return None
    return None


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


def _no_pause():
    return None


def fetch_series(url, pace=_no_pause):
    """Title and every episode of a series as the site lists them.

    pace() is called before each page is read.
    """
    series = resolve_provider(url).series_cls(url=url)
    pace()
    seasons = series.seasons
    if not seasons:
        raise RuntimeError("The series page lists no seasons.")
    episodes = {}
    for season in seasons:
        pace()
        episodes[id(season)] = season.episodes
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
                    for episode in episodes[id(season)]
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


def _feed_sources():
    """(site, function returning the site's newest episodes or None)."""
    from ..search import fetch_new_episodes, fetch_new_sto_episodes

    return (("AniWorld", fetch_new_episodes), ("SerienStream", fetch_new_sto_episodes))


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


def _signature_digest(folder):
    signature = _folder_signature(folder)
    if signature is None:
        return None
    return hashlib.sha1(repr(signature).encode()).hexdigest()[:16]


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
    """Due by age alone: never checked, another link, or too long ago."""
    if check is None or check["series_url"] != url:
        return True
    max_age = ERROR_RETRY_AFTER if check["error"] else recheck_after()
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


GERMAN_LANGUAGES = ("German Sub", "German Dub")


def _elsewhere(copies, links, entries):
    """Series with more episodes out (by Jellyfin's TMDB/TVDB data) than on
    disk, where AniWorld and S.to offer none of them in German.

    Episodes are counted, not matched by number: the sites and TMDB often
    split the same episodes into different seasons.
    """
    from . import jellyfin

    aired = jellyfin.aired_episodes()
    if not aired:
        return []
    by_key = {entry["key"]: entry for entry in entries}
    found = []
    for copy in copies:
        known = aired.get(copy.name)
        if not known:
            continue
        entry = by_key.get(copy.key)
        languages = (entry or {}).get("languages") or {}
        if any(languages.get(label) for label in GERMAN_LANGUAGES):
            continue
        on_disk = sum(1 for season, _ in episodes_on_disk(copy) if season)
        gap = known["aired"] - on_disk
        if gap <= 0:
            continue
        found.append(
            {
                "key": copy.key,
                "folder": copy.name,
                "location": copy.location,
                "title": known["title"],
                "aired": known["aired"],
                "on_disk": on_disk,
                "missing": gap,
                "series_url": links[copy.key][0] if copy.key in links else "",
                "other_languages": sorted(
                    label for label, count in languages.items() if count
                ),
            }
        )
    found.sort(key=lambda row: row["title"].lower())
    return found


def overview():
    copies = library_copies()
    links = linked_series(copies)
    checks = db.missing_checks()
    ignored = _ignored_by_folder()
    queued_urls = db.active_series_urls()
    now = time.time()

    series, unlinked, unchecked, checked = [], [], 0, []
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
        checked.append(entry)
        if entry["error"] or entry["missing"]:
            series.append(entry)

    series.sort(key=lambda entry: (entry.get("title") or entry["folder"]).lower())
    return {
        "series": series,
        "unlinked": unlinked,
        "elsewhere": _elsewhere(copies, links, checked),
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
    _schedule.probed.discard(copy.key)
    request_scan(keys={copy.key}, stale_only=False)
    return series_url


def ignore_season(folder, season, reason=""):
    db.add_missing_ignore(folder, int(season), reason.strip()[:200])


def unignore_season(folder, season):
    db.remove_missing_ignore(folder, int(season))


# ---------------------------------------------------------------------------
# What is due
# ---------------------------------------------------------------------------
@dataclass
class _Schedule:
    """What decides which series are due, kept while the app runs."""

    # series id -> when the new-episodes page first listed a new episode of it
    feed_hits: dict = field(default_factory=dict)
    feed_seen: dict = field(default_factory=dict)  # site -> episode URLs
    feed_read_at: dict = field(default_factory=dict)  # site -> time
    # folder key -> (failed tries, time of the next try)
    retries: dict = field(default_factory=dict)
    # Renewing the oldest checks: series owed so far, and since when
    spread_credit: float = 0.0
    spread_at: float | None = None
    probed: set = field(default_factory=set)


_schedule = _Schedule()


def _read_feeds(sites, now):
    """Note the series the new-episodes pages list since the last read."""
    for site, fetch in _feed_sources():
        if site not in sites:
            continue
        if now - _schedule.feed_read_at.get(site, -FEED_REFRESH) < FEED_REFRESH:
            continue
        _schedule.feed_read_at[site] = now
        _pacers[site].wait()
        try:
            entries = fetch()
        except Exception as exc:
            logger.warning("Missing scan: new episodes of %s not read: %s", site, exc)
            entries = None
        if not entries:
            continue
        first_read = site not in _schedule.feed_seen
        seen = _schedule.feed_seen.get(site, set())
        urls = {entry.get("url") for entry in entries if entry.get("url")}
        hit_at = now - FIRST_FEED_GRACE if first_read else now
        for url in urls - seen:
            series_id = _series_id(url)
            if series_id:
                earlier = _schedule.feed_hits.get(series_id, hit_at)
                _schedule.feed_hits[series_id] = max(earlier, hit_at)
        _schedule.feed_seen[site] = urls
    forget_before = now - recheck_after()
    for series_id, hit_at in list(_schedule.feed_hits.items()):
        if hit_at < forget_before:
            del _schedule.feed_hits[series_id]


def _due_reason(copy, url, check, now, downloading=()):
    """Why this series should be checked now, or None."""
    retry = _schedule.retries.get(copy.key)
    if retry:
        return "retry" if now >= retry[1] else None
    if _is_stale(check, url, now):
        return "age"
    hit_at = _schedule.feed_hits.get(_series_id(url))
    if hit_at is not None and hit_at > check["checked_at"]:
        return "new episode"
    result = check["result"] or {}
    stored = result.get("disk")
    # While a download fills the folder, wait until it is done
    changed = stored is not None and stored != _signature_digest(copy.folder)
    if changed and _series_id(url) not in downloading:
        return "disk"
    return None


def _spread_share(total, now):
    """How many of the oldest checks to renew now, so all get renewed in time."""
    if _schedule.spread_at is None:
        _schedule.spread_at = now
        return 0
    period = recheck_after()
    credit = _schedule.spread_credit + total * (now - _schedule.spread_at) / period
    credit = min(credit, total * DAY / period)
    _schedule.spread_at = now
    share = int(credit)
    _schedule.spread_credit = credit - share
    return share


def _link_unlinked(copies, links):
    """Look at file tags of folders without a link; remember what they say."""
    probes = 0
    for copy in copies:
        if copy.key in links or copy.key in _schedule.probed:
            continue
        if probes >= TAG_PROBES_PER_SCAN:
            break
        probes += 1
        _schedule.probed.add(copy.key)
        try:
            url = _link_from_file(copy)
        except Exception as exc:
            logger.debug("Missing scan: no source tag in %s: %s", copy.name, exc)
            continue
        if url:
            db.set_missing_link(copy.key, url)
            links[copy.key] = (url, None)
            logger.info(
                "Missing scan: %s linked to %s by its file tags", copy.name, url
            )


def _due_jobs(keys=None, stale_only=True):
    """(copy, url, language) of the series to check, the most pressing first."""
    copies = library_copies()
    links = linked_series(copies)
    if keys is not None or not stale_only:
        return [
            (copy, *links[copy.key])
            for copy in copies
            if copy.key in links and (keys is None or copy.key in keys)
        ]

    _link_unlinked(copies, links)
    now = time.time()
    sites = {_site_of(links[copy.key][0]) for copy in copies if copy.key in links}
    _read_feeds(sites, now)
    checks = db.missing_checks()
    downloading = {_series_id(url) for url in db.active_series_urls()}
    due, rest = [], []
    for copy in copies:
        if copy.key not in links:
            continue
        url, language = links[copy.key]
        check = checks.get(copy.key)
        job = (copy, url, language)
        if _due_reason(copy, url, check, now, downloading):
            due.append((check["checked_at"] if check else 0, job))
        elif copy.key not in _schedule.retries:
            rest.append((check["checked_at"], job))
    rest.sort(key=lambda item: item[0])
    share = _spread_share(len(due) + len(rest), now)
    due.sort(key=lambda item: item[0])
    return [job for _, job in due] + [job for _, job in rest[:share]]


# ---------------------------------------------------------------------------
# Background scan
# ---------------------------------------------------------------------------
class _Pacer:
    """Leaves a pause between two requests to one site."""

    def __init__(self):
        self.lock = threading.Lock()
        self.next_at = 0.0

    def wait(self):
        with self.lock:
            busy = db.get_running() is not None
            pause = REQUEST_PAUSE_WHILE_DOWNLOADING if busy else REQUEST_PAUSE
            delay = self.next_at - time.monotonic()
            if delay > 0:
                time.sleep(delay)
            self.next_at = time.monotonic() + pause


_pacers = {site: _Pacer() for site in SITE_PROVIDERS}


class _Scan:
    def __init__(self):
        self.lock = threading.Lock()
        self.changed = threading.Condition(self.lock)
        self.pending = {}  # site -> [(copy, url, language)]
        self.workers = set()  # sites whose worker runs
        self.plan_stale = False
        self.running = False
        self.done = 0
        self.total = 0
        self.current = {}  # site -> the SeriesCopy being checked
        self.started = None
        self.with_missing = 0
        self.finished_at = None


_scan = _Scan()


def scan_status():
    with _scan.lock:
        return _status_locked()


def _status_locked():
    return {
        "running": _scan.running,
        "done": _scan.done,
        "total": _scan.total,
        "current": ", ".join(copy.name for copy in _scan.current.values()) or None,
        "finished_at": _scan.finished_at,
    }


def _queued_keys():
    return {job[0].key for jobs in _scan.pending.values() for job in jobs}


def _add_jobs(jobs):
    """Put jobs in their site's line. Call with _scan.lock held."""
    queued = _queued_keys() | {copy.key for copy in _scan.current.values()}
    added = 0
    for job in jobs:
        if job[0].key in queued:
            continue
        queued.add(job[0].key)
        site = _site_of(job[1]) or "other"
        _scan.pending.setdefault(site, []).append(job)
        added += 1
    _scan.total += added
    return added


def _start_locked():
    """Mark a scan as running. True if a new scan thread has to start."""
    if _scan.running:
        _scan.changed.notify_all()
        return False
    _scan.running = True
    _scan.done = 0
    _scan.total = 0
    _scan.with_missing = 0
    _scan.started = time.monotonic()
    return True


def request_scan(keys=None, stale_only=True):
    """Queue series for a check: due ones, all of them, or the given keys.

    Due series are worked out by the scan thread, since that reads the
    sites' new-episodes pages.
    """
    jobs = None if (keys is None and stale_only) else _due_jobs(keys, stale_only)
    with _scan.lock:
        if jobs is None:
            _scan.plan_stale = True
            start = _start_locked()
        else:
            for job in jobs:
                _schedule.retries.pop(job[0].key, None)
            if not jobs:
                return _status_locked()
            start = _start_locked()
            _add_jobs(jobs)
    if start:
        start_scan_thread()
    return scan_status()


def start_scan_thread():
    threading.Thread(target=run_scan, name="aniworld-missing-scan", daemon=True).start()


def start_site_worker(site):
    threading.Thread(
        target=_site_worker, args=(site,), name=f"aniworld-missing-{site}", daemon=True
    ).start()


def run_scan():
    """Plan due series and keep one worker per site busy until all are done."""
    while True:
        with _scan.lock:
            plan = _scan.plan_stale
            _scan.plan_stale = False
        if plan:
            try:
                jobs = _due_jobs()
            except Exception:
                logger.exception("Missing scan: could not work out what is due")
                jobs = []
            with _scan.lock:
                _add_jobs(jobs)
        with _scan.lock:
            idle = [
                site
                for site, jobs in _scan.pending.items()
                if jobs and site not in _scan.workers
            ]
            _scan.workers.update(idle)
        for site in idle:
            start_site_worker(site)
        with _scan.lock:
            if _scan.plan_stale:
                continue
            if not _scan.workers and not any(_scan.pending.values()):
                _finish_scan()
                return
            _scan.changed.wait(timeout=5)


def _site_worker(site):
    failures = 0
    while True:
        with _scan.lock:
            jobs = _scan.pending.get(site) or []
            if not jobs:
                _scan.workers.discard(site)
                _scan.current.pop(site, None)
                _scan.changed.notify_all()
                return
            copy, url, language = jobs.pop(0)
            _scan.current[site] = copy
        try:
            outcome = check_copy(copy, url, language)
        except Exception:
            logger.exception("Missing scan: checking %s failed", copy.name)
            outcome = False
        failures = failures + 1 if outcome is None else 0
        with _scan.lock:
            _scan.done += 1
            _scan.with_missing += int(bool(outcome))
            if failures >= SITE_FAILURE_LIMIT and jobs:
                _put_off(site, jobs)
                jobs.clear()


def _put_off(site, jobs):
    """The site keeps failing: try its remaining series later. Holds the lock."""
    retry_at = time.time() + TRANSIENT_RETRY_AFTER
    for job in jobs:
        tries = _schedule.retries.get(job[0].key, (0, 0))[0]
        _schedule.retries[job[0].key] = (tries, retry_at)
    _scan.total -= len(jobs)
    logger.warning(
        "Missing scan: %s keeps failing, its other %d series are checked again in %d min",
        site,
        len(jobs),
        TRANSIENT_RETRY_AFTER // 60,
    )


def _finish_scan():
    _scan.running = False
    _scan.current = {}
    if not _scan.done:
        # Nothing was due; the last real check stays the one shown
        return
    _scan.finished_at = time.time()
    logger.info(
        "Missing scan: %d series checked, %d with missing episodes in %.0f s",
        _scan.done,
        _scan.with_missing,
        time.monotonic() - _scan.started,
    )


def check_copy(copy, url, language=None):
    """Ask the site about one series and store the result.

    True if it misses any, False if not, None if the site had a hiccup and
    the series is tried again later.
    """
    site = _site_of(url)
    pacer = _pacers.get(site)
    try:
        result = fetch_series(url, pacer.wait if pacer else _no_pause)
    except Exception as exc:
        tries = _schedule.retries.get(copy.key, (0, 0))[0] + 1
        if is_transient(exc) and tries < TRANSIENT_RETRIES:
            _schedule.retries[copy.key] = (tries, time.time() + TRANSIENT_RETRY_AFTER)
            logger.warning(
                "Missing scan: %s is checked again in %d min: %s",
                copy.name,
                TRANSIENT_RETRY_AFTER // 60,
                exc,
            )
            return None
        _schedule.retries.pop(copy.key, None)
        logger.warning("Missing scan: %s could not be checked: %s", copy.name, exc)
        db.save_missing_check(copy.key, url, time.time(), error=str(exc)[:200])
        return False
    _schedule.retries.pop(copy.key, None)
    result["language"] = (
        LANGUAGE_BY_FOLDER.get(copy.lang_folder) or language or probe_language(copy)
    )
    result["disk"] = _signature_digest(copy.folder)
    db.save_missing_check(copy.key, url, time.time(), result=result)
    ignored = _ignored_by_folder().get(copy.name, set())
    return bool(missing_seasons(result, episodes_on_disk(copy), ignored))


# ---------------------------------------------------------------------------
# Checking in the background without the page open
# ---------------------------------------------------------------------------
_started = False
_start_lock = threading.Lock()


def _loop():
    time.sleep(60)
    while True:
        try:
            if missing_page_enabled() and missing_auto_scan_enabled():
                request_scan()
        except Exception:
            logger.exception("Missing scan: scheduling failed")
        time.sleep(SCHEDULE_TICK)


def ensure_started():
    """Start the background schedule once per process."""
    global _started
    with _start_lock:
        if _started:
            return
        _started = True
    threading.Thread(
        target=_loop, name="aniworld-missing-schedule", daemon=True
    ).start()


def reset():
    """Forget the scan state and cached disk reads. For tests."""
    global _scan, _schedule
    _scan = _Scan()
    _schedule = _Schedule()
    with _disk_lock:
        _disk_cache.clear()
