"""Opt-in parallel HLS download for VOE, Filemoon and Vidmoly."""

import random
import re
import threading
import time
from pathlib import Path
from types import SimpleNamespace

import ffmpeg
import pytest

from aniworld.models.common import common, download_control, parallel_hls
from aniworld.models.common.hls import HLSUnsupported

BASE = "https://cdn.example/hls"


def media_playlist(count, extra=""):
    body = "".join(f"#EXTINF:4.000,\nseg{i}.ts\n" for i in range(count))
    return f"#EXTM3U\n#EXT-X-TARGETDURATION:4\n{extra}{body}#EXT-X-ENDLIST\n"


class FakeCdn:
    """Serves playlists and segments, segment `segN.ts` holds b"<N>"."""

    def __init__(self, playlists, refuse=None, broken=None, jitter=False, files=None):
        self.playlists = playlists
        self.files = files or {}
        self.refuse = refuse or (lambda name, token: False)
        self.broken = broken or {}
        self.jitter = jitter
        self.requests = []
        self.headers = []
        self.lock = threading.Lock()

    def get(self, url, headers=None, timeout=None, stream=False):
        path, _, query = url.partition("?")
        name = path.rsplit("/", 1)[-1]
        token = query.removeprefix("t=")
        with self.lock:
            self.requests.append((name, token))
            self.headers.append(headers)
            failures_left = self.broken.get(name, 0)
            if failures_left:
                self.broken[name] = failures_left - 1
        if self.jitter:
            time.sleep(random.uniform(0, 0.01))
        if name in self.playlists:
            return response(200, text=self.playlists[name].replace("TOKEN", token))
        if name in self.files:
            return response(200, content=self.files[name])
        if self.refuse(name, token):
            return response(403)
        if failures_left:
            return response(500)
        return response(200, content=name.removeprefix("seg").split(".")[0].encode())

    def segment_requests(self, token=None):
        return [
            name
            for name, used in self.requests
            if name.startswith("seg") and (token is None or used == token)
        ]


def response(status, text="", content=b""):
    def raise_for_status():
        if status >= 400:
            raise RuntimeError(f"HTTP {status}")

    return SimpleNamespace(
        status_code=status,
        text=text,
        content=content,
        raise_for_status=raise_for_status,
    )


@pytest.fixture
def cdn(monkeypatch):
    def install(*args, **kwargs):
        fake = FakeCdn(*args, **kwargs)
        monkeypatch.setattr(
            parallel_hls,
            "_new_session",
            lambda: SimpleNamespace(get=fake.get, close=lambda: None),
        )
        return fake

    monkeypatch.setattr(parallel_hls, "RETRY_DELAYS", (0, 0, 0))
    monkeypatch.setenv("ANIWORLD_HLS_CONCURRENCY", "4")
    return install


def tokenized(count):
    """A master whose variant and segments carry the token of the stream URL."""
    return {
        "master.m3u8": (
            "#EXTM3U\n#EXT-X-STREAM-INF:BANDWIDTH=800000\nlow.m3u8?t=TOKEN\n"
            "#EXT-X-STREAM-INF:BANDWIDTH=3000000\nhigh.m3u8?t=TOKEN\n"
        ),
        "high.m3u8": media_playlist(count).replace(".ts\n", ".ts?t=TOKEN\n"),
        "low.m3u8": media_playlist(1),
    }


def download(folder, url=f"{BASE}/master.m3u8?t=1", **kwargs):
    kwargs.setdefault("headers", {"Referer": "https://voe.sx/"})
    kwargs.setdefault("audio_code", "deu")
    return parallel_hls.download_parallel_hls(url, folder / "ep.hlswork", **kwargs)


@pytest.fixture
def work(tmp_path):
    folder = tmp_path / "work"
    folder.mkdir()
    return folder


def test_segments_arrive_in_playlist_order(work, cdn):
    fake = cdn(tokenized(40), jitter=True)
    (video,), stats = download(work)

    assert video.read_bytes() == b"".join(str(i).encode() for i in range(40))
    assert video.suffix == ".ts"
    assert (stats.threads, stats.segments, stats.resolves) == (4, 40, 0)
    assert stats.bytes == video.stat().st_size
    assert "low.m3u8" not in [name for name, _ in fake.requests]
    assert all(h["Referer"] == "https://voe.sx/" for h in fake.headers)
    assert all(h["User-Agent"] for h in fake.headers)


