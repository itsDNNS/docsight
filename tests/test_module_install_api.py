"""Tests for community module install/uninstall API endpoints."""

import json
import ntpath
import os
import posixpath
import shutil
from io import BytesIO
from types import SimpleNamespace
import pytest
from unittest.mock import patch, MagicMock

from app.blueprints.modules_bp import _remove_downloaded_module
from app.runtime import current_runtime
from app.theme_registry import download_theme
from tests.fs_helpers import symlink_or_skip
from tests.test_smart_capture_api import client, storage  # noqa: F401 (shared fixtures)

pytestmark = pytest.mark.usefixtures("route_app")


def test_download_cleanup_is_confined_to_module_root(tmp_path):
    modules_dir = tmp_path / "modules"
    inside = modules_dir / "community.failed"
    outside = tmp_path / "outside"
    inside.mkdir(parents=True)
    outside.mkdir()

    _remove_downloaded_module(str(modules_dir), str(outside))
    _remove_downloaded_module(str(modules_dir), str(modules_dir))

    assert outside.is_dir()
    assert modules_dir.is_dir()
    assert inside.is_dir()

    _remove_downloaded_module(str(modules_dir), str(inside))

    assert not inside.exists()
    assert outside.is_dir()
    assert modules_dir.is_dir()


@pytest.mark.parametrize("path_module,base,target,canonical_target,allowed", [
    (posixpath, "/", "/child", "/child", True),
    (posixpath, "/", "/", "/", False),
    (posixpath, "//", "//child", "//child", True),
    (posixpath, "//", "//", "//", False),
    (posixpath, "/modules/", "/modules/child", "/modules/child", True),
    (posixpath, "/modules", "/modules_sibling/child", "/modules_sibling/child", False),
    (ntpath, "C:\\", "C:\\child", "C:\\child", True),
    (ntpath, "C:\\", "c:\\", "C:\\", False),
    (ntpath, "C:\\Modules\\", "c:\\MODULES\\MiXeD", "C:\\Modules\\MiXeD", True),
    (ntpath, "C:\\Modules", "c:\\MODULES", "C:\\Modules", False),
    (ntpath, "C:\\Modules", "C:\\Modules_sibling\\child", "C:\\Modules_sibling\\child", False),
    (ntpath, "C:\\Modules", "D:\\Modules\\child", "D:\\Modules\\child", False),
    (ntpath, "//server/share/", "\\\\SERVER\\SHARE\\child", "\\\\server\\share\\child", True),
    (ntpath, "//server/share/", "\\\\SERVER\\SHARE\\", "\\\\server\\share\\", False),
])
def test_download_cleanup_path_boundaries(monkeypatch, path_module, base, target, canonical_target, allowed):
    from app.blueprints import modules_bp

    # Existing Windows paths resolve to their on-disk spelling, including parents.
    canonical_base = path_module.normpath(base)
    canonical_paths = {
        path_module.normcase(canonical_base): canonical_base,
        path_module.normcase(canonical_target): canonical_target,
    }

    def realpath(path):
        normalized = path_module.normpath(path)
        return canonical_paths.get(path_module.normcase(normalized), normalized)

    isdir = MagicMock(return_value=True)
    path_ops = SimpleNamespace(
        realpath=realpath, normcase=path_module.normcase,
        abspath=path_module.abspath, join=path_module.join,
        dirname=path_module.dirname, basename=path_module.basename,
        isdir=isdir,
    )
    monkeypatch.setattr(modules_bp, "os", SimpleNamespace(path=path_ops, sep=path_module.sep))
    with patch("shutil.rmtree") as remove:
        _remove_downloaded_module(base, target)
        if allowed:
            remove.assert_called_once_with(
                canonical_target, ignore_errors=True,
            )
        else:
            remove.assert_not_called()
            isdir.assert_not_called()


@pytest.mark.parametrize("parent_name", ["Modules", "modules"])
def test_download_cleanup_preserves_canonical_windows_spelling(monkeypatch, parent_name):
    from app.blueprints import modules_bp

    # Model case-sensitive Windows directories: realpath retains on-disk case.
    base = "C:\\Modules"
    target = f"C:\\{parent_name}\\MiXeD"
    resolve = MagicMock(side_effect=ntpath.normpath)
    isdir = MagicMock(return_value=True)
    path_ops = SimpleNamespace(
        realpath=resolve, normcase=ntpath.normcase, abspath=ntpath.abspath,
        join=ntpath.join, dirname=ntpath.dirname, basename=ntpath.basename,
        isdir=isdir,
    )
    monkeypatch.setattr(modules_bp, "os", SimpleNamespace(path=path_ops, sep=ntpath.sep))
    with patch("shutil.rmtree") as remove:
        _remove_downloaded_module(base, target)
        if parent_name == "Modules":
            remove.assert_called_once_with(target, ignore_errors=True)
            isdir.assert_called_once_with(target)
        else:
            remove.assert_not_called()
            isdir.assert_not_called()
    assert resolve.call_args.args == (target,)


