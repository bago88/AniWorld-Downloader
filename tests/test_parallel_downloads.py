"""Opt-in parallel episode downloads, within one queue item and across items."""

import json
import queue
import threading

import pytest

from aniworld.models.common import common
from aniworld.models.common.common import _ProgressBoard
from aniworld.web import db, worker

WAIT = 5


class FakeEpisode:
    def __init__(self, url, on_download):
        self.url = url
        self.on_download = on_download

    def download(self):
        self.on_download(self.url)


@pytest.fixture
def parallel(monkeypatch):
    monkeypatch.setenv("ANIWORLD_PARALLEL_DOWNLOADS", "1")
    monkeypatch.setattr(worker, "IDLE_SECONDS", 0.05)
    monkeypatch.setattr(worker, "_notify_discord", lambda item: None)

    def use(on_download):
        started = []

        def build(url, extra, item, selected_path, shared=None):
            started.append(url)
            return None, FakeEpisode(url, on_download)

        monkeypatch.setattr(worker, "_build_episode", build)
        return started

    return use


@pytest.fixture
def run_parallel(parallel):
    """Work through everything queued, the way the worker thread does."""

    def run(on_download):
        started = parallel(on_download)
        worker._run_in_parallel()
        return started

    return run


class Gates:
    """Downloads that only finish when the test says so."""

    def __init__(self):
        self.started = queue.Queue()
        self._gates = {}
        self._failures = {}
        self._lock = threading.Lock()

    def _gate(self, url):
        with self._lock:
            return self._gates.setdefault(url, threading.Event())

    def download(self, url):
        self.started.put(url)
        assert self._gate(url).wait(WAIT), f"{url} was never released"
        if url in self._failures:
            raise self._failures[url]

    def next_started(self):
        return self.started.get(timeout=WAIT)

    def take_started(self, count):
        return {self.next_started() for _ in range(count)}

    def nothing_else_started(self):
        try:
            url = self.started.get(timeout=0.3)
        except queue.Empty:
            return True
        raise AssertionError(f"{url} started too early")

    def finish(self, url, error=None):
        if error:
            self._failures[url] = error
        self._gate(url).set()


@pytest.fixture
def gated(parallel):
    """Run the scheduler in the background while the test releases downloads."""
    gates = Gates()
    parallel(gates.download)
    thread = threading.Thread(target=worker._run_in_parallel, daemon=True)
    yield gates, thread
    for url in list(gates._gates):
        gates.finish(url)
    if thread.ident:
        thread.join(WAIT)


def urls(count, show="x"):
    return [f"https://{show}/ep{n}" for n in range(1, count + 1)]


def status(queue_id):
    return db.get_queue_item(queue_id)["status"]


# ---------------------------------------------------------------------------
# Within one queue item
# ---------------------------------------------------------------------------
def test_two_episodes_download_at_the_same_time(queue_item, run_parallel):
    queue_id = queue_item(episodes=urls(5))
    together = threading.Barrier(2, timeout=WAIT)
    started = run_parallel(lambda url: url in urls(2) and together.wait())
    assert sorted(started) == sorted(urls(5))
    item = db.get_queue_item(queue_id)
    assert item["status"] == "completed"
    assert item["current_episode"] == 5


def test_never_more_than_two_at_once(queue_item, run_parallel):
    queue_item(episodes=urls(6))
    peak = peak_concurrency(run_parallel)
    assert peak == worker.PARALLEL_EPISODES


def test_episodes_run_one_by_one_when_disabled(monkeypatch):
    monkeypatch.delenv("ANIWORLD_PARALLEL_DOWNLOADS", raising=False)
    assert worker._parallel_episodes() == 1


def test_a_failed_episode_is_recorded_and_the_rest_finish(queue_item, run_parallel):
    queue_id = queue_item(episodes=urls(4))

    def download(url):
        if url.endswith("ep2"):
            raise RuntimeError("hoster down")

    started = run_parallel(download)
    assert sorted(started) == sorted(urls(4))
    item = db.get_queue_item(queue_id)
    assert item["status"] == "completed"
    assert [error["url"] for error in json.loads(item["errors"])] == ["https://x/ep2"]


