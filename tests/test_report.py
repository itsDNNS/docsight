"""Tests for incident report generation."""

import io
import sys
import os

import pytest
from pypdf import PdfReader

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))

from app.modules.reports.report import (
    IncidentReport, generate_report, generate_incident_report, generate_complaint_text,
    _format_threshold_table, _default_warn_thresholds, _get_report_strings, REPORT_STRINGS,
)


MOCK_ANALYSIS = {
    "summary": {
        "ds_total": 2, "us_total": 1,
        "ds_power_min": -1.2, "ds_power_max": 5.3, "ds_power_avg": 2.1,
        "us_power_min": 42.0, "us_power_max": 48.5, "us_power_avg": 45.0,
        "ds_snr_min": 33.5, "ds_snr_avg": 37.2,
        "ds_correctable_errors": 12543, "ds_uncorrectable_errors": 23,
        "health": "good", "health_issues": [],
    },
    "ds_channels": [
        {"channel_id": 1, "frequency": "114 MHz", "power": 2.1, "snr": 37.2,
         "modulation": "256QAM", "correctable_errors": 100, "uncorrectable_errors": 0, "health": "good"},
        {"channel_id": 2, "frequency": "122 MHz", "power": -8.5, "snr": 26.1,
         "modulation": "256QAM", "correctable_errors": 5000, "uncorrectable_errors": 23, "health": "warning"},
    ],
    "us_channels": [
        {"channel_id": 1, "frequency": "37 MHz", "power": 45.0,
         "modulation": "64QAM", "multiplex": "ATDMA", "health": "good"},
    ],
}

MOCK_SNAPSHOTS = [
    {"timestamp": "2026-02-04T10:00:00", "summary": MOCK_ANALYSIS["summary"],
     "ds_channels": MOCK_ANALYSIS["ds_channels"], "us_channels": MOCK_ANALYSIS["us_channels"]},
    {"timestamp": "2026-02-05T10:00:00", "summary": {
        **MOCK_ANALYSIS["summary"], "health": "critical", "ds_snr_min": 22.0,
        "us_power_max": 55.0, "ds_uncorrectable_errors": 50000,
        "health_issues": ["snr_critical", "us_power_critical_high"]},
     "ds_channels": MOCK_ANALYSIS["ds_channels"], "us_channels": MOCK_ANALYSIS["us_channels"]},
]


def test_generate_report_returns_pdf():
    pdf = generate_report(MOCK_SNAPSHOTS)
    assert isinstance(pdf, bytes)
    assert pdf[:5] == b"%PDF-"
    assert len(pdf) > 1000


def test_generate_report_no_snapshots():
    pdf = generate_report([])
    assert pdf[:5] == b"%PDF-"


def test_generate_incident_report_without_observed_bounds(monkeypatch):
    from app.modules.reports import report

    aggregate = report._aggregate_report_period

    def without_bounds(*args):
        period_aggregate, start, end = aggregate(*args)
        return {**period_aggregate, "first_observed_at": None, "last_observed_at": None}, start, end

    monkeypatch.setattr(report, "_aggregate_report_period", without_bounds)
    assert generate_incident_report({"name": "Outage"}, [], MOCK_SNAPSHOTS, [], [])[:5] == b"%PDF-"


def test_report_worst_values_keep_raw_mixed_counter_totals():
    analysis = {
        **MOCK_ANALYSIS,
        "summary": {
            **MOCK_ANALYSIS["summary"],
            "errors_supported": True,
            "ds_correctable_errors": 9900,
            "ds_uncorrectable_errors": 1100,
            "ds_uncorr_pct": 1.0,
        },
    }

    text = _report_text([analysis])
    assert "Correctable Errors (max): 9,900" in text
    assert "Uncorrectable Errors (max): 1,100" in text


def test_generate_report_with_config():
    pdf = generate_report(MOCK_SNAPSHOTS,
                          config={"isp_name": "Vodafone", "modem_type": "FRITZ!Box 6690"},
                          connection_info={"max_downstream_kbps": 1000000, "max_upstream_kbps": 50000})
    assert pdf[:5] == b"%PDF-"
    assert len(pdf) > 5000


