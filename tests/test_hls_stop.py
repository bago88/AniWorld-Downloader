"""The parallel HLS downloader stops its workers once a download is over.

No request leaves the machine: the HTTP session is a fake whose segments
either fail at once or hang until the test lets them go.
"""

import threading
import time

import pytest

from aniworld.models.common import hls

CONCURRENCY = 4
SEGMENTS = 40


class FakeResponse:
    content = b"segment"

    def raise_for_status(self):
        pass


class FakeSession:
    """Fails the segments in `broken`, holds every other one until released."""

    def __init__(self, broken=(), on_get=None):
        self.broken = set(broken)
        self.on_get = on_get
        self.requested = []
        self.release = threading.Event()
        self._lock = threading.Lock()

    def get(self, url, **kwargs):
        with self._lock:
            self.requested.append(url)
        if self.on_get:
            self.on_get(url)
        if url in self.broken:
            raise ConnectionError(f"{url} is down")
        self.release.wait(5)
        return FakeResponse()


class Tracker:
    def __init__(self, total):
        pass

    def advance(self, size):
        pass


def segment_url(number):
    return f"https://cdn.invalid/seg{number}.ts"


@pytest.fixture
def session(monkeypatch):
    playlist = "#EXTM3U\n"
    playlist += "".join(f"#EXTINF:1,\n{segment_url(n)}\n" for n in range(SEGMENTS))
    playlist += "#EXT-X-ENDLIST\n"
    monkeypatch.setenv("ANIWORLD_HLS_CONCURRENCY", str(CONCURRENCY))
    monkeypatch.setattr(hls, "_fetch_text", lambda *_: playlist)
    monkeypatch.setattr(hls, "SEGMENT_RETRIES", 1)

    fake = FakeSession()
    monkeypatch.setattr(hls, "_session", lambda: fake)
    yield fake
    fake.release.set()


def download(tmp_path):
    return hls._download_playlist(
        "https://cdn.invalid/video.m3u8", {}, tmp_path / "video", ".hls", Tracker
    )


def requests_after_the_rest_finish(session):
    session.release.set()
    time.sleep(0.3)
    return len(session.requested)


def test_a_broken_segment_drops_the_queued_ones(session, tmp_path):
    session.broken = {segment_url(0)}

    started = time.monotonic()
    with pytest.raises(RuntimeError, match="seg0"):
        download(tmp_path)

    assert time.monotonic() - started < 2, "the hanging segments are not awaited"
    # The window queues twice as many segments as there are workers. Only the
    # ones already in flight may still go out, plus one the freed worker grabs.
    assert requests_after_the_rest_finish(session) <= CONCURRENCY + 1


def test_a_force_cancel_drops_the_queued_ones(session, tmp_path, monkeypatch):
    common = hls._common()
    force_cancelled = threading.Event()
    monkeypatch.setattr(common, "_download_queue_id", lambda: 7)
    monkeypatch.setattr(
        common, "_force_cancel_requested", lambda queue_id: force_cancelled.is_set()
    )

    def cancel_on_the_first_segment(url):
        if url == segment_url(0):
            force_cancelled.set()

    session.on_get = cancel_on_the_first_segment
    session.release.set()

    with pytest.raises(common.DownloadCancelled):
        download(tmp_path)

    assert len(session.requested) <= CONCURRENCY


def test_a_stopped_download_skips_the_remaining_retries(monkeypatch):
    fake = FakeSession(broken={segment_url(0)})
    monkeypatch.setattr(hls, "_session", lambda: fake)
    stop = threading.Event()
    threading.Timer(0.1, stop.set).start()

    started = time.monotonic()
    with pytest.raises(hls._common().DownloadCancelled):
        hls._fetch_bytes(segment_url(0), {}, stop)

    assert time.monotonic() - started < 1, "the backoff is cut short"
    assert fake.requested == [segment_url(0)]


def test_a_pause_holds_every_segment_until_resumed(session, tmp_path):
    from aniworld.models.common.download_control import download_pause

    session.release.set()
    download_pause.pause()
    result = {}
    thread = threading.Thread(
        target=lambda: result.update(path=download(tmp_path)), daemon=True
    )
    thread.start()
    time.sleep(0.3)
    assert session.requested == []

    download_pause.resume()
    thread.join(5)
    assert len(session.requested) == SEGMENTS
    assert result["path"].read_bytes() == b"segment" * SEGMENTS
