"""Community modules decide whether the CSP allows inline scripts and enforces Trusted Types."""

import json
from pathlib import Path
from types import SimpleNamespace

import pytest
from flask import Flask

from app.module_inline_code import (
    module_has_inline_code, modules_with_inline_code, modules_needing_report_only, template_has_inline_code,
)
from app.web import add_security_headers


@pytest.mark.parametrize("markup", [
    "<script>start()</script>",
    '<script type="module">start()</script>',
    '<button onclick="start()">Go</button>',
    '<img src="x.png" onerror="this.remove()">',
    '<a href="javascript:start()">Go</a>',
    '<a href="java\tscript:start()">Go</a>',
    '<a href="java&#10;script:start()">Go</a>',
    '<form action="\x01 java\rscript:start()"></form>',
    '<script type="importmap">{"imports": {"app": "./app.js"}}</script>',
    '<script type="{{ script_type }}">start()</script>',
    "{{ '<script>start()</script>' | safe }}",
    '{# <script>start()</script> #}',  # counted although Jinja drops it: missing one would block it
])
def test_inline_javascript_is_found(markup):
    assert template_has_inline_code(f"<div>{{{{ t.title }}}}{markup}</div>")


@pytest.mark.parametrize("markup", [
    '<script src="{{ module_static_url(mod.id, \'main.js\') }}"></script>',
    '<script type="application/json" id="data">{"a": 1}</script>',
    '<button id="go" data-action="start" class="one">Go</button>',
    '<a href="https://example.test/javascript:">Docs</a>',
])
def test_external_scripts_and_data_are_fine(markup):
    assert not template_has_inline_code(f"<div>{markup}</div>")


TRUSTED_TYPES = "require-trusted-types-for 'script'; trusted-types docsight"


def _module(tmp_path, name, template, script=False, template_name="tab.html", script_name="main.js", **info):
    path = tmp_path / name / "templates" / template_name
    path.parent.mkdir(parents=True)
    path.write_text(template, encoding="utf-8")
    (tmp_path / name / "static" / "lib.js").mkdir(parents=True)  # a directory, not a script
    if script:
        (tmp_path / name / "static" / script_name).write_text("start()", encoding="utf-8")
    return SimpleNamespace(id=f"community.{name}", path=str(tmp_path / name), builtin=False, enabled=True,
                           error=None, **{"contributes": {}, **info})


def test_only_enabled_community_modules_with_inline_code_count(tmp_path):
    inline = _module(tmp_path, "old", "<button onclick='x()'>x</button>")
    clean = _module(tmp_path, "new", "<button id='x'>x</button>")
    disabled = _module(tmp_path, "off", "<script>x()</script>")
    disabled.enabled = False
    broken = _module(tmp_path, "broken", "<script>x()</script>")
    broken.error = "failed to load"
    builtin = _module(tmp_path, "core", "<script>x()</script>")
    builtin.builtin = True

    assert module_has_inline_code(inline.path)
    assert modules_with_inline_code([inline, clean, disabled, broken, builtin]) == ("community.old",)


def test_modules_running_undeclared_javascript_keep_trusted_types_report_only(tmp_path):
    script = _module(tmp_path, "script", "<p>x</p>", script=True, trusted_types=False)
    inline = _module(tmp_path, "inline", "<button onclick='x()'>x</button>", trusted_types=False)
    declared = _module(tmp_path, "declared", "<script>x()</script>", script=True, trusted_types=True)
    markup = _module(tmp_path, "markup", "<p>x</p>", trusted_types=False)
    entry = _module(tmp_path, "entry", "<p>x</p>", script=True, script_name="app.mjs", trusted_types=False)
    jinja = _module(tmp_path, "jinja", "<a onclick='x()'>x</a>", template_name="tab.jinja", trusted_types=False)
    route = _module(tmp_path, "route", '<script src="/community/route/app"></script>', trusted_types=False)
    text = _module(tmp_path, "text", "<a onclick='x()'>x</a>", template_name="partials/row.txt", trusted_types=False)
    routes = _module(tmp_path, "routes", "<p>x</p>", trusted_types=False, contributes={"routes": "routes.py"})

    found = modules_needing_report_only([script, inline, declared, markup, entry, jinja, route, text, routes])
    assert found == ("community.script", "community.inline", "community.entry", "community.jinja",
                     "community.route", "community.text", "community.routes")


def test_the_scan_finds_a_page_named_only_html_and_skips_entries_it_cannot_read(tmp_path, monkeypatch):
    module = _module(tmp_path, "page", "<p>x</p>")
    (tmp_path / "page" / "views").mkdir()
    (tmp_path / "page" / "views" / ".html").write_text("<a onclick='x()'>x</a>", encoding="utf-8")
    assert module_has_inline_code(module.path)

    def unreadable(path):
        raise PermissionError(path)
    monkeypatch.setattr(Path, "is_file", unreadable)
    assert not module_has_inline_code(module.path)


