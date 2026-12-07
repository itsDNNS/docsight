"""Tests for Connection Monitor storage layer."""

import sqlite3
import time
from datetime import date, datetime, timedelta, timezone
from zoneinfo import ZoneInfo

import pytest

from app.modules.connection_monitor.routes import _compress_samples
from app.modules.connection_monitor.storage import ConnectionMonitorStorage


# Each retention job that spares pinned days, with the rows it prunes.
_RETENTION_JOB_SPECS = [
    ("cleanup", lambda storage, tid, zone: storage.cleanup(7, zone), lambda storage, tid: storage.get_samples(tid)),
    ("aggregate", lambda storage, tid, zone: storage.aggregate_raw_to_buckets(tid, cutoff=time.time(), tz_name=zone),
     lambda storage, tid: storage.get_samples(tid)),
    ("traces", lambda storage, tid, zone: storage.cleanup_traces(7, zone), lambda storage, tid: storage.get_traces(tid)),
]
_RETENTION_JOBS = pytest.mark.parametrize(
    ("prune", "rows"),
    [(prune, rows) for _, prune, rows in _RETENTION_JOB_SPECS],
    ids=[name for name, _, _ in _RETENTION_JOB_SPECS],
)


def _store(storage, stamps):
    """Store one trace and one sample per timestamp on a new target; return its id."""
    tid = storage.create_target("Test", "1.1.1.1")
    for ts in stamps:
        storage.save_trace(tid, ts, "scheduled", [], "fp", True)
    storage.save_samples([
        {"target_id": tid, "timestamp": ts, "latency_ms": 10.0, "timeout": False, "probe_method": "tcp"}
        for ts in stamps
    ])
    return tid


def _kept(storage, rows, tid):
    return sorted(r["timestamp"] for r in rows(storage, tid))


class TestTargetCRUD:
    def test_create_target(self, storage):
        tid = storage.create_target("Cloudflare", "1.1.1.1")
        assert tid == 1
        targets = storage.get_targets()
        assert len(targets) == 1
        assert targets[0]["label"] == "Cloudflare"
        assert targets[0]["host"] == "1.1.1.1"
        assert targets[0]["enabled"] == 1
        assert targets[0]["poll_interval_ms"] == 5000

    def test_create_target_custom_settings(self, storage):
        tid = storage.create_target(
            "Google", "8.8.8.8",
            poll_interval_ms=2500, probe_method="tcp", tcp_port=80,
        )
        target = storage.get_target(tid)
        assert target["poll_interval_ms"] == 2500
        assert target["probe_method"] == "tcp"
        assert target["tcp_port"] == 80

    def test_update_target(self, storage):
        tid = storage.create_target("Test", "1.1.1.1")
        storage.update_target(tid, label="Updated", enabled=False)
        target = storage.get_target(tid)
        assert target["label"] == "Updated"
        assert target["enabled"] == 0

    def test_delete_target_cascades_samples(self, storage):
        tid = storage.create_target("Test", "1.1.1.1")
        storage.save_samples([
            {"target_id": tid, "timestamp": time.time(), "latency_ms": 10.0, "timeout": False, "probe_method": "tcp"},
        ])
        storage.delete_target(tid)
        assert storage.get_target(tid) is None
        assert storage.get_samples(tid) == []

    def test_purge_demo_targets_preserves_user_targets_and_samples(self, storage):
        user_id = storage.create_target("User", "192.0.2.1")
        demo_id = storage.create_target("Demo", "198.51.100.1", is_demo=True)
        storage.save_samples([
            {"target_id": user_id, "timestamp": time.time(), "latency_ms": 8.0,
             "timeout": False, "probe_method": "tcp"},
            {"target_id": demo_id, "timestamp": time.time(), "latency_ms": 18.0,
             "timeout": False, "probe_method": "tcp"},
        ])

        assert storage.purge_demo_targets() == 1

        assert storage.get_target(user_id)["is_demo"] == 0
        assert len(storage.get_samples(user_id)) == 1
        assert storage.get_target(demo_id) is None
        assert storage.get_samples(demo_id) == []

    def test_existing_target_table_gets_non_demo_provenance_column(self, tmp_path):
        db_path = tmp_path / "legacy_cm.db"
        with sqlite3.connect(db_path) as conn:
            conn.execute("""
                CREATE TABLE connection_targets (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    label TEXT NOT NULL,
                    host TEXT NOT NULL,
                    enabled BOOLEAN NOT NULL DEFAULT 1,
                    poll_interval_ms INTEGER NOT NULL DEFAULT 5000,
                    probe_method TEXT NOT NULL DEFAULT 'auto',
                    tcp_port INTEGER NOT NULL DEFAULT 443,
                    created_at REAL NOT NULL
                )
            """)
            conn.execute(
                "INSERT INTO connection_targets (label, host, created_at) "
                "VALUES ('Existing', '203.0.113.1', ?)",
                (time.time(),),
            )

        migrated = ConnectionMonitorStorage(str(db_path))

        assert migrated.get_targets()[0]["is_demo"] == 0
        assert migrated.purge_demo_targets() == 0
        assert len(migrated.get_targets()) == 1

    def test_get_nonexistent_target(self, storage):
        assert storage.get_target(999) is None