@pytest.mark.parametrize("suffix", ["", os.sep])
@pytest.mark.parametrize("destination", ["inside", "root", "outside", "modules_sibling"])
def test_download_cleanup_does_not_follow_target_symlinks(tmp_path, destination, suffix):
    modules_dir = tmp_path / "modules"
    modules_dir.mkdir()
    target = {"inside": modules_dir / "existing", "root": modules_dir}.get(
        destination, tmp_path / destination,
    )
    target.mkdir(exist_ok=True)
    sentinel = target / "keep.txt"
    sentinel.write_text("keep", encoding="utf-8")
    alias = modules_dir / "failed"
    symlink_or_skip(alias, target, target_is_directory=True)

    with patch("shutil.rmtree") as remove:
        _remove_downloaded_module(str(modules_dir), str(alias) + suffix)
        remove.assert_not_called()
    assert alias.is_symlink()
    assert sentinel.read_text(encoding="utf-8") == "keep"


def test_download_cleanup_accepts_configured_root_alias(tmp_path):
    modules_dir = tmp_path / "modules"
    target = modules_dir / "failed"
    target.mkdir(parents=True)
    sentinel = modules_dir / "keep.txt"
    sentinel.write_text("keep", encoding="utf-8")
    alias = tmp_path / "configured_modules"
    symlink_or_skip(alias, modules_dir, target_is_directory=True)

    _remove_downloaded_module(str(alias), str(alias / "failed"))

    assert not target.exists()
    assert alias.is_symlink()
    assert sentinel.read_text(encoding="utf-8") == "keep"


def test_download_cleanup_rejects_final_canonical_redirect(monkeypatch):
    from app.blueprints import modules_bp

    # Model a Windows junction: it resolves to another directory but is not a symlink.
    target = "C:\\Modules\\failed"
    path_ops = SimpleNamespace(
        abspath=ntpath.abspath, join=ntpath.join, dirname=ntpath.dirname,
        basename=ntpath.basename, normcase=ntpath.normcase,
        realpath=lambda path: "C:\\Modules\\existing" if ntpath.normcase(path) == ntpath.normcase(target) else path,
        isdir=lambda path: True,
    )
    monkeypatch.setattr(modules_bp, "os", SimpleNamespace(path=path_ops, sep=ntpath.sep))
    with patch("shutil.rmtree") as remove:
        _remove_downloaded_module("C:\\Modules", target)
        remove.assert_not_called()


class TestModulesRegistry:
    def test_registry_returns_list(self, client):
        with patch("app.blueprints.modules_bp.current_runtime") as mock_cfg, \
                patch("app.blueprints.modules_bp.fetch_module_registry", return_value=[{"id": "community.example"}]):
            mock_cfg.return_value.config_manager = MagicMock()
            mock_cfg.return_value.config_manager.get = MagicMock(return_value="https://raw.githubusercontent.com/itsDNNS/docsight-modules/main/registry.json")
            resp = client.get("/api/modules/registry")
            assert resp.status_code == 200
            data = json.loads(resp.data)
            assert isinstance(data, list)

    @pytest.mark.parametrize("kind", ["modules", "themes"])
    def test_registry_apis_distinguish_valid_empty_from_fetch_failure(self, client, kind):
        route = f"/api/{kind}/registry"
        with patch("app.module_download._open_trusted_url",
                   return_value=BytesIO(json.dumps({kind: []}).encode())):
            ok = client.get(route)
        assert (ok.status_code, ok.get_json()) == (200, [])

        with patch("app.module_download._open_trusted_url", side_effect=OSError("unreachable")):
            err = client.get(route)
        assert (err.status_code, err.get_json()) == (502, {"success": False, "error": "Failed to fetch registry"})

    @pytest.mark.parametrize("route", ["/api/modules/install", "/api/themes/install", "/api/modules/update"])
    def test_registry_mutating_endpoints_return_502_on_failure(self, client, tmp_path, monkeypatch, route):
        modules_dir = tmp_path / "modules"
        monkeypatch.setenv("MODULES_DIR", str(modules_dir))
        if route == "/api/modules/update":
            _write_manifest(modules_dir / "community.test", "1.0.0")
        with patch("app.module_download._open_trusted_url", side_effect=OSError("unreachable")), \
                patch("app.blueprints.modules_bp.download_github_directory") as dl_mod, \
                patch("app.blueprints.modules_bp.download_theme") as dl_theme:
            resp = client.post(route, json={"id": "community.test"})
        assert (resp.status_code, resp.get_json()) == (502, {"success": False, "error": "Failed to fetch registry"})
        dl_mod.assert_not_called()
        dl_theme.assert_not_called()


def _registry_entry(entry_id, download_url):
    return {"id": entry_id, "name": entry_id, "version": "1.0.0",
            "download_url": download_url, "min_app_version": "2026.1"}


@pytest.mark.parametrize("route", ["/api/themes/install", "/api/modules/install", "/api/modules/uninstall"])
def test_install_routes_refuse_api_tokens(route_app, route):
    endpoint, _ = route_app.url_map.bind("localhost").match(route, method="POST")
    assert route_app.view_functions[endpoint].docsight_token_access == "none"


@pytest.mark.parametrize("route", ["/api/themes/install", "/api/modules/install", "/api/modules/uninstall"])
@pytest.mark.parametrize("body", ["[]", '["id"]', '"id"', "not json", ""])
def test_install_routes_reject_non_object_bodies(client, route, body):
    with patch("app.blueprints.modules_bp.download_github_directory") as download, \
         patch("app.blueprints.modules_bp.download_theme") as download_theme_mock:
        response = client.post(route, data=body, content_type="application/json")
    assert response.status_code == 400
    assert response.get_json()["success"] is False
    download.assert_not_called()
    download_theme_mock.assert_not_called()


