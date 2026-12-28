"""Tests for index/dashboard rendering paths."""

import json
import re
from concurrent.futures import ThreadPoolExecutor
from copy import deepcopy
from html import escape, unescape
from pathlib import Path

import pytest

from app.analyzer import analyze, get_thresholds
from app.signal_health_view import build_home_snr_display_context, build_metric_ranges
from app.config import ConfigManager
from app.i18n import get_translations
from app.module_contributions import validate_thresholds
from app.storage import SnapshotStorage
from app.modules.bnetz.storage import BnetzStorage
from app.modules.speedtest.storage import SpeedtestStorage
from app.runtime import current_runtime
from tests.conftest import error_counter_coverage, mixed_error_counter_summary


def _metric_card(html, label):
    label_markup = f'<span class="metric-label">{label}</span>'
    label_idx = html.index(label_markup)
    start = html.rfind('<div class="metric-card', 0, label_idx)
    end = html.find('<div class="metric-card', label_idx)
    return html[start:end if end != -1 else len(html)]


def _element_by_id(html, element_id):
    marker = f'id="{element_id}"'
    marker_idx = html.index(marker)
    start = html.rfind('<div class="metric-card', 0, marker_idx)
    end = html.find('<div class="metric-card', marker_idx + len(marker))
    return html[start:end if end != -1 else len(html)]


def _tag_by_id(html, element_id, tag):
    """Markup of the first <tag id=element_id> up to its first closing tag."""
    marker_idx = html.index(f'id="{element_id}"')
    start = html.rfind(f"<{tag}", 0, marker_idx)
    return html[start:html.index(f"</{tag}>", marker_idx) + len(tag) + 3]


def _speed_card_opening_tag(html):
    marker = 'id="metric-speed-card"'
    marker_idx = html.index(marker)
    start = html.rfind("<div", 0, marker_idx)
    end = html.index(">", marker_idx) + 1
    return html[start:end]


def _speed_card_header(html):
    marker = 'id="metric-speed-card"'
    start = html.rfind("<div", 0, html.index(marker))
    end = html.index('<div class="metric-value-row">', start)
    return html[start:end]


def _family_metric(health, avg, minimum=None, maximum=None, available=True):
    return {
        "available": available,
        "avg": avg,
        "min": minimum if minimum is not None else avg,
        "max": maximum if maximum is not None else avg,
        "health": health,
    }


def _family_modulation(value, health="good"):
    return {
        "available": value is not None,
        "value": value,
        "secondary": None,
        "distinct": [value] if value is not None else [],
        "health": health,
    }


def _add_mixed_signal_families(analysis):
    analysis["summary"].update({
        "ds_scqam_power_avg": 1.0,
        "ds_scqam_snr_avg": 36.0,
        "ds_ofdm_power_avg": 0.5,
        "ds_ofdm_mer_avg": 37.0,
        "us_scqam_power_avg": 43.0,
        "us_ofdma_power_avg": None,
        "signal_families": {
            "downstream": {
                "health": "warning",
                "families": {
                    "sc_qam": {
                        "family": "sc_qam",
                        "count": 1,
                        "health": "good",
                        "power": _family_metric("good", 1.0),
                        "snr": _family_metric("good", 36.0),
                        "modulation": _family_modulation("256QAM"),
                    },
                    "ofdm": {
                        "family": "ofdm",
                        "count": 1,
                        "health": "warning",
                        "power": _family_metric("good", 0.5),
                        "mer": _family_metric("warning", 37.0),
                        "modulation": _family_modulation("4096QAM"),
                    },
                },
            },
            "upstream": {
                "health": "warning",
                "families": {
                    "sc_qam": {
                        "family": "sc_qam",
                        "count": 1,
                        "health": "good",
                        "power": _family_metric("good", 43.0),
                        "modulation": _family_modulation("64QAM"),
                    },
                    "ofdma": {
                        "family": "ofdma",
                        "count": 1,
                        "health": "warning",
                        "power": _family_metric("missing", None, available=False),
                        "modulation": _family_modulation("64QAM", "warning"),
                    },
                },
            },
        },
    })
    return analysis


def _snr_render_channel(channel_id, frequency, power, snr, modulation, docsis_version):
    return {
        "channel_id": channel_id,
        "frequency": frequency,
        "power": power,
        "snr": snr,
        "modulation": modulation,
        "docsis_version": docsis_version,
        "correctable_errors": 0,
        "uncorrectable_errors": 0,
        "health": "good",
        "health_detail": "",
    }


def _latest_speedtest():
    return {
        "download_mbps": 812.4,
        "upload_mbps": 54.2,
        "ping_ms": 12.0,
        "jitter_ms": 1.4,
    }


def _configure_speedtest(config_mgr):
    config_mgr.save({
        "speedtest_tracker_url": "http://speedtest.local:8999",
        "speedtest_tracker_token": "test-token",
    })


def _render_generic_speedtest_dashboard(app, tmp_path, analysis):
    """Render the dashboard of a generic router with a configured, recent speedtest."""
    mgr = ConfigManager(str(tmp_path / "data_speed"))
    mgr.save({
        "modem_type": "generic",
        "speedtest_tracker_url": "http://speedtest.local",
        "speedtest_tracker_token": "testtoken123",
        "booked_download": 250,
        "booked_upload": 50,
    })
    current_runtime().config_manager = mgr
    current_runtime().storage = None
    current_runtime().update_state(
        analysis=analysis,
        speedtest_latest={
            "download_mbps": 230.5,
            "upload_mbps": 41.2,
            "ping_ms": 12.0,
            "jitter_ms": 1.5,
            "packet_loss_pct": 0,
        },
    )
    with app.test_client() as c:
        return c.get("/")


