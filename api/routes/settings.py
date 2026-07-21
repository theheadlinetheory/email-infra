"""Warmup settings API (production Flask) — thin wrapper over the framework-agnostic
handlers in routes/settings.py so local dev (dashboard.py) and prod share one implementation.
"""
from flask import Blueprint, request, jsonify, make_response
from api.helpers import _check_auth, _cors
from routes.settings import api_get_warmup_settings, api_save_warmup_settings

settings_bp = Blueprint("settings", __name__)


@settings_bp.route("/api/warmup-settings", methods=["GET", "POST", "OPTIONS"])
def warmup_settings():
    if request.method == "OPTIONS":
        return _cors(make_response("", 200))
    if not _check_auth():
        return _cors(jsonify({"error": "Unauthorized"})), 401
    if request.method == "GET":
        return _cors(jsonify(api_get_warmup_settings()))
    body = request.get_json(silent=True) or {}
    result = api_save_warmup_settings(body)
    return _cors(jsonify(result)), (400 if "error" in result else 200)
