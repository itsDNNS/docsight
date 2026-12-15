"""Collector for Connection Monitor - orchestrates probing, storage, and events."""

import logging
import os
import time
from concurrent.futures import ThreadPoolExecutor, wait

from app.collectors.base import Collector, CollectorResult
from app.modules.connection_monitor.event_rules import ConnectionEventRules
from app.modules.connection_monitor.probe import ProbeEngine, timeout_result
from app.modules.connection_monitor.storage import ConnectionMonitorStorage
from app.modules.connection_monitor.traceroute_probe import TracerouteProbe
from app.modules.connection_monitor import hop_session
from app.modules.connection_monitor.traceroute_trigger import TracerouteTrigger
from app.tz import get_tz_name

logger = logging.getLogger(__name__)

# Run retention cleanup every 15 minutes, not every collect cycle
_CLEANUP_INTERVAL_S = 900

# Probe interval bounds for the "connection_monitor_poll_interval_ms" setting
_DEFAULT_PROBE_INTERVAL_MS = 5000
_MIN_PROBE_INTERVAL_MS = 1000
_MAX_PROBE_INTERVAL_MS = 300_000

# The 1 s collector loop can wake slightly early; do not skip a due probe for that
_DUE_TOLERANCE_S = 0.05


def configured_probe_interval_ms(config_mgr) -> int:
    """Probe interval from settings, bounded; unreadable values use the default."""
    try:
        # ConfigManager.get() casts INT keys itself and can still raise,
        # e.g. for an invalid environment variable override.
        interval_ms = int(config_mgr.get(
            "connection_monitor_poll_interval_ms", _DEFAULT_PROBE_INTERVAL_MS
        ))
    except (TypeError, ValueError, OverflowError):
        return _DEFAULT_PROBE_INTERVAL_MS
    return min(max(interval_ms, _MIN_PROBE_INTERVAL_MS), _MAX_PROBE_INTERVAL_MS)


def recorded_hop_target(config_mgr) -> int:
    """The target whose hops are recorded, 0 for none; an unreadable value turns the recording off."""
    try:
        return int(config_mgr.get("connection_monitor_hop_record_target", 0) or 0)
    except (TypeError, ValueError, OverflowError):
        return 0