class TestIndexRoute:
    def test_home_snr_preserves_analyzer_ofdm_profile_family(self):
        raw = {
            "channelDs": {"docsis31": [{
                "channelID": 1,
                "powerLevel": 0,
                "mer": 35,
                "profile_modulation": "256QAM",
                "corrErrors": 0,
                "nonCorrErrors": 0,
            }]},
            "channelUs": {},
        }

        analysis = analyze(raw)
        context = build_home_snr_display_context(analysis)

        assert analysis["ds_channels"][0]["channel_family"] == "ofdm"
        assert context == {
            "kind": "ofdm",
            "label_key": "metric_snr_label_ofdm",
            "channels": analysis["ds_channels"],
            "value": 35.0, "min": 35.0, "max": 35.0,
            "total": 1, "selected": 1, "sc_qam": 0, "ofdm": 1, "unknown": 0,
        }

    def test_home_snr_mixed_families_selects_sc_qam_and_excludes_missing_values(self):
        channels = [
            {"channel_family": "ofdm", "profile_modulation": "256QAM", "docsis_version": "3.1", "snr": 41.0},
            {"channel_family": "sc_qam", "docsis_version": "3.1", "snr": 34.0},
            {"modulation": "256QAM", "snr": 37.0},
            {"type": "OFDM", "snr": 43.0},
            {"channel_family": "unknown", "snr": 20.0},
            {"channel_family": "sc_qam", "snr": None},
            {"channel_family": "ofdm"},
        ]

        context = build_home_snr_display_context({"ds_channels": channels})

        assert context == {
            "kind": "sc_qam",
            "label_key": "metric_snr_label_sc_qam",
            "channels": channels[1:3],
            "value": 35.5, "min": 34.0, "max": 37.0,
            "total": 5, "selected": 2, "sc_qam": 2, "ofdm": 2, "unknown": 1,
        }

        channels[1]["snr"] = None
        channels[2]["snr"] = None
        context = build_home_snr_display_context({"ds_channels": channels})
        assert context == {
            "kind": "ofdm",
            "label_key": "metric_snr_label_ofdm",
            "channels": [channels[0], channels[3]],
            "value": 42.0, "min": 41.0, "max": 43.0,
            "total": 3, "selected": 2, "sc_qam": 0, "ofdm": 2, "unknown": 1,
        }

    def test_home_snr_missing_analyzer_snr_and_mer_stay_unavailable(self):
        analysis = analyze({
            "channelDs": {
                "docsis30": [{"channelID": "1", "modulation": "256QAM"}],
                "docsis31": [{"channelID": "33", "profile_modulation": "256QAM"}],
            },
            "channelUs": {},
        })

        assert all(channel["snr"] is None for channel in analysis["ds_channels"])
        assert build_home_snr_display_context(analysis) == {
            "kind": "unavailable",
            "label_key": "metric_snr_label_fallback",
            "channels": [],
            "value": None, "min": None, "max": None,
            "total": 0, "selected": 0, "sc_qam": 0, "ofdm": 0, "unknown": 0,
        }
        ranges = build_metric_ranges(analysis, get_thresholds())
        assert "ds_sc_qam_snr" not in ranges
        assert "ds_ofdm_mer" not in ranges

    def test_redirect_to_setup_when_unconfigured(self, tmp_path, app):
        mgr = ConfigManager(str(tmp_path / "data2"))
        current_runtime().config_manager = mgr
        with app.test_client() as c:
            resp = c.get("/")
            assert resp.status_code == 302
            assert "/setup" in resp.headers["Location"]

    def test_index_renders(self, client, sample_analysis):
        current_runtime().update_state(analysis=sample_analysis)
        resp = client.get("/")
        assert resp.status_code == 200
        assert b"DOCSight" in resp.data

    def test_index_renders_without_a_modem_reported_upstream_speed(self, client, sample_analysis):
        current_runtime().update_state(
            analysis=sample_analysis, connection_info={"max_downstream_kbps": 1000000, "max_upstream_kbps": None},
        )
        resp = client.get("/?lang=en")
        assert (resp.status_code, "1000/0 MBit/s" in resp.get_data(as_text=True)) == (200, True)

    def test_dashboard_fragment_holds_only_what_the_refresh_swaps(self, client, sample_analysis):
        current_runtime().update_state(analysis=sample_analysis)
        full = client.get("/").get_data(as_text=True)
        fragment = client.get("/?fragment=dashboard").get_data(as_text=True)

        assert re.findall(r'<div id="([\w-]+)"', fragment)[:1] == ["view-dashboard"]
        assert 'id="channel-current-values"' in fragment and 'id="channel-families"' in fragment
        for absent in ("<html", "<script", 'id="view-trends"', 'id="view-channels"', 'id="topnav"'):
            assert absent not in fragment
        assert fragment.count("<div") == fragment.count("</div>")
        assert len(fragment) < len(full) / 5

    def test_saved_server_theme_takes_precedence_over_the_system_preference(self, client, config_mgr, sample_analysis):
        current_runtime().update_state(analysis=sample_analysis)
        follows_system = client.get("/").get_data(as_text=True)

        config_mgr.save({"theme": "light"})
        saved = client.get("/").get_data(as_text=True)

        assert 'data-theme-explicit="false"' in follows_system
        assert 'data-theme-explicit="true"' in saved
        assert '<html lang="en" data-theme="light">' in saved

    def test_dashboard_bootstrap_carries_the_configured_time_zone(self, client, config_mgr, sample_analysis):
        config_mgr.save({"timezone": "America/Chicago"})
        current_runtime().update_state(analysis=sample_analysis)

        resp = client.get("/")

        assert resp.status_code == 200
        match = re.search(
            r'<script type="application/json" id="docsight-dashboard-bootstrap">(.*?)</script>',
            resp.get_data(as_text=True),
            re.S,
        )
        assert match
        assert json.loads(match.group(1))["timeZone"] == "America/Chicago"

    def test_dashboard_exposes_docsis_basics_help_in_english_and_german(self, client, sample_analysis):
        current_runtime().update_state(analysis=sample_analysis)

        resp = client.get("/?lang=en")
        assert resp.status_code == 200
        html = resp.get_data(as_text=True)
        assert "DOCSIS basics" in html
        assert "Cable internet uses DOCSIS, not DSL" in html
        assert "not Speedtest/IP throughput or tariff speed" in html
        assert "Cable is a shared medium" in html

        resp_de = client.get("/?lang=de")
        assert resp_de.status_code == 200
        html_de = resp_de.get_data(as_text=True)
        assert "DOCSIS-Grundlagen" in html_de
        assert "Kabelinternet nutzt DOCSIS, nicht DSL" in html_de
        assert "kein Speedtest/IP-Durchsatz" in html_de
        assert "Shared Medium" in html_de

    def test_downstream_docsis31_ofdm_channel_table_labels_quality_as_mer(self, client, sample_analysis):
        sample_analysis["ds_channels"] = [
            {
                "channel_id": 1,
                "frequency": "602 MHz",
                "power": 3.0,
                "snr": 35.0,
                "modulation": "256QAM",
                "docsis_version": "3.0",
                "health": "good",
                "health_detail": "",
            },
            {
                "channel_id": 33,
                "frequency": "742 MHz",
                "power": 2.0,
                "snr": 40.5,
                "modulation": "4096QAM",
                "docsis_version": "3.1",
                "health": "good",
                "health_detail": "",
            },
        ]
        current_runtime().update_state(analysis=sample_analysis)

        resp = client.get("/?lang=en")

        assert resp.status_code == 200
        html = resp.get_data(as_text=True)
        tables = html.index('class="channel-status-tables"')
        docsis31_start = html.index("DOCSIS 3.1 OFDM", tables)
        docsis31_head = html[docsis31_start:html.index("</thead>", docsis31_start)]
        header = lambda label: re.compile(r"<th[^>]*>" + label + r"</th>")
        assert header("MER").search(docsis31_head)
        assert not header("SNR").search(docsis31_head)

        docsis30_start = html.index("DOCSIS 3.0 SC-QAM", tables)
        docsis30_head = html[docsis30_start:html.index("</thead>", docsis30_start)]
        assert header("SNR").search(docsis30_head)
        assert not header("MER").search(docsis30_head)

    def test_upstream_power_corrected_by_the_driver_explains_the_modem_value(self, client, sample_analysis):
        sample_analysis["us_channels"] = [
            dict(sample_analysis["us_channels"][0], channel_id=10, docsis_version="3.1", power=48.2,
                 modulation="256QAM", modem_power_offset_db=6.0),
            dict(sample_analysis["us_channels"][0], channel_id=11, power=44.0),
        ]
        current_runtime().update_state(analysis=sample_analysis)

        html = client.get("/?lang=de").get_data(as_text=True)
        hints = re.findall(r'<span class="glossary-hint power-offset-hint"[^>]*>(.*?)</span>', html, re.S)
        assert len(hints) == 1
        assert hints[0].startswith("+6 dB")
        assert "Das Modem zeigt hier 42.2 dBmV" in hints[0]
        assert "6 dB niedriger" in hints[0]

    def test_channel_tables_show_theoretical_capacity_column(self, client, sample_analysis):
        sample_analysis["ds_channels"][0]["theoretical_bitrate"] = 55.62
        sample_analysis["us_channels"][0]["theoretical_bitrate"] = 30.72
        sample_analysis["summary"].update({
            "ds_capacity_mbps": 55.6,
            "us_capacity_mbps": 30.7,
            "capacity_coverage": {
                "downstream": {"calculated": 1, "total": 1, "unsupported": 0},
                "upstream": {"calculated": 1, "total": 1, "unsupported": 0},
            },
        })
        current_runtime().update_state(analysis=sample_analysis)

        resp = client.get("/?lang=en")

        assert resp.status_code == 200
        html = resp.get_data(as_text=True)
        assert "Layer-1 estimate for supported SC-QAM channels" in html
        assert "55.6 Mbps" in html
        assert "30.7 Mbps" in html

        resp_de = client.get("/?lang=de")
        assert resp_de.status_code == 200
        html_de = resp_de.get_data(as_text=True)
        assert "55.6 Mbit/s" in html_de
        assert "30.7 Mbit/s" in html_de

    def test_modulation_template_shows_capacity_scope_and_caveats(self, app):
        template_path = (
            Path(__file__).resolve().parents[2]
            / "app" / "modules" / "modulation" / "templates" / "modulation_tab.html"
        )
        template = app.jinja_env.from_string(template_path.read_text(encoding="utf-8"))

        html = template.render(t=get_translations("en"))

        assert 'id="modulation-capacity-panel"' in html
        assert "Calculated SC-QAM gross capacity" in html
        assert "Not speedtest throughput" in html
        assert "Not tariff speed" in html
        assert "OFDM/OFDMA excluded when unsupported" in html
        assert "Capacity caveats" in html
        assert "Layer-1 SC-QAM gross capacity" in html
        assert "shared-medium" in html
        assert "DOCSIS basics" in html
        assert "Cable internet uses DOCSIS, not DSL" in html
        assert "not Speedtest/IP throughput or tariff speed" in html
        assert 'id="mod-cap-ds-current"' in html
        assert 'id="mod-cap-us-current"' in html
        assert "Above tariff samples" not in html
        assert "Selected period" in html

    def test_no_docsis_speed_kpi_card_links_to_speedtest_view_and_uses_rabbit_icon(self, client, config_mgr, no_docsis_analysis):
        _configure_speedtest(config_mgr)
        current_runtime().update_state(analysis=no_docsis_analysis, speedtest_latest=_latest_speedtest())

        resp = client.get("/?lang=en")

        assert resp.status_code == 200
        html = resp.get_data(as_text=True)
        opening_tag = _speed_card_opening_tag(html)
        header = _speed_card_header(html)
        assert 'role="button"' in opening_tag
        assert 'tabindex="0"' in opening_tag
        assert 'data-action="switchView"' in opening_tag
        assert "data-action-args='[\"speedtest\"]'" in opening_tag
        assert 'data-lucide="rabbit"' in header
        assert 'data-lucide="zap"' not in header

    def test_index_hides_error_card_when_unsupported(self, client, sample_analysis):
        sample_analysis["summary"]["errors_supported"] = False
        sample_analysis["summary"]["ds_correctable_errors"] = 0
        sample_analysis["summary"]["ds_uncorrectable_errors"] = 0
        sample_analysis["ds_channels"][0]["correctable_errors"] = None
        sample_analysis["ds_channels"][0]["uncorrectable_errors"] = None
        current_runtime().update_state(analysis=sample_analysis)

        resp = client.get("/")

        assert resp.status_code == 200
        assert b'id="metric-errors-card"' not in resp.data
        assert b"N/A</div>" not in resp.data

    def test_index_accepts_unsupported_none_error_counter(self, client, sample_analysis):
        sample_analysis["summary"]["errors_supported"] = False
        sample_analysis["summary"]["ds_correctable_errors"] = None
        sample_analysis["summary"]["ds_uncorrectable_errors"] = None
        current_runtime().update_state(analysis=sample_analysis)

        resp = client.get("/")

        assert resp.status_code == 200
        assert b'id="metric-errors-card"' not in resp.data

    def test_index_partial_error_support_shows_raw_evidence_and_unavailable_ratio(self, client, sample_analysis):
        sample_analysis["summary"]["errors_supported"] = True
        sample_analysis["summary"]["ds_correctable_errors"] = None
        sample_analysis["summary"]["ds_uncorrectable_errors"] = 1000
        sample_analysis["summary"]["ds_uncorr_pct"] = None
        sample_analysis["summary"]["error_counter_coverage"] = error_counter_coverage(
            total=1, correctable=0, uncorrectable=1, comparable=0, partial=1,
        )
        current_runtime().update_state(analysis=sample_analysis)

        resp = client.get("/")

        assert resp.status_code == 200
        assert b'id="metric-errors-card"' in resp.data
        assert b"Share unavailable" in resp.data
        assert b"Raw uncorrectable total" in resp.data
        assert b"1k" in resp.data
        assert b">None<" not in resp.data
        assert b"None Corr" not in resp.data

    def test_index_mixed_error_support_labels_comparable_ratio_scope(self, client, sample_analysis):
        sample_analysis["summary"].update(mixed_error_counter_summary())
        sample_analysis["summary"].update(health="warning", health_issues=["uncorr_errors_high"])
        current_runtime().update_state(analysis=sample_analysis)

        resp = client.get("/")

        assert resp.status_code == 200
        assert b'id="metric-errors-card"' in resp.data
        assert b"Uncorrectable error share" in resp.data
        assert b'1.0<span class="unit">%</span>' in resp.data
        assert b"Calculated from 1 of 2 downstream channels" in resp.data
        assert b"Raw correctable total" in resp.data
        assert b"Raw uncorrectable total" in resp.data
        assert b"9.9k" in resp.data
        assert b"1.1k" in resp.data
        assert b"Uncorrectable error share elevated" in resp.data
        assert (
            b"The uncorrectable share on comparable channels reached the warning threshold. "
            b"Watch whether the counters continue to grow and inspect the affected channels."
            in resp.data
        )
        assert b"Over 10,000 uncorrectable errors detected" not in resp.data

    def test_average_kpi_cards_do_not_use_worst_channel_status(self, client, sample_analysis):
        """Average Home KPI cards keep value, marker, color, and badge aligned."""
        summary = sample_analysis["summary"]
        summary.update({
            "ds_power_min": -6.9,
            "ds_power_max": 9.3,
            "ds_power_avg": 0.9,
            "ds_snr_min": 34.0,
            "ds_snr_max": 42.0,
            "ds_snr_avg": 37.1,
            "health": "critical",
            "health_issues": ["ds_power_critical", "snr_critical"],
        })
        sample_analysis["ds_channels"] = [
            {
                "channel_id": 1,
                "frequency": "602 MHz",
                "power": 0.9,
                "snr": 37.1,
                "modulation": "256QAM",
                "docsis_version": "3.1",
                "correctable_errors": 0,
                "uncorrectable_errors": 0,
                "health": "critical",
                "health_detail": "power critical; snr critical",
            }
        ]
        current_runtime().update_state(analysis=sample_analysis)

        resp = client.get("/?lang=en")

        assert resp.status_code == 200
        html = resp.get_data(as_text=True)
        ds_card = _metric_card(html, "DS Power")
        snr_card = _metric_card(html, "DS SNR (SC-QAM)")
        assert "0.9<span class=\"unit\">dBmV</span>" in ds_card
        assert "badge badge-good" in ds_card
        assert "--metric-range-accent: var(--good);" in ds_card
        assert "37.1<span class=\"unit\">dB</span>" in snr_card
        assert "badge badge-good" in snr_card
        assert "--metric-range-accent: var(--good);" in snr_card
        assert "Critical" in html

    def test_snr_card_uses_sc_qam_basis_for_sc_qam_channels(self, client, sample_analysis):
        sample_analysis["summary"].update({
            "ds_total": 2,
            "ds_snr_min": 35.0,
            "ds_snr_avg": 36.0,
            "ds_snr_max": 37.0,
        })
        sample_analysis["ds_channels"] = [
            _snr_render_channel(1, '602 MHz', 3.0, 35.0, '256QAM', '3.1'),
            _snr_render_channel(2, '610 MHz', 3.1, 37.0, '256QAM', '3.1'),
        ]
        current_runtime().update_state(analysis=sample_analysis)

        resp = client.get("/?lang=en")

        assert resp.status_code == 200
        snr_card = _metric_card(resp.get_data(as_text=True), "DS SNR (SC-QAM)")
        assert "36.0<span class=\"unit\">dB</span>" in snr_card
        assert "Channel min-max" in snr_card
        assert "Avg across all DS channels" not in snr_card
        assert "OFDM/MER only" not in snr_card

    def test_snr_card_uses_ofdm_mer_basis_when_only_ofdm_available(self, client, sample_analysis):
        sample_analysis["summary"].update({
            "ds_total": 1,
            "ds_snr_min": 41.0,
            "ds_snr_avg": 41.0,
            "ds_snr_max": 41.0,
        })
        sample_analysis["ds_channels"] = [
            _snr_render_channel(33, '774 MHz', 1.0, 41.0, 'OFDM', '3.1'),
        ]
        current_runtime().update_state(analysis=sample_analysis)

        resp = client.get("/?lang=en")

        assert resp.status_code == 200
        snr_card = _metric_card(resp.get_data(as_text=True), "DS MER (OFDM)")
        assert "41.0<span class=\"unit\">dB</span>" in snr_card
        assert "Avg across all DS channels" not in snr_card
        assert "SC-QAM only" not in snr_card

    def test_snr_card_prefers_sc_qam_basis_when_mixed_with_ofdm(self, client, sample_analysis):
        sample_analysis["summary"].update({
            "ds_total": 2,
            "ds_snr_min": 36.0,
            "ds_snr_avg": 38.5,
            "ds_snr_max": 41.0,
        })
        sample_analysis["ds_channels"] = [
            _snr_render_channel(1, '602 MHz', 3.0, 36.0, '256QAM', '3.1'),
            _snr_render_channel(33, '774 MHz', 1.0, 41.0, 'OFDM', '3.1'),
        ]
        current_runtime().update_state(analysis=sample_analysis)

        resp = client.get("/?lang=en")

        assert resp.status_code == 200
        snr_card = _metric_card(resp.get_data(as_text=True), "DS SNR (SC-QAM)")
        assert "36.0<span class=\"unit\">dB</span>" in snr_card
        assert "38.5<span class=\"unit\">dB</span>" not in snr_card
        assert "Avg across all DS channels" not in snr_card

    def test_snr_card_treats_docsis31_high_qam_profile_as_ofdm_mer(self, client, sample_analysis):
        sample_analysis["summary"].update({
            "ds_total": 1,
            "ds_snr_min": 42.0,
            "ds_snr_avg": 42.0,
            "ds_snr_max": 42.0,
        })
        sample_analysis["ds_channels"] = [
            _snr_render_channel(33, '774 MHz', 1.0, 42.0, '4096QAM', '3.1'),
        ]
        current_runtime().update_state(analysis=sample_analysis)

        resp = client.get("/?lang=en")

        assert resp.status_code == 200
        snr_card = _metric_card(resp.get_data(as_text=True), "DS MER (OFDM)")
        assert "42.0<span class=\"unit\">dB</span>" in snr_card
        assert "DS SNR (SC-QAM)" not in snr_card

    def test_snr_card_uses_fallback_label_for_unknown_family(self, client, sample_analysis):
        sample_analysis["summary"].update({
            "ds_total": 1,
            "ds_snr_min": 39.0,
            "ds_snr_avg": 39.0,
            "ds_snr_max": 39.0,
        })
        sample_analysis["ds_channels"] = [
            _snr_render_channel(1, '602 MHz', 1.0, 39.0, '', ''),
        ]
        current_runtime().update_state(analysis=sample_analysis)

        resp = client.get("/?lang=en")

        assert resp.status_code == 200
        snr_card = _metric_card(resp.get_data(as_text=True), "SNR/MER")
        assert "39.0<span class=\"unit\">dB</span>" in snr_card
        assert "Avg across all DS channels" not in snr_card

    def test_home_renders_downstream_signal_family_cards_without_mixed_average(self, client, sample_analysis):
        _add_mixed_signal_families(sample_analysis)
        sample_analysis["summary"].update({"ds_snr_avg": 38.5})
        current_runtime().update_state(analysis=sample_analysis)

        resp = client.get("/?lang=en")

        assert resp.status_code == 200
        html = resp.get_data(as_text=True)
        scqam_power_card = _element_by_id(html, "metric-ds-sc-qam-power-card")
        ofdm_power_card = _element_by_id(html, "metric-ds-ofdm-power-card")
        scqam_snr_card = _element_by_id(html, "metric-ds-sc-qam-snr-card")
        ofdm_mer_card = _element_by_id(html, "metric-ds-ofdm-mer-card")
        assert "DS POWER (SC-QAM)" in scqam_power_card
        assert "1.0<span class=\"unit\">dBmV</span>" in scqam_power_card
        assert "256QAM" in scqam_power_card
        status_row_start = scqam_power_card.index('<div class="metric-sub metric-status-row">')
        status_row_end = scqam_power_card.index('</div>', status_row_start)
        status_row = scqam_power_card[status_row_start:status_row_end]
        assert "256QAM" not in status_row
        assert '<div class="metric-sub metric-modulation-row">' in scqam_power_card
        assert "DS POWER (OFDM)" in ofdm_power_card
        assert "0.5<span class=\"unit\">dBmV</span>" in ofdm_power_card
        assert "4096QAM" in ofdm_power_card
        assert "DS SNR (SC-QAM)" in scqam_snr_card
        assert "36.0<span class=\"unit\">dB</span>" in scqam_snr_card
        assert "DS MER (OFDM)" in ofdm_mer_card
        assert "37.0<span class=\"unit\">dB</span>" in ofdm_mer_card
        assert "38.5<span class=\"unit\">dB</span>" not in scqam_snr_card + ofdm_mer_card
        assert '<span class="metric-label">DS SC-QAM</span>' not in html

    def test_home_signal_family_cards_follow_ds_us_order(self, client, sample_analysis):
        _add_mixed_signal_families(sample_analysis)
        current_runtime().update_state(analysis=sample_analysis)

        resp = client.get("/?lang=en")

        assert resp.status_code == 200
        html = resp.get_data(as_text=True)
        labels = [
            "DS POWER (SC-QAM)",
            "DS POWER (OFDM)",
            "DS SNR (SC-QAM)",
            "DS MER (OFDM)",
            "US POWER (SC-QAM)",
            "US POWER (OFDMA)",
        ]
        positions = [html.index(f'<span class="metric-label">{label}</span>') for label in labels]
        assert positions == sorted(positions)

    def test_home_signal_family_cards_explain_average_context_without_title_spam(self, client, sample_analysis):
        _add_mixed_signal_families(sample_analysis)
        sample_analysis["summary"]["signal_families"]["downstream"]["families"]["sc_qam"]["count"] = 2
        current_runtime().update_state(analysis=sample_analysis)

        resp = client.get("/?lang=en")

        assert resp.status_code == 200
        html = resp.get_data(as_text=True)
        families = _tag_by_id(html, "channel-families", "details")
        assert "Family readings &amp; target ranges" in families
        assert "Values are averaged across active channels in each DOCSIS signal family." in families
        assert 'id="metric-ds-sc-qam-power-card"' in families
        scqam_power_card = _element_by_id(html, "metric-ds-sc-qam-power-card")
        ofdm_power_card = _element_by_id(html, "metric-ds-ofdm-power-card")
        assert "Avg · 2 active channels" in scqam_power_card
        assert "Avg · 1 active channel" in ofdm_power_card
        assert "DS POWER AVG" not in html
        assert "US POWER AVG" not in html

    def test_home_signal_family_card_status_uses_composite_health_without_cause_suffix(self, client, sample_analysis):
        _add_mixed_signal_families(sample_analysis)
        ofdma = sample_analysis["summary"]["signal_families"]["upstream"]["families"]["ofdma"]
        ofdma["health"] = "critical"
        ofdma["health_cause"] = "modulation"
        ofdma["power"].update({"available": True, "avg": 49.5, "min": 49.5, "max": 49.5, "health": "warning"})
        ofdma["modulation"].update({"value": "32QAM", "distinct": ["32QAM"], "health": "critical"})
        sample_analysis["summary"]["us_ofdma_power_avg"] = 49.5
        current_runtime().update_state(analysis=sample_analysis)

        resp = client.get("/?lang=en")

        assert resp.status_code == 200
        card = _element_by_id(resp.get_data(as_text=True), "metric-us-ofdma-card")
        assert "49.5<span class=\"unit\">dBmV</span>" in card
        assert "class=\"metric-value val-warn\"" in card
        status_row = card[card.index('<div class="metric-sub metric-status-row">'):]
        status_row = status_row[:status_row.index("</div>")]
        assert '<span class="metric-sub-label">Family status</span>' in status_row
        assert "badge badge-critical" in status_row
        assert "metric-status-cause" not in status_row
        assert "Modulation" not in status_row
        assert "--metric-range-accent: var(--warn);" in card

    def test_home_signal_family_card_renders_same_metric_driver_when_average_is_good(self, client, sample_analysis):
        _add_mixed_signal_families(sample_analysis)
        ofdm = sample_analysis["summary"]["signal_families"]["downstream"]["families"]["ofdm"]
        ofdm.update({
            "count": 2,
            "health": "warning",
            "health_cause": "mer",
            "health_counts": {"good": 1, "tolerated": 0, "warning": 1, "critical": 0},
            "health_driver": {
                "channel_id": 194,
                "dimension": "mer",
                "family": "ofdm",
                "direction": "downstream",
                "health": "warning",
                "unit": "dB",
                "value": 25.0,
            },
        })
        ofdm["mer"].update({"avg": 27.0, "min": 25.0, "max": 29.0, "health": "warning"})
        sample_analysis["summary"]["ds_ofdm_mer_avg"] = 27.0
        current_runtime().update_state(analysis=sample_analysis)

        resp = client.get("/?lang=en")

        assert resp.status_code == 200
        card = _element_by_id(resp.get_data(as_text=True), "metric-ds-ofdm-mer-card")
        assert "27.0<span class=\"unit\">dB</span>" in card
        assert "--metric-range-accent: var(--good);" in card
        assert '<div class="metric-sub metric-health-driver-row">' in card
        assert "Ch 194" in card
        assert "MER 25.0 dB" in card

    def test_reported_ofdm_fixture_web_range_agrees_with_good_family_mer_health(self, monkeypatch):
        analysis = {
            "summary": {
                "ds_ofdm_mer_avg": 35.5,
                "signal_families": {
                    "downstream": {
                        "families": {
                            "ofdm": {
                                "family": "ofdm",
                                "count": 2,
                                "health": "good",
                                "health_cause": None,
                                "health_driver": None,
                                "mer": _family_metric("good", 35.5, 33.0, 38.0),
                                "power": _family_metric("good", -5.3, -8.1, -2.6),
                                "modulation": _family_modulation("4096QAM"),
                            }
                        }
                    },
                    "upstream": {"families": {}},
                },
            },
            "ds_channels": [
                {"channel_id": 193, "power": -2.6, "snr": 38.0, "modulation": "4096QAM", "docsis_version": "3.1"},
                {"channel_id": 194, "power": -8.1, "snr": 33.0, "modulation": "4096QAM", "docsis_version": "3.1"},
            ],
            "us_channels": [],
        }

        thresholds = get_thresholds()
        monkeypatch.setattr("app.analyzer._thresholds", {})
        monkeypatch.setattr("app.analyzer.get_thresholds", lambda: pytest.fail("ambient thresholds"))
        with ThreadPoolExecutor() as executor:
            metric_ranges = executor.submit(build_metric_ranges, analysis, thresholds).result()

        family = analysis["summary"]["signal_families"]["downstream"]["families"]["ofdm"]
        family_mer_health = family["mer"]["health"]
        assert metric_ranges["ds_ofdm_mer"]["health"] == "good"
        assert metric_ranges["ds_ofdm_mer"]["health"] == family_mer_health
        assert metric_ranges["ds_ofdm_power"]["health"] == "good"
        assert metric_ranges["ds_ofdm_power"]["health"] == family["power"]["health"]
        assert family["health"] == "good"
        assert family["health_cause"] is None
        assert family["health_driver"] is None
        strict_thresholds = deepcopy(thresholds)
        strict_thresholds["snr"]["ofdm"] = {"critical_min": 40, "warning_min": 42, "good_min": 45}
        with ThreadPoolExecutor() as executor:
            injected_ranges = executor.submit(build_metric_ranges, analysis, strict_thresholds).result()
        assert injected_ranges["ds_ofdm_mer"]["health"] == "crit"
        assert injected_ranges["ds_ofdm_mer"]["good_label"] == "≥ 45 dB"
        assert injected_ranges["ds_ofdm_mer"]["bands"] != metric_ranges["ds_ofdm_mer"]["bands"]

    @pytest.mark.parametrize("unusable_limits", [False, True])
    def test_unreported_power_and_snr_are_missing_not_good(self, sample_analysis, unusable_limits):
        for key in ("ds_power_avg", "us_power_avg", "ds_snr_avg"):
            sample_analysis["summary"][key] = None
        for channel in sample_analysis["ds_channels"]:
            channel["snr"] = None
        thresholds = get_thresholds()
        if unusable_limits:
            # Profile validation accepts these; without a reading nothing is rated, so nothing may fail.
            thresholds["downstream_power"]["256QAM"]["good"] = None
            thresholds["upstream_power"]["sc_qam"]["warning"] = ["37.1", "51"]
            thresholds["snr"]["256QAM"]["critical_min"] = "29"
        ranges = build_metric_ranges(sample_analysis, thresholds)
        assert ranges["ds_power"]["health"] == "missing"
        assert ranges["us_power"]["health"] == "missing"
        assert ranges["snr"]["health"] == "missing"

    def test_low_upstream_power_card_is_at_most_warning(self, sample_analysis):
        summary = sample_analysis["summary"]
        summary.update(us_power_min=33.0, us_power_avg=34.0, us_power_max=35.0)
        summary["signal_families"] = {
            "downstream": {"families": {}},
            "upstream": {"families": {
                "sc_qam": {"power": _family_metric("warning", 34.0, 33.0, 35.0)},
                "ofdma": {"power": _family_metric("warning", 30.0, 30.0, 30.0)},
            }},
        }

        ranges = build_metric_ranges(sample_analysis, get_thresholds())

        for key in ("us_power", "us_sc_qam_power"):
            assert ranges[key]["health"] == "warn", key
            assert ranges[key]["bands"][0]["kind"] == "warn", key
            assert ranges[key]["bands"][-1]["kind"] == "crit", key

    @pytest.mark.parametrize("value, health", [(30.0, "good"), (17.0, "good"), (16.0, "warn"), (49.0, "warn"), (51.0, "crit")])
    def test_ofdma_power_card_rates_only_the_high_side_and_implausible_levels(self, sample_analysis, value, health):
        """Low OFDMA power is not rated, so the card must not contradict the analyzer."""
        sample_analysis["summary"]["signal_families"] = {
            "downstream": {"families": {}},
            "upstream": {"families": {"ofdma": {"power": _family_metric("good", value, value, value)}}},
        }

        ranges = build_metric_ranges(sample_analysis, get_thresholds())

        ofdma = ranges["us_ofdma_power"]
        assert ofdma["health"] == health
        assert [band["kind"] for band in ofdma["bands"]] == ["good", "tolerated", "warn", "crit"]
        assert ofdma["good_label"] == "<= 47 dBmV"

    def test_high_upstream_and_low_downstream_power_cards_stay_critical(self, sample_analysis):
        sample_analysis["summary"].update(us_power_avg=55.0, ds_power_avg=-9.0)

        ranges = build_metric_ranges(sample_analysis, get_thresholds())

        assert ranges["us_power"]["health"] == "crit"
        assert ranges["ds_power"]["health"] == "crit"
        assert ranges["ds_power"]["bands"][0]["kind"] == "crit"

    @pytest.mark.parametrize("ofdm_row, ofdm_power, ofdma_row, labels", [
        ({"good": [-12, 12], "warning": [-15, 15]}, "-10.0", None,
         {"ds_ofdm_power": ["-8 dBmV", "-8 - 12 dBmV", "20 dBmV"]}),
        # The fallback critical band leaves no room for this good and warning band.
        ({"good": [-14, -10], "warning": [-16, -9]}, "-8.5", None, {"ds_ofdm_power": ["-8 dBmV", "—", "20 dBmV"]}),
        # Low OFDMA power is not rated, so the warning minimum must not widen the fallback good band.
        ({"good": [-12, 12], "warning": [-15, 15]}, "-10.0", {"warning": [48, 52], "critical": [44, 55]},
         {"us_ofdma_power": ["44 dBmV", "<= 47 dBmV", "55 dBmV"]}),
        # An OFDMA critical minimum above the good band only scales the bar, which must still start in the good band.
        ({"good": [-12, 12], "warning": [-15, 15]}, "-10.0",
         {"good": [46, 48], "warning": [49, 52], "critical": [49, 55]},
         {"us_ofdma_power": ["48 dBmV", "<= 48 dBmV", "55 dBmV"]}),
    ])
    def test_ranges_rate_and_draw_like_the_analyzer_when_the_profile_omits_a_band(
        self, monkeypatch, ofdm_row, ofdm_power, ofdma_row, labels
    ):
        """A contributed profile may leave out any band; the bars must fill it in like the analyzer."""
        profile = {
            "downstream_power": {
                "_default": "256QAM",
                "256QAM": {"good": [-4, 13], "warning": [-6, 15]},
                "ofdm": ofdm_row,
            },
            "upstream_power": {"_default": "sc_qam", "sc_qam": {"warning": [37.1, 51.0], "critical": [35, 53]}},
            "snr": {
                "_default": "256QAM",
                "256QAM": {"good_min": 33, "critical_min": 29},
                "ofdm": {"good_min": 27, "warning_min": 25.5},
            },
        }
        upstream = [{"channelID": 3, "frequency": "37 MHz", "powerLevel": "45.0", "modulation": "64QAM",
                     "type": "ATDMA", "multiplex": "ATDMA"}]
        if ofdma_row:
            profile["upstream_power"]["ofdma"] = ofdma_row
            upstream.append({"channelID": 9, "frequency": "30-65 MHz", "powerLevel": "47.5", "modulation": "OFDMA",
                             "type": "OFDMA", "multiplex": "OFDMA", "profile_modulation": "1024QAM"})
        validate_thresholds(profile)
        monkeypatch.setattr("app.analyzer._thresholds", profile)
        analysis = analyze({
            "docsis": "3.1",
            "downstream": [
                {"channelID": 1, "frequency": "602 MHz", "powerLevel": "18.0", "modulation": "256QAM",
                 "mer": "31.0", "type": "SC-QAM", "corrErrors": 0, "nonCorrErrors": 0},
                {"channelID": 33, "frequency": "751 MHz", "powerLevel": ofdm_power, "modulation": "OFDM",
                 "mer": "28.5", "type": "OFDM", "corrErrors": 0, "nonCorrErrors": 0},
            ],
            "upstream": upstream,
        })
        sc_qam, ofdm = analysis["ds_channels"]
        us_channels = analysis["us_channels"]

        ranges = build_metric_ranges(analysis, get_thresholds())

        checks = [
            ("ds_sc_qam_power", sc_qam, "power"), ("ds_sc_qam_snr", sc_qam, "snr"),
            ("ds_ofdm_power", ofdm, "power"), ("ds_ofdm_mer", ofdm, "snr"),
            ("us_sc_qam_power", us_channels[0], "power"),
        ]
        # The upstream summary averages SC-QAM and OFDMA channels, so it follows one channel only without OFDMA.
        checks.append(("us_ofdma_power", us_channels[1], "power") if ofdma_row else ("us_power", us_channels[0], "power"))
        for key, channel, metric in checks:
            health = channel.get(f"{metric}_health", "good")
            bar = ranges[key]
            assert bar["health"] == {"warning": "warn", "critical": "crit"}.get(health, health), key
            edges = [edge for band in bar["bands"] for edge in (band["left"], round(band["left"] + band["width"], 3))]
            assert edges == sorted(edges), key
            under_marker = [b["kind"] for b in bar["bands"] if b["left"] <= bar["marker"] < b["left"] + b["width"]]
            assert under_marker == [bar["health"]], key
        assert ofdm["power_health"] == "critical" and ofdm["snr_health"] == "critical"
        for key, expected in labels.items():
            assert [ranges[key][k] for k in ("low_label", "good_label", "high_label")] == expected, key
        assert [ranges["ds_ofdm_mer"][k] for k in ("low_label", "good_label")] == ["29 dB", "≥ 29 dB"]

    def test_unreported_power_reads_as_unavailable_on_home_and_in_the_family_readings(self, client, sample_analysis):
        sample_analysis["summary"]["us_power_avg"] = None
        sample_analysis["summary"]["us_power_min"] = None
        sample_analysis["summary"]["us_power_max"] = None
        current_runtime().update_state(analysis=sample_analysis)

        html = client.get("/?lang=en").get_data(as_text=True)

        kpi = html[html.index('id="home-kpi-upstream"'):html.index('id="home-kpi-errors"')]
        assert "None" not in kpi
        assert "Not reported by this modem" in kpi
        card = _metric_card(html, "US Power")
        assert "None" not in card
        assert 'badge badge-muted">Unavailable</span>' in card
        assert "metric-range-viz" not in card

    def test_legacy_metric_card_keeps_generic_status_label(self, client, sample_analysis):
        current_runtime().update_state(analysis=sample_analysis)

        resp = client.get("/?lang=en")

        assert resp.status_code == 200
        card = _metric_card(resp.get_data(as_text=True), "DS Power")
        assert '<span class="metric-sub-label">Status</span>' in card
        assert "Family status" not in card

    def test_home_signal_family_card_renders_distribution_and_driver_outside_status(self, client, sample_analysis):
        _add_mixed_signal_families(sample_analysis)
        sc_qam = sample_analysis["summary"]["signal_families"]["upstream"]["families"]["sc_qam"]
        sc_qam.update({
            "count": 4,
            "health": "critical",
            "health_cause": "modulation",
            "health_counts": {"good": 0, "tolerated": 0, "warning": 3, "critical": 1},
            "health_driver": {
                "channel_id": 4,
                "dimension": "modulation",
                "family": "sc_qam",
                "direction": "upstream",
                "health": "critical",
                "unit": None,
                "value": "QPSK",
            },
        })
        sc_qam["power"].update({"available": True, "avg": 41.9, "min": 41.2, "max": 42.5, "health": "good"})
        sc_qam["modulation"].update({
            "value": "16QAM",
            "secondary": "QPSK",
            "distinct": ["16QAM", "QPSK"],
            "values": [
                {"value": "16QAM", "health": "warning"},
                {"value": "QPSK", "health": "critical"},
            ],
            "health": "critical",
        })
        sample_analysis["summary"]["us_scqam_power_avg"] = 41.9
        current_runtime().update_state(analysis=sample_analysis)

        resp = client.get("/?lang=en")

        assert resp.status_code == 200
        card = _element_by_id(resp.get_data(as_text=True), "metric-us-sc-qam-card")
        status_row = card[card.index('<div class="metric-sub metric-status-row">'):]
        status_row = status_row[:status_row.index("</div>")]
        assert "badge badge-critical" in status_row
        assert "Driving" not in status_row
        assert "Channels" not in status_row
        assert '<div class="metric-sub metric-health-distribution-row">' in card
        assert "Channels:" in card
        assert "3 Marginal" in card
        assert "1 Critical" in card
        assert '<div class="metric-sub metric-health-driver-row">' in card
        assert "Driving:" in card
        assert "Ch 4" in card
        assert "Modulation" in card
        assert "QPSK" in card

    def test_home_signal_family_modulation_row_shows_plain_label_and_colored_values_without_second_status_pill(self, client, sample_analysis):
        _add_mixed_signal_families(sample_analysis)
        ofdma = sample_analysis["summary"]["signal_families"]["upstream"]["families"]["ofdma"]
        ofdma["health"] = "critical"
        ofdma["health_cause"] = "modulation"
        ofdma["power"].update({"available": True, "avg": 49.5, "min": 49.5, "max": 49.5, "health": "warning"})
        ofdma["modulation"].update({
            "value": "4QAM",
            "secondary": "64QAM",
            "distinct": ["4QAM", "64QAM"],
            "values": [
                {"value": "4QAM", "health": "critical"},
                {"value": "64QAM", "health": "good"},
            ],
            "health": "critical",
        })
        sample_analysis["summary"]["us_ofdma_power_avg"] = 49.5
        current_runtime().update_state(analysis=sample_analysis)

        resp = client.get("/?lang=en")

        assert resp.status_code == 200
        card = _element_by_id(resp.get_data(as_text=True), "metric-us-ofdma-card")
        modulation_row = card[card.index('<div class="metric-sub metric-modulation-row">'):]
        modulation_row = modulation_row[:modulation_row.index("</div>")]
        assert '<span class="metric-sub-label">Modulation:</span>' in modulation_row
        assert '<span class="range metric-modulation-value val-crit">4QAM</span>' in modulation_row
        assert '<span class="metric-sub-label metric-modulation-separator">—</span>' in modulation_row
        assert '<span class="range metric-modulation-value val-good">64QAM</span>' in modulation_row
        assert '<span class="range metric-modulation-value val-crit">4QAM — 64QAM</span>' not in modulation_row
        assert '<span class="range metric-modulation-value val-crit">—</span>' not in modulation_row
        assert '<span class="range metric-modulation-value val-crit">Modulation:' not in modulation_row
        assert "badge badge-critical" not in modulation_row

    def test_home_signal_family_modulation_row_renders_single_value_without_separator(self, client, sample_analysis):
        _add_mixed_signal_families(sample_analysis)
        sc_qam = sample_analysis["summary"]["signal_families"]["upstream"]["families"]["sc_qam"]
        sc_qam["modulation"].update({
            "value": "64QAM",
            "secondary": None,
            "distinct": ["64QAM"],
            "values": [{"value": "64QAM", "health": "good"}],
            "health": "good",
        })
        current_runtime().update_state(analysis=sample_analysis)

        resp = client.get("/?lang=en")

        assert resp.status_code == 200
        card = _element_by_id(resp.get_data(as_text=True), "metric-us-sc-qam-card")
        modulation_row = card[card.index('<div class="metric-sub metric-modulation-row">'):]
        modulation_row = modulation_row[:modulation_row.index("</div>")]
        assert '<span class="metric-sub-label">Modulation:</span>' in modulation_row
        assert '<span class="range metric-modulation-value val-good">64QAM</span>' in modulation_row
        assert "metric-modulation-separator" not in modulation_row

    def test_home_signal_family_card_omits_cause_when_status_matches_visible_metric(self, client, sample_analysis):
        _add_mixed_signal_families(sample_analysis)
        ofdm = sample_analysis["summary"]["signal_families"]["downstream"]["families"]["ofdm"]
        ofdm["health"] = "warning"
        ofdm["health_cause"] = "mer"
        current_runtime().update_state(analysis=sample_analysis)

        resp = client.get("/?lang=en")

        assert resp.status_code == 200
        card = _element_by_id(resp.get_data(as_text=True), "metric-ds-ofdm-mer-card")
        status_row = card[card.index('<div class="metric-sub metric-status-row">'):]
        status_row = status_row[:status_row.index("</div>")]
        assert "badge badge-warning" in status_row
        assert "MER" not in status_row

    def test_home_signal_family_cards_show_metric_health_bars(self, client, sample_analysis):
        _add_mixed_signal_families(sample_analysis)
        current_runtime().update_state(analysis=sample_analysis)

        resp = client.get("/?lang=en")

        assert resp.status_code == 200
        html = resp.get_data(as_text=True)
        for element_id, caption in [
            ("metric-ds-sc-qam-power-card", "Channel min-max"),
            ("metric-ds-ofdm-power-card", "Channel min-max"),
            ("metric-ds-sc-qam-snr-card", "Channel min-max"),
            ("metric-ds-ofdm-mer-card", "Channel min-max"),
            ("metric-us-sc-qam-card", "Channel min-max"),
        ]:
            card = _element_by_id(html, element_id)
            assert 'class="metric-range-viz"' in card
            assert caption in card
        ofdma_card = _element_by_id(html, "metric-us-ofdma-card")
        assert 'class="metric-range-viz"' not in ofdma_card

    def test_home_signal_family_health_bar_falls_back_to_value_for_missing_min_max(self, client, sample_analysis):
        _add_mixed_signal_families(sample_analysis)
        family_metric = sample_analysis["summary"]["signal_families"]["downstream"]["families"]["sc_qam"]["snr"]
        family_metric.pop("min")
        family_metric.pop("max")
        current_runtime().update_state(analysis=sample_analysis)

        resp = client.get("/?lang=en")

        assert resp.status_code == 200
        card = _element_by_id(resp.get_data(as_text=True), "metric-ds-sc-qam-snr-card")
        assert 'class="metric-range-viz"' in card
        assert "Channel min-max" in card
        assert "36.0 — 36.0" in card
        assert "None — None" not in card

    def test_home_renders_upstream_signal_family_cards_separately(self, client, sample_analysis):
        _add_mixed_signal_families(sample_analysis)
        current_runtime().update_state(analysis=sample_analysis)

        resp = client.get("/?lang=en")

        assert resp.status_code == 200
        html = resp.get_data(as_text=True)
        scqam_card = _element_by_id(html, "metric-us-sc-qam-card")
        ofdma_card = _element_by_id(html, "metric-us-ofdma-card")
        assert "US POWER (SC-QAM)" in scqam_card
        assert "43.0<span class=\"unit\">dBmV</span>" in scqam_card
        assert "64QAM" in scqam_card
        assert "US POWER (OFDMA)" in ofdma_card
        assert "Unavailable<span class=\"unit\">dBmV</span>" in ofdma_card
        assert "badge badge-warning" in ofdma_card

    def test_home_family_cards_expose_family_sparkline_keys(self, client, sample_analysis):
        _add_mixed_signal_families(sample_analysis)
        current_runtime().update_state(analysis=sample_analysis)

        resp = client.get("/?lang=en")

        assert resp.status_code == 200
        html = resp.get_data(as_text=True)
        assert 'data-spark-key="ds_scqam_power_avg"' in _element_by_id(html, "metric-ds-sc-qam-power-card")
        assert 'data-spark-key="ds_ofdm_power_avg"' in _element_by_id(html, "metric-ds-ofdm-power-card")
        assert 'data-spark-key="ds_scqam_snr_avg"' in _element_by_id(html, "metric-ds-sc-qam-snr-card")
        assert 'data-spark-key="ds_ofdm_mer_avg"' in _element_by_id(html, "metric-ds-ofdm-mer-card")
        assert 'data-spark-key="us_scqam_power_avg"' in _element_by_id(html, "metric-us-sc-qam-card")
        assert 'data-spark-key="us_ofdma_power_avg"' in _element_by_id(html, "metric-us-ofdma-card")

    def test_home_family_cards_use_direction_icons_and_spark_colors(self, client, sample_analysis):
        _add_mixed_signal_families(sample_analysis)
        current_runtime().update_state(analysis=sample_analysis)

        resp = client.get("/?lang=en")

        assert resp.status_code == 200
        html = resp.get_data(as_text=True)
        for element_id in [
            "metric-ds-sc-qam-power-card",
            "metric-ds-ofdm-power-card",
            "metric-ds-sc-qam-snr-card",
            "metric-ds-ofdm-mer-card",
        ]:
            card = _element_by_id(html, element_id)
            assert 'metric-icon ds-signal"><i data-lucide="arrow-down"' in card
            assert 'data-spark-color="#8b5cf6"' in card
        for element_id in ["metric-us-sc-qam-card", "metric-us-ofdma-card"]:
            card = _element_by_id(html, element_id)
            assert 'metric-icon us-signal"><i data-lucide="arrow-up"' in card
            assert 'data-spark-color="#38bdf8"' in card

    def test_home_removes_modulation_context_when_family_cards_include_ranges(self, client, sample_analysis):
        _add_mixed_signal_families(sample_analysis)
        current_runtime().update_state(analysis=sample_analysis)

        resp = client.get("/?lang=en")

        assert resp.status_code == 200
        html = resp.get_data(as_text=True)
        assert 'class="hero-modulation-context"' not in html

    def test_home_surfaces_normal_modulation_context(self, client, sample_analysis):
        current_runtime().update_state(analysis=sample_analysis)

        resp = client.get("/?lang=en")

        assert resp.status_code == 200
        html = resp.get_data(as_text=True)
        assert 'class="hero-modulation-context"' in html
        assert 'data-modulation-dir="ds"' in html
        assert 'data-modulation-dir="us"' in html
        assert "256QAM" in html
        assert "64QAM" in html
        assert 'href="#modulation"' in html
        assert "Modulation Performance" in html

    def test_home_marks_reduced_upstream_modulation_as_explicit_cause(self, client, sample_analysis):
        sample_analysis["summary"].update({
            "health": "warning",
            "health_issues": ["us_modulation_marginal"],
        })
        sample_analysis["us_channels"][0].update({
            "modulation": "32QAM",
            "health": "warning",
            "health_detail": "modulation marginal",
        })
        current_runtime().update_state(analysis=sample_analysis)

        resp = client.get("/?lang=en")

        assert resp.status_code == 200
        html = resp.get_data(as_text=True)
        assert 'data-modulation-dir="us"' in html
        assert "32QAM" in html
        assert "Upstream modulation degraded" in html
        assert "Reduced modulation contributes to this state" in html
        assert 'class="hero-modulation-card hero-modulation-warn"' in html
        assert 'href="#modulation"' in html

    def test_home_marks_tolerated_upstream_modulation_instead_of_normal(self, client, sample_analysis):
        sample_analysis["summary"].update({
            "health": "tolerated",
            "health_issues": ["us_modulation_tolerated"],
        })
        sample_analysis["us_channels"][0].update({
            "modulation": "128QAM",
            "health": "tolerated",
            "health_detail": "modulation tolerated",
        })
        current_runtime().update_state(analysis=sample_analysis)

        resp = client.get("/?lang=en")

        assert resp.status_code == 200
        html = resp.get_data(as_text=True)
        card = html.split('data-modulation-dir="us"', 1)[1].split('class="hero-modulation-card ', 1)[0][:1500]
        assert 'class="hero-modulation-card hero-modulation-tolerated"' in html
        assert "Upstream modulation slightly reduced" in card
        assert "No modulation degradation detected" not in card

    @pytest.mark.parametrize(
        ("issue", "detail", "expected_label"),
        [
            ("ds_modulation_critical", "modulation critical", "Downstream-Modulation kritisch herabgesetzt"),
            ("ds_modulation_marginal", "modulation warning", "Downstream-Modulation herabgesetzt"),
            ("ds_modulation_tolerated", "modulation tolerated", "Downstream-Modulation leicht herabgesetzt"),
        ],
    )
    def test_home_translates_downstream_modulation_issues_in_german_dashboard(
        self, client, sample_analysis, issue, detail, expected_label
    ):
        sample_analysis["summary"].update({
            "health": "critical" if issue == "ds_modulation_critical" else "marginal",
            "health_issues": [issue],
        })
        sample_analysis["ds_channels"][0].update({
            "modulation": "64QAM",
            "health": "critical" if issue == "ds_modulation_critical" else "warning",
            "health_detail": detail,
        })
        current_runtime().update_state(analysis=sample_analysis)

        resp = client.get("/?lang=de")

        assert resp.status_code == 200
        html = resp.get_data(as_text=True)
        # The translation bootstrap JSON carries the report catalog, whose
        # labels are keyed by issue; only the rendered page must not show it.
        rendered, bootstrap = html.split('id="docsight-dashboard-bootstrap">', 1)
        assert issue not in rendered
        if issue.endswith("_tolerated"):
            # Tolerated findings stay out of the findings list; only the modulation card labels them.
            ds_card = rendered.split('data-modulation-dir="ds"', 1)[1].split('class="hero-modulation-card ', 1)[0]
            assert expected_label in ds_card
            assert rendered.count(expected_label) == 1
            translations = json.loads(bootstrap.split("</script>", 1)[0])["translations"]
            assert translations[f"issue_{issue}"] == expected_label
        else:
            assert expected_label in rendered
        assert "Downstream-Details bleiben in der Modulationsansicht" in html

    def test_home_marks_critical_upstream_modulation(self, client, sample_analysis):
        sample_analysis["summary"].update({
            "health": "critical",
            "health_issues": ["us_modulation_critical"],
        })
        sample_analysis["us_channels"][0].update({
            "modulation": "8QAM",
            "health": "critical",
            "health_detail": "modulation critical",
        })
        current_runtime().update_state(analysis=sample_analysis)

        resp = client.get("/?lang=en")

        assert resp.status_code == 200
        html = resp.get_data(as_text=True)
        assert "8QAM" in html
        assert "Upstream modulation critically degraded" in html
        assert 'class="hero-modulation-card hero-modulation-crit"' in html

    def test_home_modulation_context_handles_missing_modulation_without_false_alarm(self, client, sample_analysis):
        for channel in sample_analysis["ds_channels"] + sample_analysis["us_channels"]:
            channel["modulation"] = None
            channel["health"] = "good"
            channel["health_detail"] = ""
        sample_analysis["summary"].update({"health": "good", "health_issues": []})
        current_runtime().update_state(analysis=sample_analysis)

        resp = client.get("/?lang=en")

        assert resp.status_code == 200
        html = resp.get_data(as_text=True)
        assert 'class="hero-modulation-context"' in html
        modulation_context = html[
            html.index('class="hero-modulation-context"'):html.index('class="hero-chart-wrap"')
        ]
        assert ">N/A<" in modulation_context
        assert "Modulation data unavailable" not in modulation_context
        assert "No current QAM value reported by the modem" in modulation_context
        assert "None" not in modulation_context
        assert 'class="hero-modulation-card hero-modulation-warn"' not in modulation_context
        assert 'class="hero-modulation-card hero-modulation-crit"' not in modulation_context

    _BNETZ_CARD = '<span class="metric-label">Broadband Measurement (BNetzA)</span>'
    _NO_AVERAGES = {"download_measured_avg": None, "upload_measured_avg": None}

    @pytest.mark.parametrize("analysis, changes, shown, hidden", [
        ("sample_analysis", _NO_AVERAGES, [], ['id="bnetz-source"']),
        # A share needs a measured average and a booked maximum; otherwise "–" and no bar.
        ("sample_analysis", {"download_measured_avg": None}, ['id="bnetz-source"', 'home-source-value num">&ndash;</strong>'], ['home-source-bar']),
        ("sample_analysis", {"download_max": None}, ['home-source-value num">&ndash;</strong>'], ['home-source-bar']),
        ("sample_analysis", {}, ['<small>% of tariff</small>', 'class="home-source-bar"'], []),
        ("no_docsis_analysis", _NO_AVERAGES, [], [_BNETZ_CARD]),
        ("no_docsis_analysis", {"upload_measured_avg": None}, [_BNETZ_CARD, "748 / 1000"], ["0 / 50 Mbit/s"]),
        ("no_docsis_analysis", {"download_measured_avg": None}, [_BNETZ_CARD, "8 / 50 Mbit/s (16%)"], ["0 / 1000"]),
        # Without a verdict in the protocol the source and the card say so instead of "No deviation".
        ("sample_analysis", {"verdict_download": "unknown", "verdict_upload": "unknown"},
         ['<span class="home-source-meta">Not assessed</span>'], ['home-source-meta">No deviation']),
        ("no_docsis_analysis", {"verdict_download": "ok", "verdict_upload": "unknown"},
         ['<span class="badge badge-muted">Not assessed</span>'], ['badge-good">No deviation']),
    ])
    def test_bnetz_dashboard_shows_only_measured_directions(
        self, request, tmp_path, sample_bnetz_parsed, app, analysis, changes, shown, hidden,
    ):
        mgr = ConfigManager(str(tmp_path / "data_bnetz"))
        mgr.save({"modem_password": "test", "modem_type": "fritzbox"})
        current_runtime().config_manager = mgr
        storage = SnapshotStorage(str(tmp_path / "data_bnetz" / "docsight.db"))
        current_runtime().storage = storage
        BnetzStorage(storage.db_path).save_bnetz_measurement(
            {**sample_bnetz_parsed, **changes})
        current_runtime().update_state(analysis=request.getfixturevalue(analysis))
        with app.test_client() as c:
            html = c.get("/").get_data(as_text=True)
        assert [text for text in shown if text not in html] == []
        assert [text for text in hidden if text in html] == []

    def test_no_docsis_shows_placeholder(self, client, no_docsis_analysis):
        """Generic router with empty channels shows no-DOCSIS placeholder."""
        current_runtime().update_state(analysis=no_docsis_analysis)
        resp = client.get("/")
        assert resp.status_code == 200
        assert b"no-docsis-placeholder" in resp.data
        # DOCSIS-specific sections should NOT appear
        assert b"hero-card" not in resp.data
        assert b"channel-table" not in resp.data

    def test_no_docsis_shows_speedtest_card(self, tmp_path, no_docsis_analysis, app):
        """When has_docsis=false but speedtest is configured, speed card appears."""
        resp = _render_generic_speedtest_dashboard(app, tmp_path, no_docsis_analysis)
        assert resp.status_code == 200
        html = resp.data
        # No-DOCSIS placeholder should still appear
        assert b"no-docsis-placeholder" in html
        # Speed card should appear in the non-DOCSIS section
        assert b"230" in html  # download speed value
        assert b"41" in html   # upload speed value
        assert b"Ping:" in html
        assert b"12 ms" in html

    def test_speedtest_card_uses_signal_family_card_anatomy(self, tmp_path, no_docsis_analysis, app):
        """Speed card follows the same rows, badge, sparkline, and range anatomy as signal-family cards."""
        resp = _render_generic_speedtest_dashboard(app, tmp_path, no_docsis_analysis)
        assert resp.status_code == 200
        card = _element_by_id(resp.get_data(as_text=True), "metric-speed-card")
        assert '<div class="metric-value-row">' in card
        assert 'id="spark-speed"' in card
        assert 'data-spark-key="speedtest_download"' in card
        assert 'data-spark-color="#10b981"' in card
        assert '<div class="metric-sub metric-status-row">' in card
        assert 'badge badge-good' in card
        assert '<div class="metric-sub metric-modulation-row">' in card
        assert "41" in card and "Ping:" in card and "12 ms" in card and "Jitter:" in card and "1.5 ms" in card
        assert '<div class="metric-range-viz"' in card

