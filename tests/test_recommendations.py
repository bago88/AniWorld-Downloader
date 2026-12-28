"""The recommendations page.

The site is never contacted: series pages and AniWorld's lists are stand-ins
that count how often they are read, and the scan runs in the test's thread.
"""

import time
from datetime import datetime
from types import SimpleNamespace

import pytest

from aniworld.web import db, missing, recommendations
from aniworld.web.settings_store import site_env_key

BASE = "https://aniworld.to/anime/stream"
OWNED = f"{BASE}/example"
FRESH = f"{BASE}/fresh"
OLD_MATCH = f"{BASE}/old-match"
OLD_MISMATCH = f"{BASE}/old-mismatch"
EMPTY = f"{BASE}/empty"
ON_DISK = f"{BASE}/on-disk"
STO = "https://serienstream.to/serie"
STO_LIB = f"{STO}/sto-lib"
STO_NEW = f"{STO}/sto-new"
STO_GENRE = f"{STO}/sto-genre"
STO_SOON = f"{STO}/sto-soon"
MOVIE = "https://megakino34.com/films/1-new-movie.html"
MOVIE_SERIAL = "https://megakino34.com/serials/2-some-show-1-staffel.html"
MOVIE_OWNED = "https://filmpalast.to/stream/owned-movie-2025"
MOVIE_SCIFI = "https://filmpalast.to/stream/space-film"
MOVIE_SCIFI_CARD = {"url": MOVIE_SCIFI, "title": "Space Film", "poster_url": "s.jpg"}
# The same film on two sites, kept once
MOVIE_DUPLICATE_CARD = {
    "url": "https://filmpalast.to/stream/twice",
    "title": "Twice (2024)",
}
THIS_YEAR = datetime.now().year


def _season(url, number, episodes, are_movies=False):
    """episodes: [(number, languages)], no languages = not out yet."""
    season_url = f"{url}/filme" if are_movies else f"{url}/staffel-{number}"
    built = []
    flags = {}
    for episode_number, languages in episodes:
        part = "film" if are_movies else "episode"
        episode_url = f"{season_url}/{part}-{episode_number}"
        built.append(
            SimpleNamespace(
                url=episode_url,
                episode_number=episode_number,
                season_episode_number=episode_number,
                listed_episode_number=episode_number,
            )
        )
        flags[episode_url] = tuple(languages)
    return SimpleNamespace(
        url=season_url,
        season_number=0 if are_movies else number,
        are_movies=are_movies,
        episodes=built,
        episode_languages=flags,
    )


def _series(url, title, genres, year, seasons):
    return SimpleNamespace(
        title=title,
        genres=genres,
        release_year=year,
        poster_url=f"{url}/cover.jpg",
        rating="90%",
        description=f"About {title}",
        seasons=seasons,
        _shown_season_url=seasons[0].url if seasons else None,
    )


def _catalogue_pages():
    dub, sub = ["German Dub"], ["German Sub"]
    return {
        OWNED: lambda: _series(
            OWNED,
            "Example",
            ["Action", "Fantasy", "Ger"],
            "2020",
            [_season(OWNED, 1, [(1, dub)])],
        ),
        FRESH: lambda: _series(
            FRESH,
            "Fresh",
            ["Action", "Fantasy"],
            str(THIS_YEAR),
            [
                _season(FRESH, 1, [(1, dub + sub), (2, sub), (3, [])]),
                _season(FRESH, 0, [(1, dub)], are_movies=True),
            ],
        ),
        OLD_MATCH: lambda: _series(
            OLD_MATCH,
            "Old Match",
            ["Action", "Fantasy", "Drama"],
            "2012-2015",
            [_season(OLD_MATCH, 1, [(1, sub)])],
        ),
        OLD_MISMATCH: lambda: _series(
            OLD_MISMATCH,
            "Old Mismatch",
            ["Sport"],
            "2015",
            [_season(OLD_MISMATCH, 1, [(1, sub)])],
        ),
        EMPTY: lambda: _series(
            EMPTY,
            "Empty",
            ["Action", "Fantasy"],
            str(THIS_YEAR),
            [_season(EMPTY, 1, [(1, [])])],
        ),
        ON_DISK: lambda: _series(
            ON_DISK,
            "On Disk",
            ["Action", "Fantasy"],
            "2019",
            [_season(ON_DISK, 1, [(1, sub)])],
        ),
        STO_LIB: lambda: _series(
            STO_LIB,
            "Sto Lib",
            ["Drama", "Krimi"],
            "2020",
            [_season(STO_LIB, 1, [(1, dub)])],
        ),
        STO_NEW: lambda: _series(
            STO_NEW,
            "Sto New",
            ["Drama", "Krimi"],
            str(THIS_YEAR),
            [_season(STO_NEW, 1, [(1, dub), (2, dub)])],
        ),
        STO_GENRE: lambda: _series(
            STO_GENRE,
            "Sto Genre",
            ["Drama", "Krimi", "Historie"],
            "2010",
            [_season(STO_GENRE, 1, [(1, dub)])],
        ),
        STO_SOON: lambda: _series(
            STO_SOON,
            "Sto Soon",
            ["Drama"],
            str(THIS_YEAR + 1),
            [_season(STO_SOON, 1, [(1, [])])],
        ),
    }