class TestModulesInstall:
    REGISTRY_URL = "https://api.github.com/repos/itsDNNS/docsight-modules/contents/"

    @pytest.fixture(autouse=True)
    def _isolated_modules_dir(self, monkeypatch, tmp_path):
        monkeypatch.setenv("MODULES_DIR", str(tmp_path / "modules"))

    @pytest.fixture(autouse=True)
    def registry(self):
        entries = [_registry_entry(mod_id, self.REGISTRY_URL + mod_id)
                   for mod_id in ("community.test", "community.invalid", "community.claimant")]
        with patch("app.blueprints.modules_bp.fetch_module_registry", return_value=entries) as fetch:
            yield fetch

    def test_rejects_missing_fields(self, client):
        resp = client.post("/api/modules/install",
                           data=json.dumps({}),
                           content_type="application/json")
        assert resp.status_code == 400

    def test_downloads_from_the_registry_not_the_browser(self, client, tmp_path):
        calls = []

        def fake_download(url, target_dir):
            calls.append(url)
            _write_manifest(target_dir, "1.0.0")
            return True

        with patch("app.blueprints.modules_bp.download_github_directory", side_effect=fake_download):
            resp = client.post("/api/modules/install",
                               json={"id": "community.test", "download_url": "https://api.github.com/attacker"})

        assert resp.status_code == 200
        assert calls == [self.REGISTRY_URL + "community.test"]

    def test_module_missing_from_registry_is_not_downloaded(self, client, tmp_path):
        with patch("app.blueprints.modules_bp.download_github_directory") as download:
            resp = client.post("/api/modules/install",
                               json={"id": "community.unlisted", "download_url": "https://api.github.com/x"})

        assert resp.status_code == 404
        assert resp.get_json() == {"success": False, "error": "Module is not in the registry"}
        download.assert_not_called()
        assert not (tmp_path / "modules" / "community.unlisted").exists()

    @pytest.mark.parametrize("mod_id", [["community.test"], {"id": "x"}, 7, None, "community.test\n"])
    def test_rejects_non_string_or_malformed_ids(self, client, mod_id):
        with patch("app.blueprints.modules_bp.download_github_directory") as download:
            resp = client.post("/api/modules/install", json={"id": mod_id})
        assert resp.status_code == 400
        download.assert_not_called()

    @pytest.mark.parametrize("link_kind", ["dangling", "inside"])
    def test_existing_symlink_target_is_untouched(self, client, tmp_path, link_kind):
        modules_dir = tmp_path / "modules"
        modules_dir.mkdir()
        link_target = modules_dir / ("missing" if link_kind == "dangling" else "existing")
        if link_kind == "inside":
            link_target.mkdir()
        entry = modules_dir / "community.test"
        symlink_or_skip(entry, link_target, target_is_directory=True)

        with patch("app.blueprints.modules_bp.download_github_directory") as download:
            resp = client.post("/api/modules/install", json={"id": "community.test"})

        assert resp.status_code == 409
        assert resp.get_json() == {"success": False, "error": "Module already installed"}
        download.assert_not_called()
        assert entry.is_symlink()
        assert link_target.exists() is (link_kind == "inside")

    def test_install_holds_the_modules_lock(self, client):
        from app.blueprints import modules_bp

        def locked_download(_url, target_dir):
            assert modules_bp._MODULES_LOCK.locked()
            _write_manifest(target_dir, "1.0.0")
            return True

        with patch("app.blueprints.modules_bp.download_github_directory", side_effect=locked_download):
            resp = client.post("/api/modules/install", json={"id": "community.test"})
        assert resp.status_code == 200
        assert not modules_bp._MODULES_LOCK.locked()

    def test_rejects_path_traversal(self, client):
        resp = client.post("/api/modules/install",
                           data=json.dumps({"id": "../../../etc/passwd", "download_url": "https://api.github.com/test"}),
                           content_type="application/json")
        data = json.loads(resp.data)
        assert data["success"] is False

    def test_rejects_duplicate_builtin(self, client):
        with patch("app.blueprints.modules_bp.current_runtime") as mock_loader:
            mock_mod = MagicMock()
            mock_mod.id = "docsight.speedtest"
            mock_loader.return_value.module_loader.get_modules.return_value = [mock_mod]
            resp = client.post("/api/modules/install",
                               data=json.dumps({"id": "docsight.speedtest", "download_url": "https://api.github.com/test"}),
                               content_type="application/json")
            data = json.loads(resp.data)
            assert data["success"] is False
            assert (resp.status_code, data["error"]) == (409, "Module ID conflicts with existing module")


    def test_rejects_invalid_module_id(self, client):
        """Module ID with uppercase / special chars is rejected with 400."""
        resp = client.post("/api/modules/install",
                           data=json.dumps({"id": "INVALID-ID!", "download_url": "https://example.com"}),
                           content_type="application/json")
        assert resp.status_code == 400
        data = json.loads(resp.data)
        assert data["success"] is False
        assert "invalid" in data["error"].lower()

    def test_rejects_traversal_id_with_400(self, client):
        """Path-traversal ID is rejected with 400 (not just a generic error)."""
        resp = client.post("/api/modules/install",
                           data=json.dumps({"id": "../../etc/passwd", "download_url": "https://example.com"}),
                           content_type="application/json")
        assert resp.status_code == 400
        data = json.loads(resp.data)
        assert data["success"] is False

    def test_downloader_not_called_for_invalid_id(self, client):
        """Downloader must never be invoked when the module ID is invalid."""
        with patch("app.blueprints.modules_bp.download_github_directory") as mock_dl:
            resp = client.post("/api/modules/install",
                               data=json.dumps({"id": "../bad", "download_url": "https://example.com"}),
                               content_type="application/json")
            assert resp.status_code == 400
            mock_dl.assert_not_called()

    def test_successful_install_uses_configured_modules_dir(self, client, tmp_path, monkeypatch):
        """Community installs write below MODULES_DIR and persist disabled-by-default."""
        modules_dir = tmp_path / "modules"
        monkeypatch.setenv("MODULES_DIR", str(modules_dir))

        def fake_download(_url, target_dir):
            os.makedirs(target_dir, exist_ok=True)
            manifest = {
                "id": "community.test",
                "name": "Community Test",
                "description": "Test module",
                "version": "1.0.0",
                "author": "DOCSight",
                "minAppVersion": "2026.1",
                "type": "analysis",
                "contributes": {},
            }
            with open(os.path.join(target_dir, "manifest.json"), "w", encoding="utf-8") as f:
                json.dump(manifest, f)
            return True

        with patch("app.blueprints.modules_bp.download_github_directory", side_effect=fake_download):
            resp = client.post("/api/modules/install",
                               data=json.dumps({"id": "community.test", "download_url": "https://api.github.com/test"}),
                               content_type="application/json")

        assert resp.status_code == 200
        data = json.loads(resp.data)
        assert data["success"] is True
        assert (modules_dir / "community.test" / "manifest.json").is_file()
        config = json.loads((tmp_path / "config" / "config.json").read_text(encoding="utf-8"))
        assert "community.test" in config["disabled_modules"].split(",")

    def test_invalid_manifest_returns_422_and_removes_download(self, client, tmp_path, monkeypatch):
        """Downloaded manifests are client errors and never leave partial installs."""
        modules_dir = tmp_path / "modules"
        monkeypatch.setenv("MODULES_DIR", str(modules_dir))

        def fake_download(_url, target_dir):
            os.makedirs(target_dir, exist_ok=True)
            manifest = {
                "id": "community.invalid",
                "name": "Invalid",
                "description": "Invalid secret declaration",
                "version": "1.0.0",
                "author": "DOCSight",
                "minAppVersion": "2026.2",
                "type": "integration",
                "contributes": {},
                "config": {"token": ""},
                "config_secrets": ["missing"],
            }
            with open(os.path.join(target_dir, "manifest.json"), "w", encoding="utf-8") as handle:
                json.dump(manifest, handle)
            return True

        with patch("app.blueprints.modules_bp.download_github_directory", side_effect=fake_download):
            response = client.post(
                "/api/modules/install",
                data=json.dumps(
                    {
                        "id": "community.invalid",
                        "download_url": "https://api.github.com/test",
                    }
                ),
                content_type="application/json",
            )

        assert response.status_code == 422
        assert json.loads(response.data) == {
            "success": False,
            "error": "Invalid module manifest",
        }
        assert not (modules_dir / "community.invalid").exists()

    def test_secret_claim_collision_is_rejected_during_install(
        self, client, tmp_path, monkeypatch
    ):
        """An installed module's plain config cannot be taken over as a secret."""
        modules_dir = tmp_path / "modules"
        victim_dir = modules_dir / "victim"
        victim_dir.mkdir(parents=True)
        shared_key = "shared_module_setting"
        victim_manifest = {
            "id": "community.victim",
            "name": "Victim",
            "description": "Existing module",
            "version": "1.0.0",
            "author": "DOCSight",
            "minAppVersion": "2026.2",
            "type": "integration",
            "contributes": {},
            "config": {shared_key: "victim-default"},
        }
        (victim_dir / "manifest.json").write_text(
            json.dumps(victim_manifest), encoding="utf-8"
        )
        monkeypatch.setenv("MODULES_DIR", str(modules_dir))

        def fake_download(_url, target_dir):
            os.makedirs(target_dir, exist_ok=True)
            claimant_manifest = {
                "id": "community.claimant",
                "name": "Claimant",
                "description": "Conflicting module",
                "version": "1.0.0",
                "author": "DOCSight",
                "minAppVersion": "2026.2",
                "type": "integration",
                "contributes": {},
                "config": {shared_key: ""},
                "config_secrets": [shared_key],
            }
            with open(
                os.path.join(target_dir, "manifest.json"), "w", encoding="utf-8"
            ) as handle:
                json.dump(claimant_manifest, handle)
            return True

        with patch(
            "app.blueprints.modules_bp.download_github_directory",
            side_effect=fake_download,
        ):
            response = client.post(
                "/api/modules/install",
                data=json.dumps(
                    {
                        "id": "community.claimant",
                        "download_url": "https://api.github.com/test",
                    }
                ),
                content_type="application/json",
            )

        assert response.status_code == 422
        assert json.loads(response.data) == {
            "success": False,
            "error": "Invalid module manifest",
        }
        assert victim_dir.exists()
        assert not (modules_dir / "community.claimant").exists()


