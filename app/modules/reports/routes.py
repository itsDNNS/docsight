"""Report generation routes."""

from app.runtime import core_derived_storage, current_runtime
from app.web_locale import get_lang
import logging
import os
from datetime import datetime, timedelta, timezone

from flask import Blueprint, jsonify, make_response, request

from app.aggregation import select_preferred_bnetz
from app.modules.bnetz.storage import BnetzStorage
from app.modules.connection_monitor.storage import ConnectionMonitorStorage
from app.modules.journal.storage import JournalStorage
from app.modules.speedtest.storage import SpeedtestStorage
from app.tz import UTC_FMT, get_tz_name, parse_utc, to_local, utc_cutoff, utc_now
from app.web_auth import require_auth

from .report import generate_complaint_text, generate_report

log = logging.getLogger("docsis.web")

bp = Blueprint("reports_bp", __name__)


def _window_error(message, code, field=None):
    payload = {"error": message, "code": code}
    if field is not None:
        payload["field"] = field
    return jsonify(payload), 400


def _parse_window_bound(value, field):
    raw = value.strip()
    if raw.endswith(("Z", "z")):
        raw = raw[:-1] + "+00:00"
    try:
        parsed = datetime.fromisoformat(raw)
    except (TypeError, ValueError):
        return None, _window_error(
            f"'{field}' must be a valid ISO-8601 timestamp",
            "window_invalid_timestamp",
            field,
        )
    if parsed.tzinfo is None or parsed.utcoffset() is None:
        return None, _window_error(
            f"'{field}' must include a timezone",
            "window_timezone_required",
            field,
        )
    normalized = parsed.astimezone(timezone.utc).replace(microsecond=0)
    return normalized, None


def _get_report_window():
    """Return inclusive canonical UTC bounds, or a stable JSON 400 response."""
    from_value = request.args.get("from")
    to_value = request.args.get("to")
    has_from = from_value is not None
    has_to = to_value is not None
    has_days = "days" in request.args

    if has_days and (has_from or has_to):
        return None, _window_error(
            "'days' cannot be combined with 'from' and 'to'",
            "window_ambiguous_mode",
        )
    if has_from != has_to:
        return None, _window_error(
            "Both 'from' and 'to' are required",
            "window_bounds_required",
        )

    if has_from:
        start, error = _parse_window_bound(from_value, "from")
        if error:
            return None, error
        end, error = _parse_window_bound(to_value, "to")
        if error:
            return None, error
        if start > end:
            return None, _window_error(
                "'from' must not be after 'to'",
                "window_invalid_order",
            )
        if end - start > timedelta(days=90):
            return None, _window_error(
                "Report window must not exceed 90 days",
                "window_too_large",
            )
        return (
            start.strftime(UTC_FMT),
            end.strftime(UTC_FMT),
        ), None

    days_value = request.args.get("days")
    if days_value is None:
        days = 7
    else:
        try:
            days = int(days_value)
        except (TypeError, ValueError):
            return None, _window_error(
                "'days' must be an integer",
                "window_invalid_days",
                "days",
            )
    days = max(1, min(days, 90))
    end = utc_now()
    start = utc_cutoff(days=days)
    return (start, end), None


def _get_comparison_data(storage):
    from_a = request.args.get("comparison_from_a")
    to_a = request.args.get("comparison_to_a")
    from_b = request.args.get("comparison_from_b")
    to_b = request.args.get("comparison_to_b")
    if not storage or not all([from_a, to_a, from_b, to_b]):
        return None
    from app.modules.comparison.routes import compare_periods
    return compare_periods(storage, from_a, to_a, from_b, to_b)


def _report_request_context():
    """Configuration and customer details for the report, complaint and incident report routes."""
    config_manager = current_runtime().config_manager
    return {
        "config": {key: config_manager.get(key, "") for key in ("isp_name", "modem_type")},
        "customer_name": request.args.get("name", ""),
        "customer_number": request.args.get("number", ""),
        "customer_address": request.args.get("address", ""),
    }


