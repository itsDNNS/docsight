"""Tests for Home dashboard modulation context."""

import pytest

from app.signal_health_view import build_home_modulation_context


def _context(issues, ds_channels=None, us_channels=None):
    analysis = {
        "summary": {"health_issues": issues},
        "ds_channels": ds_channels if ds_channels is not None else [{"modulation": "256QAM"}],
        "us_channels": us_channels if us_channels is not None else [{"modulation": "64QAM"}],
    }
    return {entry["dir"]: entry for entry in build_home_modulation_context(analysis)}


@pytest.mark.parametrize("issue, health, reported", [
    ("ds_modulation_critical", "crit", "ds_modulation_critical"),
    ("ds_modulation_marginal", "warn", "ds_modulation_marginal"),
    ("ds_modulation_tolerated", "tolerated", "ds_modulation_tolerated"),
])
def test_downstream_modulation_issues_set_downstream_health(issue, health, reported):
    context = _context([issue])

    assert context["ds"]["health"] == health
    assert context["ds"]["issue"] == reported
    assert context["us"]["health"] == "good"


def test_legacy_upstream_warn_issue_still_maps_to_marginal():
    context = _context(["us_modulation_warn"])

    assert context["us"]["health"] == "warn"
    assert context["us"]["issue"] == "us_modulation_marginal"
    assert context["ds"]["health"] == "good"


def test_profile_modulation_is_used_when_channel_modulation_is_unknown():
    context = _context([], ds_channels=[
        {"modulation": "OFDM", "profile_modulation": "4096QAM"},
        {"modulation": "256QAM"},
    ])

    assert context["ds"]["primary"] == "256QAM"
    assert context["ds"]["secondary"] == "4096QAM"
    assert context["ds"]["count"] == 2
