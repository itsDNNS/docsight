"""Live hop measurement: per-hop statistics, session lifecycle, one runner, and its API."""

import os
import sqlite3
import time
import threading
from unittest.mock import MagicMock, patch

import pytest

from app.modules.connection_monitor import hop_session as hs
from app.modules.connection_monitor.migrations import MIGRATIONS
from app.modules.connection_monitor.storage import ConnectionMonitorStorage
from app.storage.migrations import run_migrations
from app.modules.connection_monitor.probe import helper_usable
from app.modules.connection_monitor.traceroute_probe import TracerouteHop, TracerouteResult


def _round(*hops, reached=True):
    """One traceroute round; each hop is (ip, latency) or None for no reply."""
    return TracerouteResult(
        hops=[TracerouteHop(i, h and h[0], h and f"h{i}.example", h and h[1], int(bool(h)), [h or (None, None)])
              for i, h in enumerate(hops, 1)],
        reached_target=reached, route_fingerprint="",
    )


def _summary(*rounds):
    s = hs._Session(1, "1.1.1.1", 0)
    s.rounds.extend(rounds)
    return hs.summarize(s)


class Clock:
    def __init__(self):
        self.now = 1000.0

    def __call__(self):
        return self.now


@pytest.fixture
def session():
    """A hop session on a fake clock without its runner thread; rounds run through _due()/_trace()."""
    probe, clock, available = MagicMock(), Clock(), MagicMock(return_value=True)
    hop = hs.HopSession(probe, available, clock=clock)
    hop._runner = object()
    return hop, probe, clock, available


def _tick(hop, result):
    """One runner step with this trace result (an exception for a failed run); returns the live session it traced."""
    hop._probe.run.side_effect = [result]
    with hop._lock:
        job = hop._next()
    if job:
        hop._trace(*job)
    return job[1] if job else None


def test_statistics_per_hop_are_exact():
    summary = _summary(_round(("10.0.0.1", 1.0), ("192.0.2.1", 10.0), ("1.1.1.1", 20.0)),
                       _round(("10.0.0.1", 3.0), None, ("1.1.1.1", 26.0)),
                       _round(("10.0.0.1", 2.0), ("192.0.2.9", 14.0), ("1.1.1.1", 23.0), reached=False))
    assert summary["rounds"] == 3 and summary["reached_target"] is False
    first, middle, last = summary["hops"]
    assert first == {"hop_index": 1, "addresses": [{"ip": "10.0.0.1", "host": "h1.example"}], "sent": 3,
                     "loss_pct": 0.0, "avg_ms": 2.0, "min_ms": 1.0, "max_ms": 3.0, "jitter_ms": 1.5}
    # Two addresses answered at hop 2 (a second path or a route change): both listed, no verdict.
    assert [a["ip"] for a in middle["addresses"]] == ["192.0.2.1", "192.0.2.9"]
    assert (middle["sent"], middle["loss_pct"], middle["avg_ms"], middle["jitter_ms"]) == (3, 33.33, 12.0, 4.0)
    assert last["jitter_ms"] == 4.5


def test_silent_hops_and_a_shorter_route_count_only_what_was_sent():
    summary = _summary(_round(None, ("192.0.2.1", 8.0), ("1.1.1.1", 9.0)), _round(None, ("1.1.1.1", 7.0)))
    silent, second, third = summary["hops"]
    assert (silent["addresses"], silent["loss_pct"], silent["avg_ms"], silent["jitter_ms"]) == ([], 100.0, None, None)
    assert (second["sent"], [a["ip"] for a in second["addresses"]]) == (2, ["192.0.2.1", "1.1.1.1"])
    assert third["sent"] == 1