@pytest.fixture
def site(monkeypatch):
    """Serve the stand-in pages and lists, counting what is read."""
    served = SimpleNamespace(fetched=[], pages=_catalogue_pages(), lists=[])

    def series_cls(url):
        served.fetched.append(url)
        return served.pages[url]()

    def resolve(url):
        for prefix, name in (
            ("https://aniworld.to/", "AniWorld"),
            ("https://serienstream.to/", "SerienStream"),
        ):
            if url.startswith(prefix):
                return SimpleNamespace(name=name, series_cls=series_cls)
        raise ValueError(f"Unsupported URL: {url}")

    def card(url):
        return {"url": url, "title": url.rsplit("/", 1)[-1]}

    def listed(name, result):
        def fetch(*args):
            served.lists.append((name, *args))
            return result

        return fetch

    served.catalogue = SimpleNamespace(
        fetch_new_animes=listed("new", [card(FRESH), card(EMPTY)]),
        fetch_popular_animes=listed("popular", [card(OWNED), card(ON_DISK)]),
        fetch_new_episodes=listed(
            "feed", [{"url": f"{FRESH}/staffel-1/episode-2", "title": "Fresh"}]
        ),
        fetch_genres=listed(
            "genres",
            [
                {"name": "Action", "slug": "action"},
                {"name": "Fantasy", "slug": "fantasy"},
            ],
        ),
        fetch_genre_animes=listed(
            "genre", {"results": [card(OLD_MATCH), card(OLD_MISMATCH)]}
        ),
        fetch_new_series=listed("sto new", [card(STO_NEW), card(STO_SOON)]),
        fetch_popular_series=listed("sto popular", [card(STO_LIB)]),
        fetch_new_sto_episodes=listed("sto feed", []),
        fetch_s_to_genres=listed("sto genres", [{"name": "Drama", "slug": "drama"}]),
        query_s_to=lambda **kwargs: (
            served.lists.append(("sto genre", kwargs))
            or [{"title": "Sto Genre", "link": "/serie/sto-genre"}]
        ),
        fetch_popular_movies=listed(
            "megakino",
            [
                {"url": MOVIE, "title": "New Movie", "poster_url": "m.jpg"},
                {"url": MOVIE_SERIAL, "title": "Some Show - 1 Staffel"},
            ],
        ),
        fetch_filmpalast_movies=listed(
            "filmpalast", [{"url": MOVIE_OWNED, "title": "Owned Movie (2025)"}]
        ),
        fetch_filmo_movies=listed("filmo", []),
        fetch_kinox_movies=listed("kinox", []),
        fetch_moflix_movies=listed("moflix", []),
        fetch_filmpalast_genres=listed(
            "filmpalast genres",
            [
                {"name": "Sci-Fi", "slug": "Sci-Fi"},
                {"name": "Komödie", "slug": "Komödie"},
            ],
        ),
        query_filmpalast=lambda genre=None, limit=None: (
            served.lists.append(("filmpalast genre", genre))
            or {"Sci-Fi": [MOVIE_SCIFI_CARD, MOVIE_DUPLICATE_CARD]}.get(genre, [])
        ),
        fetch_kinox_genres=listed(
            "kinox genres", [{"name": "Science Fiction", "slug": "Sci-Fi"}]
        ),
        query_kinox=lambda genre=None, limit=None: (
            served.lists.append(("kinox genre", genre)) or [MOVIE_DUPLICATE_CARD]
        ),
        fetch_filmo_genres=listed("filmo genres", []),
        query_filmo=lambda genre=None, limit=None: [],
        fetch_megakino_genres=listed("megakino genres", []),
        query_megakino=lambda genre=None, limit=None: [],
    )
    monkeypatch.setattr(missing, "resolve_provider", resolve)
    monkeypatch.setattr(recommendations, "resolve_provider", resolve)
    monkeypatch.setattr(recommendations, "_catalogue", lambda: served.catalogue)
    served.movie_pages = {}
    served.movies_read = []

    def read_movie_page(url):
        served.movies_read.append(url)
        page = served.movie_pages.get(url, {})
        empty = {"genres": [], "year": None, "rating": None, "rating_source": None}
        return {**empty, **page}

    monkeypatch.setattr(recommendations, "read_movie_page", read_movie_page)
    return served


@pytest.fixture(autouse=True)
def inline_scan(monkeypatch):
    recommendations.reset()
    missing.reset()
    monkeypatch.setattr(recommendations, "start_scan_thread", recommendations.run_scan)
    monkeypatch.setattr(missing, "REQUEST_PAUSE", 0)
    monkeypatch.setattr(missing, "REQUEST_PAUSE_WHILE_DOWNLOADING", 0)
    monkeypatch.setattr(recommendations, "MOVIE_REQUEST_PAUSE", 0)
    yield
    recommendations.reset()
    missing.reset()


@pytest.fixture
def enabled(monkeypatch):
    monkeypatch.setenv("ANIWORLD_RECOMMENDATIONS", "1")


def _put_file(folder, name):
    target = folder / "Season 01"
    target.mkdir(parents=True, exist_ok=True)
    (target / f"{name} S01E001.mkv").write_bytes(b"x")


@pytest.fixture
def library(downloads):
    """Example downloaded here in German Dub, On Disk only by its folder name."""
    _put_file(downloads / "Example (2020) [imdbid-tt1]", "Example")
    _put_file(downloads / "On Disk (2019)", "On Disk")
    db.add_to_queue(
        title="Example",
        series_url=OWNED,
        episodes=[f"{OWNED}/staffel-1/episode-1"],
        language="German Dub",
        provider="VOE",
    )
    db.set_queue_status(db.get_queue()[0]["id"], "completed")
    return downloads


def _anime(overview):
    return next(
        section for section in overview["sections"] if section["key"] == "anime"
    )


def _titles(entries):
    return [entry["title"] for entry in entries]


