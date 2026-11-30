"""AniWorld pages that are not the page asked for raise instead of parsing empty."""

from types import SimpleNamespace

import pytest

from aniworld.models import AniworldEpisode, AniworldSeason, AniworldSeries
from aniworld.models.aniworld_to import http
from aniworld.models.aniworld_to.http import AniworldPageError
from aniworld.web import autosync

SERIES = "https://aniworld.to/anime/stream/example"

SERIES_PAGE = """
<div class="series-title"><h1><span>Example</span></h1></div>
<ul><li><a href="/anime/stream/example/staffel-1">1</a></li></ul>
"""

CHALLENGE_PAGE = """<!DOCTYPE html><html><head><title>Just a moment...</title>
<script src="/cdn-cgi/challenge-platform/h/b/orchestrate/chl_page/v1"></script>
</head><body></body></html>"""

MAINTENANCE_PAGE = "<html><body><h1>Wartungsarbeiten</h1></body></html>"


@pytest.fixture
def serve(monkeypatch):
    def use(text, status_code=200):
        response = SimpleNamespace(text=text, status_code=status_code)
        monkeypatch.setattr(http.GLOBAL_SESSION, "get", lambda *a, **k: response)

    return use


def test_a_normal_series_page_is_parsed(serve):
    serve(SERIES_PAGE)
    series = AniworldSeries(SERIES)
    assert series.title == "Example"
    assert [season.url for season in series.seasons] == [f"{SERIES}/staffel-1"]


@pytest.mark.parametrize(
    "make",
    [
        lambda: AniworldSeries(SERIES).seasons,
        lambda: AniworldSeason(f"{SERIES}/staffel-1").episodes,
        lambda: AniworldEpisode(f"{SERIES}/staffel-1/episode-1").provider_data,
    ],
    ids=["series", "season", "episode"],
)
@pytest.mark.parametrize("status", [403, 500, 503])
def test_an_http_error_raises(serve, make, status):
    serve(MAINTENANCE_PAGE, status_code=status)
    with pytest.raises(AniworldPageError, match=f"HTTP {status}"):
        make()


def test_a_challenge_page_raises(serve):
    serve(CHALLENGE_PAGE)
    with pytest.raises(AniworldPageError, match="challenge"):
        _ = AniworldSeries(SERIES).seasons


def test_a_series_page_without_a_title_names_the_problem(serve):
    serve(MAINTENANCE_PAGE)
    with pytest.raises(AniworldPageError, match="No series title"):
        _ = AniworldSeries(SERIES).title_cleaned


def test_autosync_reports_a_series_without_seasons_as_an_error():
    with pytest.raises(RuntimeError, match="no seasons"):
        autosync._missing_episodes(SimpleNamespace(seasons=[]), set())
