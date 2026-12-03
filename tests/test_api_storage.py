"""The Library storage card: disk usage per download location."""

import os
import shutil
import threading
import time
from collections import namedtuple

import pytest

from aniworld.web import db, settings_store, storage, worker

GB = 1024**3
Usage = namedtuple("Usage", "total used free")


@pytest.fixture(autouse=True)
def empty_storage_cache():
    storage.wait_for_sizes()
    storage.clear_cache()
    yield
    storage.wait_for_sizes()
    storage.clear_cache()


@pytest.fixture
def storage_on(monkeypatch):
    monkeypatch.setenv("ANIWORLD_LIBRARY_STORAGE", "1")


@pytest.fixture
def fake_disks(monkeypatch):
    """Map path prefixes to (device, Usage); anything else is on device 1."""
    disks = {}

    def lookup(path):
        path = str(path)
        for prefix, disk in sorted(disks.items(), key=lambda item: -len(item[0])):
            if path.startswith(prefix):
                return disk
        return 1, Usage(100 * GB, 40 * GB, 60 * GB)

    monkeypatch.setattr(shutil, "disk_usage", lambda path: lookup(path)[1])
    monkeypatch.setattr(storage, "_device_id", lambda path: lookup(path)[0])
    return disks


def test_disabled_by_default(client):
    assert settings_store.library_storage_enabled() is False
    assert client.get("/api/storage").status_code == 404


def test_reports_the_default_path(client, storage_on, fake_disks):
    data = client.get("/api/storage").get_json()
    assert len(data["disks"]) == 1
    disk = data["disks"][0]
    assert (disk["total"], disk["used"], disk["free"]) == (100 * GB, 40 * GB, 60 * GB)
    assert disk["low"] is False
    assert [location["custom_path_id"] for location in disk["locations"]] == [None]
    assert data["unavailable"] == []


def test_paths_on_one_disk_are_shown_once(client, storage_on, fake_disks, tmp_path):
    same = tmp_path / "same"
    same.mkdir()
    db.add_custom_path("Anime", str(same))

    data = client.get("/api/storage").get_json()
    assert len(data["disks"]) == 1
    labels = [location["label"] for location in data["disks"][0]["locations"]]
    assert labels == ["Default", "Anime"]


def test_same_totals_count_as_one_disk(client, storage_on, fake_disks, tmp_path):
    """A bind mount can report another device id for the very same disk."""
    mount = tmp_path / "mount"
    mount.mkdir()
    fake_disks[str(mount)] = (2, Usage(100 * GB, 40 * GB, 60 * GB))
    db.add_custom_path("Mount", str(mount))

    assert len(client.get("/api/storage").get_json()["disks"]) == 1


def test_each_disk_gets_its_own_entry(client, storage_on, fake_disks, tmp_path):
    nas = tmp_path / "nas"
    nas.mkdir()
    fake_disks[str(nas)] = (2, Usage(4 * 1024 * GB, 3800 * GB, 296 * GB))
    db.add_custom_path("NAS", str(nas))

    disks = client.get("/api/storage").get_json()["disks"]
    assert len(disks) == 2
    assert disks[1]["locations"][0]["label"] == "NAS"
    assert disks[1]["free"] == 296 * GB


def test_a_missing_path_is_measured_through_its_parent(
    client, storage_on, fake_disks, tmp_path
):
    db.add_custom_path("Later", str(tmp_path / "not" / "created" / "yet"))

    disks = client.get("/api/storage").get_json()["disks"]
    later = disks[0]["locations"][1]
    assert later["label"] == "Later"
    assert later["exists"] is False


def test_an_unreadable_disk_does_not_break_the_rest(
    client, storage_on, fake_disks, monkeypatch, tmp_path
):
    broken = tmp_path / "broken"
    broken.mkdir()
    db.add_custom_path("Broken", str(broken))
    real_usage = shutil.disk_usage

    def usage(path):
        if str(path).startswith(str(broken)):
            raise PermissionError("denied")
        return real_usage(path)

    monkeypatch.setattr(shutil, "disk_usage", usage)

    data = client.get("/api/storage").get_json()
    assert len(data["disks"]) == 1
    assert [location["label"] for location in data["unavailable"]] == ["Broken"]