# ---------------------------------------------------------------------------
# Feature flag
# ---------------------------------------------------------------------------
@pytest.mark.parametrize(
    "method,path",
    [
        ("get", "/recommendations"),
        ("get", "/api/recommendations"),
        ("get", "/api/recommendations/status"),
        ("post", "/api/recommendations/scan"),
        ("post", "/api/recommendations/queue"),
        ("post", "/api/recommendations/dismiss"),
    ],
)
def test_page_and_api_are_gone_while_the_flag_is_off(client, method, path):
    assert getattr(client, method)(path, json={}).status_code == 404


def test_nav_links_the_page_only_when_enabled(client, monkeypatch):
    assert "/recommendations" not in client.get("/queue").get_data(as_text=True)
    monkeypatch.setenv("ANIWORLD_RECOMMENDATIONS", "1")
    assert 'href="/recommendations"' in client.get("/queue").get_data(as_text=True)
    assert client.get("/recommendations").status_code == 200


def test_the_flag_survives_the_settings_api(client):
    assert (
        client.put("/api/settings", json={"recommendations": True}).status_code == 200
    )
    assert client.get("/api/settings").get_json()["recommendations"] is True
    exported = client.get("/api/settings/env").get_data(as_text=True)
    assert "ANIWORLD_RECOMMENDATIONS=1" in exported
    client.put("/api/settings", json={"recommendations": False})
    assert client.get("/recommendations").status_code == 404


# ---------------------------------------------------------------------------
# Finding and ranking
# ---------------------------------------------------------------------------
def test_a_scan_suggests_new_and_matching_series_not_in_the_library(library, site):
    recommendations.request_scan()
    overview = _anime(recommendations.overview())

    assert _titles(overview["new"]) == ["Fresh"]
    assert _titles(overview["for_you"]) == ["Old Match"]
    fresh = overview["new"][0]
    assert fresh["score"] == 100
    assert fresh["released"] == 2
    assert fresh["languages"] == ["German Dub", "German Sub"]
    assert fresh["language"] == "German Dub"
    assert fresh["why"] == {"genres": ["Action", "Fantasy"], "like": ["Example"]}
    assert sorted(fresh["sources"]) == ["airing", "new"]
    assert overview["taste"] == [
        {"genre": "Action", "share": 100},
        {"genre": "Fantasy", "share": 100},
    ]
    assert overview["counts"]["library"] == overview["counts"]["library_read"] == 1


def test_language_chips_are_not_genres(library, site):
    recommendations.request_scan()
    genres = {item["genre"] for item in _anime(recommendations.overview())["taste"]}
    assert "Ger" not in genres


def test_series_without_a_released_episode_are_left_out(library, site):
    recommendations.request_scan()
    overview = _anime(recommendations.overview())
    assert EMPTY in site.fetched
    assert "Empty" not in _titles(overview["new"] + overview["for_you"])


def test_series_in_the_library_are_left_out_even_without_a_link(library, site):
    recommendations.request_scan()
    overview = _anime(recommendations.overview())
    shown = _titles(overview["new"] + overview["for_you"])
    assert "Example" not in shown
    assert "On Disk" not in shown


def test_the_strongest_library_genres_are_searched(library, site):
    recommendations.request_scan()
    assert ("genre", "action") in site.lists
    assert ("genre", "fantasy") in site.lists


def test_a_library_without_links_still_gets_new_series(downloads, site):
    recommendations.request_scan()
    overview = _anime(recommendations.overview())
    assert "Fresh" in _titles(overview["new"])
    assert overview["for_you"] == []
    assert not [entry for entry in site.lists if entry[0] in ("genres", "genre")]


def test_a_recent_scan_is_not_repeated_and_pages_are_kept(library, site):
    recommendations.request_scan()
    read = len(site.fetched)
    assert recommendations.request_scan() is None
    assert len(site.fetched) == read

    recommendations.request_scan(force=True)
    # The lists are read again, the series pages are still current
    assert len(site.fetched) == read


def test_a_series_with_nothing_out_is_read_again_sooner(library, site, monkeypatch):
    recommendations.request_scan()
    later = recommendations.EMPTY_CANDIDATE_MAX_AGE + 60
    real_time = recommendations.time.time
    monkeypatch.setattr(recommendations.time, "time", lambda: real_time() + later)
    site.fetched.clear()
    recommendations.request_scan(force=True)
    assert sorted(site.fetched) == sorted([EMPTY, STO_SOON])


def test_score_compares_with_the_library_s_best_mix():
    weights = {"Action": 1.0, "Fantasy": 0.5, "Drama": 0.25}
    assert recommendations.score(["Action"], weights) == 100
    assert recommendations.score(["Fantasy"], weights) == 50
    assert recommendations.score(["Action", "Sport"], weights) == 67
    assert recommendations.score([], weights) == 0
    assert recommendations.score(["Action"], {}) == 0


# ---------------------------------------------------------------------------
# Dismissing
# ---------------------------------------------------------------------------
def test_a_dismissed_series_stays_hidden_until_shown_again(
    client, enabled, library, site
):
    recommendations.request_scan()
    response = client.post("/api/recommendations/dismiss", json={"url": FRESH})
    assert response.status_code == 200
    overview = client.get("/api/recommendations").get_json()
    assert "Fresh" not in _titles(_anime(overview)["new"])
    assert overview["dismissed"] == [{"series_url": FRESH, "title": "Fresh"}]

    client.delete("/api/recommendations/dismiss", json={"url": FRESH})
    overview = client.get("/api/recommendations").get_json()
    assert "Fresh" in _titles(_anime(overview)["new"])


def test_only_aniworld_series_can_be_dismissed(client, enabled):
    response = client.post(
        "/api/recommendations/dismiss", json={"url": "https://example.com/x"}
    )
    assert response.status_code == 400


