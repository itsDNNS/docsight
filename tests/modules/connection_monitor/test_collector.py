"""Tests for Connection Monitor collector."""

import logging
import time
from unittest.mock import MagicMock, patch
import pytest

from app.modules.connection_monitor.collector import ConnectionMonitorCollector
from app.modules.connection_monitor.probe import ProbeResult


@pytest.fixture
def mock_deps(tmp_path):
    config_mgr = MagicMock(data_dir=str(tmp_path))
    config_mgr.get.side_effect = lambda key, default=None: {
        "connection_monitor_enabled": True,
        "connection_monitor_poll_interval_ms": 5000,
        "connection_monitor_probe_method": "tcp",
        "connection_monitor_retention_days": 0,
        "connection_monitor_outage_threshold": 5,
        "connection_monitor_loss_warning_pct": 2.0,
    }.get(key, default)
    storage = MagicMock()
    web = MagicMock()
    return config_mgr, storage, web


class TestCollectorInit:
    def test_creates_with_1s_base_interval(self, mock_deps):
        config_mgr, storage, web = mock_deps
        with patch("app.modules.connection_monitor.collector.ProbeEngine"):
            collector = ConnectionMonitorCollector(
                config_mgr=config_mgr, storage=storage, web=web
            )
            assert collector._poll_interval_seconds == 1

    def test_should_poll_always_true(self, mock_deps):
        config_mgr, storage, web = mock_deps
        with patch("app.modules.connection_monitor.collector.ProbeEngine"):
            collector = ConnectionMonitorCollector(
                config_mgr=config_mgr, storage=storage, web=web
            )
            assert collector.should_poll() is True


class TestCollectorEnabled:
    def test_enabled_when_config_true(self, mock_deps):
        config_mgr, storage, web = mock_deps
        with patch("app.modules.connection_monitor.collector.ProbeEngine"):
            collector = ConnectionMonitorCollector(
                config_mgr=config_mgr, storage=storage, web=web
            )
            assert collector.is_enabled() is True

    def test_disabled_when_config_false(self, mock_deps):
        config_mgr, storage, web = mock_deps
        config_mgr.get.side_effect = lambda key, default=None: {
            "connection_monitor_enabled": False,
        }.get(key, default)
        with patch("app.modules.connection_monitor.collector.ProbeEngine"):
            collector = ConnectionMonitorCollector(
                config_mgr=config_mgr, storage=storage, web=web
            )
            assert collector.is_enabled() is False


class TestCollect:
    def test_always_returns_ok(self, mock_deps):
        config_mgr, storage, web = mock_deps
        with patch("app.modules.connection_monitor.collector.ProbeEngine") as MockEngine:
            mock_engine = MockEngine.return_value
            mock_engine.probe.return_value = ProbeResult(
                latency_ms=None, timeout=True, method="tcp"
            )
            collector = ConnectionMonitorCollector(
                config_mgr=config_mgr, storage=storage, web=web
            )
            # Force a target to be due
            collector._cm_storage = MagicMock()
            collector._cm_storage.get_targets.return_value = [
                {"id": 1, "host": "1.1.1.1", "enabled": True,
                 "poll_interval_ms": 5000, "probe_method": "tcp", "tcp_port": 443},
            ]
            collector._cm_storage.get_summary.return_value = {
                "sample_count": 1, "packet_loss_pct": 0.0,
            }
            collector._last_probe = {}
            result = collector.collect()
            assert result.success is True

    def test_each_target_is_probed_on_its_own_port(self, mock_deps):
        config_mgr, storage, web = mock_deps
        with patch("app.modules.connection_monitor.collector.ProbeEngine") as MockEngine:
            probe = MockEngine.return_value.probe
            probe.return_value = ProbeResult(latency_ms=1.0, timeout=False, method="tcp")
            collector = ConnectionMonitorCollector(config_mgr=config_mgr, storage=storage, web=web)
            collector._cm_storage = MagicMock()
            collector._cm_storage.get_targets.return_value = [
                {"id": 1, "host": "192.0.2.1", "enabled": True,
                 "poll_interval_ms": 5000, "probe_method": "tcp", "tcp_port": 8443},
            ]
            collector._cm_storage.get_summary.return_value = {"sample_count": 1, "packet_loss_pct": 0.0}
            collector._last_probe = {}
            collector.collect()
        probe.assert_called_once_with("192.0.2.1", 8443)

    def test_skips_targets_not_due(self, mock_deps):
        config_mgr, storage, web = mock_deps
        with patch("app.modules.connection_monitor.collector.ProbeEngine") as MockEngine:
            mock_engine = MockEngine.return_value
            collector = ConnectionMonitorCollector(
                config_mgr=config_mgr, storage=storage, web=web
            )
            collector._cm_storage = MagicMock()
            collector._cm_storage.get_targets.return_value = [
                {"id": 1, "host": "1.1.1.1", "enabled": True,
                 "poll_interval_ms": 5000, "probe_method": "tcp", "tcp_port": 443},
            ]
            # Set last probe to now - target is not due
            collector._last_probe = {1: time.time()}
            collector.collect()
            mock_engine.probe.assert_not_called()