@pytest.mark.parametrize(
    "total,free,low",
    [
        (100 * GB, 60 * GB, False),
        (100 * GB, 9 * GB, True),
        (1000 * GB, 40 * GB, True),
        (1000 * GB, 60 * GB, False),
    ],
)
def test_low_space_threshold(total, free, low):
    assert storage.is_low(total, free) is low


def test_results_are_cached(storage_on, fake_disks, monkeypatch):
    calls = []
    monkeypatch.setattr(
        shutil, "disk_usage", lambda path: calls.append(path) or Usage(1, 1, 0)
    )
    storage.summary()
    storage.summary()
    assert len(calls) == 1


def test_adding_a_path_skips_the_cache(storage_on, fake_disks, tmp_path):
    storage.summary()
    db.add_custom_path("New", str(tmp_path))
    labels = [
        location["label"]
        for disk in storage.summary()["disks"]
        for location in disk["locations"]
    ]
    assert "New" in labels


def test_read_only_key_may_read_it(client, storage_on, fake_disks):
    from aniworld.web.views import ADMIN_ENDPOINTS

    assert "api.library_storage" not in ADMIN_ENDPOINTS


def test_the_library_page_shows_the_card_only_when_on(client, monkeypatch):
    assert "storageDisks" not in client.get("/library").get_data(as_text=True)
    monkeypatch.setenv("ANIWORLD_LIBRARY_STORAGE", "1")
    html = client.get("/library").get_data(as_text=True)
    assert "storageDisks" in html
    assert "library-storage.js" in html


# ---------------------------------------------------------------------------
# Folder sizes
# ---------------------------------------------------------------------------
def write(path, size):
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(b"x" * size)
    return path


@pytest.fixture
def lib(tmp_path):
    """An empty folder; tmp_path itself also holds the test database."""
    folder = tmp_path / "lib"
    folder.mkdir()
    return folder


def test_folder_size_adds_up_every_file(lib):
    write(lib / "a.mkv", 100)
    write(lib / "Show" / "Season 1" / "e1.mkv", 250)
    assert storage.folder_size(lib) == 350


def test_folder_size_does_not_follow_symlinks(lib):
    outside = write(lib / "outside" / "big.mkv", 1000)
    root = lib / "root"
    write(root / "e1.mkv", 10)
    try:
        os.symlink(outside, root / "file-link")
        os.symlink(outside.parent, root / "dir-link", target_is_directory=True)
    except OSError:
        pytest.skip("this system does not allow symlinks")
    assert storage.folder_size(root) == 10


def test_a_hard_linked_file_counts_once(lib):
    original = write(lib / "e1.mkv", 300)
    os.link(original, lib / "e1-copy.mkv")
    write(lib / "e2.mkv", 5)
    assert storage.folder_size(lib) == 305


def test_skipped_folders_are_not_entered(lib):
    write(lib / "e1.mkv", 10)
    write(lib / "inner" / "e2.mkv", 500)
    inner = os.path.normcase(str(lib / "inner"))
    assert storage.folder_size(lib, skip=[inner]) == 10


def test_an_unreadable_folder_is_skipped(lib, monkeypatch):
    write(lib / "e1.mkv", 10)
    locked = lib / "locked"
    write(locked / "e2.mkv", 500)
    real_scandir = os.scandir

    def scandir(path):
        if str(path) == str(locked):
            raise PermissionError("denied")
        return real_scandir(path)

    monkeypatch.setattr(os, "scandir", scandir)
    assert storage.folder_size(lib) == 10


def test_a_missing_folder_has_no_size(tmp_path):
    assert storage.folder_size(tmp_path / "gone") == 0


@pytest.fixture
def gated_walk(monkeypatch):
    """folder_usage that waits for the test to open the gate and counts its calls."""
    gate = threading.Event()
    calls = []

    def walk(root, skip=(), should_stop=None):
        gate.wait(5)
        calls.append(root)
        return 1234, 1

    monkeypatch.setattr(storage, "folder_usage", walk)
    return gate, calls


def test_a_size_is_pending_until_the_walk_is_done(tmp_path, gated_walk):
    gate, calls = gated_walk
    assert storage.location_size(tmp_path) == (None, True)
    assert storage.location_size(tmp_path) == (None, True)

    gate.set()
    storage.wait_for_sizes()
    assert storage.location_size(tmp_path) == (1234, False)
    assert len(calls) == 1


