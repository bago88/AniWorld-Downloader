"""Used and free space on the disks the downloads land on.

The default download path and every custom path are measured, and paths that
share a filesystem are reported as one disk so a single drive is never counted
twice. A path that does not exist yet is measured through its nearest existing
parent, which is the disk the first download will create it on.

How much of its disk each location takes is found by walking its folder. That
can take a while on a large library, so one background thread walks the queued
locations one after another and the API answers with `size_pending` meanwhile.

The walk stats every file, which competes with downloads for the disk and
pushes the folder cache out on a NAS. So no walk starts while a download is
running, and one that is underway stops when a download starts; both pick up
again once the queue is idle, and the last known size is shown meanwhile.
"""

import os
import shutil
import sys
import threading
import time
from pathlib import Path

from ..logger import get_logger
from . import db, paths

logger = get_logger(__name__)

CACHE_SECONDS = 10
SIZE_CACHE_SECONDS = 30 * 60
# A forced new measurement walks every folder, so it is granted this rarely
REFRESH_MIN_SECONDS = 60

# How often a postponed walk looks again whether the downloads are done, and
# how often a running walk checks whether one has started
IDLE_CHECK_SECONDS = 30
BUSY_CHECK_SECONDS = 2

# A short rest every few folders leaves the disk to the downloads in between
WALK_PAUSE_EVERY = 25
WALK_PAUSE_SECONDS = 0.02

# A disk counts as running low below either of these
LOW_SPACE_RATIO = 0.05
LOW_SPACE_BYTES = 10 * 1024**3

# The worker will not start a download with less than this left on its disk
MIN_FREE_TO_START = 1024**3

_cache_lock = threading.Lock()
_cache = {"key": None, "at": 0.0, "value": None}

_sizes_lock = threading.Lock()
_sizes = {}
# Wall clock time of each size, kept when a refresh marks the size outdated
_measured_at = {}
_last_refresh = None
_size_queue = []
_walker = None
_walker_waiting = False


def nearest_existing(path):
    """The path itself, or its closest parent that exists, or None."""
    for candidate in (Path(path), *Path(path).parents):
        try:
            if candidate.exists():
                return candidate
        except OSError:
            continue
    return None


def _device_id(path):
    return os.stat(path).st_dev


def _measure(path):
    """(device id, usage) for the disk holding `path`, or None when unreadable."""
    probe = nearest_existing(path)
    if probe is None:
        return None
    try:
        return _device_id(probe), shutil.disk_usage(probe)
    except OSError as exc:
        logger.warning("Could not read disk usage of %s: %s", probe, exc)
        return None


def is_low(total, free):
    return free < LOW_SPACE_BYTES or free < total * LOW_SPACE_RATIO


def _same_disk(disk, device, usage):
    if disk["device"] == device:
        return True
    return disk["total"] == usage.total and disk["free"] == usage.free


def _collect():
    disks = []
    unavailable = []
    for label, custom_path_id, root in paths.download_roots():
        location = {
            "label": label,
            "custom_path_id": custom_path_id,
            "path": str(root),
            "exists": root.is_dir(),
        }
        measured = _measure(root)
        if measured is None:
            unavailable.append(location)
            continue

        device, usage = measured
        disk = next((d for d in disks if _same_disk(d, device, usage)), None)
        if disk is None:
            disk = {
                "device": device,
                "total": usage.total,
                "used": usage.used,
                "free": usage.free,
                "low": is_low(usage.total, usage.free),
                "locations": [],
            }
            disks.append(disk)
        disk["locations"].append(location)

    for disk in disks:
        del disk["device"]
    return {
        "disks": disks,
        "unavailable": unavailable,
        "low_space_bytes": LOW_SPACE_BYTES,
        "low_space_ratio": LOW_SPACE_RATIO,
    }


def _cached_disks():
    key = tuple(str(root) for _, _, root in paths.download_roots())
    with _cache_lock:
        fresh = time.monotonic() - _cache["at"] < CACHE_SECONDS
        if fresh and _cache["key"] == key:
            return _cache["value"]

    value = _collect()
    with _cache_lock:
        _cache.update(key=key, at=time.monotonic(), value=value)
    return value


