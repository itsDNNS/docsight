"""Tests for event detection, storage, and API endpoints."""

from contextlib import contextmanager
import csv
import io
import json
import sqlite3
from types import SimpleNamespace
import pytest
from datetime import datetime, timedelta, timezone

from app.storage import SnapshotStorage
from app.analyzer import analyze, apply_cumulative_error_baseline
from app.event_detector import EventDetector
from app.smart_capture.sub_filters import health_sub_filter
from app.config import ConfigManager
from app.runtime import current_runtime


# ── Fixtures ──

@pytest.fixture
def storage(tmp_path):
    db_path = str(tmp_path / "test.db")
    return SnapshotStorage(db_path, max_days=7)


@pytest.fixture
def events_client(tmp_path, storage, route_app):
    config_mgr = ConfigManager(str(tmp_path / "config"))
    config_mgr.save({"modem_password": "test", "modem_type": "fritzbox"})
    current_runtime().config_manager = config_mgr
    current_runtime().storage = storage
    with route_app.test_client() as client:
        yield client


@pytest.fixture
def detector():
    return EventDetector()


def _analyze_ofdm(mer):
    return analyze({
        "docsis": "3.1",
        "downstream": [{
            "channelID": 1,
            "frequency": "602 MHz",
            "powerLevel": "-8.2",
            "type": "OFDM",
            "modulation": "4096QAM",
            "mer": str(mer),
            "corrErrors": 0,
            "nonCorrErrors": 0,
        }],
        "upstream": [],
    })


def _make_analysis(health="good", ds_power_avg=2.5, us_power_avg=42.0,
                   ds_snr_min=35.0, ds_total=33, us_total=4,
                   ds_uncorrectable_errors=100, ds_channels=None, us_channels=None):
    if ds_channels is None:
        ds_channels = [{"channel_id": i, "power": 3.0, "modulation": "256QAM",
                        "snr": 35.0, "correctable_errors": 10,
                        "uncorrectable_errors": 5, "docsis_version": "3.0",
                        "health": "good", "health_detail": "", "frequency": "602 MHz"}
                       for i in range(1, ds_total + 1)]
    if us_channels is None:
        us_channels = [{"channel_id": i, "power": 42.0, "modulation": "64QAM",
                        "multiplex": "ATDMA", "docsis_version": "3.0",
                        "health": "good", "health_detail": "", "frequency": "37 MHz"}
                       for i in range(1, us_total + 1)]
    return {
        "summary": {
            "health": health,
            "health_issues": [],
            "ds_power_avg": ds_power_avg,
            "ds_power_min": ds_power_avg - 1,
            "ds_power_max": ds_power_avg + 1,
            "us_power_avg": us_power_avg,
            "us_power_min": us_power_avg - 1,
            "us_power_max": us_power_avg + 1,
            "ds_snr_min": ds_snr_min,
            "ds_snr_avg": ds_snr_min + 2,
            "ds_total": ds_total,
            "us_total": us_total,
            "ds_correctable_errors": 1000,
            "ds_uncorrectable_errors": ds_uncorrectable_errors,
        },
        "ds_channels": ds_channels,
        "us_channels": us_channels,
    }


_OFDM = {"type": "OFDM", "modulation": "OFDM", "frequency": ""}


def _row(channel_id, power, uncorrectable=0, **fields):
    """A driver channel row whose frequency follows from its ID unless given."""
    return {"channelID": channel_id, "frequency": f"{114 + 8 * channel_id} MHz", "powerLevel": power,
            "modulation": "256QAM", "mer": "38", "corrErrors": 0, "nonCorrErrors": uncorrectable, **fields}


def _poll(*downstream, us=()):
    return {"docsis": "3.1", "downstream": list(downstream), "upstream": list(us)}


# ── Storage Tests ──

class TestEventStorage:
    def test_save_and_get_events(self, storage):
        ts = datetime.now().strftime("%Y-%m-%dT%H:%M:%S")
        eid = storage.save_event(ts, "warning", "power_change", "Power shifted", {"delta": 3.5})
        assert eid is not None
        events = storage.get_events()
        assert len(events) == 1
        assert events[0]["severity"] == "warning"
        assert events[0]["event_type"] == "power_change"
        assert events[0]["details"]["delta"] == 3.5
        assert events[0]["acknowledged"] == 0

    def test_save_events_bulk(self, storage):
        ts = datetime.now().strftime("%Y-%m-%dT%H:%M:%S")
        events_list = [
            {"timestamp": ts, "severity": "info", "event_type": "channel_change",
             "message": "DS channels changed", "details": None},
            {"timestamp": ts, "severity": "critical", "event_type": "health_change",
             "message": "Health degraded", "details": {"prev": "good", "current": "poor"}},
        ]
        count = storage.save_events(events_list)
        assert count == 2
        assert len(storage.get_events()) == 2

    def test_get_events_with_filters(self, storage):
        ts = datetime.now().strftime("%Y-%m-%dT%H:%M:%S")
        storage.save_event(ts, "info", "channel_change", "Msg 1")
        storage.save_event(ts, "warning", "power_change", "Msg 2")
        storage.save_event(ts, "critical", "health_change", "Msg 3")

        assert len(storage.get_events(severity="warning")) == 1
        assert len(storage.get_events(event_type="health_change")) == 1
        assert len(storage.get_events(severity="info")) == 1

    def test_event_count_with_severity(self, storage):
        ts = datetime.now().strftime("%Y-%m-%dT%H:%M:%S")
        storage.save_event(ts, "info", "channel_change", "Msg")
        storage.save_event(ts, "warning", "power_change", "Msg")
        assert storage.get_event_count(severity="warning") == 1
        assert storage.get_event_count(severity="info") == 1
        assert storage.get_event_count(severity="critical") == 0

    def test_acknowledge_event(self, storage):
        ts = datetime.now().strftime("%Y-%m-%dT%H:%M:%S")
        eid = storage.save_event(ts, "warning", "power_change", "Msg")
        assert storage.acknowledge_event(eid)
        events = storage.get_events()
        assert events[0]["acknowledged"] == 1
        assert storage.get_event_count(acknowledged=0) == 0
        assert storage.get_event_count(acknowledged=1) == 1

    def test_event_count_by_severities_and_lower_time_bound(self, storage):
        storage.save_event("2026-10-03T11:59:59Z", "critical", "health_change", "Old")
        storage.save_event("2026-10-03T12:00:00Z", "warning", "power_change", "Edge")
        storage.save_event("2026-10-04T08:00:00Z", "info", "channel_change", "Info")
        storage.save_event("2026-10-04T09:00:00Z", "critical", "error_spike", "New")
        assert storage.get_event_count(severities=("warning", "critical")) == 3
        assert storage.get_event_count(severities=("warning", "critical"), since="2026-10-03T12:00:00Z") == 2
        assert storage.get_event_count(since="2026-10-04T00:00:00Z") == 2

    def test_set_events_acknowledged_only_counts_changed_events(self, storage):
        ts = datetime.now().strftime("%Y-%m-%dT%H:%M:%S")
        first = storage.save_event(ts, "warning", "power_change", "Msg 1")
        second = storage.save_event(ts, "warning", "power_change", "Msg 2")
        third = storage.save_event(ts, "warning", "power_change", "Msg 3")
        storage.acknowledge_event(first)
        assert storage.set_events_acknowledged([first, second, 9999], True) == 1
        assert storage.set_events_acknowledged([], True) == 0
        assert [e["id"] for e in storage.get_events(acknowledged=False)] == [third]
        assert storage.set_events_acknowledged([first, third], False) == 1
        assert [e["id"] for e in storage.get_events(acknowledged=True)] == [second]

    def test_acknowledge_all(self, storage):
        ts = datetime.now().strftime("%Y-%m-%dT%H:%M:%S")
        storage.save_event(ts, "info", "channel_change", "Msg 1")
        storage.save_event(ts, "warning", "power_change", "Msg 2")
        count = storage.acknowledge_all_events()
        assert count == 2
        assert storage.get_event_count(acknowledged=0) == 0

    def test_event_cleanup(self, tmp_path):
        db_path = str(tmp_path / "cleanup.db")
        s = SnapshotStorage(db_path, max_days=1)
        old_ts = (datetime.now() - timedelta(days=2)).strftime("%Y-%m-%dT%H:%M:%S")
        new_ts = datetime.now().strftime("%Y-%m-%dT%H:%M:%S")
        s.save_event(old_ts, "info", "channel_change", "Old event")
        s.save_event(new_ts, "info", "channel_change", "New event")
        s._cleanup()
        assert len(s.get_events()) == 1

    def test_get_events_limit(self, storage):
        for index in range(3):
            storage.save_event(
                f"2026-01-0{index + 1}T00:00:00Z",
                "info",
                "channel_change",
                f"Event {index}",
            )

        events = storage.get_events(limit=2)

        assert [event["message"] for event in events] == ["Event 2", "Event 1"]

    def test_get_latest_spike_timestamp(self, storage):
        """Returns timestamp of most recent error_spike event."""
        storage.save_event("2026-02-26T10:00:00Z", "warning", "power_change", "Power shifted")
        storage.save_event("2026-02-27T14:00:00Z", "warning", "error_spike", "Uncorr spike")
        storage.save_event("2026-02-27T16:00:00Z", "warning", "error_spike", "Uncorr spike 2")
        result = storage.get_latest_spike_timestamp()
        assert result == "2026-02-27T16:00:00Z"

    def test_get_latest_spike_ignores_other_types(self, storage):
        """Only considers error_spike events."""
        storage.save_event("2026-02-28T12:00:00Z", "warning", "power_change", "Power shifted")
        assert storage.get_latest_spike_timestamp() is None

    def test_get_latest_snapshot_returns_newest_analysis_for_error_baseline(self, storage):
        older = _make_analysis(ds_uncorrectable_errors=100)
        newer = _make_analysis(ds_uncorrectable_errors=200)
        storage.save_snapshot(older)
        storage.save_snapshot(newer)

        latest = storage.get_latest_snapshot()

        assert latest is not None
        assert latest["summary"]["ds_uncorrectable_errors"] == 200
        assert latest["summary"]["ds_correctable_errors"] == 1000

    def test_save_snapshot_returns_row_id(self, storage):
        snapshot_id = storage.save_snapshot(_make_analysis())

        assert isinstance(snapshot_id, int)
        with sqlite3.connect(storage.db_path) as conn:
            row = conn.execute("SELECT id FROM snapshots WHERE id = ?", (snapshot_id,)).fetchone()
        assert row == (snapshot_id,)

    def test_get_latest_snapshot_includes_snapshot_identity(self, storage):
        snapshot_id = storage.save_snapshot(_make_analysis(ds_uncorrectable_errors=321))

        latest = storage.get_latest_snapshot()

        assert latest is not None
        assert latest["snapshot_id"] == snapshot_id
        assert latest["timestamp"]


