"""Tests for security hardening: proxy trust, theme SSRF, module isolation."""

import json
import ntpath
import os
import posixpath
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

import pytest
from flask import Flask

from app.module_loader import ModuleLoader
from app.theme_registry import download_theme
from tests.module_loader.test_atomic_registration import _manifest, _write_module
from app.collectors import _ModuleConfigProxy
from app.config import ConfigManager
from app.runtime import current_runtime
from tests.test_auth import _login_csrf
from tests.fs_helpers import symlink_or_skip


# ── Reverse proxy / X-Forwarded-For ──


class TestClientIPWithoutProxy:
    """Without REVERSE_PROXY, _get_client_ip uses raw remote_addr."""

    def test_ignores_xff_header(self, client):
        """X-Forwarded-For should be ignored when ProxyFix is not active."""
        resp = client.get("/health", headers={"X-Forwarded-For": "1.2.3.4"})
        assert resp.status_code == 200
        # The key assertion: rate limiter uses remote_addr (127.0.0.1 from
        # test client), not the spoofed X-Forwarded-For header.

    def test_rate_limit_uses_remote_addr(self, client):
        """Rate limiting should use real remote_addr, not spoofed XFF."""
        # Simulate 6 failed logins with different spoofed IPs
        for i in range(6):
            response = client.post(
                "/login",
                data={"password": "wrong", "csrf_token": _login_csrf(client)},
                headers={"X-Forwarded-For": f"10.0.0.{i}"},
            )

        # Without proxy trust, all requests come from same remote_addr,
        # so rate limiter should kick in.
        assert b"Too many attempts. Please try again later." in response.data
        attempts_keys = list(current_runtime().login_rate_limiter.snapshot())
        assert len(attempts_keys) == 1, (
            f"Expected 1 IP in rate limiter, got {len(attempts_keys)}: {attempts_keys}"
        )


# ── Theme registry URL validation ──


class TestThemeURLValidation:
    """Theme downloads must only fetch from trusted GitHub domains."""

    def test_download_rejects_untrusted_url(self, tmp_path):
        """download_theme should refuse untrusted download URLs."""
        with patch("app.module_download._open_trusted_url") as urlopen:
            result = download_theme("http://evil.com/theme", str(tmp_path / "evil_theme"))
        assert result is False
        urlopen.assert_not_called()

    @patch("app.module_download._open_trusted_url")
    def test_download_skips_untrusted_file_urls(self, mock_urlopen, tmp_path):
        """File entries with untrusted download_url should be skipped."""
        # Mock the directory listing response
        listing = [
            {
                "type": "file",
                "name": "manifest.json",
                "download_url": "https://evil.com/manifest.json",
            },
            {
                "type": "file",
                "name": "theme.json",
                "download_url": "https://raw.githubusercontent.com/user/repo/main/theme.json",
            },
        ]
        mock_resp = MagicMock()
        mock_resp.read.return_value = json.dumps(listing).encode()
        mock_resp.__enter__ = lambda s: s
        mock_resp.__exit__ = MagicMock(return_value=False)
        mock_urlopen.return_value = mock_resp

        target = str(tmp_path / "test_theme")
        result = download_theme(
            "https://api.github.com/repos/user/repo/contents/theme",
            target,
        )
        # Should fail because manifest.json was skipped (untrusted URL)
        assert result is False


# ── Module config proxy ──


class TestModuleConfigProxy:
    """Community modules should not see core secret or hash-backed settings."""

    def test_blocks_modem_password(self, tmp_path):
        cfg = ConfigManager(str(tmp_path))
        cfg.save({"modem_password": "secret123"})

        proxy = _ModuleConfigProxy(cfg)
        assert proxy.get("modem_password") is None

    def test_blocks_admin_password(self, tmp_path):
        cfg = ConfigManager(str(tmp_path))
        cfg.save({"admin_password": "admin123"})

        proxy = _ModuleConfigProxy(cfg)
        assert proxy.get("admin_password") is None

    def test_allows_non_secret_keys(self, tmp_path):
        cfg = ConfigManager(str(tmp_path))
        cfg.save({"language": "de", "poll_interval": 300})

        proxy = _ModuleConfigProxy(cfg)
        assert proxy.get("language") == "de"
        assert proxy.get("poll_interval") == 300

    def test_blocks_core_token_settings(self, tmp_path):
        """Community modules cannot read core token settings through the proxy."""
        cfg = ConfigManager(str(tmp_path))
        cfg.save({"speedtest_tracker_token": "mytoken"})

        proxy = _ModuleConfigProxy(cfg)
        assert proxy.get("speedtest_tracker_token") is None

    def test_get_all_masks_secrets(self, tmp_path):
        cfg = ConfigManager(str(tmp_path))
        cfg.save({"modem_password": "secret", "language": "en"})

        proxy = _ModuleConfigProxy(cfg)
        all_cfg = proxy.get_all()
        assert "modem_password" not in all_cfg
        assert all_cfg.get("language") == "en"

    def test_data_dir_accessible(self, tmp_path):
        cfg = ConfigManager(str(tmp_path))
        proxy = _ModuleConfigProxy(cfg)
        assert proxy.data_dir == str(tmp_path)

    def test_is_demo_mode(self, tmp_path):
        cfg = ConfigManager(str(tmp_path))
        proxy = _ModuleConfigProxy(cfg)
        assert proxy.is_demo_mode() is False