def summary(refresh=False):
    """Every download disk with its usage and the share each location takes.

    `refresh` re-reads the disks and measures every folder again; until that
    is done the last known sizes come back marked as pending. A refresh within
    a minute of the last one is turned down, which `refresh_accepted` says.
    """
    result = {}
    if refresh:
        wait = refresh_wait_seconds()
        result["refresh_accepted"] = wait == 0
        if wait:
            result["refresh_retry_seconds"] = wait
        else:
            logger.info("Storage refresh requested")
            _expire()
    collected = _cached_disks()
    disks = [
        {**disk, "locations": [dict(location) for location in disk["locations"]]}
        for disk in collected["disks"]
    ]
    _add_sizes(disks)
    return {
        **collected,
        "disks": disks,
        "sizes_waiting_for_downloads": sizes_waiting(),
        "measured_at": _oldest_measurement(disks),
        **result,
    }


def refresh_wait_seconds():
    """0 and the refresh counts as done now, or the seconds until one is allowed."""
    global _last_refresh
    now = time.monotonic()
    with _sizes_lock:
        if _last_refresh is not None:
            left = REFRESH_MIN_SECONDS - (now - _last_refresh)
            if left > 0:
                return max(1, round(left))
        _last_refresh = now
    return 0


def _oldest_measurement(disks):
    """Unix time of the oldest size on the card, or None before the first one.

    That is how current the card is as a whole.
    """
    keys = [
        location.get("size_key") for disk in disks for location in disk["locations"]
    ]
    with _sizes_lock:
        times = [_measured_at[key] for key in keys if key in _measured_at]
    for disk in disks:
        for location in disk["locations"]:
            location.pop("size_key", None)
    return round(min(times)) if times else None


def _expire():
    with _cache_lock:
        _cache.update(at=0.0)
    with _sizes_lock:
        for key, (size, _) in _sizes.items():
            _sizes[key] = (size, 0.0)


def clear_cache():
    global _last_refresh
    with _cache_lock:
        _cache.update(key=None, at=0.0, value=None)
    with _sizes_lock:
        _sizes.clear()
        _measured_at.clear()
        _last_refresh = None


def free_bytes(path):
    """Free space on the disk holding `path`, or None when it cannot be read."""
    measured = _measure(path)
    return measured[1].free if measured else None


# ---------------------------------------------------------------------------
# Size of each location
# ---------------------------------------------------------------------------
def _real_path(path):
    return Path(os.path.normcase(Path(path).resolve()))


def _add_sizes(disks):
    """Fill in `size`, `size_pending` and `share` per location and `other` per disk.

    A location inside another one is measured on its own and left out of the
    outer one, so the shares on a disk never add up to more than once.
    """
    locations = [location for disk in disks for location in disk["locations"]]
    real = {location["path"]: _real_path(location["path"]) for location in locations}

    for location in locations:
        root = real[location["path"]]
        nested = sorted(
            {
                str(other)
                for other in real.values()
                if other != root and other.is_relative_to(root)
            }
        )
        size, pending = (
            location_size(root, nested) if location["exists"] else (0, False)
        )
        location.update(size=size, size_pending=pending, share=None)
        if location["exists"]:
            location["size_key"] = _size_key(root, nested)

    for disk in disks:
        distinct = {}
        for location in disk["locations"]:
            if location["size"] is not None and disk["total"]:
                location["share"] = round(location["size"] / disk["total"], 4)
            distinct.setdefault(real[location["path"]], location)

        if any(location["size_pending"] for location in distinct.values()):
            disk["other"] = None
        else:
            measured = sum(location["size"] or 0 for location in distinct.values())
            disk["other"] = max(0, disk["used"] - measured)


def location_size(root, nested=()):
    """(bytes or None, pending) for `root` without the `nested` folders below it.

    A missing or outdated size is queued for the background walker; until that
    is done the last known size, if any, comes back with pending set.
    """
    key = _size_key(root, nested)
    with _sizes_lock:
        cached = _sizes.get(key)
        if cached and time.monotonic() - cached[1] < SIZE_CACHE_SECONDS:
            return cached[0], False
        if key not in _size_queue:
            _size_queue.append(key)
        _start_walker()
        return (cached[0] if cached else None), True


def _size_key(root, nested):
    return str(root), tuple(nested)


def _start_walker():
    global _walker
    if _walker is None:
        _walker = threading.Thread(
            target=_walk_queue, name="storage-sizes", daemon=True
        )
        _walker.start()


class WalkStopped(Exception):
    """A download started while a folder was being walked."""


def downloads_running():
    try:
        return db.get_running() is not None
    except Exception:
        logger.debug("Could not read the queue state", exc_info=True)
        return False


