"""Talk to a Jellyfin server about the library.

Two things, both off unless ANIWORLD_JELLYFIN=1 and a URL and API key are set:

``folders_finished(folders)``
    Called by the worker after a queue item completed. Tells Jellyfin which
    series or movie folders changed (POST /Library/Media/Updated), so it rescans
    just those instead of the whole library. Sent on a background thread, best
    effort: a failure is logged and never touches the queue.

``series_progress()``
    How much of each series or movie the configured Jellyfin user has watched,
    as ``{folder_name: fraction}`` with fractions from 0.0 to 1.0. A series is
    keyed by its folder name, a movie by the folder its file is in. Read from
    GET /Users/{id}/Items and cached for 30 minutes. Returns {} when Jellyfin
    is off, not configured or not reachable, it never raises.

The downloader and Jellyfin usually see the same files under different paths,
e.g. /anime-library in this container and /Daten/Serien/Anime in Jellyfin's.
ANIWORLD_JELLYFIN_PATH_MAP translates them, as "container=jellyfin" pairs
separated by "|". A path no pair matches is used as it is.
"""

import os
import re
import threading
import time
from urllib.parse import quote, urlsplit

import niquests

from ..logger import get_logger

logger = get_logger(__name__)

TIMEOUT_SECONDS = 10
PROGRESS_SECONDS = 30 * 60
# An unreachable server is asked again sooner, but not on every page load
FAILED_PROGRESS_SECONDS = 5 * 60

PATH_MAP_SEPARATOR = "|"

_cache_lock = threading.Lock()
_user_ids = {}
_progress_cache = {}
_movies_cache = {}
_titles_cache = {}
_aired_cache = {}
# Episodes out for fewer days are left out: the sites get them a little later
AIRED_GRACE_DAYS = 14


class JellyfinError(ValueError):
    """The Jellyfin settings cannot work, so nothing is sent."""


def enabled():
    return os.environ.get("ANIWORLD_JELLYFIN", "0") == "1"


def server_url():
    return os.environ.get("ANIWORLD_JELLYFIN_URL", "").strip().rstrip("/")


def api_key():
    return os.environ.get("ANIWORLD_JELLYFIN_API_KEY", "").strip()


def username():
    return os.environ.get("ANIWORLD_JELLYFIN_USER", "").strip()


def path_map_setting():
    return os.environ.get("ANIWORLD_JELLYFIN_PATH_MAP", "").strip()


def parse_path_map(raw, strict=False):
    """Parse "container=jellyfin | container=jellyfin" into (from, to) pairs.

    A broken entry raises JellyfinError when strict, which is how the settings
    page refuses it. Otherwise it is skipped with a warning.
    """
    pairs = []
    for entry in raw.split(PATH_MAP_SEPARATOR):
        if not entry.strip():
            continue
        container, equals, jellyfin = (part.strip() for part in entry.partition("="))
        if equals and container and jellyfin:
            pairs.append((container, jellyfin))
            continue
        if strict:
            raise JellyfinError(
                'Every path mapping has to look like "/container/path=/jellyfin/path"'
            )
        logger.warning("Ignoring a Jellyfin path mapping without '=': %s", entry)
    return pairs


def _without_trailing_slash(path):
    return path.rstrip("/\\") or path[:1]


def _swap_prefix(path, old, new):
    """`path` with the folder `old` swapped for `new`, or None outside of it."""
    old, new = _without_trailing_slash(old), _without_trailing_slash(new)
    if path == old:
        return new
    if path.startswith(old) and path[len(old)] in "/\\":
        return new.rstrip("/\\") + path[len(old) :]
    return None


def to_jellyfin_path(path):
    """The path a container folder has on the Jellyfin server."""
    path = str(path)
    for container, jellyfin in _longest_first(parse_path_map(path_map_setting())):
        swapped = _swap_prefix(path, container, jellyfin)
        if swapped is not None:
            return swapped
    return path


def from_jellyfin_path(path):
    """The container path of a path Jellyfin reported."""
    path = str(path)
    pairs = [(j, c) for c, j in parse_path_map(path_map_setting())]
    for jellyfin, container in _longest_first(pairs):
        swapped = _swap_prefix(path, jellyfin, container)
        if swapped is not None:
            return swapped
    return path


