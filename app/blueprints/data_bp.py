"""Data retrieval routes: trends, export, snapshots."""
from app.runtime import core_derived_storage, current_runtime
from app.tz import UTC_FMT, epoch_to_utc, localize_timestamps, get_tz_name, local_date_to_utc_range, local_to_utc, local_today, valid_date
import logging
import os
import re
from collections import defaultdict
from datetime import datetime, timedelta, timezone

from flask import Blueprint, request, jsonify

from app.docsis_utils import OFDMA_MIN_PLAUSIBLE_POWER_DBMV
from app.error_counters import uncorrectable_channels
from app.modules.journal.storage import JournalStorage
from app.modules.speedtest.storage import SpeedtestStorage
from app.time_ranges import parse_local_time, parse_time_range_hours, parse_window_end
from app.web_auth import _get_client_ip, require_auth

log = logging.getLogger("docsis.web")
audit_log = logging.getLogger("docsis.audit")

_ISSUE_LABELS = {
    "ds_power_critical": "Downstream power out of spec",
    "ds_power_marginal": "Downstream power approaching limits",
    "ds_power_tolerated": "Downstream power slightly out of spec",
    "us_power_critical_low": "Upstream power critically low",
    "us_power_critical_high": "Upstream power critically high",
    "us_power_marginal_low": "Upstream power below acceptable",
    "us_power_marginal_high": "Upstream power elevated",
    "us_power_tolerated_low": "Upstream power slightly low",
    "us_power_tolerated_high": "Upstream power slightly high",
    "snr_critical": "Signal-to-noise ratio critically low",
    "snr_marginal": "Signal-to-noise ratio below acceptable",
    "snr_tolerated": "Signal-to-noise ratio slightly below ideal",
    "us_modulation_critical": "Upstream modulation critically degraded",
    "us_modulation_marginal": "Upstream modulation degraded",
    "us_modulation_tolerated": "Upstream modulation slightly reduced",
    "ds_modulation_critical": "Downstream modulation critically degraded",
    "ds_modulation_marginal": "Downstream modulation degraded",
    "ds_modulation_tolerated": "Downstream modulation slightly reduced",
    "uncorr_errors_high": "High uncorrectable errors",
    "uncorr_errors_critical": "Uncorrectable error rate critical",
}


def _translate_issue(key: str) -> str:
    return _ISSUE_LABELS.get(key, key.replace("_", " ").title())


def _summary_error_count(summary, key):
    """Return a DOCSIS error counter only when the summary supports it."""
    if summary.get("errors_supported") is False:
        return None
    return summary.get(key)


def _format_optional(value, spec="") -> str:
    """Format a measurement or counter while preserving unsupported/null as N/A."""
    return format(value, spec) if value is not None else "N/A"


data_bp = Blueprint("data_bp", __name__)


