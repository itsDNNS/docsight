"""Tests for SQLite snapshot storage."""

import json
import sqlite3
from datetime import datetime, timedelta, timezone

import pytest
from app import analyzer
from app.storage import snapshot as snapshot_module
from app.storage import SnapshotStorage
from app.modules.bnetz.storage import BnetzStorage
from app.modules.bqm.storage import BqmStorage
from app.threshold_profiles import BUILTIN_THRESHOLD_PROFILES
from app.tz import utc_now
from tests.conftest import mixed_error_counter_summary


@pytest.fixture
def storage(tmp_path):
    db_path = str(tmp_path / "test.db")
    return SnapshotStorage(db_path, max_days=7)


_EXPIRED_ROWS = {
    "events": "INSERT INTO events (timestamp, severity, event_type, message) VALUES ('2020-01-01T00:00:00Z', 'info', 'x', 'old')",
    "bqm_graphs": "INSERT INTO bqm_graphs (date, timestamp, image_blob) VALUES ('2020-01-01', '2020-01-01T00:00:00Z', x'00')",
    "weather_data": "INSERT INTO weather_data (timestamp, temperature) VALUES ('2020-01-01T00:00:00Z', 1.0)",
    "smart_capture_executions": "INSERT INTO smart_capture_executions (trigger_type, action_type, created_at) "
                                "VALUES ('t', 'a', '2020-01-01T00:00:00Z')",
}


@pytest.fixture
def sample_analysis():
    return {
        "summary": {"ds_total": 33, "health": "good", "health_issues": []},
        "ds_channels": [{"channel_id": 1, "power": 3.0}],
        "us_channels": [{"channel_id": 1, "power": 42.0}],
    }


