"""Shared helpers for turning the downloader's models into JSON for the UI."""

import os
import re
from urllib.parse import quote, urlparse

from ..config import LANG_KEY_MAP, LANG_LABELS, SUPPORTED_PROVIDERS
from ..extractors import provider_functions
from ..logger import get_logger
from ..models.common.numbering import (
    SITE_NUMBERS_FILE,
    EPISODE_FILE_RE,
    episode_numbers_in_name,
    site_numbered_files,
)
from . import paths

logger = get_logger(__name__)


WORKING_PROVIDERS = tuple(
    provider
    for provider in SUPPORTED_PROVIDERS
    if f"get_direct_link_from_{provider.lower()}" in provider_functions
)
_PROVIDER_BY_LOWER = {p.lower(): p for p in WORKING_PROVIDERS}


# ---------------------------------------------------------------------------
# Sites
# ---------------------------------------------------------------------------
SITE_LABELS = {
    "aniworld": "AniWorld",
    "sto": "SerienStream",
    "megakino": "MegaKino",
    "mangafire": "MangaFire",
    "htv": "Hanime",
    "hentaitv": "HentaiTV",
    "hentaihaven": "HentaiHaven",
    "kinox": "Kinox",
    "burningseries": "BurningSeries",
    "filmpalast": "FilmPalast",
    "filmo": "Filmo",
    "moflix": "Moflix",
}

# Site keys the front-end uses. Custom paths can be the default for any of them.
SITE_KEYS = tuple(SITE_LABELS)

# The order the tabs appear in on the home page, which is not the order the
# keys happen to be declared in above.
SITE_ORDER = (
    "aniworld",
    "sto",
    "burningseries",
    "megakino",
    "moflix",
    "kinox",
    "filmpalast",
    "filmo",
    "htv",
    "hentaitv",
    "hentaihaven",
    "mangafire",
)

# The home page tab each provider's titles open in
PROVIDER_SITES = {
    "AniWorld": "aniworld",
    "SerienStream": "sto",
    "MegaKino": "megakino",
    "MangaFire": "mangafire",
    "HanimeTV": "htv",
    "HentaiTV": "hentaitv",
    "HentaiHaven": "hentaihaven",
    "Kinox": "kinox",
    "BurningSeries": "burningseries",
    "FilmPalast": "filmpalast",
    "Filmo": "filmo",
    "Moflix": "moflix",
}

# These tabs start disabled because of adult content or browser verification.
SITES_OFF_BY_DEFAULT = frozenset(
    {"htv", "hentaitv", "hentaihaven", "burningseries", "kinox", "moflix"}
)

# Sites that stream from their own player instead of a hoster. Each carries one
# fixed track, so there is no language or hoster to pick in the UI.
SELF_HOSTED_LANGUAGES = {"HentaiTV": "English Sub", "HentaiHaven": "English Sub"}


def normalize_default_sites(value):
    """Validate a default_sites value into a clean CSV of known site keys."""
    raw = value if isinstance(value, (list, tuple)) else str(value or "").split(",")
    seen = []
    for item in raw:
        key = str(item).strip().lower()
        if key in SITE_KEYS and key not in seen:
            seen.append(key)
    return ",".join(seen)


# ---------------------------------------------------------------------------
# Images
# ---------------------------------------------------------------------------
def normalize_image(value):
    """Posters arrive as a string, a dict of sizes or a model object."""
    if not value:
        return ""
    if isinstance(value, str):
        return value
    if isinstance(value, dict):
        for key in ("large", "medium", "small", "url", "href", "src"):
            candidate = value.get(key)
            if isinstance(candidate, str) and candidate:
                return candidate
        for candidate in value.values():
            if isinstance(candidate, str) and candidate:
                return candidate
    return getattr(value, "url", None) or getattr(value, "href", None) or str(value)


def proxy_image(url):
    """Route posters through our own proxy so hotlink protection can't block them."""
    url = normalize_image(url)
    if not url:
        return ""
    return f"/api/proxy-image?url={quote(url, safe='')}"


def absolute_poster(poster, page_url):
    """serienstream.to returns relative poster paths, make them absolute."""
    poster = normalize_image(poster)
    if poster.startswith("/"):
        parsed = urlparse(page_url)
        return f"{parsed.scheme}://{parsed.netloc}{poster}"
    return poster