def test_poll_keeps_the_measurement_and_a_new_target_or_host_replaces_it(session):
    hop, probe, clock, _ = session
    assert hop.poll(1, "1.1.1.1")["rounds"] == 0
    first = hop._session
    _tick(hop, _round(("1.1.1.1", 9.0)))
    clock.now += 30
    assert hop.poll(1, "1.1.1.1")["rounds"] == 1 and hop._session is first
    probe.run.assert_called_with("1.1.1.1", timeout_ms=hs.TRACE_TIMEOUT_MS, probes=1)
    hop.poll(1, "one.one.one.one")
    assert hop._session is not first and hop._session.host == "one.one.one.one"
    hop.poll(2, "8.8.8.8")
    assert hop._session.target_id == 2


def test_failed_runs_are_counted_but_are_not_rounds(session):
    hop, _, _, _ = session
    hop.poll(1, "1.1.1.1")
    _tick(hop, TracerouteResult(hops=[], reached_target=False, route_fingerprint=""))
    _tick(hop, RuntimeError("helper crashed"))
    summary = hop.poll(1, "1.1.1.1")
    assert (summary["rounds"], summary["failed"]) == (0, 2)


@pytest.mark.parametrize("idle,dropped", [(hs.IDLE_S - 1, False), (hs.IDLE_S, True)])
def test_a_measurement_nobody_asks_for_ends(session, idle, dropped):
    hop, _, clock, _ = session
    hop.poll(1, "1.1.1.1")
    clock.now += idle
    assert (_tick(hop, _round(("1.1.1.1", 9.0))) is None) == dropped
    assert (hop._session is None) == dropped


def test_after_its_runtime_a_measurement_stays_readable_until_restarted(session):
    hop, _, clock, _ = session
    hop.poll(1, "1.1.1.1")
    _tick(hop, _round(("1.1.1.1", 9.0)))
    clock.now += hs.MAX_RUNTIME_S
    hop._session.polled = clock.now
    assert _tick(hop, _round(("1.1.1.1", 9.0))) is None
    ended = hop.poll(1, "1.1.1.1")
    assert ended["expired"] and ended["rounds"] == 1
    assert _tick(hop, _round(("1.1.1.1", 9.0))) is None
    restarted = hop.poll(1, "1.1.1.1", restart=True)
    assert not restarted["expired"] and restarted["rounds"] == 0


def test_an_ended_measurement_nobody_asks_for_starts_over(session):
    hop, _, clock, _ = session
    hop.poll(1, "1.1.1.1")
    hop._session.expired = True
    ended = hop._session
    clock.now += hs.IDLE_S - 1
    assert hop.poll(1, "1.1.1.1")["expired"] and hop._session is ended
    clock.now += hs.IDLE_S
    assert not hop.poll(1, "1.1.1.1")["expired"] and hop._session is not ended


@pytest.mark.parametrize("meanwhile", [lambda hop: hop.stop(), lambda hop: setattr(hop, "_session", hs._Session(2, "8.8.8.8", 0))])
def test_a_change_during_the_helper_check_cannot_mix_up_targets(session, meanwhile):
    hop, _, _, available = session

    def check():
        meanwhile(hop)
        return True

    available.side_effect = check
    summary = hop.poll(1, "1.1.1.1")
    assert summary["target_id"] == 1 and (hop._session.target_id, hop._session.host) == (1, "1.1.1.1")


def test_stop_only_ends_the_named_target(session):
    hop, _, _, _ = session
    hop.poll(1, "1.1.1.1")
    hop.stop(2)
    assert hop._session is not None
    hop.stop(1)
    assert hop._session is None


def test_the_helper_check_runs_outside_the_lock_and_both_answers_are_remembered(session):
    hop, _, clock, available = session
    available.side_effect = lambda: not hop._lock.locked()
    hop.poll(1, "1.1.1.1")
    hop.poll(2, "8.8.8.8")
    assert available.call_count == 1
    clock.now += hs.AVAILABLE_CACHE_S
    available.side_effect = None
    available.return_value = False
    for target in (1, 2):
        with pytest.raises(hs.HopsUnavailable):
            hop.poll(target, "1.1.1.1")
    assert available.call_count == 2


