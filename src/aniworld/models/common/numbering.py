"""English episode markers used by AniWorld and SerienStream."""

import json
import os
import re
import sqlite3
import threading
import time
from collections import defaultdict
from collections.abc import Mapping
from concurrent.futures import ThreadPoolExecutor
from contextlib import suppress
from functools import lru_cache
from pathlib import Path
from typing import NamedTuple
from urllib.parse import urlsplit

import ffmpeg

from ...config import ANIWORLD_CONFIG_DIR, is_sto_host, logger

EPISODE_URL_PREFIX = "aniworld_episode_url="
SEASON_EPISODE_NUMBERS_ENV = "ANIWORLD_SEASON_EPISODE_NUMBERS"
_UNREADABLE_SOURCE = object()

_EPISODE_MARKER = re.compile(
    r"\[\s*(?:JP\s+)?Episode\s+([0-9]+)\s*\]|^\s*(?:JP\s+)?Episode\s+([0-9]+)\s*$",
    re.IGNORECASE,
)

# Matched on the filename rather than the naming template so files keep being
# recognised after the template changes. A double episode, "S03E021-E022",
# "S02E11-12" or "S01E01E02", names its last episode too.
EPISODE_FILE_RE = re.compile(
    r"S(\d{2,})E(\d{2,})(?:(?:-E?|E)(\d{2,}))?(?!\d)", re.IGNORECASE
)
# A wider span is more likely a year or a resolution than a multi-episode file
MAX_EPISODES_PER_FILE = 4


def episode_numbers_in_name(name):
    """(season, episode numbers) a file name stands for, or None."""
    match = EPISODE_FILE_RE.search(name)
    if not match:
        return None
    season, first = int(match[1]), int(match[2])
    last = int(match[3]) if match[3] else first
    if not first < last < first + MAX_EPISODES_PER_FILE:
        last = first
    return season, range(first, last + 1)


# Written into a series folder when files are numbered for the media server:
# {"0": {"13": "Season 00/One Piece S00E33 - Film Gold.mkv"}} says the file
# holds AniWorld's season 0 episode 13 whatever number its name carries.
SITE_NUMBERS_FILE = ".aniworld-specials.json"


def site_numbered_files(folder):
    """{file path: (season, episode)} from the folder's numbering file."""
    try:
        raw = json.loads((folder / SITE_NUMBERS_FILE).read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}
    numbers = {}
    if not isinstance(raw, dict):
        return numbers
    for season, episodes in raw.items():
        if not isinstance(episodes, dict):
            continue
        for episode, relative in episodes.items():
            try:
                key = (int(season), int(episode))
            except (TypeError, ValueError):
                continue
            if isinstance(relative, str):
                numbers[folder / relative] = key
    return numbers


def site_numbered_file(episode_path, season, episode):
    """The file a numbering file beside the episode's folders gives this episode."""
    for folder in (episode_path.parent, episode_path.parent.parent):
        for file, key in site_numbered_files(folder).items():
            if key == (season, episode) and file.is_file():
                return file
    return None


def is_multi_episode_file(path):
    found = episode_numbers_in_name(Path(path).name)
    return found is not None and len(found[1]) > 1


class EpisodeInFile(NamedTuple):
    """Owner key of one episode inside a multi-episode file."""

    path: Path
    season: int
    number: int


def season_episode_numbers_enabled():
    """Opt-in: keep the site's per-season index instead of title markers."""
    return os.environ.get(SEASON_EPISODE_NUMBERS_ENV, "0") == "1"


def episode_number_from_title(title):
    """Read an explicit marker, never an unrelated number in a title."""
    numbers = {
        int(marked or standalone)
        for marked, standalone in _EPISODE_MARKER.findall(title or "")
    }
    if len(numbers) == 1:
        number = numbers.pop()
        if number > 0:
            return number
    return None


def episode_url_from_file(path):
    """Read source metadata again only when the local file changes."""
    source = _episode_source(path)
    return None if source is _UNREADABLE_SOURCE else source