@pytest.mark.parametrize("setting,sampled", [("1", True), ("0", False)])
def test_the_video_size_is_sampled_only_when_shown(
    work, cdn, monkeypatch, setting, sampled
):
    monkeypatch.setenv("ANIWORLD_SHOW_DOWNLOAD_SIZE", setting)
    calls = []
    monkeypatch.setattr(
        parallel_hls.hls,
        "sample_segment_size",
        lambda uris, size_of, tracker: calls.append(uris),
    )
    cdn(tokenized(40))
    download(work)

    assert bool(calls) is sampled
    if sampled:
        assert len(calls) == 1 and len(calls[0]) == 40
        assert calls[0][0].endswith("/seg0.ts?t=1")


def test_separate_audio_rendition_is_downloaded_too(work, cdn):
    cdn(
        {
            "master.m3u8": (
                '#EXTM3U\n#EXT-X-MEDIA:TYPE=AUDIO,GROUP-ID="a",LANGUAGE="en",URI="en.m3u8"\n'
                '#EXT-X-MEDIA:TYPE=AUDIO,GROUP-ID="a",LANGUAGE="de",URI="de.m3u8"\n'
                '#EXT-X-STREAM-INF:BANDWIDTH=1,AUDIO="a"\nvideo.m3u8\n'
            ),
            "video.m3u8": media_playlist(3),
            "de.m3u8": media_playlist(3).replace("seg", "seg9"),
            "en.m3u8": media_playlist(3).replace("seg", "seg7"),
        }
    )
    (video, audio), _ = download(work)
    assert video.read_bytes() == b"012"
    assert audio.read_bytes() == b"909192"


def test_flaky_segment_is_retried(work, cdn):
    cdn(tokenized(5), broken={"seg2.ts": 2})
    (video,), stats = download(work)
    assert video.read_bytes() == b"01234"
    assert stats.segment_retries == 2


def test_a_segment_that_never_arrives_fails_the_attempt(work, cdn):
    fake = cdn(tokenized(30), broken={"seg3.ts": 99})
    with pytest.raises(parallel_hls.SegmentFailed, match="seg3.ts"):
        download(work)
    assert fake.segment_requests().count("seg3.ts") == parallel_hls.SEGMENT_ATTEMPTS
    assert list(work.iterdir()) == []


def test_refused_segments_resume_with_a_fresh_stream(work, cdn):
    fake = cdn(
        tokenized(20),
        refuse=lambda name, token: token == "1" and int(name[3:-3]) >= 6,
    )
    resolved = []

    def resolve():
        resolved.append(True)
        return f"{BASE}/master.m3u8?t=2"

    (video,), stats = download(work, resolve_stream_url=resolve)

    assert video.read_bytes() == b"".join(str(i).encode() for i in range(20))
    assert resolved == [True]
    assert stats.resolves == 1
    assert stats.segments == 20
    refetched = {int(name[3:-3]) for name in fake.segment_requests(token="2")}
    assert refetched == set(range(6, 20)), "segments already written are kept"


def test_refused_again_after_resolving_fails(work, cdn):
    cdn(tokenized(10), refuse=lambda name, token: int(name[3:-3]) >= 4)
    with pytest.raises(parallel_hls.StreamExpired, match="still refused"):
        download(work, resolve_stream_url=lambda: f"{BASE}/master.m3u8?t=2")
    assert list(work.iterdir()) == []


def test_fresh_stream_with_other_segments_fails(work, cdn):
    playlists = tokenized(10)
    playlists["other.m3u8"] = media_playlist(11)
    cdn(playlists, refuse=lambda name, token: token == "1" and name == "seg5.ts")
    with pytest.raises(parallel_hls.StreamExpired, match="different segment layout"):
        download(work, resolve_stream_url=lambda: f"{BASE}/other.m3u8")