# ---------------------------------------------------------------------------
# Queueing
# ---------------------------------------------------------------------------
def test_the_button_queues_every_released_episode_in_that_language(
    client, enabled, library, site
):
    recommendations.request_scan()
    response = client.post(
        "/api/recommendations/queue", json={"url": FRESH, "language": "German Sub"}
    )
    assert response.status_code == 200
    assert response.get_json()["episodes"] == 2

    item = next(row for row in db.get_queue() if row["series_url"] == FRESH)
    assert item["title"] == "Fresh"
    assert item["language"] == "German Sub"
    assert item["source"] == "recommendation"
    assert item["custom_path_id"] is None
    assert item["series_folder"] is None
    episodes = db.get_queue_item(item["id"])["episodes"]
    assert f"{FRESH}/staffel-1/episode-1" in episodes
    assert f"{FRESH}/staffel-1/episode-2" in episodes
    # Not out yet, and movies are queued from the series page
    assert "episode-3" not in episodes
    assert "/filme/" not in episodes


def test_only_episodes_out_in_the_language_are_queued(client, enabled, library, site):
    response = client.post(
        "/api/recommendations/queue", json={"url": FRESH, "language": "German Dub"}
    )
    assert response.get_json()["episodes"] == 1


def test_the_same_series_is_not_queued_twice(client, enabled, library, site):
    recommendations.request_scan()
    body = {"url": FRESH, "language": "German Sub"}
    assert client.post("/api/recommendations/queue", json=body).status_code == 200
    assert client.post("/api/recommendations/queue", json=body).status_code == 409
    fresh = _anime(client.get("/api/recommendations").get_json())["new"][0]
    assert fresh["queued"] is True


def test_nothing_is_queued_when_no_episode_is_out_in_that_language(
    client, enabled, library, site
):
    response = client.post(
        "/api/recommendations/queue", json={"url": FRESH, "language": "English Dub"}
    )
    assert response.status_code == 400
    assert not [row for row in db.get_queue() if row["series_url"] == FRESH]


def test_a_series_in_the_library_is_not_queued_from_here(
    client, enabled, library, site
):
    response = client.post(
        "/api/recommendations/queue", json={"url": OWNED, "language": "German Dub"}
    )
    assert response.status_code == 409


def test_new_series_go_where_most_library_anime_are(downloads, site, tmp_path):
    anime_root = tmp_path / "anime"
    path_id = db.add_custom_path("Anime", str(anime_root))
    _put_file(anime_root / "Example (2020)", "Example")
    db.add_to_queue(
        title="Example",
        series_url=OWNED,
        episodes=[f"{OWNED}/staffel-1/episode-1"],
        language="German Dub",
        provider="VOE",
        custom_path_id=path_id,
    )
    db.set_queue_status(db.get_queue()[0]["id"], "completed")

    recommendations.queue_series(FRESH, "German Sub")
    item = next(row for row in db.get_queue() if row["series_url"] == FRESH)
    assert item["custom_path_id"] == path_id


def test_the_language_of_earlier_downloads_is_preselected(library, site):
    recommendations.request_scan()
    old = _anime(recommendations.overview())["for_you"][0]
    # Old Match is only out in German Sub, so that is what it offers
    assert old["languages"] == ["German Sub"]
    assert old["language"] == "German Sub"
    anime = recommendations.SITES[0]
    assert recommendations.preferred_language(anime) == "German Dub"


# ---------------------------------------------------------------------------
# Series from S.to and movies
# ---------------------------------------------------------------------------
@pytest.fixture
def sto_library(library):
    _put_file(library / "Sto Lib (2020)", "Sto Lib")
    db.add_to_queue(
        title="Sto Lib",
        series_url=STO_LIB,
        episodes=[f"{STO_LIB}/staffel-1/episode-1"],
        language="German Dub",
        provider="VOE",
    )
    db.set_queue_status(db.get_queue()[0]["id"], "completed")
    return library


def _section(overview, key):
    return next(section for section in overview["sections"] if section["key"] == key)


def test_series_from_s_to_get_their_own_section_and_taste(sto_library, site):
    recommendations.request_scan()
    series = _section(recommendations.overview(), "series")
    assert _titles(series["new"]) == ["Sto New"]
    assert _titles(series["for_you"]) == ["Sto Genre"]
    assert series["new"][0]["why"] == {
        "genres": ["Drama", "Krimi"],
        "like": ["Sto Lib"],
    }
    assert {item["genre"] for item in series["taste"]} == {"Drama", "Krimi"}
    # The anime taste is not mixed with it
    anime = _section(recommendations.overview(), "anime")
    assert "Drama" not in {item["genre"] for item in anime["taste"]}
    assert (
        "sto genre",
        {"genre": "drama", "sort": "latest", "limit": 30},
    ) in site.lists


def test_a_switched_off_site_has_no_section(sto_library, site, monkeypatch):
    monkeypatch.setenv("ANIWORLD_ENABLE_STO", "0")
    recommendations.request_scan()
    keys = [section["key"] for section in recommendations.overview()["sections"]]
    assert keys == ["anime"]
    assert not [entry for entry in site.lists if entry[0].startswith("sto")]


def test_movies_list_new_ones_that_are_not_on_disk(library, site):
    (library / "Owned Movie.mkv").write_bytes(b"x")
    recommendations.request_scan()
    movies = recommendations.overview()["movies"]
    assert [movie["title"] for movie in movies["new"]] == ["New Movie"]
    assert movies["new"][0]["site"] == "megakino"
    # Without Jellyfin there is no movie taste and no genre page is read
    assert movies["for_you"] == [] and movies["taste"] == []
    assert not [e for e in site.lists if e[0] in ("filmpalast genre", "kinox genre")]


