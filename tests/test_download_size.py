"""Loaded and projected size of a running download (ANIWORLD_SHOW_DOWNLOAD_SIZE)."""

import pytest

from aniworld.models.common import common, download_size, hls
from aniworld.models.common.download_size import (
    GIB,
    KIB,
    MIB,
    estimate_total,
    format_size,
    record_marks,
    size_label,
    size_log_line,
)


@pytest.fixture
def board(monkeypatch):
    board = common._ProgressBoard()
    monkeypatch.setattr(common, "_ffmpeg_progress", board)
    return board


# ---------------------------------------------------------------------------
# Formatting
# ---------------------------------------------------------------------------
@pytest.mark.parametrize(
    "size,text",
    [
        (0, "0 B"),
        (512, "512 B"),
        (300 * KIB, "300 KB"),
        (312 * MIB, "312 MB"),
        (int(312.6 * MIB), "313 MB"),
        (int(1.24 * GIB), "1.2 GB"),
        (GIB, "1.0 GB"),
    ],
)
def test_sizes_are_formatted_by_their_unit(size, text):
    assert format_size(size) == text


def test_the_label_marks_an_estimated_total():
    progress = {
        "downloaded_bytes": 312 * MIB,
        "total_bytes": int(1.2 * GIB),
        "total_estimated": True,
    }
    assert size_label(progress) == "312 MB / ~1.2 GB"


def test_a_known_total_has_no_tilde():
    progress = {
        "downloaded_bytes": 312 * MIB,
        "total_bytes": 400 * MIB,
        "total_estimated": False,
    }
    assert size_label(progress) == "312 MB / 400 MB"


def test_the_total_stays_hidden_until_there_is_one():
    assert size_label({"downloaded_bytes": 5 * MIB, "total_bytes": 0}) == "5 MB"


def test_nothing_loaded_yet_has_no_label():
    assert size_label({"percent": 0.0, "active": True}) == ""


# ---------------------------------------------------------------------------
# Estimate
# ---------------------------------------------------------------------------
def test_the_total_is_projected_from_the_share_loaded():
    assert estimate_total(100 * MIB, 0.25) == 400 * MIB


def test_too_small_a_share_gives_no_estimate():
    assert estimate_total(1 * MIB, 0.019) == 0
    assert estimate_total(1 * MIB, 0.02) == 50 * MIB


def test_a_share_over_one_does_not_shrink_the_total():
    assert estimate_total(100 * MIB, 1.05) == 100 * MIB


def test_each_mark_keeps_the_first_estimate_past_it():
    marks = {}
    record_marks(marks, 5.0, 900)
    record_marks(marks, 12.0, 1000)
    record_marks(marks, 55.0, 1100)
    record_marks(marks, 60.0, 9999)
    assert marks == {10: 1000, 50: 1100}


def test_a_missing_estimate_is_not_a_mark():
    marks = {}
    record_marks(marks, 95.0, 0)
    assert marks == {}


def test_the_log_line_compares_final_size_with_the_estimates():
    line = size_log_line(
        "Show S01E01.mkv",
        int(1234.5 * MIB),
        {10: int(1100 * MIB), 50: int(1220.3 * MIB), 90: int(1231 * MIB)},
        "VOE",
        "parallel",
    )
    assert line == (
        "Download size: Show S01E01.mkv final 1234.5 MB, "
        "estimate 10%: 1100.0 MB, 50%: 1220.3 MB, 90%: 1231.0 MB (VOE, parallel)"
    )


def test_the_log_line_shows_marks_that_were_never_reached():
    line = size_log_line("ep.mkv", 10 * MIB, {90: 10 * MIB}, "Vidoza", "ffmpeg")
    assert "estimate 10%: - MB, 50%: - MB, 90%: 10.0 MB (Vidoza, ffmpeg)" in line


