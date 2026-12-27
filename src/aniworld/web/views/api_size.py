"""Estimated download size of an episode or film."""

from flask import abort, jsonify, request

from .. import size_estimate
from ..settings_store import size_estimate_enabled


def register(bp):
    bp.add_url_rule("/download-size", view_func=download_size)


def download_size():
    if not size_estimate_enabled():
        abort(404)
    url = request.args.get("url", "").strip()
    if not url:
        return jsonify({"error": "url is required"}), 400
    try:
        result = size_estimate.estimate(
            url, request.args.get("language", ""), request.args.get("provider", "")
        )
    except Exception as exc:
        return jsonify({"error": str(exc)[:200]}), 502
    return jsonify(result)
