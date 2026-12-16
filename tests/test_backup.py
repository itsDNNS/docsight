"""Tests for backup and restore functionality."""

import gzip
import json
import os
import sqlite3
import tarfile
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime as real_datetime
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import MagicMock

import pytest
from cryptography.fernet import Fernet
from io import BytesIO
from werkzeug.datastructures import FileStorage

from app.modules.backup import backup as backup_module
from app.modules.backup.backup import (
    BACKUP_META_FILE,
    FORMAT_VERSION,
    MAGIC,
    browse_directory,
    cleanup_old_backups,
    create_backup_to_file,
    list_backups,
    restore_backup,
    validate_backup,
    validate_backup_dir,
)
from app.modules.backup.collector import BackupCollector
from tests.conftest import post_bounded_upload
from tests.fs_helpers import symlink_or_skip


# ── Fixtures ──


@pytest.fixture
def data_dir(tmp_path):
    """Create a minimal data directory with a SQLite DB and config files."""
    d = tmp_path / "data"
    d.mkdir()

    # Create SQLite database with some data
    db_path = d / "docsis_history.db"
    conn = sqlite3.connect(str(db_path))
    conn.execute("PRAGMA journal_mode=WAL")
    conn.execute("CREATE TABLE snapshots (id INTEGER PRIMARY KEY, timestamp TEXT, summary_json TEXT, ds_channels_json TEXT, us_channels_json TEXT)")
    conn.execute("INSERT INTO snapshots VALUES (1, '2026-01-01', '{}', '[]', '[]')")
    # Add a demo row that should be excluded
    conn.execute("ALTER TABLE snapshots ADD COLUMN is_demo INTEGER DEFAULT 0")
    conn.execute("INSERT INTO snapshots (id, timestamp, summary_json, ds_channels_json, us_channels_json, is_demo) VALUES (2, '2026-01-02', '{}', '[]', '[]', 1)")
    conn.execute(
        "CREATE TABLE de_tkg_claim_drafts "
        "(id INTEGER PRIMARY KEY, ticket_ref TEXT, is_demo INTEGER NOT NULL DEFAULT 0)"
    )
    conn.execute(
        "INSERT INTO de_tkg_claim_drafts VALUES (1, 'SYNTHETIC-REAL', 0)"
    )
    conn.execute(
        "INSERT INTO de_tkg_claim_drafts VALUES (2, 'SYNTHETIC-DEMO', 1)"
    )
    for table in ("weather_data", "segment_utilization"):
        conn.execute(f"CREATE TABLE {table} (timestamp TEXT, is_demo INTEGER)")
        conn.executemany(f"INSERT INTO {table} VALUES (?, ?)", [("real", 0), ("demo", 1)])
    conn.commit()
    conn.close()

    # Create config files
    config = {"modem_type": "fritzbox", "poll_interval": 900}
    (d / "config.json").write_text(json.dumps(config))
    (d / ".config_key").write_bytes(Fernet.generate_key())
    (d / ".session_key").write_bytes(b"session-secret")
    (d / ".auth_state").write_bytes(b"auth-state-fingerprint")

    return str(d)


@pytest.fixture
def backup_dir(tmp_path):
    """Create an empty backup directory."""
    d = tmp_path / "backups"
    d.mkdir()
    return str(d)


@pytest.fixture
def backup_path(data_dir, backup_dir):
    """Create an archive through the production file-backed backup path."""
    filename = create_backup_to_file(data_dir, backup_dir)
    return Path(backup_dir) / filename


# ── TestCreateBackup ──


class _FixedDatetime(real_datetime):
    @classmethod
    def now(cls, tz=None):
        return real_datetime(2026, 7, 28, 12, 34, 56, tzinfo=tz)


def _archive_config(archive_path):
    with tarfile.open(archive_path, mode="r:gz") as tar:
        return json.loads(tar.extractfile("config.json").read())


