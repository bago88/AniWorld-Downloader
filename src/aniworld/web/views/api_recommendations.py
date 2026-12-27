"""Endpoints of the recommendations page."""

from flask import abort, jsonify, request

from .. import recommendations
from ..settings_store import recommendations_enabled


def register(bp):
    bp.add_url_rule("/recommendations", view_func=recommendations_overview)
    bp.add_url_rule("/recommendations/status", view_func=recommendations_status)
    bp.add_url_rule(
        "/recommendations/scan", view_func=recommendations_scan, methods=["POST"]
    )
    bp.add_url_rule(
        "/recommendations/queue", view_func=recommendations_queue, methods=["POST"]
    )
    bp.add_url_rule(
        "/recommendations/dismiss",
        view_func=recommendations_dismiss,
        methods=["POST", "DELETE"],
    )


def _guard():
    if not recommendations_enabled():
        abort(404)


def _body():
    data = request.get_json(silent=True)
    return data if isinstance(data, dict) else {}


def _error(exc):
    return jsonify({"error": str(exc)}), exc.status


def recommendations_overview():
    _guard()
    return jsonify(recommendations.overview())


def recommendations_status():
    _guard()
    return jsonify(recommendations.scan_status())


def recommendations_scan():
    """Look for recommendations again: when stale, or right away with {"force": true}."""
    _guard()
    recommendations.request_scan(force=bool(_body().get("force")))
    return jsonify(recommendations.scan_status())


def recommendations_queue():
    _guard()
    data = _body()
    url, language = data.get("url"), data.get("language")
    if not isinstance(url, str) or not isinstance(language, str) or not language:
        return jsonify({"error": "url and language are required"}), 400

    from ..auth import current_username

    try:
        return jsonify(recommendations.queue_series(url, language, current_username()))
    except recommendations.RecommendationError as exc:
        return _error(exc)


def recommendations_dismiss():
    _guard()
    url = _body().get("url")
    if not isinstance(url, str) or not url:
        return jsonify({"error": "url is required"}), 400
    try:
        if request.method == "DELETE":
            recommendations.undismiss(url)
        else:
            recommendations.dismiss(url)
    except recommendations.RecommendationError as exc:
        return _error(exc)
    return jsonify({"ok": True})