def test_refused_without_resolver_fails(work, cdn):
    cdn(tokenized(4), refuse=lambda name, token: name == "seg1.ts")
    with pytest.raises(parallel_hls.StreamExpired):
        download(work)


@pytest.mark.parametrize(
    "extra",
    [
        "#EXT-X-BYTERANGE:100@0\n",
        '#EXT-X-KEY:METHOD=SAMPLE-AES,URI="k"\n',
        '#EXT-X-MAP:URI="a.mp4"\n#EXT-X-MAP:URI="b.mp4"\n',
    ],
)
def test_unsupported_playlists_are_reported(work, cdn, extra):
    cdn({"v.m3u8": media_playlist(3, extra)})
    with pytest.raises(HLSUnsupported):
        download(work, url=f"{BASE}/v.m3u8")


def test_live_playlists_are_unsupported(work, cdn):
    cdn({"v.m3u8": media_playlist(3).replace("#EXT-X-ENDLIST\n", "")})
    with pytest.raises(HLSUnsupported):
        download(work, url=f"{BASE}/v.m3u8")


def test_discontinuities_are_kept_in_order(work, cdn):
    playlist = media_playlist(4).replace(
        "#EXTINF:4.000,\nseg2", "#EXT-X-DISCONTINUITY\n#EXTINF:4.000,\nseg2"
    )
    cdn({"v.m3u8": playlist})
    (video,), _ = download(work, url=f"{BASE}/v.m3u8")
    assert video.read_bytes() == b"0123"


def test_aes_128_segments_are_decrypted(work, cdn, monkeypatch):
    from aniworld.models.common import hls

    decrypted = []

    def decrypt(data, key, iv):
        decrypted.append((data, key, iv[-1]))
        return b"plain" + data

    monkeypatch.setattr(hls, "_decrypt_segment", decrypt)
    key_line = '#EXT-X-KEY:METHOD=AES-128,URI="key.bin"\n'
    cdn({"v.m3u8": media_playlist(2, key_line)}, files={"key.bin": b"k" * 16})
    (video,), _ = download(work, url=f"{BASE}/v.m3u8")
    assert video.read_bytes() == b"plain0plain1"
    assert sorted(decrypted) == [(b"0", b"k" * 16, 0), (b"1", b"k" * 16, 1)]


def test_force_cancel_stops_the_download(work, cdn, monkeypatch):
    from aniworld.playwright import captcha
    from aniworld.web import db

    cancelled = threading.Event()
    fake = cdn(tokenized(200))
    plain_get = fake.get

    def slow_get(url, **kwargs):
        if "seg10." in url:
            cancelled.set()
        if cancelled.is_set() and "seg" in url:
            time.sleep(0.05)
        return plain_get(url, **kwargs)

    fake.get = slow_get
    monkeypatch.setattr(parallel_hls, "CANCEL_POLL_SECONDS", 0.01)
    monkeypatch.setattr(captcha._local, "queue_id", 7, raising=False)
    monkeypatch.setattr(
        db, "is_queue_force_cancelled", lambda qid: qid == 7 and cancelled.is_set()
    )
    with pytest.raises(common.DownloadCancelled):
        download(work)
    assert len(fake.segment_requests()) < 40
    assert list(work.iterdir()) == []
    assert common.get_ffmpeg_progress()["active"] is False


# ---------------------------------------------------------------------------
# Wiring into the episode download
# ---------------------------------------------------------------------------


class Episode:
    def __init__(self, urls):
        self.urls = list(urls)

    @property
    def stream_url(self):
        return self.urls.pop(0)


def mux_locally(node):
    """Stand in for FFmpeg: concatenate the local inputs into the output."""
    args = ffmpeg.get_args(node)
    inputs = [Path(args[i + 1]).read_bytes() for i, a in enumerate(args) if a == "-i"]
    Path(args[-1]).write_bytes(b"".join(inputs))
    return inputs


class Log:
    def __init__(self):
        self.lines = []

    def __getattr__(self, level):
        return lambda message, *args: self.lines.append((level, message))

    def done(self):
        return [m for level, m in self.lines if m.startswith("HLS done:")]

    def parallel_done(self):
        prefix = "[HLS] parallel download done:"
        return [m for level, m in self.lines if m.startswith(prefix)]


