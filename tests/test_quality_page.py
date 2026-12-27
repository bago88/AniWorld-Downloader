"""The quality page.

Nothing is probed or fetched for real: the height of a file comes from a table
of names, the site's offered height from another, and the scan and the checks
run in the test's own thread.
"""

import json
import os
import time
from types import SimpleNamespace

import pytest

from aniworld.web import autosync, db, missing, quality, worker

ANIME = "https://aniworld.to/anime/stream/example"
SERIES = "https://s.to/serie/drama"
ANIME_FOLDER = "Example (2020)"
SERIES_FOLDER = "Drama (2019)"
MOVIE_FOLDER = "Film (2001)"
REAL_OFFERED_HEIGHT = quality.offered_height


@pytest.fixture(autouse=True)
def inline(monkeypatch):
    """Scan and check right away, with made-up heights and no pauses."""
    quality.reset()
    heights = {}
    probed = []

    def probe(path):
        probed.append(path.name)
        return heights.get(path.name, 1080)

    offered = {}
    asked = []

    def offered_height(url, language):
        asked.append((url, language))
        return offered.get(url)

    monkeypatch.setattr(quality, "start_scan_thread", quality.run_scan)
    monkeypatch.setattr(quality, "start_check_thread", quality.run_checks)
    monkeypatch.setattr(quality, "probe_height", probe)
    monkeypatch.setattr(quality, "offered_height", offered_height)
    monkeypatch.setattr(quality, "_tagged_url", lambda path: None)
    monkeypatch.setattr(autosync, "languages_from_probe", lambda path: {"German Sub"})
    monkeypatch.setattr(missing, "REQUEST_PAUSE", 0)
    monkeypatch.setattr(missing, "REQUEST_PAUSE_WHILE_DOWNLOADING", 0)
    yield SimpleNamespace(heights=heights, probed=probed, offered=offered, asked=asked)
    quality.reset()


@pytest.fixture
def enabled(monkeypatch):
    monkeypatch.setenv("ANIWORLD_QUALITY_PAGE", "1")


def _put(folder, name, content=b"old"):
    path = folder / name
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(content)
    return path


def _key(folder_name):
    return f"0||{folder_name}"


@pytest.fixture
def library(downloads, inline):
    """An anime and a TV series with one low file each, and a low film."""
    anime = downloads / ANIME_FOLDER
    _put(anime, "Season 01/Example S01E001.mkv")
    low_episode = _put(anime, "Season 01/Example S01E002.mkv")
    series = downloads / SERIES_FOLDER
    low_series = _put(series, "Season 02/Drama S02E005.mkv")
    low_film = _put(downloads / MOVIE_FOLDER, "Film (2001).mkv")
    inline.heights.update(
        {low_episode.name: 480, low_series.name: 576, low_film.name: 360}
    )
    db.set_missing_link(_key(ANIME_FOLDER), ANIME)
    db.set_missing_link(_key(SERIES_FOLDER), SERIES)
    return SimpleNamespace(
        anime=low_episode, series=low_series, film=low_film, good=anime
    )


def _scan():
    quality.request_scan(force=True)


def _entry(overview, section):
    return next(entry for entry in overview["series"] if entry["section"] == section)


def _file(overview, path):
    for entry in overview["series"]:
        for file in entry["files"]:
            if file["path"] == str(path):
                return file
    return None


# ---------------------------------------------------------------------------
# Feature flag
# ---------------------------------------------------------------------------
@pytest.mark.parametrize(
    "method,path",
    [
        ("get", "/quality"),
        ("get", "/api/quality"),
        ("get", "/api/quality/status"),
        ("post", "/api/quality/scan"),
        ("post", "/api/quality/check"),
        ("post", "/api/quality/upgrade"),
        ("post", "/api/quality/ignore"),
        ("delete", "/api/quality/ignore"),
    ],
)
def test_page_and_api_are_gone_while_the_flag_is_off(client, method, path):
    assert getattr(client, method)(path, json={}).status_code == 404


def test_nav_links_the_page_only_when_enabled(client, monkeypatch):
    assert 'href="/quality"' not in client.get("/queue").get_data(as_text=True)
    monkeypatch.setenv("ANIWORLD_QUALITY_PAGE", "1")
    assert 'href="/quality"' in client.get("/queue").get_data(as_text=True)
    assert client.get("/quality").status_code == 200


# ---------------------------------------------------------------------------
# Scanning
# ---------------------------------------------------------------------------
def test_each_file_is_probed_once_and_kept(library, inline):
    _scan()
    assert sorted(inline.probed) == sorted(
        [
            "Example S01E001.mkv",
            "Example S01E002.mkv",
            "Drama S02E005.mkv",
            "Film (2001).mkv",
        ]
    )
    inline.probed.clear()

    _scan()
    assert inline.probed == [], "unchanged files are not read again"
    assert quality.scan_status()["finished_at"]


