"""AniWorld anime that are not in the library yet, ranked by its genres.

The taste comes from the library: every anime folder that is linked to its
AniWorld series (see missing.linked_series) contributes the genres of its
series page. A genre held by many library series weighs more.

Candidates come from AniWorld's "new anime" shelf, its popular ranking, the
new-episodes page and the first page of the genres the library holds most.
Each candidate's series page is read once and kept: it gives the genres, the
year, the poster and the episodes of its first season. Only series with at
least one released episode are shown, and none that sit in the library or
were dismissed.

Series pages are read one after another through the pacer the missing scan
uses for AniWorld, so both never hit the site at the same time.
"""

import threading
import time
from collections import Counter
from datetime import datetime

from ..logger import get_logger
from ..providers import resolve_provider
from . import db, media, missing
from .settings_store import default_language, english_sub_disabled

logger = get_logger(__name__)

DAY = 24 * 3600

# How long a series page counts as current
LIBRARY_META_MAX_AGE = 30 * DAY
CANDIDATE_META_MAX_AGE = 2 * DAY
# Nothing out yet: look again sooner
EMPTY_CANDIDATE_MAX_AGE = 12 * 3600
ERROR_RETRY_AFTER = 6 * 3600
# A scan older than this runs again when the page is opened
SCAN_MAX_AGE = 12 * 3600

TOP_GENRES = 5
MAX_CANDIDATES = 250
# Below this match a series is not suggested in "For you"
MIN_SCORE = 40
MAX_FOR_YOU = 60
# Years counted as new, counting back from this year
NEW_YEARS = 1

# AniWorld lists its audio and subtitle languages among the genres
NOT_GENRES = {"ger", "gersub", "engsub", "ger-sub", "eng-sub", "german", "deutsch"}

STATE_CANDIDATES = "candidates"
STATE_FINISHED_AT = "finished_at"


class RecommendationError(ValueError):
    def __init__(self, message, status=400):
        super().__init__(message)
        self.status = status


# ---------------------------------------------------------------------------
# Series pages
# ---------------------------------------------------------------------------
def _clean_genres(genres):
    return [
        genre
        for genre in dict.fromkeys(str(genre).strip() for genre in genres or ())
        if genre and genre.lower() not in NOT_GENRES
    ]


def _start_year(release_year):
    try:
        return int(str(release_year or "").split("-")[0])
    except ValueError:
        return None


def _first_season(series, pace):
    """The first regular season, read from the series page when it shows it."""
    seasons = series.seasons
    regular = [s for s in seasons if not getattr(s, "are_movies", False)] or seasons
    if not regular:
        return None
    shown = getattr(series, "_shown_season_url", None)
    if regular[0].url != shown:
        pace()
    return regular[0]


def fetch_meta(url, pace=missing._no_pause):
    """What the recommendations need from one AniWorld series page."""
    series = resolve_provider(url).series_cls(url=url)
    pace()
    title = series.title
    if not title:
        raise RuntimeError("The series page shows no title.")
    season = _first_season(series, pace)
    released, languages = 0, set()
    if season is not None:
        for episode in season.episodes:
            if media.unreleased(season, episode):
                continue
            released += 1
            languages.update(missing._listed_languages(season, episode) or ())
    return {
        "title": title,
        "genres": _clean_genres(series.genres),
        "year": series.release_year,
        "poster": series.poster_url,
        "rating": series.rating,
        "description": (series.description or "")[:400],
        "seasons": len([s for s in series.seasons if not s.are_movies]),
        "released": released,
        "languages": sorted(languages),
    }


def _meta_is_current(meta, is_candidate, now):
    if meta is None:
        return False
    if meta["error"]:
        max_age = ERROR_RETRY_AFTER
    elif not is_candidate:
        max_age = LIBRARY_META_MAX_AGE
    elif not meta["data"]["released"]:
        max_age = EMPTY_CANDIDATE_MAX_AGE
    else:
        max_age = CANDIDATE_META_MAX_AGE
    return now - meta["fetched_at"] < max_age


# ---------------------------------------------------------------------------
# The library
# ---------------------------------------------------------------------------
def _is_aniworld(url):
    return missing._site_of(url) == "AniWorld"


