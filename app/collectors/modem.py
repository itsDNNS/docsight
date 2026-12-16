"""Modem collector -- DOCSIS data, analysis, events, MQTT, storage."""

from __future__ import annotations

from contextlib import nullcontext
import logging
import threading
import time

from .base import Collector, CollectorResult
from ..analyzer import (
    _recent_spike_active,
    apply_cumulative_error_baseline,
    apply_spike_suppression,
)
from ..drivers.generic import GenericDriver
from ..gaming_index import compute_gaming_index
from ..modem_diagnosis import NoDocsisChannelsError
from ..storage import sqlite
from ..types import ConnectionInfo, DeviceInfo
from ..tz import utc_now

log = logging.getLogger("docsis.collector.modem")


class _CollectorStopped(Exception):
    """Internal abort signal raised when an in-flight collect observes stop()."""


def format_uptime(seconds: int) -> str:
    """Format uptime seconds into a human-readable string: Xd Yh Zm."""
    if seconds is None:
        return "unknown"

    days = seconds // (24 * 3600)
    seconds %= (24 * 3600)
    hours = seconds // 3600
    seconds %= 3600
    minutes = seconds // 60

    return f"{days}d {hours}h {minutes}m"


def ensure_docsis_channels(driver, analysis) -> None:
    """Reject empty channel reads from DOCSIS drivers; GenericDriver is exempt."""
    if isinstance(driver, GenericDriver):
        return
    if not analysis.get("ds_channels") and not analysis.get("us_channels"):
        raise NoDocsisChannelsError()


class AnalysisCollector(Collector):
    """Analyzes DOCSIS data, publishes it to MQTT, stores it and detects events."""

    _log = log
    _events_message = "Detected %d event(s)"

    def __init__(self, analyzer_fn, event_detector, storage, mqtt_pub, web, poll_interval, notifier=None, smart_capture=None):
        super().__init__(poll_interval)
        self._analyzer = analyzer_fn
        self._event_detector = event_detector
        self._storage = storage
        self._mqtt_pub = mqtt_pub
        self._web = web
        self._notifier = notifier
        self._smart_capture = smart_capture
        # Connection count of the publisher when discovery was last sent.
        self._discovery_connection = None
        self._stopped: threading.Event | None = None
        self._publish_lock: threading.RLock | None = None

    def _check_stopped(self) -> None:
        if self._stopped is not None and self._stopped.is_set():
            raise _CollectorStopped()

    def _publish(self, fn, *args, db_write: bool = False, **kwargs):
        if self._publish_lock is None:
            return fn(*args, **kwargs)
        # Acquire database_write_lock before _publish_lock so stop() never waits on a blocked DB lock.
        db_lock = sqlite.database_write_lock(self._storage.db_path) if db_write else nullcontext()
        with db_lock, self._publish_lock:
            self._check_stopped()
            return fn(*args, **kwargs)

    def _process(self, data, *, is_demo=False) -> CollectorResult:
        previous_analysis = self._storage.get_latest_snapshot()
        last_spike_ts = self._storage.get_latest_spike_timestamp()
        analysis = self._analyzer(data)
        if not is_demo:
            ensure_docsis_channels(self._driver, analysis)
        apply_cumulative_error_baseline(
            analysis,
            previous_analysis,
            recent_spike_active=_recent_spike_active(last_spike_ts),
        )
        apply_spike_suppression(analysis, last_spike_ts)

        # MQTT publishing
        # Skipped while the broker is unreachable; discovery is sent again
        # after every (re)connect, so a restarted broker gets its sensors back.
        if self._mqtt_pub and self._mqtt_pub.is_connected:
            connection = self._mqtt_pub.connection_count
            if self._discovery_connection != connection:
                self._check_stopped()
                self._mqtt_pub.publish_discovery(self._device_info)
                self._check_stopped()
                self._mqtt_pub.publish_channel_discovery(
                    analysis["ds_channels"], analysis["us_channels"], self._device_info
                )
                self._discovery_connection = connection
                time.sleep(1)
            speedtest = self._web.get_state().get("speedtest_latest")
            gi = compute_gaming_index(speedtest)
            self._check_stopped()
            self._mqtt_pub.publish_data(analysis, gaming_index=gi)

        # Web state + persistent storage; demo snapshots keep no raw modem data.
        self._publish(self._web.update_state, analysis=analysis)
        snapshot_id = self._publish(
            self._storage.save_snapshot, analysis, is_demo=is_demo, raw_data=None if is_demo else data, db_write=True
        )

        # Event detection
        events = self._event_detector.check(analysis, snapshot_id=snapshot_id)
        if events:
            self._publish(self._storage.save_events_with_ids, events, is_demo=is_demo, db_write=True)
            self._log.info(self._events_message, len(events))
            if self._notifier:
                self._check_stopped()
                self._notifier.dispatch(events)
            if self._smart_capture:
                self._check_stopped()
                self._smart_capture.evaluate(events)

        self._check_stopped()
        return CollectorResult(source=self.name, data=analysis)