class TestSamples:
    def test_save_and_get_samples(self, storage):
        tid = storage.create_target("Test", "1.1.1.1")
        now = time.time()
        samples = [
            {"target_id": tid, "timestamp": now - 2, "latency_ms": 10.0, "timeout": False, "probe_method": "tcp"},
            {"target_id": tid, "timestamp": now - 1, "latency_ms": 15.0, "timeout": False, "probe_method": "tcp"},
            {"target_id": tid, "timestamp": now, "latency_ms": None, "timeout": True, "probe_method": "tcp"},
        ]
        storage.save_samples(samples)
        result = storage.get_samples(tid)
        assert len(result) == 3

    def test_get_samples_with_time_range(self, storage):
        tid = storage.create_target("Test", "1.1.1.1")
        now = time.time()
        samples = [
            {"target_id": tid, "timestamp": now - 100, "latency_ms": 10.0, "timeout": False, "probe_method": "tcp"},
            {"target_id": tid, "timestamp": now - 50, "latency_ms": 15.0, "timeout": False, "probe_method": "tcp"},
            {"target_id": tid, "timestamp": now, "latency_ms": 20.0, "timeout": False, "probe_method": "tcp"},
        ]
        storage.save_samples(samples)
        result = storage.get_samples(tid, start=now - 60, end=now - 10)
        assert len(result) == 1
        assert result[0]["latency_ms"] == 15.0

    def test_get_samples_with_limit(self, storage):
        tid = storage.create_target("Test", "1.1.1.1")
        now = time.time()
        samples = [
            {"target_id": tid, "timestamp": now - i, "latency_ms": float(i), "timeout": False, "probe_method": "tcp"}
            for i in range(20)
        ]
        storage.save_samples(samples)
        result = storage.get_samples(tid, limit=5)
        assert len(result) == 5

    def test_get_samples_no_limit(self, storage):
        """limit=0 should return all samples (no LIMIT clause)."""
        tid = storage.create_target("Test", "1.1.1.1")
        now = time.time()
        samples = [
            {"target_id": tid, "timestamp": now - i, "latency_ms": float(i), "timeout": False, "probe_method": "tcp"}
            for i in range(20)
        ]
        storage.save_samples(samples)
        result = storage.get_samples(tid, limit=0)
        assert len(result) == 20

