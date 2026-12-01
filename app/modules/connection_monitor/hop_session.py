"""Live hop measurement: one stored target at a time, traced every few seconds into memory.

One runner thread traces the current target, so at most one helper process runs per
instance; a new target takes over after the running trace, and the runner ends when there
is nothing to measure. A measurement ends when nobody asked for it for IDLE_S, or after
MAX_RUNTIME_S; then it stays readable until it is restarted or IDLE_S pass without a
question. Nothing is written to the database.
"""

import logging
import threading
import time
from collections import deque

log = logging.getLogger("docsis.traceroute")

INTERVAL_S = 5
MAX_RUNTIME_S = 15 * 60
IDLE_S = 60
AVAILABLE_CACHE_S = 60
# How long the helper waits for answers after its last request, so a trace stays short
# even when the target does not answer.
TRACE_TIMEOUT_MS = 1000
# The runtime cache key; the collector ends the measurement when the module stops.
RUNTIME_KEY = "connection_monitor_hop_session"


class HopsUnavailable(Exception):
    """The traceroute helper cannot run here (no raw sockets, or not installed)."""


class _Session:
    def __init__(self, target_id: int, host: str, now: float):
        self.target_id = target_id
        self.host = host
        self.started = now
        self.started_at = time.time()
        self.polled = now
        self.rounds = deque(maxlen=MAX_RUNTIME_S // INTERVAL_S)
        self.failed = 0
        self.expired = False


class HopSession:
    def __init__(self, probe, available, clock=time.monotonic):
        self._probe = probe
        self._available = available
        self._clock = clock
        self._lock = threading.Lock()
        self._wake = threading.Event()
        self._session: _Session | None = None
        self._runner: threading.Thread | None = None
        self._available_state: tuple[float, bool] = (0.0, False)

    def poll(self, target_id: int, host: str, restart: bool = False) -> dict:
        """Keep measuring this target (starting it, or taking over from another one) and summarize it.

        An ended measurement is only summarized; it starts again with restart=True or once nobody
        asked for it for IDLE_S.
        """
        with self._lock:
            if not self._needs_start(target_id, host, restart):
                return self._touch()
        self._check_available()
        with self._lock:
            if restart or self._needs_start(target_id, host, False):
                self._session = _Session(target_id, host, self._clock())
                if self._runner is None:
                    self._wake.clear()
                    self._runner = threading.Thread(target=self._run, daemon=True, name="connection-monitor-hops")
                    self._runner.start()
                else:
                    self._wake.set()
            return self._touch()

    def stop(self, target_id: int | None = None) -> None:
        with self._lock:
            if self._session and target_id in (None, self._session.target_id):
                self._session = None
                self._wake.set()

    def _needs_start(self, target_id: int, host: str, restart: bool) -> bool:
        session = self._session
        return (restart or session is None or (session.target_id, session.host) != (target_id, host)
                or (session.expired and self._clock() - session.polled >= IDLE_S))

    def _touch(self) -> dict:
        self._session.polled = self._clock()
        return summarize(self._session)

    def _check_available(self) -> None:
        """The helper check runs a process, so it stays outside the lock and its answer is remembered for a while."""
        until, usable = self._available_state
        now = self._clock()
        if now >= until:
            usable = bool(self._available())
            self._available_state = (now + AVAILABLE_CACHE_S, usable)
        if not usable:
            raise HopsUnavailable

    def _run(self) -> None:
        while True:
            with self._lock:
                session = self._due()
                if session is None:
                    self._runner = None
                    return
            self._trace(session)
            if self._wake.wait(INTERVAL_S):
                self._wake.clear()

    def _due(self) -> _Session | None:
        """The session to trace now (called under the lock); ends sessions that ran long enough or that nobody asks for."""
        session = self._session
        if session is None or session.expired:
            return None
        now = self._clock()
        if now - session.polled >= IDLE_S:
            self._session = None
            return None
        if now - session.started >= MAX_RUNTIME_S:
            session.expired = True
            return None
        return session

    def _trace(self, session: _Session) -> None:
        try:
            result = self._probe.run(session.host, timeout_ms=TRACE_TIMEOUT_MS, probes=1)
        except Exception as e:  # the next round tries again
            log.warning("Live hop trace failed: %s", e)
            result = None
        with self._lock:
            if result is not None and result.hops:
                session.rounds.append(result)
            else:
                session.failed += 1


def summarize(session: _Session) -> dict:
    """Per hop over all rounds: requests, loss, latency and the addresses that answered."""
    rounds = list(session.rounds)
    hops: dict[int, dict] = {}
    for result in rounds:
        for hop in result.hops:
            entry = hops.setdefault(hop.hop_index, {"sent": 0, "latencies": [], "addresses": {}})
            for ip, latency in hop.replies or [(hop.hop_ip, hop.latency_ms)]:
                entry["sent"] += 1
                if ip is None:
                    continue
                entry["latencies"].append(latency)
                known = entry["addresses"].get(ip)
                entry["addresses"][ip] = known or (hop.hop_host if ip == hop.hop_ip else None)
    return {
        "target_id": session.target_id,
        "started": session.started_at,
        "rounds": len(rounds),
        "failed": session.failed,
        "expired": session.expired,
        "reached_target": bool(rounds) and rounds[-1].reached_target,
        "hops": [_hop_stats(index, hops[index]) for index in sorted(hops)],
    }


def _hop_stats(index: int, entry: dict) -> dict:
    lat = entry["latencies"]
    sent = entry["sent"]
    return {
        "hop_index": index,
        "addresses": [{"ip": ip, "host": host} for ip, host in entry["addresses"].items()],
        "sent": sent,
        "loss_pct": round((sent - len(lat)) / sent * 100, 2),
        "avg_ms": round(sum(lat) / len(lat), 2) if lat else None,
        "min_ms": min(lat) if lat else None,
        "max_ms": max(lat) if lat else None,
        # Mean change between consecutive answers.
        "jitter_ms": round(sum(abs(b - a) for a, b in zip(lat, lat[1:])) / (len(lat) - 1), 2) if len(lat) > 1 else None,
    }