def test_generate_report_wraps_long_german_health_issues(monkeypatch):
    issue_render = {}
    downstream_heading = {}
    original_multi_cell = IncidentReport.multi_cell
    original_cell = IncidentReport.cell

    def spy_multi_cell(self, w, h=None, text="", *args, **kwargs):
        is_issue_line = text.startswith("Probleme:")
        if is_issue_line:
            issue_render.update({
                "w": w,
                "h": h,
                "align": kwargs.get("align"),
                "new_x": kwargs.get("new_x"),
                "new_y": kwargs.get("new_y"),
                "before_x": self.x,
                "before_y": self.y,
                "left_margin": self.l_margin,
            })
        result = original_multi_cell(self, w, h, text, *args, **kwargs)
        if is_issue_line:
            issue_render.update({"after_x": self.x, "after_y": self.y})
        return result

    def spy_cell(self, w=None, h=None, text="", *args, **kwargs):
        if text == "Downstream-Kanäle":
            downstream_heading.update({"x": self.x, "y": self.y})
        return original_cell(self, w, h, text, *args, **kwargs)

    monkeypatch.setattr(IncidentReport, "multi_cell", spy_multi_cell)
    monkeypatch.setattr(IncidentReport, "cell", spy_cell)
    analysis = {
        **MOCK_ANALYSIS,
        "summary": {
            **MOCK_ANALYSIS["summary"],
            "health_issues": [
                "ds_power_critical",
                "ds_power_marginal",
                "ds_power_tolerated",
                "us_power_critical_low",
                "us_power_critical_high",
                "us_power_marginal_low",
                "us_power_marginal_high",
                "us_power_tolerated_low",
                "us_power_tolerated_high",
                "snr_critical",
                "snr_marginal",
                "snr_tolerated",
                "us_modulation_critical",
                "us_modulation_marginal",
                "uncorr_errors_high",
                "uncorr_errors_critical",
            ],
        },
    }

    generate_report(
        [{"timestamp": "2026-05-01T00:00:00Z", **analysis}],
        lang="de",
    )

    assert issue_render["w"] == 0
    assert issue_render["h"] == 6
    assert issue_render["align"] == "L"
    assert issue_render["new_x"] == "LMARGIN"
    assert issue_render["new_y"] == "NEXT"
    assert issue_render["before_x"] == issue_render["left_margin"]
    assert issue_render["after_x"] == issue_render["left_margin"]
    assert issue_render["after_y"] > issue_render["before_y"] + 6
    assert downstream_heading == {
        "x": issue_render["left_margin"],
        "y": issue_render["after_y"] + 2,
    }


def _report_text(snapshots, **kwargs):
    return "\n".join(page.extract_text() for page in
                     PdfReader(io.BytesIO(generate_report(snapshots, **kwargs))).pages)


def test_report_projects_historical_worst_values():
    text = _report_text(MOCK_SNAPSHOTS)
    assert "CRITICAL health: 1" in text
    assert "Total Measurements: 2" in text
    assert "55.0 dBmV (threshold:" in text
    assert "22.0 dB (threshold:" in text
    assert "Uncorrectable Errors (max): 50,000" in text


def test_report_projects_worst_channels():
    text = _report_text(MOCK_SNAPSHOTS)
    section = text.split("Most Problematic Downstream Channels", 1)[1]
    assert "Channel 2: unhealthy in 2/2 measurements (100%)" in section
    assert "Channel 1: unhealthy" not in section


def test_format_threshold_table_uses_real_values():
    rows = _format_threshold_table()
    assert len(rows) > 0
    categories = {r["category"] for r in rows}
    assert "DS Power" in categories
    assert "US Power" in categories
    assert "SNR/MER" in categories
    # Check that values come from active thresholds, not hardcoded
    ds_256 = [r for r in rows if r["category"] == "DS Power" and r["variant"] == "256QAM"]
    assert len(ds_256) == 1
    assert "-4.0" in ds_256[0]["good"]
    assert "13.0" in ds_256[0]["good"]
    # Upstream modulation thresholds
    us_mod = [r for r in rows if r["category"] == "US Modulation"]
    assert len(us_mod) == 1
    assert "16" in us_mod[0]["tolerated"]
    assert "4" in us_mod[0]["critical"]