class TestIndexSegmentUtilizationVisibility:
    def test_index_hides_segment_tab_when_disabled(self, client, config_mgr, sample_analysis):
        config_mgr.save({"segment_utilization_enabled": False})
        current_runtime().config_manager = config_mgr
        current_runtime().update_state(analysis=sample_analysis)
        resp = client.get("/?lang=en")
        assert resp.status_code == 200
        assert b'data-view="segment-utilization"' not in resp.data


class TestIndexLineStatus:
    def _render(self, client, analysis):
        current_runtime().update_state(analysis=analysis)
        resp = client.get("/?lang=en")
        assert resp.status_code == 200
        return resp.get_data(as_text=True)

    def test_good_line_shows_strips_without_callout(self, client, sample_analysis):
        html = self._render(client, sample_analysis)

        assert 'data-line-status="good"' in html
        assert html.count('class="ls-seg ls-good') == 2
        assert "line-status-callout" not in html
        assert "No deviation" in html
        assert "line-status-findings" not in html

    def test_segments_are_buttons_with_one_tab_stop_per_direction(self, client, sample_analysis):
        analysis = deepcopy(sample_analysis)
        second = deepcopy(analysis["ds_channels"][0])
        second.update(channel_id=2, frequency="610 MHz")
        analysis["ds_channels"].append(second)
        html = self._render(client, analysis)

        downstream = html[html.index('class="line-status-row" data-direction="ds"'):html.index('id="ls-detail-ds"')]
        assert downstream.count('<button type="button" class="ls-seg') == 2
        assert downstream.count('tabindex="0"') == 1 and downstream.count('tabindex="-1"') == 1
        assert 'aria-controls="ls-detail-ds"' in downstream and 'aria-expanded="false"' in downstream
        assert 'data-selector="c1_' in downstream
        assert 'role="group"' in downstream
        assert '<div class="ls-detail" id="ls-detail-ds" data-direction="ds" hidden></div>' in html
        assert "js/line-status.js" in html

    def test_upstream_without_ofdma_shows_a_greyed_placeholder_and_note(self, client, sample_analysis):
        assert all(ch.get("channel_family", "sc_qam") != "ofdma" for ch in sample_analysis["us_channels"])
        html = self._render(client, sample_analysis)

        upstream = html[html.index('data-direction="us"'):html.index('class="line-status-ok"')]
        assert upstream.count('class="ls-seg ls-missing"') == 1
        assert 'class="ls-missing-note"' in upstream
        assert "No DOCSIS 3.1/4.0 upstream channel (OFDMA) found" in upstream
        assert html.count('class="ls-seg ls-missing"') == 1

    def test_upstream_with_ofdma_has_no_placeholder(self, client, sample_analysis):
        analysis = deepcopy(sample_analysis)
        analysis["us_channels"][0].update(channel_family="ofdma", modulation="OFDMA", docsis_version="3.1")
        html = self._render(client, analysis)

        assert "ls-missing" not in html

    def test_deviation_is_explained_at_its_channel_and_findings_open(self, client, sample_analysis):
        analysis = deepcopy(sample_analysis)
        analysis["summary"]["health"] = "marginal"
        analysis["summary"]["health_issues"] = ["us_power_marginal_low"]
        analysis["us_channels"][0].update(power=39.0, health="warning", health_detail="power warning low")

        html = self._render(client, analysis)

        assert 'data-line-status="warning"' in html
        assert "ls-seg ls-warning ls-focus" in html
        assert "Upstream · Channel 1 · SC-QAM" in html
        assert "dB below target" in html
        assert 'href="#channels?mode=timeline&amp;dir=us&amp;channel=1"' in html
        assert html.count('class="home-findings-lead">') == 1
        assert 'class="home-findings-lead">Upstream power' in html
        assert "line-status-findings" not in html

    def test_modulation_cause_is_named_with_its_target(self, client, sample_analysis):
        analysis = deepcopy(sample_analysis)
        analysis["summary"]["health"] = "marginal"
        analysis["ds_channels"][0].update(
            channel_family="ofdm", modulation="OFDM", profile_modulation="256QAM", docsis_version="3.1",
            health="warning", health_detail="modulation warning", modulation_health="warning",
        )

        html = self._render(client, analysis)
        downstream = html[html.index('class="line-status-row" data-direction="ds"'):html.index('class="line-status-row" data-direction="us"')]

        assert "· OFDM · 256QAM ·" in downstream
        assert "Downstream · Channel " + str(analysis["ds_channels"][0]["channel_id"]) + " · OFDM · 256QAM" in downstream
        assert '<div class="ls-callout-modulation ls-warning">' in downstream
        assert "Modulation below target" in downstream
        assert "Target ≥ 1024QAM" in downstream

    def test_no_docsis_channels_render_no_line_status(self, client, no_docsis_analysis):
        html = self._render(client, no_docsis_analysis)

        assert "data-line-status" not in html


