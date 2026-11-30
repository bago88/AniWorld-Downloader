"""Template paths for movie and series models."""

import os
import re
import time
from pathlib import Path

from ...config import NAMING_TEMPLATE, VIDEO_EXTENSIONS, logger
from .common import clean_title
from .numbering import (
    downloaded_episode_owners,
    episode_file_matches_source,
    season_episode_context,
    season_episode_numbers_enabled,
)

_EMPTY_METADATA = re.compile(r"\s*(?:\(\)|\[\]|\[imdbid-\])")


def numbered_episode_path(
    episode, number, *, padding=3, legacy_folders=False, legacy_none=False
):
    """Render the existing AniWorld/SerienStream template with one episode number.

    Missing metadata renders empty; legacy_none renders it as "None" like before.
    An episode handed a series folder, the copy AutoSync found on disk, keeps
    its downloads in there even when the rendered title folder would differ.
    """
    template = os.getenv("ANIWORLD_NAMING_TEMPLATE", NAMING_TEMPLATE)
    values = {
        "title": episode.series.title_cleaned,
        "year": episode.series.release_year,
        "imdbid": episode.series.imdb,
        "season": f"{episode.season.season_number:02d}",
        "episode": f"{number:0{padding}d}",
        "language": episode.selected_language,
        "resolution": getattr(episode, "_resolution", "unknown"),
    }
    missing = not legacy_none and any(v in (None, "") for v in values.values())
    if missing:
        values = {key: "" if value is None else value for key, value in values.items()}

    def render(part):
        rendered = part.format(**values)
        return _EMPTY_METADATA.sub("", rendered).strip() if missing else rendered

    folders, _, filename = template.rpartition("/")
    for key in values:
        placeholder = f"%{key}%"
        replacement = f"{{{key}}}"
        filename = filename.replace(placeholder, replacement)
        if not legacy_folders:
            folders = folders.replace(placeholder, replacement)
    parts = folders.split("/") if "/" in template else []
    base = Path(episode.selected_path)
    series_folder = getattr(episode, "series_folder", None)
    if parts:
        base = (
            Path(series_folder)
            if series_folder
            else _series_folder(base, parts[0], values, render)
        )
    folder = base.joinpath(*(render(part) for part in parts[1:]))
    if "." in filename:
        filename = filename.rsplit(".", 1)[0]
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


def _existing_series_folder(root, part, values):
    """Newest folder matching the rendered part with any years.

    Paths are rendered many times per episode, so the listing is kept briefly.
    """
    marker = "\0"
    prefix, _, suffix = part.format(**{**values, "year": marker}).partition(marker)
    pattern = re.compile(re.escape(prefix) + f"(?P<years>{_YEARS})" + re.escape(suffix))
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