def library_series():
    """(copies, {AniWorld series URL: copy}) of the anime in the library."""
    copies = missing.library_copies()
    links = missing.linked_series(copies)
    linked = {}
    for copy in copies:
        url = links.get(copy.key, (None,))[0]
        if url and _is_aniworld(url):
            linked.setdefault(url, copy)
    return copies, linked


class _Owned:
    """Tells whether a title already sits in the library, by folder name."""

    def __init__(self, copies):
        self.names = [media._normalise_title(copy.name) for copy in copies]

    def __contains__(self, title):
        title = media._normalise_title(title or "")
        if not title:
            return False
        return any(
            name.startswith(title) and media._is_decoration(name[len(title) :].lstrip())
            for name in self.names
        )


def taste(library_metas):
    """{genre: share of the library series that have it}."""
    usable = [meta for meta in library_metas if meta.get("genres")]
    if not usable:
        return {}
    counts = Counter(genre for meta in usable for genre in meta["genres"])
    return {genre: count / len(usable) for genre, count in counts.items()}


def preferred_language():
    """The language most AniWorld downloads went out in."""
    counts = Counter(
        row["language"]
        for row in db.series_download_history()
        if row["language"] and _is_aniworld(row["series_url"])
    )
    if english_sub_disabled():
        counts.pop("English Sub", None)
    return counts.most_common(1)[0][0] if counts else default_language()


def preferred_path_id(linked):
    """The library location that holds most linked anime, None for the default."""
    counts = Counter(copy.custom_path_id for copy in linked.values())
    return counts.most_common(1)[0][0] if counts else None


# ---------------------------------------------------------------------------
# Scoring
# ---------------------------------------------------------------------------
def score(genres, weights):
    """0-100: how close the genres come to the library's strongest mix of as many."""
    genres = [genre for genre in genres if genre]
    if not genres or not weights:
        return 0
    best = sorted(weights.values(), reverse=True)[: len(genres)]
    reached = sum(weights.get(genre, 0) for genre in genres)
    return round(100 * reached / sum(best)) if best else 0


def reasons(genres, weights, library_metas, limit=2):
    """The strongest shared genres and the library series closest to them."""
    shared = sorted(
        (genre for genre in genres if genre in weights),
        key=lambda genre: -weights[genre],
    )[:3]
    if not shared:
        return {"genres": [], "like": []}
    wanted = set(genres)

    def closeness(meta):
        common = wanted & set(meta.get("genres") or ())
        return len(common), sum(weights.get(genre, 0) for genre in common)

    closest = sorted(library_metas, key=closeness, reverse=True)
    like = [meta["title"] for meta in closest if closeness(meta)[0] >= 2][:limit]
    return {"genres": shared, "like": like}


def is_new(meta, sources, this_year=None):
    this_year = this_year or datetime.now().year
    year = _start_year(meta.get("year"))
    if year is not None:
        return year >= this_year - NEW_YEARS
    return "new" in sources


# ---------------------------------------------------------------------------
# What the page shows
# ---------------------------------------------------------------------------
def _languages_for(meta, language):
    available = list(meta["languages"])
    if english_sub_disabled() and "English Sub" in available:
        available.remove("English Sub")
    chosen = (
        language if language in available else (available[0] if available else None)
    )
    return available, chosen