class TestChannelsPageLayout:
    def test_channel_tables_moved_from_home_to_the_channels_view(self, client, sample_analysis):
        current_runtime().update_state(analysis=sample_analysis)
        html = client.get("/?lang=en").get_data(as_text=True)

        channels_view = html.index('id="view-channels"')
        tables = [i for i in range(len(html)) if html.startswith("dashboard-channel-panel", i)]
        assert len(tables) == 2
        assert all(position > channels_view for position in tables)
        assert html.index('id="channel-panel-status"') < tables[0]
        assert "Channel details" not in html


def _kpi(home, kpi_id):
    start = home.rfind("<div", 0, home.index(f'id="{kpi_id}"'))
    end = home.find('<div class="home-kpi', start + 1)
    return home[start:end if end != -1 else home.index("</section>", start)]


def _dashboard_html(html):
    start = html.index('id="view-dashboard"')
    return html[start:html.index('<div id="view-', start + 1)]


class TestHomeOverview:
    def _render(self, client, analysis, **state):
        current_runtime().update_state(analysis=analysis, **state)
        resp = client.get("/?lang=en")
        assert resp.status_code == 200
        return resp.get_data(as_text=True)

    def test_home_shows_key_figures_instead_of_family_cards(self, client, sample_analysis):
        _add_mixed_signal_families(sample_analysis)
        html = self._render(client, sample_analysis)
        home = _dashboard_html(html)

        for kpi in ("home-kpi-downstream", "home-kpi-upstream", "home-kpi-errors"):
            assert f'id="{kpi}"' in home
        downstream = _kpi(home, "home-kpi-downstream")
        assert 'href="#channels?mode=status"' in downstream
        assert 'data-glossary-term-id="power_level"' in downstream
        assert "dBmV Ø" in downstream
        assert "metric-card" not in home
        assert 'id="metric-ds-sc-qam-power-card"' in _tag_by_id(html, "channel-families", "details")

    def test_error_figure_explains_when_the_modem_reports_no_counters(self, client, sample_analysis):
        sample_analysis["summary"]["errors_supported"] = False
        home = _dashboard_html(self._render(client, sample_analysis))

        errors = _kpi(home, "home-kpi-errors")
        assert "Not reported by this modem" in errors

    def test_speedtest_figure_follows_the_latest_result_and_is_not_repeated_as_a_source(self, client, config_mgr, sample_analysis):
        _configure_speedtest(config_mgr)
        home = _dashboard_html(self._render(client, sample_analysis, speedtest_latest=_latest_speedtest()))

        kpi = _kpi(home, "home-kpi-speedtest")
        assert "<strong class=\"num\">812</strong>" in kpi and "<strong class=\"num\">54</strong>" in kpi and "Ping 12 ms" in kpi
        # Download above upload, each with its arrow and a name for screen readers.
        assert kpi.index('data-lucide="arrow-down"') < kpi.index("812") < kpi.index('data-lucide="arrow-up"') < kpi.index(">54<")
        assert '<span class="sr-only">Download</span>' in kpi and '<span class="sr-only">Upload</span>' in kpi
        assert 'data-glossary-term-id="speedtest"' in kpi
        # The figure above is the speedtest's place on Home; the source row no longer repeats it.
        assert 'class="home-source" href="#speedtest"' not in home

    def test_speedtest_trace_holds_the_last_20_downloads_oldest_first_and_changes_only_with_a_new_one(self, client, config_mgr, sample_analysis, tmp_path):
        _configure_speedtest(config_mgr)
        storage = SnapshotStorage(str(tmp_path / "docsight.db"))
        current_runtime().storage = storage
        SpeedtestStorage(storage.db_path).save_speedtest_results(
            [{"id": i, "timestamp": f"2026-11-{i:02d}T12:00:00Z", "download_mbps": 0 if i == 10 else 200 + i} for i in range(1, 26)]
            + [{"id": 30, "timestamp": "2026-11-20T13:00:00Z"}])  # missing (null) and historical 0 inside the last 20
        home = _dashboard_html(self._render(client, sample_analysis, speedtest_latest=_latest_speedtest()))

        values = ",".join(str(200 + i) for i in range(7, 26) if i != 10)  # both null and 0 are skipped in the trace
        assert f'data-spark-values="{values}"' in _tag_by_id(home, "spark-speed", "canvas")
        # Home's refresh tag stays the same until a new speedtest arrives.
        etag = client.get("/?fragment=dashboard&lang=en").headers["ETag"]
        assert client.get("/?fragment=dashboard&lang=en", headers={"If-None-Match": etag}).status_code == 304
        # The fragment renders without the full glossary, yet matches the tag the page started with.
        assert f'data-etag="{escape(etag)}"' in client.get("/?lang=en").get_data(as_text=True)
        SpeedtestStorage(storage.db_path).save_speedtest_results([{"id": 26, "timestamp": "2026-11-26T12:00:00Z", "download_mbps": 300}])
        assert client.get("/?fragment=dashboard&lang=en", headers={"If-None-Match": etag}).status_code == 200

    @pytest.mark.parametrize("download, status", [(90, "val-good"), (79.6, "val-good"), (60, "val-warn"), (30, "val-bad"), (0, "val-bad")])
    def test_share_of_contract_is_colored_like_the_speedtest_card(self, client, config_mgr, sample_analysis, download, status):
        _configure_speedtest(config_mgr)
        config_mgr.save({"booked_download": 100, "booked_upload": 50})
        latest = {**_latest_speedtest(), "download_mbps": download}
        kpi = _kpi(_dashboard_html(self._render(client, sample_analysis, speedtest_latest=latest)), "home-kpi-speedtest")

        assert f'<span class="{status}">{round(download)}% of contract</span>' in kpi

    @pytest.mark.parametrize("overrides, booked, present, complete", [
        ({"download_mbps": None, "upload_mbps": None, "ping_ms": None, "jitter_ms": None},
         {"booked_download": 100, "booked_upload": 50}, ["—"], False),
        ({"download_mbps": 812.4, "upload_mbps": None, "ping_ms": 12.0},
         {"booked_download": 1000, "booked_upload": 50}, ["812", "—"], False),
        ({"download_mbps": None, "upload_mbps": 54.2, "ping_ms": None}, {}, ["54", "—"], False),
        ({"download_mbps": 0, "upload_mbps": 0, "ping_ms": 12.0},
         {"booked_download": 100, "booked_upload": 50}, ["0", "MBit/s"], True),
    ], ids=["failed", "download-only", "upload-only-unbooked", "measured-zero"])
    def test_dashboard_speedtest_handles_failed_partial_and_real_zero(
        self, client, config_mgr, sample_analysis, no_docsis_analysis, overrides, booked, present, complete,
    ):
        _configure_speedtest(config_mgr)
        if booked:
            config_mgr.save(booked)
        latest = {**_latest_speedtest(), **overrides}
        docsis_kpi = _kpi(_dashboard_html(self._render(client, sample_analysis, speedtest_latest=latest)), "home-kpi-speedtest")
        card = _element_by_id(_dashboard_html(self._render(client, no_docsis_analysis, speedtest_latest=latest)), "metric-speed-card")
        for surface in (docsis_kpi, card):
            assert all(text in surface for text in present)
            assert "None" not in surface and "badge-good" not in surface
            assert ("The last reading failed" in surface) is (not complete)
            if not complete:
                assert "of contract" not in surface and "metric-range-viz" not in surface
                if overrides["download_mbps"] is None and overrides["upload_mbps"] is None:
                    assert "MBit/s" not in surface
        if complete:
            assert "0% of contract" in docsis_kpi
            assert "badge-crit" in card and "metric-range-viz" in card

    def test_a_single_speedtest_leaves_no_empty_trace(self, client, config_mgr, sample_analysis, tmp_path):
        _configure_speedtest(config_mgr)
        storage = SnapshotStorage(str(tmp_path / "docsight.db"))
        current_runtime().storage = storage
        SpeedtestStorage(storage.db_path).save_speedtest_results([{"id": 1, "timestamp": "2026-11-01T12:00:00Z", "download_mbps": 240}])
        kpi = _kpi(_dashboard_html(self._render(client, sample_analysis, speedtest_latest=_latest_speedtest())), "home-kpi-speedtest")

        assert "<strong class=\"num\">812</strong>" in kpi and 'id="spark-speed"' not in kpi

    def test_without_speedtest_there_is_no_speedtest_figure_or_source(self, client, sample_analysis):
        home = _dashboard_html(self._render(client, sample_analysis, speedtest_latest=None))

        assert 'id="home-kpi-speedtest"' not in home
        assert 'href="#speedtest"' not in home

    def test_findings_lead_and_recent_events_sit_below_the_figures(self, client, sample_analysis):
        home = _dashboard_html(self._render(client, sample_analysis))

        assert home.index('class="home-kpis"') < home.index('class="home-split"')
        assert 'class="home-findings-lead">All channels within healthy ranges' in home
        assert "line-status-findings" not in home
        assert 'id="home-events-list" data-empty="No events yet."' in home
        assert 'href="#events"' in home

    def test_channels_values_container_exists_before_the_first_poll(self, client):
        current_runtime().update_state(analysis=None)
        html = client.get("/?lang=en").get_data(as_text=True)

        start = html.index('<div id="channel-current-values">')
        assert 'id="channel-families"' not in html
        assert "dashboard-channel-panel" not in html[start:html.index('<!-- ── Timeline Sub-View', start)]


