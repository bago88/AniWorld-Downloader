"""Template paths for movie and series models."""

import os
import re
import threading
import time
from collections import Counter
from contextlib import contextmanager
from pathlib import Path

from ...config import NAMING_TEMPLATE, logger
from .common import clean_title
from .numbering import (
    downloaded_episode_owners,
    episode_file_matches_source,
    season_episode_context,
    season_episode_numbers_enabled,
)


def _template_values(episode, number, padding=3):
    return {
        "title": episode.series.title_cleaned,
        "year": episode.series.release_year,
        "imdbid": episode.series.imdb,
        "season": f"{episode.season.season_number:02d}",
        "episode": f"{number:0{padding}d}",
        "language": episode.selected_language,
        "resolution": getattr(episode, "_resolution", "unknown"),
    }


def numbered_episode_path(episode, number, *, padding=3, legacy_folders=False):
    """Render the existing AniWorld/SerienStream template with one episode number."""
    template = os.getenv("ANIWORLD_NAMING_TEMPLATE", NAMING_TEMPLATE)
    values = _template_values(episode, number, padding)
    folders, _, filename = template.rpartition("/")
    for key in values:
        placeholder = f"%{key}%"
        replacement = f"{{{key}}}"
        filename = filename.replace(placeholder, replacement)
        if not legacy_folders:
            folders = folders.replace(placeholder, replacement)
    parts = folders.split("/") if "/" in template else []
    base = Path(episode.selected_path)
    if parts:
        base = _series_folder(base, parts[0], values)
    folder = base / parts[1].format(**values) if len(parts) > 1 else base
    if "." in filename:
        filename = filename.rsplit(".", 1)[0]
    return base, folder / f"{filename.format(**values)}.{episode._file_extension}"


_YEARS = r"\d{4}(?:-\d{4})?"
_FOLDER_CACHE_SECONDS = 30
_FOLDER_CACHE_LIMIT = 256
_folder_cache = {}


def _series_folder(root, part, values):
    """The rendered series folder, or the one this series already has on disk.

    The year span in the default template grows while a series airs, so a new
    episode would otherwise start a second folder next to the first one. A
    folder is reused when it differs from the rendered one only in its years
    and the series has an IMDb id to tell it apart from a same-titled one.
    """
    rendered = root / part.format(**values)
    if not values["imdbid"] or "{imdbid}" not in part or "{year}" not in part:
        return rendered
    try:
        if rendered.is_dir():
            return rendered
        return _existing_series_folder(root, part, values) or rendered
    except OSError:
        return rendered


def _series_pattern(part, values):
    """The rendered folder name with any years in place of the year range."""
    prefix, _, suffix = part.format(**{**values, "year": "{year}"}).partition("{year}")
    return re.compile(re.escape(prefix) + f"(?P<years>{_YEARS})" + re.escape(suffix))


def _existing_series_folder(root, part, values):
    """Newest folder matching the rendered part with any years.

    Paths are rendered many times per episode, so the listing is kept briefly.
    """
    pattern = _series_pattern(part, values)
    key = (str(root), pattern.pattern)
    now = time.monotonic()
    listed_at, found = _folder_cache.get(key, (None, None))
    fresh = listed_at is not None and now - listed_at < _FOLDER_CACHE_SECONDS
    if fresh and (found is None or found.is_dir()):
        return found
    matches = sorted(
        (
            entry
            for entry in root.iterdir()
            if pattern.fullmatch(entry.name) and entry.is_dir()
        ),
        key=lambda entry: _year_span(pattern.fullmatch(entry.name)["years"]),
    )
    if len(matches) > 1:
        logger.warning(
            "%d folders for one series, saving into the newest: %s",
            len(matches),
            matches[-1].name,
        )
    found = matches[-1] if matches else None
    if len(_folder_cache) >= _FOLDER_CACHE_LIMIT:
        _folder_cache.clear()
    _folder_cache[key] = (now, found)
    return found


def _year_span(years):
    """(end, start) of a year range, so the latest end sorts last."""
    start, _, end = years.partition("-")
    return int(end or start), int(start)


def legacy_numbered_episode_paths(episode):
    """Yield the paths rendered before percent placeholders worked in folders."""
    template = os.getenv("ANIWORLD_NAMING_TEMPLATE", NAMING_TEMPLATE)
    if "%" not in template.rpartition("/")[0]:
        return
    for number in dict.fromkeys(
        (episode.episode_number, episode.season_episode_number)
    ):
        for padding in (3, 2):
            legacy = numbered_episode_path(
                episode, number, padding=padding, legacy_folders=True
            )
            if legacy != numbered_episode_path(episode, number, padding=padding):
                yield legacy


