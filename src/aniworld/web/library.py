"""Library browsing.

Everything is loaded on demand: listing the locations only checks that the
directories exist, opening a location lists its folder names and peeks into
each title only as far as needed to tell series from movies, and only opening
a single title walks that one folder completely.
"""

import hashlib
import os
import shutil
import threading
import time

from ..config import VIDEO_EXTENSIONS
from ..logger import get_logger
from . import db, paths
from .media import EPISODE_RE, is_partial_download

logger = get_logger(__name__)


class LibraryError(ValueError):
    """Raised for an invalid library request."""


def _resolve_base(custom_path_id, lang_folder):
    """Turn the request parameters into a directory, rejecting anything unknown."""
    if custom_path_id:
        base = paths.custom_path_base(custom_path_id)
        if base is None:
            raise LibraryError("Custom path not found")
    else:
        base = paths.default_download_path()

    if lang_folder:
        if lang_folder not in paths.ALL_LANG_FOLDERS:
            raise LibraryError("Invalid language folder")
        base = base / lang_folder
    return base


def list_locations():
    """Browsable roots, one entry per (download path x language folder)."""
    separated = paths.lang_separation_enabled()
    locations = []

    for label, path_id, root in paths.download_roots():
        if not separated:
            locations.append(
                {
                    "label": label,
                    "custom_path_id": path_id,
                    "lang_folder": None,
                    "path": str(root),
                    "exists": root.is_dir(),
                }
            )
            continue

        for folder in paths.ALL_LANG_FOLDERS:
            base = root / folder
            if not base.is_dir():
                continue
            locations.append(
                {
                    "label": label,
                    "custom_path_id": path_id,
                    "lang_folder": folder,
                    "path": str(base),
                    "exists": True,
                }
            )

    return {"lang_separation": separated, "locations": locations}


def list_titles(custom_path_id=None, lang_folder=None):
    """Folder names inside one location. A single listing, no recursion."""
    base = _resolve_base(custom_path_id, lang_folder)
    titles = [entry.name for entry in _title_entries(base, lang_folder)]
    titles.sort(key=str.lower)
    return titles


def _title_entries(base, lang_folder):
    """The title folders directly inside `base`, as `os.DirEntry` objects."""
    if not base.is_dir():
        return []
    skip = set(paths.ALL_LANG_FOLDERS) if not lang_folder else set()
    try:
        with os.scandir(base) as entries:
            return [
                entry
                for entry in entries
                if entry.name not in skip
                and not entry.name.startswith(".")
                and entry.is_dir()
            ]
    except OSError as exc:
        logger.warning("Could not read %s: %s", base, exc)
        return []


def _movie_files(target):
    """Video files with no SxxExx pattern, e.g. a standalone film. Stable order.

    Temporary download and remux outputs are hidden until they are moved
    to their final filenames.
    """
    files = [
        f
        for f in target.rglob("*")
        if f.suffix.lower() in VIDEO_EXTENSIONS
        and not EPISODE_RE.search(f.name)
        and not is_partial_download(f)
        and f.is_file()
    ]
    files.sort(key=lambda f: f.name.lower())
    return files


# Default templates put movies in the title folder and episodes one level
# below it. Two more levels leave room for custom templates without letting a
# deep or looping tree stall the library page.
CLASSIFY_MAX_DEPTH = 3


def _file_names(folder, max_depth):
    """Names of the files below `folder`, one directory listing at a time.

    `os.scandir` knows from the listing itself which entries are folders, so
    unlike `rglob` + `is_file()` no file is ever stat-ed on its own.
    """
    pending = [(folder, 0)]
    while pending:
        current, depth = pending.pop()
        try:
            with os.scandir(current) as entries:
                for entry in entries:
                    if not entry.is_dir():
                        yield entry.name
                    elif depth < max_depth:
                        pending.append((entry.path, depth + 1))
        except OSError as exc:
            logger.debug("Could not read %s: %s", current, exc)


def _movie_id(target, file, stat):
    """Keep the selection stable across reordering but reject a replacement file."""
    identity = (
        f"{file.relative_to(target)}\0{stat.st_dev}:{stat.st_ino}:"
        f"{stat.st_ctime_ns}:{stat.st_mtime_ns}:{stat.st_size}"
    )
    return hashlib.sha256(os.fsencode(identity)).hexdigest()


def classify_title(target):
    """Whether a title folder has numbered seasons, movie files, or both."""
    has_series, has_movies, _ = _classify(target)
    return has_series, has_movies


def _classify(target):
    """(has_series, has_movies, files looked at) for one title folder.

    A folder-scoped walk (only this title, never the whole tree), used to
    sort a title into the "series" and/or "movies" groups in the library
    view. It stops as soon as both are found. In-progress (.temp_) files
    count too: they already carry the SxxExx marker, or lack of it, in their
    filename, so classification does not have to wait for the download to
    finish.
    """
    has_series = False
    has_movies = False
    files = 0
    for name in _file_names(target, CLASSIFY_MAX_DEPTH):
        files += 1
        if EPISODE_RE.search(name):
            has_series = True
        elif os.path.splitext(name)[1].lower() in VIDEO_EXTENSIONS:
            has_movies = True
        if has_series and has_movies:
            break
    return has_series, has_movies, files