class TestStatusTrackPlacement:
    def test_correlation_view_has_a_status_track_for_docsis_lines(self, client, config_mgr, sample_analysis):
        _configure_speedtest(config_mgr)  # The correlation view needs a second source.
        current_runtime().update_state(analysis=sample_analysis)
        html = client.get("/?lang=en").get_data(as_text=True)

        view = html[html.index('id="view-correlation"'):html.index('id="correlation-table-card"')]
        assert '<section class="status-track-card glass" id="correlation-status"' in view
        assert "Channel status in this period" in view

    def test_correlation_view_has_no_status_track_without_channels(self, client, config_mgr, no_docsis_analysis):
        _configure_speedtest(config_mgr)
        current_runtime().update_state(analysis=no_docsis_analysis)
        html = client.get("/?lang=en").get_data(as_text=True)

        assert 'id="view-correlation"' in html
        assert 'id="correlation-status"' not in html


class TestHomeNoticePlacement:
    def _notice(self, notice_id, severity):
        return {"id": notice_id, "severity": severity, "title": f"{severity} notice", "body": "Body"}

    def _render(self, client, monkeypatch, analysis, severities=("info", "critical")):
        import app.web as web
        notices = [self._notice(f"{severity[:4]}-1", severity) for severity in severities]
        monkeypatch.setattr(web, "get_active_notices", lambda *args, **kwargs: notices)
        current_runtime().update_state(analysis=analysis)
        return client.get("/?lang=en").get_data(as_text=True)

    def test_an_urgent_notice_leads_on_top_and_the_rest_wait_in_the_notice_center(self, client, monkeypatch, sample_analysis):
        home = _dashboard_html(self._render(client, monkeypatch, sample_analysis))

        assert home.count('class="notice-line ') == 1
        assert home.index('data-notice-id="crit-1"') < home.index('class="line-status')
        assert 'data-notice-id="info-1"' not in home

    def test_an_informational_notice_follows_the_key_figures(self, client, monkeypatch, sample_analysis):
        home = _dashboard_html(self._render(client, monkeypatch, sample_analysis, severities=("info",)))

        assert home.index('class="home-kpis"') < home.index('data-notice-id="info-1"') < home.index('dashboard-trend')

    def test_without_a_line_status_the_notice_stays_on_top(self, client, monkeypatch, no_docsis_analysis):
        home = _dashboard_html(self._render(client, monkeypatch, no_docsis_analysis, severities=("info",)))

        assert home.index('data-notice-id="info-1"') < home.index('no-docsis-placeholder')