def existing_numbered_episode_path(episode):
    """Keep using existing downloads at their seasonal or legacy template paths."""
    seasonal = episode.season_episode_number
    preferred = seasonal if season_episode_numbers_enabled() else episode.episode_number
    base, path = numbered_episode_path(episode, preferred)
    candidates = [
        (number, *numbered_episode_path(episode, number, padding=padding))
        for number in dict.fromkeys((episode.episode_number, seasonal))
        for padding in (3, 2)
    ]
    existing = [entry for entry in candidates if entry[2].is_file()]
    if existing:
        episodes = season_episode_context(episode)
        numbers = {
            number
            for entry in episodes
            for number in (entry.episode_number, entry.season_episode_number)
        }
        have = {}
        for number in numbers:
            files = {
                numbered_episode_path(episode, number, padding=padding)[1]
                for padding in (3, 2)
            }
            have[episode.season.season_number, number] = [
                file for file in files if file.is_file()
            ]
        owners = downloaded_episode_owners(episodes, have)
        for _, candidate_base, candidate in existing:
            if owners.get(candidate) == episode.url:
                return candidate_base, candidate
    # Literal folders could be shared across series, so numbering alone is unsafe.
    for candidate_base, candidate in legacy_numbered_episode_paths(episode):
        if candidate.is_file() and episode_file_matches_source(candidate, episode.url):
            return candidate_base, candidate
    if any(number == preferred for number, _, _ in existing):
        raise ValueError(f"Episode path belongs to a different episode: {path}")
    return base, path


def template_path(root, template, values, *, is_series, movie_folder=True):
    """Format all path components, keeping metadata inside each component."""
    for key in values:
        template = template.replace(f"%{key}%", f"{{{key}}}")
    values = {key: clean_title(str(value or "")) for key, value in values.items()}
    parts = template.split("/")
    if not is_series:
        parts = [part for part in parts[:-1] if "{season}" not in part] + parts[-1:]
        parts[-1] = parts[-1].replace("{title} S{season}E{episode}", "{title} ({year})")
        parts[-1] = parts[-1].replace("S{season}E{episode}", "")
        if not movie_folder:
            parts = parts[-1:]
    formatted = []
    for part in parts:
        part = part.format(**values)
        part = re.sub(r"\s*\[imdbid-\]\s*", " ", part)
        part = part.replace("()", "")
        part = clean_title(part)
        part = re.sub(r"\s+", " ", part).strip(" .")
        if part in {"", ".", ".."}:
            continue
        formatted.append(part)
    if not formatted:
        raise ValueError("Naming template does not produce a filename")
    path = Path(root).expanduser().joinpath(*formatted)
    return path if Path(parts[-1]).suffix else Path(f"{path}.mkv")


UPDATE_FOLDER_YEARS_ENV = "ANIWORLD_UPDATE_FOLDER_YEARS"
_PARTIAL_MARKERS = (".temp_", ".hls_", ".hlswork", ".hanime_hls")
_PARTIAL_STEMS = (".new", ".convert", ".seg")
_folders_in_use = Counter()
_folders_lock = threading.Lock()


def update_folder_years_enabled():
    """Opt-in: rename a series folder whose year range went stale."""
    return os.getenv(UPDATE_FOLDER_YEARS_ENV) == "1"


@contextmanager
def series_folder_for_download(episode):
    """Hold the series folder for one download, renaming it first if it is stale.

    The rename only happens here, right before something is saved, and never
    while another download of this process is writing into the folder.
    """
    with _folders_lock:
        if _rename_stale_series_folder(episode):
            # The episode remembered its paths under the old name
            episode.selected_path = episode.selected_path
        # Other sites share this download path without a series folder
        folder = getattr(episode, "_base_folder", None)
        folder = str(folder) if folder else None
        if folder:
            _folders_in_use[folder] += 1
    try:
        yield
    finally:
        if folder:
            with _folders_lock:
                _folders_in_use[folder] -= 1
                if not _folders_in_use[folder]:
                    del _folders_in_use[folder]


def _rename_stale_series_folder(episode):
    template = os.getenv("ANIWORLD_NAMING_TEMPLATE", NAMING_TEMPLATE)
    # Only AniWorld and SerienStream episodes render this series template
    if (
        not update_folder_years_enabled()
        or "/" not in template
        or not hasattr(episode, "season_episode_number")
    ):
        return False
    part = template.rpartition("/")[0].split("/")[0]
    for key in ("title", "year", "imdbid", "language"):
        part = part.replace(f"%{key}%", f"{{{key}}}")
    values = _template_values(episode, 1)
    if not values["imdbid"] or "{imdbid}" not in part or "{year}" not in part:
        return False
    root = Path(episode.selected_path)
    rendered = root / part.format(**values)
    try:
        if rendered.exists():
            return False
        _folder_cache.clear()
        existing = _existing_series_folder(root, part, values)
        if existing is None or str(existing) in _folders_in_use:
            return False
        years = _series_pattern(part, values).fullmatch(existing.name)["years"]
        if not _extends(years, str(values["year"])) or _has_unfinished_download(
            existing
        ):
            return False
        existing.rename(rendered)
    except OSError as exc:
        logger.warning("Could not rename the folder for %s: %s", rendered.name, exc)
        return False
    finally:
        _folder_cache.clear()
    logger.info("Renamed series folder %s to %s", existing.name, rendered.name)
    return True


def _extends(old, new):
    """Whether the new year range starts the same and ends later."""
    old_start, _, old_end = old.partition("-")
    new_start, _, new_end = new.partition("-")
    return old_start == new_start and (new_end or new_start) > (old_end or old_start)


def _has_unfinished_download(folder):
    return any(
        any(marker in path.name for marker in _PARTIAL_MARKERS)
        or path.stem.endswith(_PARTIAL_STEMS)
        for path in folder.rglob("*")
    )