def _file_signature(path):
    """What has to stay the same for a stored tag to still be valid.

    The device number and ctime are left out on purpose: a NAS share or btrfs
    subvolume gets a new device number on every mount, and a chown or chmod
    bumps ctime, yet neither changes the tags inside the file. Rewriting the
    tags changes the mtime, and a different file moved into place brings its
    own inode.
    """
    stat = path.stat()
    return f"{stat.st_ino}:{stat.st_mtime_ns}:{stat.st_size}"


def _same_signature(stored, signature):
    """Also accept rows written before the device and ctime were dropped."""
    if stored == signature:
        return True
    parts = stored.split(":")
    return len(parts) == 5 and ":".join([parts[1], *parts[3:]]) == signature


def _episode_source(path):
    path = Path(path)
    try:
        return _read_episode_url(path, _file_signature(path))
    except (ffmpeg.Error, OSError):
        # The next read can retry a failed probe even if the file has not changed.
        return _UNREADABLE_SOURCE


class _SourceStore:
    """Source tags already read, kept across restarts in a small SQLite file.

    Reading a tag runs ffprobe, which takes a noticeable moment per file on
    slow storage. A row only answers while the file identity and stat data match.
    Without a usable file the store stays empty and every tag is probed.
    """

    _RETRY_SECONDS = 60

    def __init__(self, path):
        self.path = path
        self._lock = threading.Lock()
        self._connection = None
        self._retry_at = 0.0

    def _connect(self):
        if self._connection is None and time.monotonic() >= self._retry_at:
            # This cache is optional, so contention should fall back quickly.
            self._connection = sqlite3.connect(
                self.path, timeout=0.1, check_same_thread=False
            )
            self._connection.execute("PRAGMA journal_mode=WAL")
            # Losing the last rows on a power cut only means probing again.
            self._connection.execute("PRAGMA synchronous=NORMAL")
            # The earlier cache did not record file identity.
            self._connection.execute(
                "CREATE TABLE IF NOT EXISTS sources_v2 (path BLOB PRIMARY KEY,"
                " signature TEXT NOT NULL, url TEXT)"
            )
        return self._connection

    def _execute(self, sql, params):
        with self._lock:
            try:
                connection = self._connect()
                if connection is None:
                    return None
                with connection:
                    return connection.execute(sql, params).fetchone()
            except sqlite3.Error as exc:
                self._retry_at = time.monotonic() + self._RETRY_SECONDS
                connection, self._connection = self._connection, None
                if connection is not None:
                    with suppress(sqlite3.Error):
                        connection.close()
                logger.debug(
                    "Episode source store unavailable at %s: %s", self.path, exc
                )
                return None

    def get(self, path, signature):
        """The stored row, ``(url,)`` with url None for an untagged file, or None."""
        row = self._execute(
            "SELECT signature, url FROM sources_v2 WHERE path = ?",
            (os.fsencode(path),),
        )
        if row is None or not _same_signature(row[0], signature):
            return None
        return (row[1],)

    def put(self, path, signature, url):
        self._execute(
            "INSERT OR REPLACE INTO sources_v2 VALUES (?, ?, ?)",
            (os.fsencode(path), signature, url),
        )


_sources = _SourceStore(ANIWORLD_CONFIG_DIR / "episode-sources.db")


@lru_cache(maxsize=2048)
def _read_episode_url(path, signature):
    row = _sources.get(path, signature)
    if row is not None:
        return row[0]
    tags = ffmpeg.probe(path).get("format", {}).get("tags", {})
    if _file_signature(path) != signature:
        raise OSError("Episode file changed while reading its source metadata")
    url = _source_from_tags(tags)
    _sources.put(path, signature, url)
    return url


def _source_from_tags(tags):
    for key, value in tags.items():
        if (
            key.lower() == "comment"
            and isinstance(value, str)
            and value.startswith(EPISODE_URL_PREFIX)
        ):
            return value.removeprefix(EPISODE_URL_PREFIX)
    return None


def _episode_identity(url):
    try:
        parsed = urlsplit(url)
    except ValueError:
        return None
    host = "serienstream" if is_sto_host(url) else parsed.hostname
    return host, parsed.path.rstrip("/")


