"""Backup and restore routes."""

import logging
import os
import shutil
import tempfile

from flask import Blueprint, request, jsonify, send_file

from app.web_auth import desktop_mode_requested, require_auth, _get_client_ip
from app.runtime import current_runtime

from werkzeug.utils import secure_filename

from .backup import (
    BackupTooLargeError, MAX_RESTORE_UPLOAD_BYTES, _write_backup_archive, backup_filename,
    browse_directory, cleanup_old_backups, configured_backup_dir, create_backup_to_file,
    list_backups, positive_int, restore_backup, validate_backup,
)

audit_log = logging.getLogger("docsis.audit")
log = logging.getLogger("docsis.web")

bp = Blueprint("backup_bp", __name__)

def _backup_too_large_response(action, exc):
    log.warning("%s: %s", action, exc)
    return jsonify({"error": "Backup exceeds maximum allowed size"}), 400


def _read_upload():
    """Return (archive bytes, None), or (None, error response) for a missing or too large upload."""
    if "file" not in request.files:
        return None, (jsonify({"error": "No file provided"}), 400)
    f = request.files["file"]
    if not f.filename:
        return None, (jsonify({"error": "No file selected"}), 400)
    limit = MAX_RESTORE_UPLOAD_BYTES
    data = f.read(limit + 1)
    if len(data) > limit:
        return None, (jsonify({"error": "File too large"}), 400)
    return data, None


@bp.route("/api/backup", methods=["POST"])
@require_auth(session_only=True)
def api_backup_download():
    """Create a backup and stream it as download."""
    _config_manager = current_runtime().config_manager
    temp_dir = None
    response = None
    try:
        filename = backup_filename()
        temp_dir = tempfile.mkdtemp(
            prefix=".docsight-backup-download-",
            dir=_config_manager.data_dir,
        )
        archive_path = os.path.join(temp_dir, filename)
        _write_backup_archive(
            _config_manager.data_dir,
            archive_path,
            work_dir=temp_dir,
        )
        response = send_file(
            archive_path,
            mimetype="application/gzip",
            as_attachment=True,
            download_name=filename,
        )
        cleanup_dir = temp_dir
        response.call_on_close(
            lambda: shutil.rmtree(cleanup_dir, ignore_errors=True)
        )
        # send_file uses direct passthrough by default, which returns its file
        # wrapper directly and bypasses Response.close(). Keep iteration lazy
        # while ensuring the WSGI closing iterator runs the registered cleanup.
        response.direct_passthrough = False
        temp_dir = None
        audit_log.info("Backup downloaded: ip=%s", _get_client_ip())
        return response
    except BaseException as exc:
        if response is not None:
            response.close()
        if temp_dir is not None:
            shutil.rmtree(temp_dir, ignore_errors=True)
        if not isinstance(exc, Exception):
            raise
        if isinstance(exc, BackupTooLargeError):
            return _backup_too_large_response("Backup creation failed", exc)
        log.exception("Backup creation failed")
        return jsonify({"error": "Backup failed. See the DOCSight log for details."}), 500


def _configured_backup_path(config_manager):
    """Return the validated configured backup path, or (None, error response)."""
    try:
        return configured_backup_dir(config_manager), None
    except ValueError:
        return None, (jsonify({"error": "Path not allowed or not a directory"}), 400)


@bp.route("/api/backup/scheduled", methods=["POST"])
@require_auth(session_only=True)
def api_backup_scheduled():
    """Create a backup in the configured backup path."""
    _config_manager = current_runtime().config_manager
    backup_path, error = _configured_backup_path(_config_manager)
    if error:
        return error
    retention = positive_int(_config_manager, "backup_retention", 5)
    try:
        filename = create_backup_to_file(_config_manager.data_dir, backup_path)
        cleanup_old_backups(backup_path, keep=retention)
        audit_log.info("Scheduled backup created: ip=%s file=%s", _get_client_ip(), filename)
        return jsonify({"success": True, "filename": filename})
    except BackupTooLargeError as exc:
        return _backup_too_large_response("Scheduled backup failed", exc)
    except Exception:
        log.exception("Scheduled backup failed")
        return jsonify({"error": "Backup failed. See the DOCSight log for details."}), 500


