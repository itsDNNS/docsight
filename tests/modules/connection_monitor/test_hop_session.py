"""Live hop measurement: per-hop statistics, session lifecycle and its API."""

from unittest.mock import MagicMock, patch

import pytest

from app.modules.connection_monitor import hop_session as hs
from app.modules.connection_monitor.traceroute_probe import TracerouteHop, TracerouteResult


def _round(*hops, reached=True):
    """One traceroute round; each hop is (ip, latency) or None for no reply."""
    return TracerouteResult(
        hops=[TracerouteHop(i, h and h[0], h and f"h{i}.example", h and h[1], int(bool(h)), [h or (None, None)])
              for i, h in enumerate(hops, 1)],
        reached_target=reached, route_fingerprint="",
    )


class Clock:
    def __init__(self):
        self.now = 1000.0

    def __call__(self):
        return self.now


@pytest.fixture
def session():
    """A hop session on a fake clock whose background thread never starts; rounds run via tick()."""
    probe, clock = MagicMock(), Clock()
    with patch.object(hs.threading, "Thread"):
        yield hs.HopSession(probe, lambda: True, clock=clock), probe, clock


def _tick(hop, rounds):
    s = hop._session
    hop._probe.run.side_effect = rounds
    return [hop._tick(s) for _ in rounds]


def test_statistics_per_hop_are_exact():
    s = hs._Session(1, "1.1.1.1", 0)
    for r in (_round(("10.0.0.1", 1.0), ("192.0.2.1", 10.0), ("1.1.1.1", 20.0)),
              _round(("10.0.0.1", 3.0), None, ("1.1.1.1", 26.0)),
              _round(("10.0.0.1", 2.0), ("192.0.2.9", 14.0), ("1.1.1.1", 23.0), reached=False)):
        s.rounds.append((0, r))
    summary = hs.summarize(s)
    assert summary["rounds"] == 3 and summary["reached_target"] is False
    first, middle, last = summary["hops"]
    assert first == {"hop_index": 1, "addresses": [{"ip": "10.0.0.1", "host": "h1.example"}], "sent": 3,
                     "loss_pct": 0.0, "avg_ms": 2.0, "min_ms": 1.0, "max_ms": 3.0, "last_ms": 2.0, "jitter_ms": 1.5}
    # Two addresses answered at hop 2 (a second path or a route change): both listed, no verdict.
    assert [a["ip"] for a in middle["addresses"]] == ["192.0.2.1", "192.0.2.9"]
    assert (middle["sent"], middle["loss_pct"], middle["avg_ms"], middle["jitter_ms"]) == (3, 33.33, 12.0, 4.0)
    assert (last["last_ms"], last["jitter_ms"]) == (23.0, 4.5)


def test_a_silent_hop_has_no_latency():
    s = hs._Session(1, "1.1.1.1", 0)
    s.rounds.append((0, _round(None, ("1.1.1.1", 9.0))))
    silent = hs.summarize(s)["hops"][0]
    assert (silent["addresses"], silent["loss_pct"], silent["avg_ms"], silent["jitter_ms"]) == ([], 100.0, None, None)


def test_poll_keeps_one_session_per_target_and_replaces_it_for_another(session):
    hop, probe, clock = session
    assert hop.poll(1, "1.1.1.1")["rounds"] == 0
    first = hop._session
    _tick(hop, [_round(("1.1.1.1", 9.0))])
    clock.now += 30
    assert hop.poll(1, "1.1.1.1")["rounds"] == 1 and hop._session is first
    probe.run.assert_called_with("1.1.1.1", probes=1)
    hop.poll(2, "8.8.8.8")
    assert first.stop.is_set() and hop._session.target_id == 2


@pytest.mark.parametrize("idle,expired", [(hs.IDLE_S - 1, False), (hs.IDLE_S, True)])
def test_the_session_ends_without_polls(session, idle, expired):
    hop, _, clock = session
    hop.poll(1, "1.1.1.1")
    clock.now += idle
    assert _tick(hop, [_round(("1.1.1.1", 9.0))]) == [not expired]


def test_the_session_ends_after_its_runtime_even_when_polled(session):
    hop, _, clock = session
    hop.poll(1, "1.1.1.1")
    clock.now += hs.MAX_RUNTIME_S
    hop._session.polled = clock.now
    assert _tick(hop, [_round()]) == [False]


def test_an_ended_session_clears_itself_and_restarts_on_the_next_poll(session):
    hop, _, clock = session
    hop.poll(1, "1.1.1.1")
    ended = hop._session
    clock.now += hs.IDLE_S
    hop._run(ended)
    assert hop._session is None
    hop.poll(1, "1.1.1.1")
    assert hop._session is not ended


def test_stop_only_ends_the_named_target(session):
    hop, _, _ = session
    hop.poll(1, "1.1.1.1")
    hop.stop(2)
    assert hop._session is not None
    hop.stop(1)
    assert hop._session is None


def test_no_session_starts_without_the_helper():
    hop = hs.HopSession(MagicMock(), lambda: False)
    with pytest.raises(hs.HopsUnavailable):
        hop.poll(1, "1.1.1.1")


@pytest.fixture
def api(cm_app):
    flask_app, storage, tr_probe = cm_app
    available = MagicMock(return_value=True)
    with patch.object(hs.threading, "Thread"):
        hop = hs.HopSession(tr_probe, available)
        with patch("app.modules.connection_monitor.routes._get_hop_session", return_value=hop):
            yield flask_app.test_client(), storage.create_target("Test", "1.1.1.1"), hop, available


def test_api_starts_and_summarizes_the_target(api):
    client, tid, hop, _ = api
    resp = client.post(f"/api/connection-monitor/hops/{tid}")
    assert resp.status_code == 200
    data = resp.get_json()
    assert (data["target_id"], data["rounds"], data["hops"]) == (tid, 0, [])
    assert data["started"].endswith("Z") and hop._session.host == "1.1.1.1"
    assert client.delete(f"/api/connection-monitor/hops/{tid}").status_code == 204
    assert hop._session is None


@pytest.mark.parametrize("helper,target,status", [(True, 9999, 404), (False, None, 409)])
def test_api_refuses_unknown_targets_and_a_missing_helper(api, helper, target, status):
    client, tid, _, available = api
    available.return_value = helper
    resp = client.post(f"/api/connection-monitor/hops/{target or tid}")
    assert resp.status_code == status


def test_the_session_comes_from_the_runtime_cache_without_blocking_it(tmp_path):
    """Building the session must not ask the (non-reentrant) runtime cache for the traceroute probe again."""
    import threading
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