def _busy_check():
    """A `should_stop` for folder_usage that asks the queue at most every few seconds."""
    checked = [time.monotonic()]

    def should_stop():
        now = time.monotonic()
        if now - checked[0] < BUSY_CHECK_SECONDS:
            return False
        checked[0] = now
        return downloads_running()

    return should_stop


def _wait_until_idle():
    global _walker_waiting
    with _sizes_lock:
        _walker_waiting = True
    try:
        while downloads_running():
            time.sleep(IDLE_CHECK_SECONDS)
    finally:
        with _sizes_lock:
            _walker_waiting = False


def _lower_priority():
    """Let the walking thread yield CPU and, by default, disk time to the rest.

    Linux applies nice to the thread whose id is given, not the whole process,
    and the CFQ and BFQ schedulers derive a thread's I/O priority from it.
    """
    if sys.platform != "linux":
        return
    try:
        os.setpriority(os.PRIO_PROCESS, threading.get_native_id(), 19)
    except (OSError, AttributeError):
        logger.debug("Could not lower the priority of the size walk", exc_info=True)


def _walk_queue():
    """Walk the queued locations one at a time, so no disk is walked twice at once."""
    global _walker
    _lower_priority()
    while True:
        with _sizes_lock:
            if not _size_queue:
                _walker = None
                return
            key = _size_queue[0]

        root, nested = key
        if downloads_running():
            logger.info(
                "Storage size %s: postponed until the running downloads are done",
                root,
            )
            _wait_until_idle()

        started = time.monotonic()
        try:
            size, files = folder_usage(root, skip=nested, should_stop=_busy_check())
        except WalkStopped:
            logger.info(
                "Storage size %s: stopped for a running download, "
                "keeping the last size until it is done",
                root,
            )
            _wait_until_idle()
            continue
        except Exception:
            logger.warning("Could not measure the size of %s", root, exc_info=True)
            size = None
        else:
            logger.info(
                "Storage size %s: %.2f GB in %.1f s (%d files)",
                root,
                size / 1024**3,
                time.monotonic() - started,
                files,
            )

        with _sizes_lock:
            _sizes[key] = (size, time.monotonic())
            if size is not None:
                _measured_at[key] = time.time()
            if key in _size_queue:
                _size_queue.remove(key)


def sizes_waiting():
    """Whether the size walk is held back until the running downloads are done."""
    with _sizes_lock:
        return _walker_waiting


def wait_for_sizes(timeout=None):
    """Block until the background walker has nothing left to measure."""
    with _sizes_lock:
        walker = _walker
    if walker is not None:
        walker.join(timeout)


def folder_size(root, skip=()):
    """Bytes in the regular files below `root`, like `du -sx --apparent-size`."""
    return folder_usage(root, skip)[0]


def folder_usage(root, skip=(), should_stop=None):
    """(bytes, files) for the regular files below `root`.

    Symlinks are not followed, filesystems mounted inside are left out, a hard
    linked file counts once and the folders in `skip` are not entered. Folders
    that cannot be read are skipped. Every few folders the walk rests briefly
    and raises WalkStopped once `should_stop` says so.
    """
    root = str(root)
    skip = {os.path.normcase(path) for path in skip}
    try:
        device = os.lstat(root).st_dev
    except OSError:
        return 0, 0

    total = 0
    files = 0
    seen = set()
    folders = [root]
    walked = 0
    while folders:
        walked += 1
        if walked % WALK_PAUSE_EVERY == 0:
            if should_stop is not None and should_stop():
                raise WalkStopped(root)
            time.sleep(WALK_PAUSE_SECONDS)
        for entry in _entries(folders.pop()):
            try:
                if entry.is_dir(follow_symlinks=False):
                    if os.path.normcase(entry.path) in skip:
                        continue
                    if os.lstat(entry.path).st_dev == device:
                        folders.append(entry.path)
                elif entry.is_file(follow_symlinks=False):
                    info = entry.stat(follow_symlinks=False)
                    if info.st_nlink != 1:
                        # On Windows the cached entry carries no link count or inode
                        info = os.lstat(entry.path)
                        inode = (info.st_dev, info.st_ino)
                        if info.st_nlink > 1 and inode in seen:
                            continue
                        seen.add(inode)
                    total += info.st_size
                    files += 1
            except OSError as exc:
                logger.debug("Skipping %s: %s", entry.path, exc)
    return total, files


def _entries(folder):
    try:
        with os.scandir(folder) as entries:
            yield from entries
    except OSError as exc:
        logger.debug("Skipping unreadable folder %s: %s", folder, exc)
