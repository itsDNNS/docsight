"""Backup and restore for DOCSight data.

Creates tar.gz archives containing the SQLite database (via VACUUM INTO
for consistency), config files, and encryption keys.  No Flask dependency.
"""

import contextlib
import gzip
import itertools
import json
import logging
import os
import shutil
import sqlite3

from cryptography.fernet import Fernet

from app.modules.connection_monitor.migrations import MIGRATIONS as CONNECTION_MONITOR_MIGRATIONS
from app.storage.cleanup import purge_demo_rows
from app.web_auth import desktop_mode_requested
from app.storage.migrations import CORE_MIGRATIONS, run_migrations
from app.storage.sqlite import (
    consistent_copy,
    database_write_lock,
    open_read,
    open_readonly,
    replace_contents,
    verify_database,
    write_transaction,
)
from app.version import get_app_version
import tarfile
import tempfile
import zlib
from datetime import datetime, timezone
from contextlib import ExitStack
from io import BytesIO
from pathlib import Path

log = logging.getLogger("docsis.backup")

# Files under data_dir to include in backups and to restore. Never the cookie
# signing state (.session_key, .auth_state): it would let a backup forge sessions.
DATA_FILES = [
    "docsis_history.db", "connection_monitor.db",
    "config.json", ".config_key",
]

BACKUP_META_FILE = "backup_meta.json"
FORMAT_VERSION = 1
MAGIC = "docsight-backup"
MAX_BACKUP_META_BYTES = 1024 * 1024
MAX_BACKUP_MEMBERS = 1000
MAX_RESTORE_UPLOAD_BYTES = 500 * 1024 * 1024
MAX_RESTORE_UNCOMPRESSED_BYTES = 2 * 1024 * 1024 * 1024


class BackupTooLargeError(ValueError):
    """Raised when a backup exceeds a restore size limit."""


def _check_archive_size(size):
    if size > MAX_RESTORE_UPLOAD_BYTES:
        raise BackupTooLargeError("Backup exceeds maximum compressed size")


def _check_uncompressed_size(size):
    if size > MAX_RESTORE_UNCOMPRESSED_BYTES:
        raise BackupTooLargeError("Backup exceeds maximum uncompressed size")


def _get_table_counts(db_path):
    """Return {table_name: row_count} for all user tables."""
    counts = {}
    try:
        with open_readonly(db_path) as conn:
            tables = [r[0] for r in conn.execute(
                "SELECT name FROM sqlite_master WHERE type='table' AND name NOT LIKE 'sqlite_%'"
            ).fetchall()]
            for table in tables:
                quoted = '"' + table.replace('"', '""') + '"'
                counts[table] = conn.execute(
                    f"SELECT COUNT(*) FROM {quoted}"  # noqa: S608
                ).fetchone()[0]
    except Exception as e:
        log.warning("Could not read table counts: %s", e)
    return counts


def _vacuum_db(data_dir, db_name, dest_path):
    """Create a consistent copy of a database using VACUUM INTO.

    Also removes demo data (is_demo=1) from the copy when applicable.
    """
    src = os.path.join(data_dir, db_name)
    if not os.path.exists(src):
        return False

    consistent_copy(src, dest_path)
    if db_name == "docsis_history.db":
        with write_transaction(dest_path) as conn:
            log.info("Removed %d demo rows from the backup copy", purge_demo_rows(conn))
    return True


