"""Anime, series and movies that are not in the library yet.

Anime come from AniWorld, series from S.to, each ranked by the genres of the
library: every library folder linked to its series on that site (see
missing.linked_series) contributes the genres of its series page, and a genre
held by many library series weighs more. Each site has its own taste, since
their genre names differ.

Candidates come from the site's shelves, its new-episodes page and the first
page of the genres the library holds most. Each candidate's series page is
read once and kept: it gives the genres, the year, the poster and the
episodes of its first season. Series with an episode out are recommended;
new ones with nothing out yet are listed as "coming soon", to be put on the
watchlist.

Movies come from the shelves of the movie sites that are switched on. Their
library folders are not linked to any page, so there is no taste to rank
them by: the section lists new movies that are not on disk.

Series pages are read one after another through the pacer the missing scan
uses for that site, so both never hit a site at the same time.
"""

import re
import threading
import time
from collections import Counter
from dataclasses import dataclass
from datetime import datetime
from urllib.parse import urljoin

from ..logger import get_logger
from ..providers import resolve_provider
from . import db, media, missing
from .settings_store import (
    default_language,
    english_sub_disabled,
    site_enabled,
    watchlist_enabled,
)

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

# The sites list their audio and subtitle languages among the genres
NOT_GENRES = {"ger", "gersub", "engsub", "ger-sub", "eng-sub", "german", "deutsch"}

YEAR_SUFFIX = re.compile(r"\s*\(\d{4}\)\s*$")

STATE_CANDIDATES = "candidates"
STATE_MOVIES = "movies"
STATE_MOVIE_PAGES = "movie_pages"
STATE_FINISHED_AT = "finished_at"
STATE_STARTED_AT = "started_at"


class RecommendationError(ValueError):
    def __init__(self, message, status=400):
        super().__init__(message)
        self.status = status


@dataclass(frozen=True)
class Site:
    """A site whose series are recommended. Fetchers are names in search.py."""

    key: str
    site_key: str
    provider: str
    home: str
    shelves: tuple
    feed: str
    genres: str
    genre_page: str


SITES = (
    Site(
        key="anime",
        site_key="aniworld",
        provider="AniWorld",
        home="https://aniworld.to",
        shelves=(("new", "fetch_new_animes"), ("popular", "fetch_popular_animes")),
        feed="fetch_new_episodes",
        genres="fetch_genres",
        genre_page="fetch_genre_animes",
    ),
    Site(
        key="series",
        site_key="sto",
        provider="SerienStream",
        home="https://serienstream.to",
        shelves=(("new", "fetch_new_series"), ("popular", "fetch_popular_series")),
        feed="fetch_new_sto_episodes",
        genres="fetch_s_to_genres",
        genre_page="query_s_to",
    ),
)

# (site key, fetcher in search.py) of the movie shelves
MOVIE_SHELVES = (
    ("megakino", "fetch_popular_movies"),
    ("filmpalast", "fetch_filmpalast_movies"),
    ("filmo", "fetch_filmo_movies"),
    ("kinox", "fetch_kinox_movies"),
    ("moflix", "fetch_moflix_movies"),
)
# Movie sites whose genre pages are read for the strongest genres of the
# movie library: (site key, genre list, genre page)
MOVIE_GENRE_SITES = (
    ("filmpalast", "fetch_filmpalast_genres", "query_filmpalast"),
    ("kinox", "fetch_kinox_genres", "query_kinox"),
    ("filmo", "fetch_filmo_genres", "query_filmo"),
    ("megakino", "fetch_megakino_genres", "query_megakino"),
)
MOVIE_REQUEST_PAUSE = 1.5
# Each suggested movie's page is read once for all its genres and its rating
MOVIE_PAGE_MAX_AGE = 30 * DAY
# Pages read per scan; the rest follow in the next scan
MAX_MOVIE_PAGES = 200
# Movies rated below this (out of 10) are not suggested
MIN_RATING = 5.5
# The rank of a movie whose page shows no rating
UNKNOWN_RATING = 5.0
# The sites and Jellyfin name genres in German or English; one name each
MOVIE_GENRES = {
    "Action": ("action",),
    "Abenteuer": ("abenteuer", "adventure"),
    "Animation": ("animation", "zeichentrick", "trickfilm", "anime", "multfilm"),
    "Biografie": ("biografie", "biographie", "biography"),
    "Dokumentation": (
        "dokumentation",
        "dokumentationen",
        "dokumentarfilm",
        "documentary",
    ),
    "Drama": ("drama",),
    "Familie": ("familie", "family"),
    "Fantasy": ("fantasy",),
    "Historie": ("historie", "geschichte", "history"),
    "Horror": ("horror",),
    "Komödie": ("komoedie", "comedy"),
    "Krieg": ("krieg", "kriegsfilm", "war"),
    "Krimi": ("krimi", "crime"),
    "Musik": ("musik", "music", "musical"),
    "Mystery": ("mystery",),
    "Romantik": ("romantik", "romance", "liebesfilm"),
    "Sci-Fi": ("sci-fi", "science fiction", "science-fiction", "scifi"),
    "Sport": ("sport",),
    "Thriller": ("thriller",),
    "Western": ("western",),
}
_MOVIE_GENRE_BY_ALIAS = {
    alias: genre for genre, aliases in MOVIE_GENRES.items() for alias in aliases
}


