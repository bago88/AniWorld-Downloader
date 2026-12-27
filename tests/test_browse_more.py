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


# ---------------------------------------------------------------------------
# Series and movie sites
# ---------------------------------------------------------------------------
def page_of(text, reads):
    def get(url, **kwargs):
        reads.append(url)
        return SimpleNamespace(text=text, raise_for_status=lambda: None)

    return get


FILMPALAST_PAGE = """
<li class="slider-li" data-details="1">
  <a href="//filmpalast.to/stream/first" class="button">Play</a>
  <span class = "sliderReleaseTitle rb">First.2026.German.MIC.Dubbed.1080p.TSx264-GRP</span>
</li>
<li class="slider-li" data-details="2">
  <a href="//filmpalast.to/stream/second" class="button">Play</a>
  <span class = "sliderReleaseTitle rb">Second.2026.German.DL.1080p.WEB.h264-GRP</span>
</li>
<article class="liste"><h2><a href="//filmpalast.to/stream/first" title="First">First</a></h2>
<img src="/files/first.jpg" class="cover-opacity"></article>
<article class="liste"><h2><a href="//filmpalast.to/stream/second" title="Second">Second</a></h2></article>
<article class="liste"><h2><a href="//filmpalast.to/stream/third" title="Third">Third</a></h2></article>
<a class="pageing" href='https://filmpalast.to/movies/top/page/3'>3</a>
"""


def test_a_filmpalast_page_is_read_with_qualities_and_its_next_page(monkeypatch):
    reads = []
    monkeypatch.setattr(
        search, "GLOBAL_SESSION", SimpleNamespace(get=page_of(FILMPALAST_PAGE, reads))
    )
    data = search.fetch_filmpalast_list("top", 2)
    assert [(card["title"], card["quality"]) for card in data["results"]] == [
        ("First", "TS"),
        ("Second", "1080p"),
        ("Third", ""),
    ]
    assert data["has_more"] is True
    assert reads == ["https://filmpalast.to/movies/top/page/2"]
    assert search.fetch_filmpalast_list("top", 3)["has_more"] is False


@pytest.mark.parametrize(
    ("release", "quality"),
    [
        ("Dune.3.2026.German.MIC.Dubbed.1080p.CAM.x264-GRP", "CAM"),
        ("Avengers.2026.German.TELESYNC.1080p.x264-GRP", "TS"),
        ("Movie.2026.German.DL.720p.WEB.h264-GRP", "720p"),
        ("Tsunami.Story.2026.German.DL.WEB-GRP", ""),
    ],
)
def test_release_names_give_a_short_quality(release, quality):
    assert search.release_quality(release) == quality


def test_a_filmo_page_is_read_with_its_next_page(monkeypatch):
    reads = []
    text = (
        '<a href="/movies/first"><span class="movie-poster-grid-card__title">First</span></a>'
        '<a href="https://filmo.to/movies?page=3" rel="next">'
    )
    monkeypatch.setattr(
        search, "GLOBAL_SESSION", SimpleNamespace(get=page_of(text, reads))
    )
    data = search.fetch_filmo_page(2)
    assert [card["title"] for card in data["results"]] == ["First"]
    assert data["has_more"] is True
    assert reads == ["https://filmo.to/movies?page=2"]


def test_the_whole_popular_series_page_starts_at_the_most_watched(monkeypatch):
    html = (
        '<h2>Neue Staffeln</h2><a href="/serie/new-one"><img alt="New" src="/n.jpg"></a>'
        '<h2>Meistgesehen gerade</h2><a href="/serie/top"><img alt="Top" src="/t.jpg"></a>'
        '<h3>Action</h3><a href="/serie/action-hit/staffel-2"><img alt="Hit" src="/h.jpg"></a>'
    )
    monkeypatch.setattr(search, "_fetch_series_homepage", lambda: html)
    assert [card["title"] for card in search.fetch_all_popular_series()] == [
        "Top",
        "Hit",
    ]


def test_kinox_popular_page_is_read_as_cards(monkeypatch):
    reads = []
    text = (
        '<td class="Opt leftOpt Headlne"><a href="/Stream/Some_Movie.html" title="Some Movie (2025)">'
        '<div class="Thumb"><img src="/thumbs/some.jpg"></div></a></td>'
    )
    monkeypatch.setattr(
        search, "GLOBAL_SESSION", SimpleNamespace(get=page_of(text, reads))
    )
    cards = search.fetch_kinox_popular_movies()
    assert [card["title"] for card in cards] == ["Some Movie"]
    assert reads[0].endswith("/Popular-Movies.html")