class TestEventExportApi:
    def test_events_export_csv_respects_filters_and_serializes_details(self, events_client, storage):
        storage.save_event(
            "2026-04-29T22:23:26Z",
            "warning",
            "power_change",
            "DS power changed",
            {"direction": "downstream", "prev": 1.0, "current": 4.5},
        )
        storage.save_event(
            "2026-04-29T22:24:26Z",
            "info",
            "device_reboot",
            "Modem rebooted",
            {"reason": "manual"},
        )
        storage.save_event(
            "2026-04-29T22:25:26Z",
            "warning",
            "monitoring_started",
            "Monitoring started",
        )

        resp = events_client.get("/api/events/export.csv?severity=warning&exclude_operational=true")

        assert resp.status_code == 200
        assert resp.content_type.startswith("text/csv")
        assert "attachment" in resp.headers["Content-Disposition"]
        assert "docsight-events" in resp.headers["Content-Disposition"]
        assert "X-DOCSight-Export-Limit" not in resp.headers
        assert "X-DOCSight-Export-Truncated" not in resp.headers
        rows = list(csv.DictReader(io.StringIO(resp.get_data(as_text=True))))
        assert [row["message"] for row in rows] == ["DS power changed"]
        assert rows[0]["timestamp"] == "2026-04-29T22:23:26Z"
        assert rows[0]["severity"] == "warning"
        assert rows[0]["event_type"] == "power_change"
        assert rows[0]["acknowledged"] == "false"
        assert json.loads(rows[0]["details"])["current"] == 4.5

    @pytest.mark.parametrize("with_storage", [True, False])
    def test_events_export_csv_empty_returns_header_only(self, events_client, with_storage):
        if not with_storage:
            current_runtime().storage = None
        resp = events_client.get("/api/events/export.csv")
        assert resp.status_code == 200
        assert resp.get_data(as_text=True).splitlines() == [
            "timestamp,severity,event_type,message,acknowledged,details"
        ]

    def test_events_export_csv_storage_error_returns_503(self, events_client):
        _drop_events_table(current_runtime())
        resp = events_client.get("/api/events/export.csv")
        assert (resp.status_code, resp.get_json(), resp.content_type) == (
            503,
            {"error": "Reading stored data failed. See the DOCSight log for details."},
            "application/json",
        )

    @pytest.mark.parametrize("prefix", ["=", "+", "-", "@", "\t", "\r"])
    def test_events_export_csv_neutralizes_spreadsheet_formulas(self, events_client, storage, prefix):
        storage.save_event("2026-04-29T22:23:26Z", "warning", "power_change", f"{prefix}payload")

        resp = events_client.get("/api/events/export.csv")

        assert resp.status_code == 200
        rows = list(csv.DictReader(io.StringIO(resp.get_data(as_text=True))))
        assert rows[0]["message"].startswith(f"'{prefix}")

    def test_events_export_csv_rejects_invalid_acknowledged_filter(self, events_client):
        resp = events_client.get("/api/events/export.csv?acknowledged=maybe")

        assert resp.status_code == 400
        assert resp.get_json() == {"error": "Invalid acknowledged filter"}

    def test_events_list_rejects_invalid_acknowledged_filter(self, events_client):
        resp = events_client.get("/api/events?acknowledged=2")

        assert resp.status_code == 400
        assert resp.get_json() == {"error": "Invalid acknowledged filter"}

    @pytest.mark.parametrize("mutation", ["acknowledge", "insert"])
    def test_events_export_csv_streams_consistent_snapshot_past_10000(
        self, events_client, storage, monkeypatch, mutation
    ):
        total = 10037
        same_ts = "2026-04-01T00:00:00Z"
        # Insert unsorted timestamps (newest first, oldest last) around 10035 equal-timestamp rows.
        newest_id = storage.save_event("2026-04-01T00:00:01Z", "info", "channel_change", str(total - 1))
        storage.save_events([
            {"timestamp": same_ts, "severity": "info", "event_type": "channel_change", "message": str(i)}
            for i in range(1, total - 1)
        ])
        storage.save_event("2026-03-31T23:59:59Z", "info", "channel_change", "0")
        acked_id = storage.save_event(same_ts, "info", "channel_change", "already-acked")
        storage.acknowledge_event(acked_id)
        storage.save_event(same_ts, "warning", "power_change", "wrong-severity")
        storage.save_event(same_ts, "info", "monitoring_started", "operational")

        queries, fetches = [], []
        orig_read = storage._read

        @contextmanager
        def spy_read():
            with orig_read() as conn:
                def execute(sql, params=()):
                    queries.append(sql)
                    cur = conn.execute(sql, params)
                    return SimpleNamespace(fetchmany=lambda size=1: fetches.append(size) or cur.fetchmany(size))

                yield SimpleNamespace(execute=execute)

        monkeypatch.setattr(storage, "_read", spy_read)

        query = "/api/events/export.csv?severity=info&acknowledged=0&exclude_operational=true"
        with events_client.get(query, buffered=False) as resp:
            assert resp.status_code == 200
            lines = (line for chunk in resp.iter_encoded() for line in chunk.decode("utf-8").splitlines(keepends=True))
            reader = csv.DictReader(lines)
            assert next(reader)["message"] == str(total - 1)
            assert len(queries) == 1
            assert "LIMIT" not in queries[0].upper() and "OFFSET" not in queries[0].upper()
            assert len(fetches) == 1 and 0 < fetches[0] <= 1000

            if mutation == "acknowledge":
                assert storage.acknowledge_event(newest_id) is True
            else:
                storage.save_event(same_ts, "info", "channel_change", "new-same-ts")
                storage.save_event("2026-04-02T00:00:00Z", "info", "channel_change", "new-later-ts")

            for expected in range(total - 2, -1, -1):
                assert next(reader)["message"] == str(expected)
            assert next(reader, None) is None

        assert len(queries) == 1
        assert len(fetches) > 1 and all(0 < size <= 1000 for size in fetches)

    @pytest.mark.parametrize("method", ["GET", "HEAD"])
    def test_events_export_csv_releases_read_on_abort(self, events_client, storage, monkeypatch, method):
        storage.save_events([
            {"timestamp": "2026-04-01T00:00:00Z", "severity": "info", "event_type": "t", "message": str(i)}
            for i in range(1001)
        ])
        orig_read = storage._read
        active = 0

        @contextmanager
        def track_read():
            nonlocal active
            active += 1
            try:
                with orig_read() as conn:
                    yield conn
            finally:
                active -= 1

        monkeypatch.setattr(storage, "_read", track_read)
        with events_client.open("/api/events/export.csv", method=method, buffered=False) as resp:
            assert resp.status_code == 200
            if method == "GET":
                next(resp.iter_encoded())
                assert active == 1
        assert active == 0


# ── EventDetector Tests ──

