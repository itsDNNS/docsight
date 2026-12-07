"""Tests for Connection Monitor API routes."""

import csv
import io
import subprocess
import time
from datetime import datetime, timezone
from unittest.mock import MagicMock, patch
import pytest

from app.modules.connection_monitor.probe import ProbeEngine
from app.runtime import get_runtime
from tests.modules.connection_monitor.test_probe import icmp_helper_installed


@pytest.fixture
def app(cm_app):
    flask_app, storage, _ = cm_app
    return flask_app, storage


@pytest.fixture
def client(app):
    flask_app, storage = app
    return flask_app.test_client(), storage


def _auth_session(c, marker_source=None):
    """Set authenticated session for protected routes."""
    with c.session_transaction() as sess:
        sess["authenticated"] = True
        if marker_source:
            from app.web_auth import _admin_session_marker
            sess["auth_marker"] = _admin_session_marker(marker_source)


class TestTargetsAPI:
    def test_get_empty_targets(self, client):
        c, _ = client
        resp = c.get("/api/connection-monitor/targets")
        assert resp.status_code == 200
        assert resp.get_json() == []

    def test_create_target(self, client):
        c, _ = client
        resp = c.post(
            "/api/connection-monitor/targets",
            json={"label": "Test", "host": "1.1.1.1"},
        )
        assert resp.status_code == 201
        data = resp.get_json()
        assert data["id"] == 1

    def test_create_target_without_host_is_disabled(self, client):
        c, storage = client
        resp = c.post(
            "/api/connection-monitor/targets",
            json={"label": "New target"},
        )
        assert resp.status_code == 201
        target = storage.get_target(resp.get_json()["id"])
        assert not target["enabled"]

    def test_create_target_with_host_is_enabled(self, client):
        c, storage = client
        resp = c.post(
            "/api/connection-monitor/targets",
            json={"label": "Test", "host": "1.1.1.1"},
        )
        assert resp.status_code == 201
        target = storage.get_target(resp.get_json()["id"])
        assert target["enabled"]

    def test_update_host_auto_enables_target(self, client):
        c, storage = client
        # Create disabled target (no host)
        resp = c.post(
            "/api/connection-monitor/targets",
            json={"label": "New target"},
        )
        tid = resp.get_json()["id"]
        assert not storage.get_target(tid)["enabled"]
        # Update with host - should auto-enable
        resp = c.put(
            f"/api/connection-monitor/targets/{tid}",
            json={"host": "8.8.8.8"},
        )
        assert resp.status_code == 200
        assert storage.get_target(tid)["enabled"]

    def test_update_target(self, client):
        c, storage = client
        storage.create_target("Test", "1.1.1.1")
        resp = c.put(
            "/api/connection-monitor/targets/1",
            json={"label": "Updated"},
        )
        assert resp.status_code == 200

    def test_target_ports_are_stored_on_create_and_update(self, client):
        c, storage = client
        tid = c.post("/api/connection-monitor/targets", json={"label": "Web", "tcp_port": 80}).get_json()["id"]
        assert c.put(f"/api/connection-monitor/targets/{tid}", json={"tcp_port": 8443}).status_code == 200
        assert storage.get_target(tid)["tcp_port"] == 8443

    @pytest.mark.parametrize("port", [0, 65536, "80", True, 1.5, None])
    def test_target_port_must_be_a_whole_number_from_1_to_65535(self, client, port):
        c, storage = client
        tid = storage.create_target("Test", "1.1.1.1")

        created = c.post("/api/connection-monitor/targets", json={"label": "New", "tcp_port": port})
        updated = c.put(f"/api/connection-monitor/targets/{tid}", json={"tcp_port": port})

        assert (created.status_code, updated.status_code) == (400, 400)
        assert [target["tcp_port"] for target in storage.get_targets()] == [443]

    def test_target_requests_need_a_json_object(self, client):
        c, storage = client
        tid = storage.create_target("Test", "1.1.1.1")

        assert c.post("/api/connection-monitor/targets", json=[1]).status_code == 400
        assert c.put(f"/api/connection-monitor/targets/{tid}", json=[1]).status_code == 400

    def test_target_requests_reject_malformed_json(self, client):
        c, storage = client
        tid = storage.create_target("Test", "1.1.1.1")
        body = {"data": "{not json", "content_type": "application/json"}

        assert c.post("/api/connection-monitor/targets", **body).status_code == 400
        assert c.put(f"/api/connection-monitor/targets/{tid}", **body).status_code == 400

    @pytest.mark.parametrize("fields", [
        {"host": 1234},
        {"host": None},
        {"host": ["1.1.1.1"]},
        {"host": "--check"},
        {"host": "-c1"},
        {"host": "1.1.1.1 --check"},
        {"host": "example.com\nother"},
        {"host": "example\x00.com"},
        {"host": "a" * 254},
        {"label": None},
        {"label": ""},
        {"label": "   "},
        {"label": "Router\n# Target: other"},
        {"label": 5},
    ])
    def test_target_requests_reject_invalid_label_or_host(self, client, fields):
        c, storage = client
        tid = storage.create_target("Test", "1.1.1.1")

        created = c.post("/api/connection-monitor/targets", json={"label": "New", **fields})
        updated = c.put(f"/api/connection-monitor/targets/{tid}", json=fields)

        assert (created.status_code, updated.status_code) == (400, 400)
        assert [(t["label"], t["host"]) for t in storage.get_targets()] == [("Test", "1.1.1.1")]

    def test_target_host_is_stored_stripped(self, client):
        c, storage = client
        tid = c.post("/api/connection-monitor/targets", json={"label": "New"}).get_json()["id"]

        resp = c.put(f"/api/connection-monitor/targets/{tid}", json={"host": "  example.com\t"})

        assert resp.status_code == 200
        assert storage.get_target(tid)["host"] == "example.com"
        assert storage.get_target(tid)["enabled"]
        assert c.put(f"/api/connection-monitor/targets/{tid}", json={"host": "a" * 253}).status_code == 200

    def test_delete_target(self, client):
        c, storage = client
        storage.create_target("Test", "1.1.1.1")
        resp = c.delete("/api/connection-monitor/targets/1")
        assert resp.status_code == 200


