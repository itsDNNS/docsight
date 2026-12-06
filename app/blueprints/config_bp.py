"""Configuration and API token management routes."""

from app.runtime import current_runtime
from app.tz import localize_timestamps, get_tz_name
import logging
import os
from zoneinfo import ZoneInfo

from flask import Blueprint, request, jsonify
from werkzeug.security import generate_password_hash

from app.web_auth import (
    require_auth, _admin_password_matches, _open_without_password,
    _invalidate_admin_sessions, _secret_values_match, _get_client_ip,
)
from app.config import (
    PASSWORD_MASK,
    POLL_MAX,
    POLL_MIN,
    parse_config_int,
)
from app.doctor import build_report
from app.modules.bqm.auth import is_share_url

audit_log = logging.getLogger("docsis.audit")
log = logging.getLogger("docsis.web")

config_bp = Blueprint("config_bp", __name__)


def run_bqm_initial_fetch(config_manager=None, storage=None):
    """Lazy wrapper to avoid importing optional BQM routes during blueprint setup."""
    from app.modules.bqm.routes import run_bqm_initial_fetch as _run_bqm_initial_fetch

    return _run_bqm_initial_fetch(config_manager, storage)


@config_bp.route("/api/config", methods=["POST"])
@require_auth(session_only=True)
def api_config():
    """Save configuration."""
    _config_manager = current_runtime().config_manager
    try:
        data = request.get_json(silent=True)
        if not isinstance(data, dict) or not data:
            return jsonify({"success": False, "error": "No data"}), 400
        if "modem_type" in data and data["modem_type"] != _config_manager.get("modem_type"):
            registry = current_runtime().driver_registry
            key = data["modem_type"]
            if not isinstance(key, str) or not (registry.has_driver(key) or key == "demo"):
                return jsonify({"success": False, "error": "Unavailable modem type"}), 400
        previous_admin_password = _config_manager.get("admin_password", "")
        admin_password_requested = "admin_password" in data
        if admin_password_requested and not isinstance(data["admin_password"], (str, type(None))):
            return jsonify({"success": False, "error": "admin_password must be text"}), 400
        if admin_password_requested and (
            data["admin_password"] == PASSWORD_MASK
            or _admin_password_matches(previous_admin_password, data["admin_password"])
        ):
            del data["admin_password"]
        elif admin_password_requested and not data["admin_password"] and not _open_without_password():
            return jsonify({
                "success": False,
                "error": "DOCSight needs an admin password. To run without one, set AUTH_DISABLED=true.",
            }), 400
        elif admin_password_requested and data["admin_password"]:
            # Hashed here: save() would keep a password that starts like a hash ("scrypt:...") as it is.
            data["admin_password"] = generate_password_hash(str(data["admin_password"]))
        # Validate timezone if provided
        if "timezone" in data and data["timezone"]:
            try:
                ZoneInfo(data["timezone"])
            except Exception:
                return jsonify({"success": False, "error": "Invalid timezone"}), 400
        # Clamp poll_interval to allowed range
        if "poll_interval" in data:
            try:
                pi = parse_config_int(data["poll_interval"])
                data["poll_interval"] = max(POLL_MIN, min(POLL_MAX, pi))
            except (ValueError, TypeError, OverflowError):
                pass  # validation_error() rejects it with a 400
        previous_bqm_url = (_config_manager.get("bqm_url") or "").strip()
        if error := _config_manager.validation_error(data):
            return jsonify({"success": False, "error": error}), 400
        # Only a password still in the request after the mask and unchanged values are dropped is a change.
        new_admin_password = "admin_password" in data
        # A login must not upgrade or bind the old password between saving and invalidating.
        with current_runtime().auth_state_lock:
            _config_manager.save(data)
            effective_admin_password = _config_manager.get("admin_password", "")
            admin_password_changed = (
                new_admin_password
                and not _secret_values_match(previous_admin_password, effective_admin_password)
            )
            if admin_password_changed:
                _invalidate_admin_sessions()
        # Read back after save(), which has validated the submitted URL.
        requested_bqm_url = (_config_manager.get("bqm_url") or "").strip()
        should_fetch_bqm = (
            bool(requested_bqm_url)
            and requested_bqm_url != previous_bqm_url
            and is_share_url(requested_bqm_url, csv_only=True)
        )
        audit_log.info("Config changed: ip=%s", _get_client_ip())
        _on_config_changed = current_runtime().on_config_changed
        if _on_config_changed:
            _on_config_changed()
        response = {"success": True}
        if should_fetch_bqm:
            response["bqm_initial_fetch"] = run_bqm_initial_fetch(_config_manager, current_runtime().storage)
        return jsonify(response)
    except Exception:
        log.exception("Config save failed")
        return jsonify({"success": False, "error": "Saving failed. See the DOCSight log for details."}), 500


@config_bp.route("/api/doctor")
@require_auth(session_only=True)
def api_doctor():
    """Download the redacted doctor report, the same one `python -m app.doctor --json` prints."""
    report = build_report(data_dir=current_runtime().config_manager.data_dir)
    response = jsonify(report)
    response.headers["Content-Disposition"] = f"attachment; filename=docsight-doctor-{report['generated_at'][:10]}.json"
    response.headers["Cache-Control"] = "no-store"
    return response


# ── API Token Management ──