def test_a_size_is_kept_for_half_an_hour(tmp_path, gated_walk, monkeypatch):
    gate, calls = gated_walk
    gate.set()
    storage.location_size(tmp_path)
    storage.wait_for_sizes()
    storage.location_size(tmp_path)
    assert len(calls) == 1

    monkeypatch.setattr(storage, "SIZE_CACHE_SECONDS", 0)
    assert storage.location_size(tmp_path) == (1234, True)
    storage.wait_for_sizes()
    assert len(calls) == 2


def test_refresh_measures_again_and_keeps_the_last_size_meanwhile(tmp_path, gated_walk):
    gate, calls = gated_walk
    gate.set()
    storage.location_size(tmp_path)
    storage.wait_for_sizes()
    gate.clear()

    storage._expire()
    assert storage.location_size(tmp_path) == (1234, True)
    gate.set()
    storage.wait_for_sizes()
    assert storage.location_size(tmp_path) == (1234, False)
    assert len(calls) == 2


def test_refresh_rereads_the_disks(client, storage_on, fake_disks, monkeypatch):
    calls = []
    monkeypatch.setattr(
        shutil, "disk_usage", lambda path: calls.append(path) or Usage(1, 1, 0)
    )
    client.get("/api/storage")
    client.get("/api/storage")
    assert len(calls) == 1
    client.get("/api/storage?refresh=1")
    assert len(calls) == 2


def test_a_failed_walk_does_not_stay_pending(tmp_path, monkeypatch):
    def broken(root, skip=(), should_stop=None):
        raise RuntimeError("boom")

    monkeypatch.setattr(storage, "folder_usage", broken)
    storage.location_size(tmp_path)
    storage.wait_for_sizes()
    assert storage.location_size(tmp_path) == (None, False)


@pytest.fixture
def downloading(monkeypatch):
    """Whether a download counts as running, switched by the test."""
    running = threading.Event()
    monkeypatch.setattr(storage, "downloads_running", running.is_set)
    monkeypatch.setattr(storage, "IDLE_CHECK_SECONDS", 0.01)
    monkeypatch.setattr(storage, "BUSY_CHECK_SECONDS", 0)
    return running


def wait_until(condition, timeout=5):
    deadline = time.monotonic() + timeout
    while not condition():
        assert time.monotonic() < deadline, "timed out"
        time.sleep(0.01)


def test_no_walk_starts_while_a_download_runs(tmp_path, gated_walk, downloading):
    gate, calls = gated_walk
    gate.set()
    downloading.set()

    assert storage.location_size(tmp_path) == (None, True)
    wait_until(lambda: storage.sizes_waiting())
    time.sleep(0.05)
    assert calls == []

    downloading.clear()
    storage.wait_for_sizes(5)
    assert storage.location_size(tmp_path) == (1234, False)
    assert len(calls) == 1
    assert storage.sizes_waiting() is False


def test_the_last_size_is_kept_while_a_download_runs(tmp_path, gated_walk, downloading):
    gate, calls = gated_walk
    gate.set()
    storage.location_size(tmp_path)
    storage.wait_for_sizes()

    downloading.set()
    storage._expire()
    assert storage.location_size(tmp_path) == (1234, True)
    wait_until(storage.sizes_waiting)
    assert storage.location_size(tmp_path) == (1234, True)
    assert len(calls) == 1

    downloading.clear()
    storage.wait_for_sizes(5)
    assert storage.location_size(tmp_path) == (1234, False)
    assert len(calls) == 2


def test_a_walk_stops_when_a_download_starts_and_resumes_after(
    lib, downloading, monkeypatch, caplog
):
    monkeypatch.setattr(storage, "WALK_PAUSE_EVERY", 1)
    monkeypatch.setattr(storage, "WALK_PAUSE_SECONDS", 0)
    for number in range(3):
        write(lib / f"Show {number}" / "e1.mkv", 10)
    real_entries = storage._entries
    walked = []

    def entries(folder):
        walked.append(folder)
        if len(walked) == 2:
            downloading.set()
        return real_entries(folder)

    monkeypatch.setattr(storage, "_entries", entries)
    caplog.set_level("INFO", logger=storage.logger.name)

    assert storage.location_size(lib) == (None, True)
    wait_until(storage.sizes_waiting)
    assert storage.location_size(lib) == (None, True)

    downloading.clear()
    storage.wait_for_sizes(5)
    assert storage.location_size(lib) == (30, False)

    messages = [record.getMessage() for record in caplog.records]
    assert sum("stopped for a running download" in m for m in messages) == 1
    assert any(m.endswith("(3 files)") for m in messages)


