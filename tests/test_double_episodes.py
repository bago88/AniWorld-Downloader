"""A double-episode file such as "Gotham S03E021-E022.mkv" holds both episodes."""

import logging
from types import SimpleNamespace
from unittest.mock import Mock

import pytest

from aniworld.models import AniworldEpisode, SerienstreamEpisode
from aniworld.models.common import common, numbering
from aniworld.models.common.naming import covering_multi_episode_file
from aniworld.models.common.numbering import episode_numbers_in_name
from aniworld.web import autosync, media
from aniworld.web.views import api_media


@pytest.mark.parametrize(
    "name,expected",
    [
        ("Gotham S03E021-E022.mkv", (3, [21, 22])),
        ("Gotham S02E11-E12.mkv", (2, [11, 12])),
        ("Gotham S01E01-02.mkv", (1, [1, 2])),
        ("Gotham S01E01E02.mkv", (1, [1, 2])),
        ("Gotham S01E01-E02 - Pilot.mkv", (1, [1, 2])),
        ("gotham s01e01-e03.mkv", (1, [1, 2, 3])),
        ("Gotham S01E01-E04.mkv", (1, [1, 2, 3, 4])),
        ("Gotham S03E021.mkv", (3, [21])),
        ("Gotham S01E01-2019.mkv", (1, [1])),
        ("Gotham S01E01-E05.mkv", (1, [1])),
        ("Gotham S01E02-E01.mkv", (1, [2])),
        ("Gotham S01E02-E02.mkv", (1, [2])),
        ("Gotham S01E01-E2.mkv", (1, [1])),
        ("Gotham S02E1100.mkv", (2, [1100])),
        ("Gotham (2014).mkv", None),
    ],
)
def test_episode_numbers_in_a_file_name(name, expected):
    found = episode_numbers_in_name(name)
    assert (found and (found[0], list(found[1]))) == expected


@pytest.fixture
def untagged(monkeypatch):
    monkeypatch.setattr(numbering, "_episode_source", lambda path: None)


def _season_file(downloads, name, season=3, title="Gotham"):
    folder = downloads / title / f"Season {season}"
    folder.mkdir(parents=True, exist_ok=True)
    path = folder / name
    path.write_bytes(b"x")
    return path


@pytest.mark.usefixtures("untagged")
def test_a_double_episode_file_completes_its_season(downloads):
    _season_file(downloads, "Gotham S03E020.mkv")
    _season_file(downloads, "Gotham S03E021-E022.mkv")
    series = SimpleNamespace(title_cleaned="Gotham")
    assert media.downloaded_episodes(series) == {(3, 20), (3, 21), (3, 22)}

    season = SimpleNamespace(
        url="https://s.to/serie/gotham/staffel-3",
        season_number=3,
        episodes=[
            SimpleNamespace(season_episode_number=n, listed_episode_number=n)
            for n in (20, 21, 22)
        ],
    )
    assert media.complete_seasons(series, [season]) == {season.url}


@pytest.fixture(params=["aniworld", "sto"])
def model(request):
    if request.param == "aniworld":
        return AniworldEpisode, "https://aniworld.to/anime/stream/gotham"
    return SerienstreamEpisode, "https://serienstream.to/serie/gotham"


def _episodes(model, downloads, numbers=(20, 21, 22)):
    cls, base = model
    series = SimpleNamespace(
        url=base, title_cleaned="Gotham", release_year="2014", imdb="tt3749900"
    )
    season = SimpleNamespace(
        url=f"{base}/staffel-3", season_number=3, episode_languages={}
    )
    season.episodes = [
        cls(
            f"{base}/staffel-3/episode-{n}",
            series=series,
            season=season,
            episode_number=n,
            title_de="Titel",
            title_en="Title",
            selected_path=downloads,
            selected_language="German Dub",
        )
        for n in numbers
    ]
    return series, season