def read_title(folder, custom_path_id=None, lang_folder=None):
    """Seasons and episode files of one title. Only this folder is walked.

    Files without a SxxExx marker are not skipped outright: if they are a
    video file they are almost always a movie rather than a missing episode,
    so they are grouped under a synthetic "movie" season instead of vanishing
    from the listing.
    """
    base = _resolve_base(custom_path_id, lang_folder)
    target = _safe_child(base, folder)
    if target is None or not target.is_dir():
        raise LibraryError("Title not found")

    seasons = {}
    total_size = 0
    total_episodes = 0

    for file in target.rglob("*"):
        match = EPISODE_RE.search(file.name)
        if not match or is_partial_download(file) or not file.is_file():
            continue

        season = str(int(match.group(1)))
        episode = int(match.group(2))
        try:
            size = file.stat().st_size
        except OSError:
            size = 0
        is_video = file.suffix.lower() in VIDEO_EXTENSIONS

        entries = seasons.setdefault(season, [])
        if any(e["episode"] == episode and e["file"] == file.name for e in entries):
            continue
        entries.append(
            {
                "episode": episode,
                "file": file.name,
                "size": size,
                "is_video": is_video,
            }
        )
        total_size += size
        if is_video:
            total_episodes += 1

    for entries in seasons.values():
        entries.sort(key=lambda e: e["episode"])

    movies = []
    for file in _movie_files(target):
        try:
            stat = file.stat()
        except OSError:
            continue
        movies.append(
            {
                "episode": len(movies) + 1,
                "file": file.name,
                "movie_path": file.relative_to(target).as_posix(),
                "movie_id": _movie_id(target, file, stat),
                "size": stat.st_size,
                "is_video": True,
            }
        )
        total_size += stat.st_size
        total_episodes += 1
    if movies:
        seasons["movie"] = movies

    return {
        "folder": folder,
        "seasons": seasons,
        "total_episodes": total_episodes,
        "total_size": total_size,
    }


def _safe_child(base, folder):
    """Return a child within `base`, excluding the base itself.

    The name must be one path component other than "." and "..". Dots inside a
    name are fine ("...und dann kam Polly"); resolving below still catches
    anything that ends up outside `base`, symlinks included.
    """
    name = str(folder or "")
    if name in ("", ".", "..") or any(c in name for c in ("/", "\\", "\x00")):
        return None
    child = base / name
    try:
        resolved_base = base.resolve()
        resolved_child = child.resolve()
        if resolved_child == resolved_base:
            return None
        resolved_child.relative_to(resolved_base)
    except (ValueError, OSError):
        return None
    return child


def _is_language_folder(base, target):
    """Recognize a reserved language directory and any alias to it."""
    if target.name in paths.ALL_LANG_FOLDERS:
        return True
    for folder in paths.ALL_LANG_FOLDERS:
        try:
            if target.samefile(base / folder):
                return True
        except FileNotFoundError:
            continue
        except OSError as exc:
            raise LibraryError("Could not verify the folder to delete") from exc
    return False


def delete(
    folder,
    season=None,
    episode=None,
    custom_path_id=None,
    lang_folder=None,
    movie_id=None,
):
    """Delete a whole title, one season, a single episode, or one movie file."""
    if movie_id is not None and season != "movie":
        raise LibraryError("movie_id requires the movie season")

    base = _resolve_base(custom_path_id, lang_folder)
    target = _safe_child(base, folder)
    if target is None or (not lang_folder and _is_language_folder(base, target)):
        raise LibraryError("Invalid folder name")
    if not target.is_dir():
        raise LibraryError("Nothing found to delete")
    _forget_title(base, target.name)

    if season is None:
        try:
            shutil.rmtree(target)
        except OSError as exc:
            logger.warning("Could not delete %s: %s", target, exc)
            raise LibraryError("Could not delete the folder") from exc
        return 1

    if season == "movie":
        if episode is not None and not movie_id:
            raise LibraryError("Reload the library to get a movie_id for this movie.")
        deleted = 0
        for file in _movie_files(target):
            try:
                if (
                    movie_id is not None
                    and _movie_id(target, file, file.stat()) != movie_id
                ):
                    continue
                file.unlink()
                deleted += 1
                if movie_id is not None:
                    break
            except OSError:
                pass
        if deleted == 0:
            if movie_id is not None:
                raise LibraryError(
                    "Could not delete the selected movie. It may have changed."
                )
            raise LibraryError("Nothing found to delete")
        _prune_empty(target)
        return deleted

    deleted = 0
    for file in list(target.rglob("*")):
        match = EPISODE_RE.search(file.name)
        if (
            match
            and int(match.group(1)) == int(season)
            and (episode is None or int(match.group(2)) == int(episode))
            and file.is_file()
        ):
            try:
                file.unlink()
                deleted += 1
            except OSError:
                pass

    _prune_empty(target)
    if deleted == 0:
        raise LibraryError("Nothing found to delete")
    return deleted