def active_sites():
    return [site for site in SITES if site_enabled(site.site_key)]


def site_for(url):
    """The Site a series URL belongs to, or None."""
    provider = missing._site_of(url)
    return next((site for site in SITES if site.provider == provider), None)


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


def _is_movie_season(season):
    return bool(getattr(season, "are_movies", False))


def _first_season(series, pace):
    """The first regular season, read from the series page when it shows it."""
    seasons = series.seasons
    regular = [s for s in seasons if not _is_movie_season(s)] or seasons
    if not regular:
        return None
    shown = getattr(series, "_shown_season_url", None)
    if regular[0].url != shown:
        pace()
    return regular[0]


def fetch_meta(url, pace=missing._no_pause):
    """What the recommendations need from one series page."""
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
        "rating": getattr(series, "rating", None),
        "description": (series.description or "")[:400],
        "seasons": len([s for s in series.seasons if not _is_movie_season(s)]),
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
def library_series():
    """(copies, {site key: {series URL: copy}}) of the linked library series."""
    copies = missing.library_copies()
    links = missing.linked_series(copies)
    linked = {site.key: {} for site in SITES}
    for copy in copies:
        url = links.get(copy.key, (None,))[0]
        site = site_for(url) if url else None
        if site:
            linked[site.key].setdefault(url, copy)
    return copies, linked


def _library_names():
    """Every title folder and movie file name in the library roots, plus the
    titles Jellyfin knows for its movies."""
    return list(media.owned_title_names())


class _Owned:
    """Tells whether a title already sits in the library, by its name on disk."""

    def __init__(self, names):
        self.names = [media._normalise_title(name) for name in names]
        self.keys = {media.title_key(name) for name in names} - {""}

    def __contains__(self, title):
        key = media.title_key(title or "")
        title = media._normalise_title(title or "")
        if not title:
            return False
        return key in self.keys or any(
            name.startswith(title) and media._is_decoration(name[len(title) :].lstrip())
            for name in self.names
        )


def taste(library_metas, watched=None):
    """{genre: share of the library series that have it}.

    With watched ({title: weight}) a series counts by its weight instead of 1.
    """
    usable = [meta for meta in library_metas if meta.get("genres")]
    if not usable:
        return {}
    watched = watched or {}
    weight = {id(meta): watched.get(meta["title"], 1.0) for meta in usable}
    total = sum(weight.values())
    if not total:
        return {}
    counts = Counter()
    for meta in usable:
        for genre in meta["genres"]:
            counts[genre] += weight[id(meta)]
    return {genre: count / total for genre, count in counts.items()}


# A series nobody started still says something about taste, just less
UNWATCHED_WEIGHT = 0.25


def watched_weights(linked, metas):
    """{series title: weight} from Jellyfin's watched progress per folder.

    Empty when Jellyfin is off or unreachable; folders Jellyfin does not know
    keep the full weight.
    """
    from . import jellyfin

    progress = jellyfin.series_progress()
    if not progress:
        return {}
    weights = {}
    for url, copy in linked.items():
        data = (metas.get(url) or {}).get("data")
        fraction = progress.get(copy.name)
        if data and fraction is not None:
            weights[data["title"]] = (
                UNWATCHED_WEIGHT + (1 - UNWATCHED_WEIGHT) * fraction
            )
    return weights