def _write_backup_archive(data_dir, archive_target, work_dir=None):
    """Write a backup archive to a path or binary file object."""
    db_files = {"docsis_history.db", "connection_monitor.db"}
    if work_dir is None:
        work_dir = data_dir

    with tempfile.TemporaryDirectory(
        prefix=".docsight-backup-work-", dir=work_dir
    ) as tmp:
        # Vacuum all databases for consistent copies
        vacuumed = {}
        for db_name in db_files:
            db_copy = os.path.join(tmp, db_name)
            vacuumed[db_name] = _vacuum_db(data_dir, db_name, db_copy)

        main_copy = os.path.join(tmp, "docsis_history.db")
        meta = {
            "magic": MAGIC,
            "format_version": FORMAT_VERSION,
            "timestamp": datetime.now(timezone.utc).isoformat(),
            "app_version": get_app_version(),
            "tables": _get_table_counts(main_copy) if vacuumed.get("docsis_history.db") else {},
        }
        meta_path = os.path.join(tmp, BACKUP_META_FILE)
        with open(meta_path, "w") as f:
            json.dump(meta, f, indent=2)

        raw_context = (
            open(archive_target, "wb")
            if isinstance(archive_target, (str, bytes, os.PathLike))
            else contextlib.nullcontext(archive_target)
        )
        with raw_context as raw:
            with gzip.GzipFile(filename="", mode="wb", fileobj=raw) as gz:
                with tarfile.open(fileobj=gz, mode="w") as tar:
                    tar.add(meta_path, arcname=BACKUP_META_FILE)
                    for db_name, has_db in vacuumed.items():
                        if has_db:
                            tar.add(os.path.join(tmp, db_name), arcname=db_name)
                    for fname in DATA_FILES:
                        if fname in db_files:
                            continue  # already added via vacuum copy
                        fpath = os.path.join(data_dir, fname)
                        if os.path.exists(fpath):
                            tar.add(fpath, arcname=fname)
                _check_uncompressed_size(gz.tell())
            _check_archive_size(raw.tell())


def backup_filename():
    return datetime.now().strftime("docsight_backup_%Y-%m-%d_%H%M%S.tar.gz")


def positive_int(config_mgr, key, default):
    """Return a positive integer setting, or default when it is invalid or not positive."""
    try:
        value = int(config_mgr.get(key, default))
    except (TypeError, ValueError):
        return default
    return value if value > 0 else default


def create_backup_to_file(data_dir, dest_dir):
    """Create a backup and atomically publish it in dest_dir.

    Returns:
        Filename of the created backup.
    """
    os.makedirs(dest_dir, exist_ok=True)
    stem = backup_filename().removesuffix(".tar.gz")

    temp_fd, temp_path = tempfile.mkstemp(
        prefix=f".{stem}.", suffix=".tmp", dir=dest_dir
    )
    dest_path = None
    try:
        os.close(temp_fd)
        _write_backup_archive(data_dir, temp_path, work_dir=data_dir)
        for index in itertools.count():
            filename = f"{stem}.tar.gz" if index == 0 else f"{stem}_{index:04d}.tar.gz"
            candidate = os.path.join(dest_dir, filename)
            try:
                dest_fd = os.open(candidate, os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600)
            except FileExistsError:
                continue
            dest_path = candidate
            os.close(dest_fd)
            break
        os.replace(temp_path, dest_path)
    except BaseException:
        for path in (dest_path, temp_path):
            if path is not None:
                with contextlib.suppress(FileNotFoundError):
                    os.remove(path)
        raise

    log.info("Backup saved to %s", dest_path)
    return filename


def _reject_json_constant(token):
    raise ValueError(f"Invalid JSON constant: {token}")


def _load_json_object(raw, name, max_bytes=None):
    if max_bytes is not None and len(raw) > max_bytes:
        raise ValueError(f"Invalid backup: {name} is too large")
    try:
        data = json.loads(raw.decode("utf-8"), parse_constant=_reject_json_constant)
    except (ValueError, RecursionError) as exc:
        raise ValueError(f"Invalid backup: {name} is not valid JSON") from exc
    if not isinstance(data, dict):
        raise ValueError(f"Invalid backup: {name} is not an object")
    return data


def _validate_config_member(name, stream):
    try:
        if name == "config.json":
            _load_json_object(stream.read(), name)
        else:
            Fernet(stream.read().strip())
    except ValueError as exc:
        return str(exc)
    return None


