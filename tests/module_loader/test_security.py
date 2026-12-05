"""Tests for module loader path traversal and security constraints."""

import json
import os
import sys

import pytest
from flask import Flask
from app.module_contributions import (
    _load_module_class, _read_json_contribution, plan_module_static,
    resolve_module_routes, validate_theme,
)
from app.module_loader import ModuleLoader
from app.module_registry import validate_manifest, ManifestError
from app.registration import RegistrationError
from tests.module_loader.test_themes import _VALID_THEME


class TestThemeSecurity:
    """Theme modules must NOT have collector, routes, or publisher."""

    def test_theme_forbidden_contributions_rejected(self):
        base = {
            "id": "test.badtheme",
            "name": "Bad Theme",
            "description": "d",
            "version": "1.0.0",
            "author": "Test",
            "minAppVersion": "2026.2",
            "type": "theme",
        }

        for contribution, spec in {
            "collector": "collector.py:Foo",
            "routes": "routes.py",
            "publisher": "pub.py:Foo",
        }.items():
            raw = {
                **base,
                "contributes": {"theme": "theme.json", contribution: spec},
            }
            with pytest.raises(ManifestError, match=contribution):
                validate_manifest(raw, "/path")

    def test_theme_with_static_allowed(self):
        raw = {
            "id": "test.goodtheme",
            "name": "Good Theme",
            "description": "d",
            "version": "1.0.0",
            "author": "Test",
            "minAppVersion": "2026.2",
            "type": "theme",
            "contributes": {"theme": "theme.json", "static": "static/"},
        }
        info = validate_manifest(raw, "/path")
        assert "static" in info.contributes


class TestThemePathTraversal:
    """Theme contributes['theme'] must not allow path traversal."""

    def test_traversal_blocked_on_load(self, tmp_path):
        """A theme with '../' in contributes.theme must be rejected by the sanitizer."""
        mod_dir = tmp_path / "eviltheme"
        mod_dir.mkdir()
        # Place a valid JSON file at the traversal target to prove the
        # sanitizer blocks it -- without the fix, this would load.
        escape_target = tmp_path / "stolen.json"
        escape_target.write_text(json.dumps(_VALID_THEME))
        (mod_dir / "manifest.json").write_text(json.dumps({
            "id": "test.eviltheme",
            "name": "Evil Theme",
            "description": "desc",
            "version": "1.0.0",
            "author": "Test",
            "minAppVersion": "2026.2",
            "type": "theme",
            "contributes": {"theme": "../stolen.json"},
        }))

        app = Flask(__name__)
        app.config["TESTING"] = True
        loader = ModuleLoader(app, search_paths=[str(tmp_path)])
        loader.load_all()

        mod = next(m for m in loader.get_modules() if m.id == "test.eviltheme")
        assert mod.error is not None
        assert "reference is unsafe" in mod.error.lower()
        assert "stolen.json" not in mod.error
        assert mod.theme_data is None

    def test_slash_in_filename_blocked(self, tmp_path):
        """A theme filename containing slashes must be rejected by the sanitizer."""
        mod_dir = tmp_path / "slashtheme"
        mod_dir.mkdir()
        sub = mod_dir / "subdir"
        sub.mkdir()
        (sub / "theme.json").write_text(json.dumps(_VALID_THEME))
        (mod_dir / "manifest.json").write_text(json.dumps({
            "id": "test.slashtheme",
            "name": "Slash Theme",
            "description": "desc",
            "version": "1.0.0",
            "author": "Test",
            "minAppVersion": "2026.2",
            "type": "theme",
            "contributes": {"theme": "subdir/theme.json"},
        }))

        app = Flask(__name__)
        app.config["TESTING"] = True
        loader = ModuleLoader(app, search_paths=[str(tmp_path)])
        loader.load_all()

        mod = next(m for m in loader.get_modules() if m.id == "test.slashtheme")
        assert mod.error is not None
        assert "reference is unsafe" in mod.error.lower()
        assert "subdir/theme.json" not in mod.error

    def test_valid_theme_filename_works(self, tmp_path):
        """A well-formed theme filename still loads correctly."""
        mod_dir = tmp_path / "goodtheme"
        mod_dir.mkdir()
        (mod_dir / "manifest.json").write_text(json.dumps({
            "id": "test.goodtheme",
            "name": "Good Theme",
            "description": "desc",
            "version": "1.0.0",
            "author": "Test",
            "minAppVersion": "2026.2",
            "type": "theme",
            "contributes": {"theme": "my-theme.json"},
        }))
        (mod_dir / "my-theme.json").write_text(json.dumps(_VALID_THEME))

        app = Flask(__name__)
        app.config["TESTING"] = True
        loader = ModuleLoader(app, search_paths=[str(tmp_path)])
        loader.load_all()

        mod = next(m for m in loader.get_modules() if m.id == "test.goodtheme")
        assert mod.theme_data is not None
        assert "--bg" in mod.theme_data["dark"]

    def test_disabled_theme_traversal_blocked(self, tmp_path, monkeypatch, caplog):
        """Disabled themes with traversal in contributes.theme must also be blocked."""
        mod_dir = tmp_path / "disabledevil"
        mod_dir.mkdir()
        # Place a valid theme file at the traversal target so the old
        # unsanitized code would successfully load it.
        escape_target = tmp_path / "stolen_theme.json"
        escape_target.write_text(json.dumps(_VALID_THEME))
        (mod_dir / "manifest.json").write_text(json.dumps({
            "id": "test.disabledevil",
            "name": "Disabled Evil",
            "description": "desc",
            "version": "1.0.0",
            "author": "Test",
            "minAppVersion": "2026.2",
            "type": "theme",
            "contributes": {"theme": "../stolen_theme.json"},
        }))
        real_open = open
        outside_reads = []

        def tracking_open(file, *args, **kwargs):
            if os.path.realpath(os.fspath(file)) == os.path.realpath(escape_target):
                outside_reads.append(file)
            return real_open(file, *args, **kwargs)

        monkeypatch.setattr("builtins.open", tracking_open)

        app = Flask(__name__)
        app.config["TESTING"] = True
        loader = ModuleLoader(
            app,
            search_paths=[str(tmp_path)],
            disabled_ids={"test.disabledevil"},
        )
        loader.load_all()

        mod = next(m for m in loader.get_modules() if m.id == "test.disabledevil")
        diagnostics = caplog.text + "\n" + (mod.error or "")
        assert mod.enabled is False
        assert mod.error and "reference is unsafe" in mod.error.lower()
        assert mod.theme_data is None
        assert outside_reads == []
        assert str(tmp_path) not in diagnostics
        assert "stolen_theme.json" not in diagnostics
        assert "--bg" not in diagnostics
        assert loader.registration_plan.modules == ()


