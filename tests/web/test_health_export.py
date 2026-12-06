"""Tests for health, export, and state reset endpoints."""

import json
from unittest.mock import Mock, patch

import pytest
from app.runtime import current_runtime

class TestHealthEndpoint:
    def test_health_waiting(self, client):
        current_runtime().update_state(analysis=None)
        # Reset state
        current_runtime().reset_modem_state()
        resp = client.get("/health")
        assert resp.status_code == 200
        assert resp.get_json()["docsis_health"] == "waiting"

    def test_health_ok(self, client, sample_analysis):
        current_runtime().update_state(analysis=sample_analysis)
        resp = client.get("/health")
        assert resp.status_code == 200
        data = json.loads(resp.data)
        assert data["status"] == "ok"
        assert data["docsis_health"] == "good"

    def test_reset_modem_state_clears_stale_dashboard_data(self, client, sample_analysis):
        current_runtime().update_state(
            analysis=sample_analysis,
            device_info={"model": "Generic Router"},
            connection_info={"connection_type": "generic"},
            speedtest_latest={"download_mbps": 230.5},
        )

        current_runtime().reset_modem_state()
        state = current_runtime().get_state()

        assert state["analysis"] is None
        assert state["device_info"] is None
        assert state["connection_info"] is None
        assert state["last_update"] is None
        assert state["error"] is None
        assert state["speedtest_latest"] == {"download_mbps": 230.5}