class TestEventDetector:
    def test_first_poll_monitoring_started(self, detector):
        analysis = _make_analysis()
        events = detector.check(analysis)
        assert len(events) == 1
        assert events[0]["event_type"] == "monitoring_started"
        assert events[0]["severity"] == "info"
        assert "Health:" in events[0]["message"]

    def test_no_change_no_events(self, detector):
        analysis = _make_analysis()
        detector.check(analysis)
        events = detector.check(analysis)
        assert events == []

    def test_health_change_detected(self, detector):
        detector.check(_make_analysis(health="good"))
        events = detector.check(_make_analysis(health="critical"))
        assert len(events) == 1
        assert events[0]["event_type"] == "health_change"
        assert events[0]["severity"] == "critical"
        assert "good" in events[0]["message"]
        assert "critical" in events[0]["message"]

    @pytest.mark.parametrize("hysteresis", [0, 2])
    @pytest.mark.parametrize(("missing_before", "missing_after", "recovered"), [(0, 0, True), (1, 0, True), (0, 1, False)])
    def test_health_recovery_needs_the_readings_that_rated_the_previous_state(
        self, hysteresis, missing_before, missing_after, recovered,
    ):
        def analysis(health, missing):
            result = _make_analysis(health=health, ds_total=2)
            for channel in result["ds_channels"][:missing]:
                channel.update(power=None, snr=None)
            return result

        detector = EventDetector(hysteresis=hysteresis)
        detector.check(analysis("critical", missing_before))
        events = [event for _ in range(max(hysteresis, 1)) for event in detector.check(analysis("good", missing_after))]
        expected = [("Health recovered from critical to good", "info")] if recovered else []
        assert [(event["message"], event["severity"]) for event in events if event["event_type"] == "health_change"] == expected

    @pytest.mark.parametrize("hysteresis", [0, 2])
    def test_restart_detection_compares_stored_text_counters_with_new_integers(self, hysteresis):
        def analysis(counter, total):
            result = _make_analysis(ds_uncorrectable_errors=total)
            for channel in result["ds_channels"]:
                channel.update(correctable_errors=counter, uncorrectable_errors=counter)
            return result

        detector = EventDetector(hysteresis=hysteresis)
        detector.check(analysis("100", 3300))
        events = detector.check(analysis(0, 0))
        assert "modem_restart_detected" in [event["event_type"] for event in events]

    def test_health_marginal_warning(self, detector):
        detector.check(_make_analysis(health="good"))
        events = detector.check(_make_analysis(health="marginal"))
        assert len(events) == 1
        assert events[0]["severity"] == "warning"

    def test_power_change_detected(self, detector):
        detector.check(_make_analysis(ds_power_avg=2.5))
        events = detector.check(_make_analysis(ds_power_avg=5.0))
        power_events = [e for e in events if e["event_type"] == "power_change"]
        assert len(power_events) == 1
        assert power_events[0]["severity"] == "warning"
        assert "DS" in power_events[0]["message"]

    def test_us_power_change_detected(self, detector):
        detector.check(_make_analysis(us_power_avg=42.0))
        events = detector.check(_make_analysis(us_power_avg=45.5))
        power_events = [e for e in events if e["event_type"] == "power_change"]
        assert len(power_events) == 1
        assert "US" in power_events[0]["message"]

    def test_power_no_event_small_shift(self, detector):
        detector.check(_make_analysis(ds_power_avg=2.5))
        events = detector.check(_make_analysis(ds_power_avg=3.0))
        power_events = [e for e in events if e["event_type"] == "power_change"]
        assert len(power_events) == 0

    def test_power_change_skips_missing_power_values(self, detector):
        detector.check(_make_analysis(ds_power_avg=2.5, us_power_avg=42.0))
        current = _make_analysis(ds_power_avg=2.5, us_power_avg=42.0)
        current["summary"]["ds_power_avg"] = None
        del current["summary"]["us_power_avg"]

        events = detector.check(current)

        assert [e for e in events if e["event_type"] == "power_change"] == []

    def test_snr_change_skips_missing_snr_values(self, detector):
        detector.check(_make_analysis(ds_snr_min=35.0))
        current = _make_analysis(ds_snr_min=35.0)
        current["summary"]["ds_snr_min"] = None

        events = detector.check(current)

        assert [e for e in events if e["event_type"] == "snr_change"] == []

    def test_poll_without_channels_emits_only_channel_changes(self, detector):
        normal = analyze({
            "channelDs": {"docsis30": [{"channelID": i, "powerLevel": "3.0", "modulation": "256QAM",
                                        "mse": "-38", "corrErrors": 0, "nonCorrErrors": 0} for i in range(1, 5)]},
            "channelUs": {"docsis30": [{"channelID": 1, "powerLevel": "44.0", "modulation": "64QAM"}]},
        })
        empty = analyze({"channelDs": {"docsis30": []}, "channelUs": {"docsis30": []}})

        detector.check(normal)
        events = detector.check(empty) + detector.check(normal)

        assert {e["event_type"] for e in events} == {"channel_change"}

    def test_event_details_include_snapshot_traceability(self, detector):
        detector.check(_make_analysis(health="good"), snapshot_id=41)

        events = detector.check(_make_analysis(health="critical"), snapshot_id=42)

        health_event = next(e for e in events if e["event_type"] == "health_change")
        assert health_event["details"]["snapshot_id"] == 42
        assert health_event["details"]["previous_snapshot_id"] == 41

    def test_seeded_detector_detects_degradation_after_restart(self, storage):
        previous = _make_analysis(health="good")
        previous_id = storage.save_snapshot(previous)
        latest = storage.get_latest_snapshot()
        detector = EventDetector()
        detector.seed(latest)

        events = detector.check(_make_analysis(health="critical"), snapshot_id=previous_id + 1)

        assert [e for e in events if e["event_type"] == "monitoring_started"] == []
        health_event = next(e for e in events if e["event_type"] == "health_change")
        assert health_event["details"]["prev"] == "good"
        assert health_event["details"]["current"] == "critical"
        assert health_event["details"]["previous_snapshot_id"] == previous_id

    def test_power_event_details_include_threshold_metadata(self, detector):
        detector.check(_make_analysis(ds_power_avg=2.5), snapshot_id=10)

        events = detector.check(_make_analysis(ds_power_avg=5.0), snapshot_id=11)

        power_event = next(e for e in events if e["event_type"] == "power_change")
        assert power_event["details"]["threshold_delta"] == 2.0
        assert power_event["details"]["snapshot_id"] == 11

    def test_snr_drop_warning(self, detector):
        detector.check(_make_analysis(ds_snr_min=35.0))
        events = detector.check(_make_analysis(ds_snr_min=31.0))
        snr_events = [e for e in events if e["event_type"] == "snr_change"]
        assert len(snr_events) == 1
        assert snr_events[0]["severity"] == "warning"
        assert snr_events[0]["details"]["threshold_value"] == 33.0

    def test_snr_drop_warning_includes_affected_channel_details(self, detector):
        prev_channels = [
            {"channel_id": 11, "frequency": "794 MHz", "power": 3.0, "modulation": "256QAM",
             "snr": 36.2, "correctable_errors": 10, "uncorrectable_errors": 5,
             "docsis_version": "3.0", "health": "good", "health_detail": ""},
            {"channel_id": 12, "frequency": "802 MHz", "power": 3.0, "modulation": "256QAM",
             "snr": 36.0, "correctable_errors": 10, "uncorrectable_errors": 5,
             "docsis_version": "3.0", "health": "good", "health_detail": ""},
        ]
        cur_channels = [
            {"channel_id": 11, "frequency": "794 MHz", "power": 3.0, "modulation": "256QAM",
             "snr": 31.0, "correctable_errors": 10, "uncorrectable_errors": 5,
             "docsis_version": "3.0", "health": "marginal", "health_detail": "snr warning"},
            {"channel_id": 12, "frequency": "802 MHz", "power": 3.0, "modulation": "256QAM",
             "snr": 35.8, "correctable_errors": 10, "uncorrectable_errors": 5,
             "docsis_version": "3.0", "health": "good", "health_detail": ""},
        ]

        detector.check(_make_analysis(ds_snr_min=36.0, ds_total=2, ds_channels=prev_channels))
        events = detector.check(_make_analysis(ds_snr_min=31.0, ds_total=2, ds_channels=cur_channels))

        snr_event = next(e for e in events if e["event_type"] == "snr_change")
        affected = snr_event["details"]["affected_channels"]
        assert affected == [{
            "channel": 11,
            "frequency": "794 MHz",
            "docsis_version": "3.0",
            "channel_type": "SC-QAM",
            "modulation": "256QAM",
            "prev": 36.2,
            "current": 31.0,
            "delta": -5.2,
            "threshold": "warning",
        }]

    def test_snr_drop_critical(self, detector):
        detector.check(_make_analysis(ds_snr_min=31.0))
        events = detector.check(_make_analysis(ds_snr_min=27.0))
        snr_events = [e for e in events if e["event_type"] == "snr_change"]
        assert len(snr_events) == 1
        assert snr_events[0]["severity"] == "critical"

    def test_snr_drop_ignores_channels_without_comparable_snr(self, detector):
        prev_channels = [
            {"channel_id": 1, "frequency": "602 MHz", "power": 3.0, "modulation": "256QAM",
             "snr": None, "correctable_errors": 10, "uncorrectable_errors": 5,
             "docsis_version": "3.0", "health": "good", "health_detail": ""},
            {"channel_id": 2, "frequency": "610 MHz", "power": 3.0, "modulation": "256QAM",
             "snr": 36.0, "correctable_errors": 10, "uncorrectable_errors": 5,
             "docsis_version": "3.0", "health": "good", "health_detail": ""},
        ]
        cur_channels = [
            {"channel_id": 1, "frequency": "602 MHz", "power": 3.0, "modulation": "256QAM",
             "snr": 31.0, "correctable_errors": 10, "uncorrectable_errors": 5,
             "docsis_version": "3.0", "health": "marginal", "health_detail": "snr warning"},
            {"channel_id": 3, "frequency": "618 MHz", "power": 3.0, "modulation": "256QAM",
             "snr": 30.5, "correctable_errors": 10, "uncorrectable_errors": 5,
             "docsis_version": "3.0", "health": "marginal", "health_detail": "snr warning"},
        ]

        detector.check(_make_analysis(ds_snr_min=36.0, ds_total=2, ds_channels=prev_channels))
        events = detector.check(_make_analysis(ds_snr_min=30.5, ds_total=2, ds_channels=cur_channels))

        snr_event = next(e for e in events if e["event_type"] == "snr_change")
        assert snr_event["details"]["affected_channels"] == []

    def test_snr_affected_channels_normalize_id_types(self, detector):
        """String and int channel IDs map to the same logical channel."""
        prev_channels = [
            {"channel_id": "11", "frequency": "794 MHz", "power": 3.0, "modulation": "256QAM",
             "snr": 36.2, "correctable_errors": 10, "uncorrectable_errors": 5,
             "docsis_version": "3.0", "health": "good", "health_detail": ""},
        ]
        cur_channels = [
            {"channel_id": 11, "frequency": "794 MHz", "power": 3.0, "modulation": "256QAM",
             "snr": 31.0, "correctable_errors": 10, "uncorrectable_errors": 5,
             "docsis_version": "3.0", "health": "marginal", "health_detail": "snr warning"},
        ]

        detector.check(_make_analysis(ds_snr_min=36.2, ds_total=1, ds_channels=prev_channels))
        events = detector.check(_make_analysis(ds_snr_min=31.0, ds_total=1, ds_channels=cur_channels))

        snr_event = next(e for e in events if e["event_type"] == "snr_change")
        affected = snr_event["details"]["affected_channels"]
        assert len(affected) == 1
        assert str(affected[0]["channel"]) == "11"
        assert affected[0]["prev"] == 36.2
        assert affected[0]["current"] == 31.0
        assert affected[0]["threshold"] == "warning"

    def test_normalize_channel_id_collapses_int_valued_floats(self):
        """Float-like IDs without a fractional part collapse to the int key."""
        from app.event_detector import _normalize_channel_id

        int_key = _normalize_channel_id(11)
        assert _normalize_channel_id("11") == int_key
        assert _normalize_channel_id("11.0") == int_key
        assert _normalize_channel_id(11.0) == int_key
        # Non-integer floats stay distinct from the int key
        assert _normalize_channel_id("11.5") != int_key
        assert _normalize_channel_id(11.5) != int_key

    def test_snr_affected_channels_skips_missing_or_empty_ids(self, detector):
        """Channels with missing/None/empty channel_id must not collapse together."""
        prev_channels = [
            {"channel_id": None, "frequency": "602 MHz", "power": 3.0, "modulation": "256QAM",
             "snr": 36.0, "correctable_errors": 10, "uncorrectable_errors": 5,
             "docsis_version": "3.0", "health": "good", "health_detail": ""},
            {"channel_id": "", "frequency": "610 MHz", "power": 3.0, "modulation": "256QAM",
             "snr": 36.0, "correctable_errors": 10, "uncorrectable_errors": 5,
             "docsis_version": "3.0", "health": "good", "health_detail": ""},
            {"channel_id": 5, "frequency": "618 MHz", "power": 3.0, "modulation": "256QAM",
             "snr": 36.0, "correctable_errors": 10, "uncorrectable_errors": 5,
             "docsis_version": "3.0", "health": "good", "health_detail": ""},
        ]
        cur_channels = [
            {"channel_id": None, "frequency": "602 MHz", "power": 3.0, "modulation": "256QAM",
             "snr": 28.0, "correctable_errors": 10, "uncorrectable_errors": 5,
             "docsis_version": "3.0", "health": "marginal", "health_detail": ""},
            {"channel_id": "", "frequency": "610 MHz", "power": 3.0, "modulation": "256QAM",
             "snr": 28.0, "correctable_errors": 10, "uncorrectable_errors": 5,
             "docsis_version": "3.0", "health": "marginal", "health_detail": ""},
            {"channel_id": 5, "frequency": "618 MHz", "power": 3.0, "modulation": "256QAM",
             "snr": 31.0, "correctable_errors": 10, "uncorrectable_errors": 5,
             "docsis_version": "3.0", "health": "marginal", "health_detail": ""},
        ]

        detector.check(_make_analysis(ds_snr_min=36.0, ds_total=3, ds_channels=prev_channels))
        events = detector.check(_make_analysis(ds_snr_min=31.0, ds_total=3, ds_channels=cur_channels))

        snr_event = next(e for e in events if e["event_type"] == "snr_change")
        affected = snr_event["details"]["affected_channels"]
        assert len(affected) == 1
        assert affected[0]["channel"] == 5

    def test_snr_affected_channels_sort_with_mixed_id_types(self, detector):
        """Sorting must not raise when channel IDs are a mix of int and str."""
        prev_channels = [
            {"channel_id": "10", "frequency": "794 MHz", "power": 3.0, "modulation": "256QAM",
             "snr": 36.0, "correctable_errors": 10, "uncorrectable_errors": 5,
             "docsis_version": "3.0", "health": "good", "health_detail": ""},
            {"channel_id": 2, "frequency": "610 MHz", "power": 3.0, "modulation": "256QAM",
             "snr": 36.0, "correctable_errors": 10, "uncorrectable_errors": 5,
             "docsis_version": "3.0", "health": "good", "health_detail": ""},
            {"channel_id": "abc", "frequency": "618 MHz", "power": 3.0, "modulation": "256QAM",
             "snr": 36.0, "correctable_errors": 10, "uncorrectable_errors": 5,
             "docsis_version": "3.0", "health": "good", "health_detail": ""},
        ]
        cur_channels = [
            {"channel_id": "10", "frequency": "794 MHz", "power": 3.0, "modulation": "256QAM",
             "snr": 30.0, "correctable_errors": 10, "uncorrectable_errors": 5,
             "docsis_version": "3.0", "health": "marginal", "health_detail": ""},
            {"channel_id": 2, "frequency": "610 MHz", "power": 3.0, "modulation": "256QAM",
             "snr": 30.0, "correctable_errors": 10, "uncorrectable_errors": 5,
             "docsis_version": "3.0", "health": "marginal", "health_detail": ""},
            {"channel_id": "abc", "frequency": "618 MHz", "power": 3.0, "modulation": "256QAM",
             "snr": 30.0, "correctable_errors": 10, "uncorrectable_errors": 5,
             "docsis_version": "3.0", "health": "marginal", "health_detail": ""},
        ]

        detector.check(_make_analysis(ds_snr_min=36.0, ds_total=3, ds_channels=prev_channels))
        events = detector.check(_make_analysis(ds_snr_min=30.0, ds_total=3, ds_channels=cur_channels))

        snr_event = next(e for e in events if e["event_type"] == "snr_change")
        affected = snr_event["details"]["affected_channels"]
        assert len(affected) == 3
        # Deterministic ascending sort by current SNR
        currents = [a["current"] for a in affected]
        assert currents == sorted(currents)

    def test_snr_critical_event_includes_warning_threshold_crossings(self, detector):
        """A critical aggregate event must surface channels that crossed warning OR critical."""
        prev_channels = [
            {"channel_id": 1, "frequency": "602 MHz", "power": 3.0, "modulation": "256QAM",
             "snr": 36.0, "correctable_errors": 10, "uncorrectable_errors": 5,
             "docsis_version": "3.0", "health": "good", "health_detail": ""},
            {"channel_id": 2, "frequency": "610 MHz", "power": 3.0, "modulation": "256QAM",
             "snr": 35.0, "correctable_errors": 10, "uncorrectable_errors": 5,
             "docsis_version": "3.0", "health": "good", "health_detail": ""},
            {"channel_id": 3, "frequency": "618 MHz", "power": 3.0, "modulation": "256QAM",
             "snr": 35.0, "correctable_errors": 10, "uncorrectable_errors": 5,
             "docsis_version": "3.0", "health": "good", "health_detail": ""},
        ]
        cur_channels = [
            {"channel_id": 1, "frequency": "602 MHz", "power": 3.0, "modulation": "256QAM",
             "snr": 27.0, "correctable_errors": 10, "uncorrectable_errors": 5,
             "docsis_version": "3.0", "health": "critical", "health_detail": "snr critical"},
            {"channel_id": 2, "frequency": "610 MHz", "power": 3.0, "modulation": "256QAM",
             "snr": 31.0, "correctable_errors": 10, "uncorrectable_errors": 5,
             "docsis_version": "3.0", "health": "marginal", "health_detail": "snr warning"},
            {"channel_id": 3, "frequency": "618 MHz", "power": 3.0, "modulation": "256QAM",
             "snr": 34.0, "correctable_errors": 10, "uncorrectable_errors": 5,
             "docsis_version": "3.0", "health": "good", "health_detail": ""},
        ]

        detector.check(_make_analysis(ds_snr_min=35.0, ds_total=3, ds_channels=prev_channels))
        events = detector.check(_make_analysis(ds_snr_min=27.0, ds_total=3, ds_channels=cur_channels))

        snr_event = next(e for e in events if e["event_type"] == "snr_change")
        assert snr_event["severity"] == "critical"
        affected = snr_event["details"]["affected_channels"]
        by_channel = {a["channel"]: a for a in affected}
        assert set(by_channel) == {1, 2}
        assert by_channel[1]["threshold"] == "critical"
        assert by_channel[2]["threshold"] == "warning"

    def test_snr_affected_channels_skips_non_numeric_snr(self, detector):
        """Non-numeric SNR values must be ignored without raising."""
        prev_channels = [
            {"channel_id": 1, "frequency": "602 MHz", "power": 3.0, "modulation": "256QAM",
             "snr": "n/a", "correctable_errors": 10, "uncorrectable_errors": 5,
             "docsis_version": "3.0", "health": "good", "health_detail": ""},
            {"channel_id": 2, "frequency": "610 MHz", "power": 3.0, "modulation": "256QAM",
             "snr": 36.0, "correctable_errors": 10, "uncorrectable_errors": 5,
             "docsis_version": "3.0", "health": "good", "health_detail": ""},
        ]
        cur_channels = [
            {"channel_id": 1, "frequency": "602 MHz", "power": 3.0, "modulation": "256QAM",
             "snr": 30.0, "correctable_errors": 10, "uncorrectable_errors": 5,
             "docsis_version": "3.0", "health": "marginal", "health_detail": ""},
            {"channel_id": 2, "frequency": "610 MHz", "power": 3.0, "modulation": "256QAM",
             "snr": 31.0, "correctable_errors": 10, "uncorrectable_errors": 5,
             "docsis_version": "3.0", "health": "marginal", "health_detail": ""},
        ]

        detector.check(_make_analysis(ds_snr_min=36.0, ds_total=2, ds_channels=prev_channels))
        events = detector.check(_make_analysis(ds_snr_min=30.0, ds_total=2, ds_channels=cur_channels))

        snr_event = next(e for e in events if e["event_type"] == "snr_change")
        affected = snr_event["details"]["affected_channels"]
        assert len(affected) == 1
        assert affected[0]["channel"] == 2

    def test_snr_affected_channels_skips_non_finite_snr(self, detector):
        """nan/inf/-inf SNR values (as numbers or strings) must be skipped."""
        prev_channels = [
            {"channel_id": 1, "frequency": "602 MHz", "power": 3.0, "modulation": "256QAM",
             "snr": float("nan"), "correctable_errors": 10, "uncorrectable_errors": 5,
             "docsis_version": "3.0", "health": "good", "health_detail": ""},
            {"channel_id": 2, "frequency": "610 MHz", "power": 3.0, "modulation": "256QAM",
             "snr": "inf", "correctable_errors": 10, "uncorrectable_errors": 5,
             "docsis_version": "3.0", "health": "good", "health_detail": ""},
            {"channel_id": 3, "frequency": "618 MHz", "power": 3.0, "modulation": "256QAM",
             "snr": "-Infinity", "correctable_errors": 10, "uncorrectable_errors": 5,
             "docsis_version": "3.0", "health": "good", "health_detail": ""},
            {"channel_id": 4, "frequency": "626 MHz", "power": 3.0, "modulation": "256QAM",
             "snr": 36.0, "correctable_errors": 10, "uncorrectable_errors": 5,
             "docsis_version": "3.0", "health": "good", "health_detail": ""},
        ]
        cur_channels = [
            {"channel_id": 1, "frequency": "602 MHz", "power": 3.0, "modulation": "256QAM",
             "snr": 30.0, "correctable_errors": 10, "uncorrectable_errors": 5,
             "docsis_version": "3.0", "health": "marginal", "health_detail": ""},
            {"channel_id": 2, "frequency": "610 MHz", "power": 3.0, "modulation": "256QAM",
             "snr": float("inf"), "correctable_errors": 10, "uncorrectable_errors": 5,
             "docsis_version": "3.0", "health": "good", "health_detail": ""},
            {"channel_id": 3, "frequency": "618 MHz", "power": 3.0, "modulation": "256QAM",
             "snr": "nan", "correctable_errors": 10, "uncorrectable_errors": 5,
             "docsis_version": "3.0", "health": "marginal", "health_detail": ""},
            {"channel_id": 4, "frequency": "626 MHz", "power": 3.0, "modulation": "256QAM",
             "snr": 31.0, "correctable_errors": 10, "uncorrectable_errors": 5,
             "docsis_version": "3.0", "health": "marginal", "health_detail": ""},
        ]

        detector.check(_make_analysis(ds_snr_min=36.0, ds_total=4, ds_channels=prev_channels))
        events = detector.check(_make_analysis(ds_snr_min=30.0, ds_total=4, ds_channels=cur_channels))

        snr_event = next(e for e in events if e["event_type"] == "snr_change")
        affected = snr_event["details"]["affected_channels"]
        # Only channel 4 has finite SNR on both sides and crossed the warning threshold.
        assert len(affected) == 1
        assert affected[0]["channel"] == 4

    def test_channel_count_change(self, detector):
        detector.check(_make_analysis(ds_total=33, us_total=4))
        events = detector.check(_make_analysis(ds_total=30, us_total=4))
        ch_events = [e for e in events if e["event_type"] == "channel_change"]
        assert len(ch_events) == 1
        assert "DS" in ch_events[0]["message"]
        assert ch_events[0]["severity"] == "warning"

    def test_channel_gain_remains_info(self, detector):
        detector.check(_make_analysis(ds_total=30, us_total=3))

        events = detector.check(_make_analysis(ds_total=33, us_total=4))
        ch_events = [e for e in events if e["event_type"] == "channel_change"]

        assert [e["severity"] for e in ch_events] == ["info", "info"]

    def test_channel_loss_warning_includes_lost_channel_details(self, detector):
        prev_ds = [
            {"channel_id": 1, "power": 3.0, "modulation": "4096QAM", "snr": 40.0,
             "correctable_errors": 10, "uncorrectable_errors": 5,
             "docsis_version": "3.1", "health": "good", "health_detail": "", "frequency": "159 MHz"},
            {"channel_id": 100, "power": 3.0, "modulation": "OFDM", "snr": 40.0,
             "correctable_errors": 10, "uncorrectable_errors": 5,
             "docsis_version": "3.1", "health": "good", "health_detail": "", "frequency": "602 MHz"},
        ]
        cur_ds = [prev_ds[0]]
        detector.check(_make_analysis(ds_total=2, us_total=4, ds_channels=prev_ds))

        events = detector.check(_make_analysis(ds_total=1, us_total=4, ds_channels=cur_ds))
        channel_event = next(e for e in events if e["event_type"] == "channel_change")

        assert channel_event["severity"] == "warning"
        assert channel_event["details"]["change"] == "loss"
        assert channel_event["details"]["lost_channels"] == [
            {
                "channel": 100,
                "frequency": "602 MHz",
                "docsis_version": "3.1",
                "channel_type": "OFDM",
                "modulation": "OFDM",
            },
        ]

    def test_channel_swap_at_equal_count_reports_lost_and_added(self, detector):
        prev = _make_analysis(ds_total=3)
        cur = _make_analysis(ds_total=3)
        cur["ds_channels"][2] = {**cur["ds_channels"][2], "channel_id": 4, "frequency": "626 MHz"}
        detector.check(prev)

        events = detector.check(cur)

        channel_event = next(e for e in events if e["event_type"] == "channel_change")
        assert channel_event["severity"] == "warning"
        assert channel_event["message"] == "DS channels changed (1 lost, 1 added, 3 total)"
        details = channel_event["details"]
        assert (details["change"], details["prev"], details["current"]) == ("swap", 3, 3)
        assert [c["channel"] for c in details["lost_channels"]] == [3]
        assert [c["channel"] for c in details["added_channels"]] == [4]

    def test_unchanged_channel_set_emits_no_channel_change(self, detector):
        detector.check(_make_analysis(ds_total=3))
        events = detector.check(_make_analysis(ds_total=3))
        assert [e for e in events if e["event_type"] == "channel_change"] == []

    @staticmethod
    def _snr_health_channels(*values):
        return [
            {"channel_id": i, "frequency": f"{600 + i * 8} MHz", "power": 3.0, "modulation": "256QAM",
             "snr": snr, "snr_health": health, "channel_family": "sc_qam", "correctable_errors": 10,
             "uncorrectable_errors": 5, "docsis_version": "3.0", "health": "good", "health_detail": ""}
            for i, (snr, health) in enumerate(values, start=1)
        ]

    def test_snr_drop_on_a_channel_above_the_minimum_is_detected(self, detector):
        prev = self._snr_health_channels((30.0, "warning"), (37.0, "good"))
        cur = self._snr_health_channels((30.0, "warning"), (31.0, "warning"))
        detector.check(_make_analysis(ds_snr_min=30.0, ds_total=2, ds_channels=prev))

        events = detector.check(_make_analysis(ds_snr_min=30.0, ds_total=2, ds_channels=cur))

        snr_event = next(e for e in events if e["event_type"] == "snr_change")
        assert snr_event["severity"] == "warning"
        assert [c["channel"] for c in snr_event["details"]["affected_channels"]] == [2]

    def test_equal_snr_minimum_without_health_degradation_emits_nothing(self, detector):
        channels = self._snr_health_channels((30.0, "warning"), (37.0, "good"))
        detector.check(_make_analysis(ds_snr_min=30.0, ds_total=2, ds_channels=channels))
        events = detector.check(_make_analysis(ds_snr_min=30.0, ds_total=2, ds_channels=[dict(c) for c in channels]))
        assert [e for e in events if e["event_type"] == "snr_change"] == []

    @pytest.mark.parametrize("before,after", [("256-QAM", "256QAM"), ("qam_64", "64QAM")])
    def test_modulation_spelling_change_at_equal_rank_is_no_event(self, detector, before, after):
        prev, cur = _make_analysis(ds_total=1), _make_analysis(ds_total=1)
        prev["ds_channels"][0]["modulation"] = before
        cur["ds_channels"][0]["modulation"] = after
        detector.check(prev)
        events = detector.check(cur)
        assert [e for e in events if e["event_type"] == "modulation_change"] == []

    @staticmethod
    def _ofdma(profile, health):
        result = _make_analysis(us_total=1)
        result["us_channels"][0].update(
            modulation="OFDMA", profile_modulation=profile, modulation_health=health, docsis_version="3.1",
        )
        return result

    def test_ofdma_profile_drop_into_a_worse_rating_is_detected(self, detector):
        detector.check(self._ofdma("256QAM", "good"))
        events = detector.check(self._ofdma("64QAM", "warning"))

        mod_event = next(e for e in events if e["event_type"] == "modulation_change")
        change = mod_event["details"]["changes"][0]
        assert (mod_event["severity"], mod_event["details"]["direction"]) == ("warning", "downgrade")
        assert (change["prev"], change["current"], change["rank_drop"]) == ("256QAM", "64QAM", 2)
        assert (change["prev_modulation_health"], change["current_modulation_health"]) == ("good", "warning")

    def test_ofdma_profile_recovery_is_reported_as_upgrade(self, detector):
        detector.check(self._ofdma("64QAM", "warning"))
        events = detector.check(self._ofdma("1024QAM", "good"))

        mod_event = next(e for e in events if e["event_type"] == "modulation_change")
        assert (mod_event["severity"], mod_event["details"]["direction"]) == ("info", "upgrade")

    @pytest.mark.parametrize("before,after", [
        (("1024QAM", "good"), ("512QAM", "good")),
        (("1024QAM", None), ("256QAM", None)),
        (("1024QAM", "good"), ("1024QAM", "good")),
        ((None, "good"), ("64QAM", "warning")),
        (("64QAM", "warning"), (None, "good")),
    ], ids=["same-rating", "unrated", "unchanged", "profile-appears", "profile-disappears"])
    def test_routine_ofdma_profile_adaptation_is_no_event(self, detector, before, after):
        detector.check(self._ofdma(*before))
        events = detector.check(self._ofdma(*after))
        assert [e for e in events if e["event_type"] == "modulation_change"] == []

    def test_seed_cannot_split_a_running_check(self, monkeypatch):
        import app.event_detector as event_detector

        detector = EventDetector(hysteresis=2)
        detector.check(_make_analysis(health="good"))
        seeds = [_make_analysis(health="good")]
        real_now = event_detector.utc_now

        def now_with_concurrent_seed():
            if seeds:
                detector.seed(seeds.pop())
            return real_now()

        monkeypatch.setattr(event_detector, "utc_now", now_with_concurrent_seed)
        detector.check(_make_analysis(health="critical"))

        # Either order of seed() and check() is fine, a mix of both is not.
        assert (detector._prev["summary"]["health"], detector._pending_count) in [("critical", 1), ("good", 0)]

    @pytest.mark.parametrize("side,before,after,severity,word,rank_drop", [
        ("ds", "256QAM", "64QAM", "warning", "dropped", 2),
        ("ds", "256QAM", "16QAM", "critical", "dropped", 4),
        ("ds", "64QAM", "256QAM", "info", "improved", -2),
        # Vodafone Station / CH7465 / TC4400 format - Issue #85
        ("us", "qam_64", "qam_16", "warning", "dropped", 2),
    ], ids=["two-level-drop-warning", "four-level-drop-critical", "upgrade-info", "qam-underscore-drop"])
    def test_modulation_change_severity(self, detector, side, before, after, severity, word, rank_drop):
        """Downgrades warn or turn critical with the rank drop, upgrades are info; qam_N ranks like NQAM."""
        prev, cur = _make_analysis(**{f"{side}_total": 1}), _make_analysis(**{f"{side}_total": 1})
        prev[f"{side}_channels"][0]["modulation"] = before
        cur[f"{side}_channels"][0]["modulation"] = after
        detector.check(prev)
        events = detector.check(cur)
        mod_events = [e for e in events if e["event_type"] == "modulation_change"]
        assert len(mod_events) == 1
        assert mod_events[0]["severity"] == severity
        assert word in mod_events[0]["message"]
        assert mod_events[0]["details"]["direction"] == ("downgrade" if rank_drop > 0 else "upgrade")
        assert mod_events[0]["details"]["changes"][0]["rank_drop"] == rank_drop

    def test_modulation_change_includes_channel_docsis_metadata(self, detector):
        """DOCSIS channel events carry enough metadata for useful Event Log labels."""
        us1 = [{"channel_id": 5, "modulation": "qam_64", "power": 42.0,
                "multiplex": "SC-QAM", "docsis_version": "3.0",
                "health": "good", "health_detail": "", "frequency": "37 MHz"}]
        us2 = [{"channel_id": 5, "modulation": "qam_8", "power": 42.0,
                "multiplex": "SC-QAM", "docsis_version": "3.0",
                "health": "good", "health_detail": "", "frequency": "37 MHz"}]

        detector.check(_make_analysis(us_total=1, us_channels=us1))
        events = detector.check(_make_analysis(us_total=1, us_channels=us2))

        mod_event = next(e for e in events if e["event_type"] == "modulation_change")
        change = mod_event["details"]["changes"][0]
        assert change["channel"] == 5
        assert change["direction"] == "US"
        assert change["docsis_version"] == "3.0"
        assert change["channel_type"] == "SC-QAM"
        assert change["frequency"] == "37 MHz"

    def test_modulation_changes_follow_channel_order(self, detector):
        """Changed channels are listed in current snapshot order, downstream before upstream."""
        ds_order, us_order = [7, 2, 11, 1, 9, 4], [3, 1, 4, 2]
        prev = _make_analysis(ds_total=12, us_total=4)
        cur = _make_analysis(ds_total=12, us_total=4)
        cur["ds_channels"] = [cur["ds_channels"][i - 1] for i in ds_order]
        cur["us_channels"] = [cur["us_channels"][i - 1] for i in us_order]
        for ch in cur["ds_channels"] + cur["us_channels"]:
            ch["modulation"] = "16QAM"
        detector.check(prev)
        events = detector.check(cur)
        changes = next(e for e in events if e["event_type"] == "modulation_change")["details"]["changes"]
        assert [(c["direction"], c["channel"]) for c in changes] == (
            [("DS", i) for i in ds_order] + [("US", i) for i in us_order])

    def test_error_spike(self, detector):
        detector.check(_make_analysis(ds_uncorrectable_errors=100))
        events = detector.check(_make_analysis(ds_uncorrectable_errors=2000))
        err_events = [e for e in events if e["event_type"] == "error_spike"]
        assert len(err_events) == 1
        assert err_events[0]["severity"] == "warning"

    def test_error_spike_uses_raw_all_channel_uncorrectable_growth(self, detector):
        """Uncorrectable-only channel growth remains event evidence."""
        previous = analyze({
            "channelDs": {
                "docsis30": [{"channelID": 1, "powerLevel": "0", "modulation": "256QAM",
                              "mse": "-35", "corrErrors": 9900, "nonCorrErrors": 100}],
                "docsis31": [{"channelID": 100, "powerLevel": "0", "type": "OFDM",
                              "mer": "38", "nonCorrErrors": 1000}],
            },
            "channelUs": {"docsis30": [], "docsis31": []},
        })
        current = analyze({
            "channelDs": {
                "docsis30": [{"channelID": 1, "powerLevel": "0", "modulation": "256QAM",
                              "mse": "-35", "corrErrors": 9900, "nonCorrErrors": 100}],
                "docsis31": [{"channelID": 100, "powerLevel": "0", "type": "OFDM",
                              "mer": "38", "nonCorrErrors": 2501}],
            },
            "channelUs": {"docsis30": [], "docsis31": []},
        })
        previous["analysis_meta"] = {"analyzer_schema": 3}
        apply_cumulative_error_baseline(current, previous)

        detector.check(previous)
        events = detector.check(current)

        event = next(event for event in events if event["event_type"] == "error_spike")
        assert event["details"]["delta"] == 1501
        assert event["details"]["basis"] == "raw_all_supported_downstream_channels"
        assert event["details"]["raw_uncorrectable_recent_delta"] == 1501
        assert event["details"]["comparable_uncorrectable_recent_delta"] == 0
        assert current["summary"]["ds_uncorr_pct"] == 0.0
        assert "uncorr_errors_critical" not in current["summary"]["health_issues"]

    @pytest.mark.parametrize(("polls", "expected"), [
        # A channel loses its counter for one poll while another reports a measured zero.
        ([_poll(_row(1, 3.0, 1500), _row(2, 3.0, 0)), _poll(_row(1, 3.0, None), _row(2, 3.0, 0)),
          _poll(_row(1, 3.0, 1500), _row(2, 3.0, 0))], []),
        ([_poll(_row(1, 0.0), _row(2, 10.0)), _poll(_row(1, 0.0), _row(2, None))], []),
        # A channel unlocks for one poll and comes back.
        ([_poll(_row(1, 0.0, 1500), _row(2, 10.0)), _poll(_row(2, 10.0)), _poll(_row(1, 0.0, 1500), _row(2, 10.0))], []),
        ([_poll(_row(1, 3.0)), _poll(_row(1, 3.0), _row(2, 10.0, 5000))], []),
        # A second OFDM row with the same ID and no frequency appears next to a flat one.
        ([_poll(_row(0, 3.0, **_OFDM)), _poll(_row(0, 3.0, **_OFDM), _row(0, 13.0, 5000, **_OFDM))], []),
        # SC-QAM and ATDMA rows with ID 0 are replaced by OFDM and OFDMA rows whose missing ID became 0.
        ([_poll(_row(0, 3.0), us=[_row(0, 42.0, multiplex="ATDMA")]),
          _poll(_row(0, 13.0, 5000, **_OFDM), us=[_row(0, 47.0, type="OFDMA", frequency="")])], []),
        # A poll reports a channel's frequency as 0 MHz or leaves it out.
        ([_poll(_row(1, 3.0), us=[_row(1, 42.0)]), _poll(_row(1, 8.0, 2000, frequency="0 MHz"), us=[_row(1, 47.0, frequency="0 MHz")])], []),
        ([_poll(_row(1, 3.0)), _poll(_row(1, 8.0, 2000, frequency=""))], []),
        # Most channels reset while one rises and another drops out: the reset, no spike.
        ([_poll(*[_row(i, 3.0, 20) for i in range(1, 5)], _row(5, 3.0), _row(6, 3.0, 9000)),
          _poll(*[_row(i, 3.0) for i in range(1, 5)], _row(5, 3.0, 2000))],
         [("modem_restart_detected", "Detected modem restart or counter reset pattern")]),
        # Unchanged coverage keeps reporting real shifts and spikes.
        ([_poll(_row(1, 3.0), _row(2, 3.0), us=[_row(1, 42.0)]), _poll(_row(1, 8.0, 2000), _row(2, 8.0), us=[_row(1, 47.0)])], [
            ("power_change", "DS power avg shifted from 3.0 to 8.0 dBmV"),
            ("power_change", "US power avg shifted from 42.0 to 47.0 dBmV"),
            ("error_spike", "Uncorrectable errors jumped by 2,000 (from 0 to 2,000)"),
        ]),
    ])
    def test_power_and_error_deltas_need_the_same_reporting_channels_in_both_polls(self, detector, polls, expected):
        events = [event for raw in polls for event in detector.check(analyze(raw))]

        tracked = ("power_change", "error_spike", "modem_restart_detected")
        assert [(e["event_type"], e["message"]) for e in events if e["event_type"] in tracked] == expected

    def test_error_no_spike_small_increase(self, detector):
        detector.check(_make_analysis(ds_uncorrectable_errors=100))
        events = detector.check(_make_analysis(ds_uncorrectable_errors=500))
        err_events = [e for e in events if e["event_type"] == "error_spike"]
        assert len(err_events) == 0