def test_a_changed_file_is_probed_again_and_a_gone_one_forgotten(library, inline):
    _scan()
    inline.probed.clear()
    later = time.time() + 10
    os.utime(library.anime, (later, later))
    library.film.unlink()

    _scan()
    assert inline.probed == ["Example S01E002.mkv"]
    assert str(library.film) not in db.quality_files()


def test_the_cache_outlives_a_restart(library, inline):
    _scan()
    inline.probed.clear()
    quality.reset()
    _scan()
    assert inline.probed == []


def test_a_file_ffprobe_cannot_run_on_is_tried_again(library, inline, monkeypatch):
    def broken(path):
        raise OSError("ffprobe not found")

    monkeypatch.setattr(quality, "probe_height", broken)
    _scan()
    assert db.quality_files() == {}


def test_the_scan_only_starts_again_when_old_or_forced(library, inline):
    assert quality.request_scan() is True
    inline.probed.clear()
    assert quality.request_scan() is False
    assert quality.request_scan(force=True) is True
    assert inline.probed == []


# ---------------------------------------------------------------------------
# What the page shows
# ---------------------------------------------------------------------------
def test_only_files_below_the_threshold_are_listed(library, monkeypatch):
    _scan()
    overview = quality.overview()
    assert overview["min_height"] == 720
    listed = {file["name"] for e in overview["series"] for file in e["files"]}
    assert listed == {"Example S01E002.mkv", "Drama S02E005.mkv", "Film (2001).mkv"}

    monkeypatch.setenv("ANIWORLD_QUALITY_MIN_HEIGHT", "500")
    listed = {file["name"] for e in quality.overview()["series"] for file in e["files"]}
    assert listed == {"Example S01E002.mkv", "Film (2001).mkv"}


def test_the_threshold_setting_is_bounded(monkeypatch):
    from aniworld.web.settings_store import quality_min_height

    assert quality_min_height() == 720
    monkeypatch.setenv("ANIWORLD_QUALITY_MIN_HEIGHT", "10")
    assert quality_min_height() == 144
    monkeypatch.setenv("ANIWORLD_QUALITY_MIN_HEIGHT", "sharp")
    assert quality_min_height() == 720


def test_files_are_split_into_anime_series_and_movies(library):
    _scan()
    overview = quality.overview()
    anime, series, movies = (
        _entry(overview, "anime"),
        _entry(overview, "series"),
        _entry(overview, "movies"),
    )
    assert anime["folder"] == ANIME_FOLDER
    assert anime["series_url"] == ANIME
    assert series["folder"] == SERIES_FOLDER
    assert movies["folder"] == MOVIE_FOLDER
    assert movies["files"][0]["checkable"] is False
    assert anime["files"][0]["height"] == 480
    assert (anime["files"][0]["season"], anime["files"][0]["episode"]) == (1, 2)


def test_an_unlinked_folder_still_lists_its_files(library, downloads, inline):
    low = _put(downloads / "Unknown", "Season 01/Unknown S01E001.mkv")
    inline.heights[low.name] = 240
    _scan()
    entry = next(e for e in quality.overview()["series"] if e["folder"] == "Unknown")
    assert entry["section"] == "series"
    assert entry["series_url"] is None


def test_an_ignored_folder_is_left_out_until_shown_again(library, client, enabled):
    _scan()
    response = client.post("/api/quality/ignore", json={"key": _key(ANIME_FOLDER)})
    assert response.status_code == 200
    overview = client.get("/api/quality").get_json()
    assert all(entry["folder"] != ANIME_FOLDER for entry in overview["series"])
    assert overview["ignored"] == [
        {"folder_key": _key(ANIME_FOLDER), "folder": ANIME_FOLDER}
    ]

    client.delete("/api/quality/ignore", json={"key": _key(ANIME_FOLDER)})
    overview = client.get("/api/quality").get_json()
    assert any(entry["folder"] == ANIME_FOLDER for entry in overview["series"])


# ---------------------------------------------------------------------------
# Checking the site
# ---------------------------------------------------------------------------
def test_a_check_asks_the_site_for_that_episode(library, inline, client, enabled):
    _scan()
    inline.offered[f"{ANIME}/staffel-1/episode-2"] = 1080

    response = client.post("/api/quality/check", json={"paths": [str(library.anime)]})
    assert response.status_code == 200
    assert inline.asked == [(f"{ANIME}/staffel-1/episode-2", "German Sub")]
    file = _file(client.get("/api/quality").get_json(), library.anime)
    assert file["check"]["site"] == "AniWorld"
    assert file["check"]["height"] == 1080
    assert file["better"] is True


