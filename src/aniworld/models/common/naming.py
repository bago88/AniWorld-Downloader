"""Template paths for movie and series models."""

import os
import re
import threading
import time
from collections import Counter
from pathlib import Path
from typing import NamedTuple

from ...config import NAMING_TEMPLATE, VIDEO_EXTENSIONS, logger
from .common import _reset_naming_cache, clean_title
from .numbering import (
    EPISODE_FILE_RE,
    downloaded_episode_owners,
    episode_file_matches_source,
    episode_numbers_in_name,
    season_episode_context,
    season_episode_numbers_enabled,
)

_EMPTY_METADATA = re.compile(r"\s*(?:\(\)|\[\]|\[imdbid-\])")


def unquote_template(template):
    if len(template) >= 2 and template[0] in "\"'" and template[-1] == template[0]:
        return template[1:-1]
    return template


def naming_template():
    return unquote_template(os.getenv("ANIWORLD_NAMING_TEMPLATE", NAMING_TEMPLATE))


def split_template_extension(template):
    stem, dot, extension = template.rpartition(".")
    if dot and "/" not in extension and stem.rpartition("/")[2]:
        return stem, extension.strip()
    return template, ""


def naming_extension():
    return split_template_extension(naming_template())[1] or "mkv"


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


def _braced(text, keys):
    """Turn %key% placeholders into {key} format fields."""
    for key in keys:
        text = text.replace(f"%{key}%", f"{{{key}}}")
    return text


def numbered_episode_path(
    episode, number, *, padding=3, legacy_folders=False, legacy_none=False
):
    """Render the existing AniWorld/SerienStream template with one episode number.

    Missing metadata renders empty; legacy_none renders it as "None" like before.
    An episode handed a series folder, the copy AutoSync found on disk, keeps
    its downloads in there even when the rendered title folder would differ,
    unless that folder is gone, e.g. renamed for a newer year range.
    """
    template = naming_template()
    values = _template_values(episode, number, padding)
    missing = not legacy_none and any(v in (None, "") for v in values.values())
    if missing:
        values = {key: "" if value is None else value for key, value in values.items()}

    def render(part):
        rendered = part.format(**values)
        return _EMPTY_METADATA.sub("", rendered).strip() if missing else rendered

    folders, _, filename = template.rpartition("/")
    filename = _braced(filename, values)
    if not legacy_folders:
        folders = _braced(folders, values)
    parts = folders.split("/") if "/" in template else []
    base = Path(episode.selected_path)
    series_folder = getattr(episode, "series_folder", None)
    if parts:
        base = (
            Path(series_folder)
            if series_folder and Path(series_folder).is_dir()
            else _series_folder(base, parts[0], values, render)
        )
    folder = base.joinpath(*(render(part) for part in parts[1:]))
    filename, _ = split_template_extension(filename)
    return base, folder / f"{render(filename)}.{episode._file_extension}"


_YEARS = r"\d{4}(?:-\d{4})?"
_FOLDER_CACHE_SECONDS = 30
_FOLDER_CACHE_LIMIT = 256
_folder_cache = {}


def _series_folder(root, part, values, render):
    """The rendered series folder, or the one this series already has on disk.

    The year span in the default template grows while a series airs, so a new
    episode would otherwise start a second folder next to the first one. A
    folder is reused when it differs from the rendered one only in its years
    and the series has an IMDb id to tell it apart from a same-titled one.
    """
    rendered = root / render(part)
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
    template = naming_template()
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


def _numbered_variants(episode, number):
    """(base, path) pairs an existing download of one number may use."""
    return dict.fromkeys(
        numbered_episode_path(episode, number, padding=padding, legacy_none=legacy)
        for legacy in (False, True)
        for padding in (3, 2)
    )


def _existing_video(path):
    """The file at path, or the same episode saved with another video extension."""
    if path.is_file():
        return path
    if not path.parent.is_dir():
        return None
    others = (path.with_suffix(extension) for extension in VIDEO_EXTENSIONS)
    return next((other for other in others if other.is_file()), None)


def existing_numbered_episode_path(episode):
    """Keep using existing downloads at their seasonal or legacy template paths."""
    seasonal = episode.season_episode_number
    preferred = seasonal if season_episode_numbers_enabled() else episode.episode_number
    base, path = numbered_episode_path(episode, preferred)
    candidates = [
        (number, *paths)
        for number in dict.fromkeys((episode.episode_number, seasonal))
        for paths in _numbered_variants(episode, number)
    ]
    existing = [
        (number, candidate_base, found)
        for number, candidate_base, candidate in candidates
        if (found := _existing_video(candidate))
    ]
    if existing:
        episodes = season_episode_context(episode)
        numbers = {
            number
            for entry in episodes
            for number in (entry.episode_number, entry.season_episode_number)
        }
        have = {}
        for number in numbers:
            files = {path for _, path in _numbered_variants(episode, number)}
            have[episode.season.season_number, number] = [
                found for file in files if (found := _existing_video(file))
            ]
        owners = downloaded_episode_owners(episodes, have)
        for _, candidate_base, candidate in existing:
            if owners.get(candidate) == episode.url:
                return candidate_base, candidate
    # Literal folders could be shared across series, so numbering alone is unsafe.
    for candidate_base, candidate in legacy_numbered_episode_paths(episode):
        found = _existing_video(candidate)
        if found and episode_file_matches_source(found, episode.url):
            return candidate_base, found
    if any(number == preferred for number, _, _ in existing):
        raise ValueError(
            f"Episode path belongs to a different episode or could not be verified: {path}"
        )
    return base, path