def _prune_empty(root):
    """Remove directories left empty after a delete, deepest first."""
    for path in sorted(root.rglob("*"), key=lambda p: len(p.parts), reverse=True):
        if path.is_dir():
            try:
                path.rmdir()
            except OSError:
                pass
    try:
        root.rmdir()
    except OSError:
        pass


# Classifying every title walks the whole library, which takes many seconds
# once a NAS has dropped its directory cache. The result is kept per location
# and only the titles whose folder changed are looked at again: new or removed
# titles change the location folder's mtime, and a finished download or a
# delete marks the location as changed. A full scan now and then still picks
# up what neither notices, such as a file copied into an existing season.
FULL_SCAN_SECONDS = 6 * 3600


class _LocationScan:
    def __init__(self):
        self.lock = threading.Lock()
        self.titles = {}  # folder name -> (folder mtime, categories)
        self.base_mtime = None
        self.scanned_at = None
        self.changed_by = None


_scans = {}
_scans_lock = threading.Lock()


def mark_changed(path, reason):
    """Have the next listing of every location at or below `path` look again."""
    path = os.path.normcase(os.path.abspath(path))
    with _scans_lock:
        for key, scan in _scans.items():
            if key == path or key.startswith(path.rstrip(os.sep) + os.sep):
                scan.changed_by = reason


def _forget_title(base, folder):
    scan = _scan_for(base)
    with scan.lock:
        scan.titles.pop(folder, None)
        scan.changed_by = "a delete"


def clear_scan_cache():
    with _scans_lock:
        _scans.clear()


def _scan_for(base):
    key = os.path.normcase(os.path.abspath(base))
    with _scans_lock:
        return _scans.setdefault(key, _LocationScan())


def _mtime(path):
    try:
        return os.stat(path).st_mtime_ns
    except OSError:
        return None


def _rescan_reason(scan, base_mtime):
    """Why the cached titles cannot be used as they are, or None when they can."""
    if scan.scanned_at is None:
        return "cache miss"
    if time.monotonic() - scan.scanned_at >= FULL_SCAN_SECONDS:
        return "expired"
    if scan.changed_by:
        return f"invalidated by {scan.changed_by}"
    if base_mtime != scan.base_mtime:
        return "invalidated by a changed folder list"
    return None


def _categories(target):
    has_series, has_movies, files = _classify(target)
    categories = [
        c for c, flag in (("series", has_series), ("movies", has_movies)) if flag
    ]
    return categories or ["series"], files


def _rescan(scan, base, lang_folder, full):
    """Classify the titles of `base` again, all of them or only changed ones.

    Returns (titles classified, files looked at).
    """
    titles = {}
    classified = files = 0
    for entry in _title_entries(base, lang_folder):
        mtime = _mtime(entry.path)
        cached = scan.titles.get(entry.name)
        if not full and cached and mtime is not None and cached[0] == mtime:
            titles[entry.name] = cached
            continue
        # A link may lead out of the library, it is not walked then
        target = _safe_child(base, entry.name) if entry.is_symlink() else entry.path
        categories, seen = _categories(target) if target else (["series"], 0)
        titles[entry.name] = (mtime, categories)
        classified += 1
        files += seen
    scan.titles = titles
    return classified, files


def _location_name(custom_path_id, lang_folder):
    name = custom_path_labels().get(custom_path_id, "Default")
    return f"{name}/{lang_folder}" if lang_folder else name


def list_titles_with_meta(custom_path_id=None, lang_folder=None):
    """Titles plus which of "series"/"movies" each one belongs to.

    A title can be both (e.g. a series with a bonus film in the same
    folder), so this is a list of categories per title, not a single value.
    """
    base = _resolve_base(custom_path_id, lang_folder)
    scan = _scan_for(base)
    with scan.lock:
        base_mtime = _mtime(base)
        reason = _rescan_reason(scan, base_mtime)
        if reason:
            started = time.monotonic()
            full = reason in ("cache miss", "expired")
            scan.changed_by = None
            classified, files = _rescan(scan, base, lang_folder, full)
            scan.base_mtime = base_mtime
            if full:
                scan.scanned_at = time.monotonic()
            logger.info(
                "Library scan %s: %d series, %d files in %.2f s (reason: %s%s)",
                _location_name(custom_path_id, lang_folder),
                len(scan.titles),
                files,
                time.monotonic() - started,
                reason,
                "" if full else f", {classified} re-read",
            )
        titles = sorted(scan.titles.items(), key=lambda item: item[0].lower())
    return [
        {"folder": folder, "categories": categories}
        for folder, (_, categories) in titles
    ]


def custom_path_labels():
    return {entry["id"]: entry["name"] for entry in db.get_custom_paths()}
