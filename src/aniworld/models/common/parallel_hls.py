"""Parallel, resumable HLS download for hosters that throttle per connection.

VOE, Filemoon and Vidmoly cap each connection at a few MB/s, so a single
sequential FFmpeg reader stays far below the available bandwidth. With
ANIWORLD_PARALLEL_HLS=1 their segments are fetched over several connections,
every segment has to arrive, and a stream whose token expires mid-download is
re-resolved once and continued instead of restarted.

Playlists this module cannot reproduce exactly raise `HLSUnsupported`, so the
caller can hand the stream to FFmpeg instead.
"""

import os
import threading
import time
from collections import deque
from concurrent.futures import ThreadPoolExecutor
from concurrent.futures import TimeoutError as FutureTimeout
from dataclasses import dataclass, field
from pathlib import Path

import niquests

from . import download_size, hls
from .download_control import download_pause, limited_request, read_body
from .hls import HLSUnsupported

PARALLEL_HLS_PROVIDERS = frozenset({"VOE", "Filemoon", "Vidmoly"})
RETRY_DELAYS = (1, 2, 4)
SEGMENT_ATTEMPTS = len(RETRY_DELAYS) + 1
EXPIRED_STATUSES = (403, 410)
MAX_RESOLVES = 1
CANCEL_POLL_SECONDS = 1.0
DURATION_TOLERANCE = 0.001
FAILURES_BEFORE_PAUSE = 3
PAUSE_SECONDS = 30 * 60


def parallel_hls_enabled():
    return os.getenv("ANIWORLD_PARALLEL_HLS", "0") == "1"


class ProviderPause:
    """Stop trying the parallel path for a provider after repeated failures.

    Every failed parallel attempt still falls back to FFmpeg, but when a
    provider changes something the parallel path would fail first on every
    episode. After a few failures in a row the provider goes straight to FFmpeg
    for a while, then the parallel path gets another chance.
    """

    def __init__(self):
        self._lock = threading.Lock()
        self._failures = {}
        self._paused_until = {}

    def is_paused(self, provider):
        with self._lock:
            return time.monotonic() < self._paused_until.get(provider, 0.0)

    def record_success(self, provider):
        with self._lock:
            self._failures[provider] = 0

    def record_failure(self, provider):
        """Count a failure; return True when this one starts a pause."""
        with self._lock:
            failures = self._failures.get(provider, 0) + 1
            if failures < FAILURES_BEFORE_PAUSE:
                self._failures[provider] = failures
                return False
            self._failures[provider] = 0
            self._paused_until[provider] = time.monotonic() + PAUSE_SECONDS
            return True


provider_pause = ProviderPause()


def wants_parallel_hls(provider_name, stream_url):
    is_playlist = ".m3u8" in (stream_url or "").split("?", 1)[0].lower()
    return (
        is_playlist
        and provider_name in PARALLEL_HLS_PROVIDERS
        and parallel_hls_enabled()
    )


class SegmentFailed(RuntimeError):
    """A segment did not arrive after every retry."""


class StreamExpired(RuntimeError):
    """Segments are refused and re-resolving the stream did not help."""


class _SegmentRefused(Exception):
    def __init__(self, status):
        super().__init__(f"HTTP {status}")


class _RefusedFrom(Exception):
    def __init__(self, index):
        super().__init__(index)
        self.index = index


class _Stopped(Exception):
    """The round this fetch belonged to was already abandoned."""


@dataclass
class DownloadStats:
    threads: int
    segments: int = 0
    bytes: int = 0
    resolves: int = 0
    segment_retries: int = 0
    join_seconds: float = 0.0
    _lock: threading.Lock = field(default_factory=threading.Lock, repr=False)

    def count_retry(self):
        with self._lock:
            self.segment_retries += 1


@dataclass
class _Track:
    kind: str
    segments: list
    durations: list
    init_uri: str | None


def _segment_durations(text):
    durations = []
    for line in text.splitlines():
        line = line.strip()
        if line.startswith("#EXTINF:"):
            value = line[len("#EXTINF:") :].split(",", 1)[0]
            try:
                durations.append(float(value))
            except ValueError:
                durations.append(-1.0)
    return durations


def _parse_track(kind, text, url):
    if "#EXT-X-STREAM-INF" in text:
        raise HLSUnsupported("variant playlist is another master playlist")
    if text.count("#EXT-X-MAP") > 1:
        raise HLSUnsupported("several init segments")
    segments, init_uri = hls._parse_media_playlist(text, url)
    durations = _segment_durations(text)
    if len(durations) != len(segments):
        raise HLSUnsupported("segment durations do not match the segments")
    return _Track(kind, segments, durations, init_uri)