def test_threshold_table_has_no_critical_lower_bound_for_upstream_power():
    rows = _format_threshold_table()
    us_rows = {r["variant"]: r for r in rows if r["category"] == "US Power"}
    ds_256 = next(r for r in rows if r["category"] == "DS Power" and r["variant"] == "256QAM")

    # Low upstream power is rated at most marginal, so only the maximum is critical.
    assert us_rows["sc_qam"]["critical"] == "<= 53.0 dBmV"
    assert us_rows["ofdma"]["critical"] == "<= 50.0 dBmV"
    assert ds_256["critical"] == "-8.0 to 16.0 dBmV"


def test_threshold_table_names_no_lower_ofdma_bound_but_the_plausible_minimum():
    """Low OFDMA power is not rated; only levels below P1.6min (17 dBmV) are."""
    rows = _format_threshold_table()
    us_rows = {r["variant"]: r for r in rows if r["category"] == "US Power"}

    assert us_rows["ofdma"]["good"] == "17.0 to 47.0 dBmV"
    assert us_rows["ofdma"]["tolerated"] == "17.0 to 48.0 dBmV"
    assert us_rows["sc_qam"]["good"] == "41.1 to 47.0 dBmV"
    assert us_rows["sc_qam"]["tolerated"] == "37.1 to 51.0 dBmV"


def test_default_warn_thresholds():
    warn = _default_warn_thresholds()
    assert "ds_power" in warn
    assert "us_power" in warn
    assert "snr" in warn
    # 256QAM warning: -6.0 to 15.0
    assert "-6.0" in warn["ds_power"]
    assert "15.0" in warn["ds_power"]
    # VFKD SC-QAM upstream tolerated: 37.1 to 51.0 (DOCSight convention)
    assert "37.1" in warn["us_power"]
    assert "51.0" in warn["us_power"]
    # SNR 256QAM warning_min: 31.0
    assert "31.0" in warn["snr"]


def test_generate_report_with_none_channel_values():
    """Regression test for #112: Arris CM3500B sends None for some channel fields."""
    analysis_with_nones = {
        "summary": MOCK_ANALYSIS["summary"],
        "ds_channels": [
            {"channel_id": 1, "frequency": None, "power": None, "snr": None,
             "modulation": None, "correctable_errors": None, "uncorrectable_errors": None, "health": "good"},
        ],
        "us_channels": [
            {"channel_id": 1, "frequency": None, "power": None,
             "modulation": None, "multiplex": None, "health": "good"},
        ],
    }
    snapshots_with_nones = [
        {"timestamp": "2026-02-27T12:00:00", "summary": MOCK_ANALYSIS["summary"],
         "ds_channels": analysis_with_nones["ds_channels"],
         "us_channels": analysis_with_nones["us_channels"]},
    ]
    pdf = generate_report(snapshots_with_nones)
    assert isinstance(pdf, bytes)
    assert pdf[:5] == b"%PDF-"

    text = "\n".join(
        page.extract_text() or ""
        for page in PdfReader(io.BytesIO(pdf)).pages
    )
    assert "1 - - N/A N/A good" in text
    assert "1 - good" in text
    assert "1 0.0" not in text


def test_complaint_text_uses_real_thresholds():
    text = generate_complaint_text(MOCK_SNAPSHOTS)
    # Should contain real active threshold values
    assert "-6.0 to 15.0 dBmV" in text
    assert "37.1 to 51.0 dBmV" in text
    assert ">= 31.0 dB" in text