def test_a_movie_can_be_dismissed(client, enabled, library, site):
    recommendations.request_scan()
    assert (
        client.post("/api/recommendations/dismiss", json={"url": MOVIE}).status_code
        == 200
    )
    movies = client.get("/api/recommendations").get_json()["movies"]
    assert MOVIE not in [movie["url"] for movie in movies["new"]]


def test_s_to_series_go_where_most_s_to_series_are(sto_library, site, tmp_path):
    series_root = tmp_path / "serien"
    path_id = db.add_custom_path("Serien", str(series_root))
    _put_file(series_root / "Sto Other (2019)", "Sto Other")
    db.add_to_queue(
        title="Sto Other",
        series_url=f"{STO}/sto-other",
        episodes=[f"{STO}/sto-other/staffel-1/episode-1"],
        language="German Dub",
        provider="VOE",
        custom_path_id=path_id,
    )
    # Two S.to series: one in the default root, one here; anime stay apart
    _put_file(series_root / "Sto Third (2018)", "Sto Third")
    db.add_to_queue(
        title="Sto Third",
        series_url=f"{STO}/sto-third",
        episodes=[f"{STO}/sto-third/staffel-1/episode-1"],
        language="German Dub",
        provider="VOE",
        custom_path_id=path_id,
    )
    recommendations.queue_series(STO_NEW, "German Dub")
    item = next(row for row in db.get_queue() if row["series_url"] == STO_NEW)
    assert item["custom_path_id"] == path_id


# ---------------------------------------------------------------------------
# Coming soon and the watchlist
# ---------------------------------------------------------------------------
@pytest.fixture
def watching(monkeypatch):
    monkeypatch.setenv("ANIWORLD_WATCHLIST", "1")


def test_coming_soon_lists_new_series_without_an_episode(library, site, watching):
    recommendations.request_scan()
    overview = recommendations.overview()
    assert _titles(_section(overview, "anime")["soon"]) == ["Empty"]
    assert _titles(_section(overview, "series")["soon"]) == ["Sto Soon"]


def test_watchlist_api_is_gone_while_its_flag_is_off(client, enabled):
    assert client.get("/api/watchlist").status_code == 404
    assert client.post("/api/watchlist/check").status_code == 404


def test_a_watched_series_leaves_coming_soon(client, enabled, library, site, watching):
    recommendations.request_scan()
    response = client.post(
        "/api/watchlist",
        json={"url": EMPTY, "language": "German Sub", "title": "Empty"},
    )
    assert response.status_code == 200
    overview = client.get("/api/recommendations").get_json()
    assert _section(overview, "anime")["soon"] == []
    assert [(e["title"], e["language"]) for e in overview["watchlist"]] == [
        ("Empty", "German Sub")
    ]


def test_a_series_in_the_library_cannot_be_watched(
    client, enabled, library, site, watching
):
    response = client.post(
        "/api/watchlist", json={"url": OWNED, "language": "German Dub"}
    )
    assert response.status_code == 409


def test_the_check_waits_until_an_episode_is_out_in_the_language(
    library, site, watching
):
    from aniworld.web import watchlist

    watchlist.add(EMPTY, "German Dub", "Empty")
    assert watchlist.check_all() == {"waiting": 1}

    site.pages[EMPTY] = lambda: _series(
        EMPTY,
        "Empty",
        ["Action"],
        str(THIS_YEAR),
        [_season(EMPTY, 1, [(1, ["German Sub"])])],
    )
    assert watchlist.check_all() == {"other_language": 1}
    entry = watchlist.entries()[0]
    assert (entry["status"], entry["detail"]) == ("other_language", "German Sub")
    assert not [row for row in db.get_queue() if row["series_url"] == EMPTY]

    site.pages[EMPTY] = lambda: _series(
        EMPTY,
        "Empty",
        ["Action"],
        str(THIS_YEAR),
        [_season(EMPTY, 1, [(1, ["German Dub"]), (2, ["German Dub"]), (3, [])])],
    )
    assert watchlist.check_all() == {"queued": 1}
    assert watchlist.entries() == []
    item = next(row for row in db.get_queue() if row["series_url"] == EMPTY)
    assert item["source"] == "watchlist"
    assert item["language"] == "German Dub"
    assert item["total_episodes"] == 2


def test_a_check_that_cannot_read_the_page_keeps_the_entry(library, site, watching):
    from aniworld.web import watchlist

    watchlist.add(EMPTY, "German Dub", "Empty")

    def broken():
        raise ConnectionError("down")

    site.pages[EMPTY] = broken
    assert watchlist.check_all() == {"error": 1}
    assert watchlist.entries()[0]["status"] == "error"


def test_changing_the_language_of_a_watched_series(
    client, enabled, library, site, watching
):
    client.post("/api/watchlist", json={"url": EMPTY, "language": "German Dub"})
    client.post("/api/watchlist", json={"url": EMPTY, "language": "German Sub"})
    entries = client.get("/api/watchlist").get_json()["entries"]
    assert [entry["language"] for entry in entries] == ["German Sub"]
    client.delete("/api/watchlist", json={"url": EMPTY})
    assert client.get("/api/watchlist").get_json()["entries"] == []


def test_the_home_page_offers_watching_only_when_enabled(client, monkeypatch):
    assert '"WATCHLIST_ENABLED": false' in client.get("/").get_data(as_text=True)
    monkeypatch.setenv("ANIWORLD_WATCHLIST", "1")
    assert '"WATCHLIST_ENABLED": true' in client.get("/").get_data(as_text=True)


def test_the_watchlist_flag_survives_the_settings_api(client):
    assert client.put("/api/settings", json={"watchlist": True}).status_code == 200
    assert client.get("/api/settings").get_json()["watchlist"] is True
    assert "ANIWORLD_WATCHLIST=1" in client.get("/api/settings/env").get_data(
        as_text=True
    )