def test_only_an_all_round_failure_marks_the_item_failed(queue_item, run_parallel):
    queue_id = queue_item(episodes=urls(3))

    def download(url):
        raise RuntimeError("hoster down")

    run_parallel(download)
    assert status(queue_id) == "failed"


def test_a_cancel_starts_nothing_new_but_lets_running_episodes_finish(
    queue_item, run_parallel
):
    queue_id = queue_item(episodes=urls(5))
    together = threading.Barrier(2, timeout=WAIT)
    cancelled = threading.Event()

    def download(url):
        together.wait()
        if url.endswith("ep1"):
            db.cancel_queue_item(queue_id)
            cancelled.set()
        else:
            assert cancelled.wait(WAIT)

    started = run_parallel(download)
    assert sorted(started) == urls(2)
    item = db.get_queue_item(queue_id)
    assert item["status"] == "cancelled"
    assert item["current_episode"] == 2


def test_a_force_cancel_counts_no_broken_episode_and_records_no_error(
    queue_item, run_parallel
):
    queue_id = queue_item(episodes=urls(4))
    together = threading.Barrier(2, timeout=WAIT)

    def download(url):
        together.wait()
        db.cancel_queue_item(queue_id, force=True)
        raise RuntimeError("ffmpeg killed")

    run_parallel(download)
    item = db.get_queue_item(queue_id)
    assert item["status"] == "cancelled"
    assert item["current_episode"] == 0
    assert item["errors"] == "[]"


def test_three_episodes_run_at_once_when_configured(
    queue_item, run_parallel, monkeypatch
):
    monkeypatch.setenv("ANIWORLD_PARALLEL_EPISODES", "3")
    queue_id = queue_item(episodes=urls(6))
    together = threading.Barrier(3, timeout=WAIT)
    started = run_parallel(lambda url: url in urls(3) and together.wait())
    assert sorted(started) == sorted(urls(6))
    assert status(queue_id) == "completed"


# ---------------------------------------------------------------------------
# Across queue items
# ---------------------------------------------------------------------------
def peak_concurrency(run_parallel):
    lock, running, peak = threading.Lock(), [0], [0]

    def download(url):
        with lock:
            running[0] += 1
            peak[0] = max(peak[0], running[0])
        threading.Event().wait(0.05)
        with lock:
            running[0] -= 1

    run_parallel(download)
    return peak[0]


def test_single_episode_items_download_at_the_same_time(queue_item, gated):
    gates, thread = gated
    first = queue_item("One", episodes=["https://one/ep1"])
    second = queue_item("Two", episodes=["https://two/ep1"])
    third = queue_item("Three", episodes=["https://three/ep1"])
    thread.start()

    assert gates.take_started(2) == {"https://one/ep1", "https://two/ep1"}
    assert gates.nothing_else_started()
    assert [status(first), status(second), status(third)] == [
        "running",
        "running",
        "queued",
    ]

    gates.finish("https://two/ep1")
    assert gates.next_started() == "https://three/ep1"
    assert status(second) == "completed"
    assert status(first) == "running"

    gates.finish("https://one/ep1")
    gates.finish("https://three/ep1")
    thread.join(WAIT)
    assert not thread.is_alive()
    for queue_id in (first, second, third):
        item = db.get_queue_item(queue_id)
        assert item["status"] == "completed"
        assert item["current_episode"] == 1


def test_the_oldest_item_gets_free_slots_first(queue_item, gated):
    gates, thread = gated
    older = queue_item("Older", episodes=urls(3, "older"))
    newer = queue_item("Newer", episodes=urls(2, "newer"))
    thread.start()

    assert gates.take_started(2) == set(urls(2, "older"))
    assert status(newer) == "queued"

    gates.finish("https://older/ep1")
    assert gates.next_started() == "https://older/ep3"
    assert gates.nothing_else_started()
    assert status(newer) == "queued"

    gates.finish("https://older/ep2")
    assert gates.next_started() == "https://newer/ep1"
    assert status(newer) == "running"

    gates.finish("https://older/ep3")
    assert gates.next_started() == "https://newer/ep2"
    assert status(older) == "completed"

    gates.finish("https://newer/ep1")
    gates.finish("https://newer/ep2")
    thread.join(WAIT)
    assert status(newer) == "completed"
    assert db.get_queue_item(newer)["current_episode"] == 2


