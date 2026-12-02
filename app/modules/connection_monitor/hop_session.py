"""Hop measurement: live in memory for one stored target, and an optional recording of one target.

One runner thread traces, so at most one helper process runs per instance; a new target
takes over after the running trace, and the runner ends when there is nothing to measure.
A live measurement ends when nobody asked for it for IDLE_S, or after MAX_RUNTIME_S; then
it stays readable until it is restarted or IDLE_S pass without a question. The recording
traces its target every RECORD_INTERVAL_S (or takes the live rounds of the same target) and
hands each round to the storage; it ends when the collector stops renewing it.
"""

import json
import logging
import threading
import time
from collections import deque
from types import SimpleNamespace

from .probe import helper_usable
from .traceroute_probe import HELPER_PATH, TracerouteProbe

log = logging.getLogger("docsis.traceroute")

INTERVAL_S = 5
RECORD_INTERVAL_S = 60
MAX_RUNTIME_S = 15 * 60
IDLE_S = 60
AVAILABLE_CACHE_S = 60
# How long the helper waits for answers after its last request, so a trace stays short
# even when the target does not answer.
TRACE_TIMEOUT_MS = 1000
# The runtime cache keys; the collector ends the measurement when the module stops.
RUNTIME_KEY = "connection_monitor_hop_session"
PROBE_KEY = "connection_monitor_traceroute_probe"
# One request summarized: the stored hop buckets keep the same fields.
PART_FIELDS = ("sent", "answered", "rtt_sum", "rtt_min", "rtt_max", "jitter_sum", "jitter_pairs", "first_ms", "last_ms")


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
        self._record: SimpleNamespace | None = None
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
                self._start_runner()
            return self._touch()

    def record(self, target_id: int | None, host: str | None = None, save=None) -> None:
        """Keep recording this target (None: no recording); save(target_id, timestamp, result) stores a round.

        The collector calls this on every cycle; the recording ends once the calls stop for IDLE_S.
        """
        if target_id is not None:
            try:
                self._check_available()
            except HopsUnavailable:
                target_id = None
        with self._lock:
            if target_id is None:
                if self._record is not None:
                    self._record = None
                    self._wake.set()  # the runner need not sleep until the next recording is due
                return
            if self._record is None or (self._record.target_id, self._record.host) != (target_id, host):
                self._record = SimpleNamespace(target_id=target_id, host=host, save=save, due=0.0)
                self._start_runner()
            self._record.renewed = self._clock()

    def stop(self, target_id: int | None = None) -> None:
        """End the live measurement of this target; without a target, the recording too."""
        with self._lock:
            if self._session and target_id in (None, self._session.target_id):
                self._session = None
            if target_id is None:
                self._record = None
            self._wake.set()

    def _start_runner(self) -> None:
        """Start the runner, or wake it so the new work starts now (called under the lock)."""
        if self._runner is None:
            self._wake.clear()
            self._runner = threading.Thread(target=self._run, daemon=True, name="connection-monitor-hops")
            self._runner.start()
        else:
            self._wake.set()

    def _needs_start(self, target_id: int, host: str, restart: bool) -> bool:
        session = self._session
        return (restart or session is None or (session.target_id, session.host) != (target_id, host)
                or (session.expired and self._clock() - session.polled >= IDLE_S))

    def _touch(self) -> dict:
        self._session.polled = self._clock()
        return summarize(self._session)

    def available(self) -> bool:
        """Whether the helper can run here; the check runs a process, so it stays outside the lock and its answer is remembered for a while."""
        until, usable = self._available_state
        now = self._clock()
        if now >= until:
            usable = bool(self._available())
            self._available_state = (now + AVAILABLE_CACHE_S, usable)
        return usable

    def _check_available(self) -> None:
        if not self.available():
            raise HopsUnavailable

    def _run(self) -> None:
        while True:
            with self._lock:
                job = self._next()
                if job is None:
                    self._runner = None
                    return
            if job:
                self._trace(*job)
            with self._lock:
                now = self._clock()
                waits = [INTERVAL_S] if self._session and not self._session.expired else []
                if self._record:
                    waits.append(max(0.0, self._record.due - now))
            if self._wake.wait(min(waits, default=0)):
                self._wake.clear()

    def _next(self):
        """(host, live session, recording) to trace now, False for nothing yet, None when nothing is left (under the lock)."""
        session = self._due()
        record = self._record
        now = self._clock()
        if record and now - record.renewed >= IDLE_S:
            self._record = record = None
        if session is None and record is None:
            return None
        if record and session and (record.target_id, record.host) == (session.target_id, session.host):
            record.due = now + RECORD_INTERVAL_S  # the live rounds are recorded
            return session.host, session, record
        if record and now >= record.due:
            record.due = now + RECORD_INTERVAL_S
            return record.host, None, record
        return (session.host, session, None) if session else False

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

    def _trace(self, host: str, session: _Session | None, record: SimpleNamespace | None) -> None:
        started = time.time()
        try:
            result = self._probe.run(host, timeout_ms=TRACE_TIMEOUT_MS, probes=1)
        except Exception as e:  # the next round tries again
            log.warning("Hop trace failed: %s", e)
            result = None
        traced = result is not None and bool(result.hops)
        with self._lock:
            if session and traced:
                session.rounds.append(result)
            elif session:
                session.failed += 1
        if record and traced:
            try:
                record.save(record.target_id, started, result)
            except Exception as e:  # a full disk must not end the measurement
                log.warning("Recording hops failed: %s", e)