def _longest_first(pairs):
    return sorted(pairs, key=lambda pair: len(pair[0]), reverse=True)


def check_url(url):
    """Raise JellyfinError unless this looks like a server address."""
    try:
        parts = urlsplit(url)
        _ = parts.port  # raises ValueError for a port that is not a number
    except ValueError:
        raise JellyfinError("The Jellyfin URL is not valid") from None
    if parts.scheme not in ("http", "https") or not parts.hostname:
        raise JellyfinError("The Jellyfin URL has to start with http:// or https://")


def _settings():
    url, key = server_url(), api_key()
    if not url:
        raise JellyfinError("No Jellyfin URL is set")
    check_url(url)
    if not key:
        raise JellyfinError("No Jellyfin API key is set")
    return url, key


def _headers(key):
    return {
        "Authorization": f'MediaBrowser Token="{key}"',
        "Accept": "application/json",
    }


def _request(method, path, json=None):
    """One call to the server. Raises for a bad answer, network errors pass."""
    url, key = _settings()
    response = niquests.request(
        method,
        f"{url}{path}",
        headers=_headers(key),
        json=json,
        timeout=TIMEOUT_SECONDS,
    )
    if response.status_code >= 400:
        raise JellyfinError(f"Jellyfin answered {_status(response)}")
    return response


def _status(response):
    return f"{response.status_code} {response.reason or ''}".strip()


def _redact(text):
    key = api_key()
    return text.replace(key, "...") if key else text


# ---------------------------------------------------------------------------
# Finished folders
# ---------------------------------------------------------------------------
def _in_background(target, *args):
    threading.Thread(
        target=target, args=args, name="aniworld-jellyfin", daemon=True
    ).start()


def folders_finished(folders):
    """Ask Jellyfin to rescan these container folders, if it is set up.

    Returns at once, the request runs on its own thread. Never raises.
    """
    folders = sorted({str(folder) for folder in folders if folder})
    if not folders or not enabled():
        return
    try:
        _in_background(send_folder_updates, folders)
    except Exception as exc:
        logger.warning("Could not tell Jellyfin about new downloads: %s", exc)


def send_folder_updates(folders):
    """POST the changed folders to Jellyfin. Logs how it went, never raises."""
    paths = [to_jellyfin_path(folder) for folder in folders]
    body = {"Updates": [{"Path": path, "UpdateType": "Modified"} for path in paths]}
    try:
        _request("POST", "/Library/Media/Updated", json=body)
    except Exception as exc:
        logger.warning(
            "Could not tell Jellyfin about %s: %s", ", ".join(paths), _redact(str(exc))
        )
        return
    logger.info("Asked Jellyfin to rescan %s", ", ".join(paths))


# ---------------------------------------------------------------------------
# Watched progress
# ---------------------------------------------------------------------------
def _config_key():
    return (server_url(), api_key(), username(), path_map_setting())


def _user_id():
    name = username()
    if not name:
        raise JellyfinError("No Jellyfin user is set")
    cache_key = (server_url(), api_key(), name.casefold())
    with _cache_lock:
        if cache_key in _user_ids:
            return _user_ids[cache_key]
    users = _request("GET", "/Users").json() or []
    for user in users:
        if str(user.get("Name", "")).casefold() == name.casefold():
            with _cache_lock:
                _user_ids[cache_key] = user["Id"]
            return user["Id"]
    raise JellyfinError(f"Jellyfin has no user called {name}")


def _played_fraction(item):
    data = item.get("UserData") or {}
    if data.get("Played"):
        return 1.0
    if item.get("Type") == "Movie":
        return 0.0
    percentage = data.get("PlayedPercentage")
    if percentage is not None:
        return min(max(float(percentage) / 100, 0.0), 1.0)
    total = item.get("RecursiveItemCount")
    unplayed = data.get("UnplayedItemCount")
    if total and unplayed is not None:
        return min(max((total - unplayed) / total, 0.0), 1.0)
    return 0.0


def _folder_name(item):
    parts = [part for part in re.split(r"[\\/]", item.get("Path") or "") if part]
    if item.get("Type") == "Movie" and len(parts) > 1 and "." in parts[-1]:
        # A movie's path is its file, the library knows it by its folder
        parts = parts[:-1]
    return parts[-1] if parts else ""