class ModemCollector(AnalysisCollector):
    """Collects DOCSIS data from a modem driver and runs the analysis pipeline."""

    name = "modem"

    def __init__(self, driver, analyzer_fn, event_detector, storage, mqtt_pub, web, poll_interval, notifier=None, smart_capture=None):
        super().__init__(analyzer_fn, event_detector, storage, mqtt_pub, web, poll_interval, notifier, smart_capture)
        self._driver = driver
        self._device_info: DeviceInfo | None = None
        self._connection_info: ConnectionInfo | None = None
        self._stopped = threading.Event()
        self._publish_lock = threading.RLock()
        self._event_detector.seed(self._storage.get_latest_snapshot())

    def stop(self) -> None:
        """Stop this collector and wait only for an already started web/storage write."""
        self._stopped.set()
        with self._publish_lock:
            pass

    def collect(self) -> CollectorResult:
        try:
            return self._collect()
        except _CollectorStopped:
            return CollectorResult(source=self.name, success=False, error="Collector stopped")

    def _collect(self) -> CollectorResult:
        try:
            self._driver.login()
        except Exception as exc:
            exc.modem_stage = "login"  # lets the poll error tell login and reading failures apart
            raise

        first_fetch = self._device_info is None
        self._device_info = self._driver.get_device_info()
        if first_fetch:
            log.info(
                "Model: %s (%s, %s)",
                self._device_info.get("model", "?"),
                self._device_info.get("sw_version", "?"),
                self._device_info.get("docsis_status", "?"),
            )
        self._publish(self._web.update_state, device_info=self._device_info)

        # Device state tracking (reboots, sw updates, IP changes)
        if self._device_info:
            uptime = self._device_info.get("uptime_seconds")
            sw_version = self._device_info.get("sw_version")
            ipv4 = self._device_info.get("wan_ipv4")
            ipv6 = self._device_info.get("wan_ipv6")
            reboot_reason = self._device_info.get("reboot_reason")

            old_state = self._storage.get_device_state()
            now_iso = utc_now()

            events_to_log = []

            # Detection: Compare current poll with last known state from DB
            sw_changed = False
            uptime_decreased = False
            ip_changed = False

            old_sw = old_state.get("sw_version") if old_state else None
            if sw_version and old_sw and sw_version != old_sw:
                sw_changed = True

            old_uptime = old_state.get("uptime_seconds") if old_state else None
            if uptime is not None and old_uptime is not None and uptime < old_uptime:
                uptime_decreased = True

            # IP change detection for both IPv4 and IPv6
            old_ipv4 = old_state.get("wan_ipv4") if old_state else None
            old_ipv6 = old_state.get("wan_ipv6") if old_state else None

            ipv4_changed = ipv4 and old_ipv4 and ipv4 != old_ipv4
            ipv6_changed = ipv6 and old_ipv6 and ipv6 != old_ipv6
            if ipv4_changed or ipv6_changed:
                ip_changed = True

            # Format IP change snippet for inclusion in reboot/update messages
            ip_msg = ""
            if ip_changed:
                if ipv4_changed and ipv6_changed:
                    ip_msg = f"WAN IPv4/v6: {old_ipv4} / {old_ipv6} → {ipv4} / {ipv6}"
                elif ipv4_changed:
                    ip_msg = f"WAN IPv4: {old_ipv4} → {ipv4}"
                else:
                    ip_msg = f"WAN IPv6: {old_ipv6} → {ipv6}"

            # Construct parts for inclusion in messages
            uptime_fmt = format_uptime(old_uptime)
            msg_parts = []
            if uptime_fmt != "unknown":
                msg_parts.append(f"Prior uptime: {uptime_fmt}")

            # Priority 1: Software Update (usually implies a reboot)
            if sw_changed:
                msg_parts.append(f"SW: {old_sw} → {sw_version}")
                if ip_changed:
                    msg_parts.append(ip_msg)
                if reboot_reason:
                    msg_parts.append(f"Reason: {reboot_reason}")
                
                events_to_log.append({
                    "timestamp": now_iso,
                    "severity": "info",
                    "event_type": "device_sw_update",
                    "message": ", ".join(msg_parts),
                    "details": {"old_sw": old_sw, "new_sw": sw_version, "reboot_reason": reboot_reason, "prior_uptime": old_uptime, "ip_changed": ip_changed}
                })
            # Priority 2: Standard Reboot (uptime drop without SW change)
            elif uptime_decreased:
                if ip_changed:
                    msg_parts.append(ip_msg)
                if reboot_reason:
                    msg_parts.append(f"Reason: {reboot_reason}")
                
                events_to_log.append({
                    "timestamp": now_iso,
                    "severity": "warning",
                    "event_type": "device_reboot",
                    "message": ", ".join(msg_parts),
                    "details": {"reboot_reason": reboot_reason, "prior_uptime": old_uptime, "ip_changed": ip_changed}
                })
            # Priority 3: Standalone IP change (no reboot detected)
            elif ip_changed:
                events_to_log.append({
                    "timestamp": now_iso,
                    "severity": "info",
                    "event_type": "device_ip_change",
                    "message": ip_msg,
                    "details": {"old_ipv4": old_ipv4, "new_ipv4": ipv4, "old_ipv6": old_ipv6, "new_ipv6": ipv6}
                })

            if events_to_log:
                self._publish(self._storage.save_events, events_to_log, db_write=True)
                if self._notifier:
                    self._check_stopped()
                    self._notifier.dispatch(events_to_log)

            # Update the state database to hold the current 'last known' values.
            self._publish(
                self._storage.update_device_state,
                uptime if uptime is not None else old_uptime,
                sw_version if sw_version is not None else old_sw,
                ipv4 if ipv4 is not None else old_ipv4,
                ipv6 if ipv6 is not None else old_ipv6,
                now_iso,
                db_write=True,
            )

        if self._connection_info is None:
            self._connection_info = self._driver.get_connection_info() or None
            if self._connection_info:
                ds = (self._connection_info.get("max_downstream_kbps") or 0) // 1000
                us = (self._connection_info.get("max_upstream_kbps") or 0) // 1000
                conn_type = self._connection_info.get("connection_type", "")
                log.info("Connection: %d/%d Mbit/s (%s)", ds, us, conn_type)
                self._publish(self._web.update_state, connection_info=self._connection_info)

        return self._process(self._driver.get_docsis_data())