PARALLEL_DONE_LINE = re.compile(
    r"\[HLS\] parallel download done: "
    r"threads=(?P<threads>\d+) segments=(?P<segments>\d+) bytes=(?P<bytes>\d+) "
    r"seconds=(?P<seconds>\d+\.\d) mb_s=(?P<mb_s>\d+\.\d\d) "
    r"resolves=(?P<resolves>\d+) segment_retries=(?P<retries>\d+)$"
)

DONE_LINE = re.compile(
    r"HLS done: provider=(?P<provider>\S+) mode=(?P<mode>parallel|ffmpeg|manual) "
    r"threads=(?P<threads>\d+) segments=(?P<segments>\d+) bytes=(?P<bytes>\d+) "
    r"seconds=(?P<seconds>\d+\.\d) mb_s=(?P<mb_s>\d+\.\d\d) "
    r"resolves=(?P<resolves>\d+) segment_retries=(?P<retries>\d+) "
    r"fallback=(?P<fallback>none|unsupported|error|paused)"
    r"(?: join_s=(?P<join_s>\d+\.\d))?$"
)


@pytest.fixture
def wiring(monkeypatch, tmp_path):
    log = Log()
    old_path = []
    muxed = []

    def full_stream(stream_url, temp_full, input_kwargs, *args):
        old_path.append(stream_url)
        temp_full.write_bytes(b"x" * 1000)
        return "ffmpeg"

    def mux(node, label="", local=False):
        muxed.append(mux_locally(node))

    monkeypatch.setattr(common, "logger", log)
    monkeypatch.setattr(common, "_download_full_stream", full_stream)
    monkeypatch.setattr(common, "_run_ffmpeg_with_progress", mux)
    monkeypatch.setattr(parallel_hls, "provider_pause", parallel_hls.ProviderPause())
    monkeypatch.setenv("ANIWORLD_PARALLEL_HLS", "1")

    def fetch(provider, episode, url=f"{BASE}/master.m3u8?t=1"):
        common._fetch_full_stream(
            episode,
            provider,
            url,
            tmp_path / "ep.temp_full.mkv",
            {},
            {"Referer": "https://voe.sx/"},
            {},
            "copy",
            "ep",
            "deu",
        )
        return tmp_path / "ep.temp_full.mkv"

    return SimpleNamespace(log=log, old_path=old_path, muxed=muxed, fetch=fetch)


def test_parallel_download_is_muxed_and_logged(wiring, cdn):
    cdn(tokenized(12))
    output = wiring.fetch("VOE", Episode([]))

    assert output.read_bytes() == b"".join(str(i).encode() for i in range(12))
    assert wiring.old_path == []
    [line] = wiring.log.done()
    fields = DONE_LINE.match(line).groupdict()
    assert fields["provider"] == "VOE"
    assert fields["mode"] == "parallel"
    assert (fields["threads"], fields["segments"]) == ("4", "12")
    assert fields["bytes"] == str(len(output.read_bytes()))
    assert fields["fallback"] == "none"
    [pr_line] = wiring.log.parallel_done()
    pr_fields = PARALLEL_DONE_LINE.match(pr_line).groupdict()
    assert (pr_fields["threads"], pr_fields["segments"]) == ("4", "12")
    assert list(output.parent.glob("*.hls*")) == []


def test_the_done_line_times_the_download_without_the_join(wiring, cdn, monkeypatch):
    clock = [0.0]
    monkeypatch.setattr(
        common, "time", SimpleNamespace(monotonic=lambda: clock[0], sleep=time.sleep)
    )

    def slow_join(node, label="", local=False):
        mux_locally(node)
        clock[0] += 100.0

    monkeypatch.setattr(common, "_run_ffmpeg_with_progress", slow_join)
    cdn(tokenized(12))
    wiring.fetch("VOE", Episode([]))

    [line] = wiring.log.done()
    fields = DONE_LINE.match(line).groupdict()
    assert (fields["seconds"], fields["join_s"]) == ("0.0", "100.0")


