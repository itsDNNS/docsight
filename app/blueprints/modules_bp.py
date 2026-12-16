"""Module management API endpoints."""

from app.runtime import current_runtime
import json
import logging
import os
import shutil
import tempfile
import threading

from flask import Blueprint, jsonify, request

from app.module_download import (
    RegistryFetchError,
    download_github_directory,
    fetch_registry as fetch_module_registry,
)
from app.manifest_contract import ID_PATTERN
from app.module_config_registry import evaluate_module_secret_ownership
from app.module_contributions import _read_json_contribution, validate_theme
from app.module_registry import ManifestError, discover_modules, validate_manifest
from app.module_paths import get_modules_dir
from app.path_safety import safe_child_path
from app.theme_registry import download_theme, fetch_registry as fetch_theme_registry
from app.web_auth import require_auth

log = logging.getLogger("docsis.modules")

modules_bp = Blueprint("modules_bp", __name__)


@modules_bp.errorhandler(RegistryFetchError)
def _handle_registry_fetch_error(_error):
    return jsonify({"success": False, "error": "Failed to fetch registry"}), 502


def _remove_downloaded_module(modules_dir, target_dir):
    """Remove an owned directory below the independently configured module root.

    The caller must establish ownership (a fresh install or an authorized
    uninstall). A final alias does not confer ownership of its destination.
    """
    real_base = os.path.realpath(modules_dir)
    # Resolve parent aliases but retain the final entry for the ownership check.
    target_dir = os.path.abspath(target_dir)
    entry_path = os.path.join(
        os.path.realpath(os.path.dirname(target_dir)), os.path.basename(target_dir),
    )
    real_target = os.path.realpath(entry_path)
    # Guard the actual filesystem spelling against the independent root.
    # Existing paths canonicalize root case; any mismatch fails closed.
    if (os.path.normcase(real_target) == os.path.normcase(entry_path)
            and real_target != real_base
            and real_target.startswith(real_base.rstrip(os.sep) + os.sep)
            and os.path.isdir(real_target)):
        shutil.rmtree(real_target, ignore_errors=True)


def _serialize_module(mod):
    """Convert ModuleInfo to JSON-safe dict."""
    return {
        "id": mod.id,
        "name": mod.name,
        "description": mod.description,
        "version": mod.version,
        "author": mod.author,
        "type": mod.type,
        "enabled": mod.enabled,
        "builtin": mod.builtin,
        "error": mod.error,
        "homepage": mod.homepage,
        "is_threshold": "thresholds" in mod.contributes,
        "is_theme": mod.type == "theme",
    }


@modules_bp.route("/api/modules")
@require_auth
def api_modules_list():
    """List all discovered modules with metadata and status."""
    loader = current_runtime().module_loader
    if not loader:
        return jsonify([])
    modules = loader.get_modules()
    return jsonify([_serialize_module(m) for m in modules])


@modules_bp.route("/api/modules/<module_id>/enable", methods=["POST"])
@require_auth
def api_module_enable(module_id):
    """Enable a module; loaded theme palettes apply without a restart."""
    loader = current_runtime().module_loader
    if not loader:
        return jsonify({"success": False, "error": "Module system not initialized"}), 500

    module = next((m for m in loader.get_modules() if m.id == module_id), None)
    if not module:
        return jsonify({"success": False, "error": f"Module '{module_id}' not found"}), 404

    config_mgr = current_runtime().config_manager

    if module.type == "theme" and (module.error or not module.theme_data):
        return jsonify({"success": False, "error": "Theme data is unavailable"}), 409

    disabled_set = config_mgr.get_disabled_modules()

    # Mutual exclusion: if enabling a threshold profile, disable the currently active one
    if "thresholds" in module.contributes:
        for m in loader.get_threshold_modules():
            if m.id != module_id and m.id not in disabled_set:
                disabled_set.add(m.id)
                log.info("Auto-disabled threshold profile '%s' (mutual exclusion)", m.id)

    # Mutual exclusion: if enabling a theme, disable others and set active_theme
    if module.type == "theme":
        for m in loader.get_theme_modules():
            if m.id != module_id and m.id not in disabled_set:
                disabled_set.add(m.id)
                log.info("Auto-disabled theme module '%s' (mutual exclusion)", m.id)

    disabled_set.discard(module_id)
    updates = {"active_theme": module_id} if module.type == "theme" else {}
    config_mgr.save_disabled_modules(disabled_set, **updates)

    restart_required = module.type != "theme"
    log.info("Module '%s' enabled (restart required: %s)", module_id, restart_required)
    return jsonify({"success": True, "restart_required": restart_required})