def test_each_mark_can_be_read_alone_by_a_log_parser():
    import re

    line = size_log_line(
        "Show S01E01.mkv", 500 * MIB, {10: 900 * MIB, 50: 510 * MIB}, "VOE", "parallel"
    )
    final = re.search(r"final ([\d.]+) ?MB", line)
    marks = {
        int(p): float(v) for p, v in re.findall(r"(\d+)%[^\d]{0,4}([\d.]+) ?MB", line)
    }
    assert float(final.group(1)) == 500.0
    assert marks == {10: 900.0, 50: 510.0}


# ---------------------------------------------------------------------------
# Progress board
# ---------------------------------------------------------------------------
def test_parallel_episodes_add_up_their_sizes(board):
    board.update(
        key=1,
        percent=50.0,
        active=True,
        downloaded_bytes=100,
        total_bytes=200,
        total_estimated=True,
    )
    board.update(
        key=2,
        percent=25.0,
        active=True,
        downloaded_bytes=50,
        total_bytes=200,
        total_estimated=False,
    )
    merged = board.snapshot()
    assert merged["downloaded_bytes"] == 150
    assert merged["total_bytes"] == 400
    assert merged["total_estimated"] is True


def test_one_episode_without_a_total_hides_the_sum(board):
    board.update(
        key=1, percent=50.0, active=True, downloaded_bytes=100, total_bytes=200
    )
    board.update(key=2, percent=1.0, active=True, downloaded_bytes=5, total_bytes=0)
    merged = board.snapshot()
    assert merged["downloaded_bytes"] == 105
    assert merged["total_bytes"] == 0


def test_slots_without_sizes_merge_as_before(board):
    board.update(key=1, percent=10.0, active=True)
    board.update(key=2, percent=20.0, active=True)
    assert "downloaded_bytes" not in board.snapshot()


def test_the_board_remembers_estimates_until_they_are_taken(board):
    board.update(percent=12.0, active=True, downloaded_bytes=12, total_bytes=100)
    board.update(active=False)
    assert board.take_size_marks() == {10: 100}
    assert board.take_size_marks() == {}


def test_the_segment_tracker_projects_from_segments_done(board):
    from aniworld.models.common import hls

    tracker = hls._ProgressTracker(10, "ep")
    tracker.advance(1000)
    tracker.advance(1200)
    progress = board.snapshot()
    assert progress["downloaded_bytes"] == 2200
    assert progress["total_bytes"] == 11000
    assert progress["total_estimated"] is True


def test_the_audio_track_continues_the_video_track_count(board):
    from aniworld.models.common import hls

    video_span, audio_span = hls.track_spans(has_audio=True)
    video = hls._ProgressTracker(2, "ep", video_span)
    video.advance(900)
    video.advance(900)
    progress = board.snapshot()
    assert progress["percent"] == 90.0
    assert progress["total_bytes"] == 2000
    assert progress["total_estimated"] is True

    audio = hls._ProgressTracker(4, "ep (audio)", audio_span)
    audio.advance(50)
    progress = board.snapshot()
    assert progress["percent"] == 92.5
    assert progress["downloaded_bytes"] == 1850

    for _ in range(3):
        audio.advance(50)
    progress = board.snapshot()
    assert progress["percent"] == 100.0
    assert progress["total_bytes"] == 2000
    assert progress["total_estimated"] is False


def test_the_progress_never_starts_over_for_the_audio_track(board):
    from aniworld.models.common import hls

    video_span, audio_span = hls.track_spans(has_audio=True)
    seen = []
    video = hls._ProgressTracker(10, "ep", video_span)
    for _ in range(10):
        video.advance(1000)
        seen.append(board.snapshot()["percent"])
    audio = hls._ProgressTracker(10, "ep (audio)", audio_span)
    for _ in range(10):
        audio.advance(100)
        seen.append(board.snapshot()["percent"])
    assert seen == sorted(seen)
    assert seen[-1] == 100.0


def test_a_stream_without_separate_audio_uses_the_whole_bar():
    from aniworld.models.common import hls

    assert hls.track_spans(has_audio=False) == ((0.0, 1.0), None)