class TestFindings:
    """Each finding is told once: the most severe openly, further ones behind a count."""

    def test_further_findings_follow_behind_a_count(self, client, sample_analysis):
        from app.i18n import get_translations

        t = get_translations("en")
        analysis = deepcopy(sample_analysis)
        analysis["summary"].update(
            health="critical", health_issues=["ds_power_marginal", "us_power_marginal_low", "snr_critical"]
        )
        current_runtime().update_state(analysis=analysis)
        html = unescape(_dashboard_html(client.get("/?lang=en").get_data(as_text=True)))

        shown, further = html.split('<details class="line-status-findings">')
        assert "<summary>+2 more</summary>" in further
        assert t["insight_action_snr_critical"] in shown and t["insight_action_snr_critical"] not in further
        for issue in ("us_power_marginal_low", "ds_power_marginal"):
            assert html.count(t[f"insight_action_{issue}"]) == 1
            assert t[f"issue_{issue}_desc"] in further

    def test_a_tolerated_line_names_state_and_advice_once(self, client, sample_analysis):
        from app.i18n import get_translations

        t = get_translations("en")
        analysis = deepcopy(sample_analysis)
        analysis["summary"].update(health="tolerated", health_issues=["us_power_tolerated_high"])
        current_runtime().update_state(analysis=analysis)
        html = unescape(_dashboard_html(client.get("/?lang=en").get_data(as_text=True)))

        assert '<div class="insight-card insight-tolerated">' in html
        assert html.count(t["insights_tolerated"]) == 1
        assert html.count(t["insight_action_tolerated"]) == 1