@modules_bp.route("/api/modules/<module_id>/disable", methods=["POST"])
@require_auth
def api_module_disable(module_id):
    """Disable a module (persisted, requires restart)."""
    loader = current_runtime().module_loader
    if not loader:
        return jsonify({"success": False, "error": "Module system not initialized"}), 500

    module = next((m for m in loader.get_modules() if m.id == module_id), None)
    if not module:
        return jsonify({"success": False, "error": f"Module '{module_id}' not found"}), 404

    config_mgr = current_runtime().config_manager
    disabled_set = config_mgr.get_disabled_modules()

    # Block disabling the last active theme module
    if module.type == "theme":
        active_themes = [
            m for m in loader.get_theme_modules()
            if m.id not in disabled_set and m.id != module_id
        ]
        if not active_themes:
            return jsonify({
                "success": False,
                "error": "Cannot disable the only active theme. Enable a different theme first.",
            }), 409

    # Block disabling the last active threshold profile
    if "thresholds" in module.contributes:
        active_thresholds = [
            m for m in loader.get_threshold_modules()
            if m.id not in disabled_set and m.id != module_id
        ]
        if not active_thresholds:
            return jsonify({
                "success": False,
                "error": "Cannot disable the only active threshold profile. Enable a different one first.",
            }), 409

    disabled_set.add(module_id)
    config_mgr.save_disabled_modules(disabled_set)

    log.info("Module '%s' disabled (restart required)", module_id)
    return jsonify({"success": True, "restart_required": True})


@modules_bp.route("/api/modules/batch", methods=["POST"])
@require_auth
def api_modules_batch():
    """Apply multiple non-theme module enable/disable states in one save."""
    loader = current_runtime().module_loader
    if not loader:
        return jsonify({"success": False, "error": "Module system not initialized"}), 500

    config_mgr = current_runtime().config_manager

    data = request.get_json(silent=True)
    requested = data.get("modules") if isinstance(data, dict) else None
    if not isinstance(requested, list):
        return jsonify({"success": False, "error": "Missing modules list"}), 400

    modules = {m.id: m for m in loader.get_modules()}
    desired = {}
    for item in requested:
        if not isinstance(item, dict):
            return jsonify({"success": False, "error": "Invalid module entry"}), 400
        module_id = item.get("id")
        enabled = item.get("enabled")
        if not isinstance(module_id, str) or module_id not in modules:
            return jsonify({"success": False, "error": f"Module '{module_id}' not found"}), 404
        if not isinstance(enabled, bool):
            return jsonify({"success": False, "error": "Module enabled state must be boolean"}), 400
        if modules[module_id].type == "theme":
            return jsonify({"success": False, "error": "Theme modules must be changed through theme settings"}), 400
        desired[module_id] = enabled

    disabled_set = config_mgr.get_disabled_modules()
    for module_id, enabled in desired.items():
        if enabled:
            disabled_set.discard(module_id)
        else:
            disabled_set.add(module_id)

    threshold_ids = [m.id for m in loader.get_threshold_modules()]
    if threshold_ids:
        active_thresholds = [module_id for module_id in threshold_ids if module_id not in disabled_set]
        if len(active_thresholds) != 1:
            return jsonify({
                "success": False,
                "error": "Exactly one threshold profile must be active.",
            }), 409

    config_mgr.save_disabled_modules(disabled_set)
    log.info("Applied %d module state changes (restart required)", len(desired))
    return jsonify({"success": True, "restart_required": bool(desired)})


@modules_bp.route("/api/themes")
@require_auth
def api_themes_list():
    """List all theme modules with their CSS variable data."""
    loader = current_runtime().module_loader
    if not loader:
        return jsonify([])
    themes = loader.get_theme_modules()
    result = []
    for m in themes:
        d = _serialize_module(m)
        d["theme_data"] = m.theme_data
        result.append(d)
    return jsonify(result)


def _fetch_theme_registry():
    registry_url = current_runtime().config_manager.get(
        "theme_registry_url",
        "https://raw.githubusercontent.com/itsDNNS/docsight-themes/main/registry.json",
    )
    return fetch_theme_registry(registry_url)