def test_queue_order_decides_which_item_is_claimed(queue_item, gated):
    gates, thread = gated
    first = queue_item("First", episodes=["https://first/ep1"])
    second = queue_item("Second", episodes=["https://second/ep1"])
    third = queue_item("Third", episodes=["https://third/ep1"])
    db.move_queue_item(third, "up")
    db.move_queue_item(third, "up")
    thread.start()

    assert gates.take_started(2) == {"https://third/ep1", "https://first/ep1"}
    assert status(second) == "queued"
    gates.finish("https://first/ep1")
    assert gates.next_started() == "https://second/ep1"
    assert status(first) == "completed"
    assert status(third) == "running"
    gates.finish("https://third/ep1")
    gates.finish("https://second/ep1")
    thread.join(WAIT)
    assert db.queue_counts()["completed"] == 3


@pytest.mark.parametrize(
    "limit,first_batch",
    [
        (2, ["https://a/ep1", "https://b/ep1"]),
        (3, ["https://a/ep1", "https://b/ep1", "https://b/ep2"]),
        (4, ["https://a/ep1", "https://b/ep1", "https://b/ep2", "https://b/ep3"]),
    ],
)
def test_one_limit_covers_every_item(
    queue_item, run_parallel, monkeypatch, limit, first_batch
):
    monkeypatch.setenv("ANIWORLD_PARALLEL_EPISODES", str(limit))
    for name, count in (("a", 1), ("b", 3), ("c", 1), ("d", 2), ("e", 1)):
        queue_item(name, episodes=urls(count, name))
    together = threading.Barrier(limit, timeout=WAIT)
    lock, running, peak = threading.Lock(), [0], [0]

    def download(url):
        with lock:
            running[0] += 1
            peak[0] = max(peak[0], running[0])
        if url in first_batch:
            together.wait()
        threading.Event().wait(0.02)
        with lock:
            running[0] -= 1

    started = run_parallel(download)
    assert sorted(started[:limit]) == sorted(first_batch)
    assert peak[0] == limit
    assert db.queue_counts()["completed"] == 5


def test_an_item_queued_later_fills_a_free_slot(queue_item, gated):
    gates, thread = gated
    first = queue_item("First", episodes=["https://first/ep1"])
    thread.start()
    assert gates.next_started() == "https://first/ep1"

    later = queue_item("Later", episodes=["https://later/ep1"])
    assert gates.next_started() == "https://later/ep1"
    assert status(later) == "running"
    gates.finish("https://first/ep1")
    gates.finish("https://later/ep1")
    thread.join(WAIT)
    assert status(first) == status(later) == "completed"


def test_errors_stay_with_their_own_item(queue_item, gated):
    gates, thread = gated
    mixed = queue_item("Mixed", episodes=urls(2, "mixed"))
    broken = queue_item("Broken", episodes=["https://broken/ep1"])
    thread.start()
    assert gates.take_started(2) == set(urls(2, "mixed"))

    gates.finish("https://mixed/ep1", RuntimeError("hoster down"))
    assert gates.next_started() == "https://broken/ep1"
    gates.finish("https://broken/ep1", RuntimeError("gone"))
    gates.finish("https://mixed/ep2")
    thread.join(WAIT)

    mixed_item = db.get_queue_item(mixed)
    broken_item = db.get_queue_item(broken)
    assert mixed_item["status"] == "completed"
    assert [e["url"] for e in json.loads(mixed_item["errors"])] == ["https://mixed/ep1"]
    assert broken_item["status"] == "failed"
    assert [e["error"] for e in json.loads(broken_item["errors"])] == ["gone"]