class TestPinnedDays:
    def test_pin_day(self, storage):
        storage.pin_day("2026-03-10")
        days = storage.get_pinned_days()
        assert len(days) == 1
        assert days[0]["date"] == "2026-03-10"
        assert days[0]["label"] is None

    def test_pin_day_with_label(self, storage):
        storage.pin_day("2026-03-10", label="Outage investigation")
        days = storage.get_pinned_days()
        assert days[0]["label"] == "Outage investigation"

    def test_pin_day_idempotent(self, storage):
        storage.pin_day("2026-03-10")
        storage.pin_day("2026-03-10")
        days = storage.get_pinned_days()
        assert len(days) == 1

    def test_unpin_day(self, storage):
        storage.pin_day("2026-03-10")
        assert storage.unpin_day("2026-03-10") is True
        assert storage.get_pinned_days() == []

    def test_unpin_nonexistent(self, storage):
        assert storage.unpin_day("2026-01-01") is False

    @pytest.mark.parametrize(
        ("zone", "day", "prune", "rows"),
        [
            *(
                pytest.param(zone, day, _RETENTION_JOB_SPECS[0][1], _RETENTION_JOB_SPECS[0][2], id=f"cleanup-{zone}-{day}")
                for zone, day in [
                    ("UTC", "2026-07-10"),
                    ("UTC", "1969-12-31"),  # stored before pin dates were limited to 1970 onwards
                    ("Europe/Berlin", "2026-07-10"),
                    ("Europe/Berlin", "2026-03-29"),  # DST starts
                    ("Europe/Berlin", "2026-10-25"),  # DST ends
                    ("Asia/Tokyo", "2026-07-10"),
                    ("America/New_York", "2026-07-10"),
                    ("America/New_York", "2026-03-08"),  # DST starts
                    ("America/New_York", "2026-11-01"),  # DST ends
                    ("Pacific/Honolulu", "2026-07-10"),
                ]
            ),
            # All retention jobs share _not_pinned(conn, tz_name); retain DST-boundary wiring checks for aggregate and traces.
            pytest.param("Europe/Berlin", "2026-03-29", _RETENTION_JOB_SPECS[1][1], _RETENTION_JOB_SPECS[1][2], id="aggregate-Europe/Berlin-2026-03-29"),
            pytest.param("Europe/Berlin", "2026-03-29", _RETENTION_JOB_SPECS[2][1], _RETENTION_JOB_SPECS[2][2], id="traces-Europe/Berlin-2026-03-29"),
        ],
    )
    def test_retention_keeps_exactly_the_pinned_local_day(self, storage, foreign_system_tz, zone, day, prune, rows):
        """Rows are kept for the pinned day in the configured zone, not the UTC or system day."""
        midnight = datetime.fromisoformat(day).replace(tzinfo=ZoneInfo(zone))
        # Local wall clock: 23:30 the day before; 00:30, 23:30 and 23:59:59.9997 on the pinned day; 00:30 the day after
        offsets = (timedelta(minutes=-30), timedelta(minutes=30), timedelta(hours=23.5),
                   timedelta(days=1, microseconds=-300), timedelta(hours=24.5))
        stamps = [(midnight + offset).timestamp() for offset in offsets]
        storage.pin_day(day)
        tid = _store(storage, stamps)

        prune(storage, tid, zone)

        assert _kept(storage, rows, tid) == stamps[1:4]

    @_RETENTION_JOBS
    def test_retention_honours_a_pin_committed_just_before_its_write(self, storage, monkeypatch, prune, rows):
        ts = datetime(2026, 7, 10, 12, tzinfo=timezone.utc).timestamp()
        tid = _store(storage, [ts])
        write = storage._write

        def pin_then_write():
            monkeypatch.setattr(storage, "_write", write)
            storage.pin_day("2026-07-10")
            return write()

        monkeypatch.setattr(storage, "_write", pin_then_write)
        prune(storage, tid, "UTC")

        assert _kept(storage, rows, tid) == [ts]

    @pytest.mark.parametrize(("extra_pins", "warnings"), [
        (["0001-01-01", "not-a-date", b"2026-07-11"], 3),
        ([str(date(2020, 1, 1) + timedelta(days=i)) for i in range(1500)], 0),
    ], ids=["unconvertible", "1500-pins"])
    @_RETENTION_JOBS
    def test_retention_copes_with_unconvertible_and_many_pins(self, storage, caplog, prune, rows, extra_pins, warnings):
        """A stored pin that cannot be converted is skipped and logged; many pins still fit in one query."""
        with storage._write() as conn:
            conn.executemany(
                "INSERT INTO connection_monitor_pinned_days (date, created_at) VALUES (?, 0)",
                [(d,) for d in ["2026-07-10", *extra_pins]],
            )
        pinned, unpinned = (datetime(2026, 7, d, 12, tzinfo=timezone.utc).timestamp() for d in (10, 11))
        tid = _store(storage, [pinned, unpinned])

        prune(storage, tid, "Europe/Berlin")

        assert _kept(storage, rows, tid) == [pinned]
        assert len([r for r in caplog.records if "cannot be converted" in r.getMessage()]) == warnings

    def test_cleanup_deletes_unpinned(self, storage):
        """After unpinning, cleanup should delete old samples."""
        tid = storage.create_target("Test", "1.1.1.1")
        now = time.time()
        old_ts = now - (10 * 86400)
        old_date = datetime.fromtimestamp(old_ts).strftime("%Y-%m-%d")
        storage.pin_day(old_date)
        storage.save_samples([
            {"target_id": tid, "timestamp": old_ts, "latency_ms": 10.0, "timeout": False, "probe_method": "tcp"},
        ])
        # Unpin and cleanup
        storage.unpin_day(old_date)
        deleted = storage.cleanup(retention_days=7, tz_name="UTC")
        assert deleted == 1
        assert len(storage.get_samples(tid)) == 0

    def test_aggregation_skips_pinned_days(self, storage):
        """Raw samples for pinned days should survive aggregation."""
        tid = storage.create_target("Test", "1.1.1.1")
        base = 1700000000.0
        storage.pin_day("2023-11-14")
        storage.save_samples([
            {"target_id": tid, "timestamp": base + 5, "latency_ms": 10.0, "timeout": False, "probe_method": "tcp"},
            {"target_id": tid, "timestamp": base + 10, "latency_ms": 20.0, "timeout": False, "probe_method": "tcp"},
        ])
        storage.aggregate_raw_to_buckets(tid, cutoff=base + 100, tz_name="UTC", bucket_seconds=60)
        # Raw samples should still exist (pinned)
        raw = storage.get_samples(tid)
        assert len(raw) == 2
        # Aggregated bucket should still be created
        agg = storage.get_aggregated_samples(tid, bucket_seconds=60)
        assert len(agg) == 1