MORE_PATHS = [
    "/api/popular-series/all",
    "/api/filmpalast-movies/more",
    "/api/filmpalast-top",
    "/api/filmpalast-top/more",
    "/api/filmo-movies/more",
    "/api/kinox-popular",
    "/api/kinox-popular/all",
]


@pytest.mark.parametrize("path", MORE_PATHS)
def test_the_site_endpoints_are_gone_while_the_flag_is_off(client, path):
    assert client.get(path).status_code == 404


@pytest.fixture
def filmpalast_pages(monkeypatch):
    """Three pages per list, posters from the site; records what is asked."""
    asked = []

    def fetch(listing, page):
        asked.append((listing, page))
        return {
            "results": [
                {
                    "title": f"{listing}-{page}",
                    "url": f"{listing}/{page}",
                    "poster_url": "https://filmpalast.to/p.jpg",
                    "quality": "1080p",
                }
            ],
            "has_more": page < 3,
        }

    monkeypatch.setattr(api_media, "fetch_filmpalast_list", fetch)
    return asked


def test_paged_movies_point_to_their_next_page(client, enabled, filmpalast_pages):
    first = client.get("/api/filmpalast-top/more").get_json()
    assert first["next"] == {"page": 2}
    assert first["results"][0]["quality"] == "1080p"
    assert first["results"][0]["poster_url"].startswith("/api/proxy-image")
    assert client.get("/api/filmpalast-movies/more?page=3").get_json()["next"] is None
    client.get("/api/filmpalast-top/more?page=1")
    assert filmpalast_pages == [("top", 1), ("new", 3)]


@pytest.mark.parametrize("query", ["page=x", "page=21"])
def test_odd_pages_are_refused(client, enabled, filmpalast_pages, query):
    assert client.get(f"/api/filmpalast-top/more?{query}").status_code == 400
    assert filmpalast_pages == []


def test_kinox_popular_row_and_list_share_one_read(client, enabled, monkeypatch):
    calls = []

    def fetch():
        calls.append(1)
        return [
            {"title": f"Movie {n}", "url": f"u{n}", "poster_url": ""} for n in range(60)
        ]

    monkeypatch.setattr(api_media, "fetch_kinox_popular_movies", fetch)
    assert len(client.get("/api/kinox-popular").get_json()["results"]) == 30
    assert len(client.get("/api/kinox-popular/all").get_json()["results"]) == 60
    assert calls == [1]


def test_the_site_rows_and_buttons_are_only_there_when_enabled(client, monkeypatch):
    keys = (
        'data-more="popular_series_all"',
        'data-more="filmpalast_movies_more"',
        'data-row="filmpalast_top"',
        'data-more="filmo_movies_more"',
        'data-row="kinox_popular"',
    )
    for site in ("sto", "kinox", "filmpalast", "filmo"):
        monkeypatch.setenv(f"ANIWORLD_ENABLE_{site.upper()}", "1")
    html = client.get("/").get_data(as_text=True)
    assert not any(key in html for key in keys)
    monkeypatch.setenv("ANIWORLD_BROWSE_MORE", "1")
    html = client.get("/").get_data(as_text=True)
    assert all(key in html for key in keys)


# ---------------------------------------------------------------------------
# Quality of an opened movie, read from the page the dialog loads anyway
# ---------------------------------------------------------------------------
def test_filmpalast_names_the_release_of_a_movie(monkeypatch):
    from aniworld.models.filmpalast_to.episode import FilmPalastEpisode

    movie = FilmPalastEpisode("https://filmpalast.to/stream/david-2025")
    page = (
        '<span id="release_text" style="vertical-align: top;" class="rb">'
        "David.2025.German.DL.1080p.BluRay.x264-TM\u200b&nbsp;&nbsp;<a href=x>"
    )
    monkeypatch.setattr(type(movie), "_html", property(lambda self: page))
    assert movie.release_name == "David.2025.German.DL.1080p.BluRay.x264-TM"
    assert movie.quality == "1080p"


def test_filmo_takes_the_best_resolution_of_its_hosters(monkeypatch):
    from aniworld.models.filmo_to.episode import FilmoEpisode

    movie = FilmoEpisode("https://filmo.to/movies/lol")
    chips = "".join(
        f'<span class="provider-chip__metadata-tag">{tag}</span>'
        for tag in ("WEB", "720p", "WEB", "1080p")
    )
    movie.__dict__["_html"] = chips
    assert movie.release_name == "WEB 720p 1080p"
    assert movie.quality == "1080p"