def _fetch_progress():
    user_id = quote(str(_user_id()), safe="")
    response = _request(
        "GET",
        f"/Users/{user_id}/Items?IncludeItemTypes=Series,Movie&Recursive=true"
        "&Fields=Path,RecursiveItemCount&EnableUserData=true",
    )
    progress = {}
    for item in (response.json() or {}).get("Items") or []:
        name = _folder_name({**item, "Path": from_jellyfin_path(item.get("Path", ""))})
        if name:
            progress[name] = max(progress.get(name, 0.0), _played_fraction(item))
    return progress


def series_progress():
    """{folder_name: watched fraction} for the Jellyfin user. Never raises."""
    if not enabled() or not server_url() or not api_key() or not username():
        return {}
    key = _config_key()
    now = time.monotonic()
    with _cache_lock:
        cached = _progress_cache.get(key)
        if cached and cached[0] > now:
            return dict(cached[1])
    try:
        progress, lifetime = _fetch_progress(), PROGRESS_SECONDS
    except Exception as exc:
        logger.warning(
            "Could not read watched progress from Jellyfin: %s", _redact(str(exc))
        )
        progress, lifetime = {}, FAILED_PROGRESS_SECONDS
    with _cache_lock:
        _progress_cache.clear()
        _progress_cache[key] = (now + lifetime, progress)
    return dict(progress)


def _fetch_movies():
    user_id = quote(str(_user_id()), safe="")
    response = _request(
        "GET",
        f"/Users/{user_id}/Items?IncludeItemTypes=Movie&Recursive=true"
        "&Fields=Path,Genres&EnableUserData=true",
    )
    movies = []
    for item in (response.json() or {}).get("Items") or []:
        title = str(item.get("Name") or "").strip()
        if title:
            movies.append(
                {
                    "title": title,
                    "genres": [str(genre) for genre in item.get("Genres") or ()],
                    "watched": _played_fraction(item),
                }
            )
    return movies


def library_movies():
    """[{title, genres, watched}] of the Jellyfin user's movies. Never raises.

    Empty when the integration is off, not set up or the server is unreachable.
    """
    if not enabled() or not server_url() or not api_key() or not username():
        return []
    key = ("movies", *_config_key())
    now = time.monotonic()
    with _cache_lock:
        cached = _movies_cache.get(key)
        if cached and cached[0] > now:
            return list(cached[1])
    try:
        movies, lifetime = _fetch_movies(), PROGRESS_SECONDS
    except Exception as exc:
        logger.warning("Could not read movies from Jellyfin: %s", _redact(str(exc)))
        movies, lifetime = [], FAILED_PROGRESS_SECONDS
    with _cache_lock:
        _movies_cache.clear()
        _movies_cache[key] = (now + lifetime, movies)
    return list(movies)


def _fetch_titles():
    user_id = quote(str(_user_id()), safe="")
    response = _request(
        "GET",
        f"/Users/{user_id}/Items?IncludeItemTypes=Movie,Series&Recursive=true"
        "&Fields=OriginalTitle&EnableImages=false&EnableUserData=false",
    )
    titles = set()
    for item in (response.json() or {}).get("Items") or []:
        for key in ("Name", "OriginalTitle"):
            title = str(item.get(key) or "").strip()
            if title:
                titles.add(title)
    return sorted(titles)


def library_titles():
    """Names and original titles of the Jellyfin user's movies and series.

    Sites list a title in another language than the file on disk, Jellyfin
    knows both. Never raises; empty while the integration is off.
    """
    if not enabled() or not server_url() or not api_key() or not username():
        return []
    key = ("titles", *_config_key())
    now = time.monotonic()
    with _cache_lock:
        cached = _titles_cache.get(key)
        if cached and cached[0] > now:
            return list(cached[1])
    try:
        titles, lifetime = _fetch_titles(), PROGRESS_SECONDS
    except Exception as exc:
        logger.warning("Could not read titles from Jellyfin: %s", _redact(str(exc)))
        titles, lifetime = [], FAILED_PROGRESS_SECONDS
    with _cache_lock:
        _titles_cache.clear()
        _titles_cache[key] = (now + lifetime, titles)
    return list(titles)


