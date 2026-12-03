"""Pausing every download and capping their combined rate."""

import os
import queue
import threading
import time
from types import SimpleNamespace

import ffmpeg
import pytest

from aniworld.models.common import common, download_control
from aniworld.models.common.download_control import (
    DownloadPause,
    ProcessHold,
    RateLimiter,
    download_pause,
)
from aniworld.web import db, settings_store, worker
from aniworld.web.settings_store import SettingsError, update_settings

MIB = 1024 * 1024
WAIT = 5


class FakeClock:
    def __init__(self):
        self.now = 0.0

    def __call__(self):
        return self.now

    def sleep(self, seconds):
        self.now += seconds


class LogLines:
    def __init__(self):
        self.lines = []

    def info(self, message, *args):
        self.lines.append(message % args if args else message)

    warning = debug = info


@pytest.fixture
def log(monkeypatch):
    lines = LogLines()
    monkeypatch.setattr(download_control, "logger", lines)
    monkeypatch.setattr(settings_store, "logger", lines)
    return lines


@pytest.fixture
def controls_on(monkeypatch):
    monkeypatch.setenv("ANIWORLD_DOWNLOAD_CONTROLS", "1")


def wait_until(condition):
    deadline = time.monotonic() + WAIT
    while not condition():
        assert time.monotonic() < deadline, "condition never came true"
        time.sleep(0.01)


# ---------------------------------------------------------------------------
# Pause
# ---------------------------------------------------------------------------
def test_pause_and_resume_are_logged_with_how_long(log):
    clock = FakeClock()
    pause = DownloadPause(clock)
    pause.pause(30)
    clock.now = 252
    assert pause.state() == {
        "paused": True,
        "paused_seconds": 252,
        "resume_in_seconds": 1548,
    }
    assert pause.resume() is True
    assert pause.resume() is False
    assert log.lines == [
        "Downloads paused (auto resume in 30 min)",
        "Downloads resumed after 4.2 min",
    ]


def test_a_timed_pause_resumes_on_its_own(log):
    clock = FakeClock()
    pause = DownloadPause(clock)
    pause.pause(15)
    clock.now = 15 * 60 - 1
    assert pause.is_paused()
    clock.now = 15 * 60
    assert not pause.is_paused()
    assert pause.state()["paused"] is False
    assert log.lines[-1] == "Downloads resumed automatically after 15.0 min"


def test_a_waiting_download_continues_when_resumed():
    pause = DownloadPause()
    pause.pause()
    released = threading.Event()
    thread = threading.Thread(
        target=lambda: (pause.wait_while_paused(), released.set()), daemon=True
    )
    thread.start()
    assert not released.wait(0.2)
    pause.resume()
    assert released.wait(WAIT)


def test_a_waiting_download_can_give_up():
    pause = DownloadPause()
    pause.pause()

    def cancelled():
        raise common.DownloadCancelled("Download cancelled")

    with pytest.raises(common.DownloadCancelled):
        pause.wait_while_paused(cancelled)


# ---------------------------------------------------------------------------
# Rate limit
# ---------------------------------------------------------------------------
def test_the_rate_limiter_caps_throughput():
    clock = FakeClock()
    limiter = RateLimiter(lambda: 2.0, clock, clock.sleep)
    for _ in range(160):
        limiter.consume(64 * 1024)
    # 10 MiB at 2 MiB/s, the first second's worth passes as a burst
    assert clock.now == pytest.approx(4.0, abs=0.01)


def test_parallel_downloads_share_one_bucket():
    clock = FakeClock()
    limiter = RateLimiter(lambda: 1.0, clock, clock.sleep)
    for _ in range(40):
        limiter.consume(64 * 1024)  # one download
        limiter.consume(64 * 1024)  # and another one
    assert clock.now == pytest.approx(4.0, abs=0.01)


def test_no_limit_never_waits():
    clock = FakeClock()
    limiter = RateLimiter(lambda: 0.0, clock, clock.sleep)
    limiter.consume(500 * MIB)
    assert clock.now == 0


