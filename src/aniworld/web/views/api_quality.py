"""Endpoints of the quality page."""

from flask import abort, jsonify, request

from .. import quality
from ..settings_store import quality_page_enabled


def register(bp):
    bp.add_url_rule("/quality", view_func=quality_overview)
    bp.add_url_rule("/quality/status", view_func=quality_status)
    bp.add_url_rule("/quality/scan", view_func=quality_scan, methods=["POST"])
    bp.add_url_rule("/quality/check", view_func=quality_check, methods=["POST"])
    bp.add_url_rule("/quality/upgrade", view_func=quality_upgrade, methods=["POST"])
    bp.add_url_rule(
        "/quality/ignore", view_func=quality_ignore, methods=["POST", "DELETE"]
    )


def _guard():
    if not quality_page_enabled():
        abort(404)


def _body():
    data = request.get_json(silent=True)
    return data if isinstance(data, dict) else {}


def _error(exc):
    return jsonify({"error": str(exc)}), exc.status


def _status():
    return {"scan": quality.scan_status(), "checks": quality.checks_status()}


def quality_overview():
    _guard()
    return jsonify(quality.overview())


def quality_status():
    _guard()
    return jsonify(_status())


def quality_scan():
    """Scan when the last scan is old, or right away with {"force": true}."""
    _guard()
    quality.request_scan(force=bool(_body().get("force")))
    return jsonify(_status())


def quality_check():
    _guard()
    files = _body().get("paths")
    if not isinstance(files, list) or not files:
        return jsonify({"error": "paths is required"}), 400
    try:
        quality.request_checks(files)
    except quality.QualityError as exc:
        return _error(exc)
    return jsonify(_status())


def quality_upgrade():
    _guard()
    path = _body().get("path")
    if not isinstance(path, str) or not path:
        return jsonify({"error": "path is required"}), 400

    from ..auth import current_username

    try:
        return jsonify(quality.queue_upgrade(path, current_username()))
    except quality.QualityError as exc:
        return _error(exc)


def quality_ignore():
    _guard()
    key = _body().get("key")
    if not isinstance(key, str) or not key:
        return jsonify({"error": "key is required"}), 400
    if request.method == "DELETE":
        quality.unignore(key)
        return jsonify({"ok": True})
    try:
        quality.ignore(key)
    except quality.QualityError as exc:
        return _error(exc)
    return jsonify({"ok": True})