@modules_bp.route("/api/themes/registry")
@require_auth
def api_themes_registry():
    """Fetch available themes from the remote registry."""
    themes = _fetch_theme_registry()

    loader = current_runtime().module_loader
    installed_ids = set()
    if loader:
        installed_ids = {m.id for m in loader.get_theme_modules()}
    available = [t for t in themes if t["id"] not in installed_ids]

    return jsonify(available)


def _unresolved_entry(modules_dir, name):
    """The unresolved path of *name* in *modules_dir*, so lexists also sees dangling symlinks; None if it escapes."""
    entry_path = os.path.abspath(os.path.join(modules_dir, name))
    entry_root = os.path.abspath(modules_dir)
    if entry_path == entry_root or not entry_path.startswith(entry_root.rstrip(os.sep) + os.sep):
        return None
    return entry_path


@modules_bp.route("/api/themes/install", methods=["POST"])
@require_auth(session_only=True)
def api_themes_install():
    """Install a theme from the registry."""
    data = request.get_json(silent=True)
    if not isinstance(data, dict) or "id" not in data:
        return jsonify({"success": False, "error": "Missing id"}), 400

    theme_id = data["id"]
    if not isinstance(theme_id, str) or not ID_PATTERN.fullmatch(theme_id):
        return jsonify({"success": False, "error": "Invalid theme ID"}), 400

    modules_dir = get_modules_dir()
    dir_name = theme_id.replace(".", "_")

    entry_path = _unresolved_entry(modules_dir, dir_name)
    if entry_path is None:
        return jsonify({"success": False, "error": "Invalid theme ID"}), 400

    with _MODULES_LOCK:
        if os.path.lexists(entry_path):
            return jsonify({"success": False, "error": "Theme already installed"}), 409

        try:
            theme_dir = safe_child_path(modules_dir, dir_name)
        except ValueError:
            return jsonify({"success": False, "error": "Invalid theme ID"}), 400

        # The download address comes from the registry, never from the browser.
        entry = next((theme for theme in _fetch_theme_registry() if theme.get("id") == theme_id), None)
        if entry is None:
            return jsonify({"success": False, "error": "Theme is not in the registry"}), 404

        if not download_theme(entry["download_url"], theme_dir):
            _remove_downloaded_module(modules_dir, theme_dir)
            return jsonify({"success": False, "error": "Download failed"}), 500

        if not _is_valid_theme_download(modules_dir, theme_dir, theme_id):
            _remove_downloaded_module(modules_dir, theme_dir)
            return jsonify({"success": False, "error": "Invalid theme manifest"}), 422

    return jsonify({"success": True, "restart_required": True})


def _is_valid_theme_download(modules_dir, theme_dir, theme_id):
    error, candidate = _validate_download(modules_dir, theme_dir, theme_id)
    if error or candidate.type != "theme" or "theme" not in candidate.contributes:
        return False
    try:
        _read_json_contribution(theme_dir, candidate.contributes["theme"], "theme", validate_theme)
    except ManifestError:
        return False
    return True


def _scan_installed_community_ids():
    """Scan MODULES_DIR for installed community modules: {id: (folder, version)}."""
    modules_dir = get_modules_dir()
    installed = {}
    if not os.path.isdir(modules_dir):
        return installed
    for entry in sorted(os.listdir(modules_dir)):  # first folder wins, as when modules load
        manifest_path = os.path.join(modules_dir, entry, "manifest.json")
        if os.path.isfile(manifest_path):
            try:
                with open(manifest_path, encoding="utf-8") as f:
                    data = json.load(f)
                mod_id = data.get("id", "")
                if mod_id and mod_id not in installed:
                    installed[mod_id] = (entry, str(data.get("version") or ""))
            except Exception as e:
                log.warning("Failed to read manifest in %s: %s", entry, e)
    return installed


def _version_key(version):
    parts = str(version).removeprefix("v").split(".")
    return tuple(int(part) for part in parts) if all(part.isascii() and part.isdigit() for part in parts) else None


def _is_newer(candidate, current):
    """True only for plain dotted versions where candidate is higher; 1.1 and 1.1.0 are equal."""
    new, old = _version_key(candidate), _version_key(current)
    if new is None or old is None:
        return False
    width = max(len(new), len(old))
    return new + (0,) * (width - len(new)) > old + (0,) * (width - len(old))


def _fetch_community_registry():
    registry_url = current_runtime().config_manager.get(
        "module_registry_url",
        "https://raw.githubusercontent.com/itsDNNS/docsight-modules/main/registry.json",
    )
    return fetch_module_registry(registry_url, key="modules")