# ---------------------------------------------------------------------------
# Languages
# ---------------------------------------------------------------------------
BADGE_ORDER = ("German Dub", "German Sub", "English Dub", "English Sub")

# serienstream and friends use plain enum-keyed dicts; only serienstream
# exposes German Sub
_PLAIN_LABELS = {
    ("German", "None"): "German Dub",
    ("Japanese", "German"): "German Sub",
    ("English", "None"): "English Dub",
}


def _aniworld_label_map():
    labels = {}
    for key, (audio, subtitles) in LANG_KEY_MAP.items():
        label = LANG_LABELS.get(key)
        if label:
            labels[(audio.value, subtitles.value)] = label
    return labels


def provider_map(provider_data, drop_english_sub=False):
    """Map {language label: [provider names]} from a model's provider data."""
    if not provider_data:
        return {}

    result = {}
    if hasattr(provider_data, "_data"):
        # AniWorld exposes a ProviderData object keyed by (Audio, Subtitles)
        labels = _aniworld_label_map()
        for (audio, subtitles), providers in provider_data._data.items():
            label = labels.get((audio.value, subtitles.value))
            if not label or (drop_english_sub and label == "English Sub"):
                continue
            usable = [
                _PROVIDER_BY_LOWER[name.lower()]
                for name in providers
                if name.lower() in _PROVIDER_BY_LOWER
            ]
            if usable:
                result[label] = usable
    else:
        for (audio, subtitles), providers in provider_data.items():
            label = _PLAIN_LABELS.get((audio.value, subtitles.value))
            if not label or (drop_english_sub and label == "English Sub"):
                continue
            usable = [name for name in providers if name in WORKING_PROVIDERS]
            if usable:
                result[label] = usable
    return result


def language_labels(provider_data):
    """Ordered language badges for an episode row."""
    labels = list(provider_map(provider_data))
    order = {label: index for index, label in enumerate(BADGE_ORDER)}
    labels.sort(key=lambda label: (order.get(label, len(order)), label))
    return labels


# ---------------------------------------------------------------------------
# Downloaded episode detection
# ---------------------------------------------------------------------------
EPISODE_RE = EPISODE_FILE_RE


# clean_title strips these from a folder name, so a title still carrying them
# would never match its own folder. A test keeps the two lists in step.
FOLDER_UNSAFE = re.compile(r'[<>:"/\\|?*]')
# Hand-named libraries turn "Title: Subtitle" into "Title - Subtitle". A
# spaced dash before a year or bracket stays: that is template decoration.
# Sites mark a version in the title: "John Wick Kapitel 3 *ENGLISH*"
SITE_TAG = re.compile(r"\*[^*]*\*")
SPACED_DASH = re.compile(r"\s+[-\u2013\u2014]\s+(?=[^\d(\[{])")

# The same title reads back with straight or curly quotes depending on where
# it came from, "Ao-chan Can't Study!" against "Ao-chan Can’t Study!".
_SMART_QUOTES = str.maketrans({"‘": "'", "’": "'", "“": '"', "”": '"'})

# What the naming template appends is bracketed: "(2019)", "[imdbid-tt0409591]"
_DECORATION_OPENERS = "([{"

# A custom template may separate instead, "Naruto - 2002". That is only an
# extra when a number follows it, or "Ao-chan Can't Study! - The Movie" would
# be claimed by "Ao-chan Can't Study!".
_DECORATION_SEPARATORS = "-–—_~."


def _normalise_title(value):
    text = str(value).translate(_SMART_QUOTES)
    text = SITE_TAG.sub("", text)
    text = SPACED_DASH.sub(" ", text)
    text = FOLDER_UNSAFE.sub("", text)
    # collapse whitespace, dropping a character can leave a double space
    return " ".join(text.lower().split())


# A folder for a film series rather than a film, "Star Wars (Filmreihe)"
COLLECTION_FOLDER = re.compile(r"\((?:filmreihe|collection|sammlung)\)\s*$", re.IGNORECASE)
_ROMAN = {"i": 1, "ii": 2, "iii": 3, "iv": 4, "v": 5, "vi": 6, "vii": 7, "viii": 8, "ix": 9, "x": 10,
          "xi": 11, "xii": 12}
# Spin-offs carry "A Star Wars Story" that sites drop or move to the front
_FILLER_WORDS = {"a", "story"}
_TRAILING_DECORATION = re.compile(r"(\s*[(\[][^)\]]*[)\]])+\s*$")


