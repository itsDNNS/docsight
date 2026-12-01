"""Tests for report/comparison helpers exposed through web routes."""

import io

import pytest

from pypdf import PdfReader
from unittest.mock import Mock, patch
from app.analyzer import analyze
from app.config import ConfigManager
from app.tz import parse_utc
from app.threshold_profiles import BUILTIN_THRESHOLD_PROFILES


def _analyze_downstream_channel(*, docsis, power, quality, modulation, channel_type):
    channel = {
        "channelID": 1,
        "frequency": "602 MHz",
        "powerLevel": str(power),
        "type": channel_type,
        "modulation": modulation,
        "corrErrors": 0,
        "nonCorrErrors": 0,
    }
    channel["mer" if docsis == "3.1" else "mse"] = str(quality)
    return analyze({
        "docsis": docsis,
        "downstream": [channel],
        "upstream": [],
    })


def _add_builtin_analysis_meta(analysis):
    profile = BUILTIN_THRESHOLD_PROFILES[0]
    analysis["analysis_meta"] = {
        "threshold_profile": {"id": profile["id"], "version": profile["version"]}
    }
    return analysis


def _report_text(snapshots):
    from app.modules.reports.report import generate_report

    return "\n".join(page.extract_text() for page in
                     PdfReader(io.BytesIO(generate_report(snapshots))).pages)


