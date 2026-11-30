"""New episodes go into the folder the series already has, not a second one."""

from types import SimpleNamespace

import pytest

from aniworld.models import AniworldEpisode, SerienstreamEpisode
from aniworld.models.common import common, naming

RENDERED = "Example (2025-2026) [imdbid-tt100]"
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

    def make(year="2025-2026", imdb="tt100", series=None):
        return cls(
            f"{base}/staffel-1/episode-13",
            series=series
            or SimpleNamespace(title_cleaned="Example", release_year=year, imdb=imdb),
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
    assert _series_folder_of(episode()) == tmp_path / RENDERED


def test_of_several_old_folders_the_newest_is_used(episode, tmp_path):
    _folder(tmp_path, "Example (2024-2024) [imdbid-tt100]")
    newest = _folder(tmp_path, "Example (2024-2025) [imdbid-tt100]")
    assert _series_folder_of(episode()) == newest


def test_the_newest_folder_is_the_one_with_the_latest_years(episode, tmp_path):
    """Sorting by name would pick the later start year instead."""
    latest = _folder(tmp_path, "Example (2023-2025) [imdbid-tt100]")
    _folder(tmp_path, "Example (2024) [imdbid-tt100]")
    assert _series_folder_of(episode()) == latest


def test_a_longer_title_with_the_same_imdb_id_is_left_alone(episode, tmp_path):
    """AniWorld lists some spin-offs under the main series' IMDb id."""
    _folder(tmp_path, "Example Kai (2020-2021) [imdbid-tt100]")
    assert _series_folder_of(episode()) == tmp_path / RENDERED


def test_other_placeholders_in_the_folder_still_have_to_match(
    episode, tmp_path, monkeypatch
):
    monkeypatch.setenv(
        "ANIWORLD_NAMING_TEMPLATE",
        "{title} ({year}) [imdbid-{imdbid}] {language}/{title} S{season}E{episode}.mkv",
    )
    _folder(tmp_path, "Example (2025-2025) [imdbid-tt100] German Sub")
    expected = tmp_path / "Example (2025-2026) [imdbid-tt100] German Dub"
    assert episode()._episode_path.parent == expected


def test_without_an_imdb_id_the_template_decides(episode, tmp_path):
    _folder(tmp_path, "Example (2025-2025) [imdbid-None]")
    assert (
        _series_folder_of(episode(imdb=None))
        == tmp_path / "Example (2025-2026) [imdbid-None]"
    )


def test_a_remembered_folder_that_vanished_is_looked_up_again(episode, tmp_path):
    old = _folder(tmp_path, "Example (2025-2025) [imdbid-tt100]")
    assert _series_folder_of(episode()) == old
    renamed = tmp_path / "Example (2025-2025) [imdbid-tt100] old"
    old.rename(renamed)
    newer = _folder(tmp_path, "Example (2024-2025) [imdbid-tt100]")
    assert _series_folder_of(episode()) == newer


def test_the_folder_listing_cache_stays_small(episode, tmp_path, monkeypatch):
    monkeypatch.setattr(naming, "_folder_cache", {})
    for index in range(naming._FOLDER_CACHE_LIMIT + 5):
        root = tmp_path / str(index)
        root.mkdir()
        naming._existing_series_folder(root, "{title} ({year})", {"title": "X"})
    assert len(naming._folder_cache) <= naming._FOLDER_CACHE_LIMIT


@pytest.fixture
def update_years(monkeypatch):
    monkeypatch.setenv("ANIWORLD_UPDATE_FOLDER_YEARS", "1")


def _download_start(episode):
    with naming.SeriesFolderHold(episode) as series_folder:
        series_folder.hold()
        series_folder.update_years()
        return episode._episode_path.parent.parent


def test_a_download_renames_the_folder_to_the_current_range(
    episode, tmp_path, update_years
):
    old = _folder(tmp_path, "Example (2025-2025) [imdbid-tt100]")
    (old / "Season 01").mkdir()
    (old / "Season 01" / "Example S01E001.mkv").write_bytes(b"video")
    item = episode()
    assert item._episode_path.parent.parent == old  # remembered before the rename

    assert _download_start(item) == tmp_path / RENDERED
    assert not old.exists()
    assert (tmp_path / RENDERED / "Season 01" / "Example S01E001.mkv").exists()


def test_a_waiting_episode_follows_the_renamed_folder(episode, tmp_path, update_years):
    old = _folder(tmp_path, "Example (2025-2025) [imdbid-tt100]")
    waiting = episode()
    assert _series_folder_of(waiting) == old

    assert _download_start(episode()) == tmp_path / RENDERED
    with naming.SeriesFolderHold(waiting) as series_folder:
        series_folder.hold()
        assert _series_folder_of(waiting) == tmp_path / RENDERED
    assert not old.exists()


def test_working_out_a_path_never_renames(episode, tmp_path, update_years):
    old = _folder(tmp_path, "Example (2025-2025) [imdbid-tt100]")
    assert _series_folder_of(episode()) == old
    assert old.exists()


def test_a_folder_another_download_writes_to_is_left_alone(
    episode, tmp_path, update_years
):
    old = _folder(tmp_path, "Example (2025-2025) [imdbid-tt100]")
    with naming.SeriesFolderHold(episode()) as other:
        other.hold()
        assert _download_start(episode()) == old
    assert not naming._series_in_download


def test_another_spelling_of_the_download_path_is_the_same_folder(
    episode, tmp_path, update_years
):
    old = _folder(tmp_path, "Example (2025-2025) [imdbid-tt100]")
    other = episode()
    other.selected_path = tmp_path / old.name / ".."
    with naming.SeriesFolderHold(other) as series_folder:
        series_folder.hold()
        assert _download_start(episode()) == old


@pytest.mark.parametrize(
    "name", ["Example S01E012.temp_full.mkv", "Example S01E012.new.mkv"]
)
def test_a_folder_with_an_unfinished_download_is_left_alone(
    episode, tmp_path, update_years, name
):
    old = _folder(tmp_path, "Example (2025-2025) [imdbid-tt100]")
    (old / name).write_bytes(b"half")
    assert _download_start(episode()) == old


def test_a_shorter_range_never_replaces_a_longer_one(episode, tmp_path, update_years):
    longer = _folder(tmp_path, "Example (2025-2026) [imdbid-tt100]")
    assert _download_start(episode(year="2025-2025")) == longer


def test_without_the_opt_in_a_download_keeps_the_old_name(episode, tmp_path):
    old = _folder(tmp_path, "Example (2025-2025) [imdbid-tt100]")
    assert _download_start(episode()) == old


def test_sites_without_a_series_folder_still_download(update_years):
    with naming.SeriesFolderHold(SimpleNamespace()) as series_folder:
        series_folder.hold()
        series_folder.update_years()
    assert not naming._series_in_download


@pytest.fixture
def downloading(monkeypatch):
    """Run the real download loop with one provider and no media binaries."""
    monkeypatch.setattr(common, "platform", SimpleNamespace(system=lambda: "Linux"))

    def prepare(item, stream_url="https://example.test/video.m3u8"):
        monkeypatch.setattr(type(item), "provider_attempt_order", lambda self: ("VOE",))
        monkeypatch.setattr(type(item), "stream_url", stream_url)

        def download(stream_url, temp_full, *args):
            temp_full.write_bytes(b"downloaded video")

        monkeypatch.setattr(common, "_download_full_stream", download)
        return item

    return prepare


def test_a_metadata_error_before_saving_is_retried(
    episode, tmp_path, update_years, downloading
):
    old = _folder(tmp_path, "Example (2025-2025) [imdbid-tt100]")
    failures = iter([OSError("connection reset")])

    class FlakySeries:
        title_cleaned = "Example"
        imdb = "tt100"

        @property
        def release_year(self):
            for error in failures:
                raise error
            return "2025-2026"

    item = downloading(episode(series=FlakySeries()))
    item.download()
    assert not old.exists()
    assert item._episode_path.read_bytes() == b"downloaded video"
    assert item._episode_path.parent.parent == tmp_path / RENDERED


def test_an_episode_on_disk_does_not_rename_the_folder(
    episode, tmp_path, update_years, downloading, monkeypatch
):
    old = _folder(tmp_path, "Example (2025-2025) [imdbid-tt100]")
    monkeypatch.setattr(
        common,
        "check_downloaded",
        lambda path: {"exists": True, "video_langs": {"und"}, "audio_langs": {"deu"}},
    )
    downloading(episode()).download()
    assert old.exists()


def test_a_download_without_a_stream_does_not_rename_the_folder(
    episode, tmp_path, update_years, downloading
):
    old = _folder(tmp_path, "Example (2025-2025) [imdbid-tt100]")
    (old / "Example S01E001.mkv").write_bytes(b"video")

    def no_stream(self):
        raise RuntimeError("no stream")

    item = downloading(episode(), stream_url=property(no_stream))
    with pytest.raises(RuntimeError):
        item.download()
    assert old.exists()
