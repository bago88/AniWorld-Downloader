"""The Library storage card: disk usage per download location."""

import shutil
from collections import namedtuple

import pytest

from aniworld.web import db, settings_store, storage, worker

GB = 1024**3
Usage = namedtuple("Usage", "total used free")


@pytest.fixture(autouse=True)
def empty_storage_cache():
    storage.clear_cache()
    yield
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
