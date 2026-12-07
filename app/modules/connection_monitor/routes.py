"""API routes for Connection Monitor."""

from app.tz import get_tz_name
import csv
import io
import logging
import math
import os
import re
import time
from collections.abc import Iterable
from dataclasses import asdict
from datetime import datetime, timezone
from itertools import chain, islice
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from flask import Blueprint, jsonify, request, Response

from app.tz import epoch_to_utc, local_today, to_local_display, valid_date
from app.web_auth import require_auth
from app.runtime import current_runtime

from .collector import configured_probe_interval_ms, recorded_hop_target
from . import hop_session
from .hop_session import HopsUnavailable
from .probe import ProbeEngine
from .storage import (
    AGG_300S_MAX_AGE, AGG_60S_MAX_AGE, RAW_MAX_AGE, ConnectionMonitorStorage, p95_index, pinned_day_range,
)
from .traceroute_probe import TracerouteProbe

logger = logging.getLogger(__name__)

bp = Blueprint("connection_monitor_module", __name__)


@bp.after_request
def _no_cache_api(response):
    """Prevent browser from caching API responses."""
    if request.path.startswith("/api/"):
        response.headers["Cache-Control"] = "no-store"
    return response


def _get_cm_storage():
    """Get ConnectionMonitorStorage. Uses DATA_DIR like collector."""
    db_path = os.path.join(current_runtime().config_manager.data_dir, "connection_monitor.db")
    return current_runtime().derived_storage.get(
        (ConnectionMonitorStorage, db_path), lambda: ConnectionMonitorStorage(db_path)
    )


def _get_probe_engine():
    """Get ProbeEngine for capability info using configured method."""
    method = current_runtime().config_manager.get("connection_monitor_probe_method", "auto")
    return current_runtime().derived_storage.get((ProbeEngine, method), lambda: ProbeEngine(method=method))


def _get_traceroute_probe():
    return current_runtime().derived_storage.get(hop_session.PROBE_KEY, TracerouteProbe)


def _get_hop_session():
    return hop_session.shared(current_runtime())


# --- Targets ---

@bp.route("/api/connection-monitor/targets", methods=["GET"])
@require_auth
def api_get_targets():
    storage = _get_cm_storage()
    return jsonify(storage.get_targets())


def _invalid_port(data):
    port = data.get("tcp_port", 443)
    return type(port) is not int or not 1 <= port <= 65535


_PORT_ERROR = {"error": "tcp_port must be a whole number from 1 to 65535"}


def _target_error(data):
    """Return why the label or host is invalid, or None.

    The host is handed to the setuid helpers as an argument, so it must not look like an option.
    """
    label = data.get("label")
    if "label" in data and not (isinstance(label, str) and label.strip() and label.isprintable()):
        return "label must be a non-empty string"
    host = data.get("host", "")
    if not isinstance(host, str):
        return "host must be a string"
    host = host.strip()
    if host and (
        host.startswith("-") or len(host) > 253 or any(c.isspace() or not c.isprintable() for c in host)
    ):
        return "invalid host"
    return None


def _time_range():
    """Return the start and end query arguments, or None when either is not a finite number."""
    start = request.args.get("start", type=float)
    end = request.args.get("end", type=float)
    if any(value is not None and not math.isfinite(value) for value in (start, end)):
        return None
    return start, end


_RANGE_ERROR = {"error": "start and end must be finite numbers"}
_MAX_SAMPLES = 50000


@bp.route("/api/connection-monitor/targets", methods=["POST"])
@require_auth
def api_create_target():
    storage = _get_cm_storage()
    data = request.get_json(silent=True)
    if not isinstance(data, dict) or not data.get("label"):
        return jsonify({"error": "label required"}), 400
    error = _target_error(data)
    if error:
        return jsonify({"error": error}), 400
    if _invalid_port(data):
        return jsonify(_PORT_ERROR), 400
    host = data.get("host", "").strip()
    tid = storage.create_target(
        label=data["label"],
        host=host,
        enabled=bool(host),
        poll_interval_ms=data.get("poll_interval_ms", 5000),
        probe_method=data.get("probe_method", "auto"),
        tcp_port=data.get("tcp_port", 443),
    )
    return jsonify({"id": tid}), 201


