"""The "Load more" buttons under the new and popular animes on the home page."""

from types import SimpleNamespace

import pytest

from aniworld import search
from aniworld.web.views import api_media

CARDS_HTML = """
<a class="show-card" href="/anime/stream/first"><img alt="First" data-src="/a.jpg"></a>
<a class="show-card" href="/anime/stream/second"><img alt="Second" data-src="/b.jpg"></a>
<a class="other" href="/anime/stream/not-a-card"><img alt="Nope"></a>
"""


@pytest.fixture(autouse=True)
def empty_browse_cache():
    api_media._browse_cache.clear()
    yield
    api_media._browse_cache.clear()


@pytest.fixture
def enabled(monkeypatch):
    monkeypatch.setenv("ANIWORLD_BROWSE_MORE", "1")


@pytest.fixture
def popular_page(monkeypatch):
    """Serve the popular page from CARDS_HTML and count the reads."""
    reads = []

    def get(url, timeout=None):
        reads.append(url)
        return SimpleNamespace(text=CARDS_HTML, raise_for_status=lambda: None)

    monkeypatch.setattr(search, "GLOBAL_SESSION", SimpleNamespace(get=get))
    return reads


def test_the_popular_page_is_read_as_cards(popular_page):
    cards = search.fetch_all_popular_animes()
    assert [card["title"] for card in cards] == ["First", "Second"]
    assert popular_page == [search.POPULAR_URL]


def test_a_failed_read_gives_none(monkeypatch):
    def get(url, timeout=None):
        raise ConnectionError("down")

    monkeypatch.setattr(search, "GLOBAL_SESSION", SimpleNamespace(get=get))
    assert search.fetch_all_popular_animes() is None


def test_the_endpoint_is_gone_while_the_flag_is_off(client):
    assert client.get("/api/popular-animes/all").status_code == 404


def test_the_endpoint_serves_the_whole_list_once_per_hour(client, enabled, monkeypatch):
    calls = []

    def fetch():
        calls.append(1)
        return [
            {"title": f"Anime {n}", "url": f"u{n}", "poster_url": ""} for n in range(40)
        ]

    monkeypatch.setattr(
        api_media,
        "_popular_all_view",
        api_media._make_browse_view("popular_animes_all", fetch),
    )
    first = client.get("/api/popular-animes/all").get_json()["results"]
    client.get("/api/popular-animes/all")
    assert len(first) == 40
    assert len(calls) == 1


def test_the_button_is_only_on_the_home_page_when_enabled(client, monkeypatch):
    assert "data-more=" not in client.get("/").get_data(as_text=True)
    monkeypatch.setenv("ANIWORLD_BROWSE_MORE", "1")
    html = client.get("/").get_data(as_text=True)
    assert 'data-more="popular_animes_all"' in html
    assert 'data-more="new_animes_more"' in html


def test_the_flag_survives_the_settings_api(client):
    assert client.put("/api/settings", json={"browse_more": True}).status_code == 200
    assert client.get("/api/settings").get_json()["browse_more"] is True
    assert "ANIWORLD_BROWSE_MORE=1" in client.get("/api/settings/env").get_data(
        as_text=True
    )


# ---------------------------------------------------------------------------
# New animes: AniWorld's year pages
# ---------------------------------------------------------------------------
def test_a_year_page_is_read_with_its_next_page(monkeypatch):
    reads = []

    def get(url, timeout=None):
        reads.append(url)
        html = CARDS_HTML + '<a rel="next" href="/jahr/2026?page=3">'
        return SimpleNamespace(text=html, raise_for_status=lambda: None)

    monkeypatch.setattr(search, "GLOBAL_SESSION", SimpleNamespace(get=get))
    data = search.fetch_year_animes(2026, 2)
    assert [card["title"] for card in data["results"]] == ["First", "Second"]
    assert data["has_more"] is True
    assert reads == ["https://aniworld.to/jahr/2026?page=2"]


@pytest.fixture
def years(monkeypatch):
    """2027, 2026, 2025 with two pages each; records what is asked."""
    asked = []

    def fetch(year, page):
        asked.append((year, page))
        return {
            "results": [{"title": f"{year}-{page}", "url": f"{year}/{page}"}],
            "has_more": page < 2,
        }

    monkeypatch.setattr(api_media, "fetch_year_animes", fetch)
    monkeypatch.setattr(api_media, "_new_animes_years", lambda: [2027, 2026, 2025])
    return asked


def test_the_new_animes_endpoint_is_gone_while_the_flag_is_off(client):
    assert client.get("/api/new-animes/more").status_code == 404


def test_new_animes_walk_the_year_pages_newest_first(client, enabled, years):
    first = client.get("/api/new-animes/more").get_json()
    assert first["results"][0]["title"] == "2027-1"
    assert first["next"] == {"year": 2027, "page": 2}

    end_of_year = client.get("/api/new-animes/more?year=2027&page=2").get_json()
    assert end_of_year["next"] == {"year": 2026, "page": 1}

    last = client.get("/api/new-animes/more?year=2025&page=2").get_json()
    assert last["next"] is None


def test_a_year_page_is_kept_for_an_hour(client, enabled, years):
    client.get("/api/new-animes/more?year=2026&page=1")
    client.get("/api/new-animes/more?year=2026&page=1")
    assert years == [(2026, 1)]


@pytest.mark.parametrize("query", ["year=2010", "year=abc", "page=x"])
def test_odd_cursors_are_refused(client, enabled, years, query):
    assert client.get(f"/api/new-animes/more?{query}").status_code == 400
    assert years == []