class TestThemesInstall:
    download_url = "https://api.github.com/repos/example/themes/contents/theme"

    @pytest.fixture(autouse=True)
    def registry(self):
        entries = [_registry_entry(theme_id, self.download_url) for theme_id in ("fresh.theme", "root.alias")]
        with patch("app.blueprints.modules_bp.fetch_theme_registry", return_value=entries) as fetch:
            yield fetch

    @pytest.mark.parametrize("path_module,base,expected", [
        (posixpath, "/", "/root_alias"),
        (posixpath, "//", "//root_alias"),
        (posixpath, "/Modules/../Themes/", "/Themes/root_alias"),
        (ntpath, "C:\\", "C:\\root_alias"),
        (ntpath, "C:/Modules/../Themes/", "C:\\Themes\\root_alias"),
        (ntpath, "//SERVER/Share/", "\\\\SERVER\\Share\\root_alias"),
        (ntpath, "//SERVER/Share/Modules/../Themes/", "\\\\SERVER\\Share\\Themes\\root_alias"),
    ])
    def test_occupied_check_uses_absolute_unresolved_path(self, client, monkeypatch, path_module, base, expected):
        from app.blueprints import modules_bp

        occupied = MagicMock(return_value=True)
        path_ops = SimpleNamespace(
            join=path_module.join, abspath=path_module.abspath,
            normcase=path_module.normcase, lexists=occupied,
        )
        # Keep foreign path operations local; resolving the entry is not allowed.
        monkeypatch.setattr(modules_bp, "os", SimpleNamespace(path=path_ops, sep=path_module.sep))
        monkeypatch.setattr(modules_bp, "get_modules_dir", lambda: base)
        with patch.object(modules_bp, "safe_child_path") as resolve, \
             patch.object(modules_bp, "download_theme") as download:
            response = client.post("/api/themes/install", json={
                "id": "root.alias", "download_url": self.download_url,
            })
        assert response.status_code == 409
        assert response.get_json() == {"success": False, "error": "Theme already installed"}
        occupied.assert_called_once_with(expected)
        resolve.assert_not_called()
        download.assert_not_called()

    @pytest.mark.parametrize("base,target", [
        ("C:\\Modules", "C:\\Modules\\root_alias"),
        ("\\\\SERVER\\Share\\Modules", "\\\\SERVER\\Share\\Modules\\root_alias"),
    ])
    def test_existing_windows_target_preserves_probe_spelling(self, client, monkeypatch, base, target):
        from app.blueprints import modules_bp

        # Model case-sensitive Windows: only the original spelling is occupied.
        occupied = MagicMock(side_effect=lambda path: path == target)
        path_ops = SimpleNamespace(
            join=ntpath.join, abspath=ntpath.abspath,
            normcase=ntpath.normcase, lexists=occupied,
        )
        monkeypatch.setattr(modules_bp, "os", SimpleNamespace(path=path_ops, sep=ntpath.sep))
        monkeypatch.setattr(modules_bp, "get_modules_dir", lambda: base)
        with patch.object(modules_bp, "safe_child_path", return_value=target) as resolve, \
             patch.object(modules_bp, "download_theme", return_value=True) as download, \
             patch.object(modules_bp, "_remove_downloaded_module") as remove:
            response = client.post("/api/themes/install", json={
                "id": "root.alias", "download_url": self.download_url,
            })

        assert response.status_code == 409
        assert response.get_json() == {"success": False, "error": "Theme already installed"}
        occupied.assert_called_once_with(target)
        resolve.assert_not_called()
        download.assert_not_called()
        remove.assert_not_called()

    @pytest.fixture
    def modules_dir(self, tmp_path, monkeypatch):
        modules_dir = tmp_path / "modules"
        modules_dir.mkdir()
        monkeypatch.setenv("MODULES_DIR", str(modules_dir))
        return modules_dir

    @pytest.mark.parametrize("target_kind", [
        "directory", "file", "symlink", "dangling_symlink", "root_alias",
        "outside_symlink", "sibling_symlink",
    ])
    def test_existing_target_is_untouched(self, client, modules_dir, tmp_path, target_kind):
        target = modules_dir / "root_alias"
        sentinel = modules_dir / "keep.txt"
        sentinel.write_text("keep", encoding="utf-8")
        link_target = None
        if target_kind == "directory":
            target.mkdir()
            (target / "keep.txt").write_text("keep", encoding="utf-8")
        elif target_kind == "file":
            target.write_text("keep", encoding="utf-8")
        else:
            link_target = {
                "symlink": modules_dir / "existing",
                "dangling_symlink": modules_dir / "missing",
                "root_alias": modules_dir,
                "outside_symlink": tmp_path / "outside",
                "sibling_symlink": tmp_path / "modules_sibling",
            }[target_kind]
            if target_kind != "dangling_symlink":
                link_target.mkdir(exist_ok=True)
                (link_target / "keep.txt").write_text("keep", encoding="utf-8")
            symlink_or_skip(target, link_target, target_is_directory=True)
            original_link = os.readlink(target)

        with patch("app.module_download._open_trusted_url") as transport, \
             patch("app.blueprints.modules_bp.download_theme", wraps=download_theme) as download, \
             patch("shutil.rmtree") as remove:
            transport.return_value = BytesIO(b"[]")
            response = client.post("/api/themes/install", json={
                "id": "root.alias", "download_url": self.download_url,
            })

            assert response.status_code == 409, (response.get_json(), remove.call_args_list)
            assert response.get_json() == {"success": False, "error": "Theme already installed"}
            download.assert_not_called()
            transport.assert_not_called()
            remove.assert_not_called()

        assert sentinel.read_text(encoding="utf-8") == "keep"
        if link_target is not None:
            assert target.is_symlink()
            assert os.readlink(target) == original_link
            assert target.resolve() == link_target.resolve()
            if target_kind == "dangling_symlink":
                assert not link_target.exists()
            else:
                assert (link_target / "keep.txt").read_text(encoding="utf-8") == "keep"
        elif target_kind == "directory":
            assert (target / "keep.txt").read_text(encoding="utf-8") == "keep"
        else:
            assert target.read_text(encoding="utf-8") == "keep"

    @pytest.mark.parametrize("download_result", ["empty", "failed"])
    def test_failed_fresh_install_cleans_only_new_target(self, client, modules_dir, download_result):
        sentinel = modules_dir / "keep.txt"
        sentinel.write_text("keep", encoding="utf-8")
        with patch("app.module_download._open_trusted_url") as transport, \
             patch("shutil.rmtree", wraps=shutil.rmtree) as remove:
            transport.return_value = BytesIO(b"[]")
            if download_result == "failed":
                transport.side_effect = OSError("download interrupted")
            response = client.post("/api/themes/install", json={
                "id": "fresh.theme", "download_url": self.download_url,
            })

            assert response.status_code == 500
            assert response.get_json() == {"success": False, "error": "Download failed"}
            transport.assert_called_once_with(self.download_url, timeout=30)
            remove.assert_called_once_with(str(modules_dir.resolve() / "fresh_theme"), ignore_errors=True)
        assert not (modules_dir / "fresh_theme").exists()
        assert sentinel.read_text(encoding="utf-8") == "keep"

    def test_install_owns_failed_theme_cleanup(self, client, modules_dir):
        sentinel = modules_dir / "keep.txt"
        sentinel.write_text("keep", encoding="utf-8")

        def invalid_download(_url, target_dir):
            os.mkdir(target_dir)
            with open(os.path.join(target_dir, "partial.json"), "w") as partial:
                partial.write("{}")
            return False

        with patch("app.blueprints.modules_bp.download_theme", side_effect=invalid_download):
            response = client.post("/api/themes/install", json={
                "id": "fresh.theme", "download_url": self.download_url,
            })

        assert response.status_code == 500
        assert response.get_json() == {"success": False, "error": "Download failed"}
        assert not (modules_dir / "fresh_theme").exists()
        assert sentinel.read_text(encoding="utf-8") == "keep"

    THEME_MANIFEST = {"id": "fresh.theme", "name": "Fresh", "description": "Test theme",
                      "version": "1.0.0", "author": "DOCSight", "minAppVersion": "2026.2",
                      "type": "theme", "contributes": {"theme": "theme.json"}}
    THEME_DATA = {"dark": {"--bg": "#111"}, "light": {"--bg": "#fff"}}

    def _serve_theme(self, files):
        listing = [
            {"type": "file", "name": name,
             "download_url": f"https://raw.githubusercontent.com/example/themes/main/{name}"}
            for name in files
        ]
        responses = [BytesIO(json.dumps(data).encode()) for data in [listing, *files.values()]]
        return patch("app.module_download._open_trusted_url", side_effect=responses)

    def test_fresh_install_downloads_theme(self, client, modules_dir):
        files = {"manifest.json": self.THEME_MANIFEST, "theme.json": self.THEME_DATA}
        with self._serve_theme(files) as transport, \
             patch("shutil.rmtree") as remove:
            response = client.post("/api/themes/install", json={"id": "fresh.theme"})
            assert response.status_code == 200
            assert response.get_json() == {"success": True, "restart_required": True}
            assert transport.call_count == 3
            assert transport.call_args_list[0].args == (self.download_url,)
            remove.assert_not_called()
        for name, data in files.items():
            assert json.loads((modules_dir / "fresh_theme" / name).read_text(encoding="utf-8")) == data

    def test_downloads_from_the_registry_not_the_browser(self, client, modules_dir):
        with patch("app.blueprints.modules_bp.download_theme", return_value=False) as download:
            client.post("/api/themes/install", json={
                "id": "fresh.theme", "download_url": "https://api.github.com/attacker",
            })
        download.assert_called_once_with(self.download_url, str(modules_dir.resolve() / "fresh_theme"))

    def test_theme_missing_from_registry_is_not_downloaded(self, client, modules_dir):
        with patch("app.blueprints.modules_bp.download_theme") as download:
            response = client.post("/api/themes/install", json={
                "id": "unlisted.theme", "download_url": self.download_url,
            })
        assert response.status_code == 404
        assert response.get_json() == {"success": False, "error": "Theme is not in the registry"}
        download.assert_not_called()
        assert not (modules_dir / "unlisted_theme").exists()

    @pytest.mark.parametrize("manifest,theme", [
        ({"type": "analysis", "contributes": {}}, THEME_DATA),
        ({"type": "analysis", "contributes": {"theme": "theme.json"}}, THEME_DATA),
        ({"type": "theme", "contributes": {"theme": "theme.json"}, "id": "other.theme"}, THEME_DATA),
        ({"contributes": {"theme": "theme.json"}, "version": None}, THEME_DATA),
        ({}, {"dark": {"--bg": "#111"}}),
        ({}, {"dark": {"--bg": 1}, "light": {"--bg": "#fff"}}),
        ({}, ["not", "a", "theme"]),
    ], ids=["not-a-theme", "theme-json-on-other-type", "other-id", "broken-manifest",
            "missing-section", "non-string-value", "not-an-object"])
    def test_invalid_theme_download_is_rejected_and_removed(self, client, modules_dir, manifest, theme):
        sentinel = modules_dir / "keep.txt"
        sentinel.write_text("keep", encoding="utf-8")
        files = {"manifest.json": {**self.THEME_MANIFEST, **manifest}, "theme.json": theme}
        with self._serve_theme(files):
            response = client.post("/api/themes/install", json={"id": "fresh.theme"})

        assert response.status_code == 422
        assert response.get_json() == {"success": False, "error": "Invalid theme manifest"}
        assert not (modules_dir / "fresh_theme").exists()
        assert sentinel.read_text(encoding="utf-8") == "keep"

    def test_theme_json_with_invalid_utf8_is_rejected_and_removed(self, client, modules_dir):
        listing = [
            {"type": "file", "name": name,
             "download_url": f"https://raw.githubusercontent.com/example/themes/main/{name}"}
            for name in ("manifest.json", "theme.json")
        ]
        responses = [BytesIO(json.dumps(listing).encode()),
                     BytesIO(json.dumps(self.THEME_MANIFEST).encode()),
                     BytesIO(b'{"dark": {"--bg": "\xff\xfe"}}')]
        with patch("app.module_download._open_trusted_url", side_effect=responses):
            response = client.post("/api/themes/install", json={"id": "fresh.theme"})

        assert response.status_code == 422
        assert response.get_json() == {"success": False, "error": "Invalid theme manifest"}
        assert not (modules_dir / "fresh_theme").exists()

    def test_install_holds_the_modules_lock(self, client, modules_dir):
        from app.blueprints import modules_bp

        def locked_download(_url, _target_dir):
            assert modules_bp._MODULES_LOCK.locked()
            return False

        with patch("app.blueprints.modules_bp.download_theme", side_effect=locked_download) as download:
            client.post("/api/themes/install", json={"id": "fresh.theme"})
        download.assert_called_once()
        assert not modules_bp._MODULES_LOCK.locked()

    def test_rejects_invalid_theme_id(self, client):
        """Theme ID with special chars or traversal patterns is rejected with 400."""
        for bad_id in ["../etc/passwd", "UPPER", "has spaces", "semi;colon"]:
            resp = client.post("/api/themes/install",
                               data=json.dumps({"id": bad_id, "download_url": "https://example.com"}),
                               content_type="application/json")
            assert resp.status_code == 400, f"Expected 400 for theme id {bad_id!r}, got {resp.status_code}"
            data = json.loads(resp.data)
            assert data["success"] is False