def test_failed_parallel_download_retries_once_with_ffmpeg(wiring, cdn):
    cdn(tokenized(8), broken={"seg4.ts": 99})
    wiring.fetch("Filemoon", Episode([f"{BASE}/master.m3u8?t=fresh"]))

    assert wiring.old_path == [f"{BASE}/master.m3u8?t=fresh"]
    [line] = wiring.log.done()
    fields = DONE_LINE.match(line).groupdict()
    assert (fields["mode"], fields["fallback"]) == ("ffmpeg", "error")
    assert fields["bytes"] == "1000"
    assert any(level == "warning" for level, _ in wiring.log.lines)


def test_size_marks_of_a_failed_parallel_try_are_dropped(wiring, cdn):
    cdn(tokenized(20), broken={"seg15.ts": 99})
    with common._ffmpeg_progress_lock:
        common._ffmpeg_progress.take_size_marks()
    wiring.fetch("VOE", Episode([f"{BASE}/master.m3u8?t=fresh"]))

    assert wiring.old_path
    with common._ffmpeg_progress_lock:
        assert common._ffmpeg_progress.take_size_marks() == {}


def test_repeated_failures_pause_the_parallel_path_for_that_provider(
    wiring, cdn, monkeypatch
):
    cdn(tokenized(8), broken={"seg4.ts": 99})
    for _ in range(parallel_hls.FAILURES_BEFORE_PAUSE):
        wiring.fetch("Filemoon", Episode([f"{BASE}/master.m3u8?t=fresh"]))

    parallel_calls = []
    monkeypatch.setattr(
        parallel_hls, "download_parallel_hls", lambda *a, **k: parallel_calls.append(a)
    )
    wiring.fetch("Filemoon", Episode([]))

    paused = DONE_LINE.match(wiring.log.done()[-1]).groupdict()
    assert (paused["mode"], paused["fallback"]) == ("ffmpeg", "paused")
    assert parallel_calls == []
    assert parallel_hls.provider_pause.is_paused("Filemoon")
    assert not parallel_hls.provider_pause.is_paused("VOE")


def test_the_pause_ends_and_a_success_resets_the_count(monkeypatch):
    clock = [1000.0]
    monkeypatch.setattr(parallel_hls.time, "monotonic", lambda: clock[0])
    pause = parallel_hls.ProviderPause()

    pause.record_failure("VOE")
    pause.record_success("VOE")
    for _ in range(parallel_hls.FAILURES_BEFORE_PAUSE - 1):
        assert pause.record_failure("VOE") is False
    assert not pause.is_paused("VOE")
    assert pause.record_failure("VOE") is True
    assert pause.is_paused("VOE")

    clock[0] += parallel_hls.PAUSE_SECONDS + 1
    assert not pause.is_paused("VOE")


def test_unsupported_playlist_goes_to_ffmpeg_unchanged(wiring, cdn):
    cdn({"v.m3u8": media_playlist(3, "#EXT-X-BYTERANGE:10@0\n")})
    wiring.fetch("Vidmoly", Episode([]), url=f"{BASE}/v.m3u8")

    assert wiring.old_path == [f"{BASE}/v.m3u8"]
    fields = DONE_LINE.match(wiring.log.done()[0]).groupdict()
    assert (fields["mode"], fields["fallback"]) == ("ffmpeg", "unsupported")


def test_cancel_does_not_fall_back(wiring, cdn, monkeypatch):
    def cancelled(*args, **kwargs):
        raise common.DownloadCancelled("Download cancelled")

    monkeypatch.setattr(parallel_hls, "download_parallel_hls", cancelled)
    with pytest.raises(common.DownloadCancelled):
        wiring.fetch("VOE", Episode([]))
    assert wiring.old_path == []


@pytest.mark.parametrize(
    "setting,provider", [("0", "VOE"), (None, "VOE"), ("1", "Doodstream")]
)
def test_old_path_is_unchanged_when_not_wanted(wiring, monkeypatch, setting, provider):
    if setting is None:
        monkeypatch.delenv("ANIWORLD_PARALLEL_HLS")
    else:
        monkeypatch.setenv("ANIWORLD_PARALLEL_HLS", setting)
    parallel_calls = []
    monkeypatch.setattr(
        parallel_hls, "download_parallel_hls", lambda *a, **k: parallel_calls.append(a)
    )
    wiring.fetch(provider, Episode([]))

    assert parallel_calls == []
    assert wiring.old_path == [f"{BASE}/master.m3u8?t=1"]
    fields = DONE_LINE.match(wiring.log.done()[0]).groupdict()
    assert (fields["mode"], fields["threads"], fields["fallback"]) == (
        "ffmpeg",
        "1",
        "none",
    )


