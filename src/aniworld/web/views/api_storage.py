"""Disk space of the download locations, for the Library storage card."""

from flask import abort, jsonify, request

from .. import storage
from ..settings_store import library_storage_enabled


def register(bp):
    bp.add_url_rule("/storage", view_func=library_storage)


def library_storage():
    if not library_storage_enabled():
        abort(404)
    return jsonify(storage.summary(refresh=request.args.get("refresh") == "1"))