_SOURCE_READERS = 4
_reader_pool = None
_reader_pool_lock = threading.Lock()


def _read_sources(files):
    """Source URL per file, probing uncached files a few at a time."""
    global _reader_pool
    with _reader_pool_lock:
        if _reader_pool is None:
            _reader_pool = ThreadPoolExecutor(
                _SOURCE_READERS, thread_name_prefix="episode-source"
            )
    files = list(dict.fromkeys(files))
    return dict(zip(files, _reader_pool.map(_episode_source, files)))


def episode_file_matches_source(path, url):
    """Check a recorded source URL, including SerienStream's mirror domains."""
    source = episode_url_from_file(path)
    return bool(source and _episode_identity(source) == _episode_identity(url))


def downloaded_episode_owners(
    episodes, downloaded, *, strict=True, ambiguous_urls=None
):
    """Match source tags first, optionally collecting ambiguous URLs without guessing.

    A multi-episode file is listed under each of its episodes and owns all of
    them by its name, keyed by EpisodeInFile, as its tag can name only one.
    """
    episodes = list(episodes)
    use_sources = any(hasattr(episode, "season_episode_number") for episode in episodes)
    identities = {_episode_identity(episode.url): episode.url for episode in episodes}
    candidates = defaultdict(set)
    seasonal = {}
    for episode in episodes:
        season = episode.season.season_number
        seasonal[
            season, getattr(episode, "season_episode_number", episode.episode_number)
        ] = episode.url
        for number in {
            episode.episode_number,
            getattr(episode, "season_episode_number", episode.episode_number),
        }:
            candidates[season, number].add(episode.url)

    owners = {}
    seasons = {season for season, _ in candidates}
    files_by_key = {
        key: list(downloaded[key]) if isinstance(downloaded, Mapping) else [key]
        for key in downloaded
        if key[0] in seasons
    }
    paths = [
        f
        for files in files_by_key.values()
        for f in files
        if isinstance(f, Path) and not is_multi_episode_file(f)
    ]
    sources = _read_sources(paths) if use_sources and paths else {}
    for key, files in files_by_key.items():
        urls = candidates.get(key, set())
        for file in files:
            if isinstance(file, Path) and is_multi_episode_file(file):
                file = EpisodeInFile(file, *key)
            source = sources.get(file)
            if source is _UNREADABLE_SOURCE:
                # Filename fallback is safe for writes only after a successful probe.
                if strict:
                    continue
            elif source:
                url = identities.get(_episode_identity(source))
                if url is not None:
                    owners[file] = url
                continue
            if not urls:
                continue
            matches = urls
            if len(matches) != 1:
                season, number = key
                if not strict:
                    if ambiguous_urls is not None:
                        ambiguous_urls.update(matches)
                        continue
                    # Read-only callers fall back to the pre-English seasonal naming.
                    logger.warning(
                        "Ambiguous episode numbering at S%02dE%03d without source "
                        "metadata, assuming the seasonal index: %s",
                        season,
                        number,
                        file,
                    )
                    if key in seasonal:
                        owners[file] = seasonal[key]
                    continue
                raise ValueError(
                    f"Ambiguous episode numbering at S{season:02d}E{number:03d}: "
                    "the file could be a seasonal or English-title episode number "
                    "and has no matching source metadata. Check this file before retrying."
                )
            url = next(iter(matches))
            if file in owners and owners[file] != url:
                raise ValueError(f"Episode path matches multiple episodes: {file}")
            owners[file] = url
    return owners


def episode_is_downloaded(episode, downloaded, *, ambiguous_urls=None):
    """Recognise old and new names, resolving overlaps against the season list."""
    season = episode.season.season_number
    if not any(sn == season for sn, _ in downloaded):
        return False
    episodes = season_episode_context(episode)
    owners = downloaded_episode_owners(
        episodes, downloaded, strict=False, ambiguous_urls=ambiguous_urls
    )
    return episode.url in owners.values()


def season_episode_context(episode):
    """Include direct/feed entries even if the season listing is not updated yet."""
    return [
        entry
        for entry in getattr(episode.season, "episodes", ())
        if entry.url != episode.url
    ] + [episode]