@modules_bp.route("/api/modules/registry")
@require_auth
def api_modules_registry():
    """Fetch available community modules from the registry."""
    modules = _fetch_community_registry()

    # Determine install status via disk detection
    installed_ids = _scan_installed_community_ids()
    disabled_set = current_runtime().config_manager.get_disabled_modules()

    for mod in modules:
        mod_id = mod.get("id", "")
        if mod_id in installed_ids:
            mod["status"] = "installed_disabled" if mod_id in disabled_set else "installed_enabled"
            mod["installed_version"] = installed_ids[mod_id][1]
            mod["update_available"] = _is_newer(mod.get("version", ""), mod["installed_version"])
        else:
            mod["status"] = "not_installed"

    return jsonify(modules)


def _validate_download(modules_dir, module_dir, mod_id):
    """Check a downloaded module before it goes live; return (error response or None, module info)."""
    # Build the manifest path from the validated directory and verify containment
    # inline so the taint checker sees the barrier directly before the filesystem sinks.
    manifest_path = os.path.realpath(os.path.join(module_dir, "manifest.json"))
    if not manifest_path.startswith(os.path.realpath(modules_dir) + os.sep):
        return (jsonify({"success": False, "error": "Invalid path"}), 400), None
    try:
        with open(manifest_path, encoding="utf-8") as f:
            manifest = json.load(f)
        candidate = validate_manifest(manifest, module_dir, builtin=False)
        if candidate.id != mod_id:
            raise ManifestError("Manifest ID does not match requested ID")
        loader = current_runtime().module_loader
        builtin_modules = [module for module in loader.get_modules() if module.builtin] if loader else []
        # The download is judged with every other module; an installed older copy of it does not count.
        others = [module for module in discover_modules([modules_dir], known_ids={m.id for m in builtin_modules})
                  if module.id != mod_id]
        _, _, ownership_errors = evaluate_module_secret_ownership([*builtin_modules, *others, candidate])
        if mod_id in ownership_errors:
            raise ManifestError("Module secret ownership conflict")
    except (ValueError, OSError, ManifestError):  # ValueError covers broken JSON and broken UTF-8
        return (jsonify({"success": False, "error": "Invalid module manifest"}), 422), None
    except Exception:
        log.exception("Unexpected module manifest validation failure")
        return (jsonify({"success": False, "error": "Module validation failed"}), 500), None
    return None, candidate


@modules_bp.route("/api/modules/install", methods=["POST"])
@require_auth(session_only=True)
def api_modules_install():
    """Download and install a community module."""
    data = request.get_json(silent=True)
    if not isinstance(data, dict) or "id" not in data:
        return jsonify({"success": False, "error": "Missing id"}), 400

    mod_id = data["id"]
    if not isinstance(mod_id, str) or not ID_PATTERN.fullmatch(mod_id):
        return jsonify({"success": False, "error": "Invalid module ID"}), 400
    modules_dir = get_modules_dir()
    entry_path = _unresolved_entry(modules_dir, mod_id)
    if entry_path is None:
        return jsonify({"success": False, "error": "Invalid module ID"}), 400

    with _MODULES_LOCK:
        if os.path.lexists(entry_path):
            return jsonify({"success": False, "error": "Module already installed"}), 409

        try:
            target_dir = safe_child_path(modules_dir, mod_id)
        except ValueError:
            return jsonify({"success": False, "error": "Invalid module ID"}), 400

        loader = current_runtime().module_loader
        if loader and mod_id in {m.id for m in loader.get_modules()}:
            return jsonify({"success": False, "error": "Module ID conflicts with existing module"}), 409

        if mod_id in _scan_installed_community_ids():
            return jsonify({"success": False, "error": "Module already installed"}), 409

        # The download address comes from the registry, never from the browser.
        entry = next((mod for mod in _fetch_community_registry() if mod.get("id") == mod_id), None)
        if entry is None:
            return jsonify({"success": False, "error": "Module is not in the registry"}), 404

        if not download_github_directory(entry["download_url"], target_dir):
            return jsonify({"success": False, "error": "Download failed"}), 500

        error, _ = _validate_download(modules_dir, target_dir, mod_id)
        if error:
            _remove_downloaded_module(modules_dir, target_dir)
            return error

    # Persist as disabled-by-default
    config_mgr = current_runtime().config_manager
    config_mgr.save_disabled_modules(config_mgr.get_disabled_modules() | {mod_id})

    log.info("Module '%s' installed to %s (disabled, restart required)", mod_id, target_dir)
    return jsonify({"success": True, "restart_required": True})