def test_the_source_tag_of_the_file_wins_over_the_link(library, inline, monkeypatch):
    _scan()
    tagged = f"{ANIME}/staffel-1/episode-7"
    monkeypatch.setattr(quality, "_tagged_url", lambda path: tagged)
    quality.request_checks([str(library.anime)])
    assert inline.asked[0][0] == tagged


def test_a_series_on_sto_is_checked_there(library, inline):
    _scan()
    url = f"{SERIES}/staffel-2/episode-5"
    inline.offered[url] = 720
    quality.request_checks([str(library.series)])
    file = _file(quality.overview(), library.series)
    assert file["check"]["site"] == "S.to"
    assert file["better"] is True


def test_no_better_copy_is_not_offered(library, inline, client, enabled):
    _scan()
    inline.offered[f"{ANIME}/staffel-1/episode-2"] = 480
    quality.request_checks([str(library.anime)])
    assert _file(quality.overview(), library.anime)["better"] is False
    response = client.post("/api/quality/upgrade", json={"path": str(library.anime)})
    assert response.status_code == 400


def test_an_unknown_answer_is_kept_as_an_error(library, inline):
    _scan()
    quality.request_checks([str(library.anime)])
    check = _file(quality.overview(), library.anime)["check"]
    assert check["error"]
    assert check["height"] is None


def test_an_unlinked_episode_cannot_be_checked(library, downloads, inline):
    low = _put(downloads / "Unknown", "Season 01/Unknown S01E001.mkv")
    inline.heights[low.name] = 240
    _scan()
    quality.request_checks([str(low)])
    file = _file(quality.overview(), low)
    assert "not linked" in file["check"]["error"]
    assert file["better"] is False
    assert inline.asked == []


def test_only_scanned_files_can_be_checked(library, client, enabled, tmp_path):
    _scan()
    response = client.post(
        "/api/quality/check", json={"paths": [str(tmp_path / "elsewhere.mkv")]}
    )
    assert response.status_code == 404


def test_offered_height_reads_the_best_resolution_of_the_master_playlist(
    monkeypatch,
):
    from aniworld.models.common import common, hls

    playlist = (
        "#EXTM3U\n"
        "#EXT-X-STREAM-INF:BANDWIDTH=800000,RESOLUTION=854x480\nlow.m3u8\n"
        "#EXT-X-STREAM-INF:BANDWIDTH=4000000,RESOLUTION=1920x1080\nhigh.m3u8\n"
    )
    built = []
    monkeypatch.setattr(
        quality,
        "resolve_provider",
        lambda url: SimpleNamespace(
            episode_cls=lambda **kwargs: built.append(kwargs) or SimpleNamespace()
        ),
    )
    monkeypatch.setattr(
        common,
        "_resolve_stream_url_with_fallback",
        lambda episode, action: ("https://cdn.example/master.m3u8?t=1", "VOE"),
    )
    monkeypatch.setattr(hls, "_fetch_text", lambda url, headers: playlist)

    url = f"{ANIME}/staffel-1/episode-2"
    assert REAL_OFFERED_HEIGHT(url, "German Dub") == 1080
    assert built[0]["url"] == url
    assert built[0]["selected_language"] == "German Dub"
    assert quality.best_playlist_height("#EXTM3U\nsegment.ts\n") is None


# ---------------------------------------------------------------------------
# Queueing a better copy
# ---------------------------------------------------------------------------
def _checked(library, inline, height=1080):
    _scan()
    inline.offered[f"{ANIME}/staffel-1/episode-2"] = height
    quality.request_checks([str(library.anime)])


def test_download_better_queues_that_episode_to_replace_the_file(
    library, inline, client, enabled
):
    _checked(library, inline)
    response = client.post("/api/quality/upgrade", json={"path": str(library.anime)})
    assert response.status_code == 200

    item = db.get_queue()[0]
    assert item["source"] == "quality"
    assert item["language"] == "German Sub"
    assert item["series_url"] == ANIME
    assert item["series_folder"] == str(library.good)
    assert json.loads(item["episodes"]) == [
        {"url": f"{ANIME}/staffel-1/episode-2", "replace": str(library.anime)}
    ]
    assert _file(quality.overview(), library.anime)["queued"] is True

    again = client.post("/api/quality/upgrade", json={"path": str(library.anime)})
    assert again.status_code == 409


def test_download_better_needs_a_check_first(library, client, enabled):
    _scan()
    response = client.post("/api/quality/upgrade", json={"path": str(library.anime)})
    assert response.status_code == 400