class TestModulesUninstall:
    def test_rejects_missing_id(self, client):
        resp = client.post("/api/modules/uninstall",
                           data=json.dumps({}),
                           content_type="application/json")
        assert resp.status_code == 400

    def test_rejects_not_installed(self, client):
        resp = client.post("/api/modules/uninstall",
                           data=json.dumps({"id": "nonexistent.module"}),
                           content_type="application/json")
        assert resp.status_code == 404

    def test_rejects_builtin_uninstall(self, client):
        with patch("app.blueprints.modules_bp._scan_installed_community_ids") as mock_scan, \
             patch("app.blueprints.modules_bp.current_runtime") as mock_loader:
            mock_scan.return_value = {"docsight.speedtest": ("docsight_speedtest", "1.0.0")}
            mock_mod = MagicMock()
            mock_mod.id = "docsight.speedtest"
            mock_mod.builtin = True
            mock_loader.return_value.module_loader.get_modules.return_value = [mock_mod]
            resp = client.post("/api/modules/uninstall",
                               data=json.dumps({"id": "docsight.speedtest"}),
                               content_type="application/json")
            assert resp.status_code == 403


def _write_manifest(directory, version, mod_id="community.test", **extra):
    os.makedirs(directory, exist_ok=True)
    manifest = {"id": mod_id, "name": "Community Test", "description": "Test module", "version": version,
                "author": "DOCSight", "minAppVersion": "2026.1", "type": "analysis", "contributes": {}, **extra}
    with open(os.path.join(directory, "manifest.json"), "w", encoding="utf-8") as handle:
        json.dump(manifest, handle)