def test_lifting_the_limit_ends_a_wait():
    clock = FakeClock()
    rate = {"value": 1.0}
    limiter = RateLimiter(lambda: rate["value"], clock, clock.sleep)

    def sleep(seconds):
        clock.sleep(seconds)
        rate["value"] = 0.0

    limiter._sleep = sleep
    limiter.consume(20 * MIB)
    assert clock.now == pytest.approx(1.0)


def test_the_limit_is_read_from_the_settings(monkeypatch):
    monkeypatch.setenv("ANIWORLD_MAX_DOWNLOAD_RATE", "3")
    assert download_control.max_download_rate() == 0.0
    monkeypatch.setenv("ANIWORLD_DOWNLOAD_CONTROLS", "1")
    assert download_control.max_download_rate() == 3.0
    monkeypatch.setenv("ANIWORLD_MAX_DOWNLOAD_RATE", "")
    assert download_control.max_download_rate() == 0.0


def test_a_capped_body_is_streamed_and_paced(monkeypatch):
    clock = FakeClock()
    monkeypatch.setattr(
        download_control,
        "rate_limiter",
        RateLimiter(lambda: 1.0, clock, clock.sleep),
    )
    body = b"x" * (3 * MIB)
    response = SimpleNamespace(
        iter_content=lambda size: (
            body[i : i + size] for i in range(0, len(body), size)
        )
    )
    assert download_control.limited_request() == {"stream": True}
    assert download_control.read_body(response) == body
    assert clock.now == pytest.approx(2.0, abs=0.01)


# ---------------------------------------------------------------------------
# FFmpeg: held with SIGSTOP, never mistaken for a stall
# ---------------------------------------------------------------------------
HEADER = "  Duration: 00:23:45.00, start: 0.000000, bitrate: N/A"


def progress(at, size_kib=302000):
    return f"frame=34000 fps=200 q=-1.0 size=  {size_kib}KiB time={at} speed=10x"


class LiveStderr:
    """FFmpeg's stderr, written by the test while the download runs."""

    def __init__(self):
        self._bytes = queue.Queue()

    def write(self, line):
        for byte in (line + "\n").encode():
            self._bytes.put(bytes([byte]))

    def close(self):
        self._bytes.put(b"")

    def read(self, size):
        return self._bytes.get()


class LiveProcess:
    def __init__(self):
        self.pid = 4242
        self.stderr = LiveStderr()
        self.returncode = None
        self.killed = False

    def poll(self):
        return self.returncode

    def wait(self, timeout=None):
        return self.returncode

    def kill(self):
        self.killed = True
        self.returncode = -9
        self.stderr.close()

    def finish(self):
        self.returncode = 0
        self.stderr.close()


@pytest.fixture
def ffmpeg_run(monkeypatch, tmp_path):
    process = LiveProcess()
    signals = []
    monkeypatch.setattr(common.subprocess, "Popen", lambda *a, **k: process)
    monkeypatch.setattr(common, "FFMPEG_STALL_SECONDS", 0.3)
    monkeypatch.setattr(common, "FFMPEG_LINE_POLL_SECONDS", 0.05)
    monkeypatch.setattr(
        download_control, "suspend_process", lambda p: signals.append("STOP") or True
    )
    monkeypatch.setattr(
        download_control, "resume_process", lambda p: signals.append("CONT")
    )
    outcome = {}

    def run():
        node = ffmpeg.input("https://cdn.example/video.mp4").output(
            str(tmp_path / "out.mkv")
        )
        try:
            common._run_ffmpeg_with_progress(node)
        except Exception as exc:
            outcome["error"] = exc

    thread = threading.Thread(target=run, daemon=True)
    return SimpleNamespace(
        process=process, signals=signals, outcome=outcome, thread=thread
    )


def test_a_paused_ffmpeg_is_stopped_and_not_killed_as_stalled(ffmpeg_run):
    process, signals = ffmpeg_run.process, ffmpeg_run.signals
    download_pause.pause()
    ffmpeg_run.thread.start()
    process.stderr.write(HEADER)
    process.stderr.write(progress("00:01:00.00"))
    wait_until(lambda: signals == ["STOP"])

    time.sleep(1.0)  # more than three stall timeouts without a line
    assert not process.killed

    download_pause.resume()
    wait_until(lambda: signals == ["STOP", "CONT"])
    process.stderr.write(progress("00:23:44.20"))
    process.finish()
    ffmpeg_run.thread.join(WAIT)
    assert ffmpeg_run.outcome == {}
    assert not process.killed


