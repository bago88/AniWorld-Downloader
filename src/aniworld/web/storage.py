"""Used and free space on the disks the downloads land on.

The default download path and every custom path are measured, and paths that
share a filesystem are reported as one disk so a single drive is never counted
twice. A path that does not exist yet is measured through its nearest existing
parent, which is the disk the first download will create it on.
"""

import os
import shutil
import threading
import time
from pathlib import Path

from ..logger import get_logger
from . import paths

logger = get_logger(__name__)

CACHE_SECONDS = 10

# A disk counts as running low below either of these
LOW_SPACE_RATIO = 0.05
LOW_SPACE_BYTES = 10 * 1024**3

# The worker will not start a download with less than this left on its disk
MIN_FREE_TO_START = 1024**3

_cache_lock = threading.Lock()
_cache = {"key": None, "at": 0.0, "value": None}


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


def summary():
    """Every download disk with its usage, cached for a few seconds."""
    key = tuple(str(root) for _, _, root in paths.download_roots())
    with _cache_lock:
        fresh = time.monotonic() - _cache["at"] < CACHE_SECONDS
        if fresh and _cache["key"] == key:
            return _cache["value"]

    value = _collect()
    with _cache_lock:
        _cache.update(key=key, at=time.monotonic(), value=value)
    return value


def clear_cache():
    with _cache_lock:
        _cache.update(key=None, at=0.0, value=None)


def free_bytes(path):
    """Free space on the disk holding `path`, or None when it cannot be read."""
    measured = _measure(path)
    return measured[1].free if measured else None