class TestUpstreamPowerFindings:
    """Low and high upstream power are different situations and get their own advice."""

    def _insight(self, client, sample_analysis, issue, lang="en"):
        analysis = deepcopy(sample_analysis)
        analysis["summary"]["health"] = "critical" if "critical" in issue else "marginal"
        analysis["summary"]["health_issues"] = [issue]
        current_runtime().update_state(analysis=analysis)
        resp = client.get(f"/?lang={lang}")
        assert resp.status_code == 200
        card = re.search(
            r'<div class="insight-explanation">(.*?)</div>.*?<div class="insight-action"><i data-lucide="arrow-right"></i>(.*?)</div>',
            resp.get_data(as_text=True),
            re.S,
        )
        assert card, f"no insight card with an action for {issue} ({lang})"
        return unescape(card.group(1).strip()), unescape(card.group(2).strip())

    @pytest.mark.parametrize("severity", ["critical", "marginal"])
    def test_low_power_uses_its_own_description_and_action(self, client, sample_analysis, severity):
        from app.i18n import get_translations

        t = get_translations("en")
        low_desc, low_action = self._insight(client, sample_analysis, f"us_power_{severity}_low")
        high_desc, high_action = self._insight(client, sample_analysis, f"us_power_{severity}_high")

        assert low_desc == t[f"issue_us_power_{severity}_low_desc"]
        assert low_action == t[f"insight_action_us_power_{severity}_low"]
        assert high_desc == t[f"issue_us_power_{severity}_high_desc"]
        assert high_action == t[f"insight_action_us_power_{severity}"]
        assert low_desc != high_desc and low_action != high_action
        assert "attenuation" in low_desc

    def test_german_separates_low_and_high_advice(self, client, sample_analysis):
        for severity in ("critical", "marginal"):
            low = self._insight(client, sample_analysis, f"us_power_{severity}_low", "de")
            high = self._insight(client, sample_analysis, f"us_power_{severity}_high", "de")
            assert all(low) and all(high)
            assert low[0] != high[0] and low[1] != high[1]