def test_a_postponed_walk_is_logged_once(tmp_path, gated_walk, downloading, caplog):
    gate, _ = gated_walk
    gate.set()
    downloading.set()
    caplog.set_level("INFO", logger=storage.logger.name)

    for _ in range(3):
        storage.location_size(tmp_path)
    wait_until(storage.sizes_waiting)
    time.sleep(0.05)
    downloading.clear()
    storage.wait_for_sizes(5)

    messages = [record.getMessage() for record in caplog.records]
    assert sum("postponed until" in m for m in messages) == 1


def test_the_api_says_when_sizes_wait_for_downloads(
    client, storage_on, fake_disks, gated_walk, downloading
):
    gate, _ = gated_walk
    gate.set()
    downloading.set()
    client.get("/api/storage")
    wait_until(storage.sizes_waiting)
    assert client.get("/api/storage").get_json()["sizes_waiting_for_downloads"]

    downloading.clear()
    storage.wait_for_sizes(5)
    data = client.get("/api/storage").get_json()
    assert data["sizes_waiting_for_downloads"] is False


def measured(client):
    client.get("/api/storage")
    storage.wait_for_sizes()
    return client.get("/api/storage").get_json()


def test_the_api_answers_before_the_sizes_are_known(
    client, storage_on, fake_disks, gated_walk
):
    gate, _ = gated_walk
    disk = client.get("/api/storage").get_json()["disks"][0]
    location = disk["locations"][0]
    assert (location["size"], location["size_pending"], location["share"]) == (
        None,
        True,
        None,
    )
    assert disk["other"] is None

    gate.set()
    storage.wait_for_sizes()
    disk = client.get("/api/storage").get_json()["disks"][0]
    location = disk["locations"][0]
    assert (location["size"], location["size_pending"]) == (1234, False)
    assert location["share"] == round(1234 / (100 * GB), 4)
    assert disk["other"] == 40 * GB - 1234


def test_a_nested_location_is_taken_out_of_the_outer_one(
    client, storage_on, fake_disks, downloads
):
    write(downloads / "Show" / "e1.mkv", 100)
    inner = downloads / "Anime"
    write(inner / "Other Show" / "e1.mkv", 40)
    db.add_custom_path("Anime", str(inner))

    disk = measured(client)["disks"][0]
    sizes = {location["label"]: location["size"] for location in disk["locations"]}
    assert sizes == {"Default": 100, "Anime": 40}
    assert disk["other"] == 40 * GB - 140


def test_the_same_folder_twice_is_counted_once(
    client, storage_on, fake_disks, downloads
):
    write(downloads / "e1.mkv", 100)
    db.add_custom_path("Again", str(downloads))

    disk = measured(client)["disks"][0]
    assert [location["size"] for location in disk["locations"]] == [100, 100]
    assert disk["other"] == 40 * GB - 100


def test_a_missing_location_is_empty_without_a_walk(
    client, storage_on, fake_disks, tmp_path
):
    db.add_custom_path("Later", str(tmp_path / "not" / "created"))
    disk = client.get("/api/storage").get_json()["disks"][0]
    later = disk["locations"][1]
    assert (later["size"], later["size_pending"], later["share"]) == (0, False, 0)


# ---------------------------------------------------------------------------
# A download does not start on a full disk
# ---------------------------------------------------------------------------
def test_a_full_disk_stops_a_download_from_starting(
    storage_on, queue_item, monkeypatch
):
    monkeypatch.setattr(storage, "free_bytes", lambda path: 200 * 1024**2)
    monkeypatch.setattr(
        worker, "_build_episode", lambda *args: pytest.fail("must not start")
    )
    queue_id = queue_item()

    assert worker._process(db.get_queue_item(queue_id)) == "failed"
    item = db.get_queue_item(queue_id)
    assert item["status"] == "failed"
    assert "Not enough free space" in item["errors"]