# ---------------------------------------------------------------------------
# Log line per episode
# ---------------------------------------------------------------------------
def _finished_episode(board, tmp_path):
    episode = tmp_path / "Show S01E01.mkv"
    episode.write_bytes(b"x" * 2048)
    board.update(percent=50.0, active=True, downloaded_bytes=1000, total_bytes=2000)
    board.update(active=False)
    return episode


@pytest.fixture
def info_lines(monkeypatch):
    lines = []
    monkeypatch.setattr(common.logger, "info", lines.append)
    return lines


def test_a_finished_episode_logs_one_size_line(
    board, tmp_path, monkeypatch, info_lines
):
    monkeypatch.setenv("ANIWORLD_SHOW_DOWNLOAD_SIZE", "1")
    episode = _finished_episode(board, tmp_path)
    common._log_download_size(episode, "VOE", "ffmpeg")
    common._log_download_size(episode, "VOE", "ffmpeg")

    assert len(info_lines) == 2
    assert "Show S01E01.mkv final 0.0 MB" in info_lines[0]
    assert "10%: 0.0 MB, 50%: 0.0 MB, 90%: - MB (VOE, ffmpeg)" in info_lines[0]
    assert "10%: - MB, 50%: - MB, 90%: - MB" in info_lines[1], (
        "the marks belong to the first episode only"
    )


def test_no_size_log_when_the_setting_is_off(board, tmp_path, monkeypatch, info_lines):
    monkeypatch.delenv("ANIWORLD_SHOW_DOWNLOAD_SIZE", raising=False)
    episode = _finished_episode(board, tmp_path)
    common._log_download_size(episode, "VOE", "ffmpeg")
    assert info_lines == []
    assert board.take_size_marks() == {}, "the marks are cleared either way"


def test_the_setting_reads_the_env_var(monkeypatch):
    monkeypatch.delenv("ANIWORLD_SHOW_DOWNLOAD_SIZE", raising=False)
    assert download_size.download_size_enabled() is False
    monkeypatch.setenv("ANIWORLD_SHOW_DOWNLOAD_SIZE", "1")
    assert download_size.download_size_enabled() is True


# ---------------------------------------------------------------------------
# Queue API
# ---------------------------------------------------------------------------
def _running_with_size():
    with common._ffmpeg_progress_lock:
        common._ffmpeg_progress.update(
            percent=25.0,
            bandwidth="5.0 MB/s",
            active=True,
            downloaded_bytes=300 * MIB,
            total_bytes=1200 * MIB,
            total_estimated=True,
        )


def _stop():
    with common._ffmpeg_progress_lock:
        common._ffmpeg_progress.update(active=False)


def test_the_queue_leaves_sizes_out_by_default(client, queue_item, monkeypatch):
    monkeypatch.delenv("ANIWORLD_SHOW_DOWNLOAD_SIZE", raising=False)
    queue_id = queue_item("Naruto")
    with common.progress_for_queue_item(queue_id):
        _running_with_size()
        try:
            body = client.get("/api/queue?limit=25").get_json()
        finally:
            _stop()

    for progress in (
        body["ffmpeg_progress"],
        body["ffmpeg_progress_by_item"][str(queue_id)],
    ):
        assert progress["percent"] == 25.0
        for field in ("size", "downloaded_bytes", "total_bytes", "total_estimated"):
            assert field not in progress


def test_the_queue_shows_sizes_when_enabled(client, queue_item, monkeypatch):
    monkeypatch.setenv("ANIWORLD_SHOW_DOWNLOAD_SIZE", "1")
    queue_id = queue_item("Naruto")
    with common.progress_for_queue_item(queue_id):
        _running_with_size()
        try:
            body = client.get("/api/queue?limit=25").get_json()
            unpaged = client.get("/api/queue").get_json()
        finally:
            _stop()

    assert body["ffmpeg_progress_by_item"][str(queue_id)]["size"] == "300 MB / ~1.2 GB"
    assert body["ffmpeg_progress"]["downloaded_bytes"] == 300 * MIB
    assert unpaged["ffmpeg_progress"]["size"] == "300 MB / ~1.2 GB"