class TestHealthHysteresis:
    """Tests for opt-in health hysteresis (flapping prevention)."""

    def test_hysteresis_disabled_by_default(self):
        """hysteresis=0 behaves like original: immediate state changes."""
        d = EventDetector()
        d.check(_make_analysis(health="good"))
        events = d.check(_make_analysis(health="marginal"))
        health_events = [e for e in events if e["event_type"] == "health_change"]
        assert len(health_events) == 1

    def test_hysteresis_suppresses_single_poll(self):
        """With hysteresis=3, a single poll below threshold does not emit."""
        d = EventDetector(hysteresis=3)
        d.check(_make_analysis(health="good"))
        events = d.check(_make_analysis(health="marginal"))
        health_events = [e for e in events if e["event_type"] == "health_change"]
        assert len(health_events) == 0

    def test_hysteresis_confirms_after_n_polls(self):
        """After N consecutive polls with same health, event is emitted."""
        d = EventDetector(hysteresis=3)
        d.check(_make_analysis(health="good"))
        # Polls 1, 2: no event
        d.check(_make_analysis(health="marginal"))
        d.check(_make_analysis(health="marginal"))
        # Poll 3: confirmed
        events = d.check(_make_analysis(health="marginal"))
        health_events = [e for e in events if e["event_type"] == "health_change"]
        assert len(health_events) == 1
        assert health_events[0]["details"]["prev"] == "good"
        assert health_events[0]["details"]["current"] == "marginal"

    def test_hysteresis_resets_on_bounce_back(self):
        """If health bounces back to confirmed, counter resets."""
        d = EventDetector(hysteresis=3)
        d.check(_make_analysis(health="good"))
        d.check(_make_analysis(health="marginal"))
        d.check(_make_analysis(health="marginal"))
        # Bounce back to good — resets counter
        d.check(_make_analysis(health="good"))
        # Start over: 1 poll at marginal is not enough
        events = d.check(_make_analysis(health="marginal"))
        health_events = [e for e in events if e["event_type"] == "health_change"]
        assert len(health_events) == 0

    def test_hysteresis_resets_on_different_pending(self):
        """If pending health changes direction, counter restarts."""
        d = EventDetector(hysteresis=3)
        d.check(_make_analysis(health="good"))
        d.check(_make_analysis(health="marginal"))
        d.check(_make_analysis(health="marginal"))
        # Different pending health: critical instead of marginal
        d.check(_make_analysis(health="critical"))
        d.check(_make_analysis(health="critical"))
        # Only 2 polls at critical, not 3 yet
        events = d.check(_make_analysis(health="critical"))
        health_events = [e for e in events if e["event_type"] == "health_change"]
        assert len(health_events) == 1
        assert health_events[0]["details"]["current"] == "critical"

    def test_hysteresis_recovery(self):
        """Recovery also requires N consecutive polls."""
        d = EventDetector(hysteresis=2)
        d.check(_make_analysis(health="marginal"))
        # Confirm degradation stays (already at marginal from baseline)
        # Now try recovery
        d.check(_make_analysis(health="good"))
        events = d.check(_make_analysis(health="good"))
        health_events = [e for e in events if e["event_type"] == "health_change"]
        assert len(health_events) == 1
        assert health_events[0]["severity"] == "info"
        assert health_events[0]["details"]["current"] == "good"

    def test_hysteresis_one_is_immediate(self):
        """hysteresis=1 is effectively disabled (1 poll = instant)."""
        d = EventDetector(hysteresis=1)
        d.check(_make_analysis(health="good"))
        events = d.check(_make_analysis(health="marginal"))
        health_events = [e for e in events if e["event_type"] == "health_change"]
        assert len(health_events) == 1


