"""Tests for security audit findings: SSRF, restore authentication, XSS filter."""

import io
import json
import tempfile
from unittest.mock import MagicMock, patch

import pytest

from app.module_download import fetch_registry
from tests.conftest import OPEN_INSTANCE_ENVIRON


# ── Finding 1: SSRF via registry URL ──


def _fetch_untrusted(url):
    with patch("app.module_download._open_trusted_url") as urlopen:
        result = fetch_registry(url)
    urlopen.assert_not_called()
    return result


class TestFetchRegistrySSRF:
    """fetch_registry must reject untrusted URLs."""

    def test_rejects_http_url(self):
        result = _fetch_untrusted("http://evil.com/registry.json")
        assert result == []

    def test_rejects_internal_url(self):
        result = _fetch_untrusted("http://169.254.169.254/latest/meta-data/")
        assert result == []

    def test_rejects_file_url(self):
        result = _fetch_untrusted("file:///etc/passwd")
        assert result == []

    def test_rejects_localhost(self):
        result = _fetch_untrusted("http://localhost:8080/registry.json")
        assert result == []

    def test_rejects_untrusted_https(self):
        result = _fetch_untrusted("https://evil.com/registry.json")
        assert result == []

    @patch("app.module_download._open_trusted_url")
    def test_allows_trusted_github_url(self, mock_urlopen):
        registry_data = {"modules": [
            {"id": "test", "name": "Test", "version": "1.0",
             "download_url": "https://github.com/x", "min_app_version": "1.0"}
        ]}
        mock_resp = MagicMock()
        mock_resp.read.return_value = json.dumps(registry_data).encode()
        mock_resp.__enter__ = lambda s: s
        mock_resp.__exit__ = MagicMock(return_value=False)
        mock_urlopen.return_value = mock_resp

        result = fetch_registry(
            "https://raw.githubusercontent.com/user/repo/main/registry.json"
        )
        assert len(result) == 1
        assert result[0]["id"] == "test"

    @patch("app.module_download._open_trusted_url")
    def test_allows_github_api_url(self, mock_urlopen):
        registry_data = {"themes": [
            {"id": "t1", "name": "Theme", "version": "1.0",
             "download_url": "https://github.com/x", "min_app_version": "1.0"}
        ]}
        mock_resp = MagicMock()
        mock_resp.read.return_value = json.dumps(registry_data).encode()
        mock_resp.__enter__ = lambda s: s
        mock_resp.__exit__ = MagicMock(return_value=False)
        mock_urlopen.return_value = mock_resp

        result = fetch_registry(
            "https://api.github.com/repos/user/repo/contents/registry.json",
            key="themes",
        )
        assert len(result) == 1


# ── Finding 2: Restore before the first configuration ──


class TestRestoreAuth:
    """Restoring a backup replaces the admin password, so it always needs a signed-in admin."""

    @pytest.mark.parametrize("path", ["/api/restore/validate", "/api/restore"])
    def test_restore_requires_a_session_before_the_modem_is_configured(self, path):
        from app.app_factory import create_app
        from app.config import ConfigManager
        from app.modules.backup.routes import bp as backup_bp

        with tempfile.TemporaryDirectory() as td:
            cfg = ConfigManager(td)
            cfg.save({"admin_password": "route-auth-secret"})
            test_app = create_app(config_manager=cfg, environ={}, testing=True)
            test_app.register_blueprint(backup_bp)

            with patch("app.modules.backup.routes.restore_backup") as mock_restore, \
                 test_app.test_client() as c:
                resp = c.post(
                    path,
                    data={"file": (io.BytesIO(b"dummy"), "backup.tar.gz")},
                    content_type="multipart/form-data",
                )

            assert not cfg.is_configured()
            assert resp.status_code == 401
            mock_restore.assert_not_called()

    def test_restore_without_config_manager_rejected(self, make_config):
        """If the config manager is not initialized, /api/restore must bail out
        before touching the filesystem — no fallback to a hardcoded data dir."""
        from app.app_factory import create_app
        from app.modules.backup.routes import bp as backup_bp

        test_app = create_app(
            config_manager=make_config(), environ=dict(OPEN_INSTANCE_ENVIRON), testing=True
        )

        with patch("app.modules.backup.routes.current_runtime", return_value=MagicMock(config_manager=None)), \
             patch("app.modules.backup.routes.restore_backup") as mock_restore:
            test_app.register_blueprint(backup_bp)
            with test_app.test_client() as c:
                resp = c.post(
                    "/api/restore",
                    data={"file": (io.BytesIO(b"dummy"), "backup.tar.gz")},
                    content_type="multipart/form-data",
                )
            assert resp.status_code == 500
            assert resp.get_json() == {"error": "Not initialized"}
            # The missing guard previously let restore_backup run against "/data".
            mock_restore.assert_not_called()


# ── Finding 3: XSS in safe_html filter ──


def test_safe_html_filter_is_gone(app):
    """The unused, bypassable safe_html filter must stay removed."""
    from app import web

    assert not hasattr(web, "safe_html_filter")
    assert "safe_html" not in web.CORE_TEMPLATE_FILTERS
    assert "safe_html" not in app.jinja_env.filters
