"""Speedtest module routes."""

import logging
import threading
import time

import requests
from flask import Blueprint, request, jsonify

from app.web_auth import require_auth
from app.web_locale import get_lang
from app.runtime import core_derived_storage, current_runtime
from app.i18n import get_translations
from app.storage.sqlite import open_read

from .client import RUN_ACCEPTED, SpeedtestClient, public_error
from .storage import SpeedtestStorage

log = logging.getLogger("docsis.web.speedtest")

bp = Blueprint("speedtest_module", __name__)

_TRIGGER_COOLDOWN = 60  # seconds


def _get_speedtest_storage():
    return core_derived_storage(SpeedtestStorage)


def _classify_speed(actual, booked):
    """Classify speed as good/warn/poor based on ratio to booked speed."""
    if actual is None or not booked or booked <= 0:
        return None
    ratio = actual / booked
    if ratio >= 0.8:
        return "good"
    elif ratio >= 0.5:
        return "warn"
    return "poor"


def _enrich_speedtest(result):
    """Add speed_health, download_class, upload_class to a speedtest result."""
    _config_manager = current_runtime().config_manager
    booked_dl = _config_manager.get("booked_download", 0)
    booked_ul = _config_manager.get("booked_upload", 0)
    if not booked_dl or not booked_ul:
        conn_info = current_runtime().get_state().get("connection_info") or {}
        if not booked_dl:
            booked_dl = conn_info.get("max_downstream_kbps", 0) // 1000 if conn_info.get("max_downstream_kbps") else 0
        if not booked_ul:
            booked_ul = conn_info.get("max_upstream_kbps", 0) // 1000 if conn_info.get("max_upstream_kbps") else 0
    dl = result.get("download_mbps")
    ul = result.get("upload_mbps")
    dl_class = _classify_speed(dl, booked_dl)
    ul_class = _classify_speed(ul, booked_ul)
    # speed_health is the worse of the two, unknown when either direction failed
    if dl is None or ul is None:
        speed_health = None
    elif dl_class and ul_class:
        order = {"poor": 0, "warn": 1, "good": 2}
        speed_health = dl_class if order.get(dl_class, 2) <= order.get(ul_class, 2) else ul_class
    else:
        speed_health = dl_class or ul_class
    result["download_class"] = dl_class
    result["upload_class"] = ul_class
    result["speed_health"] = speed_health
    return result


def _annotate_smart_capture(results, db_path):
    """Annotate speedtest results with smart_capture flag."""
    try:
        with open_read(db_path) as conn:
            rows = conn.execute(
                "SELECT linked_result_id FROM smart_capture_executions "
                "WHERE status = 'completed' AND linked_result_id IS NOT NULL"
            ).fetchall()
            sc_ids = {r[0] for r in rows}
        for r in results:
            r["smart_capture"] = r.get("id") in sc_ids
    except Exception as exc:
        log.warning("Smart Capture annotation failed (%s)", type(exc).__name__)
        for r in results:
            r["smart_capture"] = False


@bp.route("/api/speedtest")
@require_auth
def api_speedtest():
    """Return speedtest results from local cache, with delta fetch from STT."""
    _config_manager = current_runtime().config_manager
    ss = _get_speedtest_storage()
    if not _config_manager.is_speedtest_configured():
        return jsonify([])
    count = request.args.get("count", 2000, type=int)
    count = max(1, min(count, 5000))
    demo = _config_manager.is_demo_mode()  # demo mode shows the seeded results without Speedtest Tracker
    if not ss:  # fetch directly without the local cache
        if demo:
            return jsonify([])
        with SpeedtestClient.from_config(_config_manager) as client:
            results, _ = client.get_results_with_error(count)
        return jsonify([_enrich_speedtest(r) for r in results])
    # Sync through the collector that polling publishes once Smart Capture listens to it; while
    # another sync runs, or in demo mode, the page shows the cache at once
    collector = next((c for c in current_runtime().collectors if c.name == "speedtest"), None)
    if collector:
        collector.collect()
    results = ss.get_speedtest_results(limit=count)
    enriched = [_enrich_speedtest(r) for r in results]
    _annotate_smart_capture(enriched, ss.db_path)
    return jsonify(enriched)


@bp.route("/api/speedtest/<int:result_id>")
@require_auth
def api_speedtest_detail(result_id):
    """Return full speedtest result by ID."""
    ss = _get_speedtest_storage()
    if not ss:
        return jsonify({"error": "Storage not initialized"}), 500
    result = ss.get_speedtest_by_id(result_id)
    if not result:
        return jsonify({"error": "Speedtest result not found"}), 404
    return jsonify(_enrich_speedtest(result))