def preferred_language(site):
    """The language most downloads from this site went out in."""
    counts = Counter(
        row["language"]
        for row in db.series_download_history()
        if row["language"] and missing._site_of(row["series_url"]) == site.provider
    )
    if english_sub_disabled():
        counts.pop("English Sub", None)
    return counts.most_common(1)[0][0] if counts else default_language()


def preferred_path_id(linked_copies):
    """The library location that holds most of these series, None for the default."""
    counts = Counter(copy.custom_path_id for copy in linked_copies.values())
    return counts.most_common(1)[0][0] if counts else None


def target_for(url):
    """(site, custom path id) a new series from this URL is downloaded to."""
    site = site_for(url)
    if site is None:
        raise RecommendationError("Only AniWorld and S.to series can be used.")
    _copies, linked = library_series()
    if url in linked[site.key]:
        raise RecommendationError("This series is already in the library.", 409)
    return site, preferred_path_id(linked[site.key])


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


def _coming(meta, this_year=None):
    """Nothing out yet, and new enough to be on its way rather than stalled."""
    this_year = this_year or datetime.now().year
    year = _start_year(meta.get("year"))
    return year is None or year >= this_year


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


def _entry(url, data, sources, weights, library_metas, language, queued):
    available, chosen = _languages_for(data, language)
    return {
        "series_url": url,
        "title": data["title"],
        # Through our proxy: the browser never talks to the site itself
        "poster": media.proxy_image(data["poster"]),
        "year": data["year"],
        "rating": data["rating"],
        "description": data["description"],
        "genres": data["genres"],
        "seasons": data["seasons"],
        "released": data["released"],
        "languages": available,
        "language": chosen,
        "preferred_language": language,
        "score": score(data["genres"], weights),
        "why": reasons(data["genres"], weights, library_metas),
        "sources": sources,
        "queued": url in queued,
    }


def _site_section(site, linked, metas, candidates, hidden, owned, queued):
    library_metas = [
        metas[url]["data"]
        for url in linked
        if url in metas and metas[url]["data"] is not None
    ]
    weights = taste(library_metas, watched_weights(linked, metas))
    language = preferred_language(site)
    new, for_you, soon, unchecked = [], [], [], 0
    for url, sources in candidates.items():
        if url in linked or url in hidden:
            continue
        meta = metas.get(url)
        if meta is None:
            unchecked += 1
            continue
        data = meta["data"]
        if data is None or data["title"] in owned:
            continue
        entry = _entry(url, data, sources, weights, library_metas, language, queued)
        if not data["released"]:
            if _coming(data):
                soon.append(entry)
        elif is_new(data, sources):
            new.append(entry)
        elif entry["score"] >= MIN_SCORE:
            for_you.append(entry)

    for entries in (new, for_you, soon):
        entries.sort(key=lambda entry: -entry["score"])
    return {
        "key": site.key,
        "new": new,
        "for_you": for_you[:MAX_FOR_YOU],
        "soon": soon,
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
    }


def movie_genre(name):
    """The one name of a movie genre, None for labels that are no genre."""
    folded = str(name or "").strip().casefold()
    for umlaut, plain in (("ä", "ae"), ("ö", "oe"), ("ü", "ue"), ("ß", "ss")):
        folded = folded.replace(umlaut, plain)
    return _MOVIE_GENRE_BY_ALIAS.get(folded)


def movie_taste():
    """({genre: weight}, library movie metas) from the movies in Jellyfin.

    Movies count by how much of them was watched, like series. Without
    Jellyfin there is no movie taste and both are empty.
    """
    from . import jellyfin

    movies = jellyfin.library_movies()
    metas = [
        {
            "title": movie["title"],
            "genres": sorted({g for g in map(movie_genre, movie["genres"]) if g}),
        }
        for movie in movies
    ]
    watched = {
        movie["title"]: UNWATCHED_WEIGHT + (1 - UNWATCHED_WEIGHT) * movie["watched"]
        for movie in movies
    }
    return taste(metas, watched), metas


def _movie_entry(movie, weights, library_metas):
    genres = movie.get("genres") or []
    return {
        **movie,
        "poster": media.proxy_image(movie.get("poster")),
        "genres": genres,
        "rating": movie.get("rating"),
        "rating_source": movie.get("rating_source"),
        "score": score(genres, weights) if weights else 0,
        "why": reasons(genres, weights, library_metas),
    }


