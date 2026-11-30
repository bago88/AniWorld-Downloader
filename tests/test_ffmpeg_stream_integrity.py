"""Clean ffmpeg exits that still produced a gapped or truncated download."""

import io
from types import SimpleNamespace

import ffmpeg
import pytest

from aniworld.models import AniworldEpisode
from aniworld.models.common import common

HEADER = "  Duration: 00:23:45.00, start: 0.000000, bitrate: N/A"
SKIPPED = "[hls @ 000001] Segment {} of playlist 0 failed too many times, skipping"


def progress(time):
    return f"frame=34000 fps=200 q=-1.0 size=  302000KiB time={time} speed=10x"


class FakeProcess:
    def __init__(self, lines, returncode=0):
        self.stderr = io.BytesIO("\n".join(lines).encode() + b"\n")
        self.returncode = returncode

    def poll(self):
        return self.returncode

    def wait(self, timeout=None):
        return self.returncode

    def kill(self):
        pass


@pytest.fixture
def fake_ffmpeg(monkeypatch):
    def install(lines, returncode=0):
        monkeypatch.setattr(
            common.subprocess,
            "Popen",
            lambda *args, **kwargs: FakeProcess(lines, returncode),
        )

    return install


def run(tmp_path, verify_complete=True):
    node = ffmpeg.input("https://cdn.example/index.m3u8").output(
        str(tmp_path / "out.mkv")
    )
    common._run_ffmpeg_with_progress(node, verify_complete=verify_complete)


def test_complete_stream_passes(tmp_path, fake_ffmpeg):
    fake_ffmpeg([HEADER, progress("00:12:00.00"), progress("00:23:44.20")])
    run(tmp_path)


def test_skipped_segments_fail_the_download(tmp_path, fake_ffmpeg):
    fake_ffmpeg(
        [
            HEADER,
            "[hls @ 000001] Failed to open segment 116 of playlist 0",
            SKIPPED.format(116),
            SKIPPED.format(117),
            progress("00:23:44.20"),
        ]
    )
    with pytest.raises(common.IncompleteStreamError, match="2 segments skipped"):
        run(tmp_path)


def test_truncated_output_fails_the_download(tmp_path, fake_ffmpeg):
    fake_ffmpeg([HEADER, progress("00:18:02.50")])
    with pytest.raises(common.IncompleteStreamError, match="output 18:02 of 23:45"):
        run(tmp_path)


def test_remux_and_merge_runs_are_not_checked(tmp_path, fake_ffmpeg):
    fake_ffmpeg([HEADER, SKIPPED.format(1), progress("00:01:00.00")])
    run(tmp_path, verify_complete=False)


def test_failed_exit_code_still_reports_ffmpeg_error(tmp_path, fake_ffmpeg):
    fake_ffmpeg([HEADER, SKIPPED.format(1)], returncode=183)
    with pytest.raises(RuntimeError, match="rc=183") as raised:
        run(tmp_path)
    assert not isinstance(raised.value, common.IncompleteStreamError)


@pytest.mark.parametrize(
    "skipped,expected,written,reason",
    [
        (0, 1425.0, 1424.0, None),
        (0, 1425.0, 1400.0, None),  # 25 s short is within 2 %
        (0, 1425.0, 1390.0, "output 23:10 of 23:45"),
        (0, 120.0, 116.0, None),  # short clips get 5 s of slack
        (0, 120.0, 114.0, "output 1:54 of 2:00"),
        (0, 0.0, 10.0, None),  # unknown duration (live or N/A)
        (0, 1425.0, None, None),  # no progress line with a time
        (1, 1425.0, 1425.0, "1 segment skipped"),
        (0, 3700.0, 3000.0, "output 50:00 of 1:01:40"),
    ],
)
def test_incomplete_stream_reason(skipped, expected, written, reason):
    result = common._incomplete_stream_reason(skipped, expected, written)
    if reason is None:
        assert result is None
    else:
        assert result.startswith("stream incomplete: ")
        assert result.endswith(reason)


def test_time_na_is_not_taken_as_written_duration(tmp_path, fake_ffmpeg):
    fake_ffmpeg([HEADER, "size=N/A time=N/A bitrate=N/A speed=N/A"])
    run(tmp_path)


def make_episode(tmp_path, monkeypatch, stream_url):
    monkeypatch.setattr(common, "platform", SimpleNamespace(system=lambda: "Linux"))
    monkeypatch.setenv("ANIWORLD_NAMING_TEMPLATE", "{title} S{season}E{episode}.mkv")
    episode = AniworldEpisode(
        "https://aniworld.to/anime/stream/example/staffel-1/episode-1",
        series=SimpleNamespace(
            title_cleaned="Example", release_year="2024", imdb="tt1"
        ),
        season=SimpleNamespace(season_number=1),
        episode_number=1,
        title_en="Title",
        selected_path=tmp_path,
        selected_language="German Sub",
    )
    monkeypatch.setattr(type(episode), "provider_attempt_order", lambda self: ("VOE",))
    monkeypatch.setattr(type(episode), "stream_url", stream_url)
    return episode


def test_incomplete_attempt_is_retried_and_never_kept(tmp_path, monkeypatch):
    episode = make_episode(tmp_path, monkeypatch, "https://cdn.example/x.m3u8")
    waits = []
    monkeypatch.setattr(common, "_wait_before_retry", lambda s: waits.append(s) or 1)
    attempts = []

    def download(url, temp_full, *args):
        attempts.append(temp_full)
        temp_full.write_bytes(b"partial")
        if len(attempts) == 1:
            raise common.IncompleteStreamError("stream incomplete: 3 segments skipped")

    monkeypatch.setattr(common, "_download_full_stream", download)
    monkeypatch.setattr(
        common,
        "_finalize_episode",
        lambda temp, target, *a, **k: temp.replace(target),
    )
    episode.download()
    assert len(attempts) == 2
    assert waits == [common.RETRY_BACKOFF_SECONDS]
    assert episode._episode_path.read_bytes() == b"partial"


def test_incomplete_attempts_leave_no_file_behind(tmp_path, monkeypatch):
    episode = make_episode(tmp_path, monkeypatch, "https://cdn.example/x.m3u8")
    monkeypatch.setattr(common, "_wait_before_retry", lambda seconds: True)

    def download(url, temp_full, *args):
        temp_full.write_bytes(b"partial")
        raise common.IncompleteStreamError("stream incomplete: output 18:02 of 23:45")

    monkeypatch.setattr(common, "_download_full_stream", download)
    with pytest.raises(RuntimeError, match="output 18:02 of 23:45"):
        episode.download()
    assert not episode._episode_path.exists()
    assert not episode._episode_path.with_suffix(".temp_full.mkv").exists()


def test_force_cancel_during_backoff_stops_retrying(tmp_path, monkeypatch):
    episode = make_episode(tmp_path, monkeypatch, "https://cdn.example/x.m3u8")
    monkeypatch.setattr(common, "_wait_before_retry", lambda seconds: False)
    attempts = []

    def download(*args):
        attempts.append(args)
        raise RuntimeError("ffmpeg error (rc=183)")

    monkeypatch.setattr(common, "_download_full_stream", download)
    with pytest.raises(common.DownloadCancelled):
        episode.download()
    assert len(attempts) == 1


def test_wait_before_retry_returns_early_on_force_cancel(monkeypatch):
    monkeypatch.setattr(common, "_force_cancel_requested", lambda: True)
    monkeypatch.setattr(common.time, "sleep", lambda s: pytest.fail("slept"))
    assert common._wait_before_retry(30) is False