# ---------------------------------------------------------------------------
# Jellyfin's watched progress
# ---------------------------------------------------------------------------
def test_watched_series_weigh_more_in_the_taste():
    library = [
        {"title": "Watched", "genres": ["Action"]},
        {"title": "Dropped", "genres": ["Romance"]},
    ]
    assert recommendations.taste(library) == {"Action": 0.5, "Romance": 0.5}
    weights = recommendations.taste(library, {"Watched": 1.0, "Dropped": 0.25})
    assert weights == {"Action": 0.8, "Romance": 0.2}


def test_jellyfin_progress_is_read_per_library_folder(library, site, monkeypatch):
    from aniworld.web import jellyfin

    recommendations.request_scan()
    monkeypatch.setattr(
        jellyfin, "series_progress", lambda: {"Example (2020) [imdbid-tt1]": 0.0}
    )
    _copies, linked = recommendations.library_series()
    weights = recommendations.watched_weights(
        linked["anime"], db.recommendation_metas()
    )
    assert weights == {"Example": recommendations.UNWATCHED_WEIGHT}


def test_without_jellyfin_every_series_counts_fully(library, site):
    _copies, linked = recommendations.library_series()
    assert recommendations.watched_weights(linked["anime"], {}) == {}


# ---------------------------------------------------------------------------
# When a scan is due
# ---------------------------------------------------------------------------
def test_a_recent_complete_scan_is_not_repeated(library, site):
    recommendations.request_scan()
    site.fetched.clear()
    assert recommendations.request_scan() is None
    assert site.fetched == []


def test_a_scan_cut_short_by_a_restart_runs_again(library, site):
    recommendations.request_scan()
    # A later scan started but the container went down before it finished
    db.set_recommendation_state(recommendations.STATE_STARTED_AT, time.time() + 1)
    assert recommendations.request_scan() is True


def test_a_site_without_candidates_makes_the_scan_due(library, site):
    recommendations.request_scan()
    candidates = db.get_recommendation_state(recommendations.STATE_CANDIDATES)
    del candidates["series"]
    db.set_recommendation_state(recommendations.STATE_CANDIDATES, candidates)
    assert recommendations.request_scan() is True


def test_posters_go_through_the_image_proxy(library, site):
    recommendations.request_scan()
    # The stub series pages carry no poster; give one
    metas = db.recommendation_metas()
    data = dict(metas[FRESH]["data"], poster="https://aniworld.to/media/fresh.jpg")
    db.save_recommendation_meta(FRESH, time.time(), data)
    fresh = _anime(recommendations.overview())["new"][0]
    assert fresh["poster"].startswith("/api/proxy-image?url=https%3A%2F%2Faniworld.to")
    movie = recommendations.overview()["movies"]["new"][0]
    assert movie["poster"].startswith("/api/proxy-image?url=")


# ---------------------------------------------------------------------------
# Movies ranked by the movie library in Jellyfin
# ---------------------------------------------------------------------------
@pytest.fixture
def jellyfin_movies(monkeypatch):
    from aniworld.web import jellyfin

    movies = [
        {"title": "Alien", "genres": ["Science Fiction", "Horror"], "watched": 1.0},
        {
            "title": "Interstellar",
            "genres": ["Science Fiction", "Drama"],
            "watched": 1.0,
        },
        {"title": "Some Comedy", "genres": ["Komödie"], "watched": 0.0},
    ]
    monkeypatch.setattr(jellyfin, "library_movies", lambda: movies)
    return movies


def test_movie_genres_from_both_languages_get_one_name():
    assert recommendations.movie_genre("Science Fiction") == "Sci-Fi"
    assert recommendations.movie_genre("sci-fi") == "Sci-Fi"
    assert recommendations.movie_genre("Komödie") == "Komödie"
    assert recommendations.movie_genre("Comedy") == "Komödie"
    assert recommendations.movie_genre("Kriegsfilm") == "Krieg"
    assert recommendations.movie_genre("Englisch") is None


def test_the_movie_taste_follows_what_was_watched(jellyfin_movies):
    weights, metas = recommendations.movie_taste()
    assert max(weights, key=weights.get) == "Sci-Fi"
    assert weights["Komödie"] < weights["Horror"]
    assert [meta["title"] for meta in metas] == ["Alien", "Interstellar", "Some Comedy"]


def test_movies_from_the_genre_pages_of_the_movie_taste(
    library, site, jellyfin_movies, monkeypatch
):
    monkeypatch.setenv(site_env_key("kinox"), "1")
    recommendations.request_scan()
    movies = recommendations.overview()["movies"]
    assert [movie["title"] for movie in movies["for_you"]] == [
        "Space Film",
        "Twice (2024)",
    ]
    space = movies["for_you"][0]
    assert space["genres"] == ["Sci-Fi"]
    assert space["why"]["genres"] == ["Sci-Fi"]
    assert space["poster"].startswith("/api/proxy-image?url=")
    assert movies["taste"][0]["genre"] == "Sci-Fi"
    assert movies["library"] == 3
    # Only the genres the site lists are read, the strongest first
    assert ("filmpalast genre", "Sci-Fi") in site.lists
    assert ("kinox genre", "Sci-Fi") in site.lists


def test_a_film_on_several_sites_is_kept_once(library, site, jellyfin_movies):
    recommendations.request_scan()
    stored = db.get_recommendation_state(recommendations.STATE_MOVIES)
    assert [movie["title"] for movie in stored].count("Twice (2024)") == 1
    twice = next(movie for movie in stored if movie["title"] == "Twice (2024)")
    assert twice["site"] == "filmpalast"