# FilmPalast lists original versions as "Title *ENGLISH*" at ".../title-english"
ENGLISH_TITLE = re.compile(r"\*\s*english\s*\*", re.IGNORECASE)
ENGLISH_URL = re.compile(r"-english/?$", re.IGNORECASE)
# Movie site addresses drop umlauts: "verruckt-nach-ihr" is "Verrückt nach ihr"
_UMLAUTS = str.maketrans({"ä": "a", "ö": "o", "ü": "u", "ß": "ss"})


def is_english_version(movie):
    return bool(
        ENGLISH_TITLE.search(movie["title"]) or ENGLISH_URL.search(movie["url"])
    )


def _movie_title_key(title):
    return media.title_key(str(title).casefold().translate(_UMLAUTS))


def _address_title(url):
    """Filmo names its films in English but keeps the German title in the address."""
    if "filmo." not in url:
        return None
    slug = url.rstrip("/").rsplit("/", 1)[-1]
    return re.sub(r"-\d+$", "", slug).replace("-", " ")


def _named_in_english(movie):
    address = _address_title(movie["url"])
    return bool(address) and _movie_title_key(address) != _movie_title_key(
        movie["title"]
    )


def _movie_keys(movie):
    """Keys that name the film. A title with a subtitle ("Forgotten Island - Die
    vergessene Insel") also names it by each part, but only with the year, so
    "Die Bestimmung - Divergent" and "- Insurgent" stay apart."""
    titles = [movie["title"]]
    address = _address_title(movie["url"])
    if address:
        titles.append(address)
    keys = {_movie_title_key(title) for title in titles}
    year = movie.get("year")
    if year:
        for title in titles:
            keys.add((year, _movie_title_key(title)))
            for part in media.SPACED_DASH.split(title):
                keys.add((year, _movie_title_key(part)))
    return {key for key in keys if key and key != (year, "")}


def merge_duplicate_movies(movies):
    """[[movie, ...]] the same film from several sites or under its English and
    German title, the version to show first: German before *ENGLISH*, then a
    German title before Filmo's English one."""
    parent = list(range(len(movies)))

    def root(index):
        while parent[index] != index:
            parent[index] = parent[parent[index]]
            index = parent[index]
        return index

    owner = {}
    for index, movie in enumerate(movies):
        for key in _movie_keys(movie):
            if key in owner:
                parent[root(index)] = root(owner[key])
            else:
                owner[key] = index
    groups = {}
    for index, movie in enumerate(movies):
        groups.setdefault(root(index), []).append((index, movie))

    def first_shown(item):
        index, movie = item
        return is_english_version(movie), _named_in_english(movie), index

    return [
        [movie for _index, movie in sorted(group, key=first_shown)]
        for group in groups.values()
    ]


def _merged_movie(versions):
    movie = dict(versions[0])
    movie["genres"] = sorted({g for v in versions for g in v.get("genres") or ()})
    sources = [s for version in versions for s in version.get("sources", ["new"])]
    movie["sources"] = list(dict.fromkeys(sources))
    movie["year"] = next((v["year"] for v in versions if v.get("year")), None)
    rated = next((v for v in versions if v.get("rating")), None)
    if rated:
        movie["rating"] = rated["rating"]
        movie["rating_source"] = rated.get("rating_source")
    movie["english"] = is_english_version(movie)
    return movie


def movie_rank(entry):
    """Genre match weighed by the rating: a good film beats an equal bad one."""
    rating = entry.get("rating") or UNKNOWN_RATING
    return (entry["score"] * (0.5 + rating / 20), rating)