def test_a_silent_ffmpeg_that_is_not_paused_still_counts_as_stalled(ffmpeg_run):
    process = ffmpeg_run.process
    ffmpeg_run.thread.start()
    process.stderr.write(HEADER)
    process.stderr.write(progress("00:01:00.00"))
    ffmpeg_run.thread.join(WAIT)
    assert process.killed
    assert ffmpeg_run.signals == []


def test_a_force_cancel_kills_a_paused_ffmpeg(ffmpeg_run, monkeypatch):
    process = ffmpeg_run.process
    cancel = threading.Event()
    monkeypatch.setattr(common, "_force_cancel_requested", cancel.is_set)
    download_pause.pause()
    ffmpeg_run.thread.start()
    process.stderr.write(progress("00:01:00.00"))
    wait_until(lambda: ffmpeg_run.signals == ["STOP"])
    cancel.set()
    ffmpeg_run.thread.join(WAIT)
    assert process.killed
    assert isinstance(ffmpeg_run.outcome["error"], common.DownloadCancelled)


def test_ffmpeg_ahead_of_the_rate_limit_sleeps_it_off(monkeypatch):
    clock = FakeClock()
    monkeypatch.setattr(
        download_control,
        "rate_limiter",
        RateLimiter(lambda: 1.0, clock, clock.sleep),
    )
    signals = []
    monkeypatch.setattr(
        download_control, "suspend_process", lambda p: signals.append("STOP") or True
    )
    monkeypatch.setattr(
        download_control, "resume_process", lambda p: signals.append("CONT")
    )
    hold = ProcessHold(SimpleNamespace(pid=1), clock)

    hold.update(3 * MIB)  # two seconds more than the burst allows
    assert hold.suspended
    clock.now = 1.5
    assert hold.update() is False
    clock.now = 2.1
    assert hold.update() is True
    assert signals == ["STOP", "CONT"]


# ---------------------------------------------------------------------------
# Python fetchers
# ---------------------------------------------------------------------------
def test_manual_hls_holds_the_next_segment_while_paused(monkeypatch, tmp_path):
    fetched = []
    playlist = "#EXTM3U\n" + "".join(
        f"#EXTINF:4,\nhttps://cdn.example/s{i}.jpg\n" for i in range(3)
    )
    playlist += "#EXT-X-ENDLIST\n"

    class Session:
        def get(self, url, headers=None, timeout=None):
            if url.endswith(".m3u8"):
                return SimpleNamespace(text=playlist, raise_for_status=lambda: None)
            fetched.append(url)
            return SimpleNamespace(content=b"ts", raise_for_status=lambda: None)

    monkeypatch.setattr(common.niquests, "Session", Session)
    download_pause.pause()
    result = {}
    thread = threading.Thread(
        target=lambda: result.update(
            paths=common._download_hls_manual(
                "https://cdn.example/index.m3u8", {}, tmp_path / "out.ts"
            )
        ),
        daemon=True,
    )
    thread.start()
    time.sleep(0.3)
    assert fetched == []

    download_pause.resume()
    thread.join(WAIT)
    assert len(fetched) == 3
    assert (tmp_path / "out.ts").read_bytes() == b"tststs"


# ---------------------------------------------------------------------------
# The queue worker
# ---------------------------------------------------------------------------
@pytest.fixture
def entries(monkeypatch):
    started = []

    def download_entry(queue_id, progress, entry, item, selected_path, shared=None):
        started.append(entry)
        return entry, None

    monkeypatch.setattr(worker, "_download_entry", download_entry)
    monkeypatch.setattr(worker, "PAUSE_POLL_SECONDS", 0.02)
    monkeypatch.setattr(worker, "_notify_discord", lambda *a, **k: None)
    return started


def test_a_pause_holds_the_next_episode_back(queue_item, entries):
    queue_id = queue_item(episodes=["ep1", "ep2"])
    download_pause.pause()
    result = {}
    thread = threading.Thread(
        target=lambda: result.update(
            status=worker._process(db.get_queue_item(queue_id))
        ),
        daemon=True,
    )
    thread.start()
    time.sleep(0.3)
    assert entries == []

    download_pause.resume()
    thread.join(WAIT)
    assert entries == ["ep1", "ep2"]
    assert result["status"] == "completed"