class TestSamplesAPI:
    def test_get_samples(self, client):
        c, storage = client
        tid = storage.create_target("Test", "1.1.1.1")
        storage.save_samples([
            {"target_id": tid, "timestamp": time.time(), "latency_ms": 10.0, "timeout": False, "probe_method": "tcp"},
        ])
        resp = c.get(f"/api/connection-monitor/samples/{tid}")
        assert resp.status_code == 200
        data = resp.get_json()
        assert len(data["samples"]) == 1

    def test_get_samples_with_time_range(self, client):
        c, storage = client
        tid = storage.create_target("Test", "1.1.1.1")
        now = time.time()
        storage.save_samples([
            {"target_id": tid, "timestamp": now - 200, "latency_ms": 10.0, "timeout": False, "probe_method": "tcp"},
            {"target_id": tid, "timestamp": now - 50, "latency_ms": 20.0, "timeout": False, "probe_method": "tcp"},
        ])
        resp = c.get(f"/api/connection-monitor/samples/{tid}?start={now - 100}")
        data = resp.get_json()
        assert len(data["samples"]) == 1

    @pytest.mark.parametrize(("query", "limit"), [
        ("limit=0", 50000), ("limit=-5", 50000), ("limit=10000000", 50000), ("limit=7", 7), ("", 10000),
    ])
    def test_limit_is_capped(self, client, query, limit):
        c, storage = client
        tid = storage.create_target("Test", "1.1.1.1")

        with patch.object(storage, "iter_samples", return_value=iter(())) as iter_samples:
            c.get(f"/api/connection-monitor/samples/{tid}?{query}&resolution=raw")

        assert iter_samples.call_args.kwargs["limit"] == limit

    @pytest.mark.parametrize("route", ["samples/{tid}", "outages/{tid}", "traces/{tid}", "stats"])
    @pytest.mark.parametrize("query", ["start=nan&end=1", "start=0&end=inf", "start=-inf"])
    def test_non_finite_range_is_rejected(self, client, route, query):
        c, storage = client
        tid = storage.create_target("Test", "1.1.1.1")

        resp = c.get(f"/api/connection-monitor/{route.format(tid=tid)}?{query}&max_points=10")

        assert resp.status_code == 400
        assert resp.get_json() == {"error": "start and end must be finite numbers"}