def _regular_episodes(user_id, query):
    response = _request(
        "GET",
        f"/Users/{user_id}/Items?IncludeItemTypes=Episode&Recursive=true{query}"
        "&Fields=SeriesId,ParentIndexNumber,PremiereDate"
        "&EnableImages=false&EnableUserData=false",
    )
    # Specials are numbered too differently to compare
    return [
        item
        for item in (response.json() or {}).get("Items") or []
        if item.get("ParentIndexNumber")
    ]


def _fetch_aired():
    """Missing episodes first: that list is small. Only the series with some
    are counted further, the full episode list takes too long on big libraries.
    """
    user_id = quote(str(_user_id()), safe="")
    cutoff = time.strftime(
        "%Y-%m-%dT%H:%M:%S", time.gmtime(time.time() - AIRED_GRACE_DAYS * 86400)
    )
    counts = {}
    for item in _regular_episodes(user_id, "&IsMissing=true&IsUnaired=false"):
        if (item.get("PremiereDate") or "9") < cutoff:
            series_id = item.get("SeriesId")
            counts[series_id] = counts.get(series_id, 0) + 1
    counts.pop(None, None)
    if not counts:
        return {}
    for series_id in counts:
        present = _regular_episodes(
            user_id, f"&ParentId={quote(str(series_id), safe='')}&IsMissing=false"
        )
        counts[series_id] += len(present)
    ids = quote(",".join(str(series_id) for series_id in counts), safe=",")
    response = _request(
        "GET",
        f"/Users/{user_id}/Items?Ids={ids}&Fields=Path"
        "&EnableImages=false&EnableUserData=false",
    )
    aired = {}
    for item in (response.json() or {}).get("Items") or []:
        name = _folder_name({**item, "Path": from_jellyfin_path(item.get("Path", ""))})
        if name and counts.get(item.get("Id")):
            aired[name] = {
                "title": item.get("Name") or name,
                "aired": counts[item["Id"]],
            }
    return aired


def aired_episodes():
    """{folder name: {title, aired}}: how many regular episodes of each series
    were out at least AIRED_GRACE_DAYS ago, as Jellyfin knows from TMDB/TVDB.

    Empty when the integration is off or the server is unreachable. Never raises.
    """
    if not enabled() or not server_url() or not api_key() or not username():
        return {}
    key = _config_key()
    now = time.monotonic()
    with _cache_lock:
        cached = _aired_cache.get(key)
        if cached and cached[0] > now:
            return dict(cached[1])
    try:
        aired, lifetime = _fetch_aired(), PROGRESS_SECONDS
    except Exception as exc:
        logger.warning("Could not read episodes from Jellyfin: %s", _redact(str(exc)))
        aired, lifetime = {}, FAILED_PROGRESS_SECONDS
    with _cache_lock:
        _aired_cache.clear()
        _aired_cache[key] = (now + lifetime, aired)
    return dict(aired)


def forget_cache():
    """Drop the cached user id, progress and movies, e.g. after the settings changed."""
    with _cache_lock:
        _user_ids.clear()
        _progress_cache.clear()
        _movies_cache.clear()
        _titles_cache.clear()
        _aired_cache.clear()


# ---------------------------------------------------------------------------
# Settings page
# ---------------------------------------------------------------------------
def _short_reason(exc):
    target = server_url()
    if isinstance(exc, niquests.exceptions.Timeout):
        return f"No answer from {target} within {TIMEOUT_SECONDS} seconds"
    if isinstance(exc, niquests.exceptions.SSLError):
        return f"The TLS connection to {target} failed"
    if isinstance(exc, niquests.exceptions.ConnectionError):
        return f"Could not connect to {target}"
    return "The request failed"


def check_connection():
    """Ask the server who it is, for the settings page. Never raises."""
    try:
        info = _request("GET", "/System/Info").json() or {}
    except JellyfinError as exc:
        return {"ok": False, "error": str(exc)}
    except Exception as exc:
        return {"ok": False, "error": _short_reason(exc), "detail": _redact(str(exc))}
    return {
        "ok": True,
        "server": info.get("ServerName") or "",
        "version": info.get("Version") or "",
    }