class TestReportHelpers:
    @pytest.mark.parametrize("counters,correctable,uncorrectable", [
        ({}, "N/A", "N/A"),
        ({"ds_correctable_errors": 5}, "5", "N/A"),
        ({"ds_uncorrectable_errors": 7}, "N/A", "7"),
        ({"ds_correctable_errors": 0, "ds_uncorrectable_errors": None}, "0", "N/A"),
    ])
    def test_report_projects_missing_and_partial_counters(self, counters, correctable, uncorrectable):
        text = _report_text([{"summary": {"health": "good", **counters}}])
        assert f"Correctable Errors (max): {correctable}" in text
        assert f"Uncorrectable Errors (max): {uncorrectable}" in text

    def test_report_preserves_unsupported_error_counters(self):
        snapshots = [
            {"summary": {
                "errors_supported": False,
                "ds_correctable_errors": None,
                "ds_uncorrectable_errors": None,
                "health": "good",
            }},
        ]

        text = _report_text(snapshots)

        assert "Correctable Errors (max): N/A" in text
        assert "Uncorrectable Errors (max): N/A" in text

    def test_report_treats_legacy_unsupported_zeroes_as_unavailable(self):
        snapshots = [
            {"summary": {
                "errors_supported": False,
                "ds_correctable_errors": 0,
                "ds_uncorrectable_errors": 0,
                "health": "good",
            }},
        ]

        text = _report_text(snapshots)

        assert "Correctable Errors (max): N/A" in text
        assert "Uncorrectable Errors (max): N/A" in text

    def test_report_keeps_supported_zero_error_counters(self):
        snapshots = [
            {"summary": {
                "errors_supported": False,
                "ds_correctable_errors": None,
                "ds_uncorrectable_errors": None,
                "health": "good",
            }},
            {"summary": {
                "errors_supported": True,
                "ds_correctable_errors": 0,
                "ds_uncorrectable_errors": 0,
                "health": "good",
            }},
        ]

        text = _report_text(snapshots)

        assert "Correctable Errors (max): 0" in text
        assert "Uncorrectable Errors (max): 0" in text

    def test_report_count_formatter_preserves_unsupported_values(self):
        from app.modules.reports.report import _format_optional_count

        assert _format_optional_count(None) == "N/A"
        assert _format_optional_count(0) == "0"
        assert _format_optional_count(1234) == "1,234"
        # Older snapshots can hold a driver's counters as text.
        assert [_format_optional_count(value) for value in ("1234", "bad", "inf")] == ["1,234", "N/A", "N/A"]

    def test_diagnostic_notes_trust_analyzer_metric_health(self):
        from app.modules.reports.report import _aggregate_report_period

        analysis = {
            "analysis_meta": _add_builtin_analysis_meta({})["analysis_meta"],
            "ds_channels": [
                {
                    "channel_id": 1,
                    "docsis_version": "3.0",
                    "modulation": "256QAM",
                    "power": 30.0,
                    "snr": 20.0,
                    "power_health": "good",
                    "snr_health": "good",
                }
            ],
            "us_channels": [
                {
                    "channel_id": 2,
                    "docsis_version": "3.1",
                    "type": "OFDMA",
                    "profile_modulation": "64QAM",
                    "power": 55.0,
                    "power_health": "critical",
                    "health_detail": "power critical high",
                }
            ],
        }

        notes = _aggregate_report_period([analysis])[0]["diagnostic_notes"]

        assert [note["type"] for note in notes] == ["us_power_high"]
        assert notes[0]["channel_type"] == "OFDMA"

    def test_ofdm_good_analyzer_metric_health_produces_no_diagnostic_note(self):
        from app.modules.reports.report import _aggregate_report_period

        analysis = _add_builtin_analysis_meta(_analyze_downstream_channel(
            docsis="3.1",
            power=-8.2,
            quality=33.0,
            modulation="4096QAM",
            channel_type="OFDM",
        ))
        channel = analysis["ds_channels"][0]
        channel["power_health"] = "good"
        channel["snr_health"] = "good"
        assert channel["power_health"] == "good"
        assert channel["snr_health"] == "good"

        assert _aggregate_report_period([analysis])[0]["diagnostic_notes"] == []

    def test_ofdm_legacy_metric_health_fallback_uses_ofdm_thresholds(self):
        from app.modules.reports.report import _aggregate_report_period

        analysis = _add_builtin_analysis_meta(_analyze_downstream_channel(
            docsis="3.1",
            power=-8.2,
            quality=33.0,
            modulation="4096QAM",
            channel_type="OFDM",
        ))
        assert "power_health" not in analysis["ds_channels"][0]
        assert "snr_health" not in analysis["ds_channels"][0]

        assert _aggregate_report_period([analysis])[0]["diagnostic_notes"] == []

    def test_bad_ofdm_values_produce_notes_with_ofdm_limits(self):
        from app.modules.reports.report import _aggregate_report_period

        analysis = _add_builtin_analysis_meta(_analyze_downstream_channel(
            docsis="3.1",
            power=-15.1,
            quality=24.4,
            modulation="4096QAM",
            channel_type="OFDM",
        ))

        notes = _aggregate_report_period([analysis])[0]["diagnostic_notes"]

        assert [note["type"] for note in notes] == ["ds_power_low", "snr_low"]
        assert notes[0]["spec_min"] == -15.0
        assert notes[1]["spec_min"] == 24.5

    def test_sc_qam_diagnostic_thresholds_remain_unchanged(self):
        from app.modules.reports.report import _aggregate_report_period

        analysis = _add_builtin_analysis_meta(_analyze_downstream_channel(
            docsis="3.0",
            power=-8.2,
            quality=-28.9,
            modulation="256QAM",
            channel_type="SC-QAM",
        ))

        notes = _aggregate_report_period([analysis])[0]["diagnostic_notes"]

        assert [note["type"] for note in notes] == ["ds_power_low", "snr_low"]
        assert notes[0]["spec_min"] == -8.0
        assert notes[1]["spec_min"] == 29.0

    def test_ofdm_historical_minimum_uses_ofdm_warning_reference(self):
        snapshots = [{
            "summary": {"ds_snr_min": 32.0, "health": "good"},
            "ds_channels": [{
                "channel_id": 1,
                "docsis_version": "3.1",
                "type": "OFDM",
                "modulation": "4096QAM",
                "snr": 32.0,
            }],
        }]

        text = _report_text(snapshots)

        assert "32.0 dB (threshold: >= 25.5 dB)" in text

    def test_mixed_family_historical_minimum_uses_supplying_channel_reference(self):
        snapshots = [
            {
                "summary": {"ds_snr_min": 34.0, "health": "good"},
                "ds_channels": [
                    {
                        "channel_id": 1,
                        "docsis_version": "3.0",
                        "type": "SC-QAM",
                        "modulation": "256QAM",
                        "snr": 34.0,
                    },
                    {
                        "channel_id": 2,
                        "docsis_version": "3.1",
                        "type": "OFDM",
                        "modulation": "4096QAM",
                        "snr": 35.0,
                    },
                ],
            },
            {
                "summary": {"ds_snr_min": 32.0, "health": "good"},
                "ds_channels": [
                    {
                        "channel_id": 1,
                        "docsis_version": "3.0",
                        "type": "SC-QAM",
                        "modulation": "256QAM",
                        "snr": 33.0,
                    },
                    {
                        "channel_id": 2,
                        "docsis_version": "3.1",
                        "type": "OFDM",
                        "modulation": "4096QAM",
                        "snr": 32.0,
                    },
                ],
            },
        ]

        text = _report_text(snapshots)

        assert "32.0 dB (threshold: >= 25.5 dB)" in text

    def test_legacy_historical_minimum_keeps_256qam_fallback(self):
        text = _report_text([{
            "summary": {"ds_snr_min": 32.0, "health": "good"},
        }])

        assert "32.0 dB (threshold: >= 31.0 dB)" in text

    def test_complaint_historical_summary_uses_ofdm_warning_reference(self):
        from app.modules.reports.report import generate_complaint_text

        snapshots = [{
            "timestamp": "2026-07-22T10:00:00Z",
            "summary": {"ds_snr_min": 33.0, "health": "good"},
            "ds_channels": [{
                "channel_id": 1,
                "docsis_version": "3.1",
                "type": "OFDM",
                "modulation": "4096QAM",
                "snr": 33.0,
            }],
        }]

        complaint = generate_complaint_text(snapshots)

        assert "Worst downstream SNR: 33.0 dB (threshold: >= 25.5 dB)" in complaint
        assert ">= 31.0 dB" not in complaint