def shared(runtime) -> HopSession:
    """The instance's hop measurement, shared by the routes and the collector."""
    # The cache lock is not reentrant: resolve the probe before asking for the session.
    probe = runtime.derived_storage.get(PROBE_KEY, TracerouteProbe)
    return runtime.derived_storage.get(RUNTIME_KEY, lambda: HopSession(probe, lambda: helper_usable(HELPER_PATH)))


def round_replies(result):
    """(hop index, address or None, host, latency) for each request of one trace."""
    for hop in result.hops:
        for ip, latency in hop.replies or [(hop.hop_ip, hop.latency_ms)]:
            yield hop.hop_index, ip, hop.hop_host if ip == hop.hop_ip else None, latency


def request_part(ip, host, latency) -> dict:
    """One request as a summary of its own; merge() combines summaries in time order."""
    if ip is None or latency is None:
        return dict.fromkeys(PART_FIELDS, None) | {"sent": 1, "answered": 0, "rtt_sum": 0.0, "jitter_sum": 0.0,
                                                   "jitter_pairs": 0, "addresses": {}}
    return {"sent": 1, "answered": 1, "rtt_sum": latency, "rtt_min": latency, "rtt_max": latency,
            "jitter_sum": 0.0, "jitter_pairs": 0, "first_ms": latency, "last_ms": latency, "addresses": {ip: host}}


def merge(parts) -> dict:
    """Combine summaries in time order; jitter also counts the change between neighbouring summaries."""
    out = request_part(None, None, None) | {"sent": 0}
    for part in parts:
        out["sent"] += part["sent"]
        for ip, host in part["addresses"].items():
            out["addresses"][ip] = out["addresses"].get(ip) or host
        if not part["answered"]:
            continue
        for field in ("answered", "rtt_sum", "jitter_sum", "jitter_pairs"):
            out[field] += part[field]
        if out["last_ms"] is None:
            out.update(rtt_min=part["rtt_min"], rtt_max=part["rtt_max"], first_ms=part["first_ms"])
        else:
            out.update(rtt_min=min(out["rtt_min"], part["rtt_min"]), rtt_max=max(out["rtt_max"], part["rtt_max"]))
            out["jitter_sum"] += abs(part["first_ms"] - out["last_ms"])
            out["jitter_pairs"] += 1
        out["last_ms"] = part["last_ms"]
    return out


def hop_summary(parts) -> list[dict]:
    """Per hop from (hop index, summary) pairs in time order: requests, loss, latency and answering addresses."""
    by_hop: dict[int, list] = {}
    for index, part in parts:
        by_hop.setdefault(index, []).append(part)
    return [hop_stats(index, merge(by_hop[index])) for index in sorted(by_hop)]


def summarize(session: _Session) -> dict:
    """The live measurement over all its rounds."""
    rounds = list(session.rounds)
    return {
        "target_id": session.target_id,
        "started": session.started_at,
        "rounds": len(rounds),
        "failed": session.failed,
        "expired": session.expired,
        "reached_target": bool(rounds) and rounds[-1].reached_target,
        "hops": hop_summary((index, request_part(ip, host, latency))
                            for result in rounds for index, ip, host, latency in round_replies(result)),
    }


def bucket_part(row) -> dict:
    """A stored hop bucket as a summary."""
    return {field: row[field] for field in PART_FIELDS} | {"addresses": json.loads(row["addresses"])}


def hop_stats(index: int, m: dict) -> dict:
    """The per-hop figures from a merged summary."""
    sent, answered = m["sent"], m["answered"]
    return {
        "hop_index": index,
        "addresses": [{"ip": ip, "host": host} for ip, host in m["addresses"].items()],
        "sent": sent,
        "loss_pct": round((sent - answered) / sent * 100, 2),
        "avg_ms": round(m["rtt_sum"] / answered, 2) if answered else None,
        "min_ms": m["rtt_min"],
        "max_ms": m["rtt_max"],
        # Mean change between consecutive answers.
        "jitter_ms": round(m["jitter_sum"] / m["jitter_pairs"], 2) if m["jitter_pairs"] else None,
    }