def _movie_section(owned, dismissed):
    weights, library_metas = movie_taste()
    new, for_you = [], []
    low_rated = off_taste = 0
    stored = [
        movie
        for movie in db.get_recommendation_state(STATE_MOVIES) or ()
        if site_enabled(movie["site"])
    ]
    for versions in merge_duplicate_movies(stored):
        if any(
            version["url"] in dismissed
            or version["title"] in owned
            or YEAR_SUFFIX.sub("", version["title"]) in owned
            for version in versions
        ):
            continue
        movie = _merged_movie(versions)
        entry = _movie_entry(movie, weights, library_metas)
        if entry["rating"] is not None and entry["rating"] < MIN_RATING:
            low_rated += 1
            continue
        # A movie whose page was not read yet has too few genres to judge
        if weights and "rating" in movie and entry["score"] < MIN_SCORE:
            off_taste += 1
            continue
        # Movies stored before genres were read carry no sources: they were new
        if "new" in movie.get("sources", ["new"]):
            new.append(entry)
        else:
            for_you.append(entry)
    new.sort(key=movie_rank, reverse=True)
    for_you.sort(key=movie_rank, reverse=True)
    return {
        "new": new,
        "for_you": for_you[:MAX_FOR_YOU],
        "hidden": {"low_rated": low_rated, "off_taste": off_taste},
        "min_rating": MIN_RATING,
        "taste": [
            {"genre": genre, "share": round(share * 100)}
            for genre, share in sorted(weights.items(), key=lambda item: -item[1])[:8]
        ],
        "library": len(library_metas),
    }


def overview():
    from . import watchlist

    _copies, linked = library_series()
    owned = _Owned(_library_names())
    metas = db.recommendation_metas()
    candidates = db.get_recommendation_state(STATE_CANDIDATES) or {}
    dismissed = {row["series_url"] for row in db.recommendation_dismissals()}
    watched = watchlist.watched_urls() if watchlist_enabled() else set()
    queued = db.active_series_urls()

    sections = [
        _site_section(
            site,
            linked[site.key],
            metas,
            candidates.get(site.key, {}),
            dismissed | watched,
            owned,
            queued,
        )
        for site in active_sites()
    ]
    return {
        "sections": sections,
        "movies": _movie_section(owned, dismissed),
        "dismissed": db.recommendation_dismissals(),
        "watchlist_enabled": watchlist_enabled(),
        "watchlist": watchlist.entries() if watchlist_enabled() else [],
        "scan": scan_status(),
    }


# ---------------------------------------------------------------------------
# Dismissing and queueing
# ---------------------------------------------------------------------------
def series_url_of(url):
    """The AniWorld or S.to series page of a URL, or an error."""
    series_url = missing.site_series_url(url)
    if not series_url or site_for(series_url) is None:
        raise RecommendationError("Only AniWorld and S.to series can be used.")
    return series_url


def _any_url(url):
    """A series URL of a recommended site, or any movie page of a movie shelf."""
    try:
        return series_url_of(url)
    except RecommendationError:
        movies = db.get_recommendation_state(STATE_MOVIES) or ()
        if any(movie["url"] == url for movie in movies):
            return url
        raise


def dismiss(url):
    url = _any_url(url)
    meta = db.recommendation_metas().get(url)
    title = (meta and meta["data"] and meta["data"]["title"]) or ""
    if not title:
        movies = db.get_recommendation_state(STATE_MOVIES) or ()
        title = next((m["title"] for m in movies if m["url"] == url), "")
    db.dismiss_recommendation(url, title)


def undismiss(url):
    db.undismiss_recommendation(str(url or "").strip())


def released_episodes(result, language):
    """Episode URLs of a fetched series that are out in `language`, movies left out."""
    return [
        episode["url"]
        for season in result["seasons"]
        if not season["are_movies"]
        for episode in season["episodes"]
        if episode["released"] and missing._out_in(episode, language)
    ]


def queue_series(url, language, username=None, source="recommendation"):
    """Queue every released episode of a series that is out in `language`.

    Movies are left out: they are queued from the series page like any other.
    """
    series_url = series_url_of(url)
    if language == "English Sub" and english_sub_disabled():
        raise RecommendationError("English Sub downloads are disabled", 403)
    site, path_id = target_for(series_url)
    if db.is_copy_queued_or_running(series_url, language, path_id):
        raise RecommendationError("This series is already in the queue.", 409)

    try:
        result = missing.fetch_series(series_url, missing._pacers[site.provider].wait)
    except Exception as exc:
        logger.warning("Recommendations: %s could not be read: %s", series_url, exc)
        raise RecommendationError(f"The series page could not be read: {exc}", 502)

    episodes = released_episodes(result, language)
    if not episodes:
        raise RecommendationError(f"No episode is out in {language}.")
    return add_series_to_queue(
        result["title"], series_url, episodes, language, path_id, username, source
    )