@bp.route("/api/backup/list")
@require_auth(session_only=True)
def api_backup_list():
    """List backups in the configured backup path."""
    backup_path, error = _configured_backup_path(current_runtime().config_manager)
    if error:
        return error
    return jsonify(list_backups(backup_path))


@bp.route("/api/backup/<filename>", methods=["DELETE"])
@require_auth(session_only=True)
def api_backup_delete(filename):
    """Delete a backup file."""
    backup_path, error = _configured_backup_path(current_runtime().config_manager)
    if error:
        return error
    safe_name = secure_filename(filename)
    if not safe_name or safe_name != filename:
        return jsonify({"error": "Invalid filename"}), 400
    fpath = os.path.join(backup_path, safe_name)
    real_fpath = os.path.realpath(fpath)
    real_backup = os.path.realpath(backup_path)
    if os.path.dirname(real_fpath) != real_backup:
        return jsonify({"error": "Invalid path"}), 400
    if safe_name not in {backup["filename"] for backup in list_backups(backup_path)}:
        return jsonify({"error": "Not found"}), 404
    os.remove(real_fpath)
    audit_log.info("Backup deleted: ip=%s file=%s", _get_client_ip(), safe_name)
    return jsonify({"success": True})


@bp.route("/api/restore/validate", methods=["POST"])
@require_auth(session_only=True)
def api_restore_validate():
    """Validate a backup archive and return metadata."""
    data, error = _read_upload()
    if error:
        return error
    try:
        meta = validate_backup(data)
        return jsonify({"valid": True, "meta": meta})
    except ValueError as e:
        log.warning("Backup validation failed: %s", e)
        return jsonify({"valid": False, "error": "Invalid backup file"}), 400


@bp.route("/api/restore", methods=["POST"])
@require_auth(session_only=True)
def api_restore():
    """Restore a backup archive."""
    runtime = current_runtime()
    _config_manager = runtime.config_manager
    if _config_manager is None:
        return jsonify({"error": "Not initialized"}), 500
    data, error = _read_upload()
    if error:
        return error
    stopped_collector = False
    try:
        # No settings save may slip in between the restored config.json and the
        # reload of its encryption key.
        with _config_manager.locked():
            collector = runtime.modem_collector
            if hasattr(collector, "stop"):
                collector.stop()
                stopped_collector = True
            restored = []
            try:
                result = restore_backup(data, _config_manager.data_dir, restored)
                _config_manager.reload()
            finally:
                # Cached storages migrated the replaced databases (a running request may still use one).
                runtime.derived_storage.drop_storages({
                    os.path.join(_config_manager.data_dir, name) for name in restored
                })
        audit_log.info(
            "Backup restored: ip=%s files=%s",
            _get_client_ip(), result["restored_files"],
        )
        if runtime.on_config_changed:
            stopped_collector = False
            runtime.on_config_changed()
        return jsonify({
            "success": True,
            "restored_files": result["restored_files"],
            "configured": _config_manager.is_configured(),
        })
    except ValueError as e:
        log.warning("Restore rejected: %s", e)
        return jsonify({"error": "Invalid or damaged backup file"}), 400
    except Exception:
        log.exception("Restore failed")
        return jsonify({"error": "Restore failed. See the DOCSight log for details."}), 500
    finally:
        if stopped_collector and runtime.on_config_changed:
            try:
                runtime.on_config_changed()
            except Exception:
                log.exception("Failed to restart polling after restore error")


@bp.route("/api/browse")
@require_auth(session_only=True)
def api_browse():
    """Browse server-side directories for backup path selection."""
    path = request.args.get("path") or "/backup"
    try:
        result = browse_directory(path, any_local_drive=desktop_mode_requested(os.environ))
        return jsonify(result)
    except ValueError as e:
        return jsonify({"error": str(e)}), 400
