"""Tests for snapshot endpoints."""

import sqlite3

import pytest

from app.storage import SnapshotStorage
from app.runtime import current_runtime
from app.tz import local_today
from tests.conftest import error_counter_coverage

class TestSnapshotsAPI:
    @pytest.fixture
    def storage_with_data(self, tmp_path, sample_analysis):
        storage = SnapshotStorage(str(tmp_path / "snap_test.db"), max_days=7)
        storage.save_snapshot(sample_analysis)
        return storage

    def test_snapshots_list(self, client, storage_with_data):
        current_runtime().storage = storage_with_data
        resp = client.get("/api/snapshots")
        assert resp.status_code == 200
        data = resp.get_json()
        assert isinstance(data, list)
        assert len(data) >= 1

    def test_snapshots_list_no_storage(self, client):
        current_runtime().storage = None
        resp = client.get("/api/snapshots")
        assert resp.status_code == 200
        assert resp.get_json() == []

    def test_snapshot_by_timestamp(self, client, storage_with_data):
        current_runtime().storage = storage_with_data
        timestamps = storage_with_data.get_snapshot_list()
        resp = client.get(f"/api/snapshots/{timestamps[0]}")
        assert resp.status_code == 200
        data = resp.get_json()
        assert "summary" in data
        assert "ds_channels" in data

    def test_snapshot_not_found(self, client, storage_with_data):
        current_runtime().storage = storage_with_data
        resp = client.get("/api/snapshots/1999-01-01T00:00:00Z")
        assert resp.status_code == 404

    def test_snapshot_api_preserves_raw_values_and_null_comparable_ratio(self, client, tmp_path, sample_analysis):
        sample_analysis["summary"].update({
            "errors_supported": True,
            "ds_correctable_errors": None,
            "ds_uncorrectable_errors": 1000,
            "ds_comparable_correctable_errors": None,
            "ds_comparable_uncorrectable_errors": None,
            "ds_uncorr_pct": None,
            "error_counter_coverage": error_counter_coverage(
                total=1, correctable=0, uncorrectable=1, comparable=0, partial=1,
            ),
        })
        storage = SnapshotStorage(str(tmp_path / "partial.db"), max_days=7)
        storage.save_snapshot(sample_analysis)
        current_runtime().storage = storage

        timestamp = storage.get_snapshot_list()[0]
        response = client.get(f"/api/snapshots/{timestamp}")

        assert response.status_code == 200
        summary = response.get_json()["summary"]
        assert summary["ds_correctable_errors"] is None
        assert summary["ds_uncorrectable_errors"] == 1000
        assert summary["ds_uncorr_pct"] is None



_BEFORE_AND_AFTER_BERLIN_MIDNIGHT = ["2020-01-01T22:30:00Z", "2020-01-01T23:30:00Z"]


@pytest.mark.parametrize(("payload", "status", "kept"), [
    ({"date": "2020-01-02"}, 200, _BEFORE_AND_AFTER_BERLIN_MIDNIGHT[1:]),
    ({"date": "2020-01-32"}, 400, _BEFORE_AND_AFTER_BERLIN_MIDNIGHT),
    ({"date": "2999-01-01"}, 400, _BEFORE_AND_AFTER_BERLIN_MIDNIGHT),
    ({"date": "0001-01-01"}, 400, _BEFORE_AND_AFTER_BERLIN_MIDNIGHT),
    ({"date": local_today("Europe/Berlin")}, 200, []),
    (["2020-01-02"], 400, _BEFORE_AND_AFTER_BERLIN_MIDNIGHT),
])
def test_history_before_a_local_day_can_be_deleted(storage_client, payload, status, kept):
    client, storage, _ = storage_client
    current_runtime().config_manager.save({"timezone": "Europe/Berlin"})
    with sqlite3.connect(storage.db_path) as conn:
        conn.executemany(
            "INSERT INTO snapshots (timestamp, summary_json, ds_channels_json, us_channels_json) VALUES (?, '{}', '[]', '[]')",
            [(ts,) for ts in _BEFORE_AND_AFTER_BERLIN_MIDNIGHT],
        )

    response = client.post("/api/history/delete-before", json=payload)

    assert response.status_code == status
    assert sorted(storage.get_snapshot_list()) == kept


def test_a_failed_history_deletion_is_reported(storage_client, monkeypatch):
    client, storage, _ = storage_client
    monkeypatch.setattr(storage, "delete_history_before", lambda *_: (_ for _ in ()).throw(RuntimeError("locked")))

    response = client.post("/api/history/delete-before", json={"date": "2020-01-02"})

    assert response.status_code == 500 and response.get_json()["success"] is False


def test_history_deletion_without_storage_is_unavailable(storage_client):
    client, _, _ = storage_client
    current_runtime().storage = None

    response = client.post("/api/history/delete-before", json={"date": "2020-01-02"})

    assert (response.status_code, response.get_json()) == (503, {"success": False, "error": "Storage not initialized"})