class TestCleanupCycle:
    def test_aggregation_called_before_cleanup(self, mock_deps):
        """The cleanup cycle should call aggregate() before cleanup()."""
        config_mgr, storage, web = mock_deps
        config_mgr.get.side_effect = lambda key, default=None: {
            "connection_monitor_enabled": True,
            "connection_monitor_poll_interval_ms": 5000,
            "connection_monitor_probe_method": "tcp",
            "connection_monitor_retention_days": "7",
            "timezone": "Europe/Berlin",
            "connection_monitor_outage_threshold": 5,
            "connection_monitor_loss_warning_pct": 2.0,
        }.get(key, default)
        with patch("app.modules.connection_monitor.collector.ProbeEngine") as MockEngine:
            mock_engine = MockEngine.return_value
            mock_engine.probe.return_value = ProbeResult(
                latency_ms=None, timeout=True, method="tcp"
            )
            collector = ConnectionMonitorCollector(
                config_mgr=config_mgr, storage=storage, web=web
            )
            collector._cm_storage = MagicMock()
            collector._cm_storage.get_targets.return_value = [
                {"id": 1, "host": "1.1.1.1", "enabled": True,
                 "poll_interval_ms": 5000, "probe_method": "tcp", "tcp_port": 443},
            ]
            collector._cm_storage.get_summary.return_value = {
                "sample_count": 1, "packet_loss_pct": 0.0,
            }
            collector._last_probe = {}
            # Force cleanup to run by setting last_cleanup far in the past
            collector._last_cleanup = 0.0

            call_order = []
            collector._cm_storage.aggregate.side_effect = lambda *a: call_order.append("aggregate")
            collector._cm_storage.cleanup.side_effect = lambda *a, **kw: call_order.append("cleanup")

            collector.collect()

            mock_agg = collector._cm_storage.aggregate
            mock_clean = collector._cm_storage.cleanup
            mock_agg.assert_called_once_with("Europe/Berlin")
            mock_clean.assert_called_once_with(7, "Europe/Berlin")
            # Verify order: aggregate was called before cleanup
            assert call_order == ["aggregate", "cleanup"]


def _config(interval_ms):
    values = {
        "connection_monitor_enabled": True,
        "connection_monitor_poll_interval_ms": interval_ms,
        "connection_monitor_probe_method": "tcp",
        "connection_monitor_retention_days": 0,
        "connection_monitor_outage_threshold": 5,
        "connection_monitor_loss_warning_pct": 2.0,
    }
    return lambda key, default=None: values.get(key, default)


