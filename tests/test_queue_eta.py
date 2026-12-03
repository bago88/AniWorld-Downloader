"""Estimated time left for the running download and the queue (ANIWORLD_QUEUE_ETA)."""

import pytest

from aniworld.models.common import common
from aniworld.web import db, eta, worker

MIN = 60


def samples(provider, *minutes):
    return [(provider, m * MIN) for m in minutes]


# ---------------------------------------------------------------------------
# The estimate itself
# ---------------------------------------------------------------------------
def test_no_estimate_with_fewer_than_three_episodes():
    assert eta.typical_seconds(samples("VOE", 10, 12), "VOE") is None


def test_the_median_of_the_same_provider_wins():
    history = samples("VOE", 10, 12, 50) + samples("Filemoon", 2, 2, 2)
    assert eta.typical_seconds(history, "VOE") == 12 * MIN


def test_falls_back_to_every_provider():
    history = samples("VOE", 10) + samples("Filemoon", 2, 4)
    assert eta.typical_seconds(history, "VOE") == 4 * MIN


def test_only_the_newest_twenty_count():
    history = samples("VOE", *([1] * 20)) + samples("VOE", *([99] * 20))
    assert eta.typical_seconds(history, "VOE") == 1 * MIN


def test_a_queued_item_has_all_its_episodes_left():
    assert eta.episodes_left({"status": "queued", "total_episodes": 5}) == 5


def test_a_running_item_counts_the_running_episode_in_part():
    item = {"status": "running", "total_episodes": 5, "current_episode": 2}
    left = eta.episodes_left(item, {"active": True, "percent": 50.0})
    assert left == pytest.approx(5 - 2 - 0.5 * (1 - eta.JOIN_SHARE))


def test_joining_is_almost_done():
    item = {"status": "running", "total_episodes": 1, "current_episode": 0}
    left = eta.episodes_left(
        item, {"active": True, "percent": 100.0, "phase": "joining"}
    )
    assert 0 < left < eta.JOIN_SHARE


def test_parallel_slots_share_the_work():
    assert eta.seconds_for(4, 10 * MIN, 2) == 20 * MIN
    assert eta.seconds_for(0.5, 10 * MIN, 4) == 5 * MIN, "one episode, one slot"


def test_estimate_per_running_item_and_for_the_queue():
    items = [
        {
            "id": 1,
            "provider": "VOE",
            "status": "running",
            "total_episodes": 3,
            "current_episode": 1,
        },
        {"id": 2, "provider": "VOE", "status": "queued", "total_episodes": 4},
    ]
    progress = {1: {"active": True, "percent": 0.0}}
    per_item, total = eta.estimate(items, progress, samples("VOE", 10, 10, 10), 1)
    assert per_item == {1: 20 * MIN}
    assert total == {"seconds": 60 * MIN, "episodes": 6}


def test_estimate_is_empty_without_enough_history():
    items = [{"id": 1, "provider": "VOE", "status": "queued", "total_episodes": 3}]
    assert eta.estimate(items, {}, samples("VOE", 10), 1) == ({}, None)


# ---------------------------------------------------------------------------
# The queue API
# ---------------------------------------------------------------------------
def _history(*minutes, provider="VOE"):
    for m in minutes:
        db.record_episode_duration(provider, m * MIN)


def test_api_payload_is_unchanged_with_the_setting_off(client, queue_item):
    _history(10, 10, 10)
    queue_id = queue_item(episodes=["a", "b"])
    db.set_queue_status(queue_id, "running")
    for url in ("/api/queue", "/api/queue?limit=25"):
        body = client.get(url).get_json()
        assert "queue_eta" not in body
        assert "eta_seconds" not in body["items"][0]


