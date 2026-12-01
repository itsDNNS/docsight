from dataclasses import dataclass, field
import hashlib
import logging
import math
import socket
import subprocess
import threading
import time
from concurrent.futures import ThreadPoolExecutor, wait

log = logging.getLogger("docsis.traceroute")

HELPER_PATH = "/usr/local/bin/docsight-traceroute-helper"

# Reverse lookups share a few threads and remember names for an hour (misses
# for five minutes), so repeated traces cannot pile up threads or queued
# lookups behind a slow resolver.
PTR_CACHE_S = 3600
PTR_MISS_CACHE_S = 300
PTR_CACHE_MAX = 1024
_PTR_POOL = ThreadPoolExecutor(max_workers=8, thread_name_prefix="traceroute-ptr")
_PTR_LOCK = threading.Lock()
_PTR_CACHE: dict[str, tuple[float, str | None]] = {}

@dataclass
class TracerouteHop:
    hop_index: int
    hop_ip: str | None
    hop_host: str | None
    latency_ms: float | None
    probes_responded: int
    # (address, latency_ms) per request; both None without a reply.
    replies: list[tuple[str | None, float | None]] = field(default_factory=list)

@dataclass
class TracerouteResult:
    hops: list[TracerouteHop]
    reached_target: bool
    route_fingerprint: str

class TracerouteProbe:
    TOTAL_TIMEOUT_S = 30
    DNS_TIMEOUT_S = 3.0

    def run(self, host: str, max_hops: int = 30, timeout_ms: int = 2000, probes: int = 3) -> TracerouteResult:
        try:
            result = subprocess.run(
                [HELPER_PATH, host, str(max_hops), str(timeout_ms), str(probes)],
                capture_output=True, text=True, timeout=self.TOTAL_TIMEOUT_S,
            )
            stdout = result.stdout
            reached = result.returncode == 0
        except subprocess.TimeoutExpired as e:
            stdout = e.stdout or ""
            if isinstance(stdout, bytes):
                stdout = stdout.decode("utf-8", errors="replace")
            reached = False
            log.warning("Traceroute to %s timed out after %ds", host, self.TOTAL_TIMEOUT_S)
        except FileNotFoundError:
            log.error("Traceroute helper not found at %s", HELPER_PATH)
            return TracerouteResult(hops=[], reached_target=False, route_fingerprint="")
        except Exception as e:
            log.error("Traceroute failed: %s", e)
            return TracerouteResult(hops=[], reached_target=False, route_fingerprint="")

        hops = self._parse_output(stdout)
        hops = self._resolve_dns(hops)
        fingerprint = self._compute_fingerprint(hops)
        return TracerouteResult(hops=hops, reached_target=reached, route_fingerprint=fingerprint)

    def _parse_output(self, stdout: str) -> list[TracerouteHop]:
        """One helper line per request: hop_index, address or *, latency_ms or -1."""
        replies: dict[int, list[tuple[str | None, float | None]]] = {}
        malformed = 0
        for line in filter(str.strip, stdout.splitlines()):
            reply = _parse_line(line)
            if reply is None:
                malformed += 1
                continue
            replies.setdefault(reply[0], []).append(reply[1:])
        if malformed:
            log.warning("Ignored %d malformed traceroute helper line(s)", malformed)
        hops = []
        for hop_index, answers in replies.items():
            answered = [(ip, ms) for ip, ms in answers if ip]
            hops.append(TracerouteHop(
                hop_index=hop_index, hop_ip=answered[0][0] if answered else None, hop_host=None,
                latency_ms=min((ms for _, ms in answered), default=None),
                probes_responded=len(answered), replies=answers,
            ))
        return hops

    def _resolve_dns(self, hops: list[TracerouteHop]) -> list[TracerouteHop]:
        now = time.monotonic()
        with _PTR_LOCK:
            stale = {h.hop_ip for h in hops if h.hop_ip and _PTR_CACHE.get(h.hop_ip, (0.0, None))[0] <= now}
            for ip in stale:
                # Holds the address while its lookup runs, so no second lookup queues up.
                _ptr_put(ip, None, PTR_MISS_CACHE_S)
        lookups = {_PTR_POOL.submit(_lookup, ip): ip for ip in stale}
        _, pending = wait(lookups, timeout=self.DNS_TIMEOUT_S)
        with _PTR_LOCK:
            # A lookup that never started must not keep its address unresolved.
            for future in pending:
                if future.cancel():
                    _PTR_CACHE.pop(lookups[future], None)
            for h in hops:
                if h.hop_ip:
                    h.hop_host = _PTR_CACHE.get(h.hop_ip, (0.0, None))[1]
        return hops

    @staticmethod
    def _compute_fingerprint(hops: list[TracerouteHop]) -> str:
        parts = [h.hop_ip if h.hop_ip else "*" for h in hops]
        return hashlib.sha256("|".join(parts).encode()).hexdigest()



def _parse_line(line: str) -> tuple[int, str | None, float | None] | None:
    """(hop, address, latency_ms) of one helper line, None for a malformed one."""
    parts = line.split("\t")
    try:
        hop = int(parts[0])
        if len(parts) != 3 or hop < 1 or not parts[1]:
            return None
        if parts[1] == "*":
            return hop, None, None
        latency = float(parts[2])
    except ValueError:
        return None
    return (hop, parts[1], latency) if math.isfinite(latency) and latency >= 0 else None


def _ptr_put(ip: str, host: str | None, ttl: float) -> None:
    """Cache a reverse lookup; the caller holds _PTR_LOCK. Full: drop the oldest entry."""
    _PTR_CACHE.pop(ip, None)  # a renewed entry moves to the end
    if len(_PTR_CACHE) >= PTR_CACHE_MAX:
        del _PTR_CACHE[next(iter(_PTR_CACHE))]
    _PTR_CACHE[ip] = (time.monotonic() + ttl, host)


def _lookup(ip: str) -> None:
    try:
        host = socket.gethostbyaddr(ip)[0]
    except Exception:  # also ValueError/TypeError for a malformed hop address
        host = None
    with _PTR_LOCK:
        _ptr_put(ip, host, PTR_CACHE_S if host else PTR_MISS_CACHE_S)