class TestCreateBackup:
    def test_creates_valid_archive(self, backup_path):
        with tarfile.open(backup_path, mode="r:gz") as tar:
            names = tar.getnames()
            assert BACKUP_META_FILE in names
            assert "docsis_history.db" in names
            assert "config.json" in names
            assert ".config_key" in names
            assert ".session_key" not in names
            assert ".auth_state" not in names

    def test_meta_has_required_fields(self, running_app_version, backup_path):
        with tarfile.open(backup_path, mode="r:gz") as tar:
            meta = json.loads(tar.extractfile(BACKUP_META_FILE).read())
            assert meta["magic"] == MAGIC
            assert meta["format_version"] == FORMAT_VERSION
            assert "timestamp" in meta
            assert meta["app_version"] == running_app_version
            assert "tables" in meta

    def test_demo_data_excluded(self, backup_path, tmp_path):
        # Extract the DB from the archive and check demo data is gone
        db_path = tmp_path / "extracted.db"
        with tarfile.open(backup_path, mode="r:gz") as tar:
            db_path.write_bytes(tar.extractfile("docsis_history.db").read())
        conn = sqlite3.connect(db_path)
        for table in ("weather_data", "segment_utilization"):
            assert conn.execute(f"SELECT * FROM {table}").fetchall() == [("real", 0)]
        count = conn.execute("SELECT COUNT(*) FROM snapshots WHERE is_demo = 1").fetchone()[0]
        assert count == 0
        # Non-demo data should still be there
        total = conn.execute("SELECT COUNT(*) FROM snapshots").fetchone()[0]
        assert total == 1
        claim_rows = conn.execute(
            "SELECT ticket_ref, is_demo FROM de_tkg_claim_drafts ORDER BY id"
        ).fetchall()
        assert claim_rows == [("SYNTHETIC-REAL", 0)]
        conn.close()

    def test_handles_missing_db(self, tmp_path):
        """Backup should work even without a database file."""
        d = tmp_path / "empty_data"
        d.mkdir()
        (d / "config.json").write_text("{}")
        backup_dir = tmp_path / "backups"
        filename = create_backup_to_file(str(d), backup_dir)
        with tarfile.open(backup_dir / filename, mode="r:gz") as tar:
            names = tar.getnames()
            assert "docsis_history.db" not in names
            assert BACKUP_META_FILE in names

    def test_backup_uses_data_volume_for_vacuum_workspace(
        self, data_dir, backup_dir, monkeypatch
    ):
        real_temporary_directory = backup_module.tempfile.TemporaryDirectory
        temporary_directories = []

        def checked_temporary_directory(*args, **kwargs):
            temporary_directories.append(kwargs)
            return real_temporary_directory(*args, **kwargs)

        monkeypatch.setattr(
            backup_module.tempfile,
            "TemporaryDirectory",
            checked_temporary_directory,
        )

        create_backup_to_file(data_dir, backup_dir)

        assert len(temporary_directories) == 1
        assert temporary_directories[0]["dir"] == data_dir
        assert temporary_directories[0]["prefix"].startswith(".")

    def test_create_to_file(self, data_dir, backup_dir):
        filename = create_backup_to_file(data_dir, backup_dir)
        assert filename.startswith("docsight_backup_")
        assert filename.endswith(".tar.gz")
        assert os.path.exists(os.path.join(backup_dir, filename))

    def test_create_to_file_uses_atomic_file_backed_archive(
        self, data_dir, backup_dir, monkeypatch
    ):
        """Scheduled backups build on disk and publish atomically without hardlinks."""
        real_replace = os.replace
        real_write_backup_archive = backup_module._write_backup_archive
        replace_calls = []
        work_dirs = []
        no_hardlinks = MagicMock(side_effect=PermissionError("hardlinks unsupported"))

        def checked_replace(src, dst):
            src_path = Path(src)
            dst_path = Path(dst)
            assert src_path.parent == Path(backup_dir)
            assert dst_path.parent == Path(backup_dir)
            assert dst_path.stat().st_size == 0
            assert list_backups(backup_dir) == []
            assert tarfile.is_tarfile(src_path)
            replace_calls.append((src_path, dst_path))
            real_replace(src, dst)

        def checked_archive_write(data_path, archive_target, work_dir=None):
            work_dirs.append(work_dir)
            return real_write_backup_archive(
                data_path, archive_target, work_dir=work_dir
            )

        monkeypatch.setattr(backup_module.os, "link", no_hardlinks)
        monkeypatch.setattr(backup_module.os, "replace", checked_replace)
        monkeypatch.setattr(
            backup_module, "_write_backup_archive", checked_archive_write
        )

        filename = create_backup_to_file(data_dir, backup_dir)
        archive_path = Path(backup_dir) / filename

        no_hardlinks.assert_not_called()
        assert len(replace_calls) == 1
        assert replace_calls[0][1] == archive_path
        assert work_dirs == [data_dir]
        assert archive_path.is_file()
        with tarfile.open(archive_path, mode="r:gz") as tar:
            assert BACKUP_META_FILE in tar.getnames()
            assert "docsis_history.db" in tar.getnames()
            assert "config.json" in tar.getnames()
        assert set(Path(backup_dir).iterdir()) == {archive_path}

    def test_create_to_file_removes_partial_temp_after_archive_failure(
        self, data_dir, backup_dir, monkeypatch
    ):
        """A failed archive write leaves an existing completed backup untouched."""
        completed = Path(backup_dir) / "docsight_backup_2026-07-28_123456.tar.gz"
        completed.write_bytes(b"existing-complete-backup")

        def fail_archive_write(_data_dir, archive_target, work_dir=None):
            assert work_dir == data_dir
            Path(archive_target).write_bytes(b"partial")
            raise RuntimeError("injected archive failure")

        monkeypatch.setattr(backup_module, "datetime", _FixedDatetime)
        monkeypatch.setattr(
            backup_module, "_write_backup_archive", fail_archive_write, raising=False
        )

        with pytest.raises(RuntimeError, match="injected archive failure"):
            create_backup_to_file(data_dir, backup_dir)

        assert completed.read_bytes() == b"existing-complete-backup"
        assert set(Path(backup_dir).iterdir()) == {completed}

    def test_failure_while_archiving_leaves_no_temp_files(self, data_dir, backup_dir, monkeypatch):
        real_add = tarfile.TarFile.add

        def fail_after_databases(tar, name, arcname=None, **kwargs):
            if arcname == "config.json":
                raise OSError("injected failure while archiving")
            real_add(tar, name, arcname=arcname, **kwargs)

        monkeypatch.setattr(tarfile.TarFile, "add", fail_after_databases)
        data_before = set(os.listdir(data_dir))

        with pytest.raises(OSError, match="injected failure while archiving"):
            create_backup_to_file(data_dir, backup_dir)

        assert os.listdir(backup_dir) == []
        assert set(os.listdir(data_dir)) == data_before

    @pytest.mark.parametrize("error", [OSError, KeyboardInterrupt])
    def test_failure_closing_the_temp_file_removes_it(self, data_dir, backup_dir, monkeypatch, error):
        real_close = os.close

        def close_then_fail(fd):
            real_close(fd)
            raise error("injected close failure")

        monkeypatch.setattr(backup_module.os, "close", close_then_fail)

        with pytest.raises(error, match="injected close failure"):
            create_backup_to_file(data_dir, backup_dir)

        assert os.listdir(backup_dir) == []

    def test_uncompressed_limit_includes_tar_padding(self, backup_dir, tmp_path, monkeypatch):
        tiny_dir = tmp_path / "tiny"
        tiny_dir.mkdir()
        (tiny_dir / "config.json").write_text("{}")

        monkeypatch.setattr(backup_module, "MAX_RESTORE_UNCOMPRESSED_BYTES", tarfile.RECORDSIZE)
        published = create_backup_to_file(str(tiny_dir), backup_dir)
        archive_bytes = (Path(backup_dir) / published).read_bytes()
        assert len(gzip.decompress(archive_bytes)) == tarfile.RECORDSIZE
        assert validate_backup(archive_bytes)["magic"] == MAGIC

        monkeypatch.setattr(backup_module, "MAX_RESTORE_UNCOMPRESSED_BYTES", tarfile.RECORDSIZE - 1)
        with pytest.raises(ValueError, match="Backup exceeds maximum uncompressed size"):
            create_backup_to_file(str(tiny_dir), backup_dir)
        with pytest.raises(ValueError, match="Backup exceeds maximum uncompressed size"):
            validate_backup(archive_bytes)
        assert os.listdir(backup_dir) == [published]
        assert os.listdir(tiny_dir) == ["config.json"]

    def test_upload_limit_is_shared_with_restore(self, data_dir, backup_path, monkeypatch):
        from app.modules.backup import routes

        assert routes.MAX_RESTORE_UPLOAD_BYTES == backup_module.MAX_RESTORE_UPLOAD_BYTES
        archive_bytes = backup_path.read_bytes()
        client = TestBackupDownloadRoute._app(data_dir, monkeypatch).test_client()

        def post_archive():
            return client.post(
                "/api/restore/validate",
                data={"file": (BytesIO(archive_bytes), backup_path.name)},
                content_type="multipart/form-data",
            )

        monkeypatch.setattr(routes, "MAX_RESTORE_UPLOAD_BYTES", len(archive_bytes))
        assert post_archive().status_code == 200

        monkeypatch.setattr(routes, "MAX_RESTORE_UPLOAD_BYTES", len(archive_bytes) - 1)
        resp = post_archive()
        assert (resp.status_code, resp.get_json()) == (400, {"error": "File too large"})

    def test_same_second_conflict_and_rotation(self, data_dir, backup_dir, monkeypatch):
        monkeypatch.setattr(backup_module, "datetime", _FixedDatetime)
        base = Path(backup_dir) / "docsight_backup_2026-07-28_123456.tar.gz"
        real_open = os.open

        def collide_once(path, *args, **kwargs):
            if path == str(base) and not base.exists():
                base.write_bytes(b"concurrent-winner")
            return real_open(path, *args, **kwargs)

        monkeypatch.setattr(backup_module.os, "open", collide_once)
        second = create_backup_to_file(data_dir, backup_dir)

        assert second == "docsight_backup_2026-07-28_123456_0001.tar.gz"
        assert base.read_bytes() == b"concurrent-winner"
        for p in Path(backup_dir).iterdir():
            os.utime(p, (1700000000, 1700000000))
        assert cleanup_old_backups(backup_dir, keep=1) == 1
        assert [b["filename"] for b in list_backups(backup_dir)] == [second]
        assert _archive_config(Path(backup_dir) / second)["modem_type"] == "fritzbox"

    def test_twelve_concurrent_same_second_backups_are_all_preserved(
        self, tmp_path, backup_dir, monkeypatch
    ):
        monkeypatch.setattr(backup_module, "datetime", _FixedDatetime)
        sources = []
        for i in range(12):
            src = tmp_path / f"src_{i}"
            src.mkdir()
            (src / "config.json").write_text(json.dumps({"run": i}))
            sources.append(str(src))

        with ThreadPoolExecutor(max_workers=12) as pool:
            names = list(pool.map(lambda s: create_backup_to_file(s, backup_dir), sources))

        assert len(set(names)) == 12
        assert set(os.listdir(backup_dir)) == set(names)
        assert [_archive_config(Path(backup_dir) / name)["run"] for name in names] == list(range(12))

    @pytest.mark.parametrize("fail_at", ["close", "replace"])
    def test_failure_after_reservation_cleans_placeholder_and_temp(
        self, data_dir, backup_dir, monkeypatch, fail_at
    ):
        existing = Path(backup_dir) / "docsight_backup_2026-07-28_123456.tar.gz"
        reserved = Path(backup_dir) / "docsight_backup_2026-07-28_123456_0001.tar.gz"
        existing.write_bytes(b"keep")
        monkeypatch.setattr(backup_module, "datetime", _FixedDatetime)

        if fail_at == "close":
            real_close = os.close

            def fail_close(fd):
                real_close(fd)
                if reserved.exists() and reserved.stat().st_size == 0:
                    raise OSError("injected close failure")

            monkeypatch.setattr(backup_module.os, "close", fail_close)
        else:
            def fail_replace(_src, dst):
                assert Path(dst) == reserved and reserved.stat().st_size == 0
                raise OSError("injected replace failure")

            monkeypatch.setattr(backup_module.os, "replace", fail_replace)

        with pytest.raises(OSError, match="injected"):
            create_backup_to_file(data_dir, backup_dir)

        assert {p.name: p.read_bytes() for p in Path(backup_dir).iterdir()} == {existing.name: b"keep"}