class TestSnapshotStorage:
    def test_current_analyzer_schema_and_builtin_profile_versions(self):
        assert analyzer.ANALYZER_SCHEMA_VERSION == 5
        assert BUILTIN_THRESHOLD_PROFILES[0]["version"] == "1.3.0"

    def test_save_and_list(self, storage, sample_analysis):
        storage.save_snapshot(sample_analysis)
        snapshots = storage.get_snapshot_list()
        assert len(snapshots) == 1

    def test_save_multiple(self, storage, sample_analysis):
        storage.save_snapshot(sample_analysis)
        storage.save_snapshot(sample_analysis)
        assert len(storage.get_snapshot_list()) == 2

    def test_get_snapshot(self, storage, sample_analysis):
        storage.save_snapshot(sample_analysis)
        ts = storage.get_snapshot_list()[0]
        snap = storage.get_snapshot(ts)
        assert snap is not None
        assert snap["summary"]["ds_total"] == 33

    def test_new_snapshot_stores_analysis_metadata(self, storage, sample_analysis, monkeypatch):
        monkeypatch.setattr(snapshot_module, "get_available_app_version", lambda: "2026.7-test")
        orig_thresholds = analyzer._thresholds.copy()
        orig_profile = analyzer._threshold_profile.copy()
        try:
            analyzer.set_thresholds(
                {"downstream_power": {}, "upstream_power": {}, "snr": {}},
                profile_id="test.thresholds_alpha",
                profile_version="1.2.3",
            )

            storage.save_snapshot(sample_analysis)
            ts = storage.get_snapshot_list()[0]
            snap = storage.get_snapshot(ts)
            latest = storage.get_latest_snapshot()
        finally:
            analyzer._thresholds = orig_thresholds
            analyzer._threshold_profile = orig_profile

        assert snap is not None
        assert latest is not None
        assert snap["analysis_meta"] == latest["analysis_meta"]
        assert snap["analysis_meta"] == {
            "analyzer_schema": analyzer.ANALYZER_SCHEMA_VERSION,
            "app_version": "2026.7-test",
            "threshold_profile": {
                "id": "test.thresholds_alpha",
                "version": "1.2.3",
            },
        }

        range_row = storage.get_range_data(ts, ts)[0]
        assert range_row["analysis_meta"] == snap["analysis_meta"]

    def test_unavailable_app_version_is_recorded_as_null(self, storage, sample_analysis, monkeypatch):
        monkeypatch.setattr(snapshot_module, "get_available_app_version", lambda: None)

        storage.save_snapshot(sample_analysis)
        ts = storage.get_snapshot_list()[0]
        snap = storage.get_snapshot(ts)

        assert snap is not None
        assert snap["analysis_meta"]["app_version"] is None

    def test_new_snapshot_can_store_raw_payload(self, storage, sample_analysis):
        raw_payload = {
            "docsis": "3.1",
            "downstream": [{"channelID": 1, "powerLevel": "3.0"}],
            "upstream": [{"channelID": 1, "powerLevel": "42.0"}],
        }

        storage.save_snapshot(sample_analysis, raw_data=raw_payload)
        ts = storage.get_snapshot_list()[0]
        snap = storage.get_snapshot(ts)
        latest = storage.get_latest_snapshot()

        assert snap is not None
        assert latest is not None
        assert snap["raw_data"] == raw_payload
        assert latest["raw_data"] == raw_payload

    def test_raw_payload_redacts_sensitive_keys(self, storage, sample_analysis):
        raw_payload = {
            "docsis": "3.1",
            "password": "secret-value",
            "nested": {"sessionToken": "token-value"},
            "downstream": [],
            "upstream": ({"apiKey": "key-value"},),
        }

        storage.save_snapshot(sample_analysis, raw_data=raw_payload)
        ts = storage.get_snapshot_list()[0]
        raw = storage.get_snapshot(ts)["raw_data"]

        assert raw is not None
        assert raw["password"] == "[REDACTED]"
        assert raw["nested"]["sessionToken"] == "[REDACTED]"
        assert raw["upstream"] == [{"apiKey": "[REDACTED]"}]

    def test_oversized_raw_payload_is_not_stored(self, storage, sample_analysis, monkeypatch):
        monkeypatch.setattr(snapshot_module, "MAX_RAW_SNAPSHOT_BYTES", 16)

        storage.save_snapshot(sample_analysis, raw_data={"downstream": [{"frequency": "x" * 100}], "upstream": []})
        ts = storage.get_snapshot_list()[0]
        snap = storage.get_snapshot(ts)

        assert snap is not None
        assert snap["raw_data"] is None

    def test_old_snapshot_rows_read_with_null_analysis_metadata(self, tmp_path):
        db_path = str(tmp_path / "legacy.db")
        with sqlite3.connect(db_path) as conn:
            conn.execute(
                "CREATE TABLE snapshots ("
                "id INTEGER PRIMARY KEY AUTOINCREMENT, "
                "timestamp TEXT NOT NULL, "
                "summary_json TEXT NOT NULL, "
                "ds_channels_json TEXT NOT NULL, "
                "us_channels_json TEXT NOT NULL"
                ")"
            )
            conn.execute(
                "INSERT INTO snapshots "
                "(timestamp, summary_json, ds_channels_json, us_channels_json) "
                "VALUES (?, ?, ?, ?)",
                ("2026-07-02T00:00:00Z", json.dumps({"ds_total": 1}), "[]", "[]"),
            )

        storage = SnapshotStorage(db_path, max_days=7)
        snap = storage.get_snapshot("2026-07-02T00:00:00Z")

        assert snap is not None
        assert snap["analysis_meta"] is None
        range_row = storage.get_range_data(
            "2026-07-02T00:00:00Z", "2026-07-02T00:00:00Z"
        )[0]
        assert range_row["analysis_meta"] is None
        assert snap["raw_data"] is None
        with sqlite3.connect(storage.db_path) as conn:
            snapshot_cols = {row[1] for row in conn.execute("PRAGMA table_info(snapshots)")}
            meta = conn.execute(
                "SELECT value FROM _docsight_meta WHERE key = 'schema_version'"
            ).fetchone()

        assert {"is_demo", "raw_json", "analysis_meta_json"}.issubset(snapshot_cols)
        assert meta == ("2",)

    def test_storage_schema_creates_query_indexes(self, storage):
        with sqlite3.connect(storage.db_path) as conn:
            event_indexes = {row[1] for row in conn.execute("PRAGMA index_list(events)")}
            snapshot_indexes = {row[1] for row in conn.execute("PRAGMA index_list(snapshots)")}
            meta = conn.execute(
                "SELECT value FROM _docsight_meta WHERE key = 'schema_version'"
            ).fetchone()

        assert "idx_events_type_ts" in event_indexes
        assert "idx_snapshots_ts_id" in snapshot_indexes
        assert meta == ("2",)

    def test_save_snapshot_surfaces_storage_errors(self, tmp_path, storage, sample_analysis):
        storage.db_path = str(tmp_path)

        with pytest.raises(sqlite3.Error):
            storage.save_snapshot(sample_analysis)

    def test_threshold_profile_change_applies_to_subsequent_snapshots(self, storage, sample_analysis, monkeypatch):
        monkeypatch.setattr(snapshot_module, "get_available_app_version", lambda: "2026.7-test")
        orig_thresholds = analyzer._thresholds.copy()
        orig_profile = analyzer._threshold_profile.copy()
        try:
            analyzer.set_thresholds({}, profile_id="test.thresholds_alpha", profile_version="1.0.0")
            storage.save_snapshot(sample_analysis)
            analyzer.set_thresholds({}, profile_id="test.thresholds_beta", profile_version="2.0.0")
            storage.save_snapshot(sample_analysis)
        finally:
            analyzer._thresholds = orig_thresholds
            analyzer._threshold_profile = orig_profile

        with sqlite3.connect(storage.db_path) as conn:
            rows = conn.execute(
                "SELECT analysis_meta_json FROM snapshots ORDER BY id"
            ).fetchall()

        first = json.loads(rows[0][0])
        second = json.loads(rows[1][0])
        assert first["threshold_profile"] == {
            "id": "test.thresholds_alpha",
            "version": "1.0.0",
        }
        assert second["threshold_profile"] == {
            "id": "test.thresholds_beta",
            "version": "2.0.0",
        }

    def test_get_nonexistent_snapshot(self, storage):
        assert storage.get_snapshot("2099-01-01T00:00:00") is None

    def test_intraday_data(self, storage, sample_analysis):
        storage.save_snapshot(sample_analysis)
        ts = storage.get_snapshot_list()[0]
        date = ts[:10]
        intraday = storage.get_intraday_data(date)
        assert len(intraday) >= 1
        assert "health" in intraday[0]

    def test_trend_data_normalizes_unsupported_zero_error_counters(self, storage, sample_analysis):
        sample_analysis["summary"].update({
            "errors_supported": False,
            "ds_correctable_errors": 0,
            "ds_uncorrectable_errors": 0,
        })
        storage.save_snapshot(sample_analysis)
        ts = storage.get_snapshot_list()[0]
        date = ts[:10]

        intraday = storage.get_intraday_data(date)
        summary_range = storage.get_summary_range(date, date)

        snapshot = storage.get_snapshot(ts)
        range_data = storage.get_range_data(ts, ts)
        closest = storage.get_closest_snapshot(ts)

        assert intraday[0]["ds_correctable_errors"] is None
        assert intraday[0]["ds_uncorrectable_errors"] is None
        assert summary_range[0]["ds_correctable_errors"] is None
        assert summary_range[0]["ds_uncorrectable_errors"] is None
        assert snapshot["summary"]["ds_correctable_errors"] is None
        assert snapshot["summary"]["ds_uncorrectable_errors"] is None
        assert range_data[0]["summary"]["ds_correctable_errors"] is None
        assert range_data[0]["summary"]["ds_uncorrectable_errors"] is None
        assert closest["summary"]["ds_correctable_errors"] is None
        assert closest["summary"]["ds_uncorrectable_errors"] is None

    def test_trend_data_preserves_supported_zero_error_counters(self, storage, sample_analysis):
        sample_analysis["summary"].update({
            "errors_supported": True,
            "ds_correctable_errors": 0,
            "ds_uncorrectable_errors": 0,
        })
        storage.save_snapshot(sample_analysis)
        ts = storage.get_snapshot_list()[0]
        date = ts[:10]

        intraday = storage.get_intraday_data(date)

        assert intraday[0]["ds_correctable_errors"] == 0
        assert intraday[0]["ds_uncorrectable_errors"] == 0

    def test_snapshot_preserves_raw_mixed_counter_values_and_additive_coverage(self, storage, sample_analysis):
        sample_analysis["summary"].update(mixed_error_counter_summary())

        storage.save_snapshot(sample_analysis)
        snapshot = storage.get_latest_snapshot()

        assert snapshot["summary"]["ds_correctable_errors"] == 9900
        assert snapshot["summary"]["ds_uncorrectable_errors"] == 1100
        assert snapshot["summary"]["ds_uncorr_pct"] == 1.0
        assert snapshot["summary"]["error_counter_coverage"]["comparable_channels"] == 1

    def test_summary_trends_unwrap_aggregate_uint32_counter_wrap(self, storage):
        summaries = [
            ("2026-06-01T10:00:00Z", 4_626_495_351),
            ("2026-06-01T10:01:00Z", 332_692_254),
            ("2026-06-01T10:02:00Z", 333_958_096),
        ]
        with sqlite3.connect(storage.db_path) as conn:
            for ts, correctable_errors in summaries:
                conn.execute(
                    "INSERT INTO snapshots "
                    "(timestamp, summary_json, ds_channels_json, us_channels_json) "
                    "VALUES (?, ?, ?, ?)",
                    (
                        ts,
                        json.dumps({
                            "errors_supported": True,
                            "ds_correctable_errors": correctable_errors,
                            "ds_uncorrectable_errors": 0,
                        }),
                        "[]",
                        "[]",
                    ),
                )

        intraday = storage.get_intraday_data("2026-06-01")
        summary_range = storage.get_summary_range("2026-06-01", "2026-06-01")
        range_data = storage.get_range_data(
            "2026-06-01T10:00:00Z",
            "2026-06-01T10:02:00Z",
        )

        expected = [4_626_495_351, 4_627_659_550, 4_628_925_392]
        assert [row["ds_correctable_errors"] for row in intraday] == expected
        assert [row["ds_uncorrectable_errors"] for row in intraday] == [0, 0, 0]
        assert [row["ds_correctable_errors"] for row in summary_range] == expected
        assert [row["ds_uncorrectable_errors"] for row in summary_range] == [0, 0, 0]
        assert [row["summary"]["ds_correctable_errors"] for row in range_data] == expected
        assert [row["summary"]["ds_uncorrectable_errors"] for row in range_data] == [0, 0, 0]

    def test_range_data_uses_summary_only_for_unwrap_anchor_rows(self, storage):
        """Historical anchor rows initialize unwrap without loading channel payloads."""
        with sqlite3.connect(storage.db_path) as conn:
            conn.execute(
                "INSERT INTO snapshots "
                "(timestamp, summary_json, ds_channels_json, us_channels_json) "
                "VALUES (?, ?, ?, ?)",
                (
                    "2026-05-31T23:59:00Z",
                    json.dumps({
                        "errors_supported": True,
                        "ds_correctable_errors": 4_200_000_000,
                        "ds_uncorrectable_errors": 0,
                    }),
                    "not-json-anchor-ds",
                    "not-json-anchor-us",
                ),
            )
            conn.execute(
                "INSERT INTO snapshots "
                "(timestamp, summary_json, ds_channels_json, us_channels_json) "
                "VALUES (?, ?, ?, ?)",
                (
                    "2026-06-01T00:00:00Z",
                    json.dumps({
                        "errors_supported": True,
                        "ds_correctable_errors": 500_000_000,
                        "ds_uncorrectable_errors": 0,
                    }),
                    json.dumps([{"channel_id": 1}]),
                    json.dumps([{"channel_id": 2}]),
                ),
            )

        range_data = storage.get_range_data(
            "2026-06-01T00:00:00Z",
            "2026-06-01T00:00:00Z",
        )

        assert len(range_data) == 1
        assert range_data[0]["timestamp"] == "2026-06-01T00:00:00Z"
        assert range_data[0]["summary"]["ds_correctable_errors"] == 4_794_967_296
        assert range_data[0]["ds_channels"] == [{"channel_id": 1}]
        assert range_data[0]["us_channels"] == [{"channel_id": 2}]

    def test_range_summaries_match_range_data_without_decoding_channels(self, storage):
        """The summary-only range keeps the counter unwrap but never parses channel payloads."""
        with sqlite3.connect(storage.db_path) as conn:
            for ts, errors, channels in (
                ("2026-05-31T23:59:00Z", 4_200_000_000, "not-json-anchor"),
                ("2026-06-01T00:00:00Z", 500_000_000, "not-json-visible"),
                ("2026-06-01T00:15:00Z", 500_000_100, "not-json-visible"),
            ):
                conn.execute(
                    "INSERT INTO snapshots (timestamp, summary_json, ds_channels_json, us_channels_json) VALUES (?, ?, ?, ?)",
                    (ts, json.dumps({"errors_supported": True, "ds_correctable_errors": errors, "ds_uncorrectable_errors": 0}),
                     channels, channels),
                )

        rows = storage.get_range_summaries("2026-06-01T00:00:00Z", "2026-06-01T00:15:00Z")

        assert [row["timestamp"] for row in rows] == ["2026-06-01T00:00:00Z", "2026-06-01T00:15:00Z"]
        assert [row["summary"]["ds_correctable_errors"] for row in rows] == [4_794_967_296, 4_794_967_396]
        assert all(set(row) == {"timestamp", "summary"} for row in rows)

    def test_range_coverage_matches_the_range_without_loading_it(self, storage):
        """Coverage counts the same inclusive window as get_range_data and reports its latest snapshot."""
        with sqlite3.connect(storage.db_path) as conn:
            for timestamp in ["2026-05-31T23:59:59Z", "2026-06-01T00:00:00Z", "2026-06-01T12:00:00Z",
                              "2026-06-02T00:00:00Z", "2026-06-02T00:00:01Z"]:
                conn.execute(
                    "INSERT INTO snapshots (timestamp, summary_json, ds_channels_json, us_channels_json) VALUES (?, ?, ?, ?)",
                    (timestamp, json.dumps({"health": "good"}), "[]", "[]"),
                )

        start, end = "2026-06-01T00:00:00Z", "2026-06-02T00:00:00Z"
        assert storage.get_range_coverage(start, end) == (len(storage.get_range_data(start, end)), end)
        assert storage.get_range_coverage(start, end) == (3, "2026-06-02T00:00:00Z")
        assert storage.get_range_coverage("2026-07-01T00:00:00Z", "2026-07-02T00:00:00Z") == (0, None)

    def test_range_data_includes_snapshots_exactly_on_both_bounds(self, storage):
        """Exact report windows retain snapshots at both inclusive boundaries."""
        with sqlite3.connect(storage.db_path) as conn:
            for timestamp, channel_id in [
                ("2026-06-01T00:00:00Z", 1),
                ("2026-06-01T12:00:00Z", 2),
                ("2026-06-02T00:00:00Z", 3),
            ]:
                conn.execute(
                    "INSERT INTO snapshots "
                    "(timestamp, summary_json, ds_channels_json, us_channels_json) "
                    "VALUES (?, ?, ?, ?)",
                    (
                        timestamp,
                        json.dumps({"health": "good", "errors_supported": False}),
                        json.dumps([{"channel_id": channel_id}]),
                        "[]",
                    ),
                )

        rows = storage.get_range_data(
            "2026-06-01T00:00:00Z",
            "2026-06-02T00:00:00Z",
        )

        assert [row["timestamp"] for row in rows] == [
            "2026-06-01T00:00:00Z",
            "2026-06-01T12:00:00Z",
            "2026-06-02T00:00:00Z",
        ]
        assert [row["ds_channels"][0]["channel_id"] for row in rows] == [1, 2, 3]

    def test_empty_storage(self, storage):
        assert storage.get_snapshot_list() == []

    def test_unlimited_retention(self, tmp_path, sample_analysis):
        """max_days=0 should keep all snapshots (no cleanup)."""
        db_path = str(tmp_path / "unlimited.db")
        s = SnapshotStorage(db_path, max_days=0)
        s.save_snapshot(sample_analysis)
        s.save_snapshot(sample_analysis)
        assert len(s.get_snapshot_list()) == 2

    def test_cleanup_preserves_snapshots_and_events_inside_incident_windows(self, tmp_path):
        db_path = str(tmp_path / "retention.db")
        storage = SnapshotStorage(db_path, max_days=1)
        summary = json.dumps({"health": "good", "errors_supported": False})
        channels = json.dumps([])
        with sqlite3.connect(db_path) as conn:
            conn.execute(
                "CREATE TABLE incidents ("
                "id INTEGER PRIMARY KEY AUTOINCREMENT, "
                "name TEXT NOT NULL, "
                "status TEXT NOT NULL DEFAULT 'open', "
                "start_date TEXT, "
                "end_date TEXT, "
                "created_at TEXT NOT NULL, "
                "updated_at TEXT NOT NULL, "
                "is_demo INTEGER NOT NULL DEFAULT 0"
                ")"
            )
            conn.execute(
                "INSERT INTO incidents (name, start_date, end_date, created_at, updated_at) "
                "VALUES ('Protected incident', '2020-01-01', '2020-01-02', '2020-01-01T00:00:00Z', '2020-01-01T00:00:00Z')"
            )
            for ts in ("2019-12-31T12:00:00Z", "2020-01-01T12:00:00Z"):
                conn.execute(
                    "INSERT INTO snapshots (timestamp, summary_json, ds_channels_json, us_channels_json) "
                    "VALUES (?, ?, ?, ?)",
                    (ts, summary, channels, channels),
                )
                conn.execute(
                    "INSERT INTO events (timestamp, severity, event_type, message, details) "
                    "VALUES (?, 'warning', 'error_spike', 'test', NULL)",
                    (ts,),
                )

        storage._cleanup()

        with sqlite3.connect(db_path) as conn:
            snapshots = [row[0] for row in conn.execute("SELECT timestamp FROM snapshots ORDER BY timestamp")]
            events = [row[0] for row in conn.execute("SELECT timestamp FROM events ORDER BY timestamp")]

        assert snapshots == ["2020-01-01T12:00:00Z"]
        assert events == ["2020-01-01T12:00:00Z"]

    def test_history_before_a_chosen_day_is_deleted_and_later_history_kept(self, storage):
        BqmStorage(storage.db_path)
        rows = {**_EXPIRED_ROWS, "snapshots": "INSERT INTO snapshots (timestamp, summary_json, ds_channels_json, "
                                              "us_channels_json) VALUES ('2020-01-01T00:00:00Z', '{}', '[]', '[]')"}
        with sqlite3.connect(storage.db_path) as conn:
            for statement in rows.values():
                conn.execute(statement)
                conn.execute(statement.replace("2020-01-01", "2020-01-02"))

        assert storage.delete_history_before("2020-01-02T00:00:00Z", "2020-01-02") == len(rows)

        with sqlite3.connect(storage.db_path) as conn:
            assert {table: conn.execute(f"SELECT COUNT(*) FROM {table}").fetchone()[0] for table in rows} == dict.fromkeys(rows, 1)

    @pytest.mark.parametrize(("schema", "query", "kept"), [
        pytest.param(
            "CREATE TABLE incidents (id INTEGER PRIMARY KEY, title TEXT NOT NULL, is_demo INTEGER NOT NULL DEFAULT 0);"
            "CREATE TABLE journal_entries (id INTEGER PRIMARY KEY, title TEXT NOT NULL, is_demo INTEGER NOT NULL DEFAULT 0);"
            "INSERT INTO journal_entries VALUES (1, 'demo', 1), (2, 'user', 0);",
            "SELECT id FROM journal_entries", [(2,)], id="pre-journal-tables",
        ),
        pytest.param(
            "CREATE TABLE journal_entries (entry_key INTEGER PRIMARY KEY, is_demo INTEGER);"
            "CREATE TABLE journal_attachments (id INTEGER PRIMARY KEY, entry_id INTEGER);"
            "INSERT INTO journal_entries VALUES (1, 1), (2, 0);"
            "INSERT INTO journal_attachments VALUES (2, 2);",
            "SELECT id, entry_id FROM journal_attachments", [(2, 2)], id="unknown-journal-keeps-user-attachment",
        ),
        pytest.param(
            "CREATE TABLE BQM_GRAPHS (DATE TEXT, IS_DEMO INTEGER);"
            "INSERT INTO BQM_GRAPHS VALUES ('2999-01-01', 1), ('2999-01-02', 0);",
            "SELECT date FROM bqm_graphs", [("2999-01-02",)], id="names-in-another-case",
        ),
    ])
    def test_cleanup_and_purge_handle_preserved_table_shapes(self, tmp_path, schema, query, kept):
        db_path = str(tmp_path / "preserved.db")
        with sqlite3.connect(db_path) as conn:
            conn.executescript(schema)
        storage = SnapshotStorage(db_path, max_days=1)

        storage._cleanup()

        assert storage.purge_demo_data() == 1
        with sqlite3.connect(db_path) as conn:
            assert conn.execute(query).fetchall() == kept

    @pytest.mark.parametrize("broken", _EXPIRED_ROWS)
    def test_failed_retention_step_is_logged_and_the_other_steps_still_run(self, storage, sample_analysis, caplog, broken):
        BqmStorage(storage.db_path)
        with sqlite3.connect(storage.db_path) as conn:
            for statement in _EXPIRED_ROWS.values():
                conn.execute(statement)
            conn.execute(f"DROP TABLE {broken}")
            conn.execute(f"CREATE TABLE {broken} (id INTEGER PRIMARY KEY)")

        snapshot_id = storage.save_snapshot(sample_analysis)

        assert snapshot_id and len(storage.get_snapshot_list()) == 1
        with sqlite3.connect(storage.db_path) as conn:
            assert [conn.execute(f"SELECT COUNT(*) FROM {table}").fetchone()[0] for table in _EXPIRED_ROWS if table != broken] == [0, 0, 0]
        assert "Retention cleanup of" in caplog.text and "no such column" in caplog.text
        with pytest.raises(RuntimeError, match="History cleanup failed"):  # a requested deletion must not report success
            storage.delete_history_before("2020-01-02T00:00:00Z", "2020-01-02")