class TestRetention:
    def test_cleanup_old_samples(self, storage):
        tid = storage.create_target("Test", "1.1.1.1")
        now = time.time()
        old_ts = now - (8 * 86400)  # 8 days ago
        new_ts = now - 60  # 1 minute ago
        storage.save_samples([
            {"target_id": tid, "timestamp": old_ts, "latency_ms": 10.0, "timeout": False, "probe_method": "tcp"},
            {"target_id": tid, "timestamp": new_ts, "latency_ms": 20.0, "timeout": False, "probe_method": "tcp"},
        ])
        deleted = storage.cleanup(retention_days=7, tz_name="UTC")
        assert deleted == 1
        result = storage.get_samples(tid)
        assert len(result) == 1
        assert result[0]["latency_ms"] == 20.0

    def test_cleanup_zero_keeps_all(self, storage):
        tid = storage.create_target("Test", "1.1.1.1")
        old_ts = time.time() - (365 * 86400)
        storage.save_samples([
            {"target_id": tid, "timestamp": old_ts, "latency_ms": 10.0, "timeout": False, "probe_method": "tcp"},
        ])
        deleted = storage.cleanup(retention_days=0, tz_name="UTC")
        assert deleted == 0
        assert len(storage.get_samples(tid)) == 1

    def test_cleanup_deletes_old_aggregated_data(self, storage):
        """cleanup() should also delete old aggregated samples."""
        tid = storage.create_target("Test", "1.1.1.1")
        now = time.time()
        old_ts = now - 200 * 86400  # 200 days ago

        # Insert an aggregated bucket
        with storage._write() as conn:
            conn.execute(
                """INSERT INTO connection_samples_aggregated
                   (target_id, bucket_start, bucket_seconds,
                    avg_latency_ms, min_latency_ms, max_latency_ms,
                    p95_latency_ms, packet_loss_pct, sample_count)
                   VALUES (?, ?, 3600, 10.0, 5.0, 20.0, 18.0, 0.0, 100)""",
                (tid, old_ts),
            )

        deleted = storage.cleanup(retention_days=180, tz_name="UTC")
        assert deleted == 1  # exactly one aggregated row

        agg = storage.get_aggregated_samples(tid, bucket_seconds=3600)
        assert len(agg) == 0


class TestSummary:
    def test_summary_returns_stats(self, storage):
        tid = storage.create_target("Test", "1.1.1.1")
        now = time.time()
        storage.save_samples([
            {"target_id": tid, "timestamp": now - 30, "latency_ms": 10.0, "timeout": False, "probe_method": "tcp"},
            {"target_id": tid, "timestamp": now - 20, "latency_ms": 20.0, "timeout": False, "probe_method": "tcp"},
            {"target_id": tid, "timestamp": now - 10, "latency_ms": None, "timeout": True, "probe_method": "tcp"},
        ])
        assert storage.get_latest_sample_time(tid) == now - 10
        earlier = storage.get_summary(tid, window_seconds=15, end=now - 15)
        assert earlier == storage.get_range_stats(tid, start=now - 30, end=now - 15)
        assert earlier["sample_count"] == 2
        assert earlier["avg_latency_ms"] == 15.0
        summary = storage.get_summary(tid, window_seconds=60)
        assert summary["sample_count"] == 3
        assert summary["avg_latency_ms"] == 15.0
        assert abs(summary["packet_loss_pct"] - 33.33) < 1
        assert summary["min_latency_ms"] == 10.0
        assert summary["max_latency_ms"] == 20.0

    def test_range_stats_returns_exact_metrics(self, storage, range_samples):
        tid, now = range_samples
        stats = storage.get_range_stats(tid, start=now - 60, end=now)
        assert stats["sample_count"] == 4
        assert stats["latency_count"] == 3
        assert stats["avg_latency_ms"] == 20.0
        assert stats["min_latency_ms"] == 10.0
        assert stats["max_latency_ms"] == 30.0
        assert stats["p95_latency_ms"] == 30.0
        assert abs(stats["packet_loss_pct"] - 25.0) < 0.01


    def test_window_summaries_combine_raw_samples_with_older_buckets(self, storage, range_samples):
        tid, now = range_samples
        hour = (now - 10 * 86400) // 3600 * 3600
        storage.save_samples([
            # A pinned day keeps its raw samples next to its bucket; they must not count twice.
            {"target_id": tid, "timestamp": hour + 60, "latency_ms": 500.0, "timeout": False, "probe_method": "tcp"},
            # A sample that was never aggregated, for example while the module was off, still counts.
            {"target_id": tid, "timestamp": now - 12 * 86400, "latency_ms": 30.0, "timeout": False, "probe_method": "tcp"},
        ])
        with storage._write() as conn:
            storage._insert_buckets(conn, [(tid, hour, 3600, 40.0, 40.0, 40.0, 40.0, 10.0, 100)])
        storage.create_target("Idle", "9.9.9.9")

        summaries = storage.get_window_summaries(now - 20 * 86400, now)

        assert summaries == [{"label": "Test", "host": "1.1.1.1", "sample_count": 105,
                              "packet_loss_pct": round(100 * 11 / 105, 2), "avg_latency_ms": round(3690 / 94, 1)}]
        # A window ending where the bucket starts leaves it out; one starting inside it counts the raw sample instead.
        assert storage.get_window_summaries(now - 20 * 86400, hour)[0]["sample_count"] == 1
        assert storage.get_window_summaries(hour + 30, hour + 90)[0]["avg_latency_ms"] == 500.0