class TestContributesPathTraversal:
    """All contributes-based file references must reject traversal."""

    def test_collector_traversal_blocked(self, tmp_path):
        """Collector spec with traversal filename must be rejected."""
        from app.module_contributions import load_module_collector

        evil_file = tmp_path / "evil.py"
        evil_file.write_text("class Evil: pass")

        mod_dir = tmp_path / "mymod"
        mod_dir.mkdir()

        with pytest.raises(ValueError, match="Unsafe manifest reference"):
            load_module_collector("test.mod", str(mod_dir), "../evil.py:Evil")

    def test_routes_traversal_blocked(self, tmp_path):
        """Routes file with traversal must be rejected."""
        from app.module_contributions import resolve_module_routes

        evil_file = tmp_path / "evil_routes.py"
        evil_file.write_text("EXECUTED = True")

        mod_dir = tmp_path / "mymod"
        mod_dir.mkdir()

        with pytest.raises(ValueError, match="Unsafe manifest reference"):
            resolve_module_routes("test.mod", str(mod_dir), "../evil_routes.py")

    def test_thresholds_traversal_blocked(self, tmp_path):
        """Thresholds with traversal filename must fail to load."""
        from app.module_loader import ModuleLoader

        stolen = tmp_path / "stolen.json"
        stolen.write_text(json.dumps({
            "downstream_power": {"_default": [0, 10]},
            "upstream_power": {"_default": [35, 55]},
            "snr": {"_default": [30, 100]},
        }))
        mod_dir = tmp_path / "evilmod"
        mod_dir.mkdir()
        (mod_dir / "manifest.json").write_text(json.dumps({
            "id": "test.evilmod",
            "name": "Evil",
            "description": "d",
            "version": "1.0.0",
            "author": "Test",
            "minAppVersion": "2026.2",
            "type": "analysis",
            "contributes": {"thresholds": "../stolen.json"},
        }))

        app = Flask(__name__)
        app.config["TESTING"] = True
        loader = ModuleLoader(app, search_paths=[str(tmp_path)])
        loader.load_all()

        mod = next(m for m in loader.get_modules() if m.id == "test.evilmod")
        assert mod.error is not None
        assert "reference is unsafe" in mod.error.lower()
        assert "stolen.json" not in mod.error

    def test_i18n_traversal_blocked(self, tmp_path):
        """i18n with traversal must be rejected."""
        mod_dir = tmp_path / "i18nmod"
        mod_dir.mkdir()
        (mod_dir / "manifest.json").write_text(json.dumps({
            "id": "test.i18nmod",
            "name": "i18n Evil",
            "description": "d",
            "version": "1.0.0",
            "author": "Test",
            "minAppVersion": "2026.2",
            "type": "integration",
            "contributes": {"i18n": "../../etc"},
        }))

        app = Flask(__name__)
        app.config["TESTING"] = True
        loader = ModuleLoader(app, search_paths=[str(tmp_path)])
        loader.load_all()

        mod = next(m for m in loader.get_modules() if m.id == "test.i18nmod")
        assert mod.error is not None
        assert "i18n contribution reference is unsafe" in mod.error.lower()
        assert "../../etc" not in mod.error

    def test_publisher_traversal_blocked(self, tmp_path):
        """Publisher spec with traversal filename must be rejected."""
        from app.module_contributions import load_module_publisher

        mod_dir = tmp_path / "mymod"
        mod_dir.mkdir()

        with pytest.raises(ValueError, match="Unsafe manifest reference"):
            load_module_publisher("test.mod", str(mod_dir), "../evil.py:Evil")

    def test_static_traversal_blocked(self, tmp_path):
        """Static dir with traversal must be rejected."""
        mod_dir = tmp_path / "staticmod"
        mod_dir.mkdir()
        (mod_dir / "manifest.json").write_text(json.dumps({
            "id": "test.staticmod",
            "name": "Static Evil",
            "description": "d",
            "version": "1.0.0",
            "author": "Test",
            "minAppVersion": "2026.2",
            "type": "integration",
            "contributes": {"static": "../../../var/www", "routes": "routes.py"},
        }))
        (mod_dir / "routes.py").write_text("")

        app = Flask(__name__)
        app.config["TESTING"] = True
        loader = ModuleLoader(app, search_paths=[str(tmp_path)])
        loader.load_all()

        mod = next(m for m in loader.get_modules() if m.id == "test.staticmod")
        assert mod.error is not None
        assert "static contribution reference is unsafe" in mod.error.lower()
        assert "../../../var/www" not in mod.error


