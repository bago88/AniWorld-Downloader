"""Library videos below a resolution, and better copies from AniWorld or S.to.

A background scan reads the height of every video file in the library once.
The result is kept per file and stays valid while path, size and mtime stay
the same, so a restart or a second scan only reads new or changed files.

Whether AniWorld or S.to has a better copy of an episode is asked only when
the user presses a button: the episode's stream is resolved the way a download
would do it, and the best RESOLUTION of its HLS master playlist is read. These
checks go through the missing scan's per-site pacer.

"Download better" queues that one episode with source "quality". While it
downloads, the old file is held aside under another name (the downloader
would skip the episode otherwise). Once the new file is there the old one goes
to the #recycle folder of its Synology share, or is renamed to *.old-lowres
when there is none. A failed download puts the old file back. Nothing is ever
deleted.
"""

import os
import re
import subprocess
import threading
import time
from collections import deque
from pathlib import Path

from ..config import VIDEO_EXTENSIONS
from ..logger import get_logger
from ..models.common.numbering import episode_numbers_in_name
from ..providers import resolve_provider
from . import db, library, missing, paths
from .media import is_partial_download
from .settings_store import anime_language, default_language, quality_min_height

logger = get_logger(__name__)

HOLD_SUFFIX = ".quality-hold"
OLD_SUFFIX = ".old-lowres"
RECYCLE_FOLDER = "#recycle"

PROBE_TIMEOUT = 120
STREAM_PROBE_TIMEOUT = 60
# Opening the page starts a scan when the last one is older than this
SCAN_MAX_AGE = 30 * 60

SITE_LABELS = {"AniWorld": "AniWorld", "SerienStream": "S.to"}
RESOLUTION = re.compile(r"RESOLUTION=\d+x(\d+)", re.IGNORECASE)


class QualityError(ValueError):
    def __init__(self, message, status=400):
        super().__init__(message)
        self.status = status


# ---------------------------------------------------------------------------
# Library files
# ---------------------------------------------------------------------------
def library_titles():
    """Every title folder of every library location, series and films alike."""
    copies = []
    for location in library.list_locations()["locations"]:
        if not location["exists"]:
            continue
        path_id, lang_folder = location["custom_path_id"], location["lang_folder"]
        name = location["label"] + (f" / {lang_folder}" if lang_folder else "")
        for folder in library.list_titles(path_id, lang_folder):
            copies.append(
                missing.SeriesCopy(
                    Path(location["path"]) / folder, path_id, lang_folder, name
                )
            )
    return copies


def walk_title(folder):
    """(video files, held files) below one title folder."""
    videos, held = [], []
    for file in folder.rglob("*"):
        if file.name.endswith(HOLD_SUFFIX):
            held.append(file)
        elif file.suffix.lower() in VIDEO_EXTENSIONS and not is_partial_download(file):
            try:
                if file.is_file():
                    videos.append(file)
            except OSError:
                continue
    return sorted(videos), held


def probe_height(path):
    """Lines of the first video stream, None when ffprobe cannot tell.

    Raises OSError when ffprobe cannot be run at all, so the file is tried
    again instead of being remembered as unreadable.
    """
    try:
        result = subprocess.run(
            [
                "ffprobe",
                "-v",
                "error",
                # V, not v: a cover picture is no video
                "-select_streams",
                "V:0",
                "-show_entries",
                "stream=height",
                "-of",
                "csv=p=0",
                str(path),
            ],
            capture_output=True,
            text=True,
            timeout=PROBE_TIMEOUT,
            check=False,
        )
    except subprocess.TimeoutExpired:
        return None
    match = re.search(r"\d+", result.stdout or "")
    return int(match.group()) if match else None


def _same_file(row, stat):
    return row["size"] == stat.st_size and row["mtime_ns"] == stat.st_mtime_ns


# ---------------------------------------------------------------------------
# Background scan
# ---------------------------------------------------------------------------
class _Scan:
    def __init__(self):
        self.lock = threading.Lock()
        self.running = False
        self.phase = None
        self.done = 0
        self.total = 0
        self.current = None
        self.finished_at = None


_scan = _Scan()


def scan_status():
    with _scan.lock:
        return {
            "running": _scan.running,
            "phase": _scan.phase,
            "done": _scan.done,
            "total": _scan.total,
            "current": _scan.current,
            "finished_at": _scan.finished_at,
        }