@config_bp.route("/api/tokens", methods=["GET"])
@require_auth(session_only=True)
def api_tokens_list():
    """List all API tokens (without hashes)."""
    _storage = current_runtime().storage
    if not _storage:
        return jsonify({"error": "Storage not available"}), 500
    tokens = _storage.get_api_tokens()
    localize_timestamps(tokens, get_tz_name(current_runtime().config_manager))
    return jsonify({"tokens": tokens})


@config_bp.route("/api/tokens", methods=["POST"])
@require_auth(session_only=True)
def api_tokens_create():
    """Create a new API token. Session-only (no token auth)."""
    _storage = current_runtime().storage
    if not _storage:
        return jsonify({"error": "Storage not available"}), 500
    data = request.get_json(silent=True)
    name = data.get("name") if isinstance(data, dict) else None
    name = name.strip() if isinstance(name, str) else ""
    if not name:
        return jsonify({"error": "Token name is required"}), 400
    token_id, plaintext = _storage.create_api_token(name)
    audit_log.info("API token created: id=%s name=%s ip=%s", token_id, name, _get_client_ip())
    return jsonify({"id": token_id, "token": plaintext, "name": name}), 201


@config_bp.route("/api/tokens/<int:token_id>", methods=["DELETE"])
@require_auth(session_only=True)
def api_tokens_revoke(token_id):
    """Revoke an API token. Session-only (no token auth)."""
    _storage = current_runtime().storage
    if not _storage:
        return jsonify({"error": "Storage not available"}), 500
    revoked = _storage.revoke_api_token(token_id)
    if not revoked:
        return jsonify({"error": "Token not found or already revoked"}), 404
    audit_log.info("API token revoked: id=%s ip=%s", token_id, _get_client_ip())
    return jsonify({"success": True})


@config_bp.route("/api/demo/start", methods=["POST"])
@require_auth(session_only=True)
def api_demo_start():
    """Activate the local demo collector on an unconfigured instance."""
    if not request.is_json:
        return jsonify({
            "success": False,
            "demo_mode": False,
            "status": "invalid_request",
        }), 415
    _config_manager = current_runtime().config_manager
    if _config_manager.is_demo_mode():
        return jsonify({
            "success": True,
            "demo_mode": True,
            "status": "active",
        })
    if _config_manager.is_configured():
        return jsonify({
            "success": False,
            "demo_mode": False,
            "status": "live_configured",
        }), 409

    _on_config_changed = current_runtime().on_config_changed
    activated = False
    try:
        _config_manager.save({"demo_mode": True})
        if not _config_manager.is_demo_mode():  # DEMO_MODE=false in the environment keeps it off
            return jsonify({"success": False, "demo_mode": False, "status": "disabled"}), 409
        activated = True
        audit_log.info("Demo started: ip=%s", _get_client_ip())
        if _on_config_changed:
            _on_config_changed()
        return jsonify({
            "success": True,
            "demo_mode": True,
            "status": "active",
        })
    except Exception as e:
        log.error("Demo start failed: %s", e)
        if activated:
            try:
                _config_manager.save({"demo_mode": False})
                if _on_config_changed:
                    _on_config_changed()
            except Exception:
                log.exception("Failed to roll back Demo Mode activation")
        return jsonify({
            "success": False,
            "demo_mode": _config_manager.is_demo_mode(),
            "status": "error",
        }), 500


@config_bp.route("/api/demo/migrate", methods=["POST"])
@require_auth
def api_demo_migrate():
    """Switch from demo to live mode. Removes demo data, keeps user data."""
    _config_manager = current_runtime().config_manager
    _storage = current_runtime().storage
    if not _config_manager.is_demo_mode():
        return jsonify({"success": False, "error": "Not in demo mode"}), 400
    if _config_manager.is_demo_mode_forced():
        return jsonify({
            "success": False,
            "error": "demo_mode_forced",
            "locked": True,
        }), 409
    if not _storage:
        return jsonify({"success": False, "error": "Storage not initialized"}), 500
    data = request.get_json(silent=True) or {}
    next_choice = data.get("next", "exit") if isinstance(data, dict) else None
    next_paths = {
        "connect": "/setup?connect=1",
        "exit": "/setup",
    }
    if not isinstance(next_choice, str) or next_choice not in next_paths:
        return jsonify({"success": False, "error": "Invalid next path"}), 400
    # Until its first poll is stored, the demo is seeding and would write after the purge.
    if getattr(current_runtime().modem_collector, "seeding", False):
        return jsonify({"success": False, "error": "demo_loading"}), 409
    try:
        purged = _storage.purge_demo_data()
        # Purge demo traceroute traces from Connection Monitor
        from app.modules.connection_monitor.storage import ConnectionMonitorStorage
        cm_db_path = os.path.join(_config_manager.data_dir, "connection_monitor.db")
        if os.path.exists(cm_db_path):
            cm_storage = ConnectionMonitorStorage(cm_db_path)
            cm_storage.purge_demo_targets()
            cm_storage.purge_demo_traces()
        _config_manager.save({"demo_mode": False})
        current_runtime().modem_collector = None  # a later manual poll must not run the stopped demo
        _storage.max_days = _config_manager.get("history_days", 7)
        audit_log.info("Demo migration: ip=%s purged=%d rows", _get_client_ip(), purged)
        _on_config_changed = current_runtime().on_config_changed
        if _on_config_changed:
            _on_config_changed()
        return jsonify({
            "success": True,
            "purged": purged,
            "next": next_paths[next_choice],
        })
    except Exception:
        log.exception("Demo migration failed")
        return jsonify({"success": False, "error": "Demo migration failed. See the DOCSight log for details."}), 500
