"""Pausing all downloads at once."""

from flask import abort, jsonify, request

from ...models.common.download_control import download_pause, max_download_rate
from ..settings_store import download_controls_enabled

AUTO_RESUME_MINUTES = (15, 30, 60)


def register(bp):
    bp.add_url_rule("/downloads/state", view_func=downloads_state)
    bp.add_url_rule("/downloads/pause", view_func=pause_downloads, methods=["POST"])
    bp.add_url_rule("/downloads/resume", view_func=resume_downloads, methods=["POST"])


def controls_state():
    """What the queue page and the download card need, or None when switched off."""
    if not download_controls_enabled():
        return None
    return {**download_pause.state(), "max_download_rate": max_download_rate()}


def _enabled_state():
    state = controls_state()
    if state is None:
        abort(404)
    return state


def downloads_state():
    return jsonify(_enabled_state())


def pause_downloads():
    _enabled_state()
    minutes = (request.get_json(silent=True) or {}).get("minutes")
    if minutes is not None and minutes not in AUTO_RESUME_MINUTES:
        return jsonify(
            {"error": f"minutes must be one of {list(AUTO_RESUME_MINUTES)} or null"}
        ), 400
    download_pause.pause(minutes)
    return jsonify(_enabled_state())


def resume_downloads():
    _enabled_state()
    download_pause.resume()
    return jsonify(_enabled_state())