def request_scan(force=False):
    """Start a scan unless one runs or the last one is recent enough."""
    with _scan.lock:
        if _scan.running:
            return False
        recent = _scan.finished_at and time.time() - _scan.finished_at < SCAN_MAX_AGE
        if recent and not force:
            return False
        _scan.running = True
        _scan.phase = "listing"
        _scan.done = _scan.total = 0
        _scan.current = None
    start_scan_thread()
    return True


def start_scan_thread():
    threading.Thread(target=run_scan, name="aniworld-quality-scan", daemon=True).start()


def _list_due(known):
    """(every file seen, [(path, folder key, stat)] still to probe)."""
    seen, due = set(), []
    for copy in library_titles():
        with _scan.lock:
            _scan.current = copy.name
        videos, held = walk_title(copy.folder)
        for file in held:
            restore_stale_hold(file)
        for file in videos:
            try:
                stat = file.stat()
            except OSError:
                continue
            seen.add(str(file))
            row = known.get(str(file))
            if (
                row is None
                or not _same_file(row, stat)
                or row["folder_key"] != copy.key
            ):
                due.append((file, copy.key, stat))
    return seen, due


def run_scan():
    started = time.monotonic()
    probed = 0
    try:
        known = db.quality_files()
        seen, due = _list_due(known)
        gone = [path for path in known if path not in seen and not os.path.exists(path)]
        if gone:
            db.forget_quality_files(gone)
        with _scan.lock:
            _scan.phase = "probing"
            _scan.total = len(due)
        for file, folder_key, stat in due:
            with _scan.lock:
                _scan.current = file.name
            try:
                height = probe_height(file)
            except OSError as exc:
                logger.error("Quality scan stopped, ffprobe could not run: %s", exc)
                break
            else:
                db.save_quality_file(
                    str(file),
                    folder_key,
                    stat.st_size,
                    stat.st_mtime_ns,
                    height,
                    time.time(),
                )
                probed += 1
            with _scan.lock:
                _scan.done += 1
        logger.info(
            "Quality scan: %d files, %d read in %.0f s",
            len(seen),
            probed,
            time.monotonic() - started,
        )
    except Exception:
        logger.exception("Quality scan failed")
    finally:
        with _scan.lock:
            _scan.running = False
            _scan.phase = None
            _scan.current = None
            _scan.finished_at = time.time()


# ---------------------------------------------------------------------------
# What the page shows
# ---------------------------------------------------------------------------
def _section_of(series_url):
    is_anime = series_url and missing._site_of(series_url) == "AniWorld"
    return "anime" if is_anime else "series"


def _check_entry(check):
    if check is None:
        return None
    return {
        "height": check["height"],
        "site": SITE_LABELS.get(missing._site_of(check["episode_url"] or ""), ""),
        "checked_at": check["checked_at"],
        "error": check["error"],
    }


def _file_entry(row, check, pending, queued):
    path = row["path"]
    numbers = episode_numbers_in_name(Path(path).name)
    single = numbers is not None and len(numbers[1]) == 1
    offered = check and not check["error"] and check["height"]
    return {
        "path": path,
        "name": Path(path).name,
        "height": row["height"],
        "season": numbers[0] if numbers else None,
        "episode": numbers[1][0] if numbers else None,
        "checkable": single,
        "check": _check_entry(check),
        "checking": path in pending,
        "queued": path in queued,
        "better": bool(single and offered and offered > row["height"]),
    }


def overview():
    threshold = quality_min_height()
    copies = {copy.key: copy for copy in library_titles()}
    links = missing.linked_series(list(copies.values()))
    checks = db.quality_checks()
    ignored = {row["folder_key"] for row in db.quality_ignores()}
    queued = db.active_quality_replacements()
    pending = checks_status()["pending"]

    groups = {}
    for row in db.quality_files().values():
        height = row["height"]
        copy = copies.get(row["folder_key"])
        if height is None or height >= threshold or copy is None:
            continue
        if copy.key in ignored or not os.path.exists(row["path"]):
            continue
        url = links.get(copy.key, (None,))[0]
        is_episode = episode_numbers_in_name(Path(row["path"]).name) is not None
        section = _section_of(url) if is_episode else "movies"
        entry = groups.setdefault(
            (section, copy.key),
            {
                "id": f"{section}:{copy.key}",
                "key": copy.key,
                "folder": copy.name,
                "location": copy.location,
                "section": section,
                "series_url": url if is_episode else None,
                "files": [],
            },
        )
        entry["files"].append(
            _file_entry(row, checks.get(row["path"]), pending, queued)
        )

    series = sorted(groups.values(), key=lambda entry: entry["folder"].lower())
    for entry in series:
        entry["files"].sort(key=lambda file: file["name"].lower())
    return {
        "series": series,
        "ignored": db.quality_ignores(),
        "min_height": threshold,
        "scan": scan_status(),
        "checks": checks_status(),
    }