class TestProbeInterval:
    """The configured probe interval drives probing (issue #873)."""

    def _collector(self, mock_deps, interval_ms, stored_interval_ms=5000):
        config_mgr, storage, web = mock_deps
        config_mgr.get.side_effect = _config(interval_ms)
        with patch("app.modules.connection_monitor.collector.ProbeEngine") as MockEngine:
            MockEngine.return_value.probe.return_value = ProbeResult(
                latency_ms=10.0, timeout=False, method="tcp"
            )
            collector = ConnectionMonitorCollector(
                config_mgr=config_mgr, storage=storage, web=web
            )
        collector._cm_storage = MagicMock()
        collector._cm_storage.get_targets.return_value = [
            {"id": 1, "host": "1.1.1.1", "enabled": True,
             "poll_interval_ms": stored_interval_ms, "probe_method": "tcp", "tcp_port": 443},
        ]
        collector._cm_storage.get_summary.return_value = {
            "sample_count": 1, "packet_loss_pct": 0.0,
        }
        collector._seeded = True
        collector._last_cleanup = time.time()
        return collector

    def test_configured_interval_makes_target_due_sooner(self, mock_deps):
        collector = self._collector(mock_deps, 1000)
        collector._last_probe = {1: time.time() - 1.5}
        result = collector.collect()
        assert result.data == {"probed": 1}
        collector._probe.probe.assert_called_once()

    def test_target_not_due_within_configured_interval(self, mock_deps):
        collector = self._collector(mock_deps, 10000, stored_interval_ms=1000)
        collector._last_probe = {1: time.time() - 6}
        collector.collect()
        collector._probe.probe.assert_not_called()

    def test_slightly_early_wakeup_still_probes(self, mock_deps):
        collector = self._collector(mock_deps, 1000, stored_interval_ms=1000)
        collector._last_probe = {1: time.time() - 0.97}
        collector.collect()
        collector._probe.probe.assert_called_once()

    def test_disabled_targets_are_synced_but_not_probed(self, mock_deps):
        collector = self._collector(mock_deps, 1000)
        collector._cm_storage.get_targets.return_value = [
            {"id": 2, "host": "", "enabled": False,
             "poll_interval_ms": 5000, "probe_method": "tcp", "tcp_port": 443},
        ]
        collector.collect()
        collector._cm_storage.update_target.assert_called_once_with(2, poll_interval_ms=1000)
        collector._probe.probe.assert_not_called()

    def test_stored_target_interval_follows_configuration(self, mock_deps):
        collector = self._collector(mock_deps, 1000)
        collector._last_probe = {1: time.time()}
        collector.collect()
        collector._cm_storage.update_target.assert_called_once_with(1, poll_interval_ms=1000)

    def test_no_write_when_target_already_matches(self, mock_deps):
        collector = self._collector(mock_deps, 1000, stored_interval_ms=1000)
        collector._last_probe = {1: time.time()}
        collector.collect()
        collector._cm_storage.update_target.assert_not_called()

    @pytest.mark.parametrize("configured, effective", [
        (200, 1000),
        (0, 1000),
        (-5000, 1000),
        ("2000", 2000),
        (86_400_000, 300_000),
        (10**20, 300_000),
        ("not-a-number", 5000),
        (None, 5000),
        (float("inf"), 5000),
    ])
    def test_invalid_or_too_small_values_are_bounded(self, mock_deps, configured, effective):
        collector = self._collector(mock_deps, configured, stored_interval_ms=effective)
        collector._last_probe = {1: time.time()}
        collector.collect()
        collector._cm_storage.update_target.assert_not_called()

    def test_real_storage_reports_configured_interval(self, mock_deps):
        config_mgr, storage, web = mock_deps
        config_mgr.get.side_effect = _config(1000)
        with patch("app.modules.connection_monitor.collector.ProbeEngine") as MockEngine:
            MockEngine.return_value.probe.return_value = ProbeResult(
                latency_ms=10.0, timeout=False, method="tcp"
            )
            collector = ConnectionMonitorCollector(
                config_mgr=config_mgr, storage=storage, web=web
            )
        collector.collect()  # seeds the default targets with the stored 5000 ms default
        collector.collect()
        intervals = {t["label"]: t["poll_interval_ms"] for t in collector.get_storage().get_targets()}
        assert intervals == {"Cloudflare DNS": 1000, "Google DNS": 1000}


