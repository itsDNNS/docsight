import builtins
from unittest.mock import MagicMock, Mock, patch

import pytest

from app import web_auth
from app.runtime import current_runtime


class FakeCoreStorage:
    db_path = ":memory:"

    def __init__(self):
        self.coverage_queries = 0
        self.timeline_sources = None

    def get_range_coverage(self, start_ts, end_ts):
        self.coverage_queries += 1
        return 1, end_ts

    def get_range_data(self, start_ts, end_ts):
        raise AssertionError("the checklist must not load full snapshots")

    def get_correlation_timeline(self, start_ts, end_ts, sources=None):
        self.requested_range = (start_ts, end_ts)
        self.timeline_sources = sources
        rows = [
            {"timestamp": end_ts, "source": "modem", "health": "critical"},
            {"timestamp": end_ts, "source": "event", "severity": "critical"},
        ]
        if sources is None:
            return rows
        return [row for row in rows if row["source"] != "modem"]


class TestEvidenceChecklistApi:
    def test_checklist_counts_snapshots_once_without_loading_them_and_skips_modem_timeline(self, route_app):
        from app.modules.evidence import routes

        core = FakeCoreStorage()
        config = Mock()
        config.get.side_effect = lambda key, default=None: {"modem_type": "fritzbox"}.get(key, default)
        config.is_speedtest_configured.return_value = False
        config.is_bqm_configured.return_value = False
        config.is_demo_mode.return_value = False

        with route_app.test_request_context(
            "/api/evidence/checklist?from=2026-06-10T18:00:00Z&to=2026-06-10T23:00:00Z"
        ):
            with patch.object(routes.current_runtime(), "storage", core), \
                 patch.object(routes.current_runtime(), "config_manager", config), \
                 patch.object(routes, "_get_journal_entries_for_window", return_value=[]), \
                 patch.object(routes, "_get_bqm_rows", return_value=[]), \
                 patch.object(routes, "_get_connection_latency_rows", return_value=[]):
                response = getattr(routes.api_evidence_checklist, "__wrapped__")()

        assert core.coverage_queries == 1
        assert core.timeline_sources is not None
        assert "modem" not in core.timeline_sources
        signal = next(item for item in response.get_json()["items"] if item["key"] == "signal")
        assert signal["count"] == 1
        assert signal["status"] == "present"

    def test_requires_incident_or_time_range(self, route_app):
        from app.modules.evidence import routes

        with route_app.test_request_context("/api/evidence/checklist"):
            response, status = getattr(routes.api_evidence_checklist, "__wrapped__")()

        assert status == 400
        assert response.get_json()["error"] == "incident_id or from/to required"

    def test_rejects_mixed_incident_and_time_range(self, route_app):
        from app.modules.evidence import routes

        with route_app.test_request_context("/api/evidence/checklist?incident_id=7&from=2026-06-10T18:00:00Z&to=2026-06-10T23:00:00Z"):
            response, status = getattr(routes.api_evidence_checklist, "__wrapped__")()

        assert status == 400
        assert response.get_json()["error"] == "choose incident_id or from/to, not both"

    def test_rejects_partial_time_range_with_specific_error(self, route_app):
        from app.modules.evidence import routes

        with route_app.test_request_context("/api/evidence/checklist?from=2026-06-10T18:00:00"):
            response, status = getattr(routes.api_evidence_checklist, "__wrapped__")()

        assert status == 400
        assert response.get_json()["error"] == "from and to required together"

    def test_endpoint_requires_auth_when_admin_password_is_set(self, monkeypatch, tmp_path, route_app):
        config = Mock()
        config.get.side_effect = lambda key, default=None: {"admin_password": "secret"}.get(key, default)
        config.data_dir = str(tmp_path)
        current_runtime().config_manager = config
        current_runtime().storage = None
        web_auth._init_auth_state()

        with route_app.test_client() as client:
            response = client.get("/api/evidence/checklist?from=2026-06-10T18:00:00Z&to=2026-06-10T23:00:00Z")

        assert response.status_code == 401
        assert response.get_json()["error"] == "Authentication required"

    def test_builds_incident_checklist_from_existing_sources(self, route_app):
        from app.modules.evidence import routes

        core = FakeCoreStorage()
        journal = Mock()
        journal.get_incident.return_value = {
            "id": 7,
            "name": "Bad evening",
            "status": "open",
            "start_date": "2026-06-10",
            "end_date": "2026-06-10",
        }
        journal.get_entries_for_export.return_value = [{"id": 1, "date": "2026-06-10", "title": "Called support"}]
        config = Mock()
        config.get.side_effect = lambda key, default=None: {"modem_type": "fritzbox"}.get(key, default)
        config.is_speedtest_configured.return_value = True
        config.is_bqm_configured.return_value = False
        config.is_demo_mode.return_value = False

        with route_app.test_request_context("/api/evidence/checklist?incident_id=7"):
            with patch.object(routes.current_runtime(), "storage", core), \
                 patch.object(routes.current_runtime(), "config_manager", config), \
                 patch.object(routes, "_get_journal_storage", return_value=journal), \
                 patch.object(routes, "_get_bqm_rows", return_value=[]), \
                 patch.object(routes, "_get_connection_latency_rows", return_value=[]), \
                 patch.object(routes, "_get_tz_name", return_value="UTC"):
                response = getattr(routes.api_evidence_checklist, "__wrapped__")()

        payload = response.get_json()
        assert payload["window"]["kind"] == "incident"
        assert payload["window"]["incident_id"] == 7
        assert payload["window"]["label"] == "Bad evening"
        assert payload["summary"]["present"] >= 2
        items = {item["key"]: item for item in payload["items"]}
        assert items["signal"]["status"] == "present"
        assert items["events"]["status"] == "present"
        assert items["journal"]["status"] == "present"
        assert items["latency"]["status"] == "optional"

    def test_generic_router_marks_docsis_evidence_not_applicable(self, route_app):
        from app.modules.evidence import routes

        core = FakeCoreStorage()
        config = Mock()
        config.get.side_effect = lambda key, default=None: {"modem_type": "generic"}.get(key, default)
        config.is_speedtest_configured.return_value = False
        config.is_bqm_configured.return_value = False
        config.is_demo_mode.return_value = False

        with route_app.test_request_context("/api/evidence/checklist?from=2026-06-10T18:00:00Z&to=2026-06-10T23:00:00Z"):
            with patch.object(routes.current_runtime(), "storage", core), \
                 patch.object(routes.current_runtime(), "config_manager", config), \
                 patch.object(routes, "_get_journal_entries_for_window", return_value=[]), \
                 patch.object(routes, "_get_bqm_rows", return_value=[]), \
                 patch.object(routes, "_get_connection_latency_rows", return_value=[]):
                response = getattr(routes.api_evidence_checklist, "__wrapped__")()

        items = {item["key"]: item for item in response.get_json()["items"]}
        assert items["signal"]["status"] == "not_applicable"
        assert items["events"]["status"] == "not_applicable"

    def test_manual_range_includes_connection_monitor_latency(self, route_app):
        from app.modules.evidence import routes

        core = FakeCoreStorage()
        config = Mock()
        config.get.side_effect = lambda key, default=None: {
            "modem_type": "fritzbox",
            "connection_monitor_enabled": True,
        }.get(key, default)
        config.is_speedtest_configured.return_value = False
        config.is_bqm_configured.return_value = False
        config.is_demo_mode.return_value = False

        with route_app.test_request_context("/api/evidence/checklist?from=2026-06-10T18:00:00Z&to=2026-06-10T23:00:00Z"):
            with patch.object(routes.current_runtime(), "storage", core), \
                 patch.object(routes.current_runtime(), "config_manager", config), \
                 patch.object(routes, "_get_journal_entries_for_window", return_value=[]), \
                 patch.object(routes, "_get_bqm_rows", return_value=[]), \
                 patch.object(routes, "_get_connection_latency_rows", return_value=[
                     {"timestamp": "2026-06-10T22:40:00Z", "avg_latency_ms": 18.0}
                 ]):
                response = getattr(routes.api_evidence_checklist, "__wrapped__")()

        items = {item["key"]: item for item in response.get_json()["items"]}
        assert items["latency"]["status"] == "present"
        assert items["latency"]["action"] == {"view": "connection-monitor"}
        assert items["latency"]["sources"][0]["key"] == "connection_monitor"
        assert items["latency"]["sources"][0]["status"] == "present"
        assert items["latency"]["sources"][1]["key"] == "bqm"
        assert items["latency"]["sources"][1]["status"] == "optional"

    def test_connection_monitor_latency_rows_read_connection_monitor_database(self, tmp_path, monkeypatch, route_app):
        from app.modules.connection_monitor.storage import ConnectionMonitorStorage
        from app.modules.evidence import routes

        monkeypatch.setattr(current_runtime(), "config_manager", MagicMock(data_dir=str(tmp_path)))
        storage = ConnectionMonitorStorage(str(tmp_path / "connection_monitor.db"))
        target_id = storage.create_target("Router", "192.0.2.1")
        storage.save_samples([
            {"target_id": target_id, "timestamp": 1781114400.0, "latency_ms": 18.5, "timeout": False, "probe_method": "tcp"},
            {"target_id": target_id, "timestamp": 1781118000.0, "latency_ms": 22.0, "timeout": False, "probe_method": "tcp"},
        ])

        rows = routes._get_connection_latency_rows("2026-06-10T18:00:00Z", "2026-06-10T20:00:00Z")

        assert rows == [{
            "timestamp": "2026-06-10T19:00:00Z",
            "sample_count": 2,
            "latency_count": 2,
            "avg_latency_ms": 20.25,
            "source": "connection_monitor",
            "tier": "raw",
        }]

    def test_manual_range_converts_datetime_local_with_configured_timezone(self, route_app):
        from app.modules.evidence import routes

        core = FakeCoreStorage()
        config = Mock()
        config.get.side_effect = lambda key, default=None: {"modem_type": "fritzbox"}.get(key, default)
        config.is_speedtest_configured.return_value = False
        config.is_bqm_configured.return_value = False
        config.is_demo_mode.return_value = False

        with route_app.test_request_context("/api/evidence/checklist?from=2026-06-10T19:00:00&to=2026-06-10T23:00:00"):
            with patch.object(routes.current_runtime(), "storage", core), \
                 patch.object(routes.current_runtime(), "config_manager", config), \
                 patch.object(routes, "_get_journal_entries_for_window", return_value=[]), \
                 patch.object(routes, "_get_bqm_rows", return_value=[]), \
                 patch.object(routes, "_get_connection_latency_rows", return_value=[]), \
                 patch.object(routes, "_get_tz_name", return_value="Europe/Berlin"):
                response = getattr(routes.api_evidence_checklist, "__wrapped__")()

        payload = response.get_json()
        assert payload["window"]["from"] == "2026-06-10T17:00:00Z"
        assert payload["window"]["to"] == "2026-06-10T21:00:00Z"
        assert core.requested_range == ("2026-06-10T17:00:00Z", "2026-06-10T21:00:00Z")

    def test_manual_range_accepts_explicit_offset_timestamps(self, route_app):
        from app.modules.evidence import routes

        core = FakeCoreStorage()
        config = Mock()
        config.get.side_effect = lambda key, default=None: {"modem_type": "fritzbox"}.get(key, default)
        config.is_speedtest_configured.return_value = False
        config.is_bqm_configured.return_value = False
        config.is_demo_mode.return_value = False

        with route_app.test_request_context("/api/evidence/checklist?from=2026-06-10T19:00:00%2B02:00&to=2026-06-10T23:00:00%2B02:00"):
            with patch.object(routes.current_runtime(), "storage", core), \
                 patch.object(routes.current_runtime(), "config_manager", config), \
                 patch.object(routes, "_get_journal_entries_for_window", return_value=[]), \
                 patch.object(routes, "_get_bqm_rows", return_value=[]), \
                 patch.object(routes, "_get_connection_latency_rows", return_value=[]), \
                 patch.object(routes, "_get_tz_name", return_value="Europe/Berlin"):
                response = getattr(routes.api_evidence_checklist, "__wrapped__")()

        payload = response.get_json()
        assert payload["window"]["from"] == "2026-06-10T17:00:00Z"
        assert payload["window"]["to"] == "2026-06-10T21:00:00Z"
        assert core.requested_range == ("2026-06-10T17:00:00Z", "2026-06-10T21:00:00Z")

    def test_invalid_incident_id_returns_specific_client_error(self, route_app):
        from app.modules.evidence import routes

        for value in ("abc", "0", "-1"):
            with route_app.test_request_context(f"/api/evidence/checklist?incident_id={value}"):
                response, status = getattr(routes.api_evidence_checklist, "__wrapped__")()

            assert status == 400
            assert response.get_json()["error"] == "incident_id must be a positive integer"

    def test_journal_window_uses_configured_local_dates_from_normalized_window(self, tmp_path):
        from app.modules.journal.storage import JournalStorage
        from app.modules.evidence import routes

        journal = JournalStorage(str(tmp_path / "docsight.db"))
        journal.save_entry("2026-06-10", "Previous local day", "outside")
        journal.save_entry("2026-06-11", "Selected local day", "inside")

        with patch.object(routes, "_get_tz_name", return_value="Europe/Berlin"), \
             patch.object(routes, "_get_journal_storage", return_value=journal):
            rows = routes._get_journal_entries_for_window(
                "2026-06-10T23:30:00Z",
                "2026-06-11T00:30:00Z",
            )

        assert [row["title"] for row in rows] == ["Selected local day"]
        assert "attachment_count" not in rows[0]

    def test_journal_window_falls_back_to_utc_when_configured_timezone_is_invalid(self, tmp_path):
        from app.modules.journal.storage import JournalStorage
        from app.modules.evidence import routes

        journal = JournalStorage(str(tmp_path / "docsight.db"))
        journal.save_entry("2026-06-10", "UTC day", "inside")

        with patch.object(routes, "_get_tz_name", return_value="Invalid/Timezone"), \
             patch.object(routes, "_get_journal_storage", return_value=journal):
            rows = routes._get_journal_entries_for_window(
                "2026-06-10T22:30:00Z",
                "2026-06-10T23:00:00Z",
            )

        assert [row["title"] for row in rows] == ["UTC day"]

    def test_bqm_rows_filter_to_exact_utc_window_after_local_date_fetch(self, tmp_path):
        from app.modules.bqm.storage import BqmStorage
        from app.modules.evidence import routes

        db_path = str(tmp_path / "docsight.db")
        storage = BqmStorage(db_path, "Europe/Berlin")
        storage.store_csv_data([
            {"timestamp": "2026-06-10T21:30:00Z", "date": "2026-06-10", "sent_polls": 10, "lost_polls": 0, "latency_min_ms": 10, "latency_avg_ms": 20, "latency_max_ms": 30, "score": 100},
            {"timestamp": "2026-06-10T22:30:00Z", "date": "2026-06-11", "sent_polls": 10, "lost_polls": 0, "latency_min_ms": 11, "latency_avg_ms": 21, "latency_max_ms": 31, "score": 100},
            {"timestamp": "2026-06-10T23:30:00Z", "date": "2026-06-11", "sent_polls": 10, "lost_polls": 0, "latency_min_ms": 12, "latency_avg_ms": 22, "latency_max_ms": 32, "score": 100},
        ])

        with patch.object(routes, "_get_tz_name", return_value="Europe/Berlin"):
            rows = routes._get_bqm_rows(
                db_path,
                "2026-06-10T22:00:00Z",
                "2026-06-10T23:00:00Z",
            )

        assert [row["timestamp"] for row in rows] == ["2026-06-10T22:30:00Z"]

    @pytest.mark.parametrize(("start_ts", "end_ts", "kept"), [
        ("2026-06-10T22:00:00Z", "2026-06-10T23:00:00Z", ["2026-06-10T22:30:00Z"]),
        # Imported CSV timestamps are stored verbatim; every "Z" in them reads as UTC.
        ("2026-06-09T23:00:00Z", "2026-06-10T01:00:00Z", ["2026-06-10Z"]),
    ])
    def test_bqm_rows_skip_malformed_timestamps_without_marking_source_unavailable(self, tmp_path, start_ts, end_ts, kept):
        from app.modules.bqm.storage import BqmStorage
        from app.modules.evidence import routes

        def fake_rows(self, start_date, end_date):
            return [
                {"timestamp": timestamp, "sent_polls": 10}
                for timestamp in ("not-a-timestamp", "2026-06-10T22:30:00Z", "2026-06-10T23:30:00Z",
                                  "2026-06-10Z", "2026-06-10Z00:30:00Z")
            ]

        with patch.object(routes, "_get_tz_name", return_value="Europe/Berlin"), \
             patch.object(BqmStorage, "get_data_for_range", fake_rows):
            rows = routes._get_bqm_rows(str(tmp_path / "docsight.db"), start_ts, end_ts)

        assert [row["timestamp"] for row in rows] == kept

    def test_bqm_rows_return_unavailable_sentinel_on_storage_error(self, tmp_path):
        from app.modules.evidence import routes

        with patch.object(routes, "_get_tz_name", return_value="Europe/Berlin"):
            rows = routes._get_bqm_rows(
                str(tmp_path / "missing" / "docsight.db"),
                "2026-06-10T22:00:00Z",
                "2026-06-10T23:00:00Z",
            )

        assert rows is None

    def test_bqm_rows_return_unavailable_sentinel_when_bqm_module_is_missing(self, tmp_path):
        from app.modules.evidence import routes

        real_import = builtins.__import__

        def guarded_import(name, globals=None, locals=None, fromlist=(), level=0):
            if name == "app.modules.bqm.storage":
                raise ImportError("BQM module unavailable")
            return real_import(name, globals, locals, fromlist, level)

        with patch.object(builtins, "__import__", side_effect=guarded_import):
            rows = routes._get_bqm_rows(
                str(tmp_path / "docsight.db"),
                "2026-06-10T22:00:00Z",
                "2026-06-10T23:00:00Z",
            )

        assert rows is None

    def test_manual_range_rejects_malformed_timestamp_with_specific_error(self, route_app):
        from app.modules.evidence import routes

        core = FakeCoreStorage()
        config = Mock()
        config.get.side_effect = lambda key, default=None: {"modem_type": "fritzbox"}.get(key, default)
        config.is_speedtest_configured.return_value = False
        config.is_bqm_configured.return_value = False
        config.is_demo_mode.return_value = False

        with route_app.test_request_context("/api/evidence/checklist?from=not-a-date&to=2026-06-10T23:00:00Z"):
            with patch.object(routes.current_runtime(), "storage", core), \
                 patch.object(routes.current_runtime(), "config_manager", config), \
                 patch.object(routes, "_get_tz_name", return_value="Europe/Berlin"):
                response, status = getattr(routes.api_evidence_checklist, "__wrapped__")()

        assert status == 400
        assert response.get_json()["error"] == "from/to must be valid ISO timestamps"

    def test_incident_without_start_date_returns_generic_error(self, route_app):
        from app.modules.evidence import routes

        core = FakeCoreStorage()
        journal = Mock()
        journal.get_incident.return_value = {"id": 7, "name": "Bad evening"}

        with route_app.test_request_context("/api/evidence/checklist?incident_id=7"):
            with patch.object(routes.current_runtime(), "storage", core), \
                 patch.object(routes, "_get_journal_storage", return_value=journal):
                response, status = getattr(routes.api_evidence_checklist, "__wrapped__")()

        assert status == 400
        assert response.get_json()["error"] == "incident has no usable date range"