def test_movies_kept_before_genres_were_read_still_show_as_new(library, site):
    db.set_recommendation_state(
        recommendations.STATE_MOVIES,
        [
            {
                "url": MOVIE,
                "title": "Old Entry",
                "poster": "",
                "site": "megakino",
                "site_label": "MegaKino",
            }
        ],
    )
    movies = recommendations.overview()["movies"]
    assert [movie["title"] for movie in movies["new"]] == ["Old Entry"]


# ---------------------------------------------------------------------------
# Genres and rating from each movie's page
# ---------------------------------------------------------------------------
TWICE = MOVIE_DUPLICATE_CARD["url"]


def _movie_titles(movies, group):
    return [movie["title"] for movie in movies[group]]


def test_a_new_movie_gets_its_genres_and_rating_from_its_page(
    library, site, jellyfin_movies
):
    site.movie_pages[MOVIE] = {
        "genres": ["Sci-Fi", "Horror"],
        "rating": 7.4,
        "rating_source": "Kinopoisk",
    }
    recommendations.request_scan()
    movies = recommendations.overview()["movies"]
    new = movies["new"][0]
    assert new["title"] == "New Movie"
    assert new["genres"] == ["Horror", "Sci-Fi"]
    assert (new["rating"], new["rating_source"]) == (7.4, "Kinopoisk")
    assert new["score"] >= recommendations.MIN_SCORE


def test_new_movies_outside_the_movie_taste_are_hidden(library, site, jellyfin_movies):
    (library / "Owned Movie.mkv").write_bytes(b"x")
    site.movie_pages[MOVIE] = {"genres": ["Western"], "rating": 8.0}
    recommendations.request_scan()
    movies = recommendations.overview()["movies"]
    assert _movie_titles(movies, "new") == []
    assert movies["hidden"]["off_taste"] == 1


def test_badly_rated_movies_are_hidden(library, site, jellyfin_movies):
    site.movie_pages[MOVIE_SCIFI] = {"genres": ["Sci-Fi"], "rating": 3.9}
    recommendations.request_scan()
    movies = recommendations.overview()["movies"]
    assert "Space Film" not in _movie_titles(movies, "for_you")
    assert movies["hidden"]["low_rated"] == 1


def test_the_better_rated_of_two_equal_matches_comes_first(
    library, site, jellyfin_movies
):
    site.movie_pages[MOVIE_SCIFI] = {"genres": ["Sci-Fi"], "rating": 6.0}
    site.movie_pages[TWICE] = {"genres": ["Sci-Fi"], "rating": 8.1}
    recommendations.request_scan()
    movies = recommendations.overview()["movies"]
    assert _movie_titles(movies, "for_you") == ["Twice (2024)", "Space Film"]


def test_a_movie_page_is_read_once_a_month(library, site, jellyfin_movies):
    (library / "Owned Movie.mkv").write_bytes(b"x")
    recommendations.request_scan()
    assert sorted(site.movies_read) == sorted([MOVIE, MOVIE_SCIFI, TWICE])
    site.movies_read.clear()
    recommendations.request_scan(force=True)
    assert site.movies_read == []


def test_owned_movies_are_not_read(library, site, jellyfin_movies):
    (library / "Owned Movie.mkv").write_bytes(b"x")
    recommendations.request_scan()
    assert MOVIE_OWNED not in site.movies_read


def test_a_failed_movie_page_is_tried_again_later(
    library, site, jellyfin_movies, monkeypatch
):
    def broken(url):
        raise RuntimeError("blocked")

    monkeypatch.setattr(recommendations, "read_movie_page", broken)
    recommendations.request_scan()
    pages = db.get_recommendation_state(recommendations.STATE_MOVIE_PAGES)
    assert pages[MOVIE]["error"] == "blocked"
    # Space Film still counts by the genre page it was found on
    movies = recommendations.overview()["movies"]
    assert "Space Film" in _movie_titles(movies, "for_you")


def test_the_page_names_genres_once_and_prefers_the_imdb_rating(monkeypatch):
    import aniworld.entry

    kinox_series = SimpleNamespace(
        genres=["Science Fiction", "Englisch", "Action"],
        imdb_rating=6.2,
        release_year="2026",
    )
    pages = {
        "kinox": SimpleNamespace(series=kinox_series),
        "megakino": SimpleNamespace(genres=["Drama"], kinopoisk_rating="6,4"),
    }
    monkeypatch.setattr(aniworld.entry, "model_for_url", pages.get)
    assert recommendations.read_movie_page("kinox") == {
        "genres": ["Action", "Sci-Fi"],
        "year": 2026,
        "rating": 6.2,
        "rating_source": "IMDb",
    }
    assert recommendations.read_movie_page("megakino") == {
        "genres": ["Drama"],
        "year": None,
        "rating": 6.4,
        "rating_source": "Kinopoisk",
    }


def test_kinox_shows_the_imdb_rating():
    from aniworld.models.kinox.series import KinoxSeries

    series = KinoxSeries.__new__(KinoxSeries)
    series._KinoxSeries__html = (
        '<div class="IMDBRatingLabel">6.2\n / 10 :: 2764 Votes</div>'
    )
    assert series.imdb_rating == 6.2


def test_megakino_shows_the_kinopoisk_rating_with_a_dot():
    from aniworld.models.megakino.series import MegaKinoEpisode

    series = MegaKinoEpisode.__new__(MegaKinoEpisode)
    html = (
        '<div class="pmovie__subrating pmovie__subrating--kp">'
        '<img src="/templates/popcornie-dark/images/no-img.png" alt="">6.4</div>'
    )
    series._MegaKinoEpisode__html = html
    series._MegaKinoEpisode__kinopoisk_rating = None
    assert series.kinopoisk_rating == "6.4"