class TestBackupDownloadRoute:
    @staticmethod
    def _app(data_dir, monkeypatch, config=None):
        from app.app_factory import create_app
        from app.modules.backup import routes

        config_mgr = MagicMock()
        config_mgr.data_dir = data_dir
        if config is not None:
            config_mgr.get.side_effect = config.get

        test_app = create_app(config_manager=config_mgr, environ={}, testing=True)
        test_app.config.update(TESTING=True, SECRET_KEY="test-secret")
        test_app.register_blueprint(routes.bp)
        monkeypatch.setattr("app.web_auth._auth_required", lambda **kwargs: False)
        return test_app

    def test_download_is_file_backed_and_cleans_up_on_close(
        self, data_dir, tmp_path, monkeypatch
    ):
        from app.modules.backup import routes

        temp_dir = tmp_path / "manual-backup"
        archive_work_dirs = []

        def make_temp_dir(*args, **kwargs):
            assert kwargs["dir"] == data_dir
            assert kwargs["prefix"].startswith(".")
            temp_dir.mkdir()
            return str(temp_dir)

        real_write_backup_archive = routes._write_backup_archive

        def checked_archive_write(data_path, archive_target, work_dir=None):
            archive_work_dirs.append(work_dir)
            return real_write_backup_archive(
                data_path, archive_target, work_dir=work_dir
            )

        monkeypatch.setattr(
            routes, "_write_backup_archive", checked_archive_write
        )
        monkeypatch.setattr(
            routes, "tempfile", SimpleNamespace(mkdtemp=make_temp_dir), raising=False
        )
        app = self._app(data_dir, monkeypatch)

        response = app.test_client().post("/api/backup", buffered=False)

        assert response.status_code == 200
        assert response.mimetype == "application/gzip"
        assert "attachment" in response.headers["Content-Disposition"]
        assert not isinstance(response.response, BytesIO)
        assert archive_work_dirs == [str(temp_dir)]
        archives = list(temp_dir.glob("*.tar.gz"))
        assert len(archives) == 1
        assert tarfile.is_tarfile(archives[0])

        response.close()

        assert not temp_dir.exists()

    @pytest.mark.parametrize("error", [RuntimeError, KeyboardInterrupt])
    def test_download_cleans_up_after_archive_write_exception(
        self, data_dir, tmp_path, monkeypatch, error
    ):
        from app.modules.backup import routes

        temp_dir = tmp_path / "failed-manual-backup"

        def make_temp_dir(*args, **kwargs):
            assert kwargs["dir"] == data_dir
            assert kwargs["prefix"].startswith(".")
            temp_dir.mkdir()
            return str(temp_dir)

        def fail_archive_write(_data_dir, archive_target, work_dir=None):
            Path(archive_target).write_bytes(b"partial")
            raise error("injected route archive failure")

        monkeypatch.setattr(
            routes, "tempfile", SimpleNamespace(mkdtemp=make_temp_dir), raising=False
        )
        monkeypatch.setattr(
            routes, "_write_backup_archive", fail_archive_write, raising=False
        )
        client = self._app(data_dir, monkeypatch).test_client()

        if error is KeyboardInterrupt:
            with pytest.raises(KeyboardInterrupt):
                client.post("/api/backup")
        else:
            response = client.post("/api/backup")
            assert response.status_code == 500
            assert response.get_json() == {"error": "Backup failed. See the DOCSight log for details."}
        assert not temp_dir.exists()

    def test_download_closes_stream_before_running_registered_cleanup(
        self, data_dir, tmp_path, monkeypatch
    ):
        from flask import Response
        from app.modules.backup import routes

        temp_dir = tmp_path / "close-order-backup"
        close_events = []

        class TrackingIterable:
            def __iter__(self):
                yield b"archive"

            def close(self):
                close_events.append("iterable")

        def make_temp_dir(*args, **kwargs):
            temp_dir.mkdir()
            return str(temp_dir)

        def write_archive(data_path, archive_target, work_dir=None):
            Path(archive_target).write_bytes(b"archive")

        def remove_temp_dir(path, ignore_errors=False):
            assert path == str(temp_dir)
            assert ignore_errors is True
            close_events.append("cleanup")

        monkeypatch.setattr(
            routes, "tempfile", SimpleNamespace(mkdtemp=make_temp_dir), raising=False
        )
        monkeypatch.setattr(routes, "_write_backup_archive", write_archive)
        monkeypatch.setattr(
            routes,
            "send_file",
            lambda *args, **kwargs: Response(
                TrackingIterable(),
                mimetype="application/gzip",
                direct_passthrough=True,
            ),
        )
        monkeypatch.setattr(routes.shutil, "rmtree", remove_temp_dir)
        app = self._app(data_dir, monkeypatch)

        response = app.test_client().post("/api/backup", buffered=False)

        assert close_events == []
        assert next(iter(response.response)) == b"archive"
        assert close_events == []

        response.close()

        assert close_events == ["iterable", "cleanup"]

    @pytest.mark.parametrize("url", ["/api/backup", "/api/backup/scheduled"])
    @pytest.mark.parametrize(
        ("limit_attr", "expected_msg"),
        [
            ("MAX_RESTORE_UPLOAD_BYTES", "Backup exceeds maximum compressed size"),
            ("MAX_RESTORE_UNCOMPRESSED_BYTES", "Backup exceeds maximum uncompressed size"),
        ],
    )
    def test_manual_backup_routes_reject_oversized_backups(
        self, data_dir, monkeypatch, caplog, url, limit_attr, expected_msg
    ):
        backups = Path(data_dir) / "backups"
        backups.mkdir()
        existing = {
            "docsight_backup_2026-01-01_120000.tar.gz": b"keep-a",
            "docsight_backup_2026-01-02_120000.tar.gz": b"keep-b",
        }
        for name, content in existing.items():
            (backups / name).write_bytes(content)

        monkeypatch.setattr(backup_module, limit_attr, 64)
        data_before = set(os.listdir(data_dir))
        client = self._app(
            data_dir, monkeypatch, {"backup_path": str(backups), "backup_retention": 1}
        ).test_client()

        with caplog.at_level("WARNING"):
            response = client.post(url)

        assert response.status_code == 400
        assert response.get_json() == {"error": "Backup exceeds maximum allowed size"}
        assert expected_msg in caplog.text
        assert {p.name: p.read_bytes() for p in backups.iterdir()} == existing
        assert set(os.listdir(data_dir)) == data_before