def test_progressive_streams_are_not_logged_as_hls(wiring):
    wiring.fetch("VOE", Episode([]), url="https://cdn.example/video.mp4")
    assert wiring.old_path == ["https://cdn.example/video.mp4"]
    assert wiring.log.done() == []


def test_episode_download_uses_the_parallel_path(work, monkeypatch, cdn):
    from aniworld.models import AniworldEpisode

    cdn(tokenized(6))
    log = Log()
    monkeypatch.setattr(common, "logger", log)
    monkeypatch.setattr(common, "platform", SimpleNamespace(system=lambda: "Linux"))
    monkeypatch.setattr(
        common, "_run_ffmpeg_with_progress", lambda node, **kwargs: mux_locally(node)
    )
    monkeypatch.setenv("ANIWORLD_PARALLEL_HLS", "1")
    monkeypatch.setenv("ANIWORLD_NAMING_TEMPLATE", "{title} S{season}E{episode}.mkv")
    episode = AniworldEpisode(
        "https://aniworld.to/anime/stream/example/staffel-1/episode-1",
        series=SimpleNamespace(
            title_cleaned="Example", release_year="2024", imdb="tt1"
        ),
        season=SimpleNamespace(season_number=1),
        episode_number=1,
        title_en="Title",
        selected_path=work,
        selected_language="German Dub",
    )
    monkeypatch.setattr(type(episode), "provider_attempt_order", lambda self: ("VOE",))
    monkeypatch.setattr(type(episode), "stream_url", f"{BASE}/master.m3u8?t=1")

    episode.download()

    assert episode._episode_path.read_bytes() == b"012345"
    assert DONE_LINE.match(log.done()[0])["mode"] == "parallel"
    assert sorted(p.name for p in episode._episode_path.parent.iterdir()) == [
        episode._episode_path.name
    ]


def test_ffmpeg_fallback_keeps_the_segment_retries_and_gap_check(
    work, monkeypatch, cdn
):
    from aniworld.models import AniworldEpisode

    cdn(tokenized(6), broken={"seg2.ts": 99})
    runs = []

    def run(node, label="", verify_complete=False, local=False):
        args = ffmpeg.get_args(node)
        runs.append((args, verify_complete))
        if args[args.index("-i") + 1].startswith("http"):
            Path(args[-1]).write_bytes(b"from ffmpeg")
        else:
            mux_locally(node)

    def no_manual_fetch(*args, **kwargs):
        raise common._HLSManualUnsupported("plain segments")

    monkeypatch.setattr(common, "logger", Log())
    monkeypatch.setattr(common, "platform", SimpleNamespace(system=lambda: "Linux"))
    monkeypatch.setattr(common, "_run_ffmpeg_with_progress", run)
    monkeypatch.setattr(common, "_download_hls_manual", no_manual_fetch)
    monkeypatch.setattr(parallel_hls, "provider_pause", parallel_hls.ProviderPause())
    monkeypatch.setenv("ANIWORLD_PARALLEL_HLS", "1")
    monkeypatch.setenv("ANIWORLD_NAMING_TEMPLATE", "{title} S{season}E{episode}.mkv")
    episode = AniworldEpisode(
        "https://aniworld.to/anime/stream/example/staffel-1/episode-1",
        series=SimpleNamespace(
            title_cleaned="Example", release_year="2024", imdb="tt1"
        ),
        season=SimpleNamespace(season_number=1),
        episode_number=1,
        title_en="Title",
        selected_path=work,
        selected_language="German Dub",
    )
    monkeypatch.setattr(type(episode), "provider_attempt_order", lambda self: ("VOE",))
    monkeypatch.setattr(type(episode), "stream_url", f"{BASE}/master.m3u8?t=1")

    episode.download()

    assert episode._episode_path.read_bytes() == b"from ffmpeg"
    [(args, verify_complete)] = [run for run in runs if "-seg_max_retry" in run[0]]
    assert args[args.index("-seg_max_retry") + 1] == "3"
    assert "-rw_timeout" in args
    assert verify_complete