def test_the_size_toggle_survives_the_settings_api(client):
    assert (
        client.put("/api/settings", json={"show_download_size": True}).status_code
        == 200
    )
    assert client.get("/api/settings").get_json()["show_download_size"] is True
    exported = client.get("/api/settings/env").get_data(as_text=True)
    assert "ANIWORLD_SHOW_DOWNLOAD_SIZE=1" in exported
    assert 'data-setting="show_download_size"' in client.get("/settings").get_data(
        as_text=True
    )


def test_parallel_episodes_are_labelled_one_by_one(board):
    board.update(
        key=1,
        percent=50.0,
        active=True,
        downloaded_bytes=300 * MIB,
        total_bytes=500 * MIB,
        total_estimated=True,
    )
    board.update(
        key=2,
        percent=5.0,
        active=True,
        downloaded_bytes=20 * MIB,
        total_bytes=0,
    )
    assert size_label(board.snapshot()) == "300 MB / ~500 MB + 20 MB"


# ---------------------------------------------------------------------------
# Sampled segment size
# ---------------------------------------------------------------------------
class _SizeResponse:
    def __init__(self, status, headers):
        self.status_code = status
        self.headers = headers
        self.closed = False

    def close(self):
        self.closed = True


class _SizeSession:
    def __init__(self, response):
        self.response = response
        self.sent = None

    def get(self, url, headers=None, timeout=None, stream=False):
        self.sent = headers
        return self.response


@pytest.mark.parametrize(
    "status,headers,size",
    [
        (206, {"Content-Range": "bytes 0-0/4000000"}, 4000000),
        (200, {"Content-Length": "3500000"}, 3500000),
        (206, {"Content-Range": "bytes 0-0/*"}, None),
        (403, {}, None),
    ],
)
def test_a_segment_size_is_read_from_its_headers(status, headers, size):
    session = _SizeSession(_SizeResponse(status, headers))
    assert hls.segment_size(session, "https://cdn/seg1.ts", {"A": "b"}) == size
    assert session.sent == {"A": "b", "Range": "bytes=0-0"}
    assert session.response.closed


def test_a_failing_request_gives_no_size():
    class Broken:
        def get(self, *args, **kwargs):
            raise OSError("offline")

    assert hls.segment_size(Broken(), "https://cdn/seg1.ts", {}) is None


def test_samples_are_spread_over_the_whole_playlist():
    asked = []

    def size_of(uri):
        asked.append(uri)
        return 100

    uris = [f"seg{i}" for i in range(120)]
    assert hls.average_segment_size(uris, size_of) == 100
    assert len(asked) == hls.SIZE_SAMPLES
    assert asked[0] == "seg5" and asked[-1] == "seg115"


def test_too_few_answers_give_no_sampled_size():
    answers = iter([100] * (hls.SIZE_SAMPLES // 2 - 1) + [None] * hls.SIZE_SAMPLES)
    uris = [f"seg{i}" for i in range(100)]
    assert hls.average_segment_size(uris, lambda uri: next(answers)) is None


def test_a_short_playlist_is_not_sampled():
    uris = [f"seg{i}" for i in range(hls.SIZE_SAMPLES)]
    assert hls.average_segment_size(uris, lambda uri: 100) is None


def test_the_sampled_size_replaces_the_projection(board):
    tracker = hls._ProgressTracker(100, "ep")
    tracker.segment_size = 4 * MIB
    for _ in range(10):
        # the opening is twice as dense as the rest of the episode
        tracker.advance(8 * MIB)
    progress = board.get("total_bytes", key=tracker._slot)
    assert progress == 80 * MIB + 90 * 4 * MIB


def test_without_a_sample_the_total_is_projected(board):
    tracker = hls._ProgressTracker(100, "ep")
    for _ in range(10):
        tracker.advance(8 * MIB)
    assert board.get("total_bytes", key=tracker._slot) == 800 * MIB