def _find_file(path):
    """The library file behind a path, only one the scan has seen."""
    row = db.quality_file(str(path or ""))
    if row is None:
        raise QualityError("This file is not in the library.", 404)
    for copy in library_titles():
        if copy.key == row["folder_key"]:
            return row, copy
    raise QualityError("This folder is no longer in the library.", 404)


# ---------------------------------------------------------------------------
# Asking the site
# ---------------------------------------------------------------------------
def _tagged_url(path):
    """The episode URL a file was downloaded from, by its source tag."""
    from ..models.common.numbering import episode_url_from_file

    return episode_url_from_file(path)


# Release names say it when the file carries no language tag:
# "Detroit.Metal.City.S01E01.German.Subbed.AAC..." or "Show S01E01 Ger Sub"
_NAMED_LANGUAGES = (
    ("German Sub", re.compile(r"(?<![a-z])(german|ger|de)([ ._-](eng|english))?[ ._-]?sub(bed|s)?(?![a-z])", re.I)),
    ("English Sub", re.compile(r"(?<![a-z])(english|eng|en)[ ._-]?sub(bed|s)?(?![a-z])", re.I)),
    ("German Dub", re.compile(r"(?<![a-z])(german|ger)([ ._-]?(dub(bed)?|dl))?(?![a-z])", re.I)),
)


def language_in_name(name):
    """The language a release name states, None when it states none."""
    for label, pattern in _NAMED_LANGUAGES:
        if pattern.search(name):
            return label
    return None


def _language_of(copy, path, link_language, url=""):
    from .autosync import _preferred, languages_from_probe

    folder_language = missing.LANGUAGE_BY_FOLDER.get(copy.lang_folder)
    if folder_language:
        return folder_language
    found = languages_from_probe(path)
    if found:
        return _preferred(found)
    named = language_in_name(Path(path).name)
    if named or link_language:
        return named or link_language
    return anime_language() if "aniworld" in url else default_language()


def episode_target(copy, path):
    """(episode URL, language) of a single episode file on AniWorld or S.to."""
    numbers = episode_numbers_in_name(Path(path).name)
    if numbers is None or len(numbers[1]) != 1:
        raise QualityError("Only files holding one episode can be checked.")
    season, episode = numbers[0], numbers[1][0]
    link = missing.linked_series([copy]).get(copy.key)
    url = _tagged_url(path)
    if not (url and missing.site_series_url(url)):
        if link is None:
            raise QualityError(
                "This folder is not linked to an AniWorld or S.to series."
            )
        part = (
            f"filme/film-{episode}"
            if season == 0
            else f"staffel-{season}/episode-{episode}"
        )
        url = f"{link[0]}/{part}"
    return url, _language_of(copy, path, link[1] if link else None, url)


def best_playlist_height(text):
    heights = [int(height) for height in RESOLUTION.findall(text or "")]
    return max(heights) if heights else None


def _probe_stream_height(stream_url, headers):
    command = ["ffprobe", "-v", "error", "-select_streams", "V:0"]
    if headers:
        command += ["-headers", "".join(f"{k}: {v}\r\n" for k, v in headers.items())]
    command += ["-show_entries", "stream=height", "-of", "csv=p=0", stream_url]
    try:
        result = subprocess.run(
            command,
            capture_output=True,
            text=True,
            timeout=STREAM_PROBE_TIMEOUT,
            check=False,
        )
    except (OSError, subprocess.TimeoutExpired):
        return None
    match = re.search(r"\d+", result.stdout or "")
    return int(match.group()) if match else None