def validate_backup(archive_bytes):
    """Validate a backup archive and return metadata.

    Args:
        archive_bytes: bytes or BytesIO of the archive.

    Returns:
        dict with meta info or raises ValueError.
    """
    if isinstance(archive_bytes, (bytes, bytearray)):
        archive_bytes = BytesIO(archive_bytes)

    try:
        with tarfile.open(fileobj=archive_bytes, mode="r:gz") as tar:
            restorable = {}
            config_errors = {}
            meta_bytes = None
            # Members are read lazily, so a bomb is stopped before it is decompressed in full.
            for count, member in enumerate(tar, 1):
                if count > MAX_BACKUP_MEMBERS:
                    raise ValueError("Backup has too many entries")
                _check_uncompressed_size(member.offset_data + member.size)
                if member.name.startswith("/") or ".." in member.name:
                    raise ValueError(f"Unsafe path in archive: {member.name}")
                if member.name == BACKUP_META_FILE:
                    meta_bytes = tar.extractfile(member).read(MAX_BACKUP_META_BYTES + 1) if member.isfile() else None
                elif member.name in DATA_FILES and member.isfile():
                    restorable[member.name] = member.size
                    if member.name in ("config.json", ".config_key"):
                        config_errors[member.name] = _validate_config_member(member.name, tar.extractfile(member))
            # Read on to the gzip trailer while the stream is near its end, so its checksum is verified.
            while tar.fileobj.read(1 << 20):
                _check_uncompressed_size(tar.fileobj.tell())

            names = tar.getnames()
            if BACKUP_META_FILE not in names:
                raise ValueError("Missing backup_meta.json - not a valid DOCSight backup")
            if meta_bytes is None:
                raise ValueError("Cannot read backup_meta.json")

            meta = _load_json_object(meta_bytes, BACKUP_META_FILE, MAX_BACKUP_META_BYTES)
            if meta.get("magic") != MAGIC:
                raise ValueError("Invalid backup: wrong magic value")
            version = meta.get("format_version", 0)
            if isinstance(version, bool) or not isinstance(version, int):
                raise ValueError("Invalid backup: format_version is not an integer")
            if not restorable or 0 in restorable.values():
                raise ValueError("Invalid backup: archive contains no restorable files or an empty file")
            for error in config_errors.values():
                if error:
                    raise ValueError(error)

            meta["files"] = names
            meta["has_database"] = "docsis_history.db" in restorable
            meta["has_config"] = "config.json" in restorable
            return meta

    except (tarfile.TarError, gzip.BadGzipFile, EOFError, zlib.error) as e:
        raise ValueError(f"Invalid archive: {e}") from e


def _has_api_tokens(conn):
    return conn.execute("SELECT 1 FROM sqlite_master WHERE name = 'api_tokens'").fetchone() is not None


def _api_token_columns(conn):
    return [row[1] for row in conn.execute("PRAGMA table_info(api_tokens)") if '"' not in row[1]]


def _keep_live_api_tokens(live_db, staged_db):
    """Carry the running instance's API tokens into a restored database.

    Tokens are credentials, not history. Restoring an older database must not
    bring back a token that was revoked since the backup was made.
    """
    # A read-only connection could not remove the WAL file the migrations left.
    with open_read(staged_db) as staged:
        if not _has_api_tokens(staged):
            return
        staged_columns = _api_token_columns(staged)
    insert, rows = None, []
    if os.path.exists(live_db):
        try:
            with open_readonly(live_db) as live:
                if _has_api_tokens(live):
                    # Only the columns both schemas know, so a newer or older live table still fits.
                    columns = [c for c in _api_token_columns(live) if c in staged_columns]
                    column_list = ", ".join(f'"{c}"' for c in columns)
                    rows = live.execute(f"SELECT {column_list} FROM api_tokens").fetchall()  # noqa: S608
                    insert = f"INSERT INTO api_tokens ({column_list}) VALUES ({', '.join('?' * len(columns))})"  # noqa: S608
        except sqlite3.DatabaseError:
            log.warning("Live database is unreadable; restoring without its API tokens")
    with write_transaction(staged_db) as conn:
        conn.execute("DELETE FROM api_tokens")
        for row in rows:
            conn.execute(insert, row)


