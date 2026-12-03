"""The season list: pages loaded side by side and a checkmark for seasons on disk."""

import threading
from functools import cached_property
from types import SimpleNamespace

import pytest

from aniworld.config import GLOBAL_SESSION
from aniworld.models import AniworldEpisode, SerienstreamEpisode
from aniworld.web import media
from aniworld.web.views import api_media

SERIES = "https://aniworld.to/anime/stream/example"


def _episode(index, english=None):
    return SimpleNamespace(
        season_episode_number=index, listed_episode_number=english or index
    )


def _season(number, episodes, url=None, languages=None):
    return SimpleNamespace(
        url=url or f"{SERIES}/staffel-{number}",
        season_number=number,
        episodes=episodes,
        episode_count=len(episodes),
        are_movies=False,
        episode_languages=languages or {},
    )


@pytest.fixture
def serve(monkeypatch):
    """Answer /api/seasons from these seasons as an AniWorld series."""

    def use(seasons):
        series = SimpleNamespace(seasons=seasons)
        provider = SimpleNamespace(name="AniWorld", series_cls=lambda url: series)
        monkeypatch.setattr(api_media, "resolve_provider", lambda url: provider)

    return use


@pytest.fixture
def on_disk(monkeypatch):
    def use(*keys):
        monkeypatch.setattr(media, "downloaded_episodes", lambda series: set(keys))

    return use


def test_a_season_with_a_file_for_every_episode_is_complete(on_disk):
    season = _season(1, [_episode(1), _episode(2)])
    on_disk((1, 1), (1, 2))
    assert media.complete_seasons(object(), [season]) == {season.url}


def test_a_missing_episode_leaves_the_season_incomplete(on_disk):
    season = _season(1, [_episode(1), _episode(2)])
    on_disk((1, 1))
    assert media.complete_seasons(object(), [season]) == set()


def test_files_named_by_the_english_number_count(on_disk):
    season = _season(23, [_episode(1, 1157), _episode(2, 1158)])
    on_disk((23, 1157), (23, 1158))
    assert media.complete_seasons(object(), [season]) == {season.url}


def test_one_file_cannot_stand_in_for_two_episodes(on_disk):
    """Detective Conan season 1: a two-part episode shares one English number."""
    season = _season(1, [_episode(11, 11), _episode(12, 11)])
    on_disk((1, 11))
    assert media.complete_seasons(object(), [season]) == set()


def test_an_empty_season_is_never_complete(on_disk):
    on_disk((1, 1))
    assert media.complete_seasons(object(), [_season(1, [])]) == set()


def test_episodes_not_out_yet_do_not_leave_the_season_incomplete(on_disk):
    """Demon's Crest: episodes 3 and 4 are listed ahead without any language."""
    season = _season(
        1,
        [_episode(1), _episode(2), _episode(3), _episode(4)],
        languages={1: ["German Sub"], 2: ["German Sub"], 3: [], 4: []},
    )
    on_disk((1, 1), (1, 2))
    assert media.complete_seasons(object(), [season]) == {season.url}


def test_a_released_episode_without_a_file_still_counts_as_missing(on_disk):
    season = _season(
        1,
        [_episode(1), _episode(2), _episode(3)],
        languages={1: ["German Sub"], 2: ["German Sub"], 3: []},
    )
    on_disk((1, 1))
    assert media.complete_seasons(object(), [season]) == set()


def test_a_season_with_nothing_out_yet_has_nothing_to_download(on_disk):
    season = _season(2, [_episode(1), _episode(2)], languages={1: [], 2: []})
    on_disk()
    assert media.complete_seasons(object(), [season]) == {season.url}


def test_episodes_without_row_flags_count_as_out(on_disk):
    season = _season(1, [_episode(1), _episode(2)])
    on_disk((1, 1))
    assert not media.unreleased(season, season.episodes[1])
    assert media.complete_seasons(object(), [season]) == set()


def test_flags_are_also_found_by_episode_url():
    episode = SimpleNamespace(url=f"{SERIES}/staffel-1/episode-6", episode_number=6)
    season = _season(1, [episode], languages={episode.url: []})
    assert media.unreleased(season, episode)