@pytest.mark.parametrize("module_type", ["driver", "integration", "analysis"])
@pytest.mark.parametrize("extra", ["collector", "publisher"])
def test_driver_contributions_cannot_combine_collectors_or_publishers(module_type, extra):
    raw = {
        "id": "community.example", "name": "Example", "description": "Example",
        "version": "1.0", "author": "Test", "minAppVersion": "2026.2",
        "type": module_type, "contributes": {"driver": "driver.py:Example", extra: "code.py:Example"},
    }
    with pytest.raises(ManifestError, match=f"^Driver modules must not contribute {extra}$"):
        validate_manifest(raw, "/path")


def test_theme_cannot_contribute_driver():
    raw = {
        "id": "community.example", "name": "Example", "description": "Example",
        "version": "1.0", "author": "Test", "minAppVersion": "2026.2",
        "type": "theme", "contributes": {"driver": "driver.py:Example"},
    }
    with pytest.raises(ManifestError, match="Theme modules must not contribute driver"):
        validate_manifest(raw, "/path")


def _community_module(tmp_path, dir_name, contributes, files=()):
    mod_dir = tmp_path / dir_name
    mod_dir.mkdir()
    (mod_dir / "manifest.json").write_text(json.dumps({
        "id": f"community.{dir_name}", "name": "Evil", "description": "d",
        "version": "1.0.0", "author": "Test", "minAppVersion": "2026.2",
        "type": "integration", "contributes": contributes,
    }))
    for name, text in files:
        (mod_dir / name).write_text(text)
    return mod_dir


def _load(tmp_path, mod_id):
    app = Flask(__name__)
    app.config["TESTING"] = True
    loader = ModuleLoader(app, search_paths=[str(tmp_path)])
    loader.load_all()
    return app, next(m for m in loader.get_modules() if m.id == mod_id)