def test_api_sends_the_estimate_with_the_setting_on(client, queue_item, monkeypatch):
    monkeypatch.setenv("ANIWORLD_QUEUE_ETA", "1")
    _history(10, 10, 10)
    running = queue_item("Naruto", episodes=["a", "b"])
    queue_item("Bleach", episodes=["c", "d", "e"])
    db.set_queue_status(running, "running")

    # the widget asks for the running row only, the total still covers all
    body = client.get("/api/queue?status=running&limit=1").get_json()
    assert body["items"][0]["eta_seconds"] == 20 * MIN
    assert body["queue_eta"] == {"seconds": 50 * MIN, "episodes": 5}
    queued = client.get("/api/queue?status=queued").get_json()["items"][0]
    assert "eta_seconds" not in queued


def test_api_estimate_is_null_until_three_episodes_finished(
    client, queue_item, monkeypatch
):
    monkeypatch.setenv("ANIWORLD_QUEUE_ETA", "1")
    _history(10, 10)
    db.set_queue_status(queue_item(), "running")
    body = client.get("/api/queue?limit=25").get_json()
    assert body["queue_eta"] is None
    assert "eta_seconds" not in body["items"][0]


def test_only_the_newest_durations_are_kept():
    _history(*range(db.EPISODE_DURATIONS_KEPT + 5))
    kept = db.recent_episode_durations()
    assert len(kept) == db.EPISODE_DURATIONS_KEPT
    assert kept[0][1] == (db.EPISODE_DURATIONS_KEPT + 4) * MIN


def test_the_queue_page_shows_the_total_only_with_the_setting_on(client):
    assert 'id="queueEta"' not in client.get("/queue").get_data(as_text=True)
    assert client.put("/api/settings", json={"queue_eta": True}).status_code == 200
    assert client.get("/api/settings").get_json()["queue_eta"] is True
    assert 'id="queueEta"' in client.get("/queue").get_data(as_text=True)
    exported = client.get("/api/settings/env").get_data(as_text=True)
    assert "ANIWORLD_QUEUE_ETA=1" in exported


# ---------------------------------------------------------------------------
# Measuring in the worker
# ---------------------------------------------------------------------------
class FakeEpisode:
    def __init__(self, transfers):
        self.transfers = transfers

    def download(self):
        if self.transfers:
            with common._ffmpeg_progress_lock:
                common._ffmpeg_progress.update(percent=50.0, active=True)
                common._ffmpeg_progress.update(active=False)


@pytest.fixture
def fake_episodes(monkeypatch):
    monkeypatch.setattr(worker, "_notify_discord", lambda *a, **k: None)

    def use(transfers_by_url):
        def build(url, extra, item, selected_path, shared=None):
            return None, FakeEpisode(transfers_by_url[url])

        monkeypatch.setattr(worker, "_build_episode", build)

    return use


def test_downloaded_episodes_are_timed_and_present_ones_skipped(
    queue_item, fake_episodes, monkeypatch
):
    monkeypatch.setenv("ANIWORLD_QUEUE_ETA", "1")
    fake_episodes({"new": True, "on-disk": False})
    queue_id = queue_item(episodes=["new", "on-disk"])
    worker._process(db.get_queue_item(queue_id))
    durations = db.recent_episode_durations()
    assert [provider for provider, _ in durations] == ["VOE"]


def test_nothing_is_timed_with_the_setting_off(queue_item, fake_episodes):
    fake_episodes({"new": True})
    worker._process(db.get_queue_item(queue_item(episodes=["new"])))
    assert db.recent_episode_durations() == []


def test_a_finished_item_logs_how_close_the_estimate_was(
    queue_item, fake_episodes, monkeypatch, caplog
):
    monkeypatch.setenv("ANIWORLD_QUEUE_ETA", "1")
    _history(10, 10, 10)
    fake_episodes({"a": True, "b": True})
    queue_id = queue_item(episodes=["a", "b"])
    caplog.set_level("INFO", logger=eta.logger.name)
    worker._process(db.get_queue_item(queue_id))
    lines = [r.getMessage() for r in caplog.records if "ETA check" in r.getMessage()]
    assert lines == [
        f"ETA check item {queue_id}: estimated 20 min at start, took 0 min"
    ]