def _same_layout(old_tracks, new_tracks):
    if [t.kind for t in old_tracks] != [t.kind for t in new_tracks]:
        return False
    for old, new in zip(old_tracks, new_tracks):
        if len(old.segments) != len(new.segments):
            return False
        if bool(old.init_uri) != bool(new.init_uri):
            return False
        if any(
            abs(a - b) > DURATION_TOLERANCE
            for a, b in zip(old.durations, new.durations)
        ):
            return False
    return True


def _short(url):
    return url.split("?", 1)[0]


class _ParallelDownload:
    def __init__(self, headers, audio_code, label, resolve_stream_url):
        from . import common

        self._common = common
        self.headers = hls._default_headers(headers)
        self.audio_code = audio_code
        self.label = label
        self.resolve_stream_url = resolve_stream_url
        self.concurrency = hls.get_concurrency()
        self.stats = DownloadStats(threads=self.concurrency)
        self.tracks = []
        self._queue_id = common._download_queue_id()
        self._last_cancel_check = 0.0
        self._local = threading.local()
        self._sessions = []
        self._sessions_lock = threading.Lock()
        self._keys = {}
        self._keys_lock = threading.Lock()

    # -- HTTP -------------------------------------------------------------

    def _session(self):
        session = getattr(self._local, "session", None)
        if session is None:
            session = _new_session()
            self._local.session = session
            with self._sessions_lock:
                self._sessions.append(session)
        return session

    def _close_sessions(self):
        with self._sessions_lock:
            sessions, self._sessions = self._sessions, []
        for session in sessions:
            try:
                session.close()
            except Exception:
                pass

    def _fetch_text(self, url):
        response = self._session().get(
            url, headers=self.headers, timeout=hls.SEGMENT_TIMEOUT
        )
        response.raise_for_status()
        return response.text

    def _fetch_bytes(self, url, stop):
        def raise_if_stopped():
            if stop.is_set():
                raise _Stopped()

        last_error = None
        for attempt in range(SEGMENT_ATTEMPTS):
            if attempt:
                self.stats.count_retry()
                if stop.wait(RETRY_DELAYS[attempt - 1]):
                    raise _Stopped()
            raise_if_stopped()
            download_pause.wait_while_paused(raise_if_stopped)
            try:
                response = self._session().get(
                    url,
                    headers=self.headers,
                    timeout=hls.SEGMENT_TIMEOUT,
                    **limited_request(),
                )
            except Exception as err:
                last_error = err
                continue
            if response.status_code in EXPIRED_STATUSES:
                raise _SegmentRefused(response.status_code)
            if response.status_code >= 400:
                last_error = f"HTTP {response.status_code}"
                continue
            try:
                content = read_body(response, raise_if_stopped)
            except _Stopped:
                raise
            except Exception as err:
                last_error = err
                continue
            if content:
                return content
            last_error = "empty response body"
        raise SegmentFailed(
            f"{_short(url)} failed after {SEGMENT_ATTEMPTS} attempts: {last_error}"
        )

    def _key_bytes(self, uri, stop):
        with self._keys_lock:
            if uri in self._keys:
                return self._keys[uri]
        data = self._fetch_bytes(uri, stop)
        if len(data) != 16:
            raise HLSUnsupported(f"AES key has {len(data)} bytes, expected 16")
        with self._keys_lock:
            self._keys[uri] = data
        return data

    def _fetch_segment(self, segment, stop):
        uri, key, sequence = segment
        data = self._fetch_bytes(uri, stop)
        if key is None:
            return data
        return hls._decrypt_segment(
            data, self._key_bytes(key.uri, stop), hls._resolve_iv(key, sequence)
        )

    # -- Playlists --------------------------------------------------------

    def _load_tracks(self, stream_url):
        text = self._fetch_text(stream_url)
        if not text.lstrip().startswith("#EXTM3U"):
            raise HLSUnsupported("response is not an m3u8 playlist")
        if "#EXT-X-STREAM-INF" not in text:
            return [_parse_track("video", text, stream_url)]

        variants, renditions = hls._parse_master_playlist(text, stream_url)
        if not variants:
            raise HLSUnsupported("master playlist has no variants")
        variant = hls._best_variant(variants)
        tracks = [_parse_track("video", self._fetch_text(variant.uri), variant.uri)]
        rendition = hls._select_audio_rendition(
            renditions, variant.audio_group, self.audio_code
        )
        if rendition is not None:
            tracks.append(
                _parse_track("audio", self._fetch_text(rendition.uri), rendition.uri)
            )
        return tracks

    def _resume_with_fresh_stream(self):
        if self.resolve_stream_url is None:
            raise StreamExpired("segments are refused (403/410)")
        if self.stats.resolves >= MAX_RESOLVES:
            raise StreamExpired(
                "segments are still refused (403/410) after re-resolving"
            )
        self.stats.resolves += 1
        self._common.logger.info("[HLS] segments refused, re-resolving the stream")
        try:
            fresh = self._load_tracks(self.resolve_stream_url())
        except HLSUnsupported as exc:
            raise StreamExpired(f"re-resolved stream is unusable: {exc}") from exc
        if not _same_layout(self.tracks, fresh):
            raise StreamExpired("re-resolved stream has a different segment layout")
        self.tracks = fresh

    # -- Download ---------------------------------------------------------

    def _raise_if_cancelled(self):
        if self._queue_id is None:
            return
        now = time.monotonic()
        if now - self._last_cancel_check < CANCEL_POLL_SECONDS:
            return
        self._last_cancel_check = now
        if self._common._force_cancel_requested(self._queue_id):
            raise self._common.DownloadCancelled("Download cancelled")

    def _wait_for(self, future, index):
        while True:
            self._raise_if_cancelled()
            try:
                return future.result(timeout=CANCEL_POLL_SECONDS)
            except FutureTimeout:
                continue
            except _SegmentRefused as exc:
                raise _RefusedFrom(index) from exc

    def _fetch_in_order(self, position, start, out, tracker):
        """Fetch the track's segments from `start` on and write them in order."""
        segments = self.tracks[position].segments
        stop = threading.Event()
        pool = ThreadPoolExecutor(max_workers=self.concurrency)
        pending = deque()
        next_submit = start
        written = start
        try:
            while written < len(segments):
                while (
                    next_submit < len(segments) and len(pending) < self.concurrency * 2
                ):
                    pending.append(
                        pool.submit(self._fetch_segment, segments[next_submit], stop)
                    )
                    next_submit += 1
                data = self._wait_for(pending[0], written)
                pending.popleft()
                out.write(data)
                tracker.advance(len(data))
                self.stats.segments += 1
                self.stats.bytes += len(data)
                written += 1
        finally:
            stop.set()
            pool.shutdown(wait=False, cancel_futures=True)

    def _download_track(self, position, temp_prefix):
        track = self.tracks[position]
        suffix = ".hls_video" if track.kind == "video" else ".hls_audio"
        extension = ".mp4" if track.init_uri else ".ts"
        path = temp_prefix.with_suffix(f"{suffix}{extension}")
        label = self.label if track.kind == "video" else f"{self.label} (audio)"
        spans = hls.track_spans(len(self.tracks) > 1)
        tracker = hls._ProgressTracker(len(track.segments), label, spans[position])
        if track.kind == "video" and download_size.download_size_enabled():
            hls.sample_segment_size(
                [segment[0] for segment in track.segments],
                lambda uri: hls.segment_size(self._session(), uri, self.headers),
                tracker,
            )

        with open(path, "wb") as out:
            if track.init_uri:
                init = self._fetch_init(track.init_uri)
                out.write(init)
                self.stats.bytes += len(init)
            next_index = 0
            while next_index < len(track.segments):
                try:
                    self._fetch_in_order(position, next_index, out, tracker)
                    next_index = len(track.segments)
                except _RefusedFrom as refused:
                    next_index = refused.index
                    self._resume_with_fresh_stream()
        return path

    def _fetch_init(self, uri):
        try:
            return self._fetch_bytes(uri, threading.Event())
        except _SegmentRefused as exc:
            raise StreamExpired(f"init segment refused ({exc})") from exc

    def run(self, stream_url, temp_prefix):
        temp_prefix.parent.mkdir(parents=True, exist_ok=True)
        hls._publish_progress(percent=0.0, time="", speed="", bandwidth="", active=True)
        try:
            self._raise_if_cancelled()
            self.tracks = self._load_tracks(stream_url)
            return [
                self._download_track(position, temp_prefix)
                for position in range(len(self.tracks))
            ]
        except BaseException:
            hls.cleanup_temp_files(temp_prefix)
            raise
        finally:
            self._close_sessions()
            hls._publish_progress(
                percent=0.0, time="", speed="", bandwidth="", active=False
            )


def _new_session():
    return niquests.Session()


def download_parallel_hls(
    stream_url, temp_prefix, headers, audio_code, label="", resolve_stream_url=None
):
    """Download an HLS stream into local files ready for an FFmpeg remux.

    Returns `(paths, stats)` where paths is `[video]` or `[video, audio]`.
    `resolve_stream_url` is called once when segments start returning 403/410.
    """
    download = _ParallelDownload(headers, audio_code, label, resolve_stream_url)
    paths = download.run(stream_url, Path(temp_prefix).expanduser())
    return paths, download.stats