class TestComplaintRoutes:
    def test_api_report_passes_customer_details_to_pdf_generator(self, app):
        from app.modules.reports import routes

        storage = Mock()
        storage.get_range_data.return_value = [{"timestamp": "2026-05-01T00:00:00Z", "summary": {}}]
        config_manager = Mock()
        config_manager.get.side_effect = lambda key, default="": {
            "isp_name": "Example ISP",
            "modem_type": "Example Modem",
        }.get(key, default)
        analysis = {"summary": {"health": "critical"}, "ds_channels": [], "us_channels": []}
        pdf_bytes = b"%PDF-1.4\ncustomer-data\n"

        with app.test_request_context(
            "/api/report?days=7&lang=de"
            "&name=Max%20Mustermann"
            "&number=KD-123456"
            "&address=Musterstra%C3%9Fe%201%0A12345%20Musterstadt"
        ):
            with patch.object(routes.current_runtime(), "storage", storage), \
                 patch.object(routes.current_runtime(), "config_manager", config_manager), \
                 patch.object(routes.current_runtime(), "get_state", return_value={"analysis": analysis, "connection_info": {}}), \
                 patch.object(routes, "_report_evidence", return_value={}), \
                 patch.object(routes, "generate_report", return_value=pdf_bytes) as generate_report:
                response = getattr(routes.api_report, "__wrapped__")()

        assert response.status_code == 200
        assert response.data == pdf_bytes
        generate_report.assert_called_once()
        assert generate_report.call_args.kwargs["customer_name"] == "Max Mustermann"
        assert generate_report.call_args.kwargs["customer_number"] == "KD-123456"
        assert generate_report.call_args.kwargs["customer_address"] == "Musterstraße 1\n12345 Musterstadt"

    def test_api_incident_timeline_loads_only_the_sources_the_case_view_plots(self, app):
        from app.modules.journal import routes

        storage = Mock()
        storage.get_incident.return_value = {"id": 7, "name": "Outages", "status": "open", "start_date": "2026-07-06", "end_date": None}
        storage.get_entries.return_value = []
        core = Mock()
        core.db_path = ":memory:"
        core.get_correlation_timeline.return_value = []

        with app.test_request_context("/api/incidents/7/timeline"):
            with patch.object(routes, "_get_journal_storage", return_value=storage), \
                 patch.object(routes.current_runtime(), "storage", core), \
                 patch.object(routes, "BnetzStorage", **{"return_value.get_bnetz_in_range.return_value": []}):
                response = getattr(routes.api_incident_timeline, "__wrapped__")(7)

        assert response.status_code == 200
        assert core.get_correlation_timeline.call_args.kwargs["sources"] == {"modem", "speedtest", "events"}

    def test_api_incident_report_passes_customer_details_to_pdf_generator(self, app):
        from app.modules.journal import routes

        storage = Mock()
        storage.get_incident.return_value = {
            "id": 7,
            "name": "Repeated outages",
            "status": "open",
            "description": "Recurring signal loss.",
        }
        storage.get_entries.return_value = []
        storage.get_attachment.return_value = None
        config_manager = Mock()
        config_manager.get.side_effect = lambda key, default="": {
            "isp_name": "Example ISP",
            "modem_type": "Example Modem",
        }.get(key, default)
        pdf_bytes = b"%PDF-1.4\nincident-customer-data\n"

        with app.test_request_context(
            "/api/incidents/7/report?lang=de"
            "&name=Max%20Mustermann"
            "&number=KD-123456"
            "&address=Musterstra%C3%9Fe%201%0A12345%20Musterstadt"
        ):
            with patch.object(routes, "_get_journal_storage", return_value=storage), \
                 patch.object(routes.current_runtime(), "config_manager", config_manager), \
                 patch.object(routes.current_runtime(), "get_state", return_value={"connection_info": {}}), \
                 patch("app.modules.reports.report.generate_incident_report", return_value=pdf_bytes) as generate_incident_report:
                response = getattr(routes.api_incident_report, "__wrapped__")(7)

        assert response.status_code == 200
        assert response.data == pdf_bytes
        generate_incident_report.assert_called_once()
        assert generate_incident_report.call_args.kwargs["customer_name"] == "Max Mustermann"
        assert generate_incident_report.call_args.kwargs["customer_number"] == "KD-123456"
        assert generate_incident_report.call_args.kwargs["customer_address"] == "Musterstraße 1\n12345 Musterstadt"

    def test_get_comparison_data_helper(self, app):
        from app.modules.reports.routes import _get_comparison_data

        comparison_data = {
            "period_a": {"from": "2026-03-01T00:00:00Z", "to": "2026-03-01T23:59:00Z"},
            "period_b": {"from": "2026-03-08T00:00:00Z", "to": "2026-03-08T23:59:00Z"},
            "delta": {"verdict": "degraded"},
        }

        with app.test_request_context(
            "/api/complaint"
            "?comparison_from_a=2026-03-01T00:00:00Z"
            "&comparison_to_a=2026-03-01T23:59:00Z"
            "&comparison_from_b=2026-03-08T00:00:00Z"
            "&comparison_to_b=2026-03-08T23:59:00Z"
        ):
            with patch("app.modules.comparison.routes.compare_periods", return_value=comparison_data):
                result = _get_comparison_data(object())

        assert result == comparison_data


