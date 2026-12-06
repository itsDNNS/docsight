"""Tests for fritzbox_cable segment utilization collector."""

import time
from unittest.mock import patch, MagicMock
import pytest
from app.collectors.segment_utilization import SegmentUtilizationCollector


SEGMENT_RESPONSE = {
    "lastSampleTime": 1773066360,
    "sampleInterval": 60000,
    "data": [
        {
            "mediaType": "cable",
            "type": "own",
            "downstream": [0.01, 0.02, None, 0.05],
            "upstream": [0.1, 0.2, None, 0.17],
        },
        {
            "mediaType": "cable",
            "type": "total",
            "downstream": [5.0, 6.0, None, 6.2],
            "upstream": [10.0, 11.0, None, 11.4],
        },
    ],
}


@pytest.fixture
def mock_config():
    cfg = MagicMock()
    cfg.get.side_effect = lambda k, d=None: {
        "modem_type": "fritzbox",
        "modem_url": "http://192.168.178.1",
        "modem_user": "admin",
        "modem_password": "secret",
    }.get(k, d)
    cfg.is_segment_utilization_enabled.return_value = True
    return cfg


@pytest.fixture
def mock_storage(tmp_path):
    s = MagicMock()
    s.db_path = str(tmp_path / "test.db")
    return s


@pytest.fixture
def collector(mock_config, mock_storage):
    return SegmentUtilizationCollector(
        config_mgr=mock_config, storage=mock_storage, web=MagicMock()
    )


class TestIsEnabled:
    def test_enabled_when_fritzbox_and_config_true(self, collector):
        assert collector.is_enabled() is True

    def test_disabled_when_not_fritzbox(self, mock_config, mock_storage):
        mock_config.get.side_effect = lambda k, d=None: {
            "modem_type": "arris",
        }.get(k, d)
        c = SegmentUtilizationCollector(config_mgr=mock_config, storage=mock_storage, web=MagicMock())
        assert c.is_enabled() is False

    def test_disabled_when_setting_off(self, mock_config, mock_storage):
        mock_config.is_segment_utilization_enabled.return_value = False
        c = SegmentUtilizationCollector(config_mgr=mock_config, storage=mock_storage, web=MagicMock())
        assert c.is_enabled() is False


