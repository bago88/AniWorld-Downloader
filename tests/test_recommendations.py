"""The recommendations page.

The site is never contacted: series pages and AniWorld's lists are stand-ins
that count how often they are read, and the scan runs in the test's thread.
"""

from datetime import datetime
from types import SimpleNamespace

import pytest

from aniworld.web import db, missing, recommendations

BASE = "https://aniworld.to/anime/stream"
OWNED = f"{BASE}/example"
FRESH = f"{BASE}/fresh"
OLD_MATCH = f"{BASE}/old-match"
OLD_MISMATCH = f"{BASE}/old-mismatch"
EMPTY = f"{BASE}/empty"
ON_DISK = f"{BASE}/on-disk"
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
    }


@pytest.fixture
def site(monkeypatch):
    """Serve the stand-in pages and lists, counting what is read."""
    served = SimpleNamespace(fetched=[], pages=_catalogue_pages(), lists=[])

    def series_cls(url):
        served.fetched.append(url)
        return served.pages[url]()

    def resolve(url):
        if not url.startswith("https://aniworld.to/"):
            raise ValueError(f"Unsupported URL: {url}")
        return SimpleNamespace(name="AniWorld", series_cls=series_cls)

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
    )
    monkeypatch.setattr(missing, "resolve_provider", resolve)
    monkeypatch.setattr(recommendations, "resolve_provider", resolve)
    monkeypatch.setattr(recommendations, "_catalogue", lambda: served.catalogue)
    return served


@pytest.fixture(autouse=True)
def inline_scan(monkeypatch):
    recommendations.reset()
    missing.reset()
    monkeypatch.setattr(recommendations, "start_scan_thread", recommendations.run_scan)
    monkeypatch.setattr(missing, "REQUEST_PAUSE", 0)
    monkeypatch.setattr(missing, "REQUEST_PAUSE_WHILE_DOWNLOADING", 0)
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
    overview = recommendations.overview()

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
    genres = {item["genre"] for item in recommendations.overview()["taste"]}
    assert "Ger" not in genres


def test_series_without_a_released_episode_are_left_out(library, site):
    recommendations.request_scan()
    overview = recommendations.overview()
    assert EMPTY in site.fetched
    assert "Empty" not in _titles(overview["new"] + overview["for_you"])


def test_series_in_the_library_are_left_out_even_without_a_link(library, site):
    recommendations.request_scan()
    overview = recommendations.overview()
    shown = _titles(overview["new"] + overview["for_you"])
    assert "Example" not in shown
    assert "On Disk" not in shown


def test_the_strongest_library_genres_are_searched(library, site):
    recommendations.request_scan()
    assert ("genre", "action") in site.lists
    assert ("genre", "fantasy") in site.lists


def test_a_library_without_links_still_gets_new_series(downloads, site):
    recommendations.request_scan()
    overview = recommendations.overview()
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
    assert site.fetched == [EMPTY]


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
    assert "Fresh" not in _titles(overview["new"])
    assert overview["dismissed"] == [{"series_url": FRESH, "title": "Fresh"}]

    client.delete("/api/recommendations/dismiss", json={"url": FRESH})
    assert "Fresh" in _titles(client.get("/api/recommendations").get_json()["new"])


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
    fresh = client.get("/api/recommendations").get_json()["new"][0]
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
    old = recommendations.overview()["for_you"][0]
    # Old Match is only out in German Sub, so that is what it offers
    assert old["languages"] == ["German Sub"]
    assert old["language"] == "German Sub"
    assert recommendations.preferred_language() == "German Dub"
