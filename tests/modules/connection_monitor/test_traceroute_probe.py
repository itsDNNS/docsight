"""Tests for the TracerouteProbe wrapper."""

import hashlib
import subprocess
import threading
from unittest.mock import patch

import pytest

from app.modules.connection_monitor import traceroute_probe
from app.modules.connection_monitor.traceroute_probe import TracerouteProbe, HELPER_PATH

MODULE = "app.modules.connection_monitor.traceroute_probe"

# One line per request: two requests per hop, the second hop answers from two routers.
TRACE = (
    "1\t192.168.1.1\t1.50\n"
    "1\t192.168.1.1\t1.23\n"
    "2\t10.0.0.1\t5.67\n"
    "2\t10.0.0.2\t4.10\n"
    "3\t*\t-1\n"
    "3\t*\t-1\n"
    "4\t8.8.8.8\t12.34\n"
    "4\t*\t-1\n"
)


@pytest.fixture(autouse=True)
def empty_ptr_cache():
    traceroute_probe._PTR_CACHE.clear()


def _run(stdout="", returncode=0, dns=OSError, host="8.8.8.8", **kwargs):
    """Run the probe against canned helper output; returns (result, subprocess mock)."""
    completed = subprocess.CompletedProcess(args=[], returncode=returncode, stdout=stdout, stderr="")
    with patch(f"{MODULE}.subprocess.run", return_value=completed) as run, \
         patch(f"{MODULE}.socket.gethostbyaddr", side_effect=dns):
        return TracerouteProbe().run(host, **kwargs), run


def test_groups_requests_into_hops():
    result, _ = _run(TRACE)
    assert result.reached_target is True
    assert [(h.hop_index, h.hop_ip, h.latency_ms, h.probes_responded) for h in result.hops] == [
        (1, "192.168.1.1", 1.23, 2),
        (2, "10.0.0.1", 4.10, 2),
        (3, None, None, 0),
        (4, "8.8.8.8", 12.34, 1),
    ]
    assert result.hops[1].replies == [("10.0.0.1", 5.67), ("10.0.0.2", 4.10)]
    assert result.hops[3].replies == [("8.8.8.8", 12.34), (None, None)]


def test_parses_ipv6_hops():
    result, _ = _run("1\t2001:db8::1\t1.23\n2\t*\t-1\n3\t2606:4700:4700::1111\t12.34\n", host="2606:4700:4700::1111")
    assert [h.hop_ip for h in result.hops] == ["2001:db8::1", None, "2606:4700:4700::1111"]


@pytest.mark.parametrize("kwargs, expected", [
    ({}, ["30", "2000", "3"]),
    ({"max_hops": 12, "timeout_ms": 800, "probes": 1}, ["12", "800", "1"]),
])
def test_passes_host_and_limits_to_the_helper(kwargs, expected):
    _, run = _run(host="2606:4700:4700::1111", **kwargs)
    assert run.call_args.args[0] == [HELPER_PATH, "2606:4700:4700::1111", *expected]


@pytest.mark.parametrize("returncode, stdout, hops", [
    (1, "1\t192.168.1.1\t1.23\n2\t*\t-1\n", 2),  # max hops exceeded
    (2, "", 0),  # helper error
])
def test_unreached_target(returncode, stdout, hops):
    result, _ = _run(stdout, returncode=returncode)
    assert (result.reached_target, len(result.hops)) == (False, hops)
    assert result.route_fingerprint != ""


def test_helper_not_found():
    with patch(f"{MODULE}.subprocess.run", side_effect=FileNotFoundError):
        result = TracerouteProbe().run("8.8.8.8")
    assert (result.reached_target, result.hops, result.route_fingerprint) == (False, [], "")


def test_timeout_keeps_partial_results():
    exc = subprocess.TimeoutExpired(cmd=[HELPER_PATH], timeout=30)
    exc.stdout = "1\t192.168.1.1\t1.23\n2\t10.0.0.1\t5.67\n"
    with patch(f"{MODULE}.subprocess.run", side_effect=exc), \
         patch(f"{MODULE}.socket.gethostbyaddr", side_effect=OSError):
        result = TracerouteProbe().run("8.8.8.8")
    assert result.reached_target is False
    assert [h.hop_ip for h in result.hops] == ["192.168.1.1", "10.0.0.1"]


@pytest.mark.parametrize("stdout, route", [
    ("1\t192.168.1.1\t1.23\n2\t*\t-1\n3\t8.8.8.8\t12.34\n", "192.168.1.1|*|8.8.8.8"),
    ("1\t2001:db8::1\t1.23\n2\t*\t-1\n3\t2606:4700:4700::1111\t12.34\n", "2001:db8::1|*|2606:4700:4700::1111"),
])
def test_route_fingerprint(stdout, route):
    result, _ = _run(stdout)
    assert result.route_fingerprint == hashlib.sha256(route.encode()).hexdigest()


def test_reverse_dns_names_each_hop_once():
    names = {"192.168.1.1": "gateway.local", "10.0.0.1": "router.isp.net", "8.8.8.8": "dns.google"}
    calls = []

    def lookup(ip):
        calls.append(ip)
        if ip in names:
            return names[ip], [], [ip]
        raise OSError("not found")

    for _ in range(2):
        result, _ = _run(TRACE, dns=lookup)
        assert [h.hop_host for h in result.hops] == ["gateway.local", "router.isp.net", None, "dns.google"]
    # The second trace answers from the cache.
    assert sorted(calls) == sorted(["192.168.1.1", "10.0.0.1", "8.8.8.8"])


@pytest.mark.parametrize("error", [
    OSError("timeout"), UnicodeError("label too long"), TypeError("embedded null character"),
    RuntimeError("unexpected"),
])
def test_reverse_dns_failure_leaves_host_empty(error):
    result, _ = _run("1\t192.168.1.1\t1.23\n2\t10.0.0.1\t5.67\n", dns=error)
    assert [h.hop_host for h in result.hops] == [None, None]


def test_slow_reverse_dns_does_not_hold_the_trace(monkeypatch):
    monkeypatch.setattr(TracerouteProbe, "DNS_TIMEOUT_S", 0.05)
    release = threading.Event()

    def slow(ip):
        release.wait(5)
        return "late.example", [], [ip]

    try:
        result, _ = _run("1\t192.0.2.1\t1.00\n", dns=slow)
        assert result.hops[0].hop_host is None
    finally:
        release.set()
