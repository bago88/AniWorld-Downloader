"""Estimated time left for the running download and the whole queue.

Opt-in with ANIWORLD_QUEUE_ETA=1. The estimate is the median time the last
downloaded episodes took, preferably from the same provider, times the
episodes still to go, shared out over the parallel episode slots. Episodes
that were already on disk never download anything and are not counted.
"""

import math
import statistics
import threading
import time

from ..logger import get_logger
from . import db

logger = get_logger(__name__)

# How many of the newest episodes the median looks at.
SAMPLE_SIZE = 20
# Fewer finished episodes than this give no estimate at all.
MIN_SAMPLES = 3
# The share of an episode spent joining its files after the download.
JOIN_SHARE = 0.05


def typical_seconds(samples, provider):
    """Median episode time for `provider`, or over every provider as a fallback.

    `samples` are (provider, seconds) pairs, newest first.
    """
    same = [seconds for name, seconds in samples if name == provider][:SAMPLE_SIZE]
    if len(same) >= MIN_SAMPLES:
        return statistics.median(same)
    every = [seconds for _, seconds in samples][:SAMPLE_SIZE]
    if len(every) >= MIN_SAMPLES:
        return statistics.median(every)
    return None


def episodes_left(item, progress=None):
    """Episodes of the item still to go, counting the running ones in part."""
    total = item.get("total_episodes") or 0
    if item.get("status") != "running":
        return float(total)
    done = item.get("current_episode") or 0
    in_flight = 0.0
    progress = progress or {}
    if progress.get("active"):
        # the merged percent adds up the slots, one episode per 100
        episodes = (progress.get("percent") or 0) / 100
        if progress.get("phase") == "joining":
            in_flight = episodes * (1 - JOIN_SHARE / 2)
        else:
            in_flight = episodes * (1 - JOIN_SHARE)
    return max(total - done - in_flight, 0.0)


def seconds_for(episodes, typical, parallel):
    """Time for `episodes` when up to `parallel` of them run at once."""
    if episodes <= 0:
        return 0
    slots = max(1, min(parallel, math.ceil(episodes)))
    return round(episodes * typical / slots)


def estimate(items, progress_by_item, samples, parallel):
    """Seconds left per running item and for the whole queue.

    Returns ({item id: seconds}, {"seconds": n, "episodes": n}), or the total
    as None while too few episodes have finished to tell.
    """
    per_item = {}
    total_seconds = 0.0
    total_episodes = 0.0
    for item in items:
        typical = typical_seconds(samples, item.get("provider"))
        if typical is None:
            return {}, None
        left = episodes_left(item, progress_by_item.get(item["id"]))
        if item.get("status") == "running":
            per_item[item["id"]] = seconds_for(left, typical, parallel)
        total_seconds += left * typical
        total_episodes += left
    if not total_episodes:
        return per_item, {"seconds": 0, "episodes": 0}
    slots = max(1, min(parallel, math.ceil(total_episodes)))
    return per_item, {
        "seconds": round(total_seconds / slots),
        "episodes": math.ceil(total_episodes),
    }


def queue_estimate(progress_by_item, parallel):
    """estimate() over the queue as it stands in the database."""
    return estimate(
        db.active_queue_items(),
        progress_by_item,
        db.recent_episode_durations(),
        parallel,
    )


# ---------------------------------------------------------------------------
# Measuring, so later estimates have something to go on
# ---------------------------------------------------------------------------
_started = {}
_started_lock = threading.Lock()


def record_episode(provider, seconds):
    try:
        db.record_episode_duration(provider, seconds)
    except Exception:
        logger.exception("Could not record the episode download time")


def item_started(item, parallel):
    """Remember what the item was expected to take, for the log on its end."""
    try:
        typical = typical_seconds(db.recent_episode_durations(), item.get("provider"))
    except Exception:
        logger.exception("Could not read the episode download times")
        typical = None
    episodes = float(item.get("total_episodes") or 0)
    expected = None if typical is None else seconds_for(episodes, typical, parallel)
    with _started_lock:
        _started[item["id"]] = (time.monotonic(), expected)


def item_finished(item_id, log=True):
    """Log how the estimate made at the start compares to the real time."""
    with _started_lock:
        started = _started.pop(item_id, None)
    if not log or started is None or started[1] is None:
        return
    began, expected = started
    logger.info(
        "ETA check item %s: estimated %.0f min at start, took %.0f min",
        item_id,
        expected / 60,
        (time.monotonic() - began) / 60,
    )
