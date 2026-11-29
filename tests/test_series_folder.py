"""New episodes go into the folder the series already has, not a second one."""

from types import SimpleNamespace

import pytest

from aniworld.models import AniworldEpisode, SerienstreamEpisode

TEMPLATE = (
    "{title} ({year}) [imdbid-{imdbid}]/Season {season}/{title} S{season}E{episode}.mkv"
)


@pytest.fixture(params=["aniworld", "sto"])
def episode(request, tmp_path, monkeypatch):
    monkeypatch.setenv("ANIWORLD_NAMING_TEMPLATE", TEMPLATE)
    if request.param == "aniworld":
        cls, base = AniworldEpisode, "https://aniworld.to/anime/stream/example"
    else:
        cls, base = SerienstreamEpisode, "https://serienstream.to/serie/example"

    def make(year="2025-2026", imdb="tt100"):
        return cls(
            f"{base}/staffel-1/episode-13",
            series=SimpleNamespace(
                title_cleaned="Example", release_year=year, imdb=imdb
            ),
            season=SimpleNamespace(season_number=1),
            episode_number=13,
            title_de="Titel",
            title_en="Title",
            selected_path=tmp_path,
            selected_language="German Dub",
        )

    return make


def _folder(tmp_path, name):
    folder = tmp_path / name
    folder.mkdir()
    return folder


def _series_folder_of(episode):
    return episode._episode_path.parent.parent


def test_a_grown_year_span_keeps_the_existing_folder(episode, tmp_path):
    existing = _folder(tmp_path, "Example (2025-2025) [imdbid-tt100]")
    assert _series_folder_of(episode()) == existing


def test_the_rendered_folder_wins_when_it_exists(episode, tmp_path):
    _folder(tmp_path, "Example (2025-2025) [imdbid-tt100]")
    current = _folder(tmp_path, "Example (2025-2026) [imdbid-tt100]")
    assert _series_folder_of(episode()) == current


def test_another_series_with_the_same_title_is_left_alone(episode, tmp_path):
    _folder(tmp_path, "Example (1999) (1999-2001) [imdbid-tt999]")
    assert (
        _series_folder_of(episode()) == tmp_path / "Example (2025-2026) [imdbid-tt100]"
    )


def test_two_candidate_folders_are_not_guessed_between(episode, tmp_path):
    _folder(tmp_path, "Example (2025-2025) [imdbid-tt100]")
    _folder(tmp_path, "Example (2024-2025) [imdbid-tt100]")
    assert (
        _series_folder_of(episode()) == tmp_path / "Example (2025-2026) [imdbid-tt100]"
    )


def test_without_an_imdb_id_the_template_decides(episode, tmp_path):
    _folder(tmp_path, "Example (2025-2025) [imdbid-None]")
    assert (
        _series_folder_of(episode(imdb=None))
        == tmp_path / "Example (2025-2026) [imdbid-None]"
    )