class TestLowUpstreamPowerDashboard:
    """Only low upstream power reads as marginal everywhere; stored critical history still renders."""

    @staticmethod
    def _render(client, analysis):
        current_runtime().update_state(analysis=analysis)
        resp = client.get("/?lang=en")
        assert resp.status_code == 200
        return resp.get_data(as_text=True)

    @staticmethod
    def _only_low_analysis():
        return analyze({
            "channelDs": {"docsis30": [{
                "channelID": 1, "frequency": "602 MHz", "powerLevel": "3.0",
                "modulation": "256QAM", "mse": "-35.0", "corrErrors": 0, "nonCorrErrors": 0,
            }], "docsis31": []},
            "channelUs": {"docsis30": [
                {"channelID": 3, "frequency": "37 MHz", "powerLevel": "34.8", "modulation": "64QAM", "multiplex": "ATDMA"},
                {"channelID": 4, "frequency": "44 MHz", "powerLevel": "42.0", "modulation": "64QAM", "multiplex": "ATDMA"},
            ], "docsis31": []},
        })

    def test_only_low_upstream_power_renders_marginal_with_low_advice(self, client):
        from app.i18n import get_translations

        t = get_translations("en")
        html = self._render(client, self._only_low_analysis())

        assert 'class="hero-card glass dashboard-hero health-warn"' in html
        assert 'data-line-status="warning"' in html
        assert '<div class="insight-card insight-warn">' in html
        assert "insight-crit" not in html
        assert t["issue_us_power_marginal_low_desc"] in unescape(html)
        assert t["insight_action_us_power_marginal_low"] in unescape(html)
        assert f'<span class="badge badge-warn" title="{t["ch_power_warning_low"]}">' in html
        assert "badge badge-crit" not in html

    def test_stored_critical_low_snapshot_still_renders(self, client):
        from app.i18n import get_translations

        t = get_translations("en")
        old = self._only_low_analysis()
        old["analysis_meta"] = {
            "analyzer_schema": 3,
            "threshold_profile": {"id": "docsight.thresholds_vfkd", "version": "1.1.0"},
        }
        old["summary"].update(health="critical", health_issues=["us_power_critical_low"])
        old["us_channels"][0].update(
            health="critical", power_health="critical", health_detail="power critical low"
        )

        html = unescape(self._render(client, old))

        assert 'class="hero-card glass dashboard-hero health-crit"' in html
        assert '<div class="insight-card insight-crit">' in html
        assert t["issue_us_power_critical_low"] in html
        assert t["issue_us_power_critical_low_desc"] in html
        assert t["insight_action_us_power_critical_low"] in html
        assert f'<span class="badge badge-crit" title="{t["ch_power_critical_low"]}">' in html


def test_report_dialog_lists_only_what_the_letter_and_pdf_contain(client, sample_analysis):
    from bs4 import BeautifulSoup

    current_runtime().update_state(analysis=sample_analysis)
    soup = BeautifulSoup(client.get("/?lang=en").get_data(as_text=True), "html.parser")

    items = [li.get_text(" ", strip=True) for li in soup.select(".report-builder-list li")]

    assert items == [
        "Signal summary",
        "Speedtests, Connection Monitor and journal entries from the period, when available",
        "BNetzA measurement and before/after comparison, if included",
        "Editable complaint letter text plus a PDF package",
    ]


@pytest.mark.parametrize("change", ["error", "analysis", "lang"])
def test_dashboard_fragment_answers_304_until_what_it_shows_changes(client, sample_analysis, change):
    """The refresh fragment carries an ETag over its own markup: unchanged it answers 304, anything
    Home shows differently gives a new ETag, and the full page names the ETag of its fragment."""
    current_runtime().update_state(analysis=sample_analysis)
    first = client.get("/?fragment=dashboard&lang=en")
    etag = first.headers["ETag"]
    assert first.status_code == 200 and "no-cache" in first.headers["Cache-Control"]
    page = client.get("/?lang=en").get_data(as_text=True)
    assert unescape(re.search(r'data-etag="([^"]+)"', page).group(1)) == etag  # quoted like the header
    gzipped = client.get("/?fragment=dashboard&lang=en", headers={"Accept-Encoding": "gzip"}).headers["ETag"]
    assert gzipped == "W/" + etag  # compression weakens the tag, the comparison stays weak
    for tag, encoding in ((etag, "identity"), (etag, "gzip"), (gzipped, "gzip")):
        unchanged = client.get("/?fragment=dashboard&lang=en", headers={"If-None-Match": tag, "Accept-Encoding": encoding})
        assert unchanged.status_code == 304 and not unchanged.data
    lang = "en"
    if change == "error":
        current_runtime().update_state(error="Modem unreachable")
    elif change == "analysis":
        current_runtime().update_state(analysis={**sample_analysis, "summary": {**sample_analysis["summary"], "ds_total": 32}})
    else:
        lang = "de"
    changed = client.get(f"/?fragment=dashboard&lang={lang}", headers={"If-None-Match": etag})
    assert changed.status_code == 200 and changed.headers["ETag"] != etag