class TestSamplesResolution:
    def test_raw_returns_envelope_format(self, client):
        """Samples endpoint should return {meta, samples} envelope."""
        c, storage = client
        tid = storage.create_target("Test", "1.1.1.1")
        now = time.time()
        storage.save_samples([
            {"target_id": tid, "timestamp": now, "latency_ms": 10.0, "timeout": False, "probe_method": "tcp"},
        ])
        resp = c.get(f"/api/connection-monitor/samples/{tid}?start={now - 60}&end={now + 60}")
        assert resp.status_code == 200
        data = resp.get_json()
        assert "meta" in data
        assert "samples" in data
        assert data["meta"]["resolution"] == "raw"
        assert data["meta"]["bucket_seconds"] is None
        assert data["meta"]["blended"] is False
        assert data["meta"]["mixed"] is False
        assert data["meta"]["tiers_used"] == ["raw"]
        s = data["samples"][0]
        assert "latency_ms" in s
        assert "packet_loss_pct" in s
        assert "sample_count" in s
        assert s["sample_count"] == 1
        assert s["bucket_seconds"] is None
        assert s["min_latency_ms"] is None
        assert s["max_latency_ms"] is None
        assert s["p95_latency_ms"] is None
        assert "timeout" not in s

    def test_raw_timeout_has_100_loss(self, client):
        """Raw timeout samples should have packet_loss_pct=100.0."""
        c, storage = client
        tid = storage.create_target("Test", "1.1.1.1")
        now = time.time()
        storage.save_samples([
            {"target_id": tid, "timestamp": now, "latency_ms": None, "timeout": True, "probe_method": "tcp"},
        ])
        resp = c.get(f"/api/connection-monitor/samples/{tid}?start={now - 60}&end={now + 60}")
        data = resp.get_json()
        s = data["samples"][0]
        assert s["packet_loss_pct"] == 100.0
        assert s["latency_ms"] is None

    @pytest.mark.parametrize(
        ("resolution", "bucket_seconds"),
        (("1min", 60), ("5min", 300), ("1hr", 3600)),
    )
    def test_forced_resolution_reports_per_sample_tier_width(
        self, client, resolution, bucket_seconds
    ):
        """Explicit aggregate tiers expose the row's coverage on every sample."""
        c, storage = client
        tid = storage.create_target("Test", "1.1.1.1")
        now = time.time()
        with storage._write() as conn:
            conn.execute(
                """INSERT INTO connection_samples_aggregated
                   (target_id, bucket_start, bucket_seconds,
                    avg_latency_ms, min_latency_ms, max_latency_ms,
                    p95_latency_ms, packet_loss_pct, sample_count)
                   VALUES (?, ?, ?, 15.0, 10.0, 20.0, 18.0, 0.0, 12)""",
                (tid, now - 500, bucket_seconds),
            )
        resp = c.get(
            f"/api/connection-monitor/samples/{tid}?resolution={resolution}&start={now - 600}&end={now}"
        )
        data = resp.get_json()
        assert data["meta"]["resolution"] == resolution
        assert data["meta"]["bucket_seconds"] == bucket_seconds
        assert len(data["samples"]) == 1
        s = data["samples"][0]
        assert s["bucket_seconds"] == bucket_seconds
        assert s["min_latency_ms"] == 10.0
        assert s["max_latency_ms"] == 20.0
        assert s["sample_count"] == 12

    def test_auto_7d_range_is_blended(self, client):
        """A 7d range with auto resolution should blend raw + aggregated data."""
        c, storage = client
        tid = storage.create_target("Test", "1.1.1.1")
        now = time.time()
        storage.save_samples([
            {"target_id": tid, "timestamp": now - 3600, "latency_ms": 10.0, "timeout": False, "probe_method": "tcp"},
        ])
        with storage._write() as conn:
            conn.execute(
                """INSERT INTO connection_samples_aggregated
                   (target_id, bucket_start, bucket_seconds,
                    avg_latency_ms, min_latency_ms, max_latency_ms,
                    p95_latency_ms, packet_loss_pct, sample_count)
                   VALUES (?, ?, 60, 15.0, 10.0, 20.0, 18.0, 0.0, 12)""",
                (tid, now - 8 * 86400),
            )
        start = now - 9 * 86400
        end = now
        resp = c.get(f"/api/connection-monitor/samples/{tid}?start={start}&end={end}")
        data = resp.get_json()
        assert data["meta"]["blended"] is True
        assert data["meta"]["mixed"] is True
        assert data["meta"]["tiers_used"] == ["raw", "1min"]
        assert len(data["samples"]) == 2
        assert data["samples"][0]["timestamp"] < data["samples"][1]["timestamp"]
        assert data["samples"][0]["min_latency_ms"] is not None
        assert data["samples"][1]["min_latency_ms"] is None
        assert [sample["bucket_seconds"] for sample in data["samples"]] == [60, None]

    def test_auto_1d_window_beyond_raw_retention_uses_the_aggregates(self, client):
        """A one-day window two weeks back has no raw samples left; its 1-min buckets show instead."""
        c, storage = client
        tid = storage.create_target("Test", "1.1.1.1")
        now = time.time()
        end = now - 14 * 86400
        with storage._write() as conn:
            conn.execute(
                """INSERT INTO connection_samples_aggregated
                   (target_id, bucket_start, bucket_seconds,
                    avg_latency_ms, min_latency_ms, max_latency_ms,
                    p95_latency_ms, packet_loss_pct, sample_count)
                   VALUES (?, ?, 60, 15.0, 10.0, 20.0, 18.0, 0.0, 12)""",
                (tid, end - 3600),
            )
        resp = c.get(f"/api/connection-monitor/samples/{tid}?start={end - 86400}&end={end}")
        data = resp.get_json()
        assert data["meta"]["blended"] is True
        assert data["meta"]["tiers_used"] == ["1min"]
        assert [sample["latency_ms"] for sample in data["samples"]] == [15.0]

    def test_auto_1d_window_within_raw_retention_stays_raw(self, client):
        c, storage = client
        tid = storage.create_target("Test", "1.1.1.1")
        end = time.time() - 2 * 86400
        storage.save_samples([
            {"target_id": tid, "timestamp": end - 3600, "latency_ms": 10.0, "timeout": False, "probe_method": "tcp"},
        ])
        data = c.get(f"/api/connection-monitor/samples/{tid}?start={end - 86400}&end={end}").get_json()
        assert data["meta"]["resolution"] == "raw"
        assert data["meta"]["blended"] is False
        assert [sample["latency_ms"] for sample in data["samples"]] == [10.0]

    def test_auto_90d_range_keeps_recent_raw_data(self, client):
        """A 90d range should still show current raw data even before older buckets exist."""
        c, storage = client
        tid = storage.create_target("Test", "1.1.1.1")
        now = time.time()
        storage.save_samples([
            {"target_id": tid, "timestamp": now - 3600, "latency_ms": 10.0, "timeout": False, "probe_method": "tcp"},
        ])
        resp = c.get(f"/api/connection-monitor/samples/{tid}?start={now - 90 * 86400}&end={now}")
        data = resp.get_json()
        assert data["meta"]["resolution"] == "5min"
        assert data["meta"]["blended"] is True
        assert data["meta"]["mixed"] is False
        assert data["meta"]["tiers_used"] == ["raw"]
        assert len(data["samples"]) == 1
        assert data["samples"][0]["latency_ms"] == 10.0
        assert data["samples"][0]["min_latency_ms"] is None

    def test_auto_90d_range_blends_raw_60s_and_300s(self, client):
        """A 90d range should combine recent raw data with 60s and 300s buckets."""
        c, storage = client
        tid = storage.create_target("Test", "1.1.1.1")
        now = time.time()
        storage.save_samples([
            {"target_id": tid, "timestamp": now - 3600, "latency_ms": 10.0, "timeout": False, "probe_method": "tcp"},
        ])
        with storage._write() as conn:
            conn.execute(
                """INSERT INTO connection_samples_aggregated
                   (target_id, bucket_start, bucket_seconds,
                    avg_latency_ms, min_latency_ms, max_latency_ms,
                    p95_latency_ms, packet_loss_pct, sample_count)
                   VALUES (?, ?, 60, 15.0, 10.0, 20.0, 18.0, 0.0, 12)""",
                (tid, now - 14 * 86400),
            )
            conn.execute(
                """INSERT INTO connection_samples_aggregated
                   (target_id, bucket_start, bucket_seconds,
                    avg_latency_ms, min_latency_ms, max_latency_ms,
                    p95_latency_ms, packet_loss_pct, sample_count)
                   VALUES (?, ?, 300, 25.0, 20.0, 30.0, 28.0, 1.0, 60)""",
                (tid, now - 45 * 86400),
            )
        resp = c.get(f"/api/connection-monitor/samples/{tid}?start={now - 90 * 86400}&end={now}")
        data = resp.get_json()
        assert data["meta"]["resolution"] == "5min"
        assert data["meta"]["blended"] is True
        assert data["meta"]["mixed"] is True
        assert data["meta"]["tiers_used"] == ["raw", "1min", "5min"]
        assert len(data["samples"]) == 3
        assert data["samples"][0]["timestamp"] < data["samples"][1]["timestamp"] < data["samples"][2]["timestamp"]
        assert data["samples"][0]["min_latency_ms"] is not None
        assert data["samples"][1]["min_latency_ms"] is not None
        assert data["samples"][2]["min_latency_ms"] is None
        assert [sample["bucket_seconds"] for sample in data["samples"]] == [300, 60, None]

    def test_auto_without_explicit_range_stays_raw_only(self, client):
        """Without start/end, auto resolution should keep the legacy raw-only behavior."""
        c, storage = client
        tid = storage.create_target("Test", "1.1.1.1")
        now = time.time()
        storage.save_samples([
            {"target_id": tid, "timestamp": now - 60, "latency_ms": 10.0, "timeout": False, "probe_method": "tcp"},
        ])
        with storage._write() as conn:
            conn.execute(
                """INSERT INTO connection_samples_aggregated
                   (target_id, bucket_start, bucket_seconds,
                    avg_latency_ms, min_latency_ms, max_latency_ms,
                    p95_latency_ms, packet_loss_pct, sample_count)
                   VALUES (?, ?, 60, 15.0, 10.0, 20.0, 18.0, 0.0, 12)""",
                (tid, now - 14 * 86400),
            )
        resp = c.get(f"/api/connection-monitor/samples/{tid}")
        data = resp.get_json()
        assert data["meta"]["resolution"] == "raw"
        assert data["meta"]["blended"] is False
        assert data["meta"]["mixed"] is False
        assert data["meta"]["tiers_used"] == ["raw"]
        assert len(data["samples"]) == 1
        assert data["samples"][0]["latency_ms"] == 10.0
        assert data["samples"][0]["min_latency_ms"] is None

    def test_auto_range_uses_exclusive_tier_boundaries(self, client):
        """Tier boundaries should keep near-cutoff samples in exactly one tier."""
        c, storage = client
        tid = storage.create_target("Test", "1.1.1.1")
        now = time.time()
        raw_ts = now - 7 * 86400 + 5
        agg60_near_raw_ts = now - 7 * 86400 - 5
        agg60_near_300_ts = now - 30 * 86400 + 5
        agg300_ts = now - 30 * 86400 - 5
        storage.save_samples([
            {"target_id": tid, "timestamp": raw_ts, "latency_ms": 10.0, "timeout": False, "probe_method": "tcp"},
        ])
        with storage._write() as conn:
            conn.execute(
                """INSERT INTO connection_samples_aggregated
                   (target_id, bucket_start, bucket_seconds,
                    avg_latency_ms, min_latency_ms, max_latency_ms,
                    p95_latency_ms, packet_loss_pct, sample_count)
                   VALUES (?, ?, 60, 15.0, 10.0, 20.0, 18.0, 0.0, 12)""",
                (tid, agg60_near_raw_ts),
            )
            conn.execute(
                """INSERT INTO connection_samples_aggregated
                   (target_id, bucket_start, bucket_seconds,
                    avg_latency_ms, min_latency_ms, max_latency_ms,
                    p95_latency_ms, packet_loss_pct, sample_count)
                   VALUES (?, ?, 60, 17.0, 12.0, 22.0, 19.0, 0.0, 12)""",
                (tid, agg60_near_300_ts),
            )
            conn.execute(
                """INSERT INTO connection_samples_aggregated
                   (target_id, bucket_start, bucket_seconds,
                    avg_latency_ms, min_latency_ms, max_latency_ms,
                    p95_latency_ms, packet_loss_pct, sample_count)
                   VALUES (?, ?, 300, 25.0, 20.0, 30.0, 28.0, 1.0, 60)""",
                (tid, agg300_ts),
            )
        resp = c.get(f"/api/connection-monitor/samples/{tid}?start={now - 90 * 86400}&end={now}")
        data = resp.get_json()
        timestamps = [sample["timestamp"] for sample in data["samples"]]
        assert len(data["samples"]) == 4
        assert timestamps.count(raw_ts) == 1
        assert timestamps.count(agg60_near_raw_ts) == 1
        assert timestamps.count(agg60_near_300_ts) == 1
        assert timestamps.count(agg300_ts) == 1

    def test_get_samples_with_max_points(self, client):
        c, storage = client
        tid = storage.create_target("Test", "1.1.1.1")
        now = time.time()
        storage.save_samples([
            {
                "target_id": tid,
                "timestamp": now - (120 - i),
                "latency_ms": float(10 + (i % 5)),
                "timeout": i % 17 == 0,
                "probe_method": "tcp",
            }
            for i in range(120)
        ])
        resp = c.get(
            f"/api/connection-monitor/samples/{tid}?start={now - 120}&end={now}&limit=0&max_points=10"
        )
        assert resp.status_code == 200
        data = resp.get_json()
        assert len(data["samples"]) <= 10
        assert "sample_count" in data["samples"][0]
        assert "packet_loss_pct" in data["samples"][0]
        assert sum(sample["sample_count"] for sample in data["samples"]) == 120
        assert {sample["bucket_seconds"] for sample in data["samples"]} == {12}

    @pytest.mark.parametrize(
        ("query", "max_buckets", "include_agg"),
        [
            ("start={start}&end={end}&limit=0&max_points=6", 6, False),
            ("start={start}&end={end}&limit=0&resolution=raw&max_points=6", 6, False),
            ("limit=0&max_points=6", 6, False),
            ("start={old_start}&end={end}&limit=0&max_points=10", 10, True),
        ],
    )
    def test_max_points_covers_full_range_past_raw_cap(
        self, client, monkeypatch, query, max_buckets, include_agg
    ):
        """With max_points, raw rows past _MAX_SAMPLES must still be compressed up to end."""
        c, storage = client
        monkeypatch.setattr("app.modules.connection_monitor.routes._MAX_SAMPLES", 20)
        tid = storage.create_target("Test", "1.1.1.1")
        end = time.time()
        start = end - 600
        storage.save_samples([
            {
                "target_id": tid, "timestamp": start + i * 10,
                "latency_ms": None if i % 15 == 0 else float(10 + (i % 7)),
                "timeout": i % 15 == 0, "probe_method": "tcp",
            }
            for i in range(60)
        ])
        expected_count = 60
        if include_agg:
            with storage._write() as conn:
                conn.execute(
                    """INSERT INTO connection_samples_aggregated
                       (target_id, bucket_start, bucket_seconds, avg_latency_ms,
                        min_latency_ms, max_latency_ms, p95_latency_ms, packet_loss_pct, sample_count)
                       VALUES (?, ?, 60, 15.0, 10.0, 20.0, 18.0, 0.0, 12)""",
                    (tid, end - 8 * 86400),
                )
            expected_count += 12

        qs = query.format(start=start, end=end, old_start=end - 9 * 86400)
        resp = c.get(f"/api/connection-monitor/samples/{tid}?{qs}")
        assert resp.status_code == 200
        data = resp.get_json()
        samples = data["samples"]
        assert 1 <= len(samples) <= max_buckets
        assert sum(s["sample_count"] for s in samples) == expected_count
        # Last bucket must reach the newest raw sample instead of stopping at _MAX_SAMPLES.
        assert samples[-1]["timestamp"] + samples[-1]["bucket_seconds"] >= start + 590
        if include_agg:
            assert data["meta"]["tiers_used"] == ["raw", "1min"]
            assert data["meta"]["mixed"] is True
        else:
            assert data["meta"]["tiers_used"] == ["raw"]

        # Without max_points, _MAX_SAMPLES still caps raw responses.
        uncapped_check = c.get(f"/api/connection-monitor/samples/{tid}?start={start}&end={end}&limit=0").get_json()
        assert len(uncapped_check["samples"]) == 20


