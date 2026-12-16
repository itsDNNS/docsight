"""Event log routes."""

from app.runtime import current_runtime
from app.tz import localize_timestamps, get_tz_name, utc_cutoff
import csv
import io
import json
import logging
from datetime import datetime, timezone

from flask import Blueprint, request, jsonify, Response

from app.web_auth import require_auth

log = logging.getLogger("docsis.web")

_EVENTS_EXPORT_BATCH_SIZE = 1000
_ACKNOWLEDGE_LIMIT = 1000
# The navigation badge only counts what still needs a look: recent, unacknowledged
# warnings and critical events. Info and operational events never raise it.
ATTENTION_SEVERITIES = ("warning", "critical")
ATTENTION_WINDOW_HOURS = 24
_CSV_FORMULA_PREFIXES = ("=", "+", "-", "@", "\t", "\r")


events_bp = Blueprint("events_bp", __name__)


def _acknowledged_from_request():
    ack_param = request.args.get("acknowledged")
    if ack_param is None or ack_param == "":
        return None
    try:
        acknowledged = int(ack_param)
    except ValueError as exc:
        raise ValueError("acknowledged must be 0 or 1") from exc
    if acknowledged not in (0, 1):
        raise ValueError("acknowledged must be 0 or 1")
    return acknowledged


def _event_filters_from_request():
    return {
        "severity": request.args.get("severity") or None,
        "event_type": request.args.get("event_type") or None,
        "event_prefix": request.args.get("event_prefix") or None,
        "acknowledged": _acknowledged_from_request(),
        "exclude_operational": request.args.get("exclude_operational", "false").lower() == "true",
    }


def _csv_cell(value):
    if value is None:
        return ""
    text = str(value)
    if text.startswith(_CSV_FORMULA_PREFIXES):
        return "'" + text
    return text


def _iter_events_csv(batches):
    output = io.StringIO(newline="")
    fieldnames = ["timestamp", "severity", "event_type", "message", "acknowledged", "details"]
    writer = csv.DictWriter(output, fieldnames=fieldnames)
    writer.writeheader()
    try:
        batch = None if batches is None else next(batches, None)
        # Prime before Response so initial DB failures still return HTTP 503 and close() cleans up.
        yield
        while batch:
            for event in batch:
                details = event.get("details")
                details_text = json.dumps(details, ensure_ascii=False, sort_keys=True) if details else ""
                writer.writerow({
                    "timestamp": _csv_cell(event.get("timestamp", "")),
                    "severity": _csv_cell(event.get("severity", "")),
                    "event_type": _csv_cell(event.get("event_type", "")),
                    "message": _csv_cell(event.get("message", "")),
                    "acknowledged": "true" if event.get("acknowledged") else "false",
                    "details": _csv_cell(details_text),
                })
            yield output.getvalue()
            output.seek(0)
            output.truncate(0)
            batch = next(batches, None)
        if output.tell():
            yield output.getvalue()
    finally:
        if batches is not None:
            batches.close()


def _events_csv_response(batches=None):
    stream = _iter_events_csv(batches)
    next(stream)
    stamp = datetime.now(timezone.utc).strftime("%Y%m%d-%H%M%SZ")
    return Response(
        stream,
        mimetype="text/csv",
        headers={"Content-Disposition": f"attachment; filename=docsight-events-{stamp}.csv"},
    )


@events_bp.route("/api/events", methods=["GET"])
@require_auth
def api_events_list():
    """Return list of events with optional filters."""
    _storage = current_runtime().storage
    if not _storage:
        return jsonify({"events": [], "unacknowledged_count": 0})
    limit = max(1, min(request.args.get("limit", 200, type=int), 1000))
    offset = max(0, request.args.get("offset", 0, type=int))
    try:
        filters = _event_filters_from_request()
    except ValueError:
        return jsonify({"error": "Invalid acknowledged filter"}), 400

    events = _storage.get_events(limit=limit, offset=offset, **filters)
    unack = _storage.get_event_count(
        acknowledged=0,
        exclude_operational=filters["exclude_operational"],
        event_prefix=filters["event_prefix"],
        severity=filters["severity"],
        event_type=filters["event_type"],
    )
    localize_timestamps(events, get_tz_name(current_runtime().config_manager))
    return jsonify({"events": events, "unacknowledged_count": unack})