@pytest.mark.usefixtures("untagged")
def test_the_episode_list_marks_the_second_episode_downloaded(
    client, monkeypatch, model, downloads
):
    _season_file(downloads, "Gotham S03E021-E022.mkv")
    series, season = _episodes(model, downloads)
    for episode in season.episodes:
        season.episode_languages[episode.url] = ["German Dub"]
        season.episode_languages[episode.season_episode_number] = ["German Dub"]
    provider = SimpleNamespace(
        name="AniWorld" if model[0] is AniworldEpisode else "SerienStream",
        series_cls=lambda url: series,
        season_cls=lambda url, series: season,
    )
    monkeypatch.setattr(api_media, "resolve_provider", lambda url: provider)

    response = client.get("/api/episodes", query_string={"url": season.url})
    badges = {
        row["episode_number"]: row["downloaded"]
        for row in response.get_json()["episodes"]
    }
    assert badges == {20: False, 21: True, 22: True}


@pytest.mark.usefixtures("untagged")
def test_autosync_does_not_queue_an_episode_of_a_double_file(model, downloads):
    _season_file(downloads, "Gotham S03E020.mkv")
    file = _season_file(downloads, "Gotham S03E021-E022.mkv")
    series, season = _episodes(model, downloads, numbers=(20, 21, 22, 23))
    series.seasons = [season]

    have = media.episode_files_in_folder(file.parent.parent)
    assert autosync._missing_episodes(series, have) == [season.episodes[3].url]
    assert autosync.episodes_in_folder(file.parent.parent) == {
        (3, 20),
        (3, 21),
        (3, 22),
    }


@pytest.mark.parametrize("number", [21, 22])
def test_a_covered_episode_is_not_downloaded(
    model, tmp_path, monkeypatch, caplog, number
):
    monkeypatch.setenv("ANIWORLD_NAMING_TEMPLATE", "{title} S{season}E{episode}.mkv")
    library = tmp_path / "library"
    library.mkdir()
    double = library / "Gotham S03E021-E022.mkv"
    double.write_bytes(b"x")
    _, season = _episodes(model, library, numbers=(21, 22))
    episode = season.episodes[number - 21]
    stream = Mock(side_effect=AssertionError("a covered episode needs no hoster"))
    monkeypatch.setattr(type(episode), "stream_url", property(stream))
    monkeypatch.setattr(type(episode), "provider_attempt_order", lambda self: ("VOE",))
    monkeypatch.setattr(common.platform, "system", lambda: "Linux")

    with caplog.at_level(logging.INFO, logger=common.logger.name):
        episode.download()

    stream.assert_not_called()
    assert [p.name for p in library.iterdir()] == [double.name]
    assert (
        f"Skipped Gotham S03E{number:03d}: covered by double-episode file "
        f"{double.name}" in caplog.text
    )


def test_only_a_matching_double_file_covers_an_episode(tmp_path):
    wanted = tmp_path / "Gotham S03E022.mkv"
    for name in (
        "Other S03E021-E022.mkv",
        "Gotham S02E021-E022.mkv",
        "Gotham S03E023-E024.mkv",
        "Gotham S03E021-E022.temp_full.mkv",
        "Gotham S03E021-E022.srt",
    ):
        (tmp_path / name).write_bytes(b"x")
    assert covering_multi_episode_file(wanted) is None

    double = tmp_path / "Gotham S03E21-22.mp4"
    double.write_bytes(b"x")
    assert covering_multi_episode_file(wanted) == double
    assert covering_multi_episode_file(tmp_path / "Gotham S03E020.mkv") is None
    assert (
        covering_multi_episode_file(tmp_path / "missing" / "Gotham S03E022.mkv") is None
    )


@pytest.mark.usefixtures("untagged")
def test_the_episode_list_marks_episodes_not_out_yet(
    client, monkeypatch, model, downloads
):
    series, season = _episodes(model, downloads)
    for episode, languages in zip(season.episodes, (["German Sub"], [], [])):
        season.episode_languages[episode.url] = languages
        season.episode_languages[episode.season_episode_number] = languages
    provider = SimpleNamespace(
        name="AniWorld" if model[0] is AniworldEpisode else "SerienStream",
        series_cls=lambda url: series,
        season_cls=lambda url, series: season,
    )
    monkeypatch.setattr(api_media, "resolve_provider", lambda url: provider)

    response = client.get("/api/episodes", query_string={"url": season.url})
    released = {
        row["episode_number"]: row["released"]
        for row in response.get_json()["episodes"]
    }
    assert released == {20: True, 21: False, 22: False}