class TestPinnedDaysAPI:
    def test_list_pinned_days_empty(self, client):
        c, _ = client
        resp = c.get("/api/connection-monitor/pinned-days")
        assert resp.status_code == 200
        assert resp.get_json() == []

    def test_pin_day(self, client):
        c, _ = client
        resp = c.post(
            "/api/connection-monitor/pinned-days",
            json={"date": "2026-03-10"},
        )
        assert resp.status_code == 201
        days = c.get("/api/connection-monitor/pinned-days").get_json()
        assert len(days) == 1
        assert days[0]["date"] == "2026-03-10"
        assert "utc_start" in days[0]
        assert "utc_end" in days[0]

    @pytest.mark.parametrize("body", ["{not json", '{"timestamp": "nan"}', '{"timestamp": "inf"}', '{"timestamp": 1e300}', '{"timestamp": 253402300799}'])
    def test_pin_day_rejects_unusable_input(self, client, body):
        c, _ = client
        with patch("app.modules.connection_monitor.routes._get_tz", return_value="Europe/Berlin"):
            resp = c.post("/api/connection-monitor/pinned-days", data=body, content_type="application/json")
        assert resp.status_code == 400
        assert c.get("/api/connection-monitor/pinned-days").get_json() == []

    @pytest.mark.parametrize(("zone", "pins", "listed"), [
        ("Europe/Berlin", ["0001-01-01", "1969-12-31", "2026-03-10"], ["2026-03-10", "1969-12-31"]),
        ("Pacific/Apia", ["2011-12-30", "2026-03-10"], ["2026-03-10"]),  # 2011-12-30 was skipped there
    ])
    def test_list_pinned_days_leaves_out_unusable_rows(self, client, zone, pins, listed):
        c, storage = client
        for day in pins:
            storage.pin_day(day)
        with patch("app.modules.connection_monitor.routes._get_tz", return_value=zone):
            days = c.get("/api/connection-monitor/pinned-days").get_json()
        assert [d["date"] for d in days] == listed
        assert all(d["utc_start"] < d["utc_end"] for d in days)

    @pytest.mark.parametrize("zone", ["UTC", ""])  # "" means no zone could be found: UTC
    def test_pin_day_via_timestamp(self, client, zone):
        """POST with timestamp instead of date derives date server-side."""
        c, _ = client
        from datetime import datetime, timezone
        # 2026-03-10 12:00:00 UTC
        ts = datetime(2026, 3, 10, 12, 0, 0, tzinfo=timezone.utc).timestamp()
        with patch("app.modules.connection_monitor.routes._get_tz", return_value=zone):
            resp = c.post(
                "/api/connection-monitor/pinned-days",
                json={"timestamp": ts},
            )
        assert resp.status_code == 201
        days = c.get("/api/connection-monitor/pinned-days").get_json()
        assert len(days) == 1
        assert days[0]["date"] == "2026-03-10"

    def test_pin_day_with_label(self, client):
        c, _ = client
        resp = c.post(
            "/api/connection-monitor/pinned-days",
            json={"date": "2026-03-10", "label": "Outage"},
        )
        assert resp.status_code == 201
        days = c.get("/api/connection-monitor/pinned-days").get_json()
        assert days[0]["label"] == "Outage"

    @pytest.mark.parametrize("day", ["not-a-date", "2026-02-30", "0001-01-01", "1969-12-31", "1\u066969-12-31",
                                     20260710, 0, False])
    def test_pin_day_invalid_date(self, client, day):
        """A given date is validated even when a usable timestamp is sent along."""
        c, _ = client
        resp = c.post(
            "/api/connection-monitor/pinned-days",
            json={"date": day, "timestamp": time.time() - 86400},
        )
        assert resp.status_code == 400
        assert resp.get_json() == {"error": "invalid date"}

    def test_pin_day_future_date(self, client):
        c, _ = client
        resp = c.post(
            "/api/connection-monitor/pinned-days",
            json={"date": "2099-01-01"},
        )
        assert resp.status_code == 400

    @pytest.mark.parametrize("body", [{}, ["2026-07-10"]])
    def test_pin_day_missing_date_and_timestamp(self, client, body):
        c, _ = client
        resp = c.post(
            "/api/connection-monitor/pinned-days",
            json=body,
        )
        assert resp.status_code == 400

    def test_unpin_day(self, client):
        c, _ = client
        c.post("/api/connection-monitor/pinned-days", json={"date": "2026-03-10"})
        resp = c.delete("/api/connection-monitor/pinned-days/2026-03-10")
        assert resp.status_code == 200
        days = c.get("/api/connection-monitor/pinned-days").get_json()
        assert len(days) == 0

    def test_unpin_nonexistent(self, client):
        c, _ = client
        resp = c.delete("/api/connection-monitor/pinned-days/2026-01-01")
        assert resp.status_code == 404

    def test_pinned_day_older_than_7d_returns_raw(self, client):
        """Pinned day raw data should be served when resolution=raw, even beyond the 7d window."""
        c, storage = client
        tid = storage.create_target("Test", "1.1.1.1")
        now = time.time()
        old_ts = now - 10 * 86400  # 10 days ago
        from datetime import datetime
        old_date = datetime.fromtimestamp(old_ts).strftime("%Y-%m-%d")
        storage.pin_day(old_date)
        storage.save_samples([
            {"target_id": tid, "timestamp": old_ts, "latency_ms": 42.0, "timeout": False, "probe_method": "tcp"},
            {"target_id": tid, "timestamp": old_ts + 5, "latency_ms": 43.0, "timeout": False, "probe_method": "tcp"},
        ])
        # Simulate what the JS does for pinned days: resolution=raw
        resp = c.get(
            f"/api/connection-monitor/samples/{tid}"
            f"?start={old_ts - 3600}&end={old_ts + 86400}&limit=0&resolution=raw"
        )
        data = resp.get_json()
        assert data["meta"]["resolution"] == "raw"
        assert len(data["samples"]) == 2
        assert data["samples"][0]["latency_ms"] == 42.0
        assert data["samples"][0]["sample_count"] == 1

    def test_pinned_day_older_than_7d_export_returns_raw(self, client):
        """CSV export of a pinned day should return raw samples."""
        c, storage = client
        tid = storage.create_target("Test", "1.1.1.1")
        now = time.time()
        old_ts = now - 10 * 86400
        from datetime import datetime
        old_date = datetime.fromtimestamp(old_ts).strftime("%Y-%m-%d")
        storage.pin_day(old_date)
        storage.save_samples([
            {"target_id": tid, "timestamp": old_ts, "latency_ms": 42.0, "timeout": False, "probe_method": "tcp"},
        ])
        resp = c.get(f"/api/connection-monitor/export/{tid}?start={old_ts - 3600}&end={old_ts + 86400}&resolution=raw")
        assert resp.status_code == 200
        import csv, io
        rows = list(csv.reader(io.StringIO(resp.data.decode())))
        assert len(rows) == 2  # header + 1 data row
        assert "latency_ms" in rows[0]