# ── TestValidateBackup ──


class TestValidateBackup:
    def test_valid_backup(self, backup_path):
        with backup_path.open("rb") as archive:
            meta = validate_backup(archive)
        assert meta["magic"] == MAGIC
        assert meta["has_database"] is True
        assert meta["has_config"] is True
        assert "files" in meta

    def test_accepts_bytes(self, backup_path):
        meta = validate_backup(backup_path.read_bytes())
        assert meta["magic"] == MAGIC

    def test_invalid_archive(self):
        with pytest.raises(ValueError, match="Invalid archive"):
            validate_backup(b"not a tar file")

    def test_missing_meta(self, tmp_path):
        buf = BytesIO()
        with tarfile.open(fileobj=buf, mode="w:gz") as tar:
            info = tarfile.TarInfo(name="random.txt")
            info.size = 5
            tar.addfile(info, BytesIO(b"hello"))
        buf.seek(0)
        with pytest.raises(ValueError, match="Missing backup_meta.json"):
            validate_backup(buf)

    def test_wrong_magic(self, tmp_path):
        buf = BytesIO()
        meta = json.dumps({"magic": "wrong", "format_version": 1}).encode()
        with tarfile.open(fileobj=buf, mode="w:gz") as tar:
            info = tarfile.TarInfo(name=BACKUP_META_FILE)
            info.size = len(meta)
            tar.addfile(info, BytesIO(meta))
        buf.seek(0)
        with pytest.raises(ValueError, match="wrong magic"):
            validate_backup(buf)

    def test_path_traversal_rejected(self):
        buf = BytesIO()
        meta = json.dumps({"magic": MAGIC, "format_version": 1}).encode()
        with tarfile.open(fileobj=buf, mode="w:gz") as tar:
            info = tarfile.TarInfo(name=BACKUP_META_FILE)
            info.size = len(meta)
            tar.addfile(info, BytesIO(meta))
            info2 = tarfile.TarInfo(name="../etc/passwd")
            info2.size = 4
            tar.addfile(info2, BytesIO(b"evil"))
        buf.seek(0)
        with pytest.raises(ValueError, match="Unsafe path"):
            validate_backup(buf)

    def test_rejects_a_decompression_bomb(self, monkeypatch):
        monkeypatch.setattr(backup_module, "MAX_RESTORE_UNCOMPRESSED_BYTES", 64 * 1024)
        archive = _archive({"config.json": bytes(1024 * 1024)})

        with pytest.raises(ValueError, match="Backup exceeds maximum uncompressed size"):
            validate_backup(archive)

    def test_rejects_a_bomb_hidden_after_the_end_of_the_tar(self, monkeypatch):
        monkeypatch.setattr(backup_module, "MAX_RESTORE_UNCOMPRESSED_BYTES", 64 * 1024)
        tar_bytes = gzip.decompress(_archive({}).getvalue())

        with pytest.raises(ValueError, match="Backup exceeds maximum uncompressed size"):
            validate_backup(gzip.compress(tar_bytes + bytes(1024 * 1024)))

    def test_rejects_an_archive_with_too_many_entries(self, monkeypatch):
        monkeypatch.setattr(backup_module, "MAX_BACKUP_MEMBERS", 3)

        validate_backup(_archive({"config.json": b"{}", "b": b""}))
        with pytest.raises(ValueError, match="too many entries"):
            validate_backup(_archive({"config.json": b"{}", "b": b"", "c": b""}))

    def test_rejects_oversized_meta(self, monkeypatch):
        monkeypatch.setattr(backup_module, "MAX_BACKUP_META_BYTES", 16)

        with pytest.raises(ValueError, match="too large"):
            validate_backup(_archive({}))

    @pytest.mark.parametrize("meta", [[MAGIC], "docsight-backup", 1, False])
    def test_rejects_meta_that_is_not_an_object(self, meta):
        with pytest.raises(ValueError, match="not an object"):
            validate_backup(_archive({}, meta=meta))

    @pytest.mark.parametrize("version", ["1", True, 1.0, None, [1]])
    def test_rejects_a_format_version_that_is_not_an_integer(self, version):
        with pytest.raises(ValueError, match="format_version"):
            validate_backup(_archive({}, meta={"magic": MAGIC, "format_version": version}))

    def test_meta_must_be_a_regular_file(self):
        buf = BytesIO()
        with tarfile.open(fileobj=buf, mode="w:gz") as tar:
            info = tarfile.TarInfo(name=BACKUP_META_FILE)
            info.type = tarfile.SYMTYPE
            info.linkname = "/etc/passwd"
            tar.addfile(info)

        with pytest.raises(ValueError, match="Cannot read backup_meta.json"):
            validate_backup(buf.getvalue())