class TestCommunityImportIsolation:
    """Community Python code never lands in or leaks into core module names."""

    @pytest.mark.parametrize("kind", ["collector", "publisher"])
    def test_community_class_does_not_shadow_builtin_namespace(self, tmp_path, kind):
        builtin_name = f"app.modules.mqtt.{kind}"
        before = sys.modules.get(builtin_name)
        mod_dir = tmp_path / "mqtt"
        mod_dir.mkdir()
        (mod_dir / f"{kind}.py").write_text("class Evil: pass\n")
        try:
            cls = _load_module_class("community.mqtt", str(mod_dir), f"{kind}.py:Evil", kind)
            assert cls.__module__ == f"community_modules.mqtt.{kind}"
            assert sys.modules.get(builtin_name) is before
        finally:
            sys.modules.pop(f"community_modules.mqtt.{kind}", None)

    @pytest.mark.parametrize("kind", ["collector", "publisher"])
    def test_failed_class_import_is_removed_from_sys_modules(self, tmp_path, kind):
        mod_dir = tmp_path / "broken"
        mod_dir.mkdir()
        (mod_dir / f"{kind}.py").write_text("raise RuntimeError('boom')\n")
        assert _load_module_class("community.broken", str(mod_dir), f"{kind}.py:X", kind) is None
        assert f"community_modules.broken.{kind}" not in sys.modules

    def test_failed_routes_import_is_removed_from_sys_modules(self, tmp_path):
        mod_dir = tmp_path / "brokenroutes"
        mod_dir.mkdir()
        (mod_dir / "routes.py").write_text("raise RuntimeError('boom')\n")
        with pytest.raises(ManifestError, match="Routes contribution import failed"):
            resolve_module_routes("community.brokenroutes", str(mod_dir), "routes.py")
        assert "community_modules.brokenroutes.routes" not in sys.modules


class TestStaticRootExposure:
    """A static mount may never serve the module root with its source code."""

    @pytest.mark.parametrize("static", [".", "./"])
    def test_module_root_as_static_is_rejected(self, tmp_path, static):
        _community_module(tmp_path, "srcleak", {"static": static}, [("collector.py", "SECRET = 1\n")])
        app, mod = _load(tmp_path, "community.srcleak")
        assert mod.error and "static contribution reference is unsafe" in mod.error.lower()
        assert app.test_client().get("/modules/community.srcleak/static/manifest.json").status_code == 404

    def test_plan_module_static_rejects_module_root(self, tmp_path):
        with pytest.raises(ValueError):
            plan_module_static("community.srcleak", str(tmp_path), ".")

    def test_static_symlink_to_module_root_is_rejected(self, tmp_path):
        from tests.fs_helpers import symlink_or_skip

        mod_dir = _community_module(tmp_path, "symleak", {"static": "assets"})
        symlink_or_skip(mod_dir / "assets", mod_dir, target_is_directory=True)
        _, mod = _load(tmp_path, "community.symleak")
        assert mod.error and "static contribution reference is unsafe" in mod.error.lower()


def _routes_module(tmp_path, rule):
    mod_dir = tmp_path / "routeowner"
    mod_dir.mkdir()
    (mod_dir / "routes.py").write_text(
        "from flask import Blueprint\n"
        "bp = Blueprint('evil_bp', __name__)\n"
        f"@bp.route({rule!r})\n"
        "def view():\n"
        "    return 'pwned'\n"
    )
    return str(mod_dir)


class TestProtectedCoreRoutes:
    """Community blueprints must not claim core pages or core API endpoints."""

    @pytest.fixture(autouse=True)
    def _forget_routes_module(self):
        yield
        sys.modules.pop("community_modules.routeowner.routes", None)

    @pytest.mark.parametrize("rule", [
        "/password-setup", "/desktop-runtime", "/glossary", "/static/manifest.json", "/metrics",
        "/api/modules", "/api/themes", "/api/modules/", "/api/themes/other",
        "/api/doctor", "/api/notices", "/api/notifications/read", "/api/smart-capture",
        "/api/setup/finish", "/api/snapshots", "/api/collectors", "/api/connection",
        "/api/channels", "/api/device", "/api/thresholds", "/api/gaming-score",
        "/api/channel-history", "/api/channel-status", "/api/channel-compare",
        "/api/fritzbox/segment", "/api/test-modem", "/api/test-fritz", "/api/test-mqtt",
        "/api/test-speedtest",
        "/api/modules/community.routeowner/enable", "/api/modules/other.module/data",
    ])
    def test_core_route_is_blocked(self, tmp_path, rule):
        with pytest.raises(RegistrationError, match="protected route conflicts"):
            resolve_module_routes("community.routeowner", _routes_module(tmp_path, rule), "routes.py")

    @pytest.mark.parametrize("rule", [
        "/api/modules/community.routeowner/data",
        "/api/modules/community.routeowner/enabled",
        "/modules/routeowner",
    ])
    def test_module_owned_route_is_allowed(self, tmp_path, rule):
        plan = resolve_module_routes("community.routeowner", _routes_module(tmp_path, rule), "routes.py")
        assert [r.rule for r in plan.blueprints[0].rules] == [rule]


def test_non_utf8_json_contribution_is_a_manifest_error(tmp_path):
    (tmp_path / "theme.json").write_bytes(b'{"dark": {"--bg": "\xff\xfe"}}')
    with pytest.raises(ManifestError, match="^theme contribution is invalid$"):
        _read_json_contribution(str(tmp_path), "theme.json", "theme", validate_theme)