class TestSummaryAPI:
    def test_get_summary(self, client):
        c, storage = client
        tid = storage.create_target("Test", "1.1.1.1")
        now = time.time()
        storage.save_samples([
            {"target_id": tid, "timestamp": now - 5, "latency_ms": 10.0, "timeout": False, "probe_method": "tcp"},
        ])
        resp = c.get("/api/connection-monitor/summary")
        assert resp.status_code == 200

    def test_summary_is_empty_when_connection_monitor_is_disabled(self, client):
        c, storage = client
        tid = storage.create_target("Test", "1.1.1.1", enabled=True)
        now = time.time()
        storage.save_samples([
            {"target_id": tid, "timestamp": now - 5, "latency_ms": 10.0, "timeout": False, "probe_method": "tcp"},
        ])

        mock_cfg = MagicMock()
        mock_cfg.get.side_effect = lambda key, default=None: (
            False if key == "connection_monitor_enabled" else default
        )
        with patch.object(get_runtime(c.application), "config_manager", mock_cfg):
            resp = c.get("/api/connection-monitor/summary")

        assert resp.status_code == 200
        assert resp.get_json() == {}

    @staticmethod
    def _cfg(enabled=True, demo=False, interval_ms=5000):
        cfg = MagicMock()
        cfg.is_demo_mode.return_value = demo
        values = {"connection_monitor_enabled": enabled, "connection_monitor_poll_interval_ms": interval_ms}
        cfg.get.side_effect = lambda key, default=None: values.get(key, default)
        return cfg

    def test_summary_window_covers_three_probe_intervals(self, client):
        c, storage = client
        tid = storage.create_target("Test", "1.1.1.1", enabled=True)
        storage.save_samples([
            {"target_id": tid, "timestamp": time.time() - 150, "latency_ms": 12.0, "timeout": False, "probe_method": "tcp"},
        ])
        runtime = get_runtime(c.application)

        with patch.object(runtime, "config_manager", self._cfg(interval_ms=5000)):
            default = c.get("/api/connection-monitor/summary").get_json()[str(tid)]
        with patch.object(runtime, "config_manager", self._cfg(interval_ms=60000)):
            slow = c.get("/api/connection-monitor/summary").get_json()[str(tid)]

        assert default["window_seconds"] == 60
        assert default["sample_count"] == 0
        assert slow["window_seconds"] == 180
        assert slow["sample_count"] == 1
        assert slow["avg_latency_ms"] == 12.0
        assert (slow["latency_count"], slow["p95_latency_ms"]) == (1, 12.0)

    def test_demo_summary_uses_the_newest_seeded_samples(self, client):
        c, storage = client
        tid = storage.create_target("Demo", "1.1.1.1", enabled=True)
        hour_ago = time.time() - 3600
        storage.save_samples([
            {"target_id": tid, "timestamp": hour_ago - 20, "latency_ms": 10.0, "timeout": False, "probe_method": "tcp"},
            {"target_id": tid, "timestamp": hour_ago, "latency_ms": 14.0, "timeout": False, "probe_method": "tcp"},
            {"target_id": tid, "timestamp": hour_ago - 600, "latency_ms": 90.0, "timeout": False, "probe_method": "tcp"},
        ])
        runtime = get_runtime(c.application)

        with patch.object(runtime, "config_manager", self._cfg(enabled=False, demo=True)):
            demo = c.get("/api/connection-monitor/summary").get_json()[str(tid)]
        with patch.object(runtime, "config_manager", self._cfg(enabled=True, demo=False)):
            live = c.get("/api/connection-monitor/summary").get_json()[str(tid)]

        assert demo["sample_count"] == 2
        assert demo["avg_latency_ms"] == 12.0
        assert live["sample_count"] == 0

    def test_get_range_stats(self, client, range_samples):
        c, _ = client
        tid, now = range_samples
        resp = c.get(f"/api/connection-monitor/stats?start={now - 60}&end={now}")
        assert resp.status_code == 200
        data = resp.get_json()
        stats = data[str(tid)]
        assert stats["sample_count"] == 4
        assert stats["latency_count"] == 3
        assert stats["p95_latency_ms"] == 30.0