def test_two_queue_items_keep_their_own_progress_and_cancel(work, cdn, monkeypatch):
    """Two parallel HLS downloads side by side, as parallel queue items run them."""
    from aniworld.playwright import captcha
    from aniworld.web import db

    fake = cdn(tokenized(20))
    plain_get = fake.get
    release = threading.Event()
    cancel_first = threading.Event()

    def held_get(url, **kwargs):
        # Both downloads stop at segment 5 until the test has looked at them
        if "seg5." in url:
            release.wait(5)
        return plain_get(url, **kwargs)

    fake.get = held_get
    monkeypatch.setattr(parallel_hls, "CANCEL_POLL_SECONDS", 0.01)
    monkeypatch.setattr(
        db, "is_queue_force_cancelled", lambda qid: qid == 1 and cancel_first.is_set()
    )
    results = {}

    def run_item(queue_id):
        folder = work / str(queue_id)
        folder.mkdir()
        captcha._local.queue_id = queue_id
        try:
            with common.progress_for_queue_item(queue_id):
                results[queue_id] = download(
                    folder, url=f"{BASE}/master.m3u8?t={queue_id}"
                )
        except Exception as exc:
            results[queue_id] = exc
        finally:
            captcha._local.queue_id = None

    threads = [threading.Thread(target=run_item, args=(qid,)) for qid in (1, 2)]
    for thread in threads:
        thread.start()
    try:
        deadline = time.monotonic() + 5
        while time.monotonic() < deadline:
            progress = common.get_ffmpeg_progress_by_queue_item()
            if all(progress.get(qid, {}).get("percent") == 25.0 for qid in (1, 2)):
                break
            time.sleep(0.01)
        assert set(progress) == {1, 2}
        assert all(progress[qid]["active"] for qid in (1, 2))
        assert all(progress[qid]["time"] == "5/20 segments" for qid in (1, 2))
        # Item 1 sees the cancel while it still waits for segment 5
        cancel_first.set()
        threads[0].join(5)
    finally:
        release.set()
        for thread in threads:
            thread.join(10)

    assert isinstance(results[1], common.DownloadCancelled)
    paths, stats = results[2]
    assert paths[0].read_bytes() == b"".join(str(i).encode() for i in range(20))
    assert stats.segments == 20
    assert common.get_ffmpeg_progress_by_queue_item() == {}


# ---------------------------------------------------------------------------
# Pause and rate limit
# ---------------------------------------------------------------------------
def test_a_paused_download_holds_its_segments_and_finishes_after_resume(work, cdn):
    fake = cdn(tokenized(20))
    download_control.download_pause.pause()
    result = {}
    thread = threading.Thread(
        target=lambda: result.update(out=download(work)), daemon=True
    )
    thread.start()
    time.sleep(0.3)
    assert fake.segment_requests() == []
    assert thread.is_alive()

    download_control.download_pause.resume()
    thread.join(10)
    (video,), stats = result["out"]
    assert video.read_bytes() == b"".join(str(i).encode() for i in range(20))
    assert stats.segments == 20


class CountingLimiter:
    def __init__(self):
        self.consumed = 0
        self.lock = threading.Lock()

    def active(self):
        return True

    def consume(self, nbytes, on_tick=None):
        with self.lock:
            self.consumed += nbytes


def test_every_segment_is_drawn_from_the_shared_rate_limit(work, cdn, monkeypatch):
    limiter = CountingLimiter()
    monkeypatch.setattr(download_control, "rate_limiter", limiter)
    fake = cdn(tokenized(12))
    streamed = []
    real_get = fake.get

    def get(url, headers=None, timeout=None, stream=False):
        if ".ts" in url:
            streamed.append(stream)
        return real_get(url, headers, timeout)

    fake.get = get
    (video,), _ = download(work)
    assert limiter.consumed == video.stat().st_size
    assert streamed == [True] * 12