class TestOutages:
    def test_derive_outages(self, storage):
        tid = storage.create_target("Test", "1.1.1.1")
        now = time.time()
        # 5 consecutive timeouts = 1 outage
        samples = [
            {"target_id": tid, "timestamp": now - 50, "latency_ms": 10.0, "timeout": False, "probe_method": "tcp"},
        ]
        for i in range(5):
            samples.append({
                "target_id": tid, "timestamp": now - 40 + (i * 5),
                "latency_ms": None, "timeout": True, "probe_method": "tcp",
            })
        samples.append(
            {"target_id": tid, "timestamp": now, "latency_ms": 10.0, "timeout": False, "probe_method": "tcp"},
        )
        storage.save_samples(samples)
        outages = storage.get_outages(tid, threshold=5)
        assert len(outages) == 1
        assert outages[0]["timeout_count"] == 5

    def test_no_outage_below_threshold(self, storage):
        tid = storage.create_target("Test", "1.1.1.1")
        now = time.time()
        samples = [
            {"target_id": tid, "timestamp": now - 20, "latency_ms": 10.0, "timeout": False, "probe_method": "tcp"},
            {"target_id": tid, "timestamp": now - 15, "latency_ms": None, "timeout": True, "probe_method": "tcp"},
            {"target_id": tid, "timestamp": now - 10, "latency_ms": None, "timeout": True, "probe_method": "tcp"},
            {"target_id": tid, "timestamp": now - 5, "latency_ms": 10.0, "timeout": False, "probe_method": "tcp"},
        ]
        storage.save_samples(samples)
        outages = storage.get_outages(tid, threshold=5)
        assert len(outages) == 0


