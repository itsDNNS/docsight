"""Regression tests for stopping stale modem polls during backup restore."""

from __future__ import annotations

from concurrent.futures import ThreadPoolExecutor
import io
import os
import threading
from unittest.mock import DEFAULT, MagicMock

import pytest

from app.analyzer import analyze
from app.modules.backup import routes as backup_routes
from app.runtime import get_runtime
from app.storage import SnapshotStorage
from tests.collectors.test_modem_collector import _make_collector
from tests.test_backup_restore_verified import _archive


@pytest.fixture
def restore_env(make_config, make_app, builtin_module_loader_factory):
    config = make_config({"modem_type": "fritzbox", "modem_url": "http://192.0.2.1"})
    storage = SnapshotStorage(os.path.join(config.data_dir, "docsis_history.db"))
    events = []
    app = make_app(
        config_manager=config, storage=storage,
        on_config_changed=lambda: events.append("restarted"),
        module_loader_factory=builtin_module_loader_factory(config),
    )
    runtime = get_runtime(app)
    m = _make_collector(analyzer_fn=analyze, storage=storage, web=runtime)
    runtime.modem_collector = m.collector
    return app, storage, runtime, m, events


def test_restore_stops_running_modem_poll_before_replacing_db(restore_env, tmp_path, monkeypatch):
    app, storage, runtime, m, events = restore_env
    storage.update_device_state(60000, "1.0", "203.0.113.1", "::1", "2026-01-01T00:00:00Z")
    storage.save_snapshot({"summary": {"health": "good"}, "ds_channels": [], "us_channels": []})
    empty_db = tmp_path / "empty.db"
    SnapshotStorage(str(empty_db))
    archive = _archive({"docsis_history.db": empty_db.read_bytes()})

    in_flight, release = threading.Event(), threading.Event()

    def wait_for_restore():
        in_flight.set()
        assert release.wait(timeout=5)
        return DEFAULT

    m.driver.get_docsis_data.side_effect = wait_for_restore
    real_restore = backup_routes.restore_backup
    with ThreadPoolExecutor(max_workers=1) as pool:
        poll = pool.submit(m.collector.collect)

        def restore_then_resume(data, data_dir, restored):
            res = real_restore(data, data_dir, restored)
            # Resume the old poll after DB replacement and before on_config_changed().
            release.set()
            poll.result(timeout=5)
            events.append("poll_done")
            return res

        monkeypatch.setattr(backup_routes, "restore_backup", restore_then_resume)
        try:
            assert in_flight.wait(timeout=5)
            response = app.test_client().post(
                "/api/restore", data={"file": (archive, "backup.tar.gz")}, content_type="multipart/form-data",
            )
        finally:
            release.set()
            poll_result = poll.result(timeout=5)

    assert response.status_code == 200
    assert events == ["poll_done", "restarted"]
    assert poll_result.success is False
    assert storage.get_latest_snapshot() is None
    assert storage.get_events() == []
    assert storage.get_device_state() == {}
    assert runtime.get_state().get("analysis") is None


@pytest.mark.parametrize("failure,expected_status,expected_error", [
    (None, 400, "Invalid or damaged backup file"),
    (RuntimeError("disk error"), 500, "Restore failed. See the DOCSight log for details."),
])
def test_restore_restarts_polling_after_rejection_or_failure(
    restore_env, monkeypatch, failure, expected_status, expected_error,
):
    app, _storage, _runtime, m, events = restore_env
    if failure is not None:
        monkeypatch.setattr(backup_routes, "restore_backup", MagicMock(side_effect=failure))

    response = app.test_client().post(
        "/api/restore", data={"file": (io.BytesIO(b"bad"), "backup.tar.gz")}, content_type="multipart/form-data",
    )

    assert response.status_code == expected_status
    assert response.get_json()["error"] == expected_error
    assert events == ["restarted"]
    assert m.collector.collect().success is False