@events_bp.route("/api/events/export.csv", methods=["GET"])
@require_auth
def api_events_export_csv():
    """Export all events matching the current event-log filters as CSV."""
    _storage = current_runtime().storage
    if not _storage:
        return _events_csv_response()
    try:
        filters = _event_filters_from_request()
    except ValueError:
        return jsonify({"error": "Invalid acknowledged filter"}), 400
    return _events_csv_response(_storage.iter_event_batches(batch_size=_EVENTS_EXPORT_BATCH_SIZE, **filters))


@events_bp.route("/api/events/count", methods=["GET"])
@require_auth
def api_events_count():
    """Return the unacknowledged event count.

    ``scope=attention`` is the navigation badge: unacknowledged warning and
    critical events of the last 24 hours, regardless of other filters.
    """
    _storage = current_runtime().storage
    if not _storage:
        return jsonify({"count": 0})
    if request.args.get("scope") == "attention":
        count = _storage.get_event_count(
            acknowledged=0,
            exclude_operational=True,
            severities=ATTENTION_SEVERITIES,
            since=utc_cutoff(hours=ATTENTION_WINDOW_HOURS),
        )
        return jsonify({"count": count, "window_hours": ATTENTION_WINDOW_HOURS})
    event_prefix = request.args.get("event_prefix") or None
    severity = request.args.get("severity") or None
    exclude_operational = request.args.get("exclude_operational", "false").lower() == "true"
    count = _storage.get_event_count(
        acknowledged=0,
        exclude_operational=exclude_operational,
        event_prefix=event_prefix,
        severity=severity
    )
    return jsonify({"count": count})


def _event_ids_from_request():
    """The request's "ids": 1 to _ACKNOWLEDGE_LIMIT positive event ids, sorted and unique; None when invalid."""
    payload = request.get_json(silent=True) or {}
    ids = payload.get("ids") if isinstance(payload, dict) else None
    if (not isinstance(ids, list) or not ids or len(ids) > _ACKNOWLEDGE_LIMIT
            or not all(isinstance(i, int) and not isinstance(i, bool) and i > 0 for i in ids)):
        return None
    return sorted(set(ids))


@events_bp.route("/api/events/<int:event_id>/acknowledge", methods=["POST"])
@require_auth(token_writes=True)
def api_event_acknowledge(event_id):
    """Acknowledge a single event."""
    _storage = current_runtime().storage
    if not _storage:
        return jsonify({"error": "Storage not initialized"}), 500
    if not _storage.acknowledge_event(event_id):
        return jsonify({"error": "Not found"}), 404
    return jsonify({"success": True})


def _set_acknowledged(acknowledged: bool):
    _storage = current_runtime().storage
    if not _storage:
        return jsonify({"error": "Storage not initialized"}), 500
    ids = _event_ids_from_request()
    if ids is None:
        return jsonify({"error": f"ids must be a list of 1 to {_ACKNOWLEDGE_LIMIT} event ids"}), 400
    return jsonify({"success": True, "count": _storage.set_events_acknowledged(ids, acknowledged)})


@events_bp.route("/api/events/acknowledge", methods=["POST"])
@require_auth(token_writes=True)
def api_events_acknowledge():
    """Acknowledge a list of events, e.g. the selection or everything visible in the log."""
    return _set_acknowledged(True)


@events_bp.route("/api/events/unacknowledge", methods=["POST"])
@require_auth(token_writes=True)
def api_events_unacknowledge():
    """Undo an acknowledgement right after it, e.g. from the toast's Undo."""
    return _set_acknowledged(False)


@events_bp.route("/api/events/acknowledge-all", methods=["POST"])
@require_auth(token_writes=True)
def api_events_acknowledge_all():
    """Acknowledge all unacknowledged events."""
    _storage = current_runtime().storage
    if not _storage:
        return jsonify({"error": "Storage not initialized"}), 500
    count = _storage.acknowledge_all_events()
    return jsonify({"success": True, "count": count})