def test_complaint_text_includes_comparison_evidence():
    comparison_data = {
        "period_a": {
            "from": "2026-03-01T00:00:00Z",
            "to": "2026-03-01T23:59:00Z",
            "snapshots": 2,
            "health_distribution": {"good": 2},
        },
        "period_b": {
            "from": "2026-03-08T00:00:00Z",
            "to": "2026-03-08T23:59:00Z",
            "snapshots": 1,
            "health_distribution": {"critical": 1},
        },
        "delta": {
            "ds_power": 1.1,
            "ds_snr": -2.7,
            "us_power": 0.3,
            "uncorr_errors": 127,
            "verdict": "degraded",
        },
    }

    text = generate_complaint_text(MOCK_SNAPSHOTS, comparison_data=comparison_data)

    assert "Before/After comparison evidence:" in text
    assert "Overall verdict: Degraded." in text
    assert "Average DS SNR delta: -2.70 dB." in text
    assert "Uncorrectable error delta: 127." in text


def test_complaint_text_localizes_comparison_evidence_in_german():
    comparison_data = {
        "period_a": {
            "from": "2026-03-17T23:00:00Z",
            "to": "2026-03-18T22:59:00Z",
            "snapshots": 23,
            "health_distribution": {"good": 20, "tolerated": 3},
        },
        "period_b": {
            "from": "2026-03-18T23:00:00Z",
            "to": "2026-03-19T20:11:00Z",
            "snapshots": 29,
            "health_distribution": {"good": 29},
        },
        "delta": {
            "ds_power": 0.8,
            "ds_snr": -1.2,
            "us_power": -0.4,
            "uncorr_errors": 11,
            "verdict": "degraded",
        },
    }

    text = generate_complaint_text(
        MOCK_SNAPSHOTS,
        lang="de",
        comparison_data=comparison_data,
    )

    assert "Vorher/Nachher-Vergleich als Nachweis:" in text
    assert "Verglichen wurde 2026-03-17 23:00 bis 2026-03-18 22:59 mit 2026-03-18 23:00 bis 2026-03-19 20:11." in text
    assert "Messpunkte: Zeitraum A 23, Zeitraum B 29." in text
    assert "Gesamtbewertung: Verschlechtert." in text
    assert "Dominanter Gesundheitsstatus wechselte von Gut (87%) zu Gut (100%)." in text


def test_complaint_text_falls_back_to_english_for_unknown_language():
    text = generate_complaint_text(MOCK_SNAPSHOTS, lang="zz")
    assert "Key findings:" in text
    assert "Worst downstream power:" in text


@pytest.mark.parametrize("lang", sorted(REPORT_STRINGS))
def test_complaint_text_closes_with_localized_placeholders(lang):
    strings = REPORT_STRINGS[lang]
    placeholders = strings["complaint_closing"].splitlines()[1:]
    assert all(p.startswith("[") and p[1].isupper() for p in placeholders)
    text = generate_complaint_text(MOCK_SNAPSHOTS, lang=lang)
    assert text.endswith("\n".join([strings["complaint_closing_label"], *placeholders]))


def test_complaint_text_trims_customer_details_in_closing():
    text = generate_complaint_text(
        MOCK_SNAPSHOTS,
        lang="de",
        customer_name=" Max Mustermann ",
        customer_number=" KD-123456 ",
        customer_address=" Musterstraße 1\n12345 Musterstadt\n",
    )
    assert text.endswith("Mit freundlichen Grüßen\nMax Mustermann\nKD-123456\nMusterstraße 1\n12345 Musterstadt")


def test_generate_report_accepts_comparison_evidence():
    comparison_data = {
        "period_a": {
            "from": "2026-03-01T00:00:00Z",
            "to": "2026-03-01T23:59:00Z",
            "snapshots": 2,
            "health_distribution": {"good": 2},
        },
        "period_b": {
            "from": "2026-03-08T00:00:00Z",
            "to": "2026-03-08T23:59:00Z",
            "snapshots": 1,
            "health_distribution": {"critical": 1},
        },
        "delta": {
            "ds_power": 1.1,
            "ds_snr": -2.7,
            "us_power": 0.3,
            "uncorr_errors": 127,
            "verdict": "degraded",
        },
    }

    pdf = generate_report(MOCK_SNAPSHOTS, comparison_data=comparison_data)

    assert pdf[:5] == b"%PDF-"
    assert len(pdf) > 1000

