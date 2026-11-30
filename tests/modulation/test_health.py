"""Tests for modulation parsing and health classification."""

from app.modules.modulation.engine import (
    _parse_qam_order,
    _canonical_label,
    _distribution_pct,
    _degraded_qam_threshold,
    _health_index_for_group,
)


# ── _parse_qam_order ──

class TestParseQamOrder:
    # Core format/unparseable matrix is covered in tests/test_docsis_utils.py;
    # keep re-export binding + 4096QAM/None checks here.
    def test_4096qam(self):
        assert _parse_qam_order("4096QAM") == 4096

    def test_empty_returns_none(self):
        assert _parse_qam_order("") is None
        assert _parse_qam_order(None) is None


# ── _canonical_label ──

class TestCanonicalLabel:
    # Core canonical-label matrix is covered in tests/test_docsis_utils.py;
    # keep None and 4096QAM checks here.
    def test_empty(self):
        assert _canonical_label("") == ("Unknown", None)
        assert _canonical_label(None) == ("Unknown", None)

    def test_4096qam_label(self):
        assert _canonical_label("4096QAM") == ("4096QAM", 4096)


# ── _distribution_pct ──

class TestDistributionPct:
    def test_empty(self):
        assert _distribution_pct([]) == {}

    def test_all_same(self):
        obs = [("64QAM", 64)] * 10
        result = _distribution_pct(obs)
        assert result == {"64QAM": 100.0}

    def test_mixed(self):
        obs = [("4QAM", 4)] * 1 + [("64QAM", 64)] * 3
        result = _distribution_pct(obs)
        assert result["4QAM"] == 25.0
        assert result["64QAM"] == 75.0

    def test_percentages_sum_to_100(self):
        obs = [("4QAM", 4)] * 3 + [("16QAM", 16)] * 3 + [("256QAM", 256)] * 4
        result = _distribution_pct(obs)
        assert abs(sum(result.values()) - 100.0) < 0.5

    def test_many_modulation_types(self):
        obs = [("4QAM", 4), ("16QAM", 16), ("64QAM", 64),
               ("256QAM", 256), ("OFDM", None)]
        result = _distribution_pct(obs)
        assert len(result) == 5
        assert result["4QAM"] == 20.0



# ── _health_index_for_group (per-protocol scaling) ──

class TestHealthIndexForGroup:
    def test_us_30_at_64qam_is_100(self):
        obs = [("64QAM", 64)] * 10
        assert _health_index_for_group(obs, "us", "3.0") == 100.0

    def test_ds_30_at_256qam_is_100(self):
        obs = [("256QAM", 256)] * 10
        assert _health_index_for_group(obs, "ds", "3.0") == 100.0

    def test_ds_31_at_4096qam_is_100(self):
        obs = [("4096QAM", 4096)] * 10
        assert _health_index_for_group(obs, "ds", "3.1") == 100.0

    def test_us_31_at_1024qam_is_100(self):
        obs = [("1024QAM", 1024)] * 10
        assert _health_index_for_group(obs, "us", "3.1") == 100.0

    def test_us_30_at_qpsk_is_zero(self):
        obs = [("4QAM", 4)] * 10
        assert _health_index_for_group(obs, "us", "3.0") == 0.0

    def test_ds_30_at_qpsk_is_zero(self):
        obs = [("4QAM", 4)] * 10
        assert _health_index_for_group(obs, "ds", "3.0") == 0.0

    def test_us_30_at_16qam_partial(self):
        # log2(16)=4, max=64→log2=6, index = 100*(4-2)/(6-2) = 50
        obs = [("16QAM", 16)] * 10
        assert _health_index_for_group(obs, "us", "3.0") == 50.0

    def test_ds_30_at_64qam_partial(self):
        # log2(64)=6, max=256→log2=8, index = 100*(6-2)/(8-2) = 66.7
        obs = [("64QAM", 64)] * 10
        assert _health_index_for_group(obs, "ds", "3.0") == 66.7

    def test_no_numeric_returns_none(self):
        obs = [("OFDM", None)] * 5
        assert _health_index_for_group(obs, "ds", "3.1") is None

    def test_empty_returns_none(self):
        assert _health_index_for_group([], "us", "3.0") is None

    def test_mixed_qam_us_30(self):
        # 50% 4QAM (log2=2) + 50% 64QAM (log2=6) → avg=4 → 100*(4-2)/(6-2) = 50.0
        obs = [("4QAM", 4)] * 5 + [("64QAM", 64)] * 5
        assert _health_index_for_group(obs, "us", "3.0") == 50.0


class TestDegradedThresholds:
    def test_default_threshold_unchanged(self):
        assert _degraded_qam_threshold("us", "3.0", 16) == 16
        assert _degraded_qam_threshold("ds", "3.0", 16) == 16

    def test_us31_uses_64qam_threshold(self):
        assert _degraded_qam_threshold("us", "3.1", 16) == 64