def test_movies_kept_before_their_pages_were_read_are_not_hidden(
    library, site, jellyfin_movies
):
    db.set_recommendation_state(
        recommendations.STATE_MOVIES,
        [
            {
                "url": MOVIE,
                "title": "Old Entry",
                "poster": "",
                "site": "megakino",
                "site_label": "MegaKino",
                "genres": [],
                "sources": ["new"],
            }
        ],
    )
    movies = recommendations.overview()["movies"]
    assert _movie_titles(movies, "new") == ["Old Entry"]
    assert movies["hidden"]["off_taste"] == 0


# ---------------------------------------------------------------------------
# One entry per film
# ---------------------------------------------------------------------------
def _movie(url, title, **extra):
    return {"url": url, "title": title, "genres": [], "sources": ["new"], **extra}


def _merged_titles(movies):
    return sorted(
        [version["title"] for version in group]
        for group in recommendations.merge_duplicate_movies(movies)
    )


def test_filmo_names_a_film_in_english_and_in_its_address_in_german():
    movies = [
        _movie("https://filmo.to/movies/die-odyssee", "The Odyssey"),
        _movie("https://moflix-stream.xyz/titles/1", "Die Odyssee"),
        _movie("https://filmo.to/movies/vaiana-1", "Moana"),
        _movie("https://moflix-stream.xyz/titles/2", "Vaiana"),
        _movie("https://filmo.to/movies/verruckt-nach-ihr", "Crazy About Her"),
        _movie("https://filmpalast.to/stream/verruckt-nach-ihr", "Verrückt nach ihr"),
    ]
    assert _merged_titles(movies) == [
        ["Die Odyssee", "The Odyssey"],
        ["Vaiana", "Moana"],
        ["Verrückt nach ihr", "Crazy About Her"],
    ]


def test_the_german_version_is_shown_before_the_english_one():
    movies = [
        _movie(
            "https://filmpalast.to/stream/avengers-doomsday-english",
            "Avengers: Doomsday *ENGLISH*",
            rating=6.8,
        ),
        _movie("https://filmo.to/movies/avengers-doomsday", "Avengers: Doomsday"),
    ]
    [group] = recommendations.merge_duplicate_movies(movies)
    assert group[0]["title"] == "Avengers: Doomsday"


def test_a_subtitle_names_the_film_only_with_the_same_year():
    movies = [
        _movie(
            "https://filmo.to/movies/forgotten-island", "Forgotten Island", year=2026
        ),
        _movie(
            "https://filmpalast.to/stream/forgotten-island-die-vergessene-insel",
            "Forgotten Island - Die vergessene Insel",
            year=2026,
        ),
        _movie(
            "https://filmpalast.to/stream/divergent",
            "Die Bestimmung - Divergent",
            year=2014,
        ),
        _movie(
            "https://filmpalast.to/stream/insurgent",
            "Die Bestimmung - Insurgent",
            year=2015,
        ),
    ]
    assert _merged_titles(movies) == [
        ["Die Bestimmung - Divergent"],
        ["Die Bestimmung - Insurgent"],
        ["Forgotten Island", "Forgotten Island - Die vergessene Insel"],
    ]


def test_duplicate_movies_show_once_and_english_only_ones_are_marked(
    library, site, jellyfin_movies
):
    db.set_recommendation_state(
        recommendations.STATE_MOVIES,
        [
            _movie(
                "https://filmpalast.to/stream/godzilla-minus-zero-english",
                "Godzilla Minus Zero *ENGLISH*",
                site="filmpalast",
                site_label="FilmPalast",
                genres=["Sci-Fi"],
                rating=8.1,
            ),
            _movie(
                "https://filmpalast.to/stream/space-film-english",
                "Space Film *ENGLISH*",
                site="filmpalast",
                site_label="FilmPalast",
                genres=["Sci-Fi"],
                rating=7.0,
            ),
            _movie(
                MOVIE_SCIFI,
                "Space Film",
                site="filmpalast",
                site_label="FilmPalast",
                genres=["Sci-Fi", "Horror"],
                rating=7.2,
            ),
        ],
    )
    movies = recommendations.overview()["movies"]
    shown = {movie["title"]: movie["english"] for movie in movies["new"]}
    assert shown == {"Godzilla Minus Zero *ENGLISH*": True, "Space Film": False}


def test_a_dismissed_version_hides_the_film(library, site):
    db.set_recommendation_state(
        recommendations.STATE_MOVIES,
        [
            _movie(TWICE, "Twice", site="filmpalast", site_label="FilmPalast"),
            _movie(
                "https://filmo.to/movies/twice",
                "Twice",
                site="filmo",
                site_label="Filmo",
            ),
        ],
    )
    recommendations.dismiss(TWICE)
    assert recommendations.overview()["movies"]["new"] == []


def test_a_merged_film_keeps_the_rating_of_another_version(library, site):
    db.set_recommendation_state(
        recommendations.STATE_MOVIES,
        [
            _movie(
                "https://filmo.to/movies/geklaute-weihnachten",
                "The Man with the Bag",
                site="filmo",
                site_label="Filmo",
                rating=5.6,
                rating_source="IMDb",
                year=2026,
            ),
            _movie(
                "https://filmpalast.to/stream/geklaute-weihnachten",
                "Geklaute Weihnachten",
                site="filmpalast",
                site_label="FilmPalast",
                rating=None,
            ),
        ],
    )
    [movie] = recommendations.overview()["movies"]["new"]
    assert (movie["title"], movie["rating"], movie["year"]) == (
        "Geklaute Weihnachten",
        5.6,
        2026,
    )