class TestOutagesAPI:
    def test_get_outages(self, client):
        c, storage = client
        tid = storage.create_target("Test", "1.1.1.1")
        now = time.time()
        samples = [{"target_id": tid, "timestamp": now - 10, "latency_ms": 10.0, "timeout": False, "probe_method": "tcp"}]
        for i in range(6):
            samples.append({"target_id": tid, "timestamp": now - 9 + i, "latency_ms": None, "timeout": True, "probe_method": "tcp"})
        samples.append({"target_id": tid, "timestamp": now, "latency_ms": 10.0, "timeout": False, "probe_method": "tcp"})
        storage.save_samples(samples)
        resp = c.get(f"/api/connection-monitor/outages/{tid}")
        assert resp.status_code == 200
        data = resp.get_json()
        assert len(data) >= 1

    @pytest.mark.parametrize("threshold", [0, -3])
    def test_non_positive_threshold_counts_single_timeouts(self, client, threshold):
        c, storage = client
        tid = storage.create_target("Test", "1.1.1.1")
        now = time.time()
        storage.save_samples([
            {"target_id": tid, "timestamp": now - 2, "latency_ms": 10.0, "timeout": False, "probe_method": "tcp"},
            {"target_id": tid, "timestamp": now - 1, "latency_ms": None, "timeout": True, "probe_method": "tcp"},
            {"target_id": tid, "timestamp": now, "latency_ms": 10.0, "timeout": False, "probe_method": "tcp"},
        ])

        resp = c.get(f"/api/connection-monitor/outages/{tid}?threshold={threshold}")

        assert resp.status_code == 200
        assert len(resp.get_json()) == 1