def offered_height(episode_url, language):
    """The best height the site streams an episode in, None if it cannot tell."""
    from ..config import PROVIDER_HEADERS_D
    from ..models.common import hls
    from ..models.common.common import _resolve_stream_url_with_fallback

    episode = resolve_provider(episode_url).episode_cls(
        url=episode_url,
        selected_language=language,
        selected_provider=missing._default_provider(),
    )
    stream_url, provider = _resolve_stream_url_with_fallback(episode, "Quality check")
    headers = PROVIDER_HEADERS_D.get(provider, {})
    if ".m3u8" in stream_url.split("?", 1)[0].lower():
        playlist = hls._fetch_text(stream_url, hls._default_headers(headers))
        height = best_playlist_height(playlist)
        if height:
            return height
    return _probe_stream_height(stream_url, headers)


def check_file(path):
    """Ask the site which height it has for one file and store the answer."""
    row, copy = _find_file(path)
    try:
        url, language = episode_target(copy, path)
    except QualityError as exc:
        db.save_quality_check(row["path"], "", None, time.time(), error=str(exc))
        return
    pacer = missing._pacers.get(missing._site_of(url))
    if pacer:
        pacer.wait()
    try:
        height = offered_height(url, language)
    except Exception as exc:
        logger.warning("Quality check of %s failed: %s", url, exc)
        db.save_quality_check(
            row["path"], url, language, time.time(), error=str(exc)[:200]
        )
        return
    db.save_quality_check(
        row["path"],
        url,
        language,
        time.time(),
        height=height,
        error=None if height else "The site does not say its resolution.",
    )


class _Checks:
    def __init__(self):
        self.lock = threading.Lock()
        self.pending = deque()
        self.current = None
        self.running = False


_checks = _Checks()


def checks_status():
    with _checks.lock:
        pending = list(_checks.pending)
        if _checks.current:
            pending.append(_checks.current)
        return {"running": _checks.running, "pending": pending}


def request_checks(paths_to_check):
    """Line up files for a check; the ones not in the library are refused."""
    known = db.quality_files()
    wanted = [str(path) for path in paths_to_check if str(path) in known]
    if not wanted:
        raise QualityError("None of these files is in the library.", 404)
    with _checks.lock:
        lined_up = set(_checks.pending) | {_checks.current}
        _checks.pending.extend(path for path in wanted if path not in lined_up)
        start = not _checks.running
        _checks.running = True
    if start:
        start_check_thread()
    return checks_status()


def start_check_thread():
    threading.Thread(
        target=run_checks, name="aniworld-quality-checks", daemon=True
    ).start()


def run_checks():
    while True:
        with _checks.lock:
            if not _checks.pending:
                _checks.running = False
                _checks.current = None
                return
            _checks.current = _checks.pending.popleft()
            path = _checks.current
        try:
            check_file(path)
        except QualityError as exc:
            logger.info("Quality check of %s skipped: %s", path, exc)
        except Exception:
            logger.exception("Quality check of %s failed", path)


# ---------------------------------------------------------------------------
# Queueing a better copy
# ---------------------------------------------------------------------------
def _queue_title(folder):
    # "Naruto (2002) [imdbid-tt0409591]" -> "Naruto"
    return re.sub(r"\s*[([].*$", "", folder).strip() or folder


def queue_upgrade(path, username=None):
    row, copy = _find_file(path)
    check = db.quality_checks().get(row["path"])
    if check is None or check["error"] or not check["height"]:
        raise QualityError("Check this file first.")
    if check["height"] <= (row["height"] or 0):
        raise QualityError("The site has no better copy of this episode.")
    if not os.path.exists(row["path"]):
        raise QualityError("This file is no longer on disk.", 404)
    if episode_numbers_in_name(Path(row["path"]).name) is None:
        raise QualityError("Only episodes can be replaced.")

    queue_id = db.add_to_queue(
        title=_queue_title(copy.name),
        series_url=missing.site_series_url(check["episode_url"]),
        episodes=[{"url": check["episode_url"], "replace": row["path"]}],
        language=check["language"] or default_language(),
        provider=missing._default_provider(),
        username=username,
        custom_path_id=copy.custom_path_id,
        source="quality",
        series_folder=str(copy.folder),
        reject_duplicate=True,
    )
    if queue_id is None:
        raise QualityError("This episode is already in the queue.", 409)
    logger.info(
        "Queued a %sp copy of %s to replace its %sp file",
        check["height"],
        Path(row["path"]).name,
        row["height"],
    )

    from . import worker

    worker.ensure_started()
    return {"queue_id": queue_id}


# ---------------------------------------------------------------------------
# Ignores
# ---------------------------------------------------------------------------
def ignore(key):
    for copy in library_titles():
        if copy.key == key:
            db.add_quality_ignore(key, copy.name)
            return
    raise QualityError("This folder is no longer in the library.", 404)