@pytest.mark.linux_only  # the stand-in helpers are shell scripts
@pytest.mark.parametrize("script,mode,usable", [
    ("#!/bin/sh\nexit 0\n", 0o755, True),
    ("#!/bin/sh\nexit 1\n", 0o755, False),
    ("#!/bin/sh\nexit 0\n", 0o644, False),
    (None, None, False),
])
def test_helper_usable_needs_an_executable_helper_that_passes_its_check(tmp_path, script, mode, usable):
    helper = tmp_path / "helper"
    if script:
        helper.write_text(script)
        os.chmod(helper, mode)
    assert helper_usable(str(helper)) is usable


def test_one_runner_traces_one_target_at_a_time():
    """Switching targets, stopping and starting again while a trace runs never starts a second trace."""
    started, release = threading.Event(), threading.Event()
    hosts, active, peak = [], [0], [0]
    lock = threading.Lock()

    def run(host, **_):
        with lock:
            hosts.append(host)
            active[0] += 1
            peak[0] = max(peak[0], active[0])
        started.set()
        release.wait(5)
        with lock:
            active[0] -= 1
        return _round(("1.1.1.1", 9.0))

    probe = MagicMock()
    probe.run.side_effect = run
    hop = hs.HopSession(probe, lambda: True)
    hop.poll(1, "1.1.1.1")
    assert started.wait(5)
    started.clear()
    hop.poll(2, "8.8.8.8")
    hop.stop()
    hop.poll(1, "1.1.1.1")
    release.set()
    assert started.wait(5)
    runner = hop._runner
    assert [t.name for t in threading.enumerate()].count("connection-monitor-hops") == 1
    assert runner.is_alive() and peak[0] == 1 and hosts == ["1.1.1.1", "1.1.1.1"]
    hop.stop()
    runner.join(5)
    assert not runner.is_alive() and hop._runner is None


def test_the_runner_waits_between_traces_and_ends_with_the_measurement():
    traced = threading.Semaphore(0)
    probe = MagicMock()
    probe.run.side_effect = lambda host, **_: traced.release() or _round(("1.1.1.1", 9.0))
    hop = hs.HopSession(probe, lambda: True)
    hop.poll(1, "1.1.1.1")
    runner = hop._runner
    assert traced.acquire(timeout=5)
    # The first trace does not run twice: the next one waits for the interval.
    assert not traced.acquire(timeout=0.3)
    hop.stop()
    runner.join(5)
    assert not runner.is_alive() and probe.run.call_count == 1


def _collector(hop, chosen=0):
    """A collector whose runtime already holds this hop measurement; chosen is the target to record."""
    from app.modules.connection_monitor.collector import ConnectionMonitorCollector

    web = MagicMock()
    web.derived_storage.value.side_effect = lambda key, default: hop if key == hs.RUNTIME_KEY else default
    config = MagicMock(data_dir="/tmp")
    config.get.side_effect = lambda key, default=None: chosen if key == "connection_monitor_hop_record_target" else default
    with patch("app.modules.connection_monitor.collector.ProbeEngine"), \
         patch("app.modules.connection_monitor.collector.ConnectionMonitorStorage"):
        return ConnectionMonitorCollector(config_mgr=config, storage=MagicMock(), web=web)


def test_stopping_the_module_ends_the_measurement():
    hop = MagicMock()
    _collector(hop).stop()
    hop.stop.assert_called_once_with()


@pytest.mark.parametrize("chosen,expected", [(2, (2, "8.8.8.8")), (3, (None, None)), (4, (None, None)), (0, (None, None)), ("x", (None, None))])
def test_the_collector_renews_the_recording_of_the_chosen_target(chosen, expected):
    """Only an existing enabled target with a host is recorded; otherwise, or for an unreadable choice, the recording ends."""
    hop = MagicMock()
    collector = _collector(hop, chosen)
    targets = [{"id": 2, "host": "8.8.8.8", "enabled": 1}, {"id": 3, "host": " ", "enabled": 1}, {"id": 4, "host": "9.9.9.9", "enabled": 0}]
    with patch.object(hs, "shared", return_value=hop):
        collector._sync_hop_recording(targets)
    hop.record.assert_called_once_with(*expected, collector._cm_storage.save_hop_round)