def test_a_cancel_while_paused_ends_the_item(queue_item, entries):
    queue_id = queue_item(episodes=["ep1", "ep2"])
    download_pause.pause()
    db.set_queue_status(queue_id, "running")
    db.cancel_queue_item(queue_id)
    assert worker._process(db.get_queue_item(queue_id)) == "cancelled"
    assert entries == []


def test_nothing_new_is_claimed_while_paused(queue_item, entries, monkeypatch):
    monkeypatch.setenv("ANIWORLD_PARALLEL_DOWNLOADS", "1")
    queue_id = queue_item(episodes=["ep1"])
    download_pause.pause()
    worker._run_in_parallel()
    assert entries == []
    assert db.get_queue_item(queue_id)["status"] == "queued"

    download_pause.resume()
    worker._run_in_parallel()
    assert entries == ["ep1"]


# ---------------------------------------------------------------------------
# Settings
# ---------------------------------------------------------------------------
def test_download_controls_are_off_by_default():
    settings = settings_store.read_settings()
    assert settings["download_controls"] is False
    assert settings["max_download_rate"] == 0.0


def test_the_rate_limit_round_trips_and_is_logged(log, controls_on):
    update_settings({"max_download_rate": "2,5"})
    assert os.environ["ANIWORLD_MAX_DOWNLOAD_RATE"] == "2.5"
    assert settings_store.read_settings()["max_download_rate"] == 2.5
    assert download_control.max_download_rate() == 2.5

    update_settings({"max_download_rate": ""})
    assert download_control.max_download_rate() == 0.0
    assert log.lines == [
        "Download rate limit set to 2.5 MB/s",
        "Download rate limit set to unlimited",
    ]


@pytest.mark.parametrize("rate", ["fast", "-1", "nan"])
def test_a_bad_rate_limit_is_refused(rate):
    with pytest.raises(SettingsError):
        update_settings({"max_download_rate": rate})


def test_switching_the_controls_off_ends_a_pause(controls_on):
    download_pause.pause()
    update_settings({"download_controls": False})
    assert not download_pause.is_paused()


def test_the_settings_export_carries_the_controls(controls_on):
    update_settings({"max_download_rate": 4})
    exported = settings_store.export_env()
    assert "ANIWORLD_DOWNLOAD_CONTROLS=1" in exported
    assert "ANIWORLD_MAX_DOWNLOAD_RATE=4" in exported


# ---------------------------------------------------------------------------
# API
# ---------------------------------------------------------------------------
def test_the_api_is_not_there_with_the_controls_off(client):
    assert client.get("/api/downloads/state").status_code == 404
    assert client.post("/api/downloads/pause", json={}).status_code == 404
    assert "download_controls" not in client.get("/api/queue").get_json()
    assert not download_pause.is_paused()


def test_pause_and_resume_through_the_api(client, controls_on):
    paused = client.post("/api/downloads/pause", json={"minutes": 30}).get_json()
    assert paused["paused"] is True
    assert 1790 <= paused["resume_in_seconds"] <= 1800

    queue = client.get("/api/queue?status=running&limit=1").get_json()
    assert queue["download_controls"]["paused"] is True

    resumed = client.post("/api/downloads/resume").get_json()
    assert resumed["paused"] is False
    assert client.get("/api/downloads/state").get_json()["paused"] is False


def test_pausing_until_resumed_through_the_api(client, controls_on):
    state = client.post("/api/downloads/pause", json={"minutes": None}).get_json()
    assert state["paused"] is True
    assert state["resume_in_seconds"] is None


def test_an_odd_auto_resume_time_is_refused(client, controls_on):
    response = client.post("/api/downloads/pause", json={"minutes": 7})
    assert response.status_code == 400
    assert not download_pause.is_paused()


def test_the_queue_page_shows_the_pause_button_only_when_on(client, monkeypatch):
    assert b"pauseDownloadsBtn" not in client.get("/queue").data
    monkeypatch.setenv("ANIWORLD_DOWNLOAD_CONTROLS", "1")
    assert b"pauseDownloadsBtn" in client.get("/queue").data