@pytest.mark.parametrize("stored", ["1500.5", "1e3", "abc"])
def test_unreadable_stored_interval_does_not_stop_probing(tmp_path, monkeypatch, stored):
    """Values older versions could store (#875) fall back to 5000 ms instead of stopping probes."""
    import json
    import os

    import app.config as config_module
    from app.config import ConfigManager

    # The module loader registers manifest integer defaults as INT keys at startup.
    monkeypatch.setattr(
        config_module, "INT_KEYS", config_module.INT_KEYS | {"connection_monitor_poll_interval_ms"}
    )
    data_dir = tmp_path / "cfg"
    os.makedirs(data_dir)
    (data_dir / "config.json").write_text(json.dumps(
        {"connection_monitor_enabled": True, "connection_monitor_poll_interval_ms": stored}
    ))
    config_mgr = ConfigManager(str(data_dir))
    with patch("app.modules.connection_monitor.collector.ProbeEngine") as MockEngine:
        MockEngine.return_value.probe.return_value = ProbeResult(
            latency_ms=10.0, timeout=False, method="tcp"
        )
        collector = ConnectionMonitorCollector(
            config_mgr=config_mgr, storage=MagicMock(), web=MagicMock()
        )
    result = collector.collect()
    assert result.success is True
    assert result.data == {"probed": 2}
    assert {t["poll_interval_ms"] for t in collector.get_storage().get_targets()} == {5000}


@pytest.fixture
def offline_collector(mock_deps, tmp_path):
    """Collector on real storage without network: probes and traceroutes are stubbed."""
    from types import SimpleNamespace

    from app.storage import SnapshotStorage

    config_mgr, _storage, web = mock_deps
    core = SnapshotStorage(str(tmp_path / "docsis_history.db"), max_days=7)
    with patch("app.modules.connection_monitor.collector.ProbeEngine") as MockEngine, \
            patch("app.modules.connection_monitor.collector.TracerouteProbe"):
        MockEngine.return_value.probe.return_value = ProbeResult(
            latency_ms=None, timeout=True, method="tcp"
        )
        collector = ConnectionMonitorCollector(
            config_mgr=config_mgr, storage=core, web=web
        )
    collector._traceroute_probe.run.return_value = SimpleNamespace(hops=[])
    collector._seeded = True
    collector._last_cleanup = time.time()
    try:
        yield collector, core
    finally:
        collector.stop()


class TestEventTargetIdentity:
    """Repro of #1106: create two targets, delete the first, create another."""

    def test_events_name_targets_after_delete_and_survive_rename_and_delete(
        self, offline_collector, tmp_path,
    ):
        from app.storage import SnapshotStorage

        collector, core = offline_collector
        cm = collector.get_storage()
        first = cm.create_target("First", "192.0.2.1")
        second = cm.create_target("Second", "192.0.2.2")
        cm.delete_target(first)
        third = cm.create_target("Third", "192.0.2.3")

        # Stable keys stay as they are: two live targets with IDs 2 and 3.
        assert (second, third) == (2, 3)
        assert [t["id"] for t in cm.get_targets()] == [2, 3]

        for _ in range(5):
            collector._last_probe = {}
            collector.collect()

        def unreachable():
            return {
                e["details"]["target_id"]: e
                for e in core.get_events(event_type="cm_target_unreachable")
            }

        events = unreachable()
        assert set(events) == {2, 3}
        assert events[3]["message"] == "Target Third (192.0.2.3) unreachable (5 consecutive timeouts)"
        assert events[3]["details"]["target_label"] == "Third"
        assert events[3]["details"]["target_host"] == "192.0.2.3"
        assert events[2]["details"]["target_label"] == "Second"

        # Renaming or deleting a target later does not rewrite its history,
        # also not after the storage is opened again.
        cm.update_target(third, label="Renamed", host="198.51.100.3")
        cm.delete_target(second)
        core = SnapshotStorage(str(tmp_path / "docsis_history.db"), max_days=7)
        events = unreachable()
        assert events[3]["details"]["target_label"] == "Third"
        assert events[3]["details"]["target_host"] == "192.0.2.3"
        assert events[2]["message"] == "Target Second (192.0.2.2) unreachable (5 consecutive timeouts)"