def test_upkeep_runs_while_no_target_is_probed():
    """With every target off, recorded hops are still aggregated and cleaned up."""
    collector = _collector(MagicMock())
    collector._cm_storage.get_targets.return_value = [{"id": 1, "host": "1.1.1.1", "enabled": 0, "poll_interval_ms": 5000}]
    with patch.object(hs, "shared"), patch("app.modules.connection_monitor.collector.configured_probe_interval_ms", return_value=5000):
        collector.collect()
    collector._cm_storage.aggregate.assert_called_once()
    collector._cm_storage.cleanup.assert_called_once()


def test_recording_traces_every_minute_and_takes_the_live_rounds_of_its_target(session):
    hop, probe, clock, _ = session
    save, traced = MagicMock(), _round(("1.1.1.1", 9.0))
    hop.record(1, "1.1.1.1", save)
    _tick(hop, traced)
    assert save.call_args.args[0] == 1 and save.call_args.args[2] is traced
    _tick(hop, traced)
    assert save.call_count == 1 and probe.run.call_count == 1
    clock.now += hs.RECORD_INTERVAL_S
    hop.record(1, "1.1.1.1", save)
    _tick(hop, traced)
    assert save.call_count == 2
    # A live measurement of the same target is recorded, not traced twice.
    hop.poll(1, "1.1.1.1")
    assert _tick(hop, traced) is hop._session and save.call_count == 3 and probe.run.call_count == 3


def test_live_and_recording_of_different_targets_take_turns_in_one_runner(session):
    hop, probe, _, _ = session
    save, traced = MagicMock(), _round(("1.1.1.1", 9.0))
    hop.poll(1, "1.1.1.1")
    hop.record(2, "8.8.8.8", save)
    assert _tick(hop, traced) is None and save.call_args.args[0] == 2
    assert _tick(hop, traced) is hop._session and save.call_count == 1
    assert [c.args[0] for c in probe.run.call_args_list] == ["8.8.8.8", "1.1.1.1"]


def test_recording_ends_without_renewal_without_helper_and_with_the_module(session):
    hop, _, clock, available = session
    hop.record(1, "1.1.1.1", MagicMock())
    clock.now += hs.IDLE_S
    with hop._lock:
        assert hop._next() is None and hop._record is None
    hop.record(1, "1.1.1.1", MagicMock())
    hop._wake.clear()
    hop.record(None)
    assert hop._record is None and hop._wake.is_set()  # the runner wakes up and ends
    hop.record(1, "1.1.1.1", MagicMock())
    hop.stop()
    assert hop._record is None
    available.return_value = False
    clock.now += hs.AVAILABLE_CACHE_S
    hop.record(1, "1.1.1.1", MagicMock())
    assert hop._record is None


def _recorded_rounds(count=12):
    """Rounds with a hop that does not always answer, two addresses at hop 2, a target lost once,
    a hop that never answers and one shorter route."""
    rounds = [_round(("10.0.0.1", 1.0 + i % 3), ("192.0.2.1", 8.0 + i) if i % 2 else ("192.0.2.9", 20.0 - i),
                     None if i % 4 == 2 else ("1.1.1.1", 15.0 + 2 * (i % 5)), None) for i in range(count)]
    rounds[5].hops[2:] = []
    return rounds


