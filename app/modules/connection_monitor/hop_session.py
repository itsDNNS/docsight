"""Live hop measurement: one stored target at a time, traced every few seconds into memory.

The session runs only while someone looks at it. It ends after MAX_RUNTIME_S or when
nobody asked for it for IDLE_S, and it never writes to the database.
"""

import threading
import time
from collections import deque

INTERVAL_S = 5


class HopsUnavailable(Exception):
    """The traceroute helper cannot run here (no raw sockets, or not installed)."""
MAX_RUNTIME_S = 15 * 60
IDLE_S = 60


class _Session:
    def __init__(self, target_id: int, host: str, now: float):
        self.target_id = target_id
        self.host = host
        self.started = now
        self.polled = now
        self.rounds = deque(maxlen=MAX_RUNTIME_S // INTERVAL_S)
        self.stop = threading.Event()


class HopSession:
    def __init__(self, probe, available, clock=time.time):
        self._probe = probe
        self._available = available
        self._clock = clock
        self._lock = threading.Lock()
        self._session: _Session | None = None

    def poll(self, target_id: int, host: str) -> dict:
        """Keep the session for this target running (starting or replacing one) and summarize it."""
        with self._lock:
            session = self._session
            if session is None or session.target_id != target_id or session.stop.is_set():
                if not self._available():
                    raise HopsUnavailable
                if session:
                    session.stop.set()
                session = self._session = _Session(target_id, host, self._clock())
                threading.Thread(target=self._run, args=(session,), daemon=True,
                                 name="connection-monitor-hops").start()
            session.polled = self._clock()
            return summarize(session)

    def stop(self, target_id: int | None = None) -> None:
        with self._lock:
            if self._session and target_id in (None, self._session.target_id):
                self._session.stop.set()
                self._session = None

    def _run(self, session: _Session) -> None:
        while self._tick(session) and not session.stop.wait(INTERVAL_S):
            pass
        with self._lock:
            if self._session is session:
                self._session = None

    def _tick(self, session: _Session) -> bool:
        """Trace once unless the session expired; False ends it."""
        now = self._clock()
        if session.stop.is_set() or now - session.started >= MAX_RUNTIME_S or now - session.polled >= IDLE_S:
            session.stop.set()
            return False
        result = self._probe.run(session.host, probes=1)
        session.rounds.append((now, result))
        return True


def summarize(session: _Session) -> dict:
    """Per hop over all rounds: requests, loss, latency and the addresses that answered."""
    hops: dict[int, dict] = {}
    for _, result in list(session.rounds):
        for hop in result.hops:
            entry = hops.setdefault(hop.hop_index, {"sent": 0, "latencies": [], "addresses": {}})
            for ip, latency in hop.replies or [(hop.hop_ip, hop.latency_ms)]:
                entry["sent"] += 1
                if ip is None:
                    continue
                entry["latencies"].append(latency)
                known = entry["addresses"].get(ip)
                entry["addresses"][ip] = known or (hop.hop_host if ip == hop.hop_ip else None)
    rounds = list(session.rounds)
    return {
        "target_id": session.target_id,
        "started": session.started,
        "rounds": len(rounds),
        "reached_target": bool(rounds) and rounds[-1][1].reached_target,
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
        "last_ms": lat[-1] if lat else None,
        # Mean change between consecutive answers.
        "jitter_ms": round(sum(abs(b - a) for a, b in zip(lat, lat[1:])) / (len(lat) - 1), 2) if len(lat) > 1 else None,
    }