class TestCollect:
    @patch("app.collectors.segment_utilization.requests")
    @patch("app.collectors.segment_utilization.fb")
    def test_collect_success(self, mock_fb, mock_requests, collector):
        mock_fb.login.return_value = "test-sid"
        mock_resp = MagicMock()
        mock_resp.status_code = 200
        mock_resp.json.return_value = SEGMENT_RESPONSE
        mock_resp.raise_for_status = MagicMock()
        mock_requests.get.return_value = mock_resp

        result = collector.collect()

        assert result.success is True
        assert result.source == "segment_utilization"
        mock_requests.get.assert_called_once()
        call_kwargs = mock_requests.get.call_args
        assert "AVM-SID test-sid" in call_kwargs[1]["headers"]["AUTHORIZATION"]

    @patch("app.collectors.segment_utilization.requests")
    @patch("app.collectors.segment_utilization.fb")
    def test_collect_stores_last_non_null(self, mock_fb, mock_requests, collector):
        mock_fb.login.return_value = "test-sid"
        mock_resp = MagicMock()
        mock_resp.status_code = 200
        mock_resp.json.return_value = SEGMENT_RESPONSE
        mock_resp.raise_for_status = MagicMock()
        mock_requests.get.return_value = mock_resp

        result = collector.collect()
        assert result.data["ds_total"] == pytest.approx(6.2)
        assert result.data["us_total"] == pytest.approx(11.4)
        assert result.data["ds_own"] == pytest.approx(0.05)
        assert result.data["us_own"] == pytest.approx(0.17)

    @patch("app.collectors.segment_utilization.requests")
    @patch("app.collectors.segment_utilization.fb")
    def test_collect_stores_every_sample_in_one_batch(self, mock_fb, mock_requests, collector):
        mock_requests.get.return_value.json.return_value = SEGMENT_RESPONSE
        collector._last_maintenance = time.time()  # keep the samples raw
        with patch.object(collector._storage, "save_batch", wraps=collector._storage.save_batch) as save_batch:
            assert collector.collect().success is True
        save_batch.assert_called_once()
        assert [row["timestamp"] for row in reversed(collector._storage.get_latest(10))] == [
            "2026-03-09T14:23:00Z", "2026-03-09T14:24:00Z", "2026-03-09T14:26:00Z",
        ]

    @patch("app.collectors.segment_utilization.requests")
    @patch("app.collectors.segment_utilization.fb")
    def test_collect_drops_a_trailing_slash_of_the_modem_url(self, mock_fb, mock_requests, collector, mock_config):
        mock_config.get.side_effect = lambda k, d=None: {"modem_url": "http://192.168.178.1/"}.get(k, d)
        mock_requests.get.return_value.json.return_value = SEGMENT_RESPONSE
        collector.collect()
        assert mock_fb.login.call_args.args[0] == "http://192.168.178.1"
        assert mock_requests.get.call_args.args[0] == "http://192.168.178.1/api/v0/monitor/segment/0"

    @pytest.mark.parametrize("timing", [
        {"lastSampleTime": None},
        {"lastSampleTime": 0},
        {"lastSampleTime": -60},
        {"lastSampleTime": True},
        {"lastSampleTime": "1773066360"},
        {"sampleInterval": 0},
        {"sampleInterval": "60000"},
    ])
    @patch("app.collectors.segment_utilization.requests")
    @patch("app.collectors.segment_utilization.fb")
    def test_collect_rejects_invalid_sample_timing(self, mock_fb, mock_requests, collector, timing):
        body = {key: value for key, value in {**SEGMENT_RESPONSE, **timing}.items() if value is not None}
        mock_requests.get.return_value.json.return_value = body
        result = collector.collect()
        assert result.success is False
        assert "Invalid sample timing" in result.error
        assert collector._storage.get_latest(10) == []

    @patch("app.collectors.segment_utilization.fb")
    def test_collect_login_failure(self, mock_fb, collector):
        mock_fb.login.side_effect = RuntimeError("Auth failed")
        result = collector.collect()
        assert result.success is False
        assert "Auth failed" in result.error


class TestMaintenance:
    @patch("app.collectors.segment_utilization.requests")
    @patch("app.collectors.segment_utilization.fb")
    def test_maintenance_runs_on_first_collect(self, mock_fb, mock_requests, collector):
        mock_fb.login.return_value = "test-sid"
        mock_resp = MagicMock()
        mock_resp.json.return_value = SEGMENT_RESPONSE
        mock_resp.raise_for_status = MagicMock()
        mock_requests.get.return_value = mock_resp

        with patch.object(collector._storage, "downsample", return_value=0) as ds, \
             patch.object(collector._storage, "cleanup", return_value=0) as cl:
            collector.collect()
            ds.assert_called_once()
            cl.assert_called_once()

    @patch("app.collectors.segment_utilization.requests")
    @patch("app.collectors.segment_utilization.fb")
    def test_maintenance_skips_if_recent(self, mock_fb, mock_requests, collector):
        import time
        collector._last_maintenance = time.time()  # pretend we just ran

        mock_fb.login.return_value = "test-sid"
        mock_resp = MagicMock()
        mock_resp.json.return_value = SEGMENT_RESPONSE
        mock_resp.raise_for_status = MagicMock()
        mock_requests.get.return_value = mock_resp

        with patch.object(collector._storage, "downsample") as ds:
            collector.collect()
            ds.assert_not_called()


class TestLastNonNull:
    def test_last_non_null_basic(self):
        from app.collectors.segment_utilization import _last_non_null
        assert _last_non_null([1.0, 2.0, None, 3.0]) == pytest.approx(3.0)

    def test_last_non_null_trailing_nulls(self):
        from app.collectors.segment_utilization import _last_non_null
        assert _last_non_null([1.0, 2.0, None]) == pytest.approx(2.0)

    def test_last_non_null_all_none(self):
        from app.collectors.segment_utilization import _last_non_null
        assert _last_non_null([None, None, None]) is None

    def test_last_non_null_empty(self):
        from app.collectors.segment_utilization import _last_non_null
        assert _last_non_null([]) is None