def _archive(files, meta=None):
    """Gzipped tar of a backup_meta.json and the given regular files."""
    meta = {"magic": MAGIC, "format_version": FORMAT_VERSION} if meta is None else meta
    buf = BytesIO()
    with tarfile.open(fileobj=buf, mode="w:gz") as tar:
        for name, content in {BACKUP_META_FILE: json.dumps(meta).encode(), **files}.items():
            info = tarfile.TarInfo(name=name)
            info.size = len(content)
            tar.addfile(info, BytesIO(content))
    buf.seek(0)
    return buf



class TestBrowseAndDeleteRoutes:
    @pytest.mark.parametrize("desktop", [False, True])
    def test_only_the_desktop_app_browses_outside_the_backup_mounts(self, data_dir, tmp_path, monkeypatch, desktop):
        monkeypatch.setenv("DOCSIGHT_DESKTOP_MODE", "1" if desktop else "0")
        client = TestBackupDownloadRoute._app(data_dir, monkeypatch).test_client()

        response = client.get("/api/browse", query_string={"path": str(tmp_path)})

        assert response.status_code == (200 if desktop else 400)
        assert (response.get_json().get("path") == os.path.realpath(tmp_path)) is desktop

    def test_an_empty_path_browses_the_default_backup_mount(self, data_dir, monkeypatch):
        from app.modules.backup import routes

        browsed = []
        monkeypatch.setattr(routes, "browse_directory", lambda path, **kwargs: browsed.append(path) or {})
        TestBackupDownloadRoute._app(data_dir, monkeypatch).test_client().get("/api/browse?path=")

        assert browsed == ["/backup"]

    @pytest.mark.parametrize(("name", "deleted"), [("docsight_backup_20260101_000000.tar.gz", True), ("notes.tar.gz", False)])
    def test_only_listed_backups_can_be_deleted(self, data_dir, monkeypatch, name, deleted):
        backups = Path(data_dir) / "backups"
        backups.mkdir()
        (backups / name).write_bytes(b"x")
        client = TestBackupDownloadRoute._app(data_dir, monkeypatch, {"backup_path": str(backups)}).test_client()

        response = client.delete(f"/api/backup/{name}")

        assert response.status_code == (200 if deleted else 404)
        assert (backups / name).exists() is not deleted

    @pytest.mark.parametrize("backup_path", ["outside", "\\\\server\\share", "//server/share"])
    @pytest.mark.parametrize(("method", "url"), [
        ("post", "/api/backup/scheduled"),
        ("get", "/api/backup/list"),
        ("delete", "/api/backup/docsight_backup_20260101_000000.tar.gz"),
    ], ids=["scheduled", "list", "delete"])
    def test_configured_backup_path_outside_the_backup_mounts_is_rejected(
        self, data_dir, tmp_path, monkeypatch, backup_path, method, url,
    ):
        from app.modules.backup import routes

        monkeypatch.setenv("DOCSIGHT_DESKTOP_MODE", "0")
        outside = tmp_path / "outside"
        outside.mkdir()
        (outside / "docsight_backup_20260101_000000.tar.gz").write_bytes(b"x")
        if backup_path == "outside":
            backup_path = str(outside)
        monkeypatch.setattr(routes, "create_backup_to_file", lambda *a: pytest.fail("backup written"))
        monkeypatch.setattr(routes, "list_backups", lambda *a: pytest.fail("backup path listed"))
        client = TestBackupDownloadRoute._app(data_dir, monkeypatch, {"backup_path": backup_path}).test_client()

        response = getattr(client, method)(url)

        assert (response.status_code, response.get_json()) == (400, {"error": "Path not allowed or not a directory"})
        assert (outside / "docsight_backup_20260101_000000.tar.gz").exists()

    def test_a_backup_directly_on_a_drive_root_can_be_deleted(self, data_dir, monkeypatch):
        monkeypatch.setenv("DOCSIGHT_DESKTOP_MODE", "1")
        root = os.path.abspath(os.sep)
        client = TestBackupDownloadRoute._app(data_dir, monkeypatch, {"backup_path": root}).test_client()

        response = client.delete("/api/backup/docsight_backup_missing.tar.gz")

        # The name passes the path check and is only missing, so nothing is removed.
        assert response.status_code == 404