def overview():
    copies, linked = library_series()
    owned = _Owned(copies)
    metas = db.recommendation_metas()
    library_metas = [
        metas[url]["data"]
        for url in linked
        if url in metas and metas[url]["data"] is not None
    ]
    weights = taste(library_metas)
    candidates = db.get_recommendation_state(STATE_CANDIDATES) or {}
    dismissed = {row["series_url"] for row in db.recommendation_dismissals()}
    queued = db.active_series_urls()
    language = preferred_language()

    new, for_you, unchecked = [], [], 0
    for url, sources in candidates.items():
        if url in linked or url in dismissed:
            continue
        meta = metas.get(url)
        if meta is None:
            unchecked += 1
            continue
        data = meta["data"]
        if data is None or not data["released"] or data["title"] in owned:
            continue
        available, chosen = _languages_for(data, language)
        entry = {
            "series_url": url,
            "title": data["title"],
            "poster": data["poster"],
            "year": data["year"],
            "rating": data["rating"],
            "description": data["description"],
            "genres": data["genres"],
            "seasons": data["seasons"],
            "released": data["released"],
            "languages": available,
            "language": chosen,
            "score": score(data["genres"], weights),
            "why": reasons(data["genres"], weights, library_metas),
            "sources": sources,
            "queued": url in queued,
        }
        if is_new(data, sources):
            new.append(entry)
        elif entry["score"] >= MIN_SCORE:
            for_you.append(entry)

    new.sort(key=lambda entry: -entry["score"])
    for_you.sort(key=lambda entry: -entry["score"])
    return {
        "new": new,
        "for_you": for_you[:MAX_FOR_YOU],
        "dismissed": db.recommendation_dismissals(),
        "taste": [
            {"genre": genre, "share": round(share * 100)}
            for genre, share in sorted(weights.items(), key=lambda item: -item[1])[:8]
        ],
        "counts": {
            "library": len(linked),
            "library_read": len(library_metas),
            "candidates": len(candidates),
            "unchecked": unchecked,
        },
        "scan": scan_status(),
    }


# ---------------------------------------------------------------------------
# Dismissing and queueing
# ---------------------------------------------------------------------------
def _series_url(url):
    series_url = missing.site_series_url(url)
    if not series_url or not _is_aniworld(series_url):
        raise RecommendationError("Only AniWorld series can be used.")
    return series_url


def dismiss(url):
    series_url = _series_url(url)
    meta = db.recommendation_metas().get(series_url)
    title = (meta and meta["data"] and meta["data"]["title"]) or ""
    db.dismiss_recommendation(series_url, title)


def undismiss(url):
    db.undismiss_recommendation(_series_url(url))


def queue_series(url, language, username=None):
    """Queue every released episode of a series that is out in `language`.

    Movies are left out: they are queued from the series page like any other.
    """
    series_url = _series_url(url)
    if language == "English Sub" and english_sub_disabled():
        raise RecommendationError("English Sub downloads are disabled", 403)

    _copies, linked = library_series()
    if series_url in linked:
        raise RecommendationError("This series is already in the library.", 409)
    path_id = preferred_path_id(linked)
    if db.is_copy_queued_or_running(series_url, language, path_id):
        raise RecommendationError("This series is already in the queue.", 409)

    try:
        result = missing.fetch_series(series_url, _pacer().wait)
    except Exception as exc:
        logger.warning("Recommendations: %s could not be read: %s", series_url, exc)
        raise RecommendationError(f"The series page could not be read: {exc}", 502)

    episodes = [
        episode["url"]
        for season in result["seasons"]
        if not season["are_movies"]
        for episode in season["episodes"]
        if episode["released"] and missing._out_in(episode, language)
    ]
    if not episodes:
        raise RecommendationError(f"No episode is out in {language}.")

    queue_id = db.add_to_queue(
        title=result["title"],
        series_url=series_url,
        episodes=episodes,
        language=language,
        provider=missing._default_provider(),
        username=username,
        custom_path_id=path_id,
        source="recommendation",
        reject_duplicate=True,
    )
    if queue_id is None:
        raise RecommendationError("This series is already in the queue.", 409)
    logger.info(
        "Queued %d episodes of %s from the recommendations page",
        len(episodes),
        result["title"],
    )

    from . import worker

    worker.ensure_started()
    return {"queue_id": queue_id, "episodes": len(episodes)}


# ---------------------------------------------------------------------------
# Finding candidates
# ---------------------------------------------------------------------------
def _catalogue():
    """The search module, looked up late so tests can stand in for it."""
    from .. import search

    return search


def _pacer():
    return missing._pacers["AniWorld"]


def _add(found, url, source):
    series_url = missing.site_series_url(url)
    if not series_url or not _is_aniworld(series_url):
        return
    sources = found.setdefault(series_url, [])
    if source not in sources:
        sources.append(source)