def _append_connection_monitor_trends(data: list[dict], hours: int, end: datetime) -> None:
    """Add Connection Monitor latency samples for home-card sparklines.

    The dashboard sparkline renderer consumes /api/trends generically via
    data-spark-key. DOCSIS snapshots and Speedtest rows already flow through
    SnapshotStorage; Connection Monitor uses its own module database, so expose
    a lightweight latency series here without coupling the card to a second
    request path.
    """
    db_path = os.path.join(current_runtime().config_manager.data_dir, "connection_monitor.db")
    if not os.path.exists(db_path):
        return

    try:
        from app.modules.connection_monitor.storage import ConnectionMonitorStorage

        storage = current_runtime().derived_storage.get(
            (ConnectionMonitorStorage, db_path), lambda: ConnectionMonitorStorage(db_path)
        )
        enabled_targets = [t for t in storage.get_targets() if t.get("enabled")]
        if not enabled_targets:
            return

        # Home-card sparklines only need the short rolling windows used by the
        # dashboard. Longer trend views use the module's dedicated chart APIs.
        if hours > 24:
            return

        end_ts = end.timestamp()
        start_ts = end_ts - hours * 3600
        buckets: dict[int, list[float]] = defaultdict(list)
        for target in enabled_targets:
            samples = [
                sample for sample in storage.get_samples(target["id"], start=start_ts, end=end_ts, limit=0)
                if not sample.get("timeout") and sample.get("latency_ms") is not None
            ]
            for sample in samples:
                bucket = int(sample["timestamp"] // 60) * 60
                buckets[bucket].append(float(sample["latency_ms"]))

        aggregated = sorted(
            (bucket, sum(values) / len(values))
            for bucket, values in buckets.items()
            if values
        )
        if len(aggregated) > 288:
            step = max(1, (len(aggregated) + 287) // 288)
            aggregated = aggregated[::step]
        for bucket, latency_ms in aggregated:
            data.append({
                "timestamp": epoch_to_utc(bucket),
                "source": "connection_monitor",
                "connection_monitor_latency_ms": latency_ms,
            })
    except Exception:
        log.debug("Unable to append Connection Monitor trend data", exc_info=True)


def _append_speedtest_trends(data: list[dict], hours: int, end: datetime) -> None:
    """Add Speedtest download/upload rows for dashboard sparklines."""
    try:
        start = end - timedelta(hours=hours)
        for row in core_derived_storage(SpeedtestStorage).get_speedtest_in_range(
            start.strftime(UTC_FMT),
            end.strftime(UTC_FMT),
        ):
            data.append({
                "timestamp": row["timestamp"],
                "source": "speedtest",
                "speedtest_download": row.get("download_mbps"),
                "speedtest_upload": row.get("upload_mbps"),
            })
    except Exception:
        log.debug("Unable to append Speedtest trend data", exc_info=True)


@data_bp.route("/api/trends/signal")
@require_auth
def api_signal_trends():
    """Return timestamp and three signal averages, without module/error work."""
    hours = parse_time_range_hours(request.args.get("range"), default="1d")
    if hours is None:
        return jsonify({"error": "Invalid range (use 1h, 6h, 1d, 2d, 3d, 7d, 30d, 90d)"}), 400
    runtime = current_runtime()
    data = runtime.storage.get_signal_summary_since(hours) if runtime.storage else []
    localize_timestamps(data, get_tz_name(runtime.config_manager))
    return jsonify(data)


@data_bp.route("/api/trends")
@require_auth
def api_trends():
    """Return trend data for a normalized time range.

    Supports the normalized UI ranges (1h, 6h, 1d, 2d, 3d, 7d, 30d, 90d)
    plus the legacy day/week/month names for backwards compatibility.
    The date query parameter anchors only legacy day/week/month requests;
    normalized ranges are rolling windows ending now, or at ``end`` (local
    wall-clock time) for a window in the past.
    """
    _storage = current_runtime().storage
    if not _storage:
        return jsonify([])
    range_type = (request.args.get("range", "1d") or "1d").strip().lower()
    tz_name = get_tz_name(current_runtime().config_manager)
    date_str = request.args.get("date") or local_today(tz_name)

    hours = parse_time_range_hours(range_type, default="1d", allow_legacy=True)
    if hours is None:
        return jsonify({"error": "Invalid range (use 1h, 6h, 1d, 2d, 3d, 7d, 30d, 90d)"}), 400

    ref_date = datetime.now()
    if range_type in ("day", "week", "month"):
        try:
            ref_date = datetime.strptime(date_str, "%Y-%m-%d")
        except ValueError:
            return jsonify({"error": "Invalid date format"}), 400

    if range_type == "day":
        data = _storage.get_intraday_data(date_str)
    elif range_type == "week":
        start = (ref_date - timedelta(days=6)).strftime("%Y-%m-%d")
        data = _storage.get_summary_range(start, date_str)
    elif range_type == "month":
        start = (ref_date - timedelta(days=29)).strftime("%Y-%m-%d")
        data = _storage.get_summary_range(start, date_str)
    else:
        end = parse_window_end(request.args.get("end"), tz_name)
        if end is False:
            return jsonify({"error": "end must be YYYY-MM-DDTHH:MM[:SS]"}), 400
        if end is None:
            data = _storage.get_summary_since(hours)
            end = datetime.now(timezone.utc)
        else:
            start = end - timedelta(hours=hours)
            data = _storage.get_summary_between(start.strftime(UTC_FMT), end.strftime(UTC_FMT))
        _append_speedtest_trends(data, hours, end)
        _append_connection_monitor_trends(data, hours, end)
        data.sort(key=lambda row: row.get("timestamp") or "")
    localize_timestamps(data, tz_name)
    return jsonify(data)


@data_bp.route("/api/export")
@require_auth
def api_export():
    """Generate a structured markdown report for LLM analysis."""
    _storage = current_runtime().storage
    state = current_runtime().get_state()
    analysis = state.get("analysis")
    if not analysis:
        return jsonify({"error": "No data available"}), 404

    mode = request.args.get("mode", "full")
    if mode not in ("full", "update"):
        mode = "full"

    s = analysis["summary"]
    ds = analysis["ds_channels"]
    us = analysis["us_channels"]
    ts = state.get("last_update", "unknown")

    isp = current_runtime().config_manager.get("isp_name", "")
    conn = state.get("connection_info") or {}
    ds_mbps = (conn.get("max_downstream_kbps") or 0) // 1000
    us_mbps = (conn.get("max_upstream_kbps") or 0) // 1000

    lines = [
        "# DOCSight – DOCSIS Cable Connection Status Report",
        "",
        "## Context",
        "This is a status report from a DOCSIS cable modem generated by DOCSight.",
        "DOCSIS (Data Over Cable Service Interface Specification) is the standard for internet over coaxial cable.",
        f"- **Export Mode**: {'Full Context (events: last 48h)' if mode == 'full' else 'Update (events: last 6h)'}",
        "",
        "## Overview",
        f"- **ISP**: {isp}" if isp else None,
        f"- **Modem-reported connection speed**: {ds_mbps}/{us_mbps} Mbit/s (Down/Up)" if ds_mbps else None,
        f"- **Health**: {s.get('health', 'Unknown')}",
        f"- **Issues**: {', '.join(_translate_issue(i) for i in s.get('health_issues', []))}" if s.get('health_issues') else None,
        f"- **Timestamp**: {ts}",
        "",
        "## Summary",
        "| Metric | Value |",
        "|--------|-------|",
        f"| Downstream Channels | {s.get('ds_total', 0)} |",
        f"| DS Power (Min/Avg/Max) | {_format_optional(s.get('ds_power_min'))} / {_format_optional(s.get('ds_power_avg'))} / {_format_optional(s.get('ds_power_max'))} dBmV |",
        f"| DS SNR (Min/Avg) | {_format_optional(s.get('ds_snr_min'))} / {_format_optional(s.get('ds_snr_avg'))} dB |",
        f"| DS Correctable Errors | {_format_optional(_summary_error_count(s, 'ds_correctable_errors'), ',')} |",
        f"| DS Uncorrectable Errors | {_format_optional(_summary_error_count(s, 'ds_uncorrectable_errors'), ',')} |",
        f"| Upstream Channels | {s.get('us_total', 0)} |",
        f"| US Power (Min/Avg/Max) | {_format_optional(s.get('us_power_min'))} / {_format_optional(s.get('us_power_avg'))} / {_format_optional(s.get('us_power_max'))} dBmV |",
        "",
        "## Downstream Channels",
        "| Ch | Frequency | Power (dBmV) | SNR (dB) | Modulation | Corr. Errors | Uncorr. Errors | DOCSIS | Health |",
        "|----|-----------|-------------|----------|------------|-------------|---------------|--------|--------|",
    ]
    for ch in ds:
        corr = ch.get("correctable_errors")
        uncorr = ch.get("uncorrectable_errors")
        err_corr = f"{corr:,}" if corr is not None else "-"
        err_uncorr = f"{uncorr:,}" if uncorr is not None else "-"
        lines.append(
            f"| {ch.get('channel_id','')} | {ch.get('frequency','')} | {_format_optional(ch.get('power'))} "
            f"| {_format_optional(ch.get('snr'))} | {ch.get('modulation','')} "
            f"| {err_corr} | {err_uncorr} "
            f"| {ch.get('docsis_version','')} | {ch.get('health','')} |"
        )
    lines += [
        "",
        "## Upstream Channels",
        "| Ch | Frequency | Power (dBmV) | Modulation | Multiplex | DOCSIS | Health |",
        "|----|-----------|-------------|------------|-----------|--------|--------|",
    ]
    for ch in us:
        lines.append(
            f"| {ch.get('channel_id','')} | {ch.get('frequency','')} | {_format_optional(ch.get('power'))} "
            f"| {ch.get('modulation','')} | {ch.get('multiplex','')} "
            f"| {ch.get('docsis_version','')} | {ch.get('health','')} |"
        )

    # ── Historical context (events, speedtests, incidents) ──
    if _storage:
        if mode == "full":
            event_hours, speedtest_limit = 48, 10
        else:
            event_hours, speedtest_limit = 6, 3

        events = _storage.get_recent_events(hours=event_hours)
        if events:
            lines += [
                "",
                f"## Events (Last {event_hours}h)",
                "| Timestamp | Severity | Type | Message |",
                "|-----------|----------|------|---------|",
            ]
            for ev in events:
                # Messages can contain user text such as target labels (#1106). Escape
                # pipes, and the backslashes right before them so they are kept as text.
                message = re.sub(
                    r"(\\*)\|",
                    lambda m: m.group(1) * 2 + "\\|",
                    " ".join(str(ev["message"]).split()),
                )
                lines.append(
                    f"| {ev['timestamp']} | {ev['severity']} | {ev['event_type']} | {message} |"
                )

        speedtests = core_derived_storage(SpeedtestStorage).get_recent_speedtests(limit=speedtest_limit)
        if speedtests:
            lines += [
                "",
                f"## Speedtest Results (Last {speedtest_limit})",
                "| Timestamp | Download | Upload | Ping | Jitter | Packet Loss |",
                "|-----------|----------|--------|------|--------|-------------|",
            ]
            for st in speedtests:
                lines.append(
                    f"| {st['timestamp']} | {st.get('download_human', '')} | {st.get('upload_human', '')} "
                    f"| {st.get('ping_ms', '-')} ms | {st.get('jitter_ms', '-')} ms "
                    f"| {st.get('packet_loss_pct', '-')}% |"
                )

        if mode == "full":
            entries = core_derived_storage(JournalStorage).get_active_entries()
            if entries:
                lines += ["", "## Incident Journal"]
                for inc in entries:
                    lines.append(f"### [{inc['date']}] {inc['title']}")
                    if inc.get("description"):
                        lines.append(inc["description"])
                    lines.append("")

    # ── Dynamic reference values from active threshold profile ──
    from app import analyzer as _analyzer
    _thresh = _analyzer.get_thresholds()
    profile_name = _analyzer.active_threshold_profile()["label"] or "Active Profile"

    lines += ["", f"## Reference Values ({profile_name})", ""]

    lines += [
        "### Downstream Power (dBmV)",
        "| Modulation | Good | Tolerated | Critical |",
        "|------------|------|-----------|----------|",
    ]
    _ds = _thresh.get("downstream_power", {})
    for mod in sorted(k for k in _ds if not k.startswith("_")):
        t = _ds[mod]
        g = t.get("good", [0, 0])
        # Without a warning band the analyzer tolerates only the good band.
        w = t.get("warning", g)
        c = t.get("critical", [0, 0])
        lines.append(f"| {mod} | {g[0]} to {g[1]} | {w[0]} to {w[1]} | < {c[0]} or > {c[1]} |")

    lines += [
        "",
        "### Upstream Power (dBmV)",
        "| Channel Type | Good | Tolerated | Critical |",
        "|-------------|------|-----------|----------|",
    ]
    _us = _thresh.get("upstream_power", {})
    for key in sorted(k for k in _us if not k.startswith("_")):
        t = _us[key]
        g = t.get("good", [0, 0])
        w = t.get("warning", g)
        c = t.get("critical", [0, 0])
        if key == "ofdma":
            # Low OFDMA power is not rated, only levels below P1.6min.
            low = OFDMA_MIN_PLAUSIBLE_POWER_DBMV
            lines.append(f"| {key} | {low} to {g[1]} | {low} to {w[1]} | > {c[1]} |")
        else:
            lines.append(f"| {key} | {g[0]} to {g[1]} | {w[0]} to {w[1]} | > {c[1]} |")
    lines.append("")
    lines.append("Low upstream power on its own is rated at most marginal.")
    lines.append(
        "Low OFDMA upstream power is not rated, because the specification defines no OFDM level range; "
        f"levels below {OFDMA_MIN_PLAUSIBLE_POWER_DBMV} dBmV (DOCSIS 3.1 P1.6min) are rated marginal."
    )

    lines += [
        "",
        "### SNR / MER (dB, absolute)",
        "| Modulation | Good | Tolerated | Critical |",
        "|------------|------|-----------|----------|",
    ]
    _snr = _thresh.get("snr", {})
    for mod in sorted(k for k in _snr if not k.startswith("_")):
        t = _snr[mod]
        lines.append(
            f"| {mod} "
            f"| >= {t.get('good_min', 0)} "
            f"| >= {t.get('warning_min', t.get('good_min', 0))} "
            f"| < {t.get('critical_min', 0)} |"
        )

    _err = _thresh.get("errors", {}).get("uncorrectable_pct")
    if _err:
        lines.append("")
        lines.append(f"**Uncorrectable Errors**: Tolerated >= {_err.get('warning', 1.0)}%, Critical >= {_err.get('critical', 3.0)}%")

    lines.append("")

    lines += [
        "## Questions",
        "Please analyze this data and provide:",
        "1. Overall connection health assessment",
        "2. Channels that need attention (with reasons)",
        "3. Interpret the reported error counts; do not infer error rates without a measurement interval and denominator",
        "4. Specific recommendations to improve connection quality",
    ]
    return jsonify({"text": "\n".join(line for line in lines if line is not None)})


@data_bp.route("/api/history/delete-before", methods=["POST"])
@require_auth(session_only=True)
def api_delete_history_before():
    """Delete modem history before a local day, for example the readings from before a router reset."""
    storage = current_runtime().storage
    if not storage:
        return jsonify({"success": False, "error": "Storage not initialized"}), 503
    tz_name = get_tz_name(current_runtime().config_manager)
    data = request.get_json(silent=True)
    day = data.get("date") if isinstance(data, dict) else None
    try:
        cutoff = local_date_to_utc_range(day, tz_name)[0] if isinstance(day, str) and valid_date(day) else None
    except OverflowError:  # a day near year 1 has no UTC start in an eastern timezone
        cutoff = None
    if cutoff is None:
        return jsonify({"success": False, "error": "Invalid date"}), 400
    if day > local_today(tz_name):
        return jsonify({"success": False, "error": "The date lies in the future"}), 400
    try:
        deleted = storage.delete_history_before(cutoff, day)
    except RuntimeError:
        audit_log.warning("History deletion before %s failed partway: ip=%s", day, _get_client_ip())
        return jsonify({"success": False, "error": "Deleting the history failed. See the DOCSight log for details."}), 500
    audit_log.info("History deleted before %s: %d rows ip=%s", day, deleted, _get_client_ip())
    return jsonify({"success": True, "deleted": deleted})


@data_bp.route("/api/snapshots")
@require_auth
def api_snapshots():
    """Return list of available snapshot timestamps."""
    _storage = current_runtime().storage
    if _storage:
        return jsonify(_storage.get_snapshot_list())
    return jsonify([])


@data_bp.route("/api/snapshots/at")
@require_auth
def api_snapshot_at():
    """The snapshot nearest to a local time, or the one before or after it.

    ``time`` is wall-clock time in the configured zone, as the charts show it;
    ``step`` -1 or 1 moves to the previous or next snapshot. The previous
    snapshot's uncorrectable counter lets the panel show new errors, when both
    totals add up the same number of channels.
    """
    storage = current_runtime().storage
    if not storage:
        return jsonify({"error": "No storage"}), 500
    local = parse_local_time(request.args.get("time"))
    step = request.args.get("step", "0")
    if step not in ("-1", "0", "1"):
        return jsonify({"error": "step must be -1, 0 or 1"}), 400
    if local is None:
        return jsonify({"error": "time must be YYYY-MM-DDTHH:MM[:SS]"}), 400
    tz_name = get_tz_name(current_runtime().config_manager)
    timestamp = storage.get_snapshot_timestamp_near(local_to_utc(local.strftime("%Y-%m-%dT%H:%M:%S"), tz_name), int(step))
    snapshot = storage.get_snapshot(timestamp) if timestamp else None
    if not snapshot:
        return jsonify({"error": "Snapshot not found"}), 404
    snapshot.pop("raw_data", None)
    previous = storage.get_snapshot_summary_before(timestamp)
    snapshot["summary"]["ds_uncorrectable_channels"] = uncorrectable_channels(snapshot["summary"])
    payload = {
        "snapshot": snapshot,
        "previous_uncorrectable": previous.get("ds_uncorrectable_errors") if previous else None,
        "previous_uncorrectable_channels": uncorrectable_channels(previous) if previous else None,
        "has_previous": previous is not None,
        "has_next": storage.get_snapshot_timestamp_near(timestamp, 1) is not None,
    }
    localize_timestamps(snapshot, tz_name)
    return jsonify(payload)


@data_bp.route("/api/snapshots/<path:timestamp>")
@require_auth
def api_snapshot(timestamp):
    """Return full analysis for a specific snapshot."""
    _storage = current_runtime().storage
    if not _storage:
        return jsonify({"error": "No storage"}), 500
    snap = _storage.get_snapshot(timestamp)
    if not snap:
        return jsonify({"error": "Snapshot not found"}), 404
    snap.pop("raw_data", None)
    return jsonify(snap)