def restore_backup(archive_bytes, data_dir, restored_files=None):
    """Restore a backup archive to data_dir.

    Args:
        archive_bytes: bytes or BytesIO of the archive.
        data_dir: target directory (e.g. /data).
        restored_files: optional list that receives each file name before it is copied in.

    Returns:
        dict with restore results.
    """
    if isinstance(archive_bytes, (bytes, bytearray)):
        archive_bytes = BytesIO(archive_bytes)

    meta = validate_backup(archive_bytes)
    archive_bytes.seek(0)

    if meta.get("format_version", 0) > FORMAT_VERSION:
        log.warning(
            "Backup format_version %d is newer than supported %d - attempting restore anyway",
            meta["format_version"], FORMAT_VERSION,
        )

    os.makedirs(data_dir, exist_ok=True)
    restored_files = [] if restored_files is None else restored_files
    database_names = {"docsis_history.db", "connection_monitor.db"}
    staged = {}
    extracted = 0

    try:
        with tarfile.open(fileobj=archive_bytes, mode="r:gz") as tar:
            for member in tar.getmembers():
                if member.name == BACKUP_META_FILE:
                    continue
                if member.name not in DATA_FILES:
                    log.warning("Skipping unknown file in backup: %s", member.name)
                    continue
                if not member.isfile():
                    log.warning("Skipping non-regular file in backup: %s", member.name)
                    continue
                extracted += member.size
                _check_uncompressed_size(extracted)
                source = tar.extractfile(member)

                if member.name in staged:  # a repeated name replaces the earlier copy
                    os.remove(staged[member.name])
                fd, staged[member.name] = tempfile.mkstemp(
                    prefix=f".docsight-restore-{member.name}.",
                    suffix=".tmp",
                    dir=data_dir,
                )
                try:
                    destination = os.fdopen(fd, "wb")
                except BaseException:
                    with contextlib.suppress(OSError):  # fdopen may have closed it already
                        os.close(fd)
                    raise
                with destination:
                    shutil.copyfileobj(source, destination)

        for name, staged_path in staged.items():
            if name not in database_names:
                continue
            try:
                integrity = verify_database(staged_path)
            except sqlite3.DatabaseError as exc:
                raise ValueError(f"Restored database failed verification: {name}") from exc
            if integrity.lower() != "ok":
                raise ValueError(
                    f"Restored database failed integrity check: {name}: {integrity}"
                )

        if "docsis_history.db" in staged:
            # Bring an older database up to date before it goes live; the
            # running storage only migrates at startup.
            run_migrations(staged["docsis_history.db"], CORE_MIGRATIONS)
        if "connection_monitor.db" in staged:
            run_migrations(staged["connection_monitor.db"], CONNECTION_MONITOR_MIGRATIONS)

        with ExitStack() as locks:
            # Writers wait until the databases are copied in, so a write such as
            # a token revocation can neither be missed nor be overwritten.
            for name in sorted(database_names & staged.keys()):
                locks.enter_context(database_write_lock(os.path.join(data_dir, name)))
            if "docsis_history.db" in staged:
                _keep_live_api_tokens(
                    os.path.join(data_dir, "docsis_history.db"), staged["docsis_history.db"]
                )
            for name, staged_path in staged.items():
                restored_files.append(name)  # before the copy, which can fail after replacing the file
                destination = os.path.join(data_dir, name)
                if name in database_names:
                    # Copied in place, so open connections stay consistent.
                    replace_contents(staged_path, destination)
                else:
                    os.replace(staged_path, destination)
                    staged[name] = None
    finally:
        for staged_path in filter(None, staged.values()):
            for path in (staged_path, f"{staged_path}-wal", f"{staged_path}-shm"):
                with contextlib.suppress(FileNotFoundError):
                    os.remove(path)

    log.info("Restored %d files to %s", len(restored_files), data_dir)
    return {
        "restored_files": restored_files,
        "meta": meta,
    }


def list_backups(backup_dir):
    """List backup files in a directory.

    Returns:
        List of dicts with filename, size, modified timestamp.
    """
    if not os.path.isdir(backup_dir):
        return []

    entries = []
    for fname in os.listdir(backup_dir):
        if not fname.startswith("docsight_backup_") or not fname.endswith(".tar.gz"):
            continue
        fpath = os.path.join(backup_dir, fname)
        if not os.path.isfile(fpath):
            continue
        stat = os.stat(fpath)
        if stat.st_size == 0:
            continue
        entries.append((
            (stat.st_mtime_ns, fname),
            {
                "filename": fname,
                "size": stat.st_size,
                "modified": datetime.fromtimestamp(stat.st_mtime, timezone.utc).isoformat(),
            },
        ))

    entries.sort(key=lambda item: item[0], reverse=True)
    return [entry for _, entry in entries]