def add_series_to_queue(title, url, episodes, language, path_id, username, source):
    queue_id = db.add_to_queue(
        title=title,
        series_url=url,
        episodes=episodes,
        language=language,
        provider=missing._default_provider(),
        username=username,
        custom_path_id=path_id,
        source=source,
        reject_duplicate=True,
    )
    if queue_id is None:
        raise RecommendationError("This series is already in the queue.", 409)
    logger.info("Queued %d episodes of %s (%s)", len(episodes), title, source)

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


def _card_url(site, card):
    raw = card.get("url") or card.get("link")
    return urljoin(site.home + "/", raw) if raw else None


def _add(found, site, url, source):
    series_url = missing.site_series_url(url) if url else None
    if not series_url or site_for(series_url) is not site:
        return
    sources = found.setdefault(series_url, [])
    if source not in sources:
        sources.append(source)


def _genre_cards(site, catalogue, slug):
    fetch = getattr(catalogue, site.genre_page)
    if site.genre_page == "query_s_to":
        return fetch(genre=slug, sort="latest", limit=30) or []
    return (fetch(slug) or {}).get("results") or []


def find_candidates(site, weights):
    """{series URL: [sources]} from the site's shelves, feed and top genres."""
    catalogue = _catalogue()
    pace = missing._pacers[site.provider].wait
    found = {}

    for source, name in site.shelves:
        pace()
        try:
            for card in getattr(catalogue, name)() or ():
                _add(found, site, _card_url(site, card), source)
        except Exception as exc:
            logger.warning("Recommendations: %s %s not read: %s", site.key, source, exc)

    pace()
    try:
        for entry in getattr(catalogue, site.feed)() or ():
            _add(found, site, entry.get("url"), "airing")
    except Exception as exc:
        logger.warning("Recommendations: %s new episodes not read: %s", site.key, exc)

    top = [genre for genre, _ in sorted(weights.items(), key=lambda item: -item[1])]
    if top:
        pace()
        try:
            slugs = {
                genre["name"].lower(): genre["slug"]
                for genre in getattr(catalogue, site.genres)()
            }
        except Exception as exc:
            logger.warning("Recommendations: %s genres not read: %s", site.key, exc)
            slugs = {}
        for genre in top[:TOP_GENRES]:
            slug = slugs.get(genre.lower())
            if not slug:
                continue
            pace()
            try:
                cards = _genre_cards(site, catalogue, slug)
            except Exception as exc:
                logger.warning("Recommendations: genre %s not read: %s", genre, exc)
                continue
            for card in cards:
                _add(found, site, _card_url(site, card), "genre")

    return dict(list(found.items())[:MAX_CANDIDATES])


def _movie_key(title):
    return YEAR_SUFFIX.sub("", title).casefold()


def _pause_movie_site():
    time.sleep(MOVIE_REQUEST_PAUSE)


def _add_movie(movies, site_key, card, source, genre=None):
    url, title = card.get("url"), (card.get("title") or "").strip()
    # MegaKino's showcase mixes in series seasons
    if not url or not title or "/serials/" in url:
        return
    movie = movies.setdefault(
        _movie_key(title),
        {
            "url": url,
            "title": title,
            "poster": card.get("poster_url") or "",
            "site": site_key,
            "site_label": media.SITE_LABELS.get(site_key, site_key),
            "genres": [],
            "sources": [],
        },
    )
    if source not in movie["sources"]:
        movie["sources"].append(source)
    if genre and genre not in movie["genres"]:
        movie["genres"].append(genre)


def _genre_slugs(catalogue, site_key, list_name):
    """{genre: the site's slug} for the genres the site lists."""
    try:
        listed = getattr(catalogue, list_name)() or ()
    except Exception as exc:
        logger.warning("Recommendations: %s genres not read: %s", site_key, exc)
        return {}
    slugs = {}
    for item in listed:
        genre = movie_genre(item.get("name")) or movie_genre(item.get("slug"))
        if genre and genre not in slugs:
            slugs[genre] = item["slug"]
    return slugs


def _rating(value):
    try:
        rating = float(str(value).replace(",", "."))
    except (TypeError, ValueError):
        return None
    return rating if 0 < rating <= 10 else None