def _headers(inline_modules, report_only=()):
    app = Flask(__name__)
    app.extensions["docsight_inline_script_modules"] = inline_modules
    app.extensions["docsight_trusted_types_report_only_modules"] = report_only
    with app.test_request_context("/"):
        return add_security_headers(app.response_class("ok")).headers


def test_scripts_are_strict_unless_a_module_needs_inline_code():
    strict = _headers(())
    assert "script-src 'self';" in strict["Content-Security-Policy"]
    assert "'unsafe-inline'" not in strict["Content-Security-Policy"].split("style-src")[0]
    bridged = _headers(("community.old",))
    assert "script-src 'self' 'unsafe-inline';" in bridged["Content-Security-Policy"]


def test_trusted_types_are_enforced_unless_a_module_has_not_declared_them():
    enforced = _headers(())
    assert enforced["Content-Security-Policy"].endswith(f"; {TRUSTED_TYPES}")
    assert "Content-Security-Policy-Report-Only" not in enforced
    relaxed = _headers((), ("community.old",))
    assert TRUSTED_TYPES not in relaxed["Content-Security-Policy"]
    assert relaxed["Content-Security-Policy-Report-Only"] == TRUSTED_TYPES


def _manifest(path, module_id, **fields):
    manifest = {"id": module_id, "name": "Legacy", "description": "Legacy tab", "version": "1.0.0", "author": "Test",
                "minAppVersion": "2026.2", "type": "integration", "contributes": {}, **fields}
    (path / "manifest.json").write_text(json.dumps(manifest), encoding="utf-8")


def test_doctor_names_enabled_modules_that_relax_the_csp(tmp_path, monkeypatch):
    from app.doctor import build_report

    modules = tmp_path / "modules"
    for name, template, script, declared in (
        ("old", "<script>x()</script>", False, False), ("new", "<p>x</p>", False, None),
        ("off", "<script>x()</script>", False, False), ("script", "<p>x</p>", True, None),
        ("declared", "<p>x</p>", True, True), ("invalid", "<script>x()</script>", True, "true"),
    ):
        _module(modules, name, template, script=script)
        _manifest(modules / name, f"community.{name}", **({} if declared is None else {"trustedTypes": declared}))
    for name, module_id in (("old.bak", "community.old"), ("bqm", "docsight.bqm")):  # ids the loader already has
        _module(modules, name, "<p>x</p>", script=True)
        _manifest(modules / name, module_id)
    data_dir = tmp_path / "data"
    data_dir.mkdir()
    (data_dir / "config.json").write_text(json.dumps({"disabled_modules": "community.off"}), encoding="utf-8")
    monkeypatch.setenv("MODULES_DIR", str(modules))

    def checks():
        return {c["id"]: c for c in build_report(data_dir=str(data_dir))["checks"] if c["id"].startswith("modules.")}

    found = checks()
    assert found["modules.inline_scripts"]["status"] == found["modules.trusted_types"]["status"] == "warn"
    assert found["modules.inline_scripts"]["details"]["modules"] == ["community.old"]
    assert found["modules.trusted_types"]["details"]["modules"] == ["community.old", "community.script"]

    (modules / "old" / "templates" / "tab.html").write_text("<p>x</p>", encoding="utf-8")
    _manifest(modules / "script", "community.script", trustedTypes=True)
    found = checks()
    assert found["modules.inline_scripts"]["status"] == found["modules.trusted_types"]["status"] == "pass"


OLD_TAB = '<div id="old-tab"><button onclick="refresh()">Refresh</button></div>'
NEW_TAB = '<div id="new-tab"><button id="refresh">Refresh</button></div>'


@pytest.mark.parametrize(("tab", "script", "declared", "strict", "enforced"), [
    (OLD_TAB, False, False, False, False),
    (OLD_TAB, False, True, False, True),
    (NEW_TAB, False, False, True, True),
    (NEW_TAB, True, None, True, False),
    (NEW_TAB, True, True, True, True),
])
def test_the_app_relaxes_the_csp_only_for_a_module_that_needs_it(tmp_path, tab, script, declared, strict, enforced):
    from app.app_factory import create_app, default_module_loader_factory
    from app.config import ConfigManager

    _module(tmp_path / "modules", "legacy", tab, script=script)
    _manifest(tmp_path / "modules" / "legacy", "community.legacy", contributes={"tab": "templates/tab.html"},
              menu={"label_key": "community.legacy.title", "icon": "puzzle", "order": 90},
              **({} if declared is None else {"trustedTypes": declared}))
    manager = ConfigManager(str(tmp_path / "data"))
    app = create_app(
        config_manager=manager, storage=None, environ={}, testing=True,
        module_loader_factory=default_module_loader_factory(manager, search_paths=[str(tmp_path / "modules")]),
    )

    assert app.extensions["docsight_inline_script_modules"] == (() if strict else ("community.legacy",))
    headers = app.test_client().get("/health").headers
    assert ("script-src 'self';" in headers["Content-Security-Policy"]) is strict
    assert (TRUSTED_TYPES in headers["Content-Security-Policy"]) is enforced
    assert headers.get("Content-Security-Policy-Report-Only") == (None if enforced else TRUSTED_TYPES)