class TestAggregation:
    def test_aggregated_table_exists(self, storage):
        """The aggregated table should be created on init."""
        with storage._write() as conn:
            row = conn.execute(
                "SELECT name FROM sqlite_master WHERE type='table' AND name='connection_samples_aggregated'"
            ).fetchone()
            assert row is not None

    def test_aggregate_raw_to_60s(self, storage):
        """Raw samples older than cutoff should be aggregated into 60s buckets."""
        tid = storage.create_target("Test", "1.1.1.1")
        base = 1700000000.0
        samples = [
            {"target_id": tid, "timestamp": base + 5, "latency_ms": 10.0, "timeout": False, "probe_method": "tcp"},
            {"target_id": tid, "timestamp": base + 10, "latency_ms": 20.0, "timeout": False, "probe_method": "tcp"},
            {"target_id": tid, "timestamp": base + 15, "latency_ms": 30.0, "timeout": False, "probe_method": "tcp"},
            {"target_id": tid, "timestamp": base + 20, "latency_ms": None, "timeout": True, "probe_method": "tcp"},
        ]
        storage.save_samples(samples)
        storage.aggregate_raw_to_buckets(tid, cutoff=base + 100, tz_name="UTC", bucket_seconds=60)
        raw = storage.get_samples(tid)
        assert len(raw) == 0
        agg = storage.get_aggregated_samples(tid, bucket_seconds=60)
        assert len(agg) == 1
        bucket = agg[0]
        assert bucket["sample_count"] == 4
        assert abs(bucket["avg_latency_ms"] - 20.0) < 0.01
        assert bucket["min_latency_ms"] == 10.0
        assert bucket["max_latency_ms"] == 30.0
        assert abs(bucket["packet_loss_pct"] - 25.0) < 0.01
        assert bucket["p95_latency_ms"] is not None

    def test_p95_is_the_same_nearest_rank_everywhere(self, storage):
        """With 20 latencies the nearest-rank p95 is the 19th value, not the maximum."""
        tid = storage.create_target("Test", "1.1.1.1")
        base = 1700000000.0
        storage.save_samples([
            {"target_id": tid, "timestamp": base + i, "latency_ms": float(i + 1), "timeout": False,
             "probe_method": "tcp"}
            for i in range(20)
        ])
        assert storage.get_range_stats(tid)["p95_latency_ms"] == 19.0
        compressed = _compress_samples(storage.get_samples(tid), base, base + 20, max_points=1)
        assert compressed[0]["p95_latency_ms"] == 19.0
        storage.aggregate_raw_to_buckets(tid, cutoff=base + 60, tz_name="UTC", bucket_seconds=60)
        assert storage.get_aggregated_samples(tid, bucket_seconds=60)[0]["p95_latency_ms"] == 19.0

    @pytest.mark.parametrize(("max_points", "expected_len"), [(5, 5), (50, 30)])
    def test_compress_samples_streams_iterables_identically(self, storage, max_points, expected_len):
        """Streaming an ordered iterator through _compress_samples matches list compression."""
        tid = storage.create_target("Test", "1.1.1.1")
        base = 1700000000.0
        storage.save_samples([
            {"target_id": tid, "timestamp": base + i * 10, "latency_ms": None if i % 7 == 0 else float(10 + i),
             "timeout": i % 7 == 0, "probe_method": "tcp"}
            for i in range(30)
        ])
        as_list = storage.get_samples(tid)
        as_stream = (
            {"timestamp": ts, "latency_ms": lat, "timeout": to}
            for ts, lat, to in storage.iter_samples(tid, start=base, end=base + 300)
        )
        expected = _compress_samples(as_list, base, base + 300, max_points=max_points)
        streamed = _compress_samples(as_stream, base, base + 300, max_points=max_points)
        assert len(streamed) == expected_len
        if expected_len < 30:
            assert streamed == expected
            assert streamed[-1]["timestamp"] + streamed[-1]["bucket_seconds"] >= base + 290
        else:
            assert [s["timestamp"] for s in streamed] == [s["timestamp"] for s in expected]

    @pytest.mark.parametrize("roll_up", [False, True])
    def test_a_cutoff_inside_a_bucket_never_splits_it(self, storage, roll_up):
        """Runs whose cutoff falls inside a bucket keep that bucket whole instead of overwriting it with a part."""
        tid = storage.create_target("Test", "1.1.1.1")
        base = 1700000100.0  # starts a minute and a five-minute bucket
        storage.save_samples([
            {"target_id": tid, "timestamp": base + i * 5, "latency_ms": 10.0 + i, "timeout": False, "probe_method": "tcp"}
            for i in range(60)  # five minutes, twelve samples per minute
        ])
        if roll_up:
            storage.aggregate_raw_to_buckets(tid, cutoff=base + 300, tz_name="UTC", bucket_seconds=60)
            cuts, step = (base + 150, base + 300), lambda c: storage.reaggregate_buckets(tid, cutoff=c, source_seconds=60, target_seconds=300)
            size, expected = 300, [(base, 60)]
        else:
            cuts, step = (base + 30, base + 90, base + 120), lambda c: storage.aggregate_raw_to_buckets(tid, cutoff=c, tz_name="UTC", bucket_seconds=60)
            size, expected = 60, [(base, 12), (base + 60, 12)]
        for cutoff in cuts:
            step(cutoff)
        agg = storage.get_aggregated_samples(tid, bucket_seconds=size)
        assert [(b["bucket_start"], b["sample_count"]) for b in agg] == expected

    def test_a_partial_rebuild_keeps_the_whole_bucket(self, storage):
        """Aggregating fewer samples into an existing bucket (pinned raw data) leaves the whole bucket in place."""
        tid = storage.create_target("Test", "1.1.1.1")
        base = 1700000100.0
        rows = [{"target_id": tid, "timestamp": base + i * 5, "latency_ms": 10.0, "timeout": False, "probe_method": "tcp"}
                for i in range(12)]
        storage.save_samples(rows)
        storage.aggregate_raw_to_buckets(tid, cutoff=base + 60, tz_name="UTC", bucket_seconds=60)
        storage.save_samples(rows[6:])
        storage.aggregate_raw_to_buckets(tid, cutoff=base + 60, tz_name="UTC", bucket_seconds=60)
        assert [b["sample_count"] for b in storage.get_aggregated_samples(tid, bucket_seconds=60)] == [12]

    def test_aggregate_all_timeout_bucket(self, storage):
        """A bucket with only timeouts should have null latencies and 100% loss."""
        tid = storage.create_target("Test", "1.1.1.1")
        base = 1700000000.0
        samples = [
            {"target_id": tid, "timestamp": base + 5, "latency_ms": None, "timeout": True, "probe_method": "tcp"},
            {"target_id": tid, "timestamp": base + 10, "latency_ms": None, "timeout": True, "probe_method": "tcp"},
        ]
        storage.save_samples(samples)
        storage.aggregate_raw_to_buckets(tid, cutoff=base + 100, tz_name="UTC", bucket_seconds=60)
        agg = storage.get_aggregated_samples(tid, bucket_seconds=60)
        assert len(agg) == 1
        bucket = agg[0]
        assert bucket["avg_latency_ms"] is None
        assert bucket["min_latency_ms"] is None
        assert bucket["max_latency_ms"] is None
        assert bucket["p95_latency_ms"] is None
        assert bucket["packet_loss_pct"] == 100.0
        assert bucket["sample_count"] == 2

    def test_aggregate_creates_multiple_buckets(self, storage):
        """Samples spanning multiple 60s windows should create separate buckets."""
        tid = storage.create_target("Test", "1.1.1.1")
        base = 1700000000.0
        samples = [
            {"target_id": tid, "timestamp": base + 5, "latency_ms": 10.0, "timeout": False, "probe_method": "tcp"},
            {"target_id": tid, "timestamp": base + 65, "latency_ms": 50.0, "timeout": False, "probe_method": "tcp"},
        ]
        storage.save_samples(samples)
        created = storage.aggregate_raw_to_buckets(tid, cutoff=base + 200, tz_name="UTC", bucket_seconds=60)
        assert created == 2
        agg = storage.get_aggregated_samples(tid, bucket_seconds=60)
        assert len(agg) == 2
        assert agg[0]["avg_latency_ms"] == 10.0
        assert agg[1]["avg_latency_ms"] == 50.0

    def test_aggregate_preserves_recent_samples(self, storage):
        """Samples newer than cutoff should not be aggregated."""
        tid = storage.create_target("Test", "1.1.1.1")
        base = 1700000000.0
        samples = [
            {"target_id": tid, "timestamp": base + 5, "latency_ms": 10.0, "timeout": False, "probe_method": "tcp"},
            {"target_id": tid, "timestamp": base + 100, "latency_ms": 20.0, "timeout": False, "probe_method": "tcp"},
        ]
        storage.save_samples(samples)
        storage.aggregate_raw_to_buckets(tid, cutoff=base + 50, tz_name="UTC", bucket_seconds=60)
        raw = storage.get_samples(tid)
        assert len(raw) == 1
        assert raw[0]["latency_ms"] == 20.0
        agg = storage.get_aggregated_samples(tid, bucket_seconds=60)
        assert len(agg) == 1

    def test_aggregate_single_sample_bucket(self, storage):
        """A bucket with exactly one sample should produce correct aggregates."""
        tid = storage.create_target("Test", "1.1.1.1")
        base = 1700000000.0
        storage.save_samples([
            {"target_id": tid, "timestamp": base + 5, "latency_ms": 42.0, "timeout": False, "probe_method": "tcp"},
        ])
        storage.aggregate_raw_to_buckets(tid, cutoff=base + 100, tz_name="UTC", bucket_seconds=60)
        agg = storage.get_aggregated_samples(tid, bucket_seconds=60)
        assert len(agg) == 1
        bucket = agg[0]
        assert bucket["sample_count"] == 1
        assert bucket["avg_latency_ms"] == 42.0
        assert bucket["min_latency_ms"] == 42.0
        assert bucket["max_latency_ms"] == 42.0
        assert bucket["p95_latency_ms"] == 42.0
        assert bucket["packet_loss_pct"] == 0.0

    def test_aggregate_empty_range_is_noop(self, storage):
        """Aggregation with no old-enough samples should be a no-op."""
        tid = storage.create_target("Test", "1.1.1.1")
        base = 1700000000.0
        storage.save_samples([
            {"target_id": tid, "timestamp": base + 5, "latency_ms": 10.0, "timeout": False, "probe_method": "tcp"},
        ])
        created = storage.aggregate_raw_to_buckets(tid, cutoff=base, tz_name="UTC", bucket_seconds=60)
        assert created == 0
        assert len(storage.get_samples(tid)) == 1
        assert len(storage.get_aggregated_samples(tid, bucket_seconds=60)) == 0

    def test_get_aggregated_samples_empty(self, storage):
        """Querying aggregated samples with no data returns empty list."""
        tid = storage.create_target("Test", "1.1.1.1")
        assert storage.get_aggregated_samples(tid, bucket_seconds=60) == []

    def test_reaggregate_60s_to_300s(self, storage):
        """60s buckets older than cutoff should be re-aggregated into 300s buckets."""
        tid = storage.create_target("Test", "1.1.1.1")
        # Align base to a 300s boundary so all 5 x 60s buckets land in one window
        base = (1700000000 // 300) * 300  # 1699999800.0
        # Insert 5 x 60s buckets (covering one 300s window)
        for i in range(5):
            with storage._write() as conn:
                conn.execute(
                    """INSERT INTO connection_samples_aggregated
                       (target_id, bucket_start, bucket_seconds,
                        avg_latency_ms, min_latency_ms, max_latency_ms,
                        p95_latency_ms, packet_loss_pct, sample_count)
                       VALUES (?, ?, 60, ?, ?, ?, ?, ?, ?)""",
                    (tid, base + i * 60, (i + 1) * 10.0, (i + 1) * 5.0,
                     (i + 1) * 20.0, (i + 1) * 18.0, 0.0, 12),
                )

        storage.reaggregate_buckets(tid, cutoff=base + 400,
                                     source_seconds=60, target_seconds=300)

        # 60s buckets should be deleted
        agg_60 = storage.get_aggregated_samples(tid, bucket_seconds=60)
        assert len(agg_60) == 0

        # 300s bucket should exist
        agg_300 = storage.get_aggregated_samples(tid, bucket_seconds=300)
        assert len(agg_300) == 1
        bucket = agg_300[0]
        assert bucket["sample_count"] == 60  # 5 * 12
        assert bucket["min_latency_ms"] == 5.0   # min of all min values
        assert bucket["max_latency_ms"] == 100.0  # max of all max values
        assert bucket["p95_latency_ms"] == 90.0   # max of all p95 values

    def test_reaggregate_all_timeout_sources(self, storage):
        """Re-aggregation of all-timeout buckets should produce null latencies."""
        tid = storage.create_target("Test", "1.1.1.1")
        # Align base to a 300s boundary so all 3 x 60s buckets land in one window
        base = (1700000000 // 300) * 300  # 1699999800.0
        with storage._write() as conn:
            for i in range(3):
                conn.execute(
                    """INSERT INTO connection_samples_aggregated
                       (target_id, bucket_start, bucket_seconds,
                        avg_latency_ms, min_latency_ms, max_latency_ms,
                        p95_latency_ms, packet_loss_pct, sample_count)
                       VALUES (?, ?, 60, NULL, NULL, NULL, NULL, 100.0, 10)""",
                    (tid, base + i * 60),
                )

        storage.reaggregate_buckets(tid, cutoff=base + 300,
                                     source_seconds=60, target_seconds=300)
        agg = storage.get_aggregated_samples(tid, bucket_seconds=300)
        assert len(agg) == 1
        assert agg[0]["avg_latency_ms"] is None
        assert agg[0]["packet_loss_pct"] == 100.0
        assert agg[0]["sample_count"] == 30

    def test_aggregate_full_cascade(self, storage):
        """aggregate() should cascade: raw -> 60s -> 300s -> 3600s."""
        tid = storage.create_target("Test", "1.1.1.1")
        now = time.time()

        # Insert raw samples at different ages
        samples = []
        # 8 days ago (should become 60s buckets)
        for i in range(10):
            samples.append({
                "target_id": tid,
                "timestamp": now - 8 * 86400 + i * 5,
                "latency_ms": 10.0 + i,
                "timeout": False,
                "probe_method": "tcp",
            })
        # 35 days ago (should cascade to 300s)
        for i in range(10):
            samples.append({
                "target_id": tid,
                "timestamp": now - 35 * 86400 + i * 5,
                "latency_ms": 20.0 + i,
                "timeout": False,
                "probe_method": "tcp",
            })
        # 100 days ago (should cascade to 3600s)
        for i in range(10):
            samples.append({
                "target_id": tid,
                "timestamp": now - 100 * 86400 + i * 5,
                "latency_ms": 30.0 + i,
                "timeout": False,
                "probe_method": "tcp",
            })
        # Recent (should stay raw)
        samples.append({
            "target_id": tid,
            "timestamp": now - 60,
            "latency_ms": 5.0,
            "timeout": False,
            "probe_method": "tcp",
        })
        storage.save_samples(samples)

        storage.aggregate("UTC")

        # Recent raw sample preserved
        raw = storage.get_samples(tid)
        assert len(raw) == 1
        assert raw[0]["latency_ms"] == 5.0

        # 8-day-old data: should be in 60s buckets
        agg_60 = storage.get_aggregated_samples(
            tid, bucket_seconds=60,
            start=now - 9 * 86400, end=now - 7 * 86400,
        )
        assert len(agg_60) >= 1

        # 35-day-old data: should have cascaded through 60s to 300s
        agg_300 = storage.get_aggregated_samples(
            tid, bucket_seconds=300,
            start=now - 36 * 86400, end=now - 30 * 86400,
        )
        assert len(agg_300) >= 1

        # 100-day-old data: should have cascaded through 60s -> 300s -> 3600s
        agg_3600 = storage.get_aggregated_samples(
            tid, bucket_seconds=3600,
            start=now - 101 * 86400, end=now - 90 * 86400,
        )
        assert len(agg_3600) >= 1