@pytest.mark.parametrize("ages", [[0], [2 * 86400], [40 * 86400], [40 * 86400, 2 * 86400, 600]])
def test_recorded_hops_summarize_exactly_like_live_rounds_at_every_age(storage, ages):
    """Requests, 300 s and 3600 s buckets, also mixed in one period, give the live numbers; jitter across every edge."""
    tid, now = storage.create_target("Test", "1.1.1.1"), 5_000_100.0
    rounds = _recorded_rounds(12 * len(ages))
    for i, result in enumerate(rounds):
        storage.save_hop_round(tid, now - ages[i // 12] + 70 * (i % 12), result)
    storage.aggregate_hops(now=now + (0 if ages == [0] else 1000))
    hops, resolution = storage.hop_period(tid, now - max(ages) - 3600, now + 3600)
    assert hops == _summary(*rounds)["hops"]
    assert resolution == {0: 0, 2 * 86400: 300}.get(max(ages), 3600)


def test_a_zoom_inside_one_bucket_shows_that_bucket(storage):
    tid, start = storage.create_target("Test", "1.1.1.1"), 1_000_200.0
    for i in range(3):
        storage.save_hop_round(tid, start + 60 * i, _round(("1.1.1.1", 9.0 + i)))
    storage.aggregate_hops(now=start + 2 * 86400)
    hops, resolution = storage.hop_period(tid, start + 30, start + 90)
    assert (hops[0]["sent"], hops[0]["avg_ms"], resolution) == (3, 10.0, 300)


def test_deleting_a_target_deletes_its_recorded_hops(storage):
    tid = storage.create_target("Test", "1.1.1.1")
    storage.save_hop_round(tid, 1000.0, _round(("1.1.1.1", 9.0)))
    storage.aggregate_hops(now=1000.0 + 3 * 86400)
    storage.save_hop_round(tid, 1000.0 + 3 * 86400, _round(("1.1.1.1", 9.0)))
    storage.delete_target(tid)
    with sqlite3.connect(storage.db_path) as conn:
        assert [conn.execute(f"SELECT COUNT(*) FROM {t}").fetchone()[0] for t in ("hop_samples", "hop_buckets")] == [0, 0]
    storage.save_hop_round(tid, 2000.0, _round(("1.1.1.1", 9.0)))  # a trace that ends after the deletion
    assert storage.hop_period(tid, 0, 10**7) == ([], 0)


def test_a_smaller_rebuild_never_replaces_a_hop_bucket(storage):
    """A late request for an aggregated bucket (after a clock jump) cannot shrink it to that request."""
    tid, start = storage.create_target("Test", "1.1.1.1"), 1_000_200.0
    for i in range(3):
        storage.save_hop_round(tid, start + 10 * i, _round(("1.1.1.1", 9.0)))
    storage.aggregate_hops(now=start + 2 * 86400)
    storage.save_hop_round(tid, start + 40, _round(("1.1.1.1", 9.0)))
    storage.aggregate_hops(now=start + 2 * 86400)
    assert storage.hop_period(tid, start - 600, start + 600)[0][0]["sent"] == 3


def test_retention_drops_recorded_hops_except_on_pinned_days(storage):
    tid, day = storage.create_target("Test", "1.1.1.1"), 86400
    old = (time.time() // day - 12) * day
    for offset in (0, day):
        storage.save_hop_round(tid, old + offset + 3600, _round(("1.1.1.1", 9.0)))
    storage.aggregate_hops()
    storage.pin_day(time.strftime("%Y-%m-%d", time.gmtime(old)))
    storage.cleanup(5, "UTC")
    assert [bool(storage.hop_period(tid, old + offset, old + offset + day)[0]) for offset in (0, day)] == [True, False]


def test_the_hop_tables_join_an_existing_database(tmp_path):
    db = str(tmp_path / "cm.db")
    run_migrations(db, MIGRATIONS[:2])
    with sqlite3.connect(db) as conn:
        conn.execute("INSERT INTO connection_targets (label, host, created_at) VALUES ('Old', '1.1.1.1', 0)")
    storage = ConnectionMonitorStorage(db)
    storage.save_hop_round(1, 10.0, _round(("1.1.1.1", 9.0)))
    assert storage.get_targets()[0]["label"] == "Old" and len(storage.hop_period(1, 0, 20)[0]) == 1


@pytest.fixture
def api(cm_app):
    flask_app, storage, tr_probe = cm_app
    available = MagicMock(return_value=True)
    hop = hs.HopSession(tr_probe, available)
    hop._runner = object()
    with patch("app.modules.connection_monitor.routes._get_hop_session", return_value=hop):
        yield flask_app.test_client(), storage, storage.create_target("Test", "1.1.1.1"), hop, available


def test_api_starts_restarts_and_stops_a_measurement(api):
    client, _, tid, hop, _ = api
    resp = client.post(f"/api/connection-monitor/hops/{tid}")
    assert resp.status_code == 200
    data = resp.get_json()
    assert (data["target_id"], data["rounds"], data["failed"], data["expired"], data["hops"]) == (tid, 0, 0, False, [])
    assert data["started"].endswith("Z") and hop._session.host == "1.1.1.1"
    first = hop._session
    client.post(f"/api/connection-monitor/hops/{tid}?restart=1")
    assert hop._session is not first
    assert client.delete(f"/api/connection-monitor/hops/{tid}").status_code == 204
    assert hop._session is None


def test_deleting_a_target_ends_its_measurement(api):
    client, _, tid, hop, _ = api
    client.post(f"/api/connection-monitor/hops/{tid}")
    client.delete(f"/api/connection-monitor/targets/{tid}")
    assert hop._session is None


@pytest.mark.parametrize("case,status", [("unknown", 404), ("no_host", 400), ("no_helper", 409)])
def test_api_refuses_what_it_cannot_measure(api, case, status):
    client, storage, tid, _, available = api
    available.return_value = case != "no_helper"
    target = {"unknown": 9999, "no_host": storage.create_target("Empty", "  ")}.get(case, tid)
    assert client.post(f"/api/connection-monitor/hops/{target}").status_code == status


@pytest.mark.parametrize("method", ["get", "post", "delete"])
def test_api_needs_a_signed_in_admin(auth_client, method):
    client, storage = auth_client
    tid = storage.create_target("Test", "1.1.1.1")
    assert getattr(client, method)(f"/api/connection-monitor/hops/{tid}").status_code == 401


def test_api_summarizes_the_recorded_hops_of_a_period(api):
    client, storage, tid, _, _ = api
    storage.save_hop_round(tid, 1000.0, _round(("192.0.2.1", 4.0), ("1.1.1.1", 9.0)))
    data = client.get(f"/api/connection-monitor/hops/{tid}?start=900&end=1100").get_json()
    assert (data["target_id"], data["recording"], data["available"], data["resolution"]) == (tid, False, True, 0)
    assert [h["avg_ms"] for h in data["hops"]] == [4.0, 9.0]
    for query in ("start=1100&end=900", "start=nan&end=1100", "start=-inf&end=inf"):
        assert client.get(f"/api/connection-monitor/hops/{tid}?{query}").status_code == 400
    assert client.get("/api/connection-monitor/hops/9999?start=1&end=2").status_code == 404


def test_the_session_comes_from_the_runtime_cache_without_blocking_it(tmp_path):
    """Building the session must not ask the (non-reentrant) runtime cache for the traceroute probe again."""
    from app.app_factory import create_app
    from app.config import ConfigManager
    from app.modules.connection_monitor import routes
    from tests.conftest import OPEN_INSTANCE_ENVIRON

    app = create_app(config_manager=ConfigManager(str(tmp_path / "config")), environ=dict(OPEN_INSTANCE_ENVIRON), testing=True)
    found = []

    def build():
        with app.app_context():
            found.append(routes._get_hop_session() is routes._get_hop_session())

    worker = threading.Thread(target=build, daemon=True)
    worker.start()
    worker.join(timeout=5)
    assert found == [True]