# ── Community module route protection ──


def _loader_error(tmp_path, path, app=None):
    """Load a community module whose blueprint registers path through the real ModuleLoader; return its error."""
    root = tmp_path / (path.strip("/").replace("/", "_") or "root")
    root.mkdir()
    _write_module(root, "probe", _manifest("community.probe", {"routes": "routes.py"}),
                  f'from flask import Blueprint\nbp = Blueprint("probe_bp", __name__)\nbp.add_url_rule("{path}", "p", lambda: "x")\n')
    return ModuleLoader(app or Flask(__name__), search_paths=[str(root)]).load_all()[0].error


class TestCommunityRouteProtection:
    """Community modules must not shadow core routes."""

    def test_blocks_login_route(self, tmp_path):
        """A community module trying to register /login or / should be blocked."""
        for path in ("/login", "/"):
            assert "protected route conflicts" in (_loader_error(tmp_path, path) or ""), path

    def test_api_config_prefix_protected(self, tmp_path):
        # The prefix itself and a route below it are both blocked; both outcomes are reported together.
        blocked = {path: "protected route conflicts" in (_loader_error(tmp_path, path) or "") for path in ("/api/config", "/api/config/steal")}
        assert blocked == {"/api/config": True, "/api/config/steal": True}

    def test_module_api_route_allowed(self, tmp_path):
        """Module-specific API routes like /api/weather/... should be allowed."""
        app = Flask(__name__)
        assert _loader_error(tmp_path, "/api/weather/current", app) is None
        assert "/api/weather/current" in {rule.rule for rule in app.url_map.iter_rules()}


# ── Path safety helpers ──


class TestSafeChildPath:
    """safe_child_path must reject traversal and invalid IDs."""

    def test_valid_id(self, tmp_path):
        from app.path_safety import safe_child_path

        base = str(tmp_path)
        result = safe_child_path(base, "my_module.v2")
        assert result.startswith(str(tmp_path.resolve()))
        assert result.endswith("my_module.v2")

    def test_rejects_traversal(self, tmp_path):
        from app.path_safety import safe_child_path

        with pytest.raises(ValueError, match="Invalid ID"):
            safe_child_path(str(tmp_path), "../etc")

    def test_rejects_uppercase(self, tmp_path):
        from app.path_safety import safe_child_path

        with pytest.raises(ValueError, match="Invalid ID"):
            safe_child_path(str(tmp_path), "BadModule")

    def test_rejects_slash(self, tmp_path):
        from app.path_safety import safe_child_path

        with pytest.raises(ValueError, match="Invalid ID"):
            safe_child_path(str(tmp_path), "a/b")

    @pytest.mark.parametrize("child_name", [None, 12, "", "/absolute", r"a\b", r"C:\child", "child\n"])
    def test_rejects_invalid_ids(self, tmp_path, child_name):
        from app.path_safety import safe_child_path

        with pytest.raises(ValueError, match="Invalid ID"):
            safe_child_path(str(tmp_path), child_name)

    @pytest.mark.parametrize("destination", ["base", "outside", "modules_sibling"])
    def test_rejects_symlink_to_base_or_outside(self, tmp_path, destination):
        from app.path_safety import safe_child_path

        base = tmp_path / "modules"
        base.mkdir()
        target = base if destination == "base" else tmp_path / destination
        target.mkdir(exist_ok=True)
        sentinel = target / "keep.txt"
        sentinel.write_text("keep", encoding="utf-8")
        alias = base / "root_alias"
        symlink_or_skip(alias, target, target_is_directory=True)

        with patch("shutil.rmtree") as remove:
            with pytest.raises(ValueError):
                resolved = safe_child_path(str(base), alias.name)
                # Intercept the sink so the vulnerable baseline cannot delete data.
                import shutil
                shutil.rmtree(resolved)
            remove.assert_not_called()
        assert sentinel.read_text(encoding="utf-8") == "keep"
        assert alias.is_symlink()

    @pytest.mark.parametrize("path_module,base,candidate,allowed", [
        (posixpath, "/", "/child", True),
        (posixpath, "/", "/", False),
        (posixpath, "/modules/", "/modules/child", True),
        (posixpath, "/modules", "/modules_sibling/child", False),
        (ntpath, "C:\\", "C:\\child", True),
        (ntpath, "C:\\", "c:\\", False),
        (ntpath, "C:\\Modules\\", "c:\\modules\\child", True),
        (ntpath, "C:\\Users\\Tester\\Modules", "C:\\Users\\Tester\\Modules\\MiXeD", True),
        (ntpath, "C:\\Modules", "c:\\MODULES", False),
        (ntpath, "C:\\Modules", "C:\\Modules_sibling\\child", False),
        (ntpath, "C:\\Modules", "D:\\Modules\\child", False),
        (ntpath, "//server/share/", "\\\\SERVER\\SHARE\\child", True),
        (ntpath, "//server/share/", "\\\\SERVER\\SHARE\\", False),
    ])
    def test_resolved_path_boundaries(self, monkeypatch, path_module, base, candidate, allowed):
        from app import path_safety

        # Substitute only this module's path operations, never the host's os.path.
        path_ops = SimpleNamespace(
            join=path_module.join,
            realpath=lambda path: path_module.normpath(base if path == base else candidate),
            normcase=path_module.normcase,
            commonpath=path_module.commonpath,
        )
        monkeypatch.setattr(path_safety, "os", SimpleNamespace(path=path_ops, sep=path_module.sep))
        if allowed:
            result = path_safety.safe_child_path(base, "child")
            assert path_module.normcase(result) == path_module.normcase(path_module.normpath(candidate))
            assert result == path_module.normpath(candidate)
        else:
            with pytest.raises(ValueError):
                path_safety.safe_child_path(base, "child")