@bp.route("/api/speedtest/<int:result_id>/signal")
@require_auth
def api_speedtest_signal(result_id):
    """Return the closest DOCSIS snapshot signal data for a speedtest result."""
    ss = _get_speedtest_storage()
    core_storage = current_runtime().storage
    if not ss:
        return jsonify({"error": "Storage not initialized"}), 500
    result = ss.get_speedtest_by_id(result_id)
    if not result:
        return jsonify({"error": "Speedtest result not found"}), 404
    if not core_storage:
        return jsonify({"error": "Core storage not initialized"}), 500
    snap = core_storage.get_closest_snapshot(result["timestamp"])
    if not snap:
        t = get_translations(get_lang())
        return jsonify({
            "found": False,
            "message": t["signal_no_snapshot"],
        })
    s = snap["summary"]
    errors_supported = s.get("errors_supported", True)
    corr_errors = s.get("ds_correctable_errors") if errors_supported else None
    uncorr_errors = s.get("ds_uncorrectable_errors") if errors_supported else None
    us_channels = []
    for ch in snap.get("us_channels", []):
        us_channels.append({
            "channel_id": ch.get("channel_id"),
            "modulation": ch.get("modulation", ""),
            "power": ch.get("power"),
        })
    return jsonify({
        "found": True,
        "snapshot_timestamp": snap["timestamp"],
        "health": s.get("health", "unknown"),
        "health_issues": s.get("health_issues", []),
        "ds_power_avg": s.get("ds_power_avg"),
        "ds_power_min": s.get("ds_power_min"),
        "ds_power_max": s.get("ds_power_max"),
        "ds_snr_min": s.get("ds_snr_min"),
        "ds_snr_avg": s.get("ds_snr_avg"),
        "us_power_avg": s.get("us_power_avg"),
        "us_power_min": s.get("us_power_min"),
        "us_power_max": s.get("us_power_max"),
        "ds_uncorrectable_errors": uncorr_errors,
        "ds_correctable_errors": corr_errors,
        "ds_total": s.get("ds_total", 0),
        "us_total": s.get("us_total", 0),
        "us_channels": us_channels,
    })


@bp.route("/api/speedtest/run", methods=["POST"])
@require_auth(token_writes=True)
def api_speedtest_run():
    """Trigger a speedtest run via the Speedtest Tracker API."""
    _config_manager = current_runtime().config_manager
    if not _config_manager.is_speedtest_configured():
        return jsonify({"success": False, "error": "Speedtest Tracker not configured"}), 400

    if _config_manager.is_demo_mode():
        return jsonify({"success": False, "error": "Not available in demo mode"}), 400

    derived = current_runtime().derived_storage
    trigger_lock = derived.get("speedtest_trigger_lock", threading.Lock)
    with trigger_lock:  # reserve the cooldown before the request, so concurrent clicks start one test
        now = time.time()
        last_trigger_ts = derived.value("speedtest_last_trigger", 0.0)
        if now - last_trigger_ts < _TRIGGER_COOLDOWN:
            remaining = int(_TRIGGER_COOLDOWN - (now - last_trigger_ts))
            return jsonify({"success": False, "error": f"Rate limited, retry in {remaining}s"}), 429
        derived.set_value("speedtest_last_trigger", now)

    def release_cooldown():
        with trigger_lock:
            if derived.value("speedtest_last_trigger", 0.0) == now:
                derived.set_value("speedtest_last_trigger", last_trigger_ts)

    try:
        with SpeedtestClient.from_config(_config_manager) as client:
            resp = client.run(timeout=90)
        if resp.status_code in RUN_ACCEPTED:
            log.info("Speedtest manually triggered via UI")
            try:  # the queued result, so the page can wait for exactly this test
                result_id = resp.json()["data"]["id"]
            except (ValueError, TypeError, KeyError):
                result_id = None
            return jsonify({"success": True, "result_id": result_id if type(result_id) is int else None})
        else:
            release_cooldown()
            error = f"Speedtest Tracker returned {resp.status_code}"
            log.warning("Manual speedtest trigger failed: %s", error)
            return jsonify({"success": False, "error": error}), 502
    except Exception as exc:
        if not isinstance(exc, requests.ReadTimeout):  # the Tracker may have started a test after all
            release_cooldown()
        # Exception texts can carry the Authorization header, so only the type is logged.
        log.warning("Manual speedtest trigger error: %s (%s)", public_error(exc), type(exc).__name__)
        if isinstance(exc, requests.Timeout):  # ConnectTimeout is also a ConnectionError
            return jsonify({"success": False, "error": public_error(exc)}), 504
        if isinstance(exc, requests.ConnectionError):
            return jsonify({"success": False, "error": public_error(exc)}), 502
        return jsonify({"success": False, "error": "Speedtest start failed. See the DOCSight log for details."}), 500


@bp.route("/api/speedtest/cache", methods=["DELETE"])
@require_auth
def api_speedtest_clear_cache():
    """Clear the local speedtest results cache."""
    ss = _get_speedtest_storage()
    if not ss:
        return jsonify({"success": False, "error": "Storage not initialized"}), 500
    count = ss.clear_cache()
    current_runtime().clear_speedtest_latest()
    log.info("Speedtest cache cleared via API (%d results removed)", count)
    return jsonify({"success": True, "cleared": count})