def title_key(value):
    """The words of a title, order aside, for names that list them differently.

    "Star Wars: Episode VIII - Die letzten Jedi" and "Star Wars Die letzten
    Jedi" give one key, as do "Star Wars: Rogue One" and "Rogue One A Star Wars
    Story". A part number in front of a subtitle goes too, "Jurassic World 2:
    Das gefallene Königreich" is the film without it. Every other number and
    word still counts, so "Batman" is not "The Batman" and "Fast & Furious" is
    not part 7.
    """
    text = _TRAILING_DECORATION.sub("", str(value).translate(_SMART_QUOTES))
    text = SITE_TAG.sub("", text).lower().replace("&", " and ")
    written = re.findall(r"[^\W_]+", text)
    words = [str(_ROMAN.get(word, word)) for word in written]
    kept = []
    skip = False
    for index, word in enumerate(words):
        if skip:
            skip = False
            continue
        if word == "episode" and index + 1 < len(words) and words[index + 1].isdigit():
            skip = True
            continue
        # Only digits as written: "Creed III: Rocky's Legacy" is not "Creed - Rocky's Legacy"
        if 0 < index < len(words) - 1 and len(written[index]) <= 2 and written[index].isdigit():
            continue
        if word not in _FILLER_WORDS:
            kept.append(word)
    return " ".join(sorted(kept))


def _is_decoration(rest):
    """Whether what trails the title is the template's doing, not more title."""
    if not rest:
        return True
    if rest[0] in _DECORATION_OPENERS:
        return True
    if rest[0] in _DECORATION_SEPARATORS:
        tail = rest[1:].lstrip()
        return bool(tail) and (tail[0].isdigit() or tail[0] in _DECORATION_OPENERS)
    return False


def folder_matches_title(folder_name, title):
    """Whether a folder on disk holds this title.

    The folder carries whatever the naming template added, so "Naruto (2002)
    [imdbid-tt0409591]" belongs to "Naruto". Anything else trailing it is a
    different series, and punctuation counts: "K-On!!" is not "K-On!" any
    more than "Naruto Shippuden" is "Naruto".
    """
    name = _normalise_title(folder_name)
    title = _normalise_title(title)
    if not title or not name.startswith(title):
        return False
    return _is_decoration(name[len(title) :].lstrip())


def _title_folders(base, title):
    if not base.is_dir():
        return
    try:
        entries = list(base.iterdir())
    except OSError:
        return
    for entry in entries:
        if folder_matches_title(entry.name, title) and entry.is_dir():
            yield entry


def is_partial_download(path):
    return ".temp_" in path.name or path.stem.endswith((".new", ".convert", ".seg"))


def episode_files_in_folder(folder):
    """Completed video files keyed by their season and episode markers.

    A double episode file is listed under each of its episodes. A file the
    folder's numbering file names is listed under the site's number instead.
    """
    found = _episode_files_by_name(folder)
    renumbered = site_numbered_files(folder)
    if not renumbered:
        return found
    for key in list(found):
        found[key] = [file for file in found[key] if file not in renumbered]
        if not found[key]:
            del found[key]
    for file, key in renumbered.items():
        if file.is_file():
            found.setdefault(key, []).append(file)
    return found


def _episode_files_by_name(folder):
    from .library import VIDEO_EXTENSIONS

    found = {}
    for file in folder.rglob("*"):
        numbers = episode_numbers_in_name(file.name)
        if (
            not numbers
            or is_partial_download(file)
            or file.suffix.lower() not in VIDEO_EXTENSIONS
        ):
            continue
        try:
            if not file.is_file():
                continue
        except OSError:
            continue
        season, episodes = numbers
        for episode in episodes:
            found.setdefault((season, episode), []).append(file)
    return found


def _downloaded_episode_copies(series):
    """Keep each root and language copy separate while resolving numbering."""
    title = (
        getattr(series, "title_cleaned", None) or getattr(series, "title", "") or ""
    ).lower()
    if not title:
        return

    for base in paths.scan_bases():
        for folder in _title_folders(base, title):
            yield episode_files_in_folder(folder)


def downloaded_episodes(series):
    """Set of (season, episode) numbers already on disk for a series."""
    return set().union(*_downloaded_episode_copies(series))