_ALL_TIME = ("2000-01-01T00:00:00Z", "2099-01-01T00:00:00Z")
_DETAILS_ROWS = {
    "events": "INSERT INTO events (timestamp, severity, event_type, message, details) "
              "VALUES (?, 'info', 'x', 'm', ?)",
    "smart_capture_executions": "INSERT INTO smart_capture_executions "
                                "(created_at, trigger_type, action_type, status, details) "
                                "VALUES (?, 't', 'a', 'fired', ?)",
}


_DETAIL_PAYLOADS = (
    ("null", None, None), ("empty", "", ""), ("object", '{"a": 1}', {"a": 1}),
    ("list", "[1, 2]", [1, 2]), ("scalar", "5", 5), ("malformed", "not json", "not json"),
    ("blob_object", b'{"a": 1}', {"a": 1}), ("blob_malformed", b"not json", "not json"),
    ("blob_not_text", b"\xff", "\ufffd"),
)
_DETAIL_READERS = (
    ("get_events", "events", "get_events", (), True),
    ("get_recent_events", "events", "get_recent_events", (), True),
    ("timeline_events", "events", "get_correlation_timeline", (*_ALL_TIME, {"events"}), False),
    ("get_execution", "smart_capture_executions", "get_execution", (1,), True),
    ("get_fired_unmatched", "smart_capture_executions", "get_fired_unmatched", ("a",), True),
    ("get_executions", "smart_capture_executions", "get_executions", (), True),
    ("timeline_capture", "smart_capture_executions", "get_correlation_timeline", (*_ALL_TIME, {"capture"}), False),
)