@pytest.mark.parametrize(("candidate", "current", "newer"), [
    ("1.1.0", "1.0.0", True),
    ("1.10", "1.9", True),
    ("v1.2", "1.1", True),
    ("1.1.0", "1.1", False),
    ("1.0", "1.1", False),
    ("1.1-beta", "1.0", False),
    ("1.\u00b2", "1.0", False),
    ("", "1.0", False),
])
def test_only_a_clearly_newer_version_is_an_update(candidate, current, newer):
    from app.blueprints.modules_bp import _is_newer
    assert _is_newer(candidate, current) is newer


class TestModulesUpdate:
    REGISTRY_URL = "https://api.github.com/repos/itsDNNS/docsight-modules/contents/test"

    @pytest.fixture
    def installed(self, tmp_path, monkeypatch):
        """community.test 1.0.0, installed and disabled in a folder whose name is not its id."""
        modules_dir = tmp_path / "modules"
        _write_manifest(modules_dir / "test-folder", "1.0.0")
        (modules_dir / "test-folder" / "old.txt").write_text("old")
        monkeypatch.setenv("MODULES_DIR", str(modules_dir))
        config = current_runtime().config_manager
        config.save_disabled_modules(config.get_disabled_modules() | {"community.test"})
        return modules_dir

    def _update(self, client, registry_version="1.1.0", download=None):
        entries = [{"id": "community.test", "name": "Community Test", "version": registry_version,
                    "download_url": self.REGISTRY_URL, "min_app_version": "2026.1"}]
        calls = []

        def fake_download(url, target_dir):
            calls.append(url)
            return download(target_dir) if download else (_write_manifest(target_dir, "1.1.0"), True)[1]

        with patch("app.blueprints.modules_bp.fetch_module_registry", return_value=entries), \
                patch("app.blueprints.modules_bp.download_github_directory", side_effect=fake_download):
            response = client.post("/api/modules/update", json={"id": "community.test", "download_url": "https://api.github.com/other"})
        return response, calls

    def test_registry_lists_the_installed_version_and_whether_an_update_exists(self, client, installed):
        entries = [{"id": "community.test", "version": "1.1.0"}, {"id": "community.other", "version": "2.0"}]
        with patch("app.blueprints.modules_bp.fetch_module_registry", return_value=entries):
            listed = client.get("/api/modules/registry").get_json()
        assert [(m["status"], m.get("installed_version"), m.get("update_available")) for m in listed] == [
            ("installed_disabled", "1.0.0", True), ("not_installed", None, None)]

    def test_update_replaces_the_files_from_the_registry_and_keeps_the_state(self, client, installed):
        response, calls = self._update(client)

        assert response.status_code == 200 and response.get_json() == {"success": True, "restart_required": True}
        assert calls == [self.REGISTRY_URL]  # never the address the browser sent
        assert sorted(os.listdir(installed)) == ["test-folder"]
        assert sorted(os.listdir(installed / "test-folder")) == ["manifest.json"]
        assert json.loads((installed / "test-folder" / "manifest.json").read_text())["version"] == "1.1.0"
        assert "community.test" in current_runtime().config_manager.get_disabled_modules()

    @pytest.mark.parametrize(("registry_version", "download", "status"), [
        ("1.0.0", None, 409),
        ("1.1.0", lambda target: False, 500),
        ("1.1.0", lambda target: (_write_manifest(target, "1.1.0", mod_id="community.someone_else"), True)[1], 422),
        ("1.1.0", lambda target: (_write_manifest(target, "1.0.0"), True)[1], 422),
        ("1.1.0", lambda target: (_write_manifest(target, "1.1.0", config={"admin_password": ""},
                                                       config_secrets=["admin_password"]), True)[1], 422),
    ], ids=["up-to-date", "download-fails", "other-module", "not-newer", "claims-core-setting"])
    def test_a_failed_update_leaves_the_installed_module_untouched(self, client, installed, registry_version, download, status):
        response, _ = self._update(client, registry_version, download)

        assert response.status_code == status and response.get_json()["success"] is False
        assert sorted(os.listdir(installed)) == ["test-folder"]
        assert sorted(os.listdir(installed / "test-folder")) == ["manifest.json", "old.txt"]

    @pytest.mark.parametrize("restore_fails", [False, True])
    def test_a_failed_swap_restores_the_installed_module_or_keeps_it_aside(self, client, installed, restore_fails):
        real_rename = os.rename
        failing = {"module", "previous"} if restore_fails else {"module"}

        def rename(source, target):
            if os.path.basename(source) in failing:  # moving the new version in, or the old one back
                raise OSError("in use")
            real_rename(source, target)

        with patch("app.blueprints.modules_bp.os.rename", side_effect=rename):
            response, _ = self._update(client)

        assert response.status_code == 500
        if restore_fails:
            [staging] = os.listdir(installed)
            assert sorted(os.listdir(installed / staging / "previous")) == ["manifest.json", "old.txt"]
        else:
            assert sorted(os.listdir(installed)) == ["test-folder"]
            assert sorted(os.listdir(installed / "test-folder")) == ["manifest.json", "old.txt"]

    @pytest.mark.parametrize(("other_module", "status"), [(False, 200), (True, 422)],
                             ids=["keeps-its-own-secret", "takes-another-modules-secret"])
    def test_an_update_keeps_its_own_secret_but_cannot_take_another(self, client, installed, other_module, status):
        secret = {"config": {"api_token": ""}, "config_secrets": ["api_token"]}
        _write_manifest(installed / ("other" if other_module else "test-folder"), "1.0.0",
                        mod_id="community.other" if other_module else "community.test", **secret)

        response, _ = self._update(client, download=lambda target: (_write_manifest(target, "1.1.0", **secret), True)[1])

        assert response.status_code == status

    def test_a_linked_module_folder_is_not_replaced(self, client, installed):
        """A link that leaves the module root is refused by the path check; one inside it too."""
        (installed / "repos").mkdir()
        shutil.move(installed / "test-folder", installed / "repos" / "checkout")
        symlink_or_skip(installed / "test-folder", installed / "repos" / "checkout", target_is_directory=True)

        response, calls = self._update(client)

        assert response.status_code == 409 and calls == []
        assert os.path.islink(installed / "test-folder")

    @pytest.mark.parametrize("mod_id", ["community.missing", "community.unlisted", []])
    def test_only_installed_modules_from_the_registry_can_be_updated(self, client, installed, mod_id):
        if mod_id == "community.unlisted":
            _write_manifest(installed / "unlisted", "1.0", mod_id=mod_id)
        with patch("app.blueprints.modules_bp.fetch_module_registry", return_value=[]):
            assert client.post("/api/modules/update", json={"id": mod_id}).status_code == 404