def unreleased(season, episode):
    """The season page lists the episode without any language: it is not out yet.

    Only pages with per-episode flags can tell; without flags an episode counts
    as out.
    """
    flags = getattr(season, "episode_languages", None) or {}
    languages = flags.get(getattr(episode, "url", None))
    if languages is None:
        number = getattr(episode, "season_episode_number", None)
        if number is None:
            number = getattr(episode, "episode_number", None)
        languages = flags.get(number)
    return languages is not None and not languages


def complete_seasons(series, seasons):
    """URLs of the seasons with a file for every episode, judged by file names.

    No file is opened, so a season header can show it before its episodes load.
    An episode counts under its season index or its English-title number.
    Episodes that are not out yet are not needed.
    """
    have = downloaded_episodes(series)
    complete = set()
    for season in seasons:
        released = [e for e in season.episodes if not unreleased(season, e)]
        if season.episodes and not released:
            complete.add(season.url)
            continue
        wanted = [
            {
                (season.season_number, number)
                for number in (
                    episode.season_episode_number,
                    episode.listed_episode_number,
                )
            }
            for episode in released
        ]
        found = [keys & have for keys in wanted]
        # One file must not count for two episodes whose numbers overlap
        if found and all(found) and len(set().union(*found)) >= len(found):
            complete.add(season.url)
    return complete


def downloaded_episode_urls(series, episodes):
    """Resolve old/new file numbers per copy before merging downloaded badges."""
    from ..models.common.numbering import downloaded_episode_owners

    found = set()
    for downloaded in _downloaded_episode_copies(series):
        found.update(
            downloaded_episode_owners(episodes, downloaded, strict=False).values()
        )
    return found


# Folders inside a title folder that hold its episodes or extras, not more titles
_SEASON_FOLDER_RE = re.compile(
    r"^(?:season|staffel|specials?|extras?|featurettes?)\b", re.IGNORECASE
)
# How deep movies are looked for below a title folder, as in
# "Marvel/Other Marvel films/Deadpool (2016).mkv"
TITLE_FOLDER_DEPTH = 2


def _skipped(name):
    return name.startswith((".", "@", "#"))


def _movie_files_below(folder, depth, names, video_extensions):
    """Movies kept inside a collection folder: video files that are no episodes."""
    try:
        with os.scandir(folder) as entries:
            entries = list(entries)
    except OSError:
        return
    for entry in entries:
        if _skipped(entry.name):
            continue
        try:
            is_dir = entry.is_dir()
        except OSError:
            continue
        if is_dir:
            if depth > 1 and not _SEASON_FOLDER_RE.match(entry.name):
                _movie_files_below(entry.path, depth - 1, names, video_extensions)
            continue
        stem, extension = os.path.splitext(entry.name)
        if extension.lower() in video_extensions and not EPISODE_FILE_RE.search(stem):
            names.add(stem)


def library_title_names():
    """Every title name in the library roots: title folders, movies kept as a
    single file, and movies inside collection folders."""
    from .library import VIDEO_EXTENSIONS

    names = set()
    for base in paths.scan_bases():
        try:
            with os.scandir(base) as entries:
                entries = list(entries)
        except OSError:
            continue
        for entry in entries:
            if _skipped(entry.name):
                continue
            try:
                is_dir = entry.is_dir()
            except OSError:
                continue
            if is_dir:
                names.add(entry.name)
                _movie_files_below(
                    entry.path, TITLE_FOLDER_DEPTH, names, VIDEO_EXTENSIONS
                )
            elif os.path.splitext(entry.name)[1].lower() in VIDEO_EXTENSIONS:
                names.add(os.path.splitext(entry.name)[0])
    return names


def owned_title_names():
    """Title names on disk plus the names Jellyfin knows for its movies and
    series, original titles included: "John Wick - Kapitel 2" on disk then
    also covers a site listing "John Wick: Chapter 2"."""
    from . import jellyfin

    names = library_title_names() | set(jellyfin.library_titles())
    # "Star Wars (Filmreihe)" holds films, it is none: it would mark "Star Wars"
    return {name for name in names if not COLLECTION_FOLDER.search(name)}


def downloaded_folder_names():
    """Title names present in any download root, used for the 'downloaded' badge."""
    return sorted(owned_title_names())


def mangafire_format():
    return os.environ.get("ANIWORLD_MANGAFIRE_FORMAT", "jpg")