# ── API Tests ──

@pytest.fixture
def api_storage(tmp_path):
    db_path = str(tmp_path / "api_test.db")
    return SnapshotStorage(db_path, max_days=7)


@pytest.fixture
def client(tmp_path, api_storage, route_app):
    data_dir = str(tmp_path / "data")
    mgr = ConfigManager(data_dir)
    mgr.save({"modem_password": "test", "modem_type": "fritzbox"})
    current_runtime().config_manager = mgr
    current_runtime().storage = api_storage
    with route_app.test_client() as client:
        yield client


ACK_ROUTES = {"/api/events/acknowledge": True, "/api/events/unacknowledge": False}


def _drop_events_table(runtime):
    with sqlite3.connect(runtime.storage.db_path) as conn:
        conn.execute("DROP TABLE events")


class TestEventsAPI:
    def test_get_events_empty(self, client):
        resp = client.get("/api/events")
        assert resp.status_code == 200
        data = json.loads(resp.data)
        assert data["events"] == []
        assert data["unacknowledged_count"] == 0

    def test_acknowledge_event(self, client, api_storage):
        ts = datetime.now().strftime("%Y-%m-%dT%H:%M:%S")
        eid = api_storage.save_event(ts, "warning", "power_change", "Msg")
        resp = client.post(f"/api/events/{eid}/acknowledge")
        assert resp.status_code == 200
        data = json.loads(resp.data)
        assert data["success"] is True

    def test_acknowledge_nonexistent(self, client):
        resp = client.post("/api/events/9999/acknowledge")
        assert resp.status_code == 404

    def test_acknowledge_all(self, client, api_storage):
        ts = datetime.now().strftime("%Y-%m-%dT%H:%M:%S")
        api_storage.save_event(ts, "info", "channel_change", "Msg 1")
        api_storage.save_event(ts, "warning", "power_change", "Msg 2")
        resp = client.post("/api/events/acknowledge-all")
        assert resp.status_code == 200
        data = json.loads(resp.data)
        assert data["success"] is True
        assert data["count"] == 2

    def test_events_count(self, client, api_storage):
        ts = datetime.now().strftime("%Y-%m-%dT%H:%M:%S")
        api_storage.save_event(ts, "warning", "power_change", "Msg")
        resp = client.get("/api/events/count")
        assert resp.status_code == 200
        data = json.loads(resp.data)
        assert data["count"] == 1

    def test_events_count_attention_scope(self, client, api_storage):
        recent = (datetime.now(timezone.utc) - timedelta(hours=2)).strftime("%Y-%m-%dT%H:%M:%SZ")
        stale = (datetime.now(timezone.utc) - timedelta(hours=25)).strftime("%Y-%m-%dT%H:%M:%SZ")
        api_storage.save_event(recent, "warning", "power_change", "Counts")
        api_storage.save_event(recent, "critical", "health_change", "Counts")
        acked = api_storage.save_event(recent, "critical", "error_spike", "Acknowledged")
        api_storage.acknowledge_event(acked)
        api_storage.save_event(recent, "info", "channel_change", "Info never counts")
        api_storage.save_event(recent, "warning", "monitoring_stopped", "Operational")
        api_storage.save_event(stale, "critical", "health_change", "Older than a day")

        resp = client.get("/api/events/count?scope=attention&severity=info&event_prefix=device_")
        assert resp.get_json() == {"count": 2, "window_hours": 24}
        assert client.get("/api/events/count").get_json()["count"] == 5

    @pytest.mark.parametrize(("path", "method", "extra", "result"), [
        ("/api/events", "get_events", {"limit": 5, "offset": 2}, lambda: []),
        ("/api/events/export.csv", "iter_event_batches", {"batch_size": 1000}, lambda: (_ for _ in ())),
    ])
    def test_event_list_and_export_pass_every_filter(self, client, api_storage, monkeypatch, path, method, extra, result):
        calls = []
        monkeypatch.setattr(api_storage, method, lambda **kwargs: calls.append(kwargs) or result())
        resp = client.get(f"{path}?limit=5&offset=2&severity=warning&event_type=power_change"
                          "&event_prefix=power_&acknowledged=1&exclude_operational=true")
        assert resp.status_code == 200
        assert calls == [{**extra, "severity": "warning", "event_type": "power_change",
                          "event_prefix": "power_", "acknowledged": 1, "exclude_operational": True}]

    @pytest.mark.parametrize(("path", "acknowledged"), ACK_ROUTES.items())
    def test_listed_events_change_once(self, client, api_storage, path, acknowledged):
        ts = datetime.now().strftime("%Y-%m-%dT%H:%M:%S")
        ids = [api_storage.save_event(ts, "warning", "power_change", f"Msg {i}") for i in range(3)]
        if not acknowledged:
            for event_id in ids:
                api_storage.acknowledge_event(event_id)

        resp = client.post(path, json={"ids": [ids[0], ids[2], ids[2]]})
        assert (resp.status_code, resp.get_json(), resp.content_type) == (
            200, {"success": True, "count": 2}, "application/json"
        )
        assert sorted(e["id"] for e in api_storage.get_events(acknowledged=acknowledged)) == [ids[0], ids[2]]
        # Repeating it changes nothing.
        assert client.post(path, json={"ids": [ids[0]]}).get_json() == {"success": True, "count": 0}

    @pytest.mark.parametrize(("path", "payload"), [
        *(
            ("/api/events/acknowledge", payload)
            for payload in [
                {}, {"ids": []}, {"ids": "1"}, {"ids": [0]}, {"ids": [-1]}, {"ids": [True]},
                {"ids": ["1"]}, {"ids": [1.5]}, {"ids": list(range(1, 1002))}, [1, 2],
            ]
        ),
        # Both routes delegate to _set_acknowledged() -> _event_ids_from_request(); retain route-wiring rejection check.
        ("/api/events/unacknowledge", {"ids": []}),
    ])
    def test_acknowledge_listed_events_rejects_invalid_ids(self, client, path, payload):
        resp = client.post(path, json=payload)
        assert (resp.status_code, resp.get_json(), resp.content_type) == (
            400, {"error": "ids must be a list of 1 to 1000 event ids"}, "application/json"
        )

    @pytest.mark.parametrize(("break_storage", "status", "body"), [
        (lambda runtime: setattr(runtime, "storage", None), 500, {"error": "Storage not initialized"}),
        (_drop_events_table, 503, {"error": "Reading stored data failed. See the DOCSight log for details."}),
    ], ids=["no-storage", "storage-error"])
    def test_listed_events_storage_failure(self, client, break_storage, status, body):
        break_storage(current_runtime())
        # Both routes share _set_acknowledged().
        resp = client.post("/api/events/acknowledge", json={"ids": [1]})
        assert (resp.status_code, resp.get_json(), resp.content_type) == (status, body, "application/json")

    def test_get_events_with_prefix(self, client, api_storage):
        ts = datetime.now().strftime("%Y-%m-%dT%H:%M:%S")
        api_storage.save_event(ts, "info", "device_reboot", "Device rebooted")
        api_storage.save_event(ts, "info", "power_change", "Power change")
        
        # Test filtering by prefix
        resp = client.get("/api/events?event_prefix=device_")
        data = json.loads(resp.data)
        assert len(data["events"]) == 1
        assert data["events"][0]["event_type"] == "device_reboot"
        assert data["unacknowledged_count"] == 1

    @pytest.mark.parametrize(("query", "limit", "offset"), [
        ("limit=0&offset=-5", 1, 0),
        ("limit=-1", 1, 0),
        ("limit=1000000&offset=3", 1000, 3),
    ])
    def test_event_list_clamps_paging(self, client, api_storage, monkeypatch, query, limit, offset):
        calls = []
        monkeypatch.setattr(api_storage, "get_events", lambda **kwargs: calls.append(kwargs) or [])
        assert client.get(f"/api/events?{query}").status_code == 200
        assert (calls[0]["limit"], calls[0]["offset"]) == (limit, offset)

    def test_unacknowledged_count_follows_the_event_type_filter(self, client, api_storage):
        ts = datetime.now().strftime("%Y-%m-%dT%H:%M:%S")
        api_storage.save_event(ts, "warning", "power_change", "Power")
        api_storage.save_event(ts, "warning", "snr_change", "SNR")
        data = client.get("/api/events?event_type=power_change").get_json()
        assert [e["event_type"] for e in data["events"]] == ["power_change"]
        assert data["unacknowledged_count"] == 1

    @pytest.mark.parametrize("prefix", ["%", "_", "power%", "\\"])
    def test_event_prefix_wildcards_match_literally(self, client, api_storage, prefix):
        ts = datetime.now().strftime("%Y-%m-%dT%H:%M:%S")
        api_storage.save_event(ts, "info", "power_change", "Power")
        api_storage.save_event(ts, "info", "xpower", "Other")
        assert api_storage.get_events(event_prefix=prefix) == []
        assert api_storage.get_event_count(event_prefix=prefix) == 0
        assert [e["event_type"] for e in api_storage.get_events(event_prefix="power_")] == ["power_change"]
        assert api_storage.get_event_count(event_prefix="power_") == 1

    def test_events_count_with_prefix(self, client, api_storage):
        ts = datetime.now().strftime("%Y-%m-%dT%H:%M:%S")
        api_storage.save_event(ts, "info", "device_reboot", "Device rebooted")
        api_storage.save_event(ts, "info", "power_change", "Power change")
        
        # Test count filtering by prefix
        resp = client.get("/api/events/count?event_prefix=device_")
        data = json.loads(resp.data)
        assert data["count"] == 1