class TestExportAPI:
    def test_csv_export(self, client):
        c, storage = client
        tid = storage.create_target("Test", "1.1.1.1")
        now = time.time()
        storage.save_samples([
            {"target_id": tid, "timestamp": now, "latency_ms": 10.0, "timeout": False, "probe_method": "tcp"},
        ])
        resp = c.get(f"/api/connection-monitor/export/{tid}")
        assert resp.status_code == 200
        assert "text/csv" in resp.content_type
        content = resp.data.decode()
        reader = csv.reader(io.StringIO(content))
        rows = list(reader)
        assert len(rows) == 2  # header + 1 data row

    def test_csv_export_aggregated(self, client):
        c, storage = client
        tid = storage.create_target("Test", "1.1.1.1")
        now = time.time()
        with storage._write() as conn:
            conn.execute(
                """INSERT INTO connection_samples_aggregated
                   (target_id, bucket_start, bucket_seconds,
                    avg_latency_ms, min_latency_ms, max_latency_ms,
                    p95_latency_ms, packet_loss_pct, sample_count)
                   VALUES (?, ?, 60, 15.0, 10.0, 20.0, 18.0, 5.0, 12)""",
                (tid, now - 500),
            )
        resp = c.get(f"/api/connection-monitor/export/{tid}?resolution=1min")
        assert resp.status_code == 200
        assert "text/csv" in resp.content_type
        content = resp.data.decode()
        reader = csv.reader(io.StringIO(content))
        rows = list(reader)
        assert len(rows) == 2  # header + 1 data row
        assert "avg_latency_ms" in rows[0]
        assert "packet_loss_pct" in rows[0]

    def test_pinglog_export_formats_raw_samples_for_isp_evidence(self, client):
        c, storage = client
        tid = storage.create_target("Cloudflare", "1.1.1.1")
        base_ts = datetime(2026, 6, 5, 15, 3, 37, 457000, tzinfo=timezone.utc).timestamp()
        storage.save_samples([
            {"target_id": tid, "timestamp": base_ts, "latency_ms": 28.8, "timeout": False, "probe_method": "icmp"},
            {"target_id": tid, "timestamp": base_ts + 0.989, "latency_ms": None, "timeout": True, "probe_method": "icmp"},
        ])

        resp = c.get(
            f"/api/connection-monitor/export/{tid}"
            f"?start={base_ts - 1}&end={base_ts + 2}&format=pinglog"
        )

        assert resp.status_code == 200
        assert "text/plain" in resp.content_type
        assert "connection_monitor_Cloudflare_raw_ping.log" in resp.headers["Content-Disposition"]
        lines = resp.data.decode().splitlines()
        assert lines[:4] == [
            "# DOCSight raw ping log",
            "# Target: Cloudflare (1.1.1.1)",
            "# Timezone: UTC",
            "# Format: YYYY-MM-DD HH:MM:SS.mmm TZ target status latency unit method",
        ]
        assert "# Range: 2026-06-05 15:03:36.457 UTC to 2026-06-05 15:03:39.457 UTC" in lines
        assert [line for line in lines if line and not line.startswith("#")] == [
            "2026-06-05 15:03:37.457 UTC 1.1.1.1 pong 28.800 ms icmp",
            "2026-06-05 15:03:38.446 UTC 1.1.1.1 timeout - - icmp",
        ]

    def test_exports_use_safe_filenames(self, client):
        c, storage = client
        tid = storage.create_target("Mein Zähler", "192.0.2.1")

        csv_resp = c.get(f"/api/connection-monitor/export/{tid}")
        pinglog_resp = c.get(f"/api/connection-monitor/export/{tid}?format=pinglog")

        assert csv_resp.headers["Content-Disposition"] == 'attachment; filename="connection_monitor_Mein_Z_hler.csv"'
        assert pinglog_resp.headers["Content-Disposition"] == (
            'attachment; filename="connection_monitor_Mein_Z_hler_raw_ping.log"'
        )

    def test_csv_export_label_cannot_inject_headers(self, client):
        c, storage = client
        tid = storage.create_target('evil"\r\nSet-Cookie: x=1', "192.0.2.1")

        resp = c.get(f"/api/connection-monitor/export/{tid}")

        assert resp.status_code == 200
        assert "Set-Cookie" not in resp.headers
        assert resp.headers["Content-Disposition"] == (
            'attachment; filename="connection_monitor_evil_Set-Cookie_x_1.csv"'
        )

    @pytest.mark.parametrize("query", ["start=nan", "end=inf", "start=-inf&end=0"])
    def test_export_rejects_non_finite_range(self, client, query):
        c, storage = client
        tid = storage.create_target("Test", "192.0.2.1")

        resp = c.get(f"/api/connection-monitor/export/{tid}?{query}&format=pinglog")

        assert resp.status_code == 400

    def test_export_rejects_unknown_format(self, client):
        c, storage = client
        tid = storage.create_target("Cloudflare", "1.1.1.1")

        resp = c.get(f"/api/connection-monitor/export/{tid}?format=pinglg")

        assert resp.status_code == 400
        assert resp.get_json() == {"error": "unsupported_format"}