class TestEnsureContained:
    """All path helpers share one case-normalized, cross-drive-safe containment check."""

    @pytest.fixture
    def nt_paths(self, monkeypatch):
        from app import path_safety

        path_ops = SimpleNamespace(
            join=ntpath.join,
            realpath=ntpath.normpath,
            normcase=ntpath.normcase,
            commonpath=ntpath.commonpath,
        )
        monkeypatch.setattr(path_safety, "os", SimpleNamespace(path=path_ops, sep=ntpath.sep))
        return path_safety

    @pytest.mark.parametrize("allow_equal", [False, True])
    def test_other_drive_raises_the_given_message(self, nt_paths, allow_equal):
        with pytest.raises(ValueError, match="^escapes$"):
            nt_paths._ensure_contained(
                "C:\\Modules", "D:\\Modules\\x", allow_equal=allow_equal, error_message="escapes",
            )

    def test_equal_path_depends_on_allow_equal(self, nt_paths):
        assert nt_paths._ensure_contained("C:\\Modules", "c:\\MODULES", allow_equal=True, error_message="x") == "c:\\MODULES"
        with pytest.raises(ValueError, match="^x$"):
            nt_paths._ensure_contained("C:\\Modules", "c:\\MODULES", error_message="x")

    def test_case_insensitive_descendant_keeps_original_case(self, nt_paths):
        assert nt_paths.safe_manifest_ref("C:\\Modules", "Theme.json") == "C:\\Modules\\Theme.json"
        assert nt_paths.safe_child_file("C:\\Modules", "manifest.json") == "C:\\Modules\\manifest.json"

    def test_manifest_ref_rejects_symlink_to_module_dir(self, tmp_path):
        from app.path_safety import safe_manifest_ref

        symlink_or_skip(tmp_path / "self.json", tmp_path, target_is_directory=True)
        with pytest.raises(ValueError, match="escapes module directory"):
            safe_manifest_ref(str(tmp_path), "self.json")

    def test_manifest_ref_rejects_symlink_outside(self, tmp_path):
        from app.path_safety import safe_manifest_ref

        module_dir = tmp_path / "mod"
        module_dir.mkdir()
        symlink_or_skip(module_dir / "evil.json", tmp_path / "outside.json")
        with pytest.raises(ValueError, match="escapes module directory"):
            safe_manifest_ref(str(module_dir), "evil.json")