class TestExportEndpoint:
    @pytest.mark.parametrize("mode,hours,limit", [("full", 48, 10), ("update", 6, 3)])
    def test_export_keeps_speedtests_without_inferred_modem_health(
        self, client, sample_analysis, mode, hours, limit, tmp_path
    ):
        current_runtime().update_state(analysis=sample_analysis)
        storage = Mock(db_path=str(tmp_path / "unused.db"))
        storage.get_recent_events.return_value = []
        # This snapshot is within the old two-hour matching window, but cannot
        # establish modem health at the time of the speedtest.
        storage.get_closest_snapshot.return_value = {
            "timestamp": "2026-09-07T11:30:00Z",
            "summary": {"health": "critical"},
        }
        current_runtime().storage = storage
        with patch("app.blueprints.data_bp.SpeedtestStorage") as speedtests, patch(
            "app.blueprints.data_bp.JournalStorage"
        ) as journal:
            speedtests.return_value.get_recent_speedtests.return_value = [{
                "timestamp": "2026-09-07T10:00:00Z",
                "download_human": "250 Mbps",
                "upload_human": "25 Mbps",
                "ping_ms": 12,
            }]
            journal.return_value.get_active_entries.return_value = []

            response = client.get(f"/api/export?mode={mode}")

            assert response.status_code == 200
            report = response.get_json()["text"]
            assert "2026-09-07T10:00:00Z | 250 Mbps | 25 Mbps | 12 ms" in report
            assert "## Downstream Channels" in report
            assert "## Reference Values" in report
            assert "Cross-Source Correlation" not in report
            assert "2026-09-07T11:30:00Z" not in report
            storage.get_closest_snapshot.assert_not_called()
            storage.get_recent_events.assert_called_once_with(hours=hours)
            speedtests.return_value.get_recent_speedtests.assert_called_once_with(limit=limit)

    def test_export_reference_values_name_no_critical_lower_upstream_bound(self, client, sample_analysis, tmp_path):
        current_runtime().update_state(analysis=sample_analysis)
        storage = Mock(db_path=str(tmp_path / "unused.db"))
        storage.get_recent_events.return_value = []
        current_runtime().storage = storage
        with patch("app.blueprints.data_bp.SpeedtestStorage") as speedtests, patch(
            "app.blueprints.data_bp.JournalStorage"
        ) as journal:
            speedtests.return_value.get_recent_speedtests.return_value = []
            journal.return_value.get_active_entries.return_value = []
            report = client.get("/api/export").get_json()["text"]

        upstream = report.split("### Upstream Power (dBmV)", 1)[1].split("### SNR", 1)[0]
        assert "| sc_qam | 41.1 to 47.0 | 37.1 to 51.0 | > 53.0 |" in upstream
        assert "| ofdma | 17.0 to 47.0 | 17.0 to 48.0 | > 50.0 |" in upstream
        assert "Low upstream power on its own is rated at most marginal" in upstream
        assert "Low OFDMA upstream power is not rated" in upstream
        assert "| 256QAM | -4.0 to 13.0 | -6.0 to 15.0 | < -8.0 or > 16.0 |" in report

    @pytest.mark.parametrize("label, cell", [
        ("Lab \\| A", "Lab \\\\\\| A"),
        ("Lab \\\\| A", "Lab \\\\\\\\\\| A"),
        ("C:\\lab", "C:\\lab"),
    ])
    def test_export_keeps_backslashes_before_pipes_distinct(self, client, sample_analysis, label, cell, tmp_path):
        """A pipe escape must not swallow a backslash the label already had (#1106).

        GFM keeps ``\\|`` as one cell either way but renders it as ``|``, so the
        backslashes before a pipe are escaped too. Other backslashes stay as they are.
        """
        current_runtime().update_state(analysis=sample_analysis)
        storage = Mock(db_path=str(tmp_path / "unused.db"))
        storage.get_recent_events.return_value = [{
            "timestamp": "2026-11-11T10:00:00Z", "severity": "critical",
            "event_type": "cm_target_unreachable", "message": f"Target {label} unreachable",
        }]
        current_runtime().storage = storage

        report = client.get("/api/export?mode=update").get_json()["text"]

        rows = [line for line in report.splitlines() if "cm_target_unreachable" in line]
        assert rows == [f"| 2026-11-11T10:00:00Z | critical | cm_target_unreachable | Target {cell} unreachable |"]

    def test_export_keeps_user_text_in_one_event_table_cell(self, client, sample_analysis, tmp_path):
        """Target labels in event messages (#1106) must not split the Markdown table."""
        current_runtime().update_state(analysis=sample_analysis)
        storage = Mock(db_path=str(tmp_path / "unused.db"))
        storage.get_recent_events.return_value = [{
            "timestamp": "2026-11-11T10:00:00Z", "severity": "critical",
            "event_type": "cm_target_unreachable",
            "message": "Target Lab | A\r\nB (192.0.2.1) unreachable (5 consecutive timeouts)",
        }]
        current_runtime().storage = storage

        report = client.get("/api/export?mode=update").get_json()["text"]

        rows = [line for line in report.splitlines() if "cm_target_unreachable" in line]
        assert rows == [
            "| 2026-11-11T10:00:00Z | critical | cm_target_unreachable "
            "| Target Lab \\| A B (192.0.2.1) unreachable (5 consecutive timeouts) |"
        ]

    def test_export_labels_detected_speed_and_error_counts(self, client, sample_analysis):
        current_runtime().update_state(
            analysis=sample_analysis,
            connection_info={"max_downstream_kbps": 250000, "max_upstream_kbps": 50000},
        )

        report = client.get("/api/export").get_json()["text"]

        assert "**Modem-reported connection speed**: 250/50 Mbit/s" in report
        assert "**Tariff**" not in report
        assert "| DS Uncorrectable Errors | 56 |" in report
        assert "do not infer error rates without a measurement interval and denominator" in report

    def test_export_with_unknown_connection_speeds_leaves_them_out(self, client, sample_analysis):
        current_runtime().update_state(
            analysis=sample_analysis,
            connection_info={"max_downstream_kbps": None, "max_upstream_kbps": None},
        )

        response = client.get("/api/export")

        assert response.status_code == 200
        assert "Modem-reported connection speed" not in response.get_json()["text"]

    def test_export_no_data(self, client):
        current_runtime().reset_modem_state()
        resp = client.get("/api/export")
        assert resp.status_code == 404

    def test_export_returns_markdown(self, client, sample_analysis):
        current_runtime().update_state(analysis=sample_analysis)
        resp = client.get("/api/export")
        assert resp.status_code == 200
        data = json.loads(resp.data)
        assert "DOCSight" in data["text"]
        assert "DOCSIS" in data["text"]
        assert "Vodafone" in data["text"]

    def test_export_shows_unreported_values_as_not_available(self, client, sample_analysis):
        sample_analysis["summary"].update({
            "errors_supported": False,
            "ds_correctable_errors": None,
            "ds_uncorrectable_errors": None,
            **dict.fromkeys(("ds_power_min", "ds_power_avg", "ds_power_max", "ds_snr_min", "ds_snr_avg",
                             "us_power_min", "us_power_avg", "us_power_max")),
        })
        sample_analysis["ds_channels"][0].update(power=None, snr=None)
        sample_analysis["us_channels"][0]["power"] = None
        current_runtime().update_state(analysis=sample_analysis)

        resp = client.get("/api/export")

        assert resp.status_code == 200
        data = json.loads(resp.data)
        assert "| DS Correctable Errors | N/A |" in data["text"]
        assert "| DS Uncorrectable Errors | N/A |" in data["text"]
        assert "| DS Power (Min/Avg/Max) | N/A / N/A / N/A dBmV |" in data["text"]
        assert "| DS SNR (Min/Avg) | N/A / N/A dB |" in data["text"]
        assert "| US Power (Min/Avg/Max) | N/A / N/A / N/A dBmV |" in data["text"]
        assert "| 1 | 602 MHz | N/A | N/A | 256QAM |" in data["text"]
        assert "| 1 | 37 MHz | N/A | 64QAM |" in data["text"]
        assert "None" not in data["text"]
        assert "DOCSight" in data["text"]
        assert "DOCSIS" in data["text"]
        assert "Vodafone" in data["text"]

    def test_export_reference_values_name_the_active_threshold_profile(self, client, sample_analysis, tmp_path):
        from app.threshold_profiles import BUILTIN_THRESHOLD_PROFILES
        from tests.threshold_profile_helpers import (
            registered_builtin_profiles,
            registered_community_profile,
        )

        current_runtime().update_state(analysis=sample_analysis)
        storage = Mock(db_path=str(tmp_path / "unused.db"))
        storage.get_recent_events.return_value = []
        current_runtime().storage = storage
        headings = []
        with patch("app.blueprints.data_bp.SpeedtestStorage") as speedtests, patch(
            "app.blueprints.data_bp.JournalStorage"
        ) as journal:
            speedtests.return_value.get_recent_speedtests.return_value = []
            journal.return_value.get_active_entries.return_value = []
            for profile in (registered_builtin_profiles(), registered_community_profile(tmp_path)):
                with profile:
                    report = client.get("/api/export").get_json()["text"]
                headings.append(next(line for line in report.splitlines() if line.startswith("## Reference Values")))

        # The community profile has no 256QAM warning band, so the good band is tolerated.
        assert "| 256QAM | -3.0 to 10.0 | -3.0 to 10.0 | < -7.0 or > 14.0 |" in report
        assert "| 256QAM | >= 34.0 | >= 34.0 | < 30.0 |" in report
        assert headings == [
            f"## Reference Values (VFKD Thresholds {BUILTIN_THRESHOLD_PROFILES[0]['version']})",
            "## Reference Values (Strict Cable 2.3.0)",
        ]


class TestExportUnsupportedLegacyCounters:
    def test_export_treats_legacy_unsupported_zero_error_counters_as_unavailable(self):
        from app.blueprints.data_bp import _format_optional, _summary_error_count

        summary = {
            "errors_supported": False,
            "ds_correctable_errors": 0,
            "ds_uncorrectable_errors": 0,
        }

        assert _format_optional(_summary_error_count(summary, "ds_correctable_errors"), ",") == "N/A"
        assert _format_optional(_summary_error_count(summary, "ds_uncorrectable_errors"), ",") == "N/A"