class TestTargetDeletedDuringCycle:
    def test_deleting_a_target_while_it_is_probed_keeps_the_cycle(self, offline_collector):
        """A target deleted after the cycle loaded it must not abort the other targets.

        Its samples reference a target row that no longer exists, so storing
        them would violate the foreign key and roll back every sample of the cycle.
        """
        collector, core = offline_collector
        cm = collector.get_storage()
        doomed = cm.create_target("Doomed", "192.0.2.10")
        kept = cm.create_target("Kept", "192.0.2.11")

        def probe(host, port):
            if host == "192.0.2.10":
                cm.delete_target(doomed)  # the user deletes it while the cycle runs
            return ProbeResult(latency_ms=None, timeout=True, method="tcp")

        collector._probe.probe.side_effect = probe

        result = collector.collect()

        assert result.success is True, result.error
        assert cm.get_target(doomed) is None
        assert cm.get_summary(kept, window_seconds=60)["sample_count"] == 1
        warnings = core.get_events(event_type="cm_packet_loss_warning")
        assert [e["details"]["target_label"] for e in warnings] == ["Kept"]


def test_hanging_probe_keeps_the_samples_of_the_other_targets(mock_deps, caplog):
    import concurrent.futures
    import threading

    config_mgr, storage, web = mock_deps
    release = threading.Event()

    def probe(host, port):
        if host == "192.0.2.2":
            release.wait(5)
        return ProbeResult(latency_ms=1.5, timeout=False, method="tcp")

    with patch("app.modules.connection_monitor.collector.ProbeEngine") as MockEngine:
        MockEngine.return_value.probe.side_effect = probe
        collector = ConnectionMonitorCollector(config_mgr=config_mgr, storage=storage, web=web)
    targets = [{"id": i, "host": f"192.0.2.{i}", "tcp_port": 443} for i in (1, 2, 3)]
    real_wait = concurrent.futures.wait
    try:
        with patch(
            "app.modules.connection_monitor.collector.wait",
            side_effect=lambda fs, timeout: real_wait(fs, timeout=0.5),
        ), caplog.at_level(logging.WARNING, logger="app.modules.connection_monitor.collector"):
            started = time.monotonic()
            samples = collector._probe_targets(targets, 1000.0)
            elapsed = time.monotonic() - started
    finally:
        release.set()
        collector.stop()

    assert elapsed < 3
    assert [(s["target_id"], s["latency_ms"], s["timeout"], s["probe_method"]) for s in samples] == [
        (1, 1.5, False, "tcp"),
        (2, None, True, "timeout"),
        (3, 1.5, False, "tcp"),
    ]
    assert collector._last_probe == {1: 1000.0, 2: 1000.0, 3: 1000.0}
    assert "Probe of target 2 did not finish in time" in caplog.text