def test_a_full_disk_stops_parallel_downloads_from_starting(
    storage_on, queue_item, monkeypatch
):
    monkeypatch.setenv("ANIWORLD_PARALLEL_DOWNLOADS", "1")
    monkeypatch.setattr(storage, "free_bytes", lambda path: 200 * 1024**2)
    monkeypatch.setattr(
        worker, "_build_episode", lambda *args: pytest.fail("must not start")
    )
    queue_id = queue_item(episodes=["https://x/ep1", "https://x/ep2"])

    assert worker._run_in_parallel() == 0
    item = db.get_queue_item(queue_id)
    assert item["status"] == "failed"
    assert "Not enough free space" in item["errors"]


def test_the_disk_check_is_off_with_the_card(queue_item, monkeypatch):
    monkeypatch.setattr(storage, "free_bytes", lambda path: 0)
    assert worker._disk_full_error(db.get_queue_item(queue_item())) is None


def test_an_unreadable_disk_does_not_block_downloads(
    storage_on, queue_item, monkeypatch
):
    monkeypatch.setattr(storage, "free_bytes", lambda path: None)
    assert worker._disk_full_error(db.get_queue_item(queue_item())) is None


def test_the_setting_reaches_the_env_export(monkeypatch):
    assert "ANIWORLD_LIBRARY_STORAGE=0" in settings_store.export_env()
    monkeypatch.setenv("ANIWORLD_LIBRARY_STORAGE", "1")
    assert "ANIWORLD_LIBRARY_STORAGE=1" in settings_store.export_env()


# ---------------------------------------------------------------------------
# Refresh button
# ---------------------------------------------------------------------------
def test_a_refresh_is_accepted_once_a_minute(
    client, storage_on, fake_disks, gated_walk, monkeypatch, caplog
):
    gate, calls = gated_walk
    gate.set()
    measured(client)
    caplog.set_level("INFO", logger=storage.logger.name)

    first = client.get("/api/storage?refresh=1").get_json()
    storage.wait_for_sizes()
    second = client.get("/api/storage?refresh=1").get_json()
    storage.wait_for_sizes()

    assert first["refresh_accepted"] is True
    assert "refresh_retry_seconds" not in first
    assert second["refresh_accepted"] is False
    assert 0 < second["refresh_retry_seconds"] <= storage.REFRESH_MIN_SECONDS
    assert len(calls) == 2, "the refused refresh walks nothing"
    messages = [record.getMessage() for record in caplog.records]
    assert messages.count("Storage refresh requested") == 1

    monkeypatch.setattr(storage, "REFRESH_MIN_SECONDS", 0)
    assert client.get("/api/storage?refresh=1").get_json()["refresh_accepted"]


def test_a_plain_request_says_nothing_about_refreshing(client, storage_on, fake_disks):
    data = client.get("/api/storage").get_json()
    assert "refresh_accepted" not in data


def test_the_time_of_the_last_measurement_is_sent(
    client, storage_on, fake_disks, gated_walk
):
    gate, _ = gated_walk
    assert client.get("/api/storage").get_json()["measured_at"] is None

    before = time.time()
    gate.set()
    data = measured(client)
    assert before - 1 <= data["measured_at"] <= time.time() + 1
    assert "size_key" not in data["disks"][0]["locations"][0]


def test_a_refresh_keeps_the_last_time_until_it_is_measured(
    client, storage_on, fake_disks, gated_walk
):
    gate, _ = gated_walk
    gate.set()
    first = measured(client)["measured_at"]
    gate.clear()

    pending = client.get("/api/storage?refresh=1").get_json()
    assert pending["disks"][0]["locations"][0]["size_pending"] is True
    assert pending["measured_at"] == first
    gate.set()
    storage.wait_for_sizes()


def test_the_card_has_its_own_refresh_button(client, monkeypatch):
    monkeypatch.setenv("ANIWORLD_LIBRARY_STORAGE", "1")
    html = client.get("/library").get_data(as_text=True)
    assert 'id="storageRefresh"' in html
    assert 'id="storageMeasured"' in html