def cleanup_old_backups(backup_dir, keep=5):
    """Delete old backups, keeping the newest `keep` files.

    Returns:
        Number of deleted files.
    """
    backups = list_backups(backup_dir)
    if len(backups) <= keep:
        return 0

    deleted = 0
    for backup in backups[keep:]:
        fpath = os.path.join(backup_dir, backup["filename"])
        try:
            os.remove(fpath)
            deleted += 1
            log.info("Deleted old backup: %s", backup["filename"])
        except OSError as e:
            log.warning("Failed to delete old backup %s: %s", backup["filename"], e)

    return deleted


def validate_backup_dir(path, *, allowed_roots=None, any_local_drive=False, data_dir=None):
    """Return the resolved backup directory ``path`` if it lies inside the allowed roots.

    Args:
        path: directory path, e.g. the configured backup path.
        allowed_roots: list of allowed root paths (default: ["/backup", "/data"], DATA_DIR and ``data_dir``).
        any_local_drive: the desktop app may use any directory on a local drive.
        data_dir: the DOCSight data directory, allowed in addition to the default roots.

    Raises:
        ValueError for network paths and paths outside the allowed roots.
    """
    path = str(path or "")
    # Opening a network path would make the computer connect, and sign in, to another host.
    if not path or path.replace("/", "\\").startswith("\\\\"):
        raise ValueError(f"Path not allowed: {path}")
    try:
        real_path = os.path.realpath(path)
    except (OSError, ValueError):  # e.g. an embedded null byte; keep the library's wording out of the response
        raise ValueError(f"Not a directory: {path}") from None

    if any_local_drive:
        allowed_roots = [Path(real_path).anchor]
    elif allowed_roots is None:
        allowed_roots = ["/backup", "/data", os.environ.get("DATA_DIR"), data_dir]
    if not any(root and Path(real_path).is_relative_to(os.path.realpath(root)) for root in allowed_roots):
        raise ValueError(f"Path not allowed: {path}")
    return real_path


def configured_backup_dir(config_manager):
    """Return the validated backup directory from the settings; raises ValueError like validate_backup_dir."""
    return validate_backup_dir(
        config_manager.get("backup_path", "/backup"),
        any_local_drive=desktop_mode_requested(os.environ),
        data_dir=config_manager.data_dir,
    )


def browse_directory(path, allowed_roots=None, any_local_drive=False):
    """Browse a server-side directory for the path picker.

    Args:
        path: directory path to browse.
        allowed_roots: list of allowed root paths (default: ["/backup", "/data"] and DATA_DIR).
        any_local_drive: the desktop app browses its own computer, so it may open any directory
            on the requested drive, and a missing path opens at its nearest existing parent.

    Returns:
        dict with current path, parent, and the subdirectories as name/path pairs.

    Raises:
        ValueError if path is outside allowed roots or not accessible.
    """
    real_path = validate_backup_dir(path, allowed_roots=allowed_roots, any_local_drive=any_local_drive)
    if any_local_drive:
        while not os.path.isdir(real_path) and os.path.dirname(real_path) != real_path:
            real_path = os.path.dirname(real_path)

    def allowed(candidate):
        try:
            validate_backup_dir(candidate, allowed_roots=allowed_roots, any_local_drive=any_local_drive)
        except ValueError:
            return False
        return True

    if not os.path.isdir(real_path):
        raise ValueError(f"Not a directory: {path}")

    try:
        names = [
            entry for entry in sorted(os.listdir(real_path))
            if not entry.startswith(".") and os.path.isdir(os.path.join(real_path, entry))
        ]
    except OSError:
        raise ValueError(f"Cannot read directory: {path}") from None

    parent = os.path.dirname(real_path)
    return {
        "path": real_path,
        "parent": parent if parent != real_path and allowed(parent) else None,
        "directories": [{"name": name, "path": os.path.join(real_path, name)} for name in names],
    }
