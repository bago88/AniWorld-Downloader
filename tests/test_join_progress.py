"""Local ffmpeg work after a download (joining, converting) is not download progress."""

import io

import ffmpeg
import pytest

from aniworld.models.common import common

HEADER = "  Duration: 00:24:00.00, start: 0.000000, bitrate: N/A"


def progress_line(time, size="300000KiB", speed="496x"):
    return f"frame=34000 fps=900 q=-1.0 size= {size} time={time} speed={speed}"


class FakeProcess:
    def __init__(self, lines):
        self.stderr = io.BytesIO("\n".join(lines).encode() + b"\n")
        self.returncode = 0

    def poll(self):
        return self.returncode

    def wait(self, timeout=None):
        return self.returncode

    def kill(self):
        pass


@pytest.fixture
def board(monkeypatch):
    board = common._ProgressBoard()
    monkeypatch.setattr(common, "_ffmpeg_progress", board)
    return board


@pytest.fixture
def seen(monkeypatch, board):
    """What the queue would have shown after each ffmpeg progress line."""
    snapshots = []

    def look(*args, **kwargs):
        snapshots.append(board.snapshot())
        return False

    monkeypatch.setattr(common, "_force_cancel_requested", look)
    return snapshots


@pytest.fixture
def fake_ffmpeg(monkeypatch):
    def install(lines):
        monkeypatch.setattr(
            common.subprocess, "Popen", lambda *args, **kwargs: FakeProcess(lines)
        )

    return install


@pytest.fixture
def info_lines(monkeypatch):
    lines = []
    monkeypatch.setattr(common.logger, "info", lines.append)
    return lines


def finish_download(board, downloaded=600 * 1024 * 1024):
    board.update(
        percent=100.0,
        time="900/900 segments",
        speed="",
        bandwidth="6.1 MB/s",
        active=True,
        downloaded_bytes=downloaded,
        total_bytes=downloaded,
        total_estimated=False,
    )
    board.update(percent=0.0, time="", speed="", bandwidth="", active=False)


def run(tmp_path, source, local):
    node = ffmpeg.input(source).output(str(tmp_path / "out.mkv"))
    common._run_ffmpeg_with_progress(node, label="ep", local=local)


def test_joining_keeps_the_finished_download_on_show(
    tmp_path, board, seen, fake_ffmpeg
):
    finish_download(board)
    fake_ffmpeg([HEADER, progress_line("00:01:00.00"), progress_line("00:12:00.00")])

    run(tmp_path, str(tmp_path / "video.ts"), local=True)

    assert len(seen) == 2
    for progress in seen:
        assert progress["phase"] == common.JOINING
        assert progress["percent"] == 100.0
        assert progress["speed"] == ""
        assert progress["bandwidth"] == ""
        assert progress["downloaded_bytes"] == 600 * 1024 * 1024
        assert progress["total_bytes"] == 600 * 1024 * 1024
        assert progress["total_estimated"] is False
    assert board.snapshot()["active"] is False


def test_joining_without_a_known_size_shows_no_size(tmp_path, board, seen, fake_ffmpeg):
    fake_ffmpeg([HEADER, progress_line("00:12:00.00")])
    run(tmp_path, str(tmp_path / "video.ts"), local=True)
    assert "downloaded_bytes" not in seen[0]
    assert seen[0]["percent"] == 100.0


def test_a_conversion_after_the_join_still_shows_the_download_size(
    tmp_path, board, seen, fake_ffmpeg
):
    finish_download(board, downloaded=1234)
    fake_ffmpeg([HEADER, progress_line("00:12:00.00")])
    run(tmp_path, str(tmp_path / "video.ts"), local=True)
    run(tmp_path, str(tmp_path / "joined.mkv"), local=True)
    assert [progress["downloaded_bytes"] for progress in seen] == [1234, 1234]


def test_a_new_download_forgets_the_last_size(board):
    finish_download(board, downloaded=1234)
    board.update(percent=0.0, active=True)
    board.update(active=False)
    board.begin_local_phase(common.JOINING)
    assert "downloaded_bytes" not in board.snapshot()


def test_joining_records_no_size_estimates(tmp_path, board, seen, fake_ffmpeg):
    board.update(percent=5.0, active=True, downloaded_bytes=5, total_bytes=100)
    board.update(active=False)
    fake_ffmpeg([HEADER, progress_line("00:23:00.00")])
    run(tmp_path, str(tmp_path / "video.ts"), local=True)
    assert board.take_size_marks() == {}