def unignore(key):
    db.remove_quality_ignore(key)


# ---------------------------------------------------------------------------
# Replacing a file
# ---------------------------------------------------------------------------
_held_lock = threading.Lock()
_held = set()  # paths held aside by a running download of this process


def _free_name(target):
    """target, or "name (2).ext" and so on when it is taken."""
    free, number = target, 2
    while free.exists():
        free = target.with_name(f"{target.stem} ({number}){target.suffix}")
        number += 1
    return free


def recycle_bin(path):
    """The #recycle folder of the share a file is on, None without one."""
    try:
        device = path.parent.stat().st_dev
    except OSError:
        return None
    for folder in path.parents:
        candidate = folder / RECYCLE_FOLDER
        try:
            if candidate.is_dir() and candidate.stat().st_dev == device:
                return candidate
        except OSError:
            continue
    return None


def retire(file, original):
    """Move a replaced file out of the library without deleting it.

    It goes to the share's recycle bin under its old place, or gets the
    .old-lowres suffix next to where it was. Returns where it went.
    """
    bin_folder = recycle_bin(original)
    if bin_folder is not None:
        target = _free_name(bin_folder / original.relative_to(bin_folder.parent))
        try:
            target.parent.mkdir(parents=True, exist_ok=True)
            os.rename(file, target)
            return target
        except OSError as exc:
            logger.warning("Could not move %s to %s: %s", file, bin_folder, exc)
    target = _free_name(original.with_name(original.name + OLD_SUFFIX))
    os.rename(file, target)
    return target


def _inside_library(path):
    try:
        resolved = path.resolve()
    except OSError:
        return False
    for _name, _path_id, root in paths.download_roots():
        try:
            resolved.relative_to(Path(root).resolve())
            return True
        except (OSError, ValueError):
            continue
    return False


class HeldFile:
    """A low resolution file put aside while its better copy downloads."""

    def __init__(self, original):
        self.original = original
        self.held = original.with_name(original.name + HOLD_SUFFIX)
        if self.held.exists():
            raise RuntimeError(f"{self.held.name} is in the way")
        os.rename(original, self.held)
        self.settled = False
        with _held_lock:
            _held.add(self.held)

    def _settle(self):
        self.settled = True
        with _held_lock:
            _held.discard(self.held)

    def finish(self, new_path):
        """The download returned: keep its file and retire the old one."""
        if self.settled:
            return
        arrived = False
        try:
            arrived = new_path is not None and Path(new_path).is_file()
        except OSError:
            pass
        if not arrived:
            self.restore()
            raise RuntimeError("The better copy did not arrive, the old file stays.")
        try:
            target = retire(self.held, self.original)
            logger.info("Replaced %s, the old file is now %s", self.original, target)
        except OSError as exc:
            logger.error(
                "The better copy of %s is in place, the old file stays at %s: %s",
                self.original.name,
                self.held,
                exc,
            )
        self._settle()

    def restore(self):
        """Put the old file back where it was."""
        if self.settled:
            return
        self._settle()
        _put_back(self.held, self.original)


def _put_back(held, original):
    if not held.exists():
        return
    if original.exists():
        # Something new took its place, so the old file only steps aside
        retire(held, original)
    else:
        os.rename(held, original)


def hold_for(entry, item):
    """Put aside the file a quality download replaces, None for other downloads."""
    if item.get("source") != "quality" or not isinstance(entry, dict):
        return None
    replace = entry.get("replace")
    if not replace:
        return None
    original = Path(replace)
    if not _inside_library(original):
        logger.warning("Not replacing %s: it is outside the library", original)
        return None
    if not original.exists():
        # Replaced on an earlier run of this item already
        return None
    return HeldFile(original)


def restore_stale_hold(held):
    """A held file left behind by a download that never finished."""
    with _held_lock:
        if held in _held:
            return
    original = held.with_name(held.name.removesuffix(HOLD_SUFFIX))
    try:
        _put_back(held, original)
        logger.info("Quality: put %s back after an unfinished download", original.name)
    except OSError as exc:
        logger.warning("Quality: could not put back %s: %s", held, exc)


def reset():
    """Forget the scan and check state. For tests."""
    global _scan, _checks
    _scan = _Scan()
    _checks = _Checks()
    with _held_lock:
        _held.clear()
