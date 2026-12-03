"""Pausing every download at once and capping their combined rate.

Both are shared by all running downloads in the process: the parallel and the
plain HLS segment fetchers, the manual HLS fetcher, direct HTTP downloads and
the FFmpeg runs, which are held with SIGSTOP/SIGCONT where the OS has them.

The pause lives in memory only, so a restart always comes back downloading.
The rate limit is read from the environment on every use, which is what lets
the settings page change it while downloads run.
"""

import math
import os
import signal
import threading
import time

try:
    from ...config import logger
except ImportError:
    from aniworld.config import logger

MEBIBYTE = 1024 * 1024
TICK_SECONDS = 1.0
BURST_SECONDS = 1.0
CHUNK_BYTES = 64 * 1024


def download_controls_enabled():
    return os.getenv("ANIWORLD_DOWNLOAD_CONTROLS", "0") == "1"


def parse_rate(raw):
    """MB/s as typed into the settings; empty or 0 means unlimited."""
    text = str(raw if raw is not None else "").strip().replace(",", ".")
    if not text:
        return 0.0
    rate = float(text)
    if rate < 0 or not math.isfinite(rate):
        raise ValueError(f"invalid download rate: {raw}")
    return rate


def max_download_rate():
    """The configured cap in MB/s, 0.0 when there is none or controls are off."""
    if not download_controls_enabled():
        return 0.0
    try:
        return parse_rate(os.getenv("ANIWORLD_MAX_DOWNLOAD_RATE", ""))
    except ValueError:
        return 0.0


def format_rate(rate):
    return f"{rate:.1f} MB/s" if rate else "unlimited"


def _minutes(seconds):
    return f"{seconds / 60:.1f} min"


class DownloadPause:
    def __init__(self, clock=time.monotonic):
        self._clock = clock
        self._changed = threading.Condition()
        self._paused_at = None
        self._resume_at = None

    def pause(self, minutes=None):
        with self._changed:
            if self._paused_at is None:
                self._paused_at = self._clock()
            self._resume_at = self._clock() + minutes * 60 if minutes else None
        if minutes:
            logger.info(f"Downloads paused (auto resume in {minutes:g} min)")
        else:
            logger.info("Downloads paused (until resumed)")

    def resume(self, reason=""):
        with self._changed:
            if self._paused_at is None:
                return False
            paused_for = self._clock() - self._paused_at
            self._paused_at = self._resume_at = None
            self._changed.notify_all()
        logger.info(f"Downloads resumed{reason} after {_minutes(paused_for)}")
        return True

    def is_paused(self):
        with self._changed:
            if self._paused_at is None:
                return False
            due = self._resume_at is not None and self._clock() >= self._resume_at
        if due:
            self.resume(" automatically")
            return False
        return True

    def state(self):
        paused = self.is_paused()
        with self._changed:
            now = self._clock()
            paused_at, resume_at = self._paused_at, self._resume_at
        if not paused or paused_at is None:
            return {"paused": False, "paused_seconds": 0, "resume_in_seconds": None}
        resume_in = None if resume_at is None else max(0, round(resume_at - now))
        return {
            "paused": True,
            "paused_seconds": round(now - paused_at),
            "resume_in_seconds": resume_in,
        }

    def wait_while_paused(self, on_tick=None):
        """Block until downloads are resumed. `on_tick` may raise to give up."""
        while self.is_paused():
            if on_tick is not None:
                on_tick()
            with self._changed:
                if self._paused_at is not None:
                    self._changed.wait(TICK_SECONDS)


class RateLimiter:
    """A token bucket every download draws from, so the cap holds in total."""

    def __init__(self, rate_source=max_download_rate, clock=None, sleep=None):
        self._rate_source = rate_source
        self._clock = clock or time.monotonic
        self._sleep = sleep or time.sleep
        self._lock = threading.Lock()
        self._tokens = 0.0
        self._updated = None

    def bytes_per_second(self):
        return self._rate_source() * MEBIBYTE

    def active(self):
        return self.bytes_per_second() > 0

    def reserve(self, nbytes):
        """Take `nbytes` from the bucket; returns the seconds to wait for them."""
        rate = self.bytes_per_second()
        with self._lock:
            if rate <= 0:
                self._updated = None
                return 0.0
            now = self._clock()
            burst = rate * BURST_SECONDS
            if self._updated is None:
                self._tokens = burst
            else:
                self._tokens = min(burst, self._tokens + (now - self._updated) * rate)
            self._updated = now
            self._tokens -= nbytes
            return max(0.0, -self._tokens / rate)

    def consume(self, nbytes, on_tick=None):
        deadline = self._clock() + self.reserve(nbytes)
        while self.active():
            left = deadline - self._clock()
            if left <= 0:
                return
            self._sleep(min(left, TICK_SECONDS))
            if on_tick is not None:
                on_tick()


download_pause = DownloadPause()
rate_limiter = RateLimiter()


def limited_request():
    """Extra GET arguments: a capped body has to be streamed to be paced."""
    return {"stream": True} if rate_limiter.active() else {}


def read_body(response, on_tick=None):
    """The response body, read no faster than the rate limit allows."""
    if not rate_limiter.active():
        return response.content
    iter_content = getattr(response, "iter_content", None)
    if iter_content is None:
        content = response.content
        rate_limiter.consume(len(content), on_tick)
        return content
    chunks = []
    for chunk in iter_content(CHUNK_BYTES):
        rate_limiter.consume(len(chunk), on_tick)
        chunks.append(chunk)
    return b"".join(chunks)


def suspend_process(process):
    """SIGSTOP the process; False where the OS cannot (Windows)."""
    if not hasattr(signal, "SIGSTOP"):
        return False
    try:
        os.kill(process.pid, signal.SIGSTOP)
    except (OSError, AttributeError):
        return False
    return True


def resume_process(process):
    try:
        os.kill(process.pid, signal.SIGCONT)
    except (OSError, AttributeError):
        pass


class ProcessHold:
    """Keeps a streaming FFmpeg stopped while paused or ahead of the rate limit.

    FFmpeg has no input rate limit for HTTP, so the bytes it reports are drawn
    from the shared bucket and the process sleeps off whatever it overdrew.
    """

    def __init__(self, process, clock=time.monotonic):
        self._process = process
        self._clock = clock
        self._counted_bytes = 0
        self._throttled_until = 0.0
        self.suspended = False

    def update(self, total_bytes=None):
        """Suspend or resume as needed; returns True when it just resumed."""
        now = self._clock()
        if total_bytes is not None and total_bytes > self._counted_bytes:
            wait = rate_limiter.reserve(total_bytes - self._counted_bytes)
            self._counted_bytes = total_bytes
            if wait > 0:
                self._throttled_until = max(self._throttled_until, now + wait)
        if not rate_limiter.active():
            self._throttled_until = 0.0
        hold = download_pause.is_paused() or now < self._throttled_until
        if hold and not self.suspended:
            self.suspended = suspend_process(self._process)
        elif not hold and self.suspended:
            self.release()
            return True
        return False

    def release(self):
        if self.suspended:
            resume_process(self._process)
            self.suspended = False