@bp.route("/api/connection-monitor/targets/<int:target_id>", methods=["PUT"])
@require_auth
def api_update_target(target_id):
    storage = _get_cm_storage()
    data = request.get_json(silent=True)
    if not isinstance(data, dict) or not data:
        return jsonify({"error": "No data provided"}), 400
    error = _target_error(data)
    if error:
        return jsonify({"error": error}), 400
    if _invalid_port(data):
        return jsonify(_PORT_ERROR), 400
    if "host" in data:
        data["host"] = data["host"].strip()
        # Auto-enable target when a non-empty host is provided
        if data["host"] and "enabled" not in data:
            data["enabled"] = True
    storage.update_target(target_id, **data)
    return jsonify({"ok": True})


@bp.route("/api/connection-monitor/targets/<int:target_id>", methods=["DELETE"])
@require_auth
def api_delete_target(target_id):
    storage = _get_cm_storage()
    storage.delete_target(target_id)
    _get_hop_session().stop(target_id)
    return jsonify({"ok": True})


# --- Pinned Days ---

def _get_tz():
    return get_tz_name(current_runtime().config_manager)


@bp.route("/api/connection-monitor/pinned-days", methods=["GET"])
@require_auth
def api_get_pinned_days():
    storage = _get_cm_storage()
    tz = _get_tz()
    days = []
    for day in storage.get_pinned_days():
        bounds = pinned_day_range(day["date"], tz)
        if bounds:  # an unusable legacy row is left out
            days.append({**day, "utc_start": bounds[0], "utc_end": bounds[1] - 1})
    return jsonify(days)


@bp.route("/api/connection-monitor/pinned-days", methods=["POST"])
@require_auth(token_writes=True)
def api_pin_day():
    storage = _get_cm_storage()
    data = request.get_json(silent=True)
    if not isinstance(data, dict) or not data:
        return jsonify({"error": "date required"}), 400

    date_str = data.get("date")
    if date_str in (None, ""):
        # Derive date from timestamp using server timezone
        ts = data.get("timestamp")
        if ts is None:
            return jsonify({"error": "date or timestamp required"}), 400
        try:
            date_str = to_local_display(epoch_to_utc(ts), _get_tz() or "UTC", fmt="%Y-%m-%d")
        except (ValueError, TypeError, OverflowError, OSError):
            return jsonify({"error": "invalid timestamp"}), 400

    if (not isinstance(date_str, str) or not valid_date(date_str) or date_str < "1970-01-01"
            or pinned_day_range(date_str, _get_tz()) is None):
        return jsonify({"error": "invalid date"}), 400
    today = local_today(_get_tz())
    if date_str > today:
        return jsonify({"error": "cannot pin a future date"}), 400
    storage.pin_day(date_str, label=data.get("label"))
    return jsonify({"ok": True}), 201


@bp.route("/api/connection-monitor/pinned-days/<date>", methods=["DELETE"])
@require_auth
def api_unpin_day(date):
    storage = _get_cm_storage()
    if not storage.unpin_day(date):
        return jsonify({"error": "not found"}), 404
    return jsonify({"ok": True})


# --- Samples ---

# Resolution mapping: name -> bucket_seconds
_RESOLUTION_MAP = {
    "raw": None,
    "1min": 60,
    "5min": 300,
    "1hr": 3600,
}


def _finalize_bucket(bucket: dict, bucket_seconds: int) -> dict:
    p95_values = bucket["p95_values"]
    p95_values.sort()
    return {
        "timestamp": bucket["timestamp"],
        "bucket_seconds": bucket_seconds,
        "latency_ms": bucket["latency_sum"] / bucket["latency_count"] if bucket["latency_count"] else None,
        "min_latency_ms": bucket["min_latency_ms"],
        "max_latency_ms": bucket["max_latency_ms"],
        "p95_latency_ms": p95_values[p95_index(len(p95_values))] if p95_values else None,
        "packet_loss_pct": round(bucket["loss_weight"] / bucket["sample_count"], 2) if bucket["sample_count"] else 0.0,
        "sample_count": bucket["sample_count"],
    }