def read_movie_page(url):
    """{genres, year, rating, rating_source} from a movie's page on its site.

    The rating is IMDb's where the page shows it, else Kinopoisk's (MegaKino).
    """
    from ..entry import model_for_url

    page = model_for_url(url)
    # Kinox hands out an episode; the film's details are on its series page
    if getattr(page, "genres", None) is None and hasattr(page, "series"):
        page = page.series
    genres = sorted(
        {g for g in map(movie_genre, getattr(page, "genres", None) or ()) if g}
    )
    found = {"genres": genres, "year": _year(getattr(page, "release_year", None))}
    for name, source in (("imdb_rating", "IMDb"), ("kinopoisk_rating", "Kinopoisk")):
        rating = _rating(getattr(page, name, None))
        if rating:
            return {**found, "rating": rating, "rating_source": source}
    return {**found, "rating": None, "rating_source": None}


def _year(value):
    match = re.search(r"\b(19|20)\d{2}\b", str(value or ""))
    return int(match.group()) if match else None


def _movie_page_is_current(page, now):
    # Pages read before the year was kept are read again for it
    if not page or ("year" not in page and not page.get("error")):
        return False
    max_age = ERROR_RETRY_AFTER if page.get("error") else MOVIE_PAGE_MAX_AGE
    return now - page["read_at"] < max_age


def read_movie_pages(movies, skip=()):
    """Add the genres and rating of each movie's page, read at most once a month.

    Movies in skip (owned or dismissed) are not read. Returns how many pages
    were read.
    """
    pages = db.get_recommendation_state(STATE_MOVIE_PAGES) or {}
    now = time.time()
    due = [
        movie
        for movie in movies
        if movie["url"] not in skip
        and not _movie_page_is_current(pages.get(movie["url"]), now)
    ][:MAX_MOVIE_PAGES]
    _set_phase("movie_pages", total=len(due))
    for movie in due:
        with _scan.lock:
            _scan.current = movie["title"]
        _pause_movie_site()
        try:
            page = read_movie_page(movie["url"])
        except Exception as exc:
            logger.warning("Recommendations: %s not read: %s", movie["url"], exc)
            page = {"error": str(exc)[:200]}
        pages[movie["url"]] = {**page, "read_at": time.time()}
        with _scan.lock:
            _scan.done += 1
    listed = {movie["url"] for movie in movies}
    pages = {url: page for url, page in pages.items() if url in listed}
    db.set_recommendation_state(STATE_MOVIE_PAGES, pages)
    for movie in movies:
        page = pages.get(movie["url"]) or {}
        if page.get("error") or "genres" not in page:
            continue
        movie["genres"] = sorted(set(movie["genres"]) | set(page["genres"]))
        movie["rating"] = page["rating"]
        movie["rating_source"] = page["rating_source"]
        movie["year"] = page.get("year")
    return len(due)


def find_movies(weights=None):
    """New movies from the shelves of the movie sites that are switched on,
    and with a movie taste the genre pages of its strongest genres.

    The same film on several sites is kept once, from the first site.
    """
    catalogue = _catalogue()
    movies = {}
    for site_key, name in MOVIE_SHELVES:
        if not site_enabled(site_key):
            continue
        try:
            cards = getattr(catalogue, name)() or ()
        except Exception as exc:
            logger.warning("Recommendations: %s movies not read: %s", site_key, exc)
            continue
        for card in cards:
            _add_movie(movies, site_key, card, "new")

    top = [g for g, _ in sorted((weights or {}).items(), key=lambda i: -i[1])]
    top = top[:TOP_GENRES]
    for site_key, list_name, page_name in MOVIE_GENRE_SITES:
        if not top or not site_enabled(site_key):
            continue
        slugs = _genre_slugs(catalogue, site_key, list_name)
        for genre in top:
            if genre not in slugs:
                continue
            _pause_movie_site()
            try:
                cards = getattr(catalogue, page_name)(genre=slugs[genre], limit=30)
            except Exception as exc:
                logger.warning(
                    "Recommendations: %s genre %s not read: %s", site_key, genre, exc
                )
                continue
            for card in cards or ():
                _add_movie(movies, site_key, card, "genre", genre)
    return list(movies.values())


# ---------------------------------------------------------------------------
# Background scan
# ---------------------------------------------------------------------------
class _Scan:
    def __init__(self):
        self.lock = threading.Lock()
        self.running = False
        self.phase = None
        self.site = None
        self.done = 0
        self.total = 0
        self.current = None