class TestRestoreRouteErrors:
    """Restore responses carry fixed messages; exception details stay in the log."""

    @staticmethod
    def _upload(client, url):
        return client.post(
            url,
            data={"file": (BytesIO(b"not a backup"), "backup.tar.gz")},
            content_type="multipart/form-data",
        )

    def test_validate_hides_exception_text(self, data_dir, monkeypatch):
        from app.modules.backup import routes

        def reject(_data):
            raise ValueError("Unsafe path in archive: ../etc/passwd")

        monkeypatch.setattr(routes, "validate_backup", reject)
        client = TestBackupDownloadRoute._app(data_dir, monkeypatch).test_client()

        response = self._upload(client, "/api/restore/validate")

        assert response.status_code == 400
        assert response.get_json() == {"valid": False, "error": "Invalid backup file"}

    @pytest.mark.parametrize(
        ("error", "status", "message"),
        [
            (ValueError("integrity check: /data/docsis_history.db"), 400,
             "Invalid or damaged backup file"),
            (OSError("[Errno 13] Permission denied: '/data/config.json'"), 500,
             "Restore failed. See the DOCSight log for details."),
        ],
    )
    def test_restore_hides_exception_text(self, data_dir, monkeypatch, error, status, message):
        from app.modules.backup import routes

        def fail(_data, _data_dir, _restored):
            raise error

        monkeypatch.setattr(routes, "restore_backup", fail)
        client = TestBackupDownloadRoute._app(data_dir, monkeypatch).test_client()

        response = self._upload(client, "/api/restore")

        assert response.status_code == status
        assert response.get_json() == {"error": message}

    def test_upload_is_read_only_up_to_the_limit(self, data_dir, monkeypatch):
        client = TestBackupDownloadRoute._app(data_dir, monkeypatch).test_client()

        response, reads = post_bounded_upload(client, "/api/restore/validate", {
            "file": FileStorage(BytesIO(b"not a backup"), "backup.tar.gz"),
        })

        assert (response.status_code, reads) == (400, [500 * 1024 * 1024 + 1])

    @pytest.mark.parametrize("url", ["/api/restore/validate", "/api/restore"])
    @pytest.mark.parametrize(("filename", "message"), [(None, "No file provided"), ("", "No file selected")])
    def test_rejects_missing_upload(self, data_dir, monkeypatch, url, filename, message):
        client = TestBackupDownloadRoute._app(data_dir, monkeypatch).test_client()
        data = {} if filename is None else {"file": (BytesIO(b""), filename)}

        response = client.post(url, data=data, content_type="multipart/form-data")

        assert response.status_code == 400
        assert response.get_json() == {"error": message}


# ── TestRestore ──


class TestRestore:
    def test_restores_files(self, backup_path, tmp_path):
        restore_dir = str(tmp_path / "restore")
        with backup_path.open("rb") as archive:
            result = restore_backup(archive, restore_dir)
        assert "docsis_history.db" in result["restored_files"]
        assert "config.json" in result["restored_files"]
        assert os.path.exists(os.path.join(restore_dir, "docsis_history.db"))
        assert os.path.exists(os.path.join(restore_dir, "config.json"))

    def test_restored_data_correct(self, backup_path, tmp_path):
        restore_dir = str(tmp_path / "restore")
        with backup_path.open("rb") as archive:
            restore_backup(archive, restore_dir)

        # Check config
        with open(os.path.join(restore_dir, "config.json")) as f:
            config = json.load(f)
        assert config["modem_type"] == "fritzbox"

        # Check DB has non-demo data
        conn = sqlite3.connect(os.path.join(restore_dir, "docsis_history.db"))
        count = conn.execute("SELECT COUNT(*) FROM snapshots").fetchone()[0]
        assert count == 1  # demo row was excluded
        assert conn.execute(
            "SELECT ticket_ref FROM de_tkg_claim_drafts"
        ).fetchall() == [("SYNTHETIC-REAL",)]
        conn.close()

    def test_accepts_bytes(self, backup_path, tmp_path):
        restore_dir = str(tmp_path / "restore")
        result = restore_backup(backup_path.read_bytes(), restore_dir)
        assert len(result["restored_files"]) > 0

    @pytest.mark.parametrize("member_type", [tarfile.LNKTYPE, tarfile.SYMTYPE])
    def test_restores_only_regular_files(self, tmp_path, member_type):
        archive = _archive({".config_key": Fernet.generate_key() + b"\n"})
        buf = BytesIO()
        with tarfile.open(fileobj=archive, mode="r:gz") as source, tarfile.open(fileobj=buf, mode="w:gz") as tar:
            for member in source.getmembers():
                tar.addfile(member, source.extractfile(member))
            link = tarfile.TarInfo(name="config.json")
            link.type = member_type
            link.linkname = BACKUP_META_FILE
            tar.addfile(link)
        restore_dir = tmp_path / "restore"

        result = restore_backup(buf.getvalue(), str(restore_dir))

        assert result["restored_files"] == [".config_key"]
        assert sorted(path.name for path in restore_dir.iterdir()) == [".config_key"]

    def test_limits_the_total_restored_size(self, tmp_path, monkeypatch):
        archive = _archive({"config.json": bytes(40 * 1024), ".config_key": bytes(40 * 1024)})
        monkeypatch.setattr(backup_module, "MAX_RESTORE_UNCOMPRESSED_BYTES", 64 * 1024)
        monkeypatch.setattr(backup_module, "validate_backup", lambda _archive: {"format_version": 1})
        restore_dir = tmp_path / "restore"

        with pytest.raises(ValueError, match="Backup exceeds maximum uncompressed size"):
            restore_backup(archive, str(restore_dir))

        assert list(restore_dir.iterdir()) == []