def _compress_samples(samples: Iterable[dict], start: float | None, end: float | None, max_points: int | None) -> list[dict]:
    """Downsample time-ordered chart samples to keep browser payloads bounded."""
    if not max_points or max_points <= 0:
        return list(samples)

    stream = iter(samples)
    if start is None or end is None:
        materialized = list(stream)
        if len(materialized) <= max_points:
            return materialized
        range_start = start if start is not None else materialized[0]["timestamp"]
        range_end = end if end is not None else materialized[-1]["timestamp"]
        stream = iter(materialized)
    else:
        # Buffer at most max_points + 1 samples so sparse ranges stay uncompressed without materialising large streams.
        head = list(islice(stream, max_points + 1))
        if len(head) <= max_points:
            return head
        range_start, range_end = start, end
        stream = chain(head, stream)

    bucket_seconds = max(1, math.ceil(max(range_end - range_start, 1) / max_points))
    compressed: list[dict] = []
    current_idx: int | None = None
    bucket: dict | None = None

    for sample in stream:
        bucket_idx = int((sample["timestamp"] - range_start) // bucket_seconds)
        if bucket_idx != current_idx:
            # Flush finished buckets as we stream so only one bucket's p95 list stays in memory.
            if bucket is not None:
                compressed.append(_finalize_bucket(bucket, bucket_seconds))
            current_idx = bucket_idx
            bucket = {
                "timestamp": range_start + bucket_idx * bucket_seconds,
                "sample_count": 0,
                "loss_weight": 0.0,
                "latency_sum": 0.0,
                "latency_count": 0,
                "min_latency_ms": None,
                "max_latency_ms": None,
                "p95_values": [],
            }

        sample_count = sample.get("sample_count") or 1
        loss_pct = sample.get("packet_loss_pct")
        if loss_pct is None:
            timeout_count = sample.get("timeout_count")
            if timeout_count is None:
                timeout_count = sample_count if sample.get("timeout") else 0
            loss_pct = (timeout_count / sample_count * 100.0) if sample_count > 0 else 0.0

        bucket["sample_count"] += sample_count
        bucket["loss_weight"] += loss_pct * sample_count

        latency = sample.get("latency_ms")
        if latency is not None:
            bucket["latency_sum"] += latency * sample_count
            bucket["latency_count"] += sample_count

        min_latency = sample.get("min_latency_ms")
        if min_latency is None:
            min_latency = latency
        if min_latency is not None:
            current = bucket["min_latency_ms"]
            bucket["min_latency_ms"] = min_latency if current is None else min(current, min_latency)

        max_latency = sample.get("max_latency_ms")
        if max_latency is None:
            max_latency = latency
        if max_latency is not None:
            current = bucket["max_latency_ms"]
            bucket["max_latency_ms"] = max_latency if current is None else max(current, max_latency)

        p95_latency = sample.get("p95_latency_ms")
        if p95_latency is None:
            p95_latency = latency
        if p95_latency is not None:
            bucket["p95_values"].append(p95_latency)

    if bucket is not None:
        compressed.append(_finalize_bucket(bucket, bucket_seconds))
    return compressed


def _exclusive_upper_bound(value: float) -> float:
    """Turn an inclusive tier boundary into an exclusive upper limit."""
    return math.nextafter(value, float("-inf"))


def _iter_raw_samples(raw_rows, tiers_used: list[str]):
    seen = False
    for ts, latency_ms, timeout in raw_rows:
        if not seen:
            tiers_used.insert(0, "raw")
            seen = True
        yield {
            "timestamp": ts,
            "bucket_seconds": None,
            "latency_ms": latency_ms,
            "min_latency_ms": None,
            "max_latency_ms": None,
            "p95_latency_ms": None,
            "packet_loss_pct": 100.0 if timeout else 0.0,
            "sample_count": 1,
        }


def _iter_aggregated_samples(agg_rows: list[dict], tier_name: str, tiers_used: list[str]):
    if agg_rows:
        tiers_used.insert(0, tier_name)
    for a in agg_rows:
        yield {
            "timestamp": a["bucket_start"],
            "bucket_seconds": a["bucket_seconds"],
            "latency_ms": a["avg_latency_ms"],
            "min_latency_ms": a["min_latency_ms"],
            "max_latency_ms": a["max_latency_ms"],
            "p95_latency_ms": a["p95_latency_ms"],
            "packet_loss_pct": a["packet_loss_pct"],
            "sample_count": a["sample_count"],
        }


@bp.route("/api/connection-monitor/samples/<int:target_id>")
@require_auth
def api_get_samples(target_id):
    storage = _get_cm_storage()
    bounds = _time_range()
    if bounds is None:
        return jsonify(_RANGE_ERROR), 400
    start, end = bounds
    # The charts send limit=0 for "all samples"; it is served as the cap instead of the whole table.
    limit = request.args.get("limit", 10000, type=int)
    limit = _MAX_SAMPLES if limit <= 0 else min(limit, _MAX_SAMPLES)
    resolution = request.args.get("resolution", "auto")
    max_points = request.args.get("max_points", type=int)
    has_explicit_range = start is not None and end is not None

    time_range = (end - start) if has_explicit_range else 0

    # Determine resolution. Raw samples are kept for RAW_MAX_AGE, so a short
    # window further back blends in the aggregated tiers like a long one.
    if resolution == "auto":
        raw_kept = has_explicit_range and start >= time.time() - RAW_MAX_AGE
        if not has_explicit_range or (time_range <= 86400 and raw_kept):
            res_name, bucket_seconds, blended = "raw", None, False
        elif time_range <= RAW_MAX_AGE:
            res_name, bucket_seconds, blended = "raw", None, True
        elif time_range <= AGG_60S_MAX_AGE:
            res_name, bucket_seconds, blended = "1min", 60, True
        elif time_range <= AGG_300S_MAX_AGE:
            res_name, bucket_seconds, blended = "5min", 300, True
        else:
            res_name, bucket_seconds, blended = "1hr", 3600, True
    else:
        bucket_seconds = _RESOLUTION_MAP.get(resolution)
        res_name = resolution
        blended = False

    # Uncap raw streaming when compressing so max_points covers the full range up to end.
    raw_limit = 0 if max_points and max_points > 0 else limit
    tiers_used: list[str] = []

    def _stream_samples():
        if resolution != "auto" or not has_explicit_range:
            if bucket_seconds is None:
                yield from _iter_raw_samples(
                    storage.iter_samples(target_id, start=start, end=end, limit=raw_limit), tiers_used,
                )
            else:
                agg = storage.get_aggregated_samples(
                    target_id, bucket_seconds=bucket_seconds, start=start, end=end,
                )
                yield from _iter_aggregated_samples(agg, res_name, tiers_used)
            return

        now_ts = time.time()
        if start > end:
            return

        # Yield oldest-to-newest so the stream stays sorted; insert(0) keeps tiers_used in raw-first order.
        for tier_name, tier_seconds, tier_start, tier_end in (
            ("1hr", 3600, start, _exclusive_upper_bound(min(end, now_ts - AGG_300S_MAX_AGE))),
            ("5min", 300, max(start, now_ts - AGG_300S_MAX_AGE), _exclusive_upper_bound(min(end, now_ts - AGG_60S_MAX_AGE))),
            ("1min", 60, max(start, now_ts - AGG_60S_MAX_AGE), _exclusive_upper_bound(min(end, now_ts - RAW_MAX_AGE))),
        ):
            if (tier_seconds != 3600 or time_range > AGG_300S_MAX_AGE) and tier_start <= tier_end:
                agg = storage.get_aggregated_samples(
                    target_id, bucket_seconds=tier_seconds, start=tier_start, end=tier_end,
                )
                yield from _iter_aggregated_samples(agg, tier_name, tiers_used)

        raw_start = max(start, now_ts - RAW_MAX_AGE)
        if raw_start <= end:
            yield from _iter_raw_samples(
                storage.iter_samples(target_id, start=raw_start, end=end, limit=raw_limit), tiers_used,
            )

    samples = _compress_samples(_stream_samples(), start=start, end=end, max_points=max_points)

    return jsonify({
        "meta": {
            "resolution": res_name,
            "bucket_seconds": bucket_seconds,
            "blended": blended,
            "mixed": len(tiers_used) > 1,
            "tiers_used": tiers_used,
        },
        "samples": samples,
    })


# --- Range Stats ---

@bp.route("/api/connection-monitor/stats")
@require_auth
def api_get_range_stats():
    storage = _get_cm_storage()
    bounds = _time_range()
    if bounds is None:
        return jsonify(_RANGE_ERROR), 400
    start, end = bounds
    targets = storage.get_targets()
    stats = {}
    for t in targets:
        stats[t["id"]] = storage.get_range_stats(
            t["id"],
            start=start,
            end=end,
        )
    return jsonify(stats)


# --- Summary ---

@bp.route("/api/connection-monitor/summary")
@require_auth
def api_get_summary():
    cfg = current_runtime().config_manager
    # Demo data is seeded history without a running collector, so its summary
    # window ends at the newest stored sample instead of now.
    demo = cfg.is_demo_mode() is True
    if not demo and not cfg.get("connection_monitor_enabled", False):
        return jsonify({})

    # Cover at least three probes so slow intervals still produce a summary.
    interval_s = configured_probe_interval_ms(cfg) / 1000
    window_seconds = max(60, math.ceil(3 * interval_s))
    storage = _get_cm_storage()
    targets = storage.get_targets()
    summaries = {}
    for t in targets:
        end = storage.get_latest_sample_time(t["id"]) if demo else None
        summaries[t["id"]] = {
            "label": t["label"],
            "host": t["host"],
            "enabled": t["enabled"],
            "window_seconds": window_seconds,
            **storage.get_summary(t["id"], window_seconds=window_seconds, end=end),
        }
    return jsonify(summaries)


# --- Outages ---

@bp.route("/api/connection-monitor/outages/<int:target_id>")
@require_auth
def api_get_outages(target_id):
    storage = _get_cm_storage()
    bounds = _time_range()
    if bounds is None:
        return jsonify(_RANGE_ERROR), 400
    start, end = bounds
    default_threshold = int(current_runtime().config_manager.get("connection_monitor_outage_threshold", 5))
    threshold = max(1, request.args.get("threshold", default_threshold, type=int))
    outages = storage.get_outages(target_id, threshold=threshold, start=start, end=end)
    return jsonify(outages)


# --- Export ---


def _safe_export_label(target: dict | None, target_id: int) -> str:
    """Return a filesystem-friendly target label for export filenames."""
    raw_label = target["label"] if target else str(target_id)
    return re.sub(r"[^A-Za-z0-9_.-]+", "_", raw_label).strip("_") or str(target_id)


def _local_datetime_for_export(timestamp: float, tz_name: str) -> datetime:
    """Convert a UTC epoch timestamp to the configured display timezone."""
    utc_dt = datetime.fromtimestamp(timestamp, tz=timezone.utc)
    if not tz_name:
        return utc_dt
    try:
        return utc_dt.astimezone(ZoneInfo(tz_name))
    except ZoneInfoNotFoundError:
        return utc_dt


def _format_pinglog_timestamp(timestamp: float, tz_name: str) -> tuple[str, str]:
    """Format a raw sample timestamp with milliseconds and timezone abbreviation."""
    local_dt = _local_datetime_for_export(timestamp, tz_name)
    timestamp_text = local_dt.strftime("%Y-%m-%d %H:%M:%S.%f")[:-3]
    timezone_label = local_dt.tzname() or tz_name or "UTC"
    return timestamp_text, timezone_label


def _format_pinglog_line(sample: dict, target_host: str, tz_name: str) -> str:
    """Render one raw sample as a human-readable ping log line."""
    timestamp_text, timezone_label = _format_pinglog_timestamp(sample["timestamp"], tz_name)
    status = "timeout" if sample.get("timeout") else "pong"
    latency = sample.get("latency_ms")
    if latency is None:
        latency_text = "- -"
    else:
        latency_text = f"{float(latency):.3f} ms"
    probe_method = sample.get("probe_method") or "unknown"
    target_text = target_host or "-"
    return f"{timestamp_text} {timezone_label} {target_text} {status} {latency_text} {probe_method}"


def _export_pinglog(storage: ConnectionMonitorStorage, target_id: int, target: dict | None,
                    start: float | None, end: float | None) -> Response:
    """Export raw samples as an ISP-ready plain-text ping log."""
    label = _safe_export_label(target, target_id)
    target_label = target["label"] if target else str(target_id)
    target_host = target.get("host", "") if target else ""
    tz_name = _get_tz() or "UTC"
    samples = storage.get_samples(target_id, start=start, end=end, limit=0)

    lines = [
        "# DOCSight raw ping log",
        f"# Target: {target_label} ({target_host or '-'})",
        f"# Timezone: {tz_name}",
        "# Format: YYYY-MM-DD HH:MM:SS.mmm TZ target status latency unit method",
    ]
    if start is not None or end is not None:
        if start is not None:
            start_stamp, start_tz = _format_pinglog_timestamp(start, tz_name)
            start_text = f"{start_stamp} {start_tz}"
        else:
            start_text = "open"
        if end is not None:
            end_stamp, end_tz = _format_pinglog_timestamp(end, tz_name)
            end_text = f"{end_stamp} {end_tz}"
        else:
            end_text = "open"
        lines.append(f"# Range: {start_text} to {end_text}")
    lines.append("")
    lines.extend(_format_pinglog_line(sample, target_host, tz_name) for sample in samples)

    return Response(
        "\n".join(lines) + "\n",
        mimetype="text/plain",
        headers={"Content-Disposition": f'attachment; filename="connection_monitor_{label}_raw_ping.log"'},
    )


@bp.route("/api/connection-monitor/export/<int:target_id>")
@require_auth
def api_export_csv(target_id):
    storage = _get_cm_storage()
    bounds = _time_range()
    if bounds is None:
        return jsonify(_RANGE_ERROR), 400
    start, end = bounds
    resolution = request.args.get("resolution", "raw")
    export_format = request.args.get("format", "csv")

    target = storage.get_target(target_id)
    label = _safe_export_label(target, target_id)

    if export_format == "pinglog":
        return _export_pinglog(storage, target_id, target, start, end)
    if export_format != "csv":
        return jsonify({"error": "unsupported_format"}), 400

    output = io.StringIO()
    writer = csv.writer(output)

    bucket_seconds = _RESOLUTION_MAP.get(resolution)

    if bucket_seconds is not None:
        # Aggregated export
        writer.writerow(["datetime", "avg_latency_ms", "min_latency_ms",
                         "max_latency_ms", "p95_latency_ms", "packet_loss_pct", "sample_count"])
        agg = storage.get_aggregated_samples(
            target_id, bucket_seconds=bucket_seconds, start=start, end=end,
        )
        for a in agg:
            dt = datetime.fromtimestamp(a["bucket_start"]).strftime("%Y-%m-%d %H:%M:%S")
            writer.writerow([dt, a["avg_latency_ms"], a["min_latency_ms"],
                             a["max_latency_ms"], a["p95_latency_ms"],
                             a["packet_loss_pct"], a["sample_count"]])
    else:
        # Raw export (backward compatible)
        writer.writerow(["datetime", "latency_ms", "timeout", "probe_method"])
        samples = storage.get_samples(target_id, start=start, end=end, limit=0)
        for s in samples:
            dt = datetime.fromtimestamp(s["timestamp"]).strftime("%Y-%m-%d %H:%M:%S")
            writer.writerow([dt, s["latency_ms"], s["timeout"], s["probe_method"]])

    return Response(
        output.getvalue(),
        mimetype="text/csv",
        headers={"Content-Disposition": f'attachment; filename="connection_monitor_{label}.csv"'},
    )


# --- Capability ---

@bp.route("/api/connection-monitor/capability")
@require_auth
def api_capability():
    probe = _get_probe_engine()
    return jsonify(probe.capability_info())


# --- Traceroute ---

@bp.route("/api/connection-monitor/traceroute/<int:target_id>", methods=["POST"])
@require_auth
def api_run_traceroute(target_id):
    storage = _get_cm_storage()
    target = storage.get_target(target_id)
    if not target:
        return jsonify({"error": "Target not found"}), 404

    probe = _get_traceroute_probe()
    result = probe.run(target["host"])
    hops = [asdict(h) for h in result.hops]

    trace_id = storage.save_trace(
        target_id=target_id,
        timestamp=time.time(),
        trigger_reason="manual",
        hops=hops,
        route_fingerprint=result.route_fingerprint,
        reached_target=result.reached_target,
    )

    return jsonify({
        "trace_id": trace_id,
        "timestamp": epoch_to_utc(time.time()),
        "trigger_reason": "manual",
        "reached_target": result.reached_target,
        "hop_count": len(result.hops),
        "route_fingerprint": result.route_fingerprint,
        "hops": hops,
    })


# --- Live hops (expert mode) ---

@bp.route("/api/connection-monitor/hops/<int:target_id>", methods=["POST"])
@require_auth
def api_hops(target_id):
    """Keep the live hop measurement of this target running and return its per-hop summary.

    ?restart=1 starts an ended measurement again."""
    target = _get_cm_storage().get_target(target_id)
    if not target:
        return jsonify({"error": "Target not found"}), 404
    if not target["host"].strip():
        return jsonify({"error": "Target has no host"}), 400
    try:
        summary = _get_hop_session().poll(target_id, target["host"], restart=request.args.get("restart") == "1")
    except HopsUnavailable:
        return jsonify({"error": "unavailable"}), 409
    summary["started"] = epoch_to_utc(summary["started"])
    return jsonify(summary)


@bp.route("/api/connection-monitor/hops/<int:target_id>", methods=["GET"])
@require_auth
def api_hop_history(target_id):
    """Recorded per-hop summary of this target for [start, end), in the shape of the live one."""
    start = request.args.get("start", type=float)
    end = request.args.get("end", type=float)
    if start is None or end is None or not (math.isfinite(start) and math.isfinite(end)) or end <= start:
        return jsonify({"error": "start and end are required"}), 400
    storage = _get_cm_storage()
    if not storage.get_target(target_id):
        return jsonify({"error": "Target not found"}), 404
    hops, resolution = storage.hop_period(target_id, start, end)
    recording = recorded_hop_target(current_runtime().config_manager) == target_id
    return jsonify({
        "target_id": target_id,
        "recording": recording,
        # A chosen target cannot be recorded without the helper.
        "available": not recording or _get_hop_session().available(),
        "resolution": resolution,
        "hops": hops,
    })


@bp.route("/api/connection-monitor/hops/<int:target_id>", methods=["DELETE"])
@require_auth
def api_stop_hops(target_id):
    _get_hop_session().stop(target_id)
    return "", 204


@bp.route("/api/connection-monitor/traces/<int:target_id>")
@require_auth
def api_get_traces(target_id):
    storage = _get_cm_storage()
    bounds = _time_range()
    if bounds is None:
        return jsonify(_RANGE_ERROR), 400
    start, end = bounds
    limit = request.args.get("limit", 100, type=int)
    limit = max(1, min(limit, 1000))
    traces = storage.get_traces(target_id, start=start, end=end, limit=limit)
    for t in traces:
        t["timestamp"] = epoch_to_utc(t["timestamp"])
    return jsonify(traces)


@bp.route("/api/connection-monitor/trace/<int:trace_id>")
@require_auth
def api_get_trace_detail(trace_id):
    storage = _get_cm_storage()
    trace = storage.get_trace(trace_id)
    if not trace:
        return jsonify({"error": "Trace not found"}), 404
    hops = storage.get_trace_hops(trace_id)
    trace["timestamp"] = epoch_to_utc(trace["timestamp"])
    trace["hops"] = hops
    return jsonify(trace)