def covering_multi_episode_file(episode_path):
    """A double-episode file next to episode_path that already holds its episode.

    Only a file named like this episode up to its SxxExx marker counts, so a
    flat download folder shared by several series cannot cover it.
    """
    episode_path = Path(episode_path)
    wanted = episode_numbers_in_name(episode_path.name)
    if wanted is None:
        return None
    season, (number, *_) = wanted
    prefix = _name_before_marker(episode_path.name)
    try:
        files = sorted(episode_path.parent.iterdir())
    except OSError:
        return None
    for file in files:
        found = episode_numbers_in_name(file.name)
        if (
            found
            and len(found[1]) > 1
            and found[0] == season
            and number in found[1]
            and _name_before_marker(file.name) == prefix
            and file.suffix.lower() in VIDEO_EXTENSIONS
            and not _is_partial(file)
            and file.is_file()
        ):
            return file
    return None


def _name_before_marker(name):
    return name[: EPISODE_FILE_RE.search(name).start()].strip().casefold()


def template_path(root, template, values, *, is_series, movie_folder=True):
    """Format all path components, keeping metadata inside each component."""
    template = _braced(unquote_template(template), values)
    values = {key: clean_title(str(value or "")) for key, value in values.items()}
    parts = template.split("/")
    if not is_series:
        parts = [part for part in parts[:-1] if "{season}" not in part] + parts[-1:]
        parts[-1] = parts[-1].replace("{title} S{season}E{episode}", "{title} ({year})")
        parts[-1] = parts[-1].replace("S{season}E{episode}", "")
        if not movie_folder:
            parts = parts[-1:]
    stem, extension = split_template_extension(parts[-1])
    if extension:
        parts[-1] = f"{stem}.{extension}"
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
    return path if extension else Path(f"{path}.mkv")


UPDATE_FOLDER_YEARS_ENV = "ANIWORLD_UPDATE_FOLDER_YEARS"
_PARTIAL_MARKERS = (".temp_", ".hls_", ".hlswork", ".hanime_hls")
_PARTIAL_STEMS = (".new", ".convert", ".seg")
_series_in_download = Counter()
_series_lock = threading.Lock()


def update_folder_years_enabled():
    """Opt-in: rename a series folder whose year range went stale."""
    return os.getenv(UPDATE_FOLDER_YEARS_ENV) == "1"


class SeriesFolderHold:
    """Keeps the series folder of one download from being renamed by another.

    A download calls hold() at the start of every attempt, before it looks at
    what is on disk, and update_years() once it is sure to save something.
    """

    def __init__(self, episode):
        self.episode = episode
        self.series = None

    def __enter__(self):
        return self

    def __exit__(self, *exc_info):
        if self.series is None:
            return
        with _series_lock:
            _series_in_download[self.series.key] -= 1
            if not _series_in_download[self.series.key]:
                del _series_in_download[self.series.key]

    def hold(self):
        if self.series is None:
            series = _renamable_series(self.episode)
            if series is None:
                return
            with _series_lock:
                _series_in_download[series.key] += 1
            self.series = series
        # Another download may have renamed the folder this episode remembered
        if not Path(self.episode._base_folder).is_dir():
            _reset_naming_cache(self.episode)

    def update_years(self):
        if self.series is None:
            return
        with _series_lock:
            if _series_in_download[self.series.key] > 1:
                return
            renamed = _rename_stale_series_folder(self.series)
        if renamed:
            _reset_naming_cache(self.episode)


class _Series(NamedTuple):
    root: Path
    part: str
    values: dict
    key: tuple


def _renamable_series(episode):
    """The series folder parts of an AniWorld or SerienStream episode."""
    template = naming_template()
    if (
        not update_folder_years_enabled()
        or "/" not in template
        or not hasattr(episode, "season_episode_number")
    ):
        return None
    values = _template_values(episode, 1)
    part = _braced(template.rpartition("/")[0], values).split("/")[0]
    if not values["imdbid"] or "{imdbid}" not in part or "{year}" not in part:
        return None
    root = Path(episode.selected_path)
    pattern = _series_pattern(part, values)
    key = (os.path.normcase(os.path.realpath(root)), pattern.pattern)
    return _Series(root, part, values, key)


def _rename_stale_series_folder(series):
    rendered = series.root / series.part.format(**series.values)
    try:
        if rendered.exists():
            return False
        _folder_cache.clear()
        existing = _existing_series_folder(series.root, series.part, series.values)
        if existing is None:
            return False
        years = _series_pattern(series.part, series.values).fullmatch(existing.name)
        if not _extends(years["years"], str(series.values["year"])):
            return False
        if _has_unfinished_download(existing):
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
    if not re.fullmatch(_YEARS, new):
        return False
    old_end, old_start = _year_span(old)
    new_end, new_start = _year_span(new)
    return old_start == new_start and new_end > old_end


def _is_partial(path):
    return any(marker in path.name for marker in _PARTIAL_MARKERS) or (
        path.stem.endswith(_PARTIAL_STEMS)
    )


def _has_unfinished_download(folder):
    return any(_is_partial(path) for path in folder.rglob("*"))