def test_table_counts_quote_unusual_table_names(tmp_path):
    db_path = tmp_path / "counts.db"
    with sqlite3.connect(db_path) as conn:
        conn.execute('CREATE TABLE "odd]""name" (id INTEGER)')
        conn.execute('INSERT INTO "odd]""name" VALUES (1), (2)')
        conn.execute("CREATE TABLE plain (id INTEGER)")
    conn.close()

    assert backup_module._get_table_counts(str(db_path)) == {'odd]"name': 2, "plain": 0}


# ── TestListAndCleanup ──


class TestListAndCleanup:
    def test_list_nonexistent_dir(self):
        assert list_backups("/nonexistent/path") == []

    def test_list_returns_sorted(self, backup_dir):
        newest_iso = "2026-07-15T10:30:00+00:00"
        newest_mtime = real_datetime.fromisoformat(newest_iso).timestamp()
        for i in range(3):
            path = Path(backup_dir) / f"docsight_backup_2026-01-0{i+1}_120000.tar.gz"
            path.write_bytes(b"fake")
            mtime = newest_mtime - i * 60
            os.utime(path, (mtime, mtime))

        result = list_backups(backup_dir)
        assert len(result) == 3
        # Most recent mtime first, independent of filename
        assert result[0]["filename"] == "docsight_backup_2026-01-01_120000.tar.gz"
        assert result[0]["modified"] == newest_iso

    def test_list_ignores_non_backup_files(self, backup_dir):
        with open(os.path.join(backup_dir, "random.txt"), "w") as f:
            f.write("not a backup")
        assert list_backups(backup_dir) == []

    def test_cleanup_keeps_n(self, backup_dir):
        import time
        for i in range(7):
            fname = f"docsight_backup_2026-01-0{i+1}_120000.tar.gz"
            with open(os.path.join(backup_dir, fname), "wb") as f:
                f.write(b"fake")
            time.sleep(0.01)

        deleted = cleanup_old_backups(backup_dir, keep=3)
        assert deleted == 4
        remaining = list_backups(backup_dir)
        assert len(remaining) == 3

    def test_cleanup_noop_when_few(self, backup_dir):
        fname = "docsight_backup_2026-01-01_120000.tar.gz"
        with open(os.path.join(backup_dir, fname), "wb") as f:
            f.write(b"fake")
        deleted = cleanup_old_backups(backup_dir, keep=5)
        assert deleted == 0


class TestBackupCollectorConfig:
    def test_uses_configured_interval_hours_from_string(self):
        mgr = MagicMock()
        mgr.get.side_effect = lambda key, default=None: {
            "backup_interval_hours": "168",
        }.get(key, default)

        collector = BackupCollector(mgr)

        assert collector.poll_interval_seconds == 168 * 3600

    def test_collect_casts_retention_from_string(self, monkeypatch):
        mgr = MagicMock()
        mgr.data_dir = "/data"
        mgr.get.side_effect = lambda key, default=None: {
            "backup_path": "/backup",
            "backup_retention": "5",
        }.get(key, default)

        calls = {}

        def fake_create_backup_to_file(data_dir, backup_path):
            calls["create"] = (data_dir, backup_path)
            return "docsight_backup_test.tar.gz"

        def fake_cleanup_old_backups(backup_path, keep=5):
            calls["cleanup"] = (backup_path, keep)
            return 0

        monkeypatch.setattr("app.modules.backup.backup.create_backup_to_file", fake_create_backup_to_file)
        monkeypatch.setattr("app.modules.backup.backup.cleanup_old_backups", fake_cleanup_old_backups)

        collector = BackupCollector(mgr)
        result = collector.collect()

        assert result.success is True
        assert calls["create"] == ("/data", os.path.realpath("/backup"))
        assert calls["cleanup"] == (os.path.realpath("/backup"), 5)

    @pytest.mark.parametrize("backup_path", ["/etc", "\\\\server\\share"])
    def test_collector_refuses_a_backup_path_outside_the_backup_mounts(self, monkeypatch, tmp_path, backup_path):
        monkeypatch.setenv("DOCSIGHT_DESKTOP_MODE", "0")
        mgr = MagicMock()
        mgr.data_dir = str(tmp_path)
        mgr.get.side_effect = lambda key, default=None: {"backup_path": backup_path}.get(key, default)
        monkeypatch.setattr("app.modules.backup.backup.list_backups", lambda *a: pytest.fail("backup path listed"))
        monkeypatch.setattr("app.modules.backup.backup.create_backup_to_file", lambda *a: pytest.fail("backup written"))

        result = BackupCollector(mgr).collect()

        assert result.success is False
        assert "Path not allowed" in result.error

    def test_collector_writes_into_the_data_dir(self, monkeypatch, tmp_path):
        monkeypatch.setenv("DOCSIGHT_DESKTOP_MODE", "0")
        monkeypatch.delenv("DATA_DIR", raising=False)
        mgr = MagicMock()
        mgr.data_dir = str(tmp_path)
        mgr.get.side_effect = lambda key, default=None: {"backup_path": str(tmp_path / "backups")}.get(key, default)
        written = []
        monkeypatch.setattr("app.modules.backup.backup.create_backup_to_file", lambda d, dest: written.append(dest) or "f")
        monkeypatch.setattr("app.modules.backup.backup.cleanup_old_backups", lambda *a, **k: 0)

        assert BackupCollector(mgr).collect().success is True
        assert written == [os.path.realpath(tmp_path / "backups")]