class ConnectionMonitorCollector(Collector):
    """Always-on latency collector with per-target timing."""

    name = "connection_monitor"

    def __init__(self, config_mgr, storage, web, **kwargs):
        super().__init__(poll_interval_seconds=1)
        self._config_mgr = config_mgr
        self._core_storage = storage
        self._web = web

        method = config_mgr.get("connection_monitor_probe_method", "auto")
        self._probe = ProbeEngine(method=method)
        self._traceroute_probe = TracerouteProbe()
        self._last_probe: dict[int, float] = {}
        self._last_cleanup = 0.0
        self._event_rules = ConnectionEventRules(
            outage_threshold=int(config_mgr.get("connection_monitor_outage_threshold", 5)),
            loss_warning_pct=float(config_mgr.get("connection_monitor_loss_warning_pct", 2.0)),
        )

        self._cm_storage = ConnectionMonitorStorage(os.path.join(config_mgr.data_dir, "connection_monitor.db"))
        self._traceroute_trigger = TracerouteTrigger(
            probe=self._traceroute_probe,
            storage=self._cm_storage,
        )

        self._seeded = False
        self._notifier = None
        self._smart_capture = None

    def set_notifier(self, notifier):
        """Inject notification dispatcher for event alerts."""
        self._notifier = notifier

    def set_smart_capture(self, smart_capture):
        """Inject Smart Capture engine for event evaluation."""
        self._smart_capture = smart_capture

    def is_enabled(self) -> bool:
        return bool(self._config_mgr.get("connection_monitor_enabled", False))

    def should_poll(self) -> bool:
        """Always return True - per-target timing is managed internally."""
        return True

    def collect(self) -> CollectorResult:
        try:
            self._ensure_default_targets()
            interval_ms = configured_probe_interval_ms(self._config_mgr)
            all_targets = self._cm_storage.get_targets()
            self._sync_target_intervals(all_targets, interval_ms)
            self._sync_hop_recording(all_targets)
            # Upkeep also runs while no target is probed, so recorded hops are still aggregated.
            self._maintain()
            targets = [t for t in all_targets if t["enabled"]]
            if not targets:
                return CollectorResult(source=self.name)

            # Determine which targets are due
            now = time.time()
            due = []
            for t in targets:
                interval_s = interval_ms / 1000.0
                last = self._last_probe.get(t["id"], 0)
                if now - last >= interval_s - _DUE_TOLERANCE_S:
                    due.append(t)

            if not due:
                return CollectorResult(source=self.name)

            # Probe all due targets in parallel
            samples = self._probe_targets(due, now)

            # Save samples
            if samples:
                self._cm_storage.save_samples(samples)

            # Check events
            self._check_events(samples, due)

            return CollectorResult(source=self.name, data={"probed": len(due)})
        except Exception as exc:
            logger.exception("Connection Monitor collect error")
            return CollectorResult(source=self.name, success=False, error=str(exc))

    def _maintain(self):
        """Periodic aggregation and retention cleanup."""
        now = time.time()
        if now - self._last_cleanup < _CLEANUP_INTERVAL_S:
            return
        tz_name = get_tz_name(self._config_mgr)
        self._cm_storage.aggregate(tz_name)
        retention = int(self._config_mgr.get("connection_monitor_retention_days", 0))
        self._cm_storage.cleanup(retention, tz_name)
        self._cm_storage.cleanup_traces(retention, tz_name)
        self._last_cleanup = now

    def _probe_targets(self, targets: list[dict], now: float) -> list[dict]:
        """Probe targets in parallel and return sample dicts."""
        samples = []
        pool = ThreadPoolExecutor(
            max_workers=max(len(targets), 1),
            thread_name_prefix="cm-probe",
        )
        try:
            futures = {
                pool.submit(self._probe.probe, t["host"], t["tcp_port"]): t
                for t in targets
            }
            done, _ = wait(futures, timeout=5)
            for future, target in futures.items():
                if future not in done:
                    logger.warning("Probe of target %s did not finish in time", target["id"])
                    result = timeout_result("timeout")
                else:
                    try:
                        result = future.result()
                    except Exception as exc:
                        logger.warning("Probe of target %s failed: %s", target["id"], exc)
                        result = timeout_result("error")

                self._last_probe[target["id"]] = now
                samples.append({
                    "target_id": target["id"],
                    "timestamp": now,
                    "latency_ms": result.latency_ms,
                    "timeout": result.timeout,
                    "probe_method": result.method,
                })
        finally:
            pool.shutdown(wait=False, cancel_futures=True)
        return samples

    def _check_events(self, samples: list[dict], targets: list[dict]):
        """Run event rules and save any emitted events.

        Events snapshot the label and host of the probed target, so they
        keep naming it after it is renamed or deleted (#1106).
        """
        identity = {
            t["id"]: {"target_label": t.get("label"), "target_host": t.get("host")}
            for t in targets
        }
        all_events = []
        for s in samples:
            events = self._event_rules.check_probe_result(
                target_id=s["target_id"], timeout=s["timeout"],
                **identity.get(s["target_id"], {}),
            )
            all_events.extend(events)

        # Check windowed packet loss stats per probed target
        window_seconds = 60
        checked_targets = set()
        for s in samples:
            tid = s["target_id"]
            if tid in checked_targets:
                continue
            checked_targets.add(tid)
            summary = self._cm_storage.get_summary(tid, window_seconds=window_seconds)
            loss_pct = summary.get("packet_loss_pct") or 0.0
            events = self._event_rules.check_window_stats(
                target_id=tid, packet_loss_pct=loss_pct, window_seconds=window_seconds,
                **identity.get(tid, {}),
            )
            all_events.extend(events)

        for event in all_events:
            self._traceroute_trigger.on_event(event)

        if all_events:
            self._core_storage.save_events_with_ids(all_events)
            if self._notifier:
                self._notifier.dispatch(all_events)
            if self._smart_capture:
                self._smart_capture.evaluate(all_events)

    def _sync_target_intervals(self, targets: list[dict], interval_ms: int):
        """Keep stored per-target intervals equal to the configured interval.

        Consumers such as the correlation view read a target's
        poll_interval_ms to know how long one raw sample covers.
        """
        for t in targets:
            if t["poll_interval_ms"] != interval_ms:
                self._cm_storage.update_target(t["id"], poll_interval_ms=interval_ms)
                t["poll_interval_ms"] = interval_ms

    def _sync_hop_recording(self, targets: list[dict]):
        """Renew the hop recording of the chosen enabled target; it ends once the monitor stops renewing it."""
        chosen = recorded_hop_target(self._config_mgr)
        target = next((t for t in targets if t["id"] == chosen and t["enabled"] and t["host"].strip()), None)
        if target or self._web.derived_storage.value(hop_session.RUNTIME_KEY, None):
            hop_session.shared(self._web).record(
                target and target["id"], target and target["host"], self._cm_storage.save_hop_round
            )

    def _ensure_default_targets(self):
        """Seed default targets on first enable."""
        if self._seeded:
            return
        self._seeded = True
        if not self._cm_storage.get_targets():
            self._cm_storage.create_target("Cloudflare DNS", "1.1.1.1")
            self._cm_storage.create_target("Google DNS", "8.8.8.8")
            logger.info("Connection Monitor: seeded default targets")

    def get_storage(self) -> ConnectionMonitorStorage:
        """Expose storage for routes."""
        return self._cm_storage

    def stop(self):
        """Shutdown background resources."""
        self._traceroute_trigger.shutdown()
        hops = self._web.derived_storage.value(hop_session.RUNTIME_KEY, None)
        if hops:
            hops.stop()
