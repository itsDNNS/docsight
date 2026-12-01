from dataclasses import dataclass, field
import hashlib
import logging
import socket
import subprocess
import time
from concurrent.futures import ThreadPoolExecutor, wait

log = logging.getLogger("docsis.traceroute")

HELPER_PATH = "/usr/local/bin/docsight-traceroute-helper"

# Reverse lookups share a few threads and remember answers for an hour, so
# repeated traces cannot pile up threads or queued lookups behind a slow resolver.
PTR_CACHE_S = 3600
_PTR_POOL = ThreadPoolExecutor(max_workers=8, thread_name_prefix="traceroute-ptr")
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
        for line in stdout.strip().splitlines():
            parts = line.split("\t")
            if len(parts) != 3:
                continue
            ip = None if parts[1] == "*" else parts[1]
            replies.setdefault(int(parts[0]), []).append((ip, None if ip is None else float(parts[2])))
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
        stale = {h.hop_ip for h in hops if h.hop_ip and _PTR_CACHE.get(h.hop_ip, (0.0, None))[0] <= now}
        for ip in stale:
            # Holds the address while its lookup runs, so no second lookup queues up.
            _PTR_CACHE[ip] = (now + PTR_CACHE_S, None)
        wait([_PTR_POOL.submit(_lookup, ip) for ip in stale], timeout=self.DNS_TIMEOUT_S)
        for h in hops:
            if h.hop_ip:
                h.hop_host = _PTR_CACHE[h.hop_ip][1]
        return hops

    @staticmethod
    def _compute_fingerprint(hops: list[TracerouteHop]) -> str:
        parts = [h.hop_ip if h.hop_ip else "*" for h in hops]
        return hashlib.sha256("|".join(parts).encode()).hexdigest()


def _lookup(ip: str) -> None:
    try:
        host = socket.gethostbyaddr(ip)[0]
    except Exception:  # also ValueError/TypeError for a malformed hop address
        host = None
    _PTR_CACHE[ip] = (time.monotonic() + PTR_CACHE_S, host)