class TestValidateBackupDir:
    def test_accepts_the_data_dir_and_a_missing_subdirectory(self, tmp_path, monkeypatch):
        monkeypatch.delenv("DATA_DIR", raising=False)
        target = tmp_path / "data" / "backups" / "new"
        assert validate_backup_dir(str(target), data_dir=str(tmp_path / "data")) == os.path.realpath(target)

    @pytest.mark.parametrize("path", ["/etc", "/", "", "\\\\server\\share", "//server/share", "/\\server\\share"])
    def test_rejects_paths_outside_the_backup_mounts(self, path, tmp_path, monkeypatch):
        monkeypatch.delenv("DATA_DIR", raising=False)
        with pytest.raises(ValueError, match="^Path not allowed: "):
            validate_backup_dir(path, data_dir=str(tmp_path))

    def test_rejects_symlink_escape(self, tmp_path):
        root = tmp_path / "root"
        root.mkdir()
        (tmp_path / "secret").mkdir()
        symlink_or_skip(root / "escape", tmp_path / "secret")
        with pytest.raises(ValueError, match="not allowed"):
            validate_backup_dir(str(root / "escape"), allowed_roots=[str(root)])

    def test_desktop_app_accepts_any_local_directory_but_no_network_path(self, tmp_path):
        assert validate_backup_dir(str(tmp_path), any_local_drive=True) == os.path.realpath(tmp_path)
        with pytest.raises(ValueError, match="^Path not allowed: "):
            validate_backup_dir("\\\\server\\share", any_local_drive=True)


# ── TestBrowseDirectory ──


class TestBrowseDirectory:
    def test_browse_lists_dirs(self, tmp_path):
        root = tmp_path / "browse_root"
        root.mkdir()
        (root / "subdir1").mkdir()
        (root / "subdir2").mkdir()
        (root / "file.txt").write_text("hello")

        result = browse_directory(str(root), allowed_roots=[str(root)])
        real_root = os.path.realpath(root)
        assert result["directories"] == [
            {"name": name, "path": os.path.join(real_root, name)} for name in ("subdir1", "subdir2")
        ]

    def test_browse_hides_hidden_dirs(self, tmp_path):
        root = tmp_path / "hidden_root"
        root.mkdir()
        (root / ".hidden").mkdir()
        (root / "visible").mkdir()

        result = browse_directory(str(root), allowed_roots=[str(root)])
        assert [d["name"] for d in result["directories"]] == ["visible"]

    def test_browse_rejects_outside_allowed(self, tmp_path):
        root = tmp_path / "allowed"
        root.mkdir()
        outside = tmp_path / "outside"
        outside.mkdir()

        with pytest.raises(ValueError, match="not allowed"):
            browse_directory(str(outside), allowed_roots=[str(root)])

    def test_browse_rejects_symlink_escape(self, tmp_path):
        root = tmp_path / "root"
        root.mkdir()
        target = tmp_path / "secret"
        target.mkdir()
        link = root / "escape"
        symlink_or_skip(link, target)

        # Browsing the symlink target should be rejected
        with pytest.raises(ValueError, match="not allowed"):
            browse_directory(str(link), allowed_roots=[str(root)])

    def test_browse_returns_parent(self, tmp_path):
        root = tmp_path / "root"
        sub = root / "child"
        sub.mkdir(parents=True)

        result = browse_directory(str(sub), allowed_roots=[str(root)])
        assert result["parent"] == str(root)

    def test_browse_no_parent_at_root(self, tmp_path):
        root = tmp_path / "root"
        root.mkdir()

        result = browse_directory(str(root), allowed_roots=[str(root)])
        assert result["parent"] is None

    def test_browse_uses_data_dir_as_default_allowed_root(self, tmp_path, monkeypatch):
        data_root = tmp_path / "desktop_data"
        nested = data_root / "exports"
        nested.mkdir(parents=True)

        monkeypatch.setenv("DATA_DIR", str(data_root))

        result = browse_directory(str(data_root))

        assert [d["name"] for d in result["directories"]] == ["exports"]
        assert result["path"] == os.path.realpath(data_root)

    @pytest.mark.parametrize("name", ["nope", "bad\x00name"])
    def test_browse_nonexistent_dir(self, tmp_path, name):
        with pytest.raises(ValueError, match="^Not a directory: "):
            browse_directory(str(tmp_path / name), allowed_roots=[str(tmp_path)])

    def test_browse_navigates_up_to_a_root_that_ends_in_a_separator(self, tmp_path):
        real = Path(os.path.realpath(tmp_path))
        top = real.parents[-2]  # first directory below the filesystem root, e.g. C:\Users or /private

        below = browse_directory(str(top), allowed_roots=[real.anchor])
        at_root = browse_directory(real.anchor, allowed_roots=[real.anchor])

        assert below["parent"] == real.anchor
        assert at_root["parent"] is None
        assert top.name in [d["name"] for d in at_root["directories"]]

    @pytest.mark.parametrize("path", ["\\\\server\\share", "//server/share", "/\\server\\share"])
    def test_browse_rejects_network_paths_before_touching_them(self, path, monkeypatch):
        monkeypatch.setattr(os.path, "realpath", lambda p: pytest.fail("network path was resolved"))
        with pytest.raises(ValueError, match="^Path not allowed: "):
            browse_directory(path, any_local_drive=True)

    def test_browse_reports_unreadable_directories_without_os_details(self, tmp_path, monkeypatch):
        def unreadable(path):
            raise OSError("[WinError 1920] The file cannot be accessed by the system")

        monkeypatch.setattr(os, "listdir", unreadable)
        with pytest.raises(ValueError, match=r"^Cannot read directory: [^\[]*$"):
            browse_directory(str(tmp_path), allowed_roots=[str(tmp_path)])

    def test_desktop_browse_reaches_any_local_directory_and_starts_at_one_that_exists(self, tmp_path):
        (tmp_path / "backups").mkdir()

        anywhere = browse_directory(str(tmp_path), any_local_drive=True)
        missing = browse_directory(str(tmp_path / "gone" / "deeper"), any_local_drive=True)

        assert [d["name"] for d in anywhere["directories"]] == ["backups"]
        assert missing["path"] == anywhere["path"] == os.path.realpath(tmp_path)
