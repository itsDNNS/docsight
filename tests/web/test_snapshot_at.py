"""The snapshot panel asks for the snapshot at a chart point and steps to its neighbours."""

import copy
from unittest.mock import patch

import pytest

from app.runtime import current_runtime
from app.storage import SnapshotStorage

# UTC; Berlin is two hours ahead in October.
TIMES = ["2026-10-06T08:00:00Z", "2026-10-06T08:15:00Z", "2026-10-06T08:30:00Z"]
# Channels behind each uncorrectable total; the first snapshot comes from a release that did not record them.
UNCORRECTABLE_CHANNELS = [None, 2, 1]


@pytest.fixture
def storage(tmp_path, sample_analysis, config_mgr):
    config_mgr.save({"timezone": "Europe/Berlin"})
    storage = SnapshotStorage(str(tmp_path / "snap_at.db"), max_days=36500)
    for index, ts in enumerate(TIMES):
        analysis = copy.deepcopy(sample_analysis)
        analysis["summary"]["ds_uncorrectable_errors"] = 100 + index * 40
        if UNCORRECTABLE_CHANNELS[index] is not None:
            analysis["summary"]["error_counter_coverage"] = {"uncorrectable_channels": UNCORRECTABLE_CHANNELS[index]}
        with patch("app.storage.snapshot.utc_now", return_value=ts):
            storage.save_snapshot(analysis)
    current_runtime().storage = storage
    return storage


def test_nearest_snapshot_to_a_local_chart_time(client, storage):
    data = client.get("/api/snapshots/at?time=2026-10-06T10:20:00").get_json()
    assert data["snapshot"]["timestamp"] == "2026-10-06T10:15:00"
    assert data["previous_uncorrectable"] == 100
    assert data["snapshot"]["summary"]["ds_uncorrectable_errors"] == 140
    assert data["has_previous"] is True and data["has_next"] is True
    assert "raw_data" not in data["snapshot"]

    # Ties and points past either end resolve to the closest snapshot there is.
    assert client.get("/api/snapshots/at?time=2026-10-06T10:22:30").get_json()["snapshot"]["timestamp"] == "2026-10-06T10:15:00"
    assert client.get("/api/snapshots/at?time=2026-10-06T09:00:00").get_json()["snapshot"]["timestamp"] == "2026-10-06T10:00:00"
    assert client.get("/api/snapshots/at?time=2026-10-06T23:00:00").get_json()["snapshot"]["timestamp"] == "2026-10-06T10:30:00"


def test_stepping_to_the_previous_and_next_snapshot(client, storage):
    first = client.get("/api/snapshots/at?time=2026-10-06T10:15:00&step=-1").get_json()
    assert first["snapshot"]["timestamp"] == "2026-10-06T10:00:00"
    assert first["has_previous"] is False and first["previous_uncorrectable"] is None

    last = client.get("/api/snapshots/at?time=2026-10-06T10:15:00&step=1").get_json()
    assert last["snapshot"]["timestamp"] == "2026-10-06T10:30:00"
    assert last["has_next"] is False
    assert (last["snapshot"]["summary"]["ds_uncorrectable_channels"], last["previous_uncorrectable_channels"]) == (1, 2)

    assert client.get("/api/snapshots/at?time=2026-10-06T10:30:00&step=1").status_code == 404


@pytest.mark.parametrize("url, rows", [
    ("/api/trends?range=1d&end=2026-10-06T12:00", lambda data: data),
    ("/api/correlation?hours=24&end=2026-10-06T12:00&sources=modem", lambda data: data),
    ("/api/comparison?from_a=2026-10-06T00:00:00Z&to_a=2026-10-06T23:59:59Z&from_b=2026-10-07T00:00:00Z&to_b=2026-10-07T23:59:59Z",
     lambda data: data["period_a"]["timeseries"]),
])
def test_views_that_count_new_errors_get_the_channels_behind_each_total(client, storage, url, rows):
    assert [row["ds_uncorrectable_channels"] for row in rows(client.get(url).get_json())] == UNCORRECTABLE_CHANNELS


@pytest.mark.parametrize("query", [
    "", "?time=yesterday", "?time=2026-10-06T10:15:00&step=2",
    "?time=2026-10-06T10:15:00garbage", "?time=2026-10-06T10:15:00%2B02:00",
])
def test_invalid_requests_are_rejected(client, storage, query):
    assert client.get("/api/snapshots/at" + query).status_code == 400


def test_a_minute_without_seconds_is_accepted(client, storage):
    assert client.get("/api/snapshots/at?time=2026-10-06T10:15").get_json()["snapshot"]["timestamp"] == "2026-10-06T10:15:00"


def test_the_route_does_not_shadow_a_snapshot_lookup(client, storage):
    stored = storage.get_snapshot_list()[0]
    assert client.get(f"/api/snapshots/{stored}").status_code == 200


def test_a_snapshot_lookup_leaves_out_the_raw_modem_data(client, tmp_path, sample_analysis):
    storage = SnapshotStorage(str(tmp_path / "raw.db"), max_days=36500)
    with patch("app.storage.snapshot.utc_now", return_value=TIMES[0]):
        storage.save_snapshot(sample_analysis, raw_data={"downstream": [], "upstream": []})
    current_runtime().storage = storage
    stored = storage.get_snapshot_list()[0]
    assert storage.get_snapshot(stored)["raw_data"] is not None
    assert "raw_data" not in client.get(f"/api/snapshots/{stored}").get_json()