@pytest.mark.parametrize("table, method, args, keeps_empty, stored, decoded", [
    *(pytest.param("events", "get_events", (), True, stored, decoded, id=f"get_events-{pid}")
      for pid, stored, decoded in _DETAIL_PAYLOADS),
    *(pytest.param(table, method, args, keeps_empty, stored, decoded, id=f"{rid}-{pid}")
      for rid, table, method, args, keeps_empty in _DETAIL_READERS[1:]
      # Every reader decodes through decode_details; only the timeline drops empty details.
      for pid, stored, decoded in _DETAIL_PAYLOADS[1:3] if pid == "object" or not keeps_empty),
])
def test_stored_details_decode_alike_in_every_reader(storage, table, method, args, keeps_empty, stored, decoded):
    """Readers return parsed JSON details; anything else comes back as text, never as bytes.
    The timeline leaves out empty details."""
    with storage._write() as conn:
        conn.execute(_DETAILS_ROWS[table], (utc_now(), stored))
    result = getattr(storage, method)(*args)
    row = result[0] if isinstance(result, list) else result
    if stored or keeps_empty:
        assert row["details"] == decoded
    else:
        assert "details" not in row


@pytest.mark.parametrize("column, key, stored, loaded", [
    *(("analysis_meta_json", "analysis_meta", stored, loaded) for stored, loaded in [
        (None, None), ("", None), ('{"a": 1}', {"a": 1}), ("[1]", None), ("not json", None),
    ]),
    # Both columns load through _load_json_object.
    ("raw_json", "raw_data", '{"a": 1}', {"a": 1}),
], ids=["null", "empty", "object", "list", "malformed", "raw_json-object"])
def test_snapshot_json_columns_load_as_objects_or_none(storage, column, key, stored, loaded):
    ts = "2026-06-01T10:00:00Z"
    with storage._write() as conn:
        conn.execute(
            f"INSERT INTO snapshots (timestamp, summary_json, ds_channels_json, us_channels_json, {column}) "
            "VALUES (?, '{}', '[]', '[]', ?)",
            (ts, stored),
        )
    assert storage.get_snapshot(ts)[key] == loaded
    assert storage.get_latest_snapshot()[key] == loaded