def find_candidates(weights):
    """{series URL: [sources]} from the shelves, the feed and the top genres."""
    catalogue = _catalogue()
    pace = _pacer().wait
    found = {}

    for source, fetch in (
        ("new", catalogue.fetch_new_animes),
        ("popular", catalogue.fetch_popular_animes),
    ):
        pace()
        try:
            for card in fetch() or ():
                _add(found, card.get("url"), source)
        except Exception as exc:
            logger.warning("Recommendations: %s shelf not read: %s", source, exc)

    pace()
    try:
        for entry in catalogue.fetch_new_episodes() or ():
            _add(found, entry.get("url"), "airing")
    except Exception as exc:
        logger.warning("Recommendations: new episodes not read: %s", exc)

    top = [genre for genre, _ in sorted(weights.items(), key=lambda item: -item[1])]
    top = top[:TOP_GENRES]
    if top:
        pace()
        try:
            slugs = {
                genre["name"].lower(): genre["slug"]
                for genre in catalogue.fetch_genres()
            }
        except Exception as exc:
            logger.warning("Recommendations: genre list not read: %s", exc)
            slugs = {}
        for genre in top:
            slug = slugs.get(genre.lower())
            if not slug:
                continue
            pace()
            try:
                page = catalogue.fetch_genre_animes(slug)
            except Exception as exc:
                logger.warning("Recommendations: genre %s not read: %s", genre, exc)
                continue
            for card in page.get("results") or ():
                _add(found, card.get("url"), "genre")

    return dict(list(found.items())[:MAX_CANDIDATES])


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


_scan = _Scan()


def scan_status():
    with _scan.lock:
        return {
            "running": _scan.running,
            "phase": _scan.phase,
            "done": _scan.done,
            "total": _scan.total,
            "current": _scan.current,
            "finished_at": db.get_recommendation_state(STATE_FINISHED_AT),
        }


def request_scan(force=False):
    """Start a scan unless one runs or the last one is recent enough."""
    finished_at = db.get_recommendation_state(STATE_FINISHED_AT)
    with _scan.lock:
        if _scan.running:
            return None
        recent = finished_at and time.time() - finished_at < SCAN_MAX_AGE
        if recent and not force:
            return None
        _scan.running = True
        _scan.phase = "library"
        _scan.done = _scan.total = 0
        _scan.current = None
    start_scan_thread()
    return True


def start_scan_thread():
    threading.Thread(
        target=run_scan, name="aniworld-recommendations", daemon=True
    ).start()


def _read_pages(urls, is_candidate, phase):
    """Read the series pages among urls that are not current. Returns how many."""
    now = time.time()
    metas = db.recommendation_metas()
    due = [
        url for url in urls if not _meta_is_current(metas.get(url), is_candidate, now)
    ]
    with _scan.lock:
        _scan.phase = phase
        _scan.done = 0
        _scan.total = len(due)
    pace = _pacer().wait
    for url in due:
        with _scan.lock:
            _scan.current = url.rsplit("/", 1)[-1]
        try:
            db.save_recommendation_meta(url, time.time(), data=fetch_meta(url, pace))
        except Exception as exc:
            logger.warning("Recommendations: %s could not be read: %s", url, exc)
            db.save_recommendation_meta(url, time.time(), error=str(exc)[:200])
        with _scan.lock:
            _scan.done += 1
    return len(due)


def run_scan():
    started = time.monotonic()
    try:
        _copies, linked = library_series()
        read_library = _read_pages(list(linked), False, "library")
        metas = db.recommendation_metas()
        weights = taste(
            [
                metas[url]["data"]
                for url in linked
                if url in metas and metas[url]["data"]
            ]
        )
        with _scan.lock:
            _scan.phase = "catalogue"
            _scan.current = None
        candidates = {
            url: sources
            for url, sources in find_candidates(weights).items()
            if url not in linked
        }
        db.set_recommendation_state(STATE_CANDIDATES, candidates)
        read_candidates = _read_pages(list(candidates), True, "candidates")
        db.set_recommendation_state(STATE_FINISHED_AT, time.time())
        logger.info(
            "Recommendations: %d candidates, %d library and %d candidate pages read in %.0f s",
            len(candidates),
            read_library,
            read_candidates,
            time.monotonic() - started,
        )
    except Exception:
        logger.exception("Recommendations: scan failed")
    finally:
        with _scan.lock:
            _scan.running = False
            _scan.phase = None
            _scan.current = None


def reset():
    """Forget the scan state. For tests."""
    global _scan
    _scan = _Scan()