# ── save_events_with_ids ──

class TestSaveEventsWithIds:
    def test_events_retrievable_by_id(self, storage):
        events = [
            {"timestamp": "2026-03-15T10:00:00Z", "severity": "warning",
             "event_type": "modulation_change", "message": "drop",
             "details": {"direction": "downgrade"}},
        ]
        ids = storage.save_events_with_ids(events)
        rows = storage.get_events()
        assert rows[0]["id"] == ids[0]
        assert rows[0]["event_type"] == "modulation_change"

    def test_empty_list_returns_empty(self, storage):
        assert storage.save_events_with_ids([]) == []

    def test_annotates_events_with_id(self, storage):
        events = [
            {"timestamp": "2026-03-15T10:00:00Z", "severity": "warning",
             "event_type": "modulation_change", "message": "drop"},
        ]
        ids = storage.save_events_with_ids(events)
        assert events[0]["_id"] == ids[0]


# ── Restart Detection Tests ──

class TestRestartDetection:
    def _make_restart_pair(self, prev_corr=100, prev_uncorr=5,
                           cur_corr=0, cur_uncorr=0, n_channels=16):
        prev_channels = [
            {"channel_id": i, "power": 3.0, "modulation": "256QAM",
             "snr": 35.0, "correctable_errors": prev_corr,
             "uncorrectable_errors": prev_uncorr, "docsis_version": "3.0",
             "health": "good", "health_detail": "", "frequency": "602 MHz"}
            for i in range(1, n_channels + 1)
        ]
        cur_channels = [
            {"channel_id": i, "power": 3.0, "modulation": "256QAM",
             "snr": 35.0, "correctable_errors": cur_corr,
             "uncorrectable_errors": cur_uncorr, "docsis_version": "3.0",
             "health": "good", "health_detail": "", "frequency": "602 MHz"}
            for i in range(1, n_channels + 1)
        ]
        prev = _make_analysis(ds_channels=prev_channels, ds_total=n_channels,
                              ds_uncorrectable_errors=prev_uncorr * n_channels)
        prev["summary"]["ds_correctable_errors"] = prev_corr * n_channels
        cur = _make_analysis(ds_channels=cur_channels, ds_total=n_channels,
                             ds_uncorrectable_errors=cur_uncorr * n_channels)
        cur["summary"]["ds_correctable_errors"] = cur_corr * n_channels
        return prev, cur

    def test_restart_detected(self, detector):
        """All 16 channels reset from (500,20) to (0,0) — restart detected."""
        prev, cur = self._make_restart_pair(prev_corr=500, prev_uncorr=20,
                                            cur_corr=0, cur_uncorr=0, n_channels=16)
        detector.check(prev)
        events = detector.check(cur)
        restart_events = [e for e in events if e["event_type"] == "modem_restart_detected"]
        assert len(restart_events) == 1
        assert restart_events[0]["details"]["affected_channels"] == 16

    @pytest.mark.parametrize("prev_rows, cur_rows, expected", [
        ([(i, 602, 100) for i in range(1, 17)], [(str(i), 602, 0) for i in range(1, 17)], [16]),
        ([(1, 602, 100), (2, 610, 100), (3, 618, 100), (None, 626, 100)],
         [(1, 602, 0), (2, 610, 0), (3, 618, 0), (None, 626, 0)], []),
        ([(1, 602, 100), (2, 610, 100), (3, 618, 100), (4, 626, 100)],
         [(1, 602, 0), (2, 610, 0), (3, 618, 0), (4, None, 0)], [4]),
    ], ids=["string-ids", "id-less-rows-skipped", "frequency-blank"])
    def test_restart_matches_channels_by_normalized_id(self, detector, prev_rows, cur_rows, expected):
        """String and int IDs match like in every other check; rows without an ID never match."""
        def analysis(rows):
            channels = [{**({} if ch_id is None else {"channel_id": ch_id}), "frequency": f"{freq} MHz" if freq else "",
                         "correctable_errors": corr, "uncorrectable_errors": corr // 10}
                        for ch_id, freq, corr in rows]
            result = _make_analysis(ds_channels=channels, ds_total=len(channels),
                                    ds_uncorrectable_errors=sum(ch["uncorrectable_errors"] for ch in channels))
            result["summary"]["ds_correctable_errors"] = sum(ch["correctable_errors"] for ch in channels)
            return result

        detector.check(analysis(prev_rows))
        events = detector.check(analysis(cur_rows))
        restart_events = [e for e in events if e["event_type"] == "modem_restart_detected"]
        assert [e["details"]["affected_channels"] for e in restart_events] == expected

    def test_restart_partial_channels(self, detector):
        """14/16 channels decline, 2 unchanged — still detected."""
        prev_channels = [
            {"channel_id": i, "power": 3.0, "modulation": "256QAM",
             "snr": 35.0, "correctable_errors": 100,
             "uncorrectable_errors": 5, "docsis_version": "3.0",
             "health": "good", "health_detail": "", "frequency": "602 MHz"}
            for i in range(1, 17)
        ]
        cur_channels = [
            {"channel_id": i, "power": 3.0, "modulation": "256QAM",
             "snr": 35.0,
             "correctable_errors": 0 if i <= 14 else 100,
             "uncorrectable_errors": 0 if i <= 14 else 5,
             "docsis_version": "3.0",
             "health": "good", "health_detail": "", "frequency": "602 MHz"}
            for i in range(1, 17)
        ]
        prev = _make_analysis(ds_channels=prev_channels, ds_total=16,
                              ds_uncorrectable_errors=5 * 16)
        prev["summary"]["ds_correctable_errors"] = 100 * 16
        cur = _make_analysis(ds_channels=cur_channels, ds_total=16,
                             ds_uncorrectable_errors=0 * 14 + 5 * 2)
        cur["summary"]["ds_correctable_errors"] = 0 * 14 + 100 * 2
        detector.check(prev)
        events = detector.check(cur)
        restart_events = [e for e in events if e["event_type"] == "modem_restart_detected"]
        assert len(restart_events) == 1
        assert restart_events[0]["details"]["affected_channels"] == 14

    def test_no_restart_below_threshold(self, detector):
        """7/10 channels decline (70%) — below 80% threshold, not detected."""
        prev_channels = [
            {"channel_id": i, "power": 3.0, "modulation": "256QAM",
             "snr": 35.0, "correctable_errors": 100,
             "uncorrectable_errors": 5, "docsis_version": "3.0",
             "health": "good", "health_detail": "", "frequency": "602 MHz"}
            for i in range(1, 11)
        ]
        cur_channels = [
            {"channel_id": i, "power": 3.0, "modulation": "256QAM",
             "snr": 35.0,
             "correctable_errors": 0 if i <= 7 else 100,
             "uncorrectable_errors": 0 if i <= 7 else 5,
             "docsis_version": "3.0",
             "health": "good", "health_detail": "", "frequency": "602 MHz"}
            for i in range(1, 11)
        ]
        prev = _make_analysis(ds_channels=prev_channels, ds_total=10,
                              ds_uncorrectable_errors=5 * 10)
        prev["summary"]["ds_correctable_errors"] = 100 * 10
        cur = _make_analysis(ds_channels=cur_channels, ds_total=10,
                             ds_uncorrectable_errors=0 * 7 + 5 * 3)
        cur["summary"]["ds_correctable_errors"] = 0 * 7 + 100 * 3
        detector.check(prev)
        events = detector.check(cur)
        restart_events = [e for e in events if e["event_type"] == "modem_restart_detected"]
        assert len(restart_events) == 0

    def test_no_restart_first_poll(self, detector):
        """First poll (no prev) — no restart event, only monitoring_started."""
        _, cur = self._make_restart_pair()
        events = detector.check(cur)
        restart_events = [e for e in events if e["event_type"] == "modem_restart_detected"]
        assert len(restart_events) == 0

    def test_no_restart_counters_increasing(self, detector):
        """Counters go up — normal operation, no restart."""
        prev, cur = self._make_restart_pair(prev_corr=100, prev_uncorr=5,
                                            cur_corr=200, cur_uncorr=10)
        detector.check(prev)
        events = detector.check(cur)
        restart_events = [e for e in events if e["event_type"] == "modem_restart_detected"]
        assert len(restart_events) == 0

    def test_no_restart_insufficient_overlap(self, detector):
        """Current has completely different channel IDs — no overlap."""
        prev_channels = [
            {"channel_id": i, "power": 3.0, "modulation": "256QAM",
             "snr": 35.0, "correctable_errors": 100,
             "uncorrectable_errors": 5, "docsis_version": "3.0",
             "health": "good", "health_detail": "", "frequency": "602 MHz"}
            for i in range(1, 17)
        ]
        cur_channels = [
            {"channel_id": i, "power": 3.0, "modulation": "256QAM",
             "snr": 35.0, "correctable_errors": 0,
             "uncorrectable_errors": 0, "docsis_version": "3.0",
             "health": "good", "health_detail": "", "frequency": "602 MHz"}
            for i in range(101, 117)
        ]
        prev = _make_analysis(ds_channels=prev_channels, ds_total=16,
                              ds_uncorrectable_errors=80)
        prev["summary"]["ds_correctable_errors"] = 1600
        cur = _make_analysis(ds_channels=cur_channels, ds_total=16,
                             ds_uncorrectable_errors=0)
        cur["summary"]["ds_correctable_errors"] = 0
        detector.check(prev)
        events = detector.check(cur)
        restart_events = [e for e in events if e["event_type"] == "modem_restart_detected"]
        assert len(restart_events) == 0

    def test_no_restart_too_few_channels(self, detector):
        """Only 3 channels — below RESTART_MIN_OVERLAP (4)."""
        prev, cur = self._make_restart_pair(prev_corr=100, prev_uncorr=5,
                                            cur_corr=0, cur_uncorr=0, n_channels=3)
        detector.check(prev)
        events = detector.check(cur)
        restart_events = [e for e in events if e["event_type"] == "modem_restart_detected"]
        assert len(restart_events) == 0

    def test_no_restart_totals_not_declining(self, detector):
        """Per-channel declining but summary totals overridden high — no event."""
        prev, cur = self._make_restart_pair(prev_corr=100, prev_uncorr=5,
                                            cur_corr=0, cur_uncorr=0)
        # Override totals so they don't decline
        cur["summary"]["ds_correctable_errors"] = 99999
        cur["summary"]["ds_uncorrectable_errors"] = 99999
        detector.check(prev)
        events = detector.check(cur)
        restart_events = [e for e in events if e["event_type"] == "modem_restart_detected"]
        assert len(restart_events) == 0

    def test_no_restart_none_counters(self, detector):
        """Prev channels have None correctable_errors — skipped, no event."""
        prev_channels = [
            {"channel_id": i, "power": 3.0, "modulation": "256QAM",
             "snr": 35.0, "correctable_errors": None,
             "uncorrectable_errors": None, "docsis_version": "3.0",
             "health": "good", "health_detail": "", "frequency": "602 MHz"}
            for i in range(1, 17)
        ]
        cur_channels = [
            {"channel_id": i, "power": 3.0, "modulation": "256QAM",
             "snr": 35.0, "correctable_errors": 0,
             "uncorrectable_errors": 0, "docsis_version": "3.0",
             "health": "good", "health_detail": "", "frequency": "602 MHz"}
            for i in range(1, 17)
        ]
        prev = _make_analysis(ds_channels=prev_channels, ds_total=16,
                              ds_uncorrectable_errors=80)
        prev["summary"]["ds_correctable_errors"] = 1600
        cur = _make_analysis(ds_channels=cur_channels, ds_total=16,
                             ds_uncorrectable_errors=0)
        cur["summary"]["ds_correctable_errors"] = 0
        detector.check(prev)
        events = detector.check(cur)
        restart_events = [e for e in events if e["event_type"] == "modem_restart_detected"]
        assert len(restart_events) == 0

    def test_error_spike_ignores_unsupported_summary_counter(self, detector):
        """Unsupported summary counters must not crash or create fake spikes."""
        prev = _make_analysis(ds_uncorrectable_errors=0)
        cur = _make_analysis(ds_uncorrectable_errors=99999)
        prev["summary"]["errors_supported"] = False

        detector.check(prev)
        events = detector.check(cur)

        assert [e for e in events if e["event_type"] == "error_spike"] == []

    @pytest.mark.parametrize(("stored", "stored_total", "polled", "spikes", "raw_growth"), [
        # Older releases stored a zero total without errors_supported, also when no channel had counters.
        ((None,), 0, (1500,), [], (None, None)),
        ((0,), 0, (1500,), [1500], (1500, 1500)),
        # Older releases summed negative or fractional readings into the stored totals.
        ((1500, -1500), 0, (1500, -1500), [], (0, 0)),
        ((1500, 1500.5), 3000, (3001, 1500.5), [1501], (1501, 1501)),
        # Integer text and a measured zero are still counted.
        (("1500", 0), 1500, (3001, 0), [1501], (1501, 1501)),
    ])
    def test_first_poll_after_upgrade_reads_the_stored_snapshot_with_the_current_counter_conversion(
        self, storage, stored, stored_total, polled, spikes, raw_growth
    ):
        """An older release stored its totals and cumulative baseline with the counters it accepted then."""
        def poll(counters):
            return analyze({"channelDs": {"docsis30": [
                {"channelID": channel_id, "frequency": f"{535 + 8 * channel_id} MHz", "powerLevel": "3", "mse": "-38",
                 "modulation": "256QAM", **({} if counter is None else {"corrErrors": counter, "nonCorrErrors": counter})}
                for channel_id, counter in enumerate(counters, 7)]}, "channelUs": {"docsis30": []}})
        legacy = poll(stored)
        for channel, counter in zip(legacy["ds_channels"], stored):
            channel.update(correctable_errors=counter, uncorrectable_errors=counter)
        legacy["summary"].pop("errors_supported")
        legacy["summary"].update(ds_uncorrectable_errors=stored_total,
                                 error_baseline={"ds_raw_uncorrectable_baseline": stored_total})
        storage.save_snapshot(legacy)
        previous = storage.get_latest_snapshot()
        current = poll(polled)

        apply_cumulative_error_baseline(current, previous)
        events = EventDetector(baseline=previous).check(current)

        assert [e["details"]["delta"] for e in events if e["event_type"] == "error_spike"] == spikes
        baseline = current["summary"]["error_baseline"]
        assert (baseline["ds_raw_uncorrectable_recent_delta"], baseline["ds_raw_uncorrectable_delta"]) == raw_growth

    def test_restart_with_some_channel_change(self, detector):
        """12/16 overlap and declining — detected despite channel churn."""
        prev_channels = [
            {"channel_id": i, "power": 3.0, "modulation": "256QAM",
             "snr": 35.0, "correctable_errors": 100,
             "uncorrectable_errors": 5, "docsis_version": "3.0",
             "health": "good", "health_detail": "", "frequency": "602 MHz"}
            for i in range(1, 17)
        ]
        # Channels 1-12 overlap (declining), channels 101-104 are new
        cur_channels = [
            {"channel_id": i, "power": 3.0, "modulation": "256QAM",
             "snr": 35.0, "correctable_errors": 0,
             "uncorrectable_errors": 0, "docsis_version": "3.0",
             "health": "good", "health_detail": "", "frequency": "602 MHz"}
            for i in range(1, 13)
        ] + [
            {"channel_id": i, "power": 3.0, "modulation": "256QAM",
             "snr": 35.0, "correctable_errors": 0,
             "uncorrectable_errors": 0, "docsis_version": "3.0",
             "health": "good", "health_detail": "", "frequency": "602 MHz"}
            for i in range(101, 105)
        ]
        prev = _make_analysis(ds_channels=prev_channels, ds_total=16,
                              ds_uncorrectable_errors=80)
        prev["summary"]["ds_correctable_errors"] = 1600
        cur = _make_analysis(ds_channels=cur_channels, ds_total=16,
                             ds_uncorrectable_errors=0)
        cur["summary"]["ds_correctable_errors"] = 0
        detector.check(prev)
        events = detector.check(cur)
        restart_events = [e for e in events if e["event_type"] == "modem_restart_detected"]
        assert len(restart_events) == 1

    def test_channels_already_zero(self, detector):
        """(0,0) to (0,0) — nothing actually declined, no event."""
        prev, cur = self._make_restart_pair(prev_corr=0, prev_uncorr=0,
                                            cur_corr=0, cur_uncorr=0)
        detector.check(prev)
        events = detector.check(cur)
        restart_events = [e for e in events if e["event_type"] == "modem_restart_detected"]
        assert len(restart_events) == 0

    def test_restart_does_not_trigger_error_spike(self, detector):
        """Restart pattern must NOT also emit an error_spike event."""
        prev, cur = self._make_restart_pair(prev_corr=500, prev_uncorr=20,
                                            cur_corr=0, cur_uncorr=0)
        detector.check(prev)
        events = detector.check(cur)
        restart_events = [e for e in events if e["event_type"] == "modem_restart_detected"]
        spike_events = [e for e in events if e["event_type"] == "error_spike"]
        assert len(restart_events) == 1
        assert len(spike_events) == 0

    def test_channel_with_zero_uncorr_before_restart(self, detector):
        """(500,0) to (0,0) — corr declined, uncorr same — detected."""
        prev, cur = self._make_restart_pair(prev_corr=500, prev_uncorr=0,
                                            cur_corr=0, cur_uncorr=0)
        detector.check(prev)
        events = detector.check(cur)
        restart_events = [e for e in events if e["event_type"] == "modem_restart_detected"]
        assert len(restart_events) == 1

    def test_partial_none_counters_still_detected(self, detector):
        """(corr=None, uncorr=5) → (None, 0) — uncorr declined, corr N/A — detected."""
        prev, cur = self._make_restart_pair(n_channels=16)
        # Set correctable to None on all channels, keep uncorrectable
        for ch in prev["ds_channels"]:
            ch["correctable_errors"] = None
            ch["uncorrectable_errors"] = 50
        for ch in cur["ds_channels"]:
            ch["correctable_errors"] = None
            ch["uncorrectable_errors"] = 0
        prev["summary"]["ds_correctable_errors"] = None
        prev["summary"]["ds_uncorrectable_errors"] = 50 * 16
        cur["summary"]["ds_correctable_errors"] = None
        cur["summary"]["ds_uncorrectable_errors"] = 0
        detector.check(prev)
        events = detector.check(cur)
        restart_events = [e for e in events if e["event_type"] == "modem_restart_detected"]
        assert len(restart_events) == 1

    def test_no_false_positive_missing_summary_keys(self, detector):
        """Missing cur summary keys: sanity check skipped, per-channel signal sufficient."""
        prev, cur = self._make_restart_pair()
        # Remove summary error keys entirely from cur
        del cur["summary"]["ds_correctable_errors"]
        del cur["summary"]["ds_uncorrectable_errors"]
        detector.check(prev)
        events = detector.check(cur)
        restart_events = [e for e in events if e["event_type"] == "modem_restart_detected"]
        # Per-channel signal is strong (all channels declined), sanity check
        # skipped because cur summary keys are missing — detection still works.
        assert len(restart_events) == 1

    def test_no_false_positive_prev_missing_summary(self, detector):
        """If prev has no summary error keys, sanity check skipped, no false positive from 0-default."""
        prev, cur = self._make_restart_pair(prev_corr=100, prev_uncorr=5,
                                             cur_corr=200, cur_uncorr=10)
        cur["summary"]["ds_correctable_errors"] = 200 * 16
        cur["summary"]["ds_uncorrectable_errors"] = 10 * 16
        # Remove summary error keys from prev — old default(0) would falsely trigger
        del prev["summary"]["ds_correctable_errors"]
        del prev["summary"]["ds_uncorrectable_errors"]
        detector.check(prev)
        events = detector.check(cur)
        restart_events = [e for e in events if e["event_type"] == "modem_restart_detected"]
        # Counters are increasing per-channel → no restart regardless of summary
        assert len(restart_events) == 0


def test_snr_change_uses_analyzer_channel_health_when_available(detector):
    prev = _make_analysis(
        ds_snr_min=35.0,
        ds_channels=[{
            "channel_id": 1,
            "frequency": "602 MHz",
            "docsis_version": "3.1",
            "channel_family": "ofdm",
            "modulation": "4096QAM",
            "snr": 35.0,
            "snr_health": "good",
            "health": "good",
            "health_detail": "",
        }],
    )
    cur = _make_analysis(
        ds_snr_min=24.0,
        ds_channels=[{
            "channel_id": 1,
            "frequency": "602 MHz",
            "docsis_version": "3.1",
            "channel_family": "ofdm",
            "modulation": "4096QAM",
            "snr": 24.0,
            "snr_health": "critical",
            "health": "critical",
            "health_detail": "snr critical",
        }],
    )

    detector.check(prev)
    events = detector.check(cur)

    snr_events = [event for event in events if event["event_type"] == "snr_change"]
    assert len(snr_events) == 1
    assert snr_events[0]["severity"] == "critical"
    assert "threshold_value" not in snr_events[0]["details"]
    affected = snr_events[0]["details"]["affected_channels"][0]
    assert affected["current_health"] == "critical"
    assert affected["channel_type"] == "OFDM"


def test_ofdm_good_mer_change_does_not_emit_snr_change(detector):
    previous = _analyze_ofdm(33.0)
    current = _analyze_ofdm(32.0)
    assert previous["ds_channels"][0]["health"] == "good"
    assert current["ds_channels"][0]["health"] == "good"
    assert previous["summary"]["signal_families"]["downstream"]["families"]["ofdm"]["mer"]["health"] == "good"
    assert current["summary"]["signal_families"]["downstream"]["families"]["ofdm"]["mer"]["health"] == "good"

    detector.check(previous)
    events = detector.check(current)

    assert [event for event in events if event["event_type"] == "snr_change"] == []


def test_ofdm_analyzer_health_transition_emits_snr_change(detector):
    previous = _analyze_ofdm(27.0)
    current = _analyze_ofdm(26.5)
    previous_channel = previous["ds_channels"][0]
    current_channel = current["ds_channels"][0]
    assert "snr_health" not in previous_channel
    assert current_channel["snr_health"] == "tolerated"

    detector.check(previous)
    events = detector.check(current)

    snr_events = [event for event in events if event["event_type"] == "snr_change"]
    assert len(snr_events) == 1
    assert snr_events[0]["details"]["threshold"] == "tolerated"
    assert "threshold_value" not in snr_events[0]["details"]
    affected = snr_events[0]["details"]["affected_channels"]
    assert affected[0]["prev_health"] == "good"
    assert affected[0]["current_health"] == "tolerated"


def test_modulation_change_includes_analyzer_modulation_health(detector):
    prev = _make_analysis(
        us_channels=[{
            "channel_id": 1,
            "frequency": "37 MHz",
            "docsis_version": "3.1",
            "channel_family": "ofdma",
            "modulation": "1024QAM",
            "modulation_health": "good",
            "health": "good",
            "health_detail": "",
        }],
    )
    cur = _make_analysis(
        us_channels=[{
            "channel_id": 1,
            "frequency": "37 MHz",
            "docsis_version": "3.1",
            "channel_family": "ofdma",
            "modulation": "64QAM",
            "modulation_health": "warning",
            "health": "warning",
            "health_detail": "modulation warning",
        }],
    )

    detector.check(prev)
    events = detector.check(cur)

    mod_event = next(event for event in events if event["event_type"] == "modulation_change")
    change = mod_event["details"]["changes"][0]
    assert mod_event["severity"] == "warning"
    assert change["current_modulation_health"] == "warning"
    assert change["channel_type"] == "OFDMA"


class TestLowUpstreamPowerHealthEvents:
    """Health consumers follow the capped rating of low upstream power."""

    @staticmethod
    def _analysis(us_power):
        return analyze({
            "channelDs": {"docsis30": [{
                "channelID": 1, "frequency": "602 MHz", "powerLevel": "3.0",
                "modulation": "256QAM", "mse": "-35.0", "corrErrors": 0, "nonCorrErrors": 0,
            }], "docsis31": []},
            "channelUs": {"docsis30": [{
                "channelID": 3, "frequency": "37 MHz", "powerLevel": str(us_power),
                "modulation": "64QAM", "multiplex": "ATDMA",
            }], "docsis31": []},
        })

    def test_dropping_to_low_upstream_power_is_a_warning_not_critical(self, detector):
        detector.check(self._analysis(44.0))
        events = detector.check(self._analysis(34.8))

        health = next(e for e in events if e["event_type"] == "health_change")
        assert health["severity"] == "warning"
        assert health["details"] == {"prev": "good", "current": "marginal"}
        assert health_sub_filter({"sc_trigger_health_level": "any_degradation"}, health) is True
        assert health_sub_filter({"sc_trigger_health_level": "critical_only"}, health) is False

    def test_high_upstream_power_still_raises_a_critical_event(self, detector):
        detector.check(self._analysis(44.0))
        events = detector.check(self._analysis(55.0))

        health = next(e for e in events if e["event_type"] == "health_change")
        assert health["severity"] == "critical"
        assert health_sub_filter({"sc_trigger_health_level": "critical_only"}, health) is True

    def test_first_poll_after_a_critical_low_snapshot_reports_a_recovery(self, detector):
        stored = _old_critical_low_snapshot()
        detector.seed(stored, snapshot_id=7)

        events = detector.check(self._analysis(34.8))

        health = next(e for e in events if e["event_type"] == "health_change")
        assert health["severity"] == "info"
        assert (health["details"]["prev"], health["details"]["current"]) == ("critical", "marginal")


def _old_critical_low_snapshot():
    """A snapshot stored by analyzer schema 3, when low upstream power was critical."""
    return {
        "analysis_meta": {
            "analyzer_schema": 3,
            "threshold_profile": {"id": "docsight.thresholds_vfkd", "version": "1.1.0"},
        },
        "summary": {
            "health": "critical", "health_issues": ["us_power_critical_low"],
            "ds_power_avg": 3.0, "us_power_avg": 34.8, "ds_snr_min": 35.0,
            "ds_correctable_errors": 0, "ds_uncorrectable_errors": 0,
        },
        "ds_channels": [{
            "channel_id": 1, "frequency": "602 MHz", "power": 3.0, "snr": 35.0,
            "modulation": "256QAM", "health": "good", "health_detail": "",
            "correctable_errors": 0, "uncorrectable_errors": 0, "docsis_version": "3.0",
        }],
        "us_channels": [{
            "channel_id": 3, "frequency": "37 MHz", "power": 34.8, "modulation": "64QAM",
            "health": "critical", "health_detail": "power critical low", "power_health": "critical",
            "docsis_version": "3.0",
        }],
    }