_scan = _Scan()


def scan_status():
    with _scan.lock:
        return {
            "running": _scan.running,
            "phase": _scan.phase,
            "site": _scan.site,
            "done": _scan.done,
            "total": _scan.total,
            "current": _scan.current,
            "finished_at": db.get_recommendation_state(STATE_FINISHED_AT),
        }


def _last_scan_complete():
    """The last scan finished recently and covered every site switched on now.

    A scan cut short by a restart never records its end, and a site switched
    on later (or added by an update) has no candidates yet: both are due.
    """
    finished_at = db.get_recommendation_state(STATE_FINISHED_AT)
    if not finished_at or time.time() - finished_at >= SCAN_MAX_AGE:
        return False
    started_at = db.get_recommendation_state(STATE_STARTED_AT)
    if started_at and started_at > finished_at:
        return False
    candidates = db.get_recommendation_state(STATE_CANDIDATES) or {}
    if any(site.key not in candidates for site in active_sites()):
        return False
    return db.get_recommendation_state(STATE_MOVIES) is not None


def request_scan(force=False):
    """Start a scan unless one runs or the last one is recent and complete."""
    complete = _last_scan_complete()
    with _scan.lock:
        if _scan.running:
            return None
        if complete and not force:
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


def _set_phase(phase, site=None, total=0):
    with _scan.lock:
        _scan.phase = phase
        _scan.site = site
        _scan.done = 0
        _scan.total = total
        _scan.current = None


def _read_pages(site, urls, is_candidate, phase):
    """Read the series pages among urls that are not current. Returns how many."""
    now = time.time()
    metas = db.recommendation_metas()
    due = [
        url for url in urls if not _meta_is_current(metas.get(url), is_candidate, now)
    ]
    _set_phase(phase, site.key, len(due))
    pace = missing._pacers[site.provider].wait
    for url in due:
        with _scan.lock:
            _scan.current = url.rstrip("/").rsplit("/", 1)[-1]
        try:
            db.save_recommendation_meta(url, time.time(), data=fetch_meta(url, pace))
        except Exception as exc:
            logger.warning("Recommendations: %s could not be read: %s", url, exc)
            db.save_recommendation_meta(url, time.time(), error=str(exc)[:200])
        with _scan.lock:
            _scan.done += 1
    return len(due)


def _scan_site(site, linked, candidates):
    read = _read_pages(site, list(linked), False, "library")
    metas = db.recommendation_metas()
    weights = taste(
        [metas[url]["data"] for url in linked if url in metas and metas[url]["data"]],
        watched_weights(linked, metas),
    )
    _set_phase("catalogue", site.key)
    candidates[site.key] = {
        url: sources
        for url, sources in find_candidates(site, weights).items()
        if url not in linked
    }
    db.set_recommendation_state(STATE_CANDIDATES, candidates)
    read += _read_pages(site, list(candidates[site.key]), True, "candidates")
    return read


def run_scan():
    started = time.monotonic()
    db.set_recommendation_state(STATE_STARTED_AT, time.time())
    try:
        _copies, linked = library_series()
        candidates = db.get_recommendation_state(STATE_CANDIDATES) or {}
        read = 0
        for site in active_sites():
            read += _scan_site(site, linked[site.key], candidates)
        _set_phase("movies")
        movies = find_movies(movie_taste()[0])
        owned = _Owned(_library_names())
        dismissed = {row["series_url"] for row in db.recommendation_dismissals()}
        skip = dismissed | {
            movie["url"]
            for movie in movies
            if movie["title"] in owned or YEAR_SUFFIX.sub("", movie["title"]) in owned
        }
        read += read_movie_pages(movies, skip)
        db.set_recommendation_state(STATE_MOVIES, movies)
        db.set_recommendation_state(STATE_FINISHED_AT, time.time())
        logger.info(
            "Recommendations: %d series and movie pages read in %.0f s",
            read,
            time.monotonic() - started,
        )
    except Exception:
        logger.exception("Recommendations: scan failed")
    finally:
        with _scan.lock:
            _scan.running = False
            _scan.phase = None
            _scan.site = None
            _scan.current = None


def reset():
    """Forget the scan state. For tests."""
    global _scan
    _scan = _Scan()