def _installed_community_module(mod_id):
    """Return the folder and version of an installed community module, or an error response."""
    installed = _scan_installed_community_ids()
    if not isinstance(mod_id, str) or mod_id not in installed:
        return None, None, (jsonify({"success": False, "error": "Module not installed"}), 404)
    folder, version = installed[mod_id]
    modules_dir = get_modules_dir()
    target_dir = os.path.join(modules_dir, folder)

    # Path traversal protection
    real_modules = os.path.realpath(modules_dir)
    real_target = os.path.realpath(target_dir)
    if not real_target.startswith(real_modules + os.sep):
        return None, None, (jsonify({"success": False, "error": "Invalid module path"}), 400)

    # Only community modules can be changed
    loader = current_runtime().module_loader
    if loader:
        mod = next((m for m in loader.get_modules() if m.id == mod_id), None)
        if mod and mod.builtin:
            return None, None, (jsonify({"success": False, "error": "Cannot change a built-in module"}), 403)
    return target_dir, version, None


# Install, update and uninstall change installed folders; one at a time.
_MODULES_LOCK = threading.Lock()


@modules_bp.route("/api/modules/update", methods=["POST"])
@require_auth(session_only=True)
def api_modules_update():
    """Replace an installed community module with the newer version the registry lists."""
    data = request.get_json(silent=True)
    mod_id = data.get("id") if isinstance(data, dict) else None
    with _MODULES_LOCK:
        target_dir, installed_version, error = _installed_community_module(mod_id)
        if error:
            return error
        if os.path.islink(target_dir):
            return jsonify({"success": False, "error": "A linked module folder is updated where it lives"}), 409
        # The download address comes from the registry, never from the browser.
        entry = next((mod for mod in _fetch_community_registry() if mod.get("id") == mod_id), None)
        if entry is None:
            return jsonify({"success": False, "error": "Module is not in the registry"}), 404
        if not _is_newer(entry["version"], installed_version):
            return jsonify({"success": False, "error": "Module is up to date"}), 409
        staging, swapped_out = None, False
        try:
            # Two levels below the module root, so no module scan mistakes the download or the old copy for a module.
            staging = tempfile.mkdtemp(prefix=".update-", dir=get_modules_dir())
            new_dir, previous = os.path.join(staging, "module"), os.path.join(staging, "previous")
            if not download_github_directory(entry["download_url"], new_dir):
                return jsonify({"success": False, "error": "Download failed"}), 500
            error, candidate = _validate_download(get_modules_dir(), new_dir, mod_id)
            if error:
                return error
            if not _is_newer(candidate.version, installed_version):
                return jsonify({"success": False, "error": "The download is not newer than the installed version"}), 422
            os.rename(target_dir, previous)
            swapped_out = True
            try:
                os.rename(new_dir, target_dir)
            except OSError:
                os.rename(previous, target_dir)
                raise
        except OSError:
            if swapped_out and not os.path.isdir(target_dir):
                log.critical("Updating module '%s' failed and the old copy could not be put back; it is kept at %s",
                             mod_id, previous)
            else:
                log.exception("Updating module '%s' failed", mod_id)
            return jsonify({"success": False, "error": "Update failed"}), 500
        finally:
            if staging and (not swapped_out or os.path.isdir(target_dir)):  # else staging holds the only copy
                shutil.rmtree(staging, ignore_errors=True)

    log.info("Module '%s' updated from %s to %s (restart required)", mod_id, installed_version, candidate.version)
    return jsonify({"success": True, "restart_required": True})


@modules_bp.route("/api/modules/uninstall", methods=["POST"])
@require_auth(session_only=True)
def api_modules_uninstall():
    """Uninstall a community module."""
    data = request.get_json(silent=True)
    if not isinstance(data, dict) or "id" not in data:
        return jsonify({"success": False, "error": "Missing id"}), 400

    mod_id = data["id"]
    modules_dir = get_modules_dir()
    with _MODULES_LOCK:
        target_dir, _, error = _installed_community_module(mod_id)
        if error:
            return error
        _remove_downloaded_module(modules_dir, target_dir)

    # Remove from disabled_modules if present
    config_mgr = current_runtime().config_manager
    config_mgr.save_disabled_modules(config_mgr.get_disabled_modules() - {mod_id})

    log.info("Module '%s' uninstalled (restart required)", mod_id)
    return jsonify({"success": True, "restart_required": True})