class TestBnetzStorage:
    @pytest.fixture
    def bnetz_storage(self, storage):
        return BnetzStorage(storage.db_path)

    def test_save_and_list(self, bnetz_storage, sample_bnetz_parsed):
        mid = bnetz_storage.save_bnetz_measurement(sample_bnetz_parsed, b"%PDF-fake")
        assert mid > 0
        measurements = bnetz_storage.get_bnetz_measurements()
        assert len(measurements) == 1
        assert measurements[0]["provider"] == "Vodafone"
        assert measurements[0]["verdict_download"] == "deviation"

    @pytest.mark.parametrize(("download", "upload", "verdict"), [
        ("ok", "ok", "ok"),
        ("ok", "unknown", "unknown"),  # a protocol without a statement is not "no deviation"
        ("unknown", "unknown", "unknown"),  # CSV exports carry no verdict at all
        ("unknown", "deviation", "deviation"),
    ])
    def test_overall_verdict_needs_both_directions_to_be_ok(self, bnetz_storage, sample_bnetz_parsed, download, upload, verdict):
        bnetz_storage.save_bnetz_measurement({**sample_bnetz_parsed, "verdict_download": download, "verdict_upload": upload})

        in_range = bnetz_storage.get_bnetz_in_range("2000-01-01T00:00:00", "2099-12-31T23:59:59")
        assert [bnetz_storage.get_bnetz_measurements()[0]["verdict"], bnetz_storage.get_latest_bnetz()["verdict"],
                in_range[0]["verdict"]] == [verdict] * 3

    def test_a_measurement_without_a_date_is_dated_today(self, bnetz_storage, sample_bnetz_parsed):
        bnetz_storage.save_bnetz_measurement({**sample_bnetz_parsed, "date": None})
        assert bnetz_storage.get_bnetz_measurements()[0]["date"] == datetime.now(timezone.utc).strftime("%Y-%m-%d")

    def test_list_says_which_measurements_keep_their_protocol_pdf(self, bnetz_storage, sample_bnetz_parsed):
        bnetz_storage.save_bnetz_measurement({**sample_bnetz_parsed, "date": "2025-01-01"}, b"%PDF-1")
        bnetz_storage.save_bnetz_measurement({**sample_bnetz_parsed, "date": "2025-01-02"}, None, source="upload")

        assert [m["has_pdf"] for m in bnetz_storage.get_bnetz_measurements()] == [False, True]

    def test_get_one_measurement_by_id_like_the_list(self, bnetz_storage, sample_bnetz_parsed):
        older = bnetz_storage.save_bnetz_measurement({**sample_bnetz_parsed, "date": "2025-01-01"}, b"%PDF-1")
        bnetz_storage.save_bnetz_measurement({**sample_bnetz_parsed, "date": "2025-01-02"})

        listed = next(m for m in bnetz_storage.get_bnetz_measurements() if m["id"] == older)
        assert bnetz_storage.get_bnetz_measurement(older) == listed
        assert bnetz_storage.get_bnetz_measurement(9999) is None

    def test_get_pdf(self, bnetz_storage, sample_bnetz_parsed):
        mid = bnetz_storage.save_bnetz_measurement(sample_bnetz_parsed, b"%PDF-test-content")
        pdf = bnetz_storage.get_bnetz_pdf(mid)
        assert pdf == b"%PDF-test-content"

    def test_get_pdf_not_found(self, bnetz_storage):
        assert bnetz_storage.get_bnetz_pdf(9999) is None

    def test_delete(self, bnetz_storage, sample_bnetz_parsed):
        mid = bnetz_storage.save_bnetz_measurement(sample_bnetz_parsed, b"%PDF-fake")
        assert bnetz_storage.delete_bnetz_measurement(mid) is True
        assert bnetz_storage.get_bnetz_measurements() == []

    def test_delete_not_found(self, bnetz_storage):
        assert bnetz_storage.delete_bnetz_measurement(9999) is False

    def test_get_latest(self, bnetz_storage, sample_bnetz_parsed):
        bnetz_storage.save_bnetz_measurement(sample_bnetz_parsed, b"%PDF-1")
        latest = bnetz_storage.get_latest_bnetz()
        assert latest is not None
        assert latest["provider"] == "Vodafone"

    def test_unmeasured_direction_stays_missing(self, bnetz_storage, sample_bnetz_parsed):
        bnetz_storage.save_bnetz_measurement({**sample_bnetz_parsed, "upload_measured_avg": None})
        rows = [bnetz_storage.get_bnetz_measurements()[0], bnetz_storage.get_latest_bnetz(),
                *bnetz_storage.get_bnetz_in_range("2000-01-01T00:00:00", "2099-12-31T23:59:59")]
        assert [row["upload_measured_avg"] for row in rows] == [None] * 3

    def test_get_latest_empty(self, bnetz_storage):
        assert bnetz_storage.get_latest_bnetz() is None

    def test_in_range(self, bnetz_storage, sample_bnetz_parsed):
        bnetz_storage.save_bnetz_measurement(sample_bnetz_parsed, b"%PDF-1")
        results = bnetz_storage.get_bnetz_in_range("2000-01-01T00:00:00", "2099-12-31T23:59:59")
        assert len(results) == 1

    def test_correlation_includes_bnetz(self, storage, bnetz_storage, sample_bnetz_parsed):
        bnetz_storage.save_bnetz_measurement(sample_bnetz_parsed, b"%PDF-1")
        timeline = storage.get_correlation_timeline(
            "2000-01-01T00:00:00", "2099-12-31T23:59:59", sources={"bnetz"}
        )
        assert len(timeline) == 1
        assert timeline[0]["source"] == "bnetz"