class TestCapabilityAPI:
    def test_capability(self, client):
        c, _ = client
        resp = c.get("/api/connection-monitor/capability")
        assert resp.status_code == 200
        data = resp.get_json()
        assert data["method"] == "tcp"


class TestAuthProtection:
    """Signed-in requests with auth enabled; the route auth coverage test checks the 401s."""

    def test_authenticated_capability_hides_probe_detection_details(
        self, auth_client
    ):
        c, _ = auth_client
        _auth_session(c, "hashed_pw")
        helper_marker = "ROUTE_HELPER_STDERR_INTERNAL_MARKER"
        raw_marker = "ROUTE_RAW_SOCKET_INTERNAL_MARKER"
        helper_failure = subprocess.CompletedProcess(
            args=["/private/docsight-icmp-helper", "--check"],
            returncode=2,
            stdout="",
            stderr=f"{helper_marker}: /private/helper/config\n",
        )

        with icmp_helper_installed(
            helper_failure,
            PermissionError(f"{raw_marker}: permission denied for raw protocol"),
        ), patch(
            "app.modules.connection_monitor.routes._get_probe_engine",
            side_effect=lambda: ProbeEngine(method="auto"),
        ):
            resp = c.get("/api/connection-monitor/capability")

        assert resp.status_code == 200
        data = resp.get_json()
        assert data["method"] == "tcp"
        assert data["reason"] == "ICMP probing is unavailable"
        assert data["hint"] == (
            "Add cap_add: [NET_RAW] to your Docker Compose file "
            "for ICMP probing (more accurate)."
        )
        response_text = resp.get_data(as_text=True)
        assert helper_marker not in response_text
        assert raw_marker not in response_text
        assert "/private/" not in response_text

    def test_authenticated_request_passes(self, auth_client):
        c, _ = auth_client
        _auth_session(c, "hashed_pw")
        assert c.get("/api/connection-monitor/targets").status_code == 200