# ---------------------------------------------------------------------------
# Replacing the file
# ---------------------------------------------------------------------------
class FakeEpisode:
    def __init__(self, path, outcome):
        self._episode_path = path
        self.outcome = outcome
        self.saw_old_file = None

    def download(self):
        self.saw_old_file = self._episode_path.exists()
        if self.outcome == "fail":
            raise RuntimeError("provider gone")
        if self.outcome == "write":
            self._episode_path.write_bytes(b"new")


def _run_replacement(monkeypatch, path, outcome, source="quality"):
    episode = FakeEpisode(path, outcome)
    monkeypatch.setattr(worker, "_build_episode", lambda *args: (None, episode))
    entry = {"url": f"{ANIME}/staffel-1/episode-2", "replace": str(path)}
    queue_id = db.add_to_queue(
        title="Example",
        series_url=ANIME,
        episodes=[entry],
        language="German Sub",
        provider="VOE",
        source=source,
    )
    item = db.get_queue_item(queue_id)
    outcome = worker._download_entry(queue_id, 0, entry, item, None)[1]
    return episode, outcome


def test_the_old_file_goes_to_the_recycle_bin_once_the_new_one_is_there(
    library, downloads, monkeypatch
):
    (downloads / "#recycle").mkdir()
    episode, failure = _run_replacement(monkeypatch, library.anime, "write")

    assert failure is None
    assert episode.saw_old_file is False, "the downloader must not skip it"
    assert library.anime.read_bytes() == b"new"
    recycled = downloads / "#recycle" / library.anime.relative_to(downloads)
    assert recycled.read_bytes() == b"old"


def test_without_a_recycle_bin_the_old_file_is_renamed(library, monkeypatch):
    _run_replacement(monkeypatch, library.anime, "write")

    assert library.anime.read_bytes() == b"new"
    old = library.anime.with_name(library.anime.name + quality.OLD_SUFFIX)
    assert old.read_bytes() == b"old"


def test_a_second_replacement_does_not_overwrite_the_first_old_file(
    library, monkeypatch
):
    old = library.anime.with_name(library.anime.name + quality.OLD_SUFFIX)
    old.write_bytes(b"older")
    _run_replacement(monkeypatch, library.anime, "write")

    assert old.read_bytes() == b"older"
    contents = sorted(p.read_bytes() for p in library.anime.parent.iterdir())
    assert contents == [b"new", b"old", b"old", b"older"], "E001 is old as well"


def test_a_failed_download_keeps_the_old_file(library, downloads, monkeypatch):
    (downloads / "#recycle").mkdir()
    _, failure = _run_replacement(monkeypatch, library.anime, "fail")

    assert failure["error"] == "provider gone"
    assert library.anime.read_bytes() == b"old"
    assert sorted(p.name for p in library.anime.parent.iterdir()) == [
        "Example S01E001.mkv",
        "Example S01E002.mkv",
    ]
    assert list((downloads / "#recycle").iterdir()) == []


def test_a_download_that_leaves_no_file_keeps_the_old_one(library, monkeypatch):
    _, failure = _run_replacement(monkeypatch, library.anime, "nothing")

    assert "old file stays" in failure["error"]
    assert library.anime.read_bytes() == b"old"


def test_other_downloads_never_move_a_file(library, monkeypatch):
    episode, _ = _run_replacement(monkeypatch, library.anime, "nothing", "manual")
    assert episode.saw_old_file is True
    assert library.anime.read_bytes() == b"old"


def test_a_file_outside_the_library_is_not_touched(tmp_path, monkeypatch):
    outside = _put(tmp_path / "elsewhere", "Example S01E002.mkv")
    episode, _ = _run_replacement(monkeypatch, outside, "nothing")
    assert episode.saw_old_file is True
    assert outside.read_bytes() == b"old"


def test_the_scan_puts_back_a_file_held_by_an_unfinished_download(library):
    held = library.anime.with_name(library.anime.name + quality.HOLD_SUFFIX)
    library.anime.rename(held)

    _scan()
    assert library.anime.read_bytes() == b"old"
    assert not held.exists()


# ---------------------------------------------------------------------------
# Settings
# ---------------------------------------------------------------------------
def test_the_settings_survive_the_settings_api(client):
    response = client.put(
        "/api/settings", json={"quality_page": True, "quality_min_height": 1080}
    )
    assert response.status_code == 200
    settings = client.get("/api/settings").get_json()
    assert settings["quality_page"] is True
    assert settings["quality_min_height"] == 1080
    exported = client.get("/api/settings/env").get_data(as_text=True)
    assert "ANIWORLD_QUALITY_PAGE=1" in exported
    assert "ANIWORLD_QUALITY_MIN_HEIGHT=1080" in exported


@pytest.mark.parametrize("height", [100, 5000, "tall"])
def test_an_invalid_threshold_is_refused(client, height):
    response = client.put("/api/settings", json={"quality_min_height": height})
    assert response.status_code == 400