def test_generate_report_embeds_customer_details_in_complaint_closing():
    pdf = generate_report(
        MOCK_SNAPSHOTS,
        lang="de",
        customer_name="Max Mustermann",
        customer_number="KD-123456",
        customer_address="Musterstraße 1\n12345 Musterstadt",
    )
    text = "\n".join(
        page.extract_text() or ""
        for page in PdfReader(io.BytesIO(pdf)).pages
    )

    assert "Max Mustermann" in text
    assert "KD-123456" in text
    assert "Musterstraße 1" in text
    assert "12345 Musterstadt" in text
    assert "[Ihr Name]" not in text
    assert "[Kundennummer]" not in text
    assert "[Adresse]" not in text


def test_generate_incident_report_embeds_customer_details_in_complaint_closing():
    incident = {
        "name": "Repeated outages",
        "status": "open",
        "description": "Recurring signal loss during the evening.",
        "start_date": "2026-05-01",
        "end_date": "2026-05-03",
    }
    pdf = generate_incident_report(
        incident,
        entries=[],
        snapshots=MOCK_SNAPSHOTS,
        speedtests=[],
        bnetz_list=[],
        config={"isp_name": "Vodafone", "modem_type": "FRITZ!Box 6690"},
        connection_info={"max_downstream_kbps": 1000000, "max_upstream_kbps": 50000},
        lang="de",
        customer_name="Max Mustermann",
        customer_number="KD-123456",
        customer_address="Musterstraße 1\n12345 Musterstadt",
    )
    text = "\n".join(
        page.extract_text() or ""
        for page in PdfReader(io.BytesIO(pdf)).pages
    )

    assert "Max Mustermann" in text
    assert "KD-123456" in text
    assert "Musterstraße 1" in text
    assert "12345 Musterstadt" in text
    assert "[Ihr Name]" not in text
    assert "[Kundennummer]" not in text
    assert "[Adresse]" not in text


def test_report_names_low_and_high_upstream_power_differently_in_every_language():
    assert len(REPORT_STRINGS) == 24
    for lang, strings in REPORT_STRINGS.items():
        labels = strings["issue_labels"]
        for severity in ("critical", "marginal", "tolerated"):
            low, high = labels[f"us_power_{severity}_low"], labels[f"us_power_{severity}_high"]
            assert low and high and low != high, f"{lang}/{severity}"


def _low_upstream_snapshot(timestamp, *, schema, version, health, issue, channel_health, detail):
    return {
        "timestamp": timestamp,
        "analysis_meta": {
            "analyzer_schema": schema,
            "threshold_profile": {"id": "docsight.thresholds_vfkd", "version": version},
        },
        "summary": {**MOCK_ANALYSIS["summary"], "health": health, "health_issues": [issue]},
        "ds_channels": MOCK_ANALYSIS["ds_channels"],
        "us_channels": [{
            "channel_id": 3, "frequency": "37 MHz", "power": 34.8, "modulation": "64QAM",
            "multiplex": "ATDMA", "docsis_version": "3.0", "health": channel_health,
            "power_health": channel_health, "health_detail": detail,
        }],
    }


def test_report_keeps_stored_critical_low_and_drops_it_for_new_marginal_snapshots():
    old = _low_upstream_snapshot(
        "2026-11-01T10:00:00", schema=3, version="1.1.0", health="critical",
        issue="us_power_critical_low", channel_health="critical", detail="power critical low",
    )
    new = _low_upstream_snapshot(
        "2026-11-02T10:00:00", schema=4, version="1.2.0", health="marginal",
        issue="us_power_marginal_low", channel_health="warning", detail="power warning low",
    )

    old_text = _report_text([old])
    new_text = _report_text([new])

    assert "CRITICAL health: 1" in old_text
    assert "34.8 dBmV is below expected minimum (35.0 dBmV)" in old_text
    assert "CRITICAL health: 0" in new_text
    assert "below expected minimum" not in new_text