@pytest.mark.parametrize("enabled", [True, False])
def test_report_evidence_comes_from_the_enabled_modules_inside_the_window(app, tmp_path, enabled, sample_bnetz_parsed):
    from app.modules.bnetz.storage import BnetzStorage
    from app.modules.connection_monitor.storage import ConnectionMonitorStorage
    from app.modules.journal.storage import JournalStorage
    from app.modules.reports import routes
    from app.modules.speedtest.storage import SpeedtestStorage
    from app.storage import SnapshotStorage

    runtime = routes.current_runtime()
    runtime.config_manager = ConfigManager(str(tmp_path))
    runtime.config_manager.save({"timezone": "Europe/Berlin", "bnetz_enabled": enabled})
    runtime.storage = SnapshotStorage(str(tmp_path / "docsis_history.db"))
    journal = JournalStorage(runtime.storage.db_path)
    for day in ("2026-04-30", "2026-05-01"):  # the window starts at local midnight of May 1
        journal.save_entry(day, f"Note {day}", "")
    SpeedtestStorage(runtime.storage.db_path).save_speedtest_results([
        {"id": 1, "timestamp": "2026-05-01T08:00:00Z", "download_mbps": 90.0, "upload_mbps": 9.0,
         "download_human": "90 Mbps", "upload_human": "9 Mbps", "ping_ms": 10.0, "jitter_ms": 1.0, "packet_loss_pct": 0.0}])
    monitor = ConnectionMonitorStorage(str(tmp_path / "connection_monitor.db"))
    target = monitor.create_target("Gateway", "192.0.2.1")
    monitor.save_samples([{"target_id": target, "timestamp": parse_utc("2026-05-01T08:00:00Z").timestamp(),
                           "latency_ms": 12.0, "timeout": False, "probe_method": "tcp"}])
    chosen = BnetzStorage(runtime.storage.db_path).save_bnetz_measurement(sample_bnetz_parsed)
    modules = {"docsight.speedtest", "docsight.connection_monitor", "docsight.journal"} if enabled else set()

    with app.test_request_context(f"/api/report?bnetz_id={chosen}"), \
            patch.object(routes, "_enabled_module_ids", return_value=modules):
        evidence = routes._report_evidence("2026-04-30T22:00:00Z", "2026-05-01T21:59:59Z")

    assert [entry["title"] for entry in evidence["entries"]] == (["Note 2026-05-01"] if enabled else [])
    assert [test["download_mbps"] for test in evidence["speedtests"]] == ([90.0] if enabled else [])
    assert [(t["label"], t["sample_count"]) for t in evidence["cm_targets"]] == ([("Gateway", 1)] if enabled else [])
    assert [m["id"] for m in evidence["bnetz_list"]] == ([chosen] if enabled else [])