def test_cancelling_one_item_leaves_the_other_running(queue_item, gated):
    gates, thread = gated
    single = queue_item("Single", episodes=["https://single/ep1"])
    series = queue_item("Series", episodes=urls(3, "series"))
    thread.start()
    assert gates.take_started(2) == {"https://single/ep1", "https://series/ep1"}

    db.cancel_queue_item(series)
    gates.finish("https://series/ep1")
    assert gates.nothing_else_started()
    item = db.get_queue_item(series)
    assert item["status"] == "cancelled"
    assert item["current_episode"] == 1
    assert status(single) == "running"

    gates.finish("https://single/ep1")
    thread.join(WAIT)
    assert status(single) == "completed"


def test_a_force_cancel_stops_only_its_own_item(queue_item, gated):
    gates, thread = gated
    single = queue_item("Single", episodes=["https://single/ep1"])
    series = queue_item("Series", episodes=urls(3, "series"))
    thread.start()
    assert gates.take_started(2) == {"https://single/ep1", "https://series/ep1"}

    db.cancel_queue_item(series, force=True)
    gates.finish("https://series/ep1", RuntimeError("ffmpeg killed"))
    assert gates.nothing_else_started()
    item = db.get_queue_item(series)
    assert item["status"] == "cancelled"
    assert item["current_episode"] == 0
    assert item["errors"] == "[]"
    assert status(single) == "running"

    gates.finish("https://single/ep1")
    thread.join(WAIT)
    assert status(single) == "completed"


def test_the_same_episode_is_never_written_twice_at_once(queue_item, gated):
    gates, thread = gated
    first = queue_item("First", episodes=["https://show/ep1"])
    duplicate = queue_item("Duplicate", episodes=["https://show/ep1/"])
    after = queue_item("After", episodes=["https://after/ep1"])
    thread.start()

    assert gates.next_started() == "https://show/ep1"
    assert gates.nothing_else_started()
    assert status(duplicate) == "running"
    assert status(after) == "queued"

    gates.finish("https://show/ep1")
    assert gates.take_started(2) == {"https://show/ep1/", "https://after/ep1"}
    gates.finish("https://show/ep1/")
    gates.finish("https://after/ep1")
    thread.join(WAIT)
    assert [status(first), status(duplicate), status(after)] == ["completed"] * 3


def test_switching_parallel_off_claims_nothing_new(queue_item, gated, monkeypatch):
    gates, thread = gated
    first = queue_item("First", episodes=["https://first/ep1"])
    thread.start()
    assert gates.next_started() == "https://first/ep1"

    monkeypatch.setenv("ANIWORLD_PARALLEL_DOWNLOADS", "0")
    later = queue_item("Later", episodes=["https://later/ep1"])
    assert gates.nothing_else_started()
    gates.finish("https://first/ep1")
    thread.join(WAIT)
    assert not thread.is_alive()
    assert status(first) == "completed"
    assert status(later) == "queued"


def test_an_item_without_episodes_completes(queue_item, run_parallel):
    empty = queue_item("Empty", episodes=[])
    run_parallel(lambda url: None)
    assert status(empty) == "completed"


def test_a_worker_error_fails_the_running_items(queue_item, run_parallel, monkeypatch):
    queue_id = queue_item(episodes=urls(2))

    def broken_errors(queue_id, errors):
        raise RuntimeError("disk full")

    monkeypatch.setattr(db, "update_queue_errors", broken_errors)

    def download(url):
        raise RuntimeError("hoster down")

    run_parallel(download)
    assert status(queue_id) == "failed"


def test_the_sequential_worker_is_unchanged_when_disabled(queue_item, monkeypatch):
    monkeypatch.setattr(worker, "_notify_discord", lambda item: None)
    queue_id = queue_item(episodes=urls(3))
    db.set_queue_status(queue_id, "running")
    lock, running, peak, order = threading.Lock(), [0], [0], []

    def download(url):
        with lock:
            running[0] += 1
            peak[0] = max(peak[0], running[0])
            order.append(url)
        with lock:
            running[0] -= 1

    monkeypatch.setattr(
        worker,
        "_build_episode",
        lambda url, extra, item, path, shared=None: (None, FakeEpisode(url, download)),
    )
    worker._process(db.get_queue_item(queue_id))
    assert order == urls(3)
    assert peak[0] == 1
    assert status(queue_id) == "completed"