def _selected_bnetz(start_ts, end_ts):
    """The BNetzA measurement chosen in the complaint dialog, else the preferred one of the window if included."""
    bnetz_id = request.args.get("bnetz_id", None, type=int)
    wanted = bnetz_id or request.args.get("include_bnetz", "false") == "true"
    if not wanted or not current_runtime().config_manager.is_bnetz_enabled():  # as the complaint dialog shows it
        return None
    bnetz_storage = core_derived_storage(BnetzStorage)
    if bnetz_id:
        return next((m for m in bnetz_storage.get_bnetz_measurements(limit=100) if m["id"] == bnetz_id), None)
    return select_preferred_bnetz(bnetz_storage.get_bnetz_in_range(start_ts, end_ts))


def _enabled_module_ids():
    loader = current_runtime().module_loader
    return {module.id for module in loader.get_enabled_modules()} if loader else set()


def connection_monitor_summaries(start_ts, end_ts, enabled=None):
    """Connection Monitor summary per target for a report window, when the module is on and has data."""
    if "docsight.connection_monitor" not in (_enabled_module_ids() if enabled is None else enabled):
        return []
    db_path = os.path.join(current_runtime().config_manager.data_dir, "connection_monitor.db")
    if not os.path.exists(db_path):
        return []
    storage = current_runtime().derived_storage.get((ConnectionMonitorStorage, db_path), lambda: ConnectionMonitorStorage(db_path))
    return storage.get_window_summaries(parse_utc(start_ts).timestamp(), parse_utc(end_ts).timestamp())


def _report_evidence(start_ts, end_ts):
    """Speedtests, BNetzA, Connection Monitor and journal entries of the report window, from enabled modules."""
    enabled = _enabled_module_ids()
    tz_name = get_tz_name(current_runtime().config_manager)
    bnetz = _selected_bnetz(start_ts, end_ts)
    return {
        "speedtests": core_derived_storage(SpeedtestStorage).get_speedtest_in_range(start_ts, end_ts)
        if "docsight.speedtest" in enabled else [],
        "bnetz_list": [bnetz] if bnetz else [],
        "cm_targets": connection_monitor_summaries(start_ts, end_ts, enabled),
        # Journal days are local dates.
        "entries": core_derived_storage(JournalStorage).get_entries_for_export(  # without attachments, see the case PDF
            date_from=to_local(start_ts, tz_name)[:10], date_to=to_local(end_ts, tz_name)[:10], attachment_count=False)
        if "docsight.journal" in enabled else [],
    }


@bp.route("/api/report")
@require_auth
def api_report():
    """Generate a PDF incident report."""
    _storage = current_runtime().storage
    window, error = _get_report_window()
    if error:
        return error
    start_ts, end_ts = window

    snapshots = []
    if _storage:
        snapshots = _storage.get_range_data(start_ts, end_ts)

    conn_info = (current_runtime().get_state().get("connection_info") or {})
    lang = request.args.get("lang", get_lang())
    comparison_data = _get_comparison_data(_storage)

    pdf_bytes = generate_report(
        snapshots,
        connection_info=conn_info,
        lang=lang,
        comparison_data=comparison_data,
        report_start=start_ts,
        report_end=end_ts,
        **_report_request_context(),
        **(_report_evidence(start_ts, end_ts) if _storage else {}),
    )

    response = make_response(pdf_bytes)
    response.headers["Content-Type"] = "application/pdf"
    ts = datetime.now().strftime("%Y%m%d_%H%M")
    response.headers["Content-Disposition"] = f'attachment; filename="docsight_incident_report_{ts}.pdf"'
    return response


@bp.route("/api/complaint")
@require_auth
def api_complaint():
    """Generate ISP complaint letter as text."""
    _storage = current_runtime().storage
    window, error = _get_report_window()
    if error:
        return error
    start_ts, end_ts = window

    snapshots = []
    if _storage:
        snapshots = _storage.get_range_data(start_ts, end_ts)

    lang = request.args.get("lang", get_lang())
    comparison_data = _get_comparison_data(_storage)

    text = generate_complaint_text(
        snapshots,
        lang=lang,
        bnetz_data=_selected_bnetz(start_ts, end_ts) if _storage else None,
        comparison_data=comparison_data,
        report_start=start_ts,
        report_end=end_ts,
        **_report_request_context(),
    )
    return jsonify({
        "text": text,
        "lang": lang,
        "window": {"from": start_ts, "to": end_ts},
    })