def test_a_network_download_still_reports_live_progress(
    tmp_path, board, seen, fake_ffmpeg
):
    finish_download(board)
    fake_ffmpeg(
        [
            HEADER,
            progress_line("00:06:00.00", size="1000KiB", speed="1.2x"),
            progress_line("00:12:00.00", size="2000KiB", speed="1.3x"),
        ]
    )

    run(tmp_path, "https://cdn.example/index.m3u8", local=False)

    assert [progress["percent"] for progress in seen] == [25.0, 50.0]
    assert seen[-1]["speed"] == "1.3x"
    assert seen[-1]["phase"] == ""
    assert seen[-1]["downloaded_bytes"] == 2000 * 1024


def test_one_join_line_per_episode(tmp_path, board, seen, fake_ffmpeg, info_lines):
    fake_ffmpeg([HEADER, progress_line("00:23:00.00")])
    run(tmp_path, str(tmp_path / "video.ts"), local=True)
    run(tmp_path, str(tmp_path / "joined.mkv"), local=True)

    common._log_join_time(tmp_path / "Show S01E01.mkv", "parallel")
    common._log_join_time(tmp_path / "Show S01E01.mkv", "parallel")

    assert len(info_lines) == 1
    assert info_lines[0].startswith("Joined Show S01E01.mkv in ")
    assert info_lines[0].endswith(" s (parallel)")


def test_no_join_line_without_local_work(board, tmp_path, info_lines):
    common._log_join_time(tmp_path / "Show S01E01.mkv", "ffmpeg")
    assert info_lines == []


def test_a_new_attempt_forgets_the_join_time(board, tmp_path, info_lines):
    board.add_local_seconds(3.0)
    common._forget_episode_marks()
    common._log_join_time(tmp_path / "Show S01E01.mkv", "parallel")
    assert info_lines == []


def test_the_item_only_shows_joining_once_every_episode_is_joining(board):
    board.update(key=1, percent=40.0, bandwidth="5.0 MB/s", active=True)
    board.begin_local_phase(common.JOINING, key=2)
    merged = board.snapshot()
    assert merged["phase"] == ""
    assert merged["bandwidth"] == "5.0 MB/s"
    assert merged["percent"] == 140.0

    board.begin_local_phase(common.JOINING, key=1)
    assert board.snapshot()["phase"] == common.JOINING


@pytest.mark.parametrize(
    "path",
    ["manual", "parallel"],
)
def test_the_hls_joins_run_as_local_work(tmp_path, monkeypatch, path):
    calls = []
    monkeypatch.setattr(
        common, "_run_ffmpeg_with_progress", lambda node, **kw: calls.append(kw)
    )
    video = tmp_path / "x.hls_video.ts"
    video.write_bytes(b"v")
    temp_full = tmp_path / "x.temp_full.mkv"

    if path == "manual":
        monkeypatch.setattr(
            common,
            "_download_hls_manual",
            lambda *args, **kwargs: (video, None),
        )
        mode = common._download_full_stream(
            "https://cdn.example/index.m3u8", temp_full, {}, {}, {}, "copy", "ep", "deu"
        )
    else:
        from aniworld.models.common import parallel_hls

        monkeypatch.setattr(
            parallel_hls,
            "download_parallel_hls",
            lambda *args, **kwargs: ([video], parallel_hls.DownloadStats(threads=4)),
        )
        mode = "parallel"
        common._download_full_stream_parallel(
            None,
            "https://cdn.example/index.m3u8",
            temp_full,
            {},
            {},
            "copy",
            "ep",
            "deu",
        )

    assert mode == path
    assert calls == [{"label": "ep", "local": True}]


def test_the_ffmpeg_download_path_is_not_local(tmp_path, monkeypatch):
    calls = []
    monkeypatch.setattr(
        common, "_run_ffmpeg_with_progress", lambda node, **kw: calls.append(kw)
    )
    common._download_full_stream(
        "https://cdn.example/video.mp4",
        tmp_path / "x.temp_full.mkv",
        {},
        {},
        {},
        "copy",
        "ep",
        "deu",
    )
    assert calls == [{"label": "ep", "verify_complete": True}]


def test_a_container_conversion_runs_as_local_work(tmp_path, monkeypatch):
    calls = []

    def convert(node, **kw):
        calls.append(kw)
        (tmp_path / "Show S01E01.convert.mp4").write_bytes(b"m")

    monkeypatch.setattr(common, "_run_ffmpeg_with_progress", convert)
    temp = tmp_path / "Show S01E01.temp_full.mkv"
    temp.write_bytes(b"k")
    common._finalize_episode(temp, tmp_path / "Show S01E01.mp4", "ep")
    assert calls == [{"label": "ep", "local": True}]