@pytest.fixture(params=["aniworld", "sto"])
def episode_cls(request, monkeypatch):
    if request.param == "aniworld":
        cls, base = AniworldEpisode, SERIES
    else:
        cls, base = SerienstreamEpisode, "https://serienstream.to/serie/example"

    def fetch(*args, **kwargs):
        raise AssertionError("the episode page was fetched")

    monkeypatch.setattr(cls, "_html", property(fetch))
    return lambda title: cls(
        f"{base}/staffel-2/episode-3",
        series=SimpleNamespace(
            title_cleaned="Example", release_year="2024", imdb="tt1"
        ),
        season=SimpleNamespace(season_number=2),
        episode_number=3,
        title_de="Titel",
        title_en=title,
    )


@pytest.mark.parametrize(
    "title,number", [("Title [Episode 062]", 62), ("Title", 3), (None, 3)]
)
def test_the_listed_number_never_fetches_the_episode_page(episode_cls, title, number):
    assert episode_cls(title).listed_episode_number == number


def test_the_season_list_marks_complete_seasons(client, serve, on_disk):
    serve([_season(1, [_episode(1)]), _season(2, [_episode(1), _episode(2)])])
    on_disk((1, 1), (2, 1))

    seasons = client.get("/api/seasons", query_string={"url": SERIES}).get_json()
    assert [s["downloaded"] for s in seasons["seasons"]] == [True, False]


def test_season_pages_load_side_by_side(client, serve, on_disk):
    # Each page waits for the other one, which only works when both load at once
    both_loading = threading.Barrier(2, timeout=5)

    class Season(SimpleNamespace):
        @cached_property
        def episodes(self):
            both_loading.wait()
            return [_episode(1)]

    serve(
        [
            Season(url=f"{SERIES}/staffel-{n}", season_number=n, episode_count=1)
            for n in (1, 2)
        ]
    )
    on_disk()

    response = client.get("/api/seasons", query_string={"url": SERIES})
    assert response.status_code == 200


def test_each_season_lists_the_languages_its_episodes_have(client, serve, on_disk):
    dub = _season(1, [_episode(1)], languages={"e1": ["German Dub"]})
    sub = _season(
        2,
        [_episode(1), _episode(2)],
        languages={"e1": ["German Sub"], "e2": ["German Sub", "English Sub"]},
    )
    serve([dub, sub])
    on_disk()

    seasons = client.get("/api/seasons", query_string={"url": SERIES}).get_json()
    assert [s["languages"] for s in seasons["seasons"]] == [
        ["German Dub"],
        ["English Sub", "German Sub"],
    ]


def _rows(season, count):
    return "".join(
        f"<tr onclick=\"window.location='/anime/example/staffel-{season}/episode-{n}'\">"
        f'<strong class="episode-title-ger">Folge {n}</strong></tr>'
        for n in range(1, count + 1)
    )


def test_a_series_overview_fetches_each_page_once(client, monkeypatch, on_disk):
    """The series page already lists its current season, so that one is not fetched again."""
    nav = """
        <nav id="season-nav">
          <a href="/anime/example/staffel-0" class="nav-link">Filme</a>
          <a href="/anime/example/staffel-1" class="nav-link is-current"
             aria-current="page">1</a>
          <a href="/anime/example/staffel-2" class="nav-link">2</a>
        </nav>
    """
    base = "https://aniworld.to/anime/example"
    pages = {
        base: '<h1 class="series-hero__title">Example</h1>' + nav + _rows(1, 3),
        f"{base}/staffel-0": nav + _rows(0, 1),
        f"{base}/staffel-1": nav + _rows(1, 3),
        f"{base}/staffel-2": nav + _rows(2, 2),
    }
    fetched = []

    def get(url, **kwargs):
        fetched.append(url)
        return SimpleNamespace(
            text=pages[url], url=url, status_code=200, raise_for_status=lambda: None
        )

    monkeypatch.setattr(GLOBAL_SESSION, "get", get)
    on_disk()

    seasons = client.get("/api/seasons", query_string={"url": SERIES}).get_json()

    assert [(s["season_number"], s["episode_count"]) for s in seasons["seasons"]] == [
        (1, 3),
        (2, 2),
        (0, 1),
    ]
    assert sorted(fetched) == [base, f"{base}/staffel-0", f"{base}/staffel-2"]