@pytest.mark.parametrize(
    "health, expected",
    [("good", "good"), ("tolerated", "tolerated"), ("marginal", "marginal"),
     ("warning", "marginal"), ("critical", "critical")],
)
def test_channel_health_colours_match_the_rating(health, expected):
    pdf = IncidentReport()
    colours = {
        "good": (39, 174, 96), "tolerated": (132, 204, 22),
        "marginal": (243, 156, 18), "critical": (231, 76, 60),
    }

    # Channels report "warning" where the summary says "marginal"; neither is critical.
    assert pdf._health_color(health) == colours[expected]



def test_incident_report_never_loads_files_named_by_an_attachment(tmp_path):
    from PIL import Image

    secret = tmp_path / "server-image.png"
    Image.new("RGB", (4, 4)).save(secret)
    svg = (
        '<svg xmlns="http://www.w3.org/2000/svg" xmlns:xlink="http://www.w3.org/1999/xlink" '
        f'width="10" height="10" viewBox="0 0 10 10"><image width="10" height="10" xlink:href="{secret}"/></svg>'
    ).encode()
    entry = {"date": "2026-05-01", "title": "Outage", "attachments": [{"id": 1, "mime_type": "image/png"}]}

    pdf = generate_incident_report(
        {"name": "Outage", "start_date": "2026-05-01", "end_date": "2026-05-01"},
        entries=[entry], snapshots=MOCK_SNAPSHOTS, speedtests=[], bnetz_list=[],
        attachment_loader=lambda _id: {"data": svg},
    )

    assert b"/Subtype /Image" not in bytes(pdf)


def test_report_pdf_carries_the_evidence_of_the_period_and_nothing_empty():
    evidence = {
        "speedtests": [
            {"timestamp": "2026-05-01T10:00:00Z", "download_mbps": 0, "upload_mbps": 20.5,
             "ping_ms": 12, "jitter_ms": None, "packet_loss_pct": None},
            {"timestamp": "2026-05-01T11:00:00Z", "download_mbps": None, "upload_mbps": None,
             "download_human": "0 Mbps", "upload_human": "0", "ping_ms": None, "jitter_ms": None, "packet_loss_pct": None},
        ],
        "bnetz_list": [{"date": "2026-05-02", "tariff": "Cable 1000", "provider": "Example ISP",
                        "download_max_tariff": 1000, "download_measured_avg": 400,
                        "verdict_download": "deviation", "verdict_upload": "ok"}],
        "cm_targets": [{"label": "Gateway", "host": "192.0.2.1", "sample_count": 104,
                        "packet_loss_pct": 10.58, "avg_latency_ms": None}],
        "entries": [{"date": "2026-05-03", "title": "Technician visit", "description": "Replaced the splitter."}],
    }
    s = _get_report_strings("en")
    sections = [s["section_speedtest"], s["section_bnetz"], s["section_connection_monitor"], s["section_journal"]]

    text = _report_text(MOCK_SNAPSHOTS, **evidence)

    assert all(section in text for section in sections)
    assert "Gateway (192.0.2.1)" in text and "10.58%" in text
    assert "Replaced the splitter." in text
    assert "-%" not in text  # a missing packet loss is "-", not "-%"
    assert "Average Upload: 20.5 Mbit/s" in text and "Minimum Upload: 20.5 Mbit/s" in text
    failed_only = _report_text(MOCK_SNAPSHOTS, speedtests=[evidence["speedtests"][1]])
    assert s["section_speedtest"] in failed_only and s["speedtest_avg"] not in failed_only
    assert "0 Mbps" not in failed_only and "2026-05-01 11:00 - - - - -" in " ".join(failed_only.split())
    assert s["complaint_bnetz_header"] in text  # the letter cites the measurement, as the text letter does
    assert not any(section in _report_text(MOCK_SNAPSHOTS) for section in sections)


def test_case_pdf_shows_the_connection_monitor_of_the_incident_window():
    pdf = generate_incident_report({"name": "Outages"}, [], [], [], [], cm_targets=[
        {"label": "Gateway", "host": "192.0.2.1", "sample_count": 3, "packet_loss_pct": 0.0, "avg_latency_ms": 12.5}])

    text = "\n".join(page.extract_text() for page in PdfReader(io.BytesIO(pdf)).pages)

    assert _get_report_strings("en")["section_connection_monitor"] in text and "12.5 ms" in text