def test_download_progress_is_reported_per_item(queue_item, gated, monkeypatch):
    gates, thread = gated
    first = queue_item("First", episodes=["https://first/ep1"])
    second = queue_item("Second", episodes=["https://second/ep1"])

    def download(url):
        percent = 30.0 if "first" in url else 70.0
        with common._ffmpeg_progress_lock:
            common._ffmpeg_progress.update(percent=percent, active=True)
        try:
            gates.download(url)
        finally:
            with common._ffmpeg_progress_lock:
                common._ffmpeg_progress.update(active=False)

    monkeypatch.setattr(
        worker,
        "_build_episode",
        lambda url, extra, item, path, shared=None: (None, FakeEpisode(url, download)),
    )
    thread.start()
    gates.take_started(2)

    progress = common.get_ffmpeg_progress_by_queue_item()
    assert progress[first]["percent"] == 30.0
    assert progress[second]["percent"] == 70.0

    gates.finish("https://first/ep1")
    gates.finish("https://second/ep1")
    thread.join(WAIT)
    assert common.get_ffmpeg_progress_by_queue_item() == {}


# ---------------------------------------------------------------------------
# Settings and progress
# ---------------------------------------------------------------------------
def test_progress_of_parallel_downloads_is_merged():
    board = _ProgressBoard()
    board.update(
        key=1,
        percent=20.0,
        time="00:01:00",
        speed="10x",
        bandwidth="2.0 MB/s",
        active=True,
    )
    board.update(
        key=2,
        percent=60.0,
        time="00:03:00",
        speed="12x",
        bandwidth="3.0 MB/s",
        active=True,
    )
    merged = board.snapshot()
    assert merged["active"] is True
    assert merged["percent"] == 80.0
    assert merged["bandwidth"] == "5.0 MB/s"
    assert merged["speed"] == "10x | 12x"

    board.update(key=1, active=False)
    assert board.snapshot()["percent"] == 60.0
    board.update(key=2, active=False)
    assert board.snapshot()["active"] is False


def test_progress_is_grouped_by_the_item_a_thread_works_for():
    board = _ProgressBoard()
    board.assign(7)
    board.update(percent=40.0, bandwidth="2.0 MB/s", active=True)

    def other_item():
        board.assign(8)
        board.update(percent=10.0, active=True)

    helper = threading.Thread(target=other_item)
    helper.start()
    helper.join()
    board.update(key=helper.ident, percent=15.0)

    by_item = board.by_owner()
    assert by_item[7]["percent"] == 40.0
    assert by_item[8]["percent"] == 15.0
    assert board.snapshot()["percent"] == 55.0

    board.release()
    assert 7 not in board.by_owner()


@pytest.mark.parametrize(
    "configured,expected",
    [(None, 2), ("3", 3), ("6", 6), ("1", 2), ("9", 6), ("many", 2)],
)
def test_the_number_of_episodes_at_once_is_configurable(
    monkeypatch, configured, expected
):
    monkeypatch.setenv("ANIWORLD_PARALLEL_DOWNLOADS", "1")
    if configured is None:
        monkeypatch.delenv("ANIWORLD_PARALLEL_EPISODES", raising=False)
    else:
        monkeypatch.setenv("ANIWORLD_PARALLEL_EPISODES", configured)
    assert worker._parallel_episodes() == expected


def test_episodes_of_one_item_share_its_series_pages(queue_item, parallel, monkeypatch):
    parallel(lambda url: None)
    first = queue_item("First", episodes=urls(3, "first"))
    second = queue_item("Second", episodes=urls(2, "second"))
    shared_of = {}

    def build(url, extra, item, selected_path, shared=None):
        shared_of[url] = shared
        return None, FakeEpisode(url, lambda url: None)

    monkeypatch.setattr(worker, "_build_episode", build)
    worker._run_in_parallel()

    assert {id(shared_of[url]) for url in urls(3, "first")} == {
        id(shared_of["https://first/ep1"])
    }
    assert shared_of["https://second/ep1"] is shared_of["https://second/ep2"]
    assert shared_of["https://first/ep1"] is not shared_of["https://second/ep1"]
    assert status(first) == status(second) == "completed"