def test_failing_probe_is_logged_and_stored_as_timeout(offline_collector, caplog):
    collector, _core = offline_collector
    cm = collector.get_storage()
    tid = cm.create_target("Broken", "192.0.2.12")
    collector._probe.probe.side_effect = RuntimeError("boom")

    with caplog.at_level(logging.WARNING, logger="app.modules.connection_monitor.collector"):
        assert collector.collect().success is True

    sample = cm.get_samples(tid)[0]
    assert (sample["latency_ms"], sample["timeout"], sample["probe_method"]) == (None, 1, "error")
    assert f"Probe of target {tid} failed: boom" in caplog.text


@pytest.mark.parametrize("min_severity, cooldowns, expected_sent", [
    ("info", "{}", [("cm_target_unreachable", 1), ("cm_packet_loss_warning", 1), ("cm_target_recovered", 1)]),
    ("warning", "{}", [("cm_target_unreachable", 1), ("cm_packet_loss_warning", 1)]),
    ("critical", "{}", [("cm_target_unreachable", 1)]),
    ("info", '{"cm_packet_loss_warning:warning": 0}', [("cm_target_unreachable", 1), ("cm_target_recovered", 1)]),
])
def test_event_notifications_wiring_and_dispatch(offline_collector, min_severity, cooldowns, expected_sent):
    import threading
    from types import SimpleNamespace
    from app import main
    from app.notifier import NotificationDispatcher

    collector, core = offline_collector
    cm = collector.get_storage()
    t1, t2 = cm.create_target("One", "192.0.2.1"), cm.create_target("Two", "192.0.2.2")
    targets = [cm.get_target(t1), cm.get_target(t2)]
    loss = {t1: 0.0, t2: 0.0}
    cm.get_summary = lambda tid, window_seconds=60: {"packet_loss_pct": loss[tid]}

    cfg = collector._config_mgr
    cfg.get.side_effect = {
        "notify_min_severity": min_severity,
        "notify_cooldown": 3600,
        "notify_cooldowns": cooldowns,
    }.get
    cfg.is_notify_configured.return_value = True
    cfg.is_speedtest_configured.return_value = False
    spoof = SimpleNamespace(
        name="connection_monitor",
        is_enabled=lambda: False,
        set_smart_capture=MagicMock(),
        set_notifier=MagicMock(),
    )
    stop_event = threading.Event()
    stop_event.set()
    with patch.object(main, "discover_collectors", return_value=[spoof, collector]), \
            patch.object(collector, "stop"):
        main._run_collectors(cfg, core, stop_event, collector._web, {"poll_interval": 900}, None)

    assert collector._smart_capture is not None
    assert isinstance(collector._notifier, NotificationDispatcher)
    spoof.set_smart_capture.assert_not_called()
    spoof.set_notifier.assert_not_called()

    channel = MagicMock(send=MagicMock(return_value=True))
    collector._notifier._get_channels = lambda: [channel]
    with patch.object(collector._notifier, "dispatch", wraps=collector._notifier.dispatch) as spy_dispatch:
        collector._check_events([{"target_id": t1, "timeout": False}], targets)
        for _ in range(4):
            collector._check_events([{"target_id": t1, "timeout": True}], targets)
        loss[t1] = loss[t2] = 5.0
        collector._check_events(
            [{"target_id": t1, "timeout": True}, {"target_id": t2, "timeout": False}],
            targets,
        )
        collector._check_events([{"target_id": t1, "timeout": False}], targets)

    assert [
        [(e["event_type"], e["details"]["target_id"]) for e in call.args[0]]
        for call in spy_dispatch.call_args_list
    ] == [
        [("cm_target_unreachable", t1), ("cm_packet_loss_warning", t1), ("cm_packet_loss_warning", t2)],
        [("cm_target_recovered", t1)],
    ]
    stored_loss = core.get_events(event_type="cm_packet_loss_warning")
    assert [e["details"]["packet_loss_pct"] for e in stored_loss] == [5.0, 5.0]
    sent = [(c.args[0]["event_type"], c.args[0]["details"]["target_id"]) for c in channel.send.call_args_list]
    assert sent == expected_sent