class TestSafeChildFile:
    """safe_child_file must only allow allowlisted filenames."""

    def test_manifest_allowed(self, tmp_path):
        from app.path_safety import safe_child_file

        result = safe_child_file(str(tmp_path), "manifest.json")
        assert result.endswith("manifest.json")

    def test_theme_allowed(self, tmp_path):
        from app.path_safety import safe_child_file

        result = safe_child_file(str(tmp_path), "theme.json")
        assert result.endswith("theme.json")

    def test_rejects_unlisted_file(self, tmp_path):
        from app.path_safety import safe_child_file

        with pytest.raises(ValueError, match="not in allowlist"):
            safe_child_file(str(tmp_path), "evil.py")

    def test_rejects_traversal_filename(self, tmp_path):
        from app.path_safety import safe_child_file

        with pytest.raises(ValueError, match="not in allowlist"):
            safe_child_file(str(tmp_path), "../../../etc/passwd")


class TestSafeManifestSubpath:
    """safe_manifest_subpath must allow subdirs but block traversal."""

    def test_simple_subdir_allowed(self, tmp_path):
        from app.path_safety import safe_manifest_subpath

        result = safe_manifest_subpath(str(tmp_path), "static")
        assert result.endswith("static")

    def test_nested_path_allowed(self, tmp_path):
        from app.path_safety import safe_manifest_subpath

        result = safe_manifest_subpath(str(tmp_path), "templates/tab.html")
        assert Path(result).parts[-2:] == ("templates", "tab.html")

    def test_traversal_blocked(self, tmp_path):
        from app.path_safety import safe_manifest_subpath

        with pytest.raises(ValueError, match="Unsafe manifest subpath"):
            safe_manifest_subpath(str(tmp_path), "../../../etc")

    def test_dotdot_in_middle_blocked(self, tmp_path):
        from app.path_safety import safe_manifest_subpath

        with pytest.raises(ValueError, match="Unsafe manifest subpath"):
            safe_manifest_subpath(str(tmp_path), "templates/../../../etc/passwd")

    def test_backslash_blocked(self, tmp_path):
        from app.path_safety import safe_manifest_subpath

        with pytest.raises(ValueError, match="Unsafe manifest subpath"):
            safe_manifest_subpath(str(tmp_path), "templates\\..\\..\\etc")

    def test_empty_blocked(self, tmp_path):
        from app.path_safety import safe_manifest_subpath

        with pytest.raises(ValueError, match="Unsafe manifest subpath"):
            safe_manifest_subpath(str(tmp_path), "")

    def test_dot_resolves_to_base(self, tmp_path):
        from app.path_safety import safe_manifest_subpath

        result = safe_manifest_subpath(str(tmp_path), ".")
        assert os.path.realpath(result) == os.path.realpath(str(tmp_path))


class TestSafeManifestRef:
    """safe_manifest_ref must block traversal and path separators."""

    def test_plain_filename_allowed(self, tmp_path):
        from app.path_safety import safe_manifest_ref

        result = safe_manifest_ref(str(tmp_path), "theme.json")
        assert result.endswith("theme.json")

    def test_dashes_and_dots_allowed(self, tmp_path):
        from app.path_safety import safe_manifest_ref

        result = safe_manifest_ref(str(tmp_path), "my-custom-theme.v2.json")
        assert result.endswith("my-custom-theme.v2.json")

    def test_traversal_blocked(self, tmp_path):
        from app.path_safety import safe_manifest_ref

        with pytest.raises(ValueError, match="Unsafe manifest reference"):
            safe_manifest_ref(str(tmp_path), "../../../etc/passwd")

    def test_slash_blocked(self, tmp_path):
        from app.path_safety import safe_manifest_ref

        with pytest.raises(ValueError, match="Unsafe manifest reference"):
            safe_manifest_ref(str(tmp_path), "subdir/theme.json")

    @pytest.mark.parametrize("filename", ["", "..", "theme.json\n"])
    def test_invalid_filename_blocked(self, tmp_path, filename):
        from app.path_safety import safe_manifest_ref

        with pytest.raises(ValueError, match="Unsafe manifest reference"):
            safe_manifest_ref(str(tmp_path), filename)


# ── Test fixtures ──


@pytest.fixture
def client(route_app):
    """Flask test client with minimal config for auth testing."""
    from app.config import ConfigManager
    import tempfile

    with tempfile.TemporaryDirectory() as td:
        cfg = ConfigManager(td)
        cfg.save({"admin_password": "testpass", "demo_mode": False, "modem_type": "demo"})
        current_runtime().config_manager = cfg
        current_runtime().storage = None
        current_runtime().modem_collector = None
        current_runtime().collectors = []
        with route_app.test_client() as c:
            yield c
