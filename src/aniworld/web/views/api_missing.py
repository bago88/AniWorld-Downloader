"""Endpoints of the missing episodes page."""

from flask import abort, jsonify, request

from .. import missing
from ..settings_store import missing_page_enabled


def register(bp):
    bp.add_url_rule("/missing", view_func=missing_overview)
    bp.add_url_rule("/missing/status", view_func=missing_status)
    bp.add_url_rule("/missing/scan", view_func=missing_scan, methods=["POST"])
    bp.add_url_rule("/missing/queue", view_func=missing_queue, methods=["POST"])
    bp.add_url_rule(
        "/missing/ignore", view_func=missing_ignore, methods=["POST", "DELETE"]
    )
    bp.add_url_rule("/missing/link", view_func=missing_link, methods=["POST"])


def _guard():
    if not missing_page_enabled():
        abort(404)


def _body():
    data = request.get_json(silent=True)
    return data if isinstance(data, dict) else {}


def _error(exc):
    return jsonify({"error": str(exc)}), exc.status


def missing_overview():
    _guard()
    return jsonify(missing.overview())


def missing_status():
    _guard()
    return jsonify(missing.scan_status())


def missing_scan():
    """Check stale series, every series ({"all": true}) or one ({"key": ...})."""
    _guard()
    data = _body()
    key = data.get("key")
    if key:
        return jsonify(missing.request_scan(keys={key}, stale_only=False))
    return jsonify(missing.request_scan(stale_only=not data.get("all")))


def missing_queue():
    _guard()
    data = _body()
    key, language = data.get("key"), data.get("language")
    if not isinstance(key, str) or not isinstance(language, str) or not language:
        return jsonify({"error": "key and language are required"}), 400

    from ..auth import current_username

    try:
        return jsonify(missing.queue_missing(key, language, current_username()))
    except missing.MissingError as exc:
        return _error(exc)


def missing_ignore():
    _guard()
    data = _body()
    folder, season = data.get("folder"), data.get("season")
    if not folder or not isinstance(season, int):
        return jsonify({"error": "folder and season are required"}), 400
    if request.method == "DELETE":
        missing.unignore_season(folder, season)
    else:
        missing.ignore_season(folder, season, str(data.get("reason") or ""))
    return jsonify({"ok": True})


def missing_link():
    _guard()
    data = _body()
    key = data.get("key")
    if not key:
        return jsonify({"error": "key is required"}), 400
    try:
        return jsonify({"series_url": missing.set_link(key, data.get("url"))})
    except missing.MissingError as exc:
        return _error(exc)