class TestSignalSummary:
    def test_window_projection_parity_and_bounded_decode(self, storage, monkeypatch):
        monkeypatch.setattr(snapshot_module, 'utc_cutoff', lambda **kw: (
            '2026-09-05T12:00:00Z' if kw['hours'] == 24 else '2026-06-06T12:00:00Z'
        ))
        visible = [
            ('2026-09-05T12:00:00Z', {'ds_power_avg': 0, 'us_power_avg': 42, 'ds_snr_avg': 38}),
            ('2026-09-06T00:00:00Z', {'ds_power_avg': None, 'ds_snr_avg': 37}),
            ('2026-09-06T01:00:00Z', {}),
        ]
        def insert(rows):
            with sqlite3.connect(storage.db_path) as conn:
                conn.executemany(
                    'INSERT INTO snapshots (timestamp, summary_json, ds_channels_json, us_channels_json) VALUES (?, ?, ?, ?)',
                    [(ts, json.dumps({**s, 'unneeded': ['large'] * 100}), '[]', '[]') for ts, s in rows],
                )
        insert(reversed(visible))
        expected = [{'timestamp': ts, **{k: s.get(k) for k in ('ds_power_avg', 'us_power_avg', 'ds_snr_avg')}} for ts, s in visible]
        assert storage.get_signal_summary_since(24) == expected
        insert([('2026-06-07T00:00:00Z', {'ds_power_avg': 999})] * 500)
        legacy = storage.get_summary_since(24)
        assert [{k: row.get(k) for k in expected[0]} for row in legacy] == expected
        loads = json.loads
        decoded = []
        def track(value, *args, **kwargs):
            decoded.append(value)
            return loads(value, *args, **kwargs)
        monkeypatch.setattr(snapshot_module.json, 'loads', track)
        # Count rows materialized by SQLite as well as Python JSON decoding.
        # This catches a wide SQL projection followed by a Python time filter.
        from contextlib import contextmanager
        read = storage._read
        materialized = []
        @contextmanager
        def tracked_read():
            with read() as conn:
                factory = conn.row_factory
                def row_factory(cursor, row):
                    materialized.append(row)
                    return factory(cursor, row)
                conn.row_factory = row_factory
                yield conn
        monkeypatch.setattr(storage, '_read', tracked_read)
        assert storage.get_signal_summary_since(24) == expected
        assert len(materialized) == len(visible)
        assert len(decoded) <= len(visible)
        assert all('999' not in value for value in decoded)

    def test_summary_queries_keep_rows_older_than_the_unwrap_anchor(self, storage):
        now = datetime.now(timezone.utc).replace(microsecond=0)
        fmt = "%Y-%m-%dT%H:%M:%SZ"
        old_ts = (now - timedelta(days=150)).strftime(fmt)
        new_ts = (now - timedelta(days=1)).strftime(fmt)
        with sqlite3.connect(storage.db_path) as conn:
            conn.executemany(
                'INSERT INTO snapshots (timestamp, summary_json, ds_channels_json, us_channels_json) VALUES (?, ?, ?, ?)',
                [(ts, json.dumps({'ds_power_avg': 1.0}), '[]', '[]') for ts in (old_ts, new_ts)],
            )
        start = (now - timedelta(days=200)).strftime(fmt)
        end = now.strftime(fmt)

        assert [r['timestamp'] for r in storage.get_summary_since(200 * 24)] == [old_ts, new_ts]
        assert [r['timestamp'] for r in storage.get_summary_between(start, end)] == [old_ts, new_ts]
        range_rows = storage.get_summary_range(start[:10], end[:10])
        assert [r['timestamp'] for r in range_rows] == [old_ts, new_ts]
