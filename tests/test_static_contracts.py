"""Durable static asset and catalog contract tests."""

from __future__ import annotations

import json
import re
import subprocess
from collections import Counter
from pathlib import Path
from typing import Any
from urllib.parse import urljoin, urlsplit

from bs4 import BeautifulSoup

from app.i18n import LANGUAGES

ROOT = Path(__file__).resolve().parents[1]
APP = ROOT / "app"
STATIC = APP / "static"
TEMPLATES = APP / "templates"
MODULES = APP / "modules"
APP_I18N_DIR = APP / "i18n"
LUCIDE_JS = STATIC / "vendor" / "lucide.min.js"
DYNAMIC_LUCIDE_ICONS = {
    "ban",  # evidence checklist status
    "book-open",  # built-in journal module menu icon
    "circle-alert",  # evidence checklist status
    "circle-check",  # evidence checklist status
    "circle-dot",  # evidence checklist status
    "circle-off",  # evidence checklist status
    "circle-question-mark",  # evidence checklist status fallback
    "clock-3",  # evidence checklist status
    "corner-left-up",  # settings backup directory browser parent row
    "folder",  # settings backup directory browser row
    "gamepad-2",  # built-in feature card
    "gauge",  # built-in feature card
    "octagon-alert",  # dynamically rendered critical event severity
    "puzzle",  # community module fallback icon
    "shield-alert",  # dynamically rendered critical maintainer notice
}

EUROPEAN_LANGUAGE_PACK = {
    "bg", "cs", "da", "de", "el", "en", "es", "et", "fi", "fr",
    "ga", "hr", "hu", "it", "lt", "lv", "nb", "nl", "pl", "pt",
    "ro", "sk", "sl", "sv",
}

I18N_PLACEHOLDER_RE = re.compile(
    r"(</?[A-Za-z][^>]*>|&[a-zA-Z0-9#]+;|\{\{[^}]+\}\}|\{[^}]+\}|%\([^)]+\)[sd]|%[sd])"
)
# Built-in modules that ship the whole European language pack; the others ship English only.
LOCALIZED_MODULES = {
    "backup", "bnetz", "bqm", "comparison", "connection_monitor", "de_tkg_compensation", "evidence",
    "journal", "modulation", "mqtt", "reports", "smokeping", "speedtest", "weather",
}
# Catalog keys that hold a list or object of texts; every other key holds text.
I18N_CONTAINER_KEYS = {"_meta", "isp_options", "month_names", "issue_labels"}
I18N_PROTECTED_LITERALS = {"Apprise", "DOCSight", "DOCSIS", "DSL", "SC-QAM", "dBmV", "Smokeping"}
I18N_EMPTY_TAG_RE = re.compile(r"<([A-Za-z][^>]*)>\s*</\1>")
I18N_LEADING_SENTINEL_RE = re.compile(r"^\s*@")

STATIC_URL_RE = re.compile(r"(?:href|src)=['\"](/(?:static|modules)/[^'\"?#]+)(?:\?[^'\"]*)?['\"]")
QUOTED_ASSET_RE = re.compile(r"['\"](/(?:static|modules)/[^'\"?#]+)(?:\?[^'\"]*)?['\"]")
STATIC_JS_CSS_TAG_RE = re.compile(
    r"<(?:script|link)\b[^>]+(?:src|href)=['\"](/(?:static|modules)/[^'\"]+\.(?:js|css)(?:\?[^'\"]*)?)['\"]",
    re.IGNORECASE,
)
STATIC_URL_FOR_JS_CSS_TAG_RE = re.compile(
    r"<(?:script|link)\b[^>]+(?:src|href)=(['\"])(\{\{.*?\}\}(?:\?[^'\"]*)?)\1",
    re.IGNORECASE,
)
STATIC_URL_FOR_RE = re.compile(
    r"url_for\(\s*['\"]static['\"]\s*,\s*filename\s*=\s*['\"]([^'\"]+)['\"]([^)]*)\)"
)
MODULE_STATIC_LITERAL_RE = re.compile(
    r"module_static_url\(\s*['\"]([^'\"]+)['\"]\s*,\s*['\"]([^'\"]+)['\"]([^)]*)\)"
)
MODULE_STATIC_DYNAMIC_RE = re.compile(
    r"module_static_url\(\s*mod\.id\s*,\s*['\"]([^'\"]+)['\"]([^)]*)\)"
)
ROOT_RELATIVE_ATTRIBUTE_RE = re.compile(
    r"<[^>]*\b(?:href|src|action)\s*=\s*['\"]/"
)
MISMATCHED_HEADING_RE = re.compile(r"<(span|h2)\b[^>]*>[^\n]*</(?!\1>)(span|h2)>")


def read_json(path: Path) -> Any:
    return json.loads(path.read_text(encoding="utf-8-sig"))


def module_id_to_dir() -> dict[str, Path]:
    result: dict[str, Path] = {}
    for manifest_path in MODULES.glob("*/manifest.json"):
        manifest = read_json(manifest_path)
        result[manifest["id"]] = manifest_path.parent
    return result


def local_asset_path(url: str, module_dirs: dict[str, Path] | None = None) -> Path | None:
    if "{" in url or "}" in url:
        return None
    if url.startswith("/static/"):
        return STATIC / url.removeprefix("/static/")
    if url.startswith("/modules/"):
        module_dirs = module_dirs or module_id_to_dir()
        match = re.match(r"^/modules/([^/]+)/static/(.+)$", url)
        if not match:
            return None
        module_id, rel_path = match.groups()
        module_dir = module_dirs.get(module_id)
        if module_dir is None:
            return ROOT / "__missing_module__" / module_id / rel_path
        return module_dir / "static" / rel_path
    return None


def collect_template_asset_urls(text: str) -> set[str]:
    """Return statically resolvable literal and Jinja-generated asset URLs."""
    urls = {match.group(1) for match in STATIC_URL_RE.finditer(text)}
    urls.update(f"/static/{match.group(1)}" for match in STATIC_URL_FOR_RE.finditer(text))
    urls.update(
        f"/modules/{match.group(1)}/static/{match.group(2)}"
        for match in MODULE_STATIC_LITERAL_RE.finditer(text)
    )
    return urls


def executable_inline_scripts(text: str):
    """Return executable inline scripts using an HTML parser, not filtering regexes."""
    soup = BeautifulSoup(text, "html.parser")
    return [
        script
        for script in soup.find_all("script")
        if not script.get("src")
        and str(script.get("type", "")).strip().lower() != "application/json"
    ]


def generated_js_css_reference_is_versioned(value: str) -> bool:
    return (
        "?v={{ version|urlencode }}" in value
        or re.search(r"\bv\s*=\s*version\b", value) is not None
    )


def collect_required_lucide_icons() -> set[str]:
    icons = set(DYNAMIC_LUCIDE_ICONS)
    for path in APP.rglob("*"):
        if path.is_dir() or path == LUCIDE_JS or path.suffix not in {".html", ".js"}:
            continue
        text = path.read_text(encoding="utf-8")
        icons.update(
            match.group(1)
            for match in re.finditer(r"data-lucide=[\"']([^\"']+)[\"']", text)
            if "{{" not in match.group(1) and "{%" not in match.group(1) and "+" not in match.group(1)
        )
        icons.update(
            match.group(1)
            for match in re.finditer(r"setAttribute\(['\"]data-lucide['\"],\s*['\"]([^'\"]+)['\"]\)", text)
        )
    for manifest_path in MODULES.glob("*/manifest.json"):
        manifest = read_json(manifest_path)
        icon = manifest.get("menu", {}).get("icon")
        if isinstance(icon, str):
            icons.add(icon)
    return icons


def test_lucide_bundle_is_app_subset_and_covers_rendered_icons() -> None:
    js = LUCIDE_JS.read_text(encoding="utf-8")
    required_icons = collect_required_lucide_icons()

    assert LUCIDE_JS.stat().st_size < 60_000
    assert "DOCSight ships a generated subset" in js
    assert "AArrowDown" not in js  # full Lucide runtime marker
    assert "createIcons" in js
    missing = sorted(icon for icon in required_icons if f'"{icon}"' not in js)
    assert missing == []


def test_pwa_manifest_metadata_and_declared_assets_are_valid() -> None:
    manifest = read_json(STATIC / "manifest.json")
    manifest_url = "https://docsight.test/static/manifest.json"

    assert manifest["name"].startswith("DOCSight")
    assert manifest["short_name"] == "DOCSight"
    assert manifest["display"] == "standalone"
    assert "id" not in manifest
    assert urljoin(manifest_url, manifest["start_url"]) == (
        "https://docsight.test/?source=pwa"
    )
    assert urljoin(manifest_url, manifest["scope"]) == "https://docsight.test/"
    assert {item["form_factor"] for item in manifest["screenshots"]} == {"narrow", "wide"}

    declared_assets = [urljoin(manifest_url, icon["src"]) for icon in manifest["icons"]]
    declared_assets += [
        urljoin(manifest_url, shot["src"]) for shot in manifest["screenshots"]
    ]
    for shortcut in manifest["shortcuts"]:
        assert urljoin(manifest_url, shortcut["url"]).startswith(
            "https://docsight.test/?source=pwa#"
        )
        declared_assets.extend(
            urljoin(manifest_url, icon["src"]) for icon in shortcut["icons"]
        )

    missing = []
    for url in declared_assets:
        path = local_asset_path(urlsplit(url).path)
        if path is None or not path.is_file():
            missing.append(url)
    assert missing == []


def test_templates_reference_existing_static_assets() -> None:
    template_paths = sorted(TEMPLATES.rglob("*.html")) + sorted(MODULES.glob("*/templates/*.html"))
    module_dirs = module_id_to_dir()

    missing = []
    for source in template_paths:
        urls = collect_template_asset_urls(source.read_text(encoding="utf-8"))
        for url in sorted(urls):
            path = local_asset_path(url, module_dirs)
            if path is not None and not path.is_file():
                missing.append(f"{source.relative_to(ROOT)} -> {url}")

    assert missing == []


# An inline handler or style attribute directly followed by its quote only occurs in HTML built as a string.
BUILT_HTML_INLINE = re.compile(r"""\b(on[a-z]+|style)=\\?["']""")
INLINE_ATTRIBUTE_SETTER = re.compile(r"""setAttribute\(\s*["'](on[a-z]+|style)["']""")


def test_scripts_build_html_without_inline_handlers_or_styles() -> None:
    """Built HTML names handlers in data-action attributes and styles in classes;
    runtime values reach CSS through custom properties set with setProperty."""
    tracked = subprocess.run(["git", "ls-files", "app"], cwd=ROOT, capture_output=True, text=True, check=True).stdout
    scripts = [path for path in tracked.split() if path.endswith(".js") and "/vendor/" not in path]
    offenders = [
        f"{path}:{number}: {line.strip()[:120]}"
        for path in scripts
        for number, line in enumerate((ROOT / path).read_text(encoding="utf-8").splitlines(), 1)
        if BUILT_HTML_INLINE.search(line) or INLINE_ATTRIBUTE_SETTER.search(line)
    ]
    assert offenders == []


def test_built_html_inline_scanner_matches_handler_and_style_attributes() -> None:
    for line in ("'<button onclick=\"go()\">'", "' style=\"color:red\"'", "'<td style=\\'x\\'>'", "el.setAttribute('style', 'x')"):
        assert BUILT_HTML_INLINE.search(line) or INLINE_ATTRIBUTE_SETTER.search(line), line
    for line in ("img.onload = function() {}", "el.style.setProperty('--c', c)", "data-action=\"go\""):
        assert not (BUILT_HTML_INLINE.search(line) or INLINE_ATTRIBUTE_SETTER.search(line)), line


def test_inline_script_scanner_handles_malformed_end_tag_variants() -> None:
    source = '<script type="text/javascript">alert(1)</script\t\n bogus>'

    scripts = executable_inline_scripts(source)

    assert len(scripts) == 1
    assert "alert(1)" in scripts[0].get_text()


def test_templates_have_no_executable_inline_script_bodies_and_new_assets_exist() -> None:
    """Bootstrap data may be inline JSON, but browser behavior must live in assets."""
    template_paths = sorted(TEMPLATES.rglob("*.html")) + sorted(MODULES.glob("*/templates/*.html"))
    offenders = []
    for path in template_paths:
        text = path.read_text(encoding="utf-8")
        for script in executable_inline_scripts(text):
            offenders.append(f"{path.relative_to(ROOT)}:{script.sourceline or '?'}")

    required_assets = {
        TEMPLATES / "index.html": [
            STATIC / "js" / "browser-contracts.js",
            STATIC / "js" / "dashboard.js",
            STATIC / "js" / "dashboard-routing.js",
            STATIC / "js" / "service-worker-registration.js",
        ],
        TEMPLATES / "setup.html": [
            STATIC / "js" / "browser-contracts.js",
            STATIC / "js" / "setup.js",
        ],
        TEMPLATES / "settings.html": [
            STATIC / "js" / "browser-contracts.js",
            STATIC / "js" / "settings-bootstrap.js",
        ],
        MODULES / "connection_monitor" / "templates" / "connection_monitor_settings.html": [
            MODULES / "connection_monitor" / "static" / "js" / "connection-monitor-settings.js",
        ],
    }
    missing_or_unreferenced = []
    for template, assets in required_assets.items():
        source = template.read_text(encoding="utf-8")
        for asset in assets:
            if not asset.is_file() or asset.name not in source:
                missing_or_unreferenced.append(
                    f"{template.relative_to(ROOT)} -> {asset.relative_to(ROOT)}"
                )

    assert offenders == []
    assert missing_or_unreferenced == []


def test_template_static_js_and_css_urls_are_versioned() -> None:
    """Cache-first static JS/CSS references must change when the app version changes."""
    offenders = []
    template_paths = sorted(TEMPLATES.rglob("*.html")) + sorted(MODULES.glob("*/templates/*.html"))

    for path in template_paths:
        text = path.read_text(encoding="utf-8")
        for match in STATIC_JS_CSS_TAG_RE.finditer(text):
            url = match.group(1)
            if "?v={{ version|urlencode }}" not in url:
                offenders.append(f"{path.relative_to(ROOT)} -> {url}")
        for match in STATIC_URL_FOR_JS_CSS_TAG_RE.finditer(text):
            value = match.group(2)
            if re.search(r"\.(?:js|css)(?:['\"]|\))", value) and not generated_js_css_reference_is_versioned(value):
                offenders.append(f"{path.relative_to(ROOT)} -> {value}")

    assert offenders == []


def test_template_asset_extraction_supports_url_helpers() -> None:
    text = """
    <link href="{{ url_for('static', filename='css/main.css', v=version) }}">
    <script src="{{ module_static_url('docsight.bqm', 'js/bqm-chart.js', v=version) }}"></script>
    """

    assert collect_template_asset_urls(text) == {
        "/static/css/main.css",
        "/modules/docsight.bqm/static/js/bqm-chart.js",
    }
    missing = collect_template_asset_urls(
        "{{ module_static_url('docsight.bqm', 'js/missing.js', v=version) }}"
    )
    assert missing == {"/modules/docsight.bqm/static/js/missing.js"}
    assert not local_asset_path(missing.pop()).is_file()
    assert not generated_js_css_reference_is_versioned(
        "{{ url_for('static', filename='css/main.css') }}"
    )


def test_dynamic_module_asset_helpers_are_gated_by_the_matching_module_flag() -> None:
    template_paths = sorted(TEMPLATES.rglob("*.html")) + sorted(MODULES.glob("*/templates/*.html"))
    bindings = set()
    for path in template_paths:
        text = path.read_text(encoding="utf-8")
        for match in MODULE_STATIC_DYNAMIC_RE.finditer(text):
            loop_start = text.rfind("{% for", 0, match.start())
            loop_header_end = text.find("%}", loop_start)
            loop_end = text.find("{% endfor %}", match.end())
            assert loop_start >= 0 and loop_header_end < match.start() < loop_end
            loop_header = text[loop_start:loop_header_end + 2]
            flag = re.search(r"\bmod\.(has_css|has_js)\b", loop_header)
            assert flag is not None, f"{path.relative_to(ROOT)} -> {match.group(0)}"
            bindings.add((flag.group(1), match.group(1)))

    assert bindings == {("has_css", "style.css"), ("has_js", "main.js")}


def test_templates_do_not_emit_root_relative_application_attributes() -> None:
    offenders = []
    template_paths = sorted(TEMPLATES.rglob("*.html")) + sorted(MODULES.glob("*/templates/*.html"))
    for path in template_paths:
        for lineno, line in enumerate(path.read_text(encoding="utf-8").splitlines(), 1):
            if ROOT_RELATIVE_ATTRIBUTE_RE.search(line):
                offenders.append(f"{path.relative_to(ROOT)}:{lineno}")

    assert offenders == []


def test_server_redirects_do_not_use_literal_root_relative_targets() -> None:
    offenders = []
    for path in [APP / "web.py", MODULES / "backup" / "routes.py"]:
        for lineno, line in enumerate(path.read_text(encoding="utf-8").splitlines(), 1):
            if re.search(r"redirect\(\s*f?['\"]/", line):
                offenders.append(f"{path.relative_to(ROOT)}:{lineno}")

    assert offenders == []


def test_setup_navigation_targets_are_server_generated() -> None:
    setup = (TEMPLATES / "setup.html").read_text(encoding="utf-8")

    assert not re.search(r"window\.location\.(?:href\s*=|assign\()\s*['\"]/", setup)
    assert "url_for('index')" in setup
    assert "url_for('login')" in setup


def test_font_sources_are_relative_to_the_stylesheet() -> None:
    fonts_css = (STATIC / "css" / "fonts.css").read_text(encoding="utf-8")
    sources = re.findall(r"src:\s*url\(([^)]+)\)", fonts_css)

    assert len(sources) == 8
    assert all(source.startswith("../fonts/") for source in sources)
    for source in sources:
        assert (STATIC / "css" / source).resolve().is_file(), source


def test_service_worker_precache_references_existing_public_assets() -> None:
    sw_js = (STATIC / "sw.js").read_text(encoding="utf-8")
    module_dirs = module_id_to_dir()

    assert re.search(r"var CACHE_VERSION = 'v\d+';", sw_js)
    for required in [
        "/static/manifest.json",
        "/static/logo.svg",
        "/static/icon.png",
    ]:
        assert required in sw_js

    missing = []
    for url in sorted(set(QUOTED_ASSET_RE.findall(sw_js))):
        path = local_asset_path(url, module_dirs)
        if path is not None and not path.is_file():
            missing.append(url)

    assert missing == []


def test_builtin_module_manifests_reference_existing_declared_files() -> None:
    path_contributions = {"routes", "settings", "card", "tab", "static", "i18n", "thresholds"}
    missing = []
    for manifest_path in sorted(MODULES.glob("*/manifest.json")):
        module_dir = manifest_path.parent
        manifest = read_json(manifest_path)
        assert manifest["id"].startswith("docsight.")
        assert manifest["type"] in {"analysis", "integration", "theme"}
        for key, value in manifest.get("contributes", {}).items():
            if key in {"collector", "publisher"}:
                value = value.split(":", 1)[0]
            elif key not in path_contributions:
                continue
            target = module_dir / value.rstrip("/")
            if not target.exists():
                missing.append(f"{manifest_path.relative_to(ROOT)} {key}={value}")

    assert missing == []


def test_static_templates_keep_basic_heading_markup_well_formed() -> None:
    offenders = []
    for path in sorted(TEMPLATES.rglob("*.html")) + sorted(MODULES.glob("*/templates/*.html")):
        text = path.read_text(encoding="utf-8")
        offenders.extend(f"{path.relative_to(ROOT)}: {match.group(0)}" for match in MISMATCHED_HEADING_RE.finditer(text))

    assert offenders == []


def test_shared_modals_use_native_dialog_contract() -> None:
    index = (TEMPLATES / "index.html").read_text(encoding="utf-8")
    for name in ("journal", "bqm", "speedtest"):
        index += (MODULES / name / "templates" / f"{name}_dialogs.html").read_text(encoding="utf-8")
    backup_settings = (
        MODULES / "backup" / "templates" / "backup_settings.html"
    ).read_text(encoding="utf-8")
    modal_script = (STATIC / "js" / "modals.js").read_text(encoding="utf-8")

    for modal_id in (
        "bqm-import-modal",
        "entry-modal",
        "incident-container-modal",
        "import-modal",
        "speedtest-setup-modal",
        "bqm-setup-modal",
        "smokeping-setup-modal",
        "report-modal",
        "chart-zoom-overlay",
        "export-modal",
    ):
        assert re.search(rf"<dialog\b[^>]*\bid=\"{modal_id}\"", index)
    assert re.search(r'<dialog\b[^>]*\bid="browse-modal"', backup_settings)

    assert ".showModal()" in modal_script
    assert ".close()" in modal_script


def test_modal_consumers_have_no_absent_api_fallbacks() -> None:
    consumers = [
        MODULES / "bqm" / "static" / "main.js",
        MODULES / "journal" / "static" / "main.js",
        STATIC / "js" / "utils.js",
        STATIC / "js" / "demo-banner.js",
        MODULES / "smokeping" / "static" / "main.js",
    ]
    combined = "\n".join(path.read_text(encoding="utf-8") for path in consumers)

    assert "if (window.DOCSightModal)" not in combined
    assert "typeof window.docsightConfirm" not in combined
    assert "window.confirm(" not in combined






def test_smart_capture_wires_the_speedtest_adapter_in_the_polling_loop() -> None:
    # The wiring sits inside _run_collectors(), which cannot run on its own in a test.
    main = (ROOT / "app" / "main.py").read_text(encoding="utf-8")
    assert "register_speedtest_adapter(stt_adapter)" in main


def test_builtin_threshold_profiles_remain_analysis_modules() -> None:
    from app.module_registry import discover_builtin_threshold_modules

    profiles = discover_builtin_threshold_modules()
    assert profiles
    assert all(profile.type == "analysis" for profile in profiles)
    assert all("thresholds" in profile.contributes and "driver" not in profile.contributes
               for profile in profiles)


def test_core_i18n_template_is_generated_on_demand_not_tracked() -> None:
    """The translator template is generated locally from en.json when needed."""
    template_path = APP_I18N_DIR / "template.json"
    gitignore = (ROOT / ".gitignore").read_text(encoding="utf-8")
    contributing = (ROOT / "CONTRIBUTING.md").read_text(encoding="utf-8")
    loader = (APP_I18N_DIR / "__init__.py").read_text(encoding="utf-8")

    assert "app/i18n/template.json" in gitignore
    assert "python scripts/i18n_check.py --generate" in contributing
    assert "Copy the generated file to `app/i18n/<lang>.json`" in contributing
    assert '_fname == "template.json"' in loader

    if (ROOT / ".git").exists():
        tracked = subprocess.run(
            ["git", "ls-files", "--", str(template_path.relative_to(ROOT))],
            cwd=ROOT,
            check=True,
            text=True,
            capture_output=True,
        ).stdout.strip()
        assert tracked == ""


def test_builtin_module_i18n_catalogs_keep_only_runtime_sources() -> None:
    """Built-in module catalogs are intentional and limited to runtime sources."""
    offenders = []
    for i18n_dir in sorted(MODULES.glob("*/i18n")):
        if not (i18n_dir / "en.json").exists():
            continue
        module_name = i18n_dir.parent.name
        generated = sorted(path.name for path in i18n_dir.glob("*.json") if path.name != "en.json")
        if module_name in LOCALIZED_MODULES:
            generated = [name for name in generated if name == "template.json"]
        if generated:
            offenders.append(f"{i18n_dir.relative_to(ROOT)}: {', '.join(generated)}")

    assert offenders == []


JS_TRANSLATION_LOOKUP_RE = re.compile(r"\bT\.([A-Za-z_]\w*)|\bT\[\s*['\"]([^'\"]+)['\"]\s*[\]+]")
TEMPLATE_TRANSLATION_LOOKUP_RE = re.compile(
    r"\bt\.get\(\s*['\"]([^'\"]+)['\"]|\bt\[\s*['\"]([^'\"]+)['\"]\s*[\]~]|\bt\.(?!get\b)([a-z_]\w*)"
)
PY_TRANSLATION_LOOKUP_RE = re.compile(r"\b(?:t|get_translations\((?:[^()]|\([^()]*\))*\))\[\s*['\"]([^'\"]+)['\"]")


# Keys built at runtime: the prefix the code concatenates, and the values it appends.
# A key counts as read when its name (or, for module keys, `<module id>.<key>`) is
# such a prefix plus a matching tail, and the prefix still appears in app code.
I18N_RUNTIME_KEY_FAMILIES = {
    "event_type_": r"\w+",  # static/js/events.js, correlation-legend.js: stored event types
    "health_": r"[a-z]+",  # snapshot-panel.js, channels.js: health states, also older ones
    "issue_": r"\w+",  # snapshot-panel.js: stored issue codes, also older ones
    "gaming_comp_": r"\w+",  # templates/index.html
    "gaming_grade_": r"\w+",  # templates/index.html
    "notice_severity_": r"\w+",  # templates/settings/about.html
    "signal_family_metric_": r"\w+",  # templates/index.html: driver dimension
    "seg_events_confidence_": r"\w+",  # static/js/segment-utilization.js
    "icon_": r"\w+",  # journal: entry icons and their keywords
    "comparison_verdict_": r"\w+",  # reports/report.py
    "bnetz_verdict_": r"(?:ok|deviation|unknown)",  # templates/index.html, static/js/integrations.js, journal-timeline.js
    "docsight.evidence.action.": r"[\w-]+",  # evidence/static/main.js
    "docsight.evidence.item.": r"[\w.]+",  # evidence/checklist.py
    "docsight.evidence.source.": r"\w+",  # evidence/static/main.js
    "docsight.evidence.status.": r"\w+",  # evidence/static/main.js
    "docsight.modulation.capacity_family_": r"\w+",  # modulation/static/main.js
    "docsight.modulation.capacity_status_": r"\w+",  # modulation/static/main.js
    "docsight.connection_monitor.traceroute.trigger_": r"\w+",  # connection-monitor-detail.js
}
# Translation helpers per file: the functions that take a literal key, and the prefix they prepend.
I18N_HELPERS = {
    "static/js/snapshot-panel.js": ("text", ""),
    "static/js/segment-utilization.js": ("_fcT|_fcMakeStat", "seg_"),
    "static/js/events.js": ("_eventFmt", ""),
    "modules/smokeping/static/main.js": ("_smokepingText", ""),
    "modules/journal/static/js/journal-cases.js": ("_caseText", ""),
    "modules/evidence/static/main.js": ("_evidenceT", ""),
    "modules/de_tkg_compensation/static/main.js": ("t", "docsight.de_tkg_compensation."),
    "modules/connection_monitor/static/js/connection-monitor-detail.js": ("cmT", "docsight.connection_monitor.traceroute."),
    "modules/bqm/static/main.js": ("count", ""),
}


def catalog_keys():
    """Yield (catalog, key, name) for core and module source keys; a module key's name is `<module id>.<key>`."""
    for catalog in [APP_I18N_DIR / "en.json", *sorted(MODULES.glob("*/i18n/en.json"))]:
        module_id = None if catalog.parents[1] == APP else read_json(catalog.parents[1] / "manifest.json")["id"]
        for key in read_json(catalog):
            yield catalog, key, f"{module_id}.{key}" if module_id else key


def test_translation_lookups_resolve_to_catalog_keys() -> None:
    """Templates, scripts, their translation helpers and routes only look up keys that a catalog defines."""
    known = {name for _, key, full in catalog_keys() for name in (key, full)}

    def resolves(key: str) -> bool:
        if key.endswith(("_", ".")):  # dynamic suffix, e.g. 'notice_severity_' ~ severity
            return any(candidate.startswith(key) for candidate in known)
        return key in known

    sources = [*MODULES.rglob("*.js"), *MODULES.rglob("*.html"), *(STATIC / "js").rglob("*.js"), *TEMPLATES.rglob("*.html"),
               *(path for path in APP.rglob("*.py") if "get_translations(" in path.read_text(encoding="utf-8"))]
    patterns = {".js": JS_TRANSLATION_LOOKUP_RE, ".html": TEMPLATE_TRANSLATION_LOOKUP_RE, ".py": PY_TRANSLATION_LOOKUP_RE}
    unresolved = set()
    for path in sources:
        text = path.read_text(encoding="utf-8")
        helpers, prefix = I18N_HELPERS.get(path.relative_to(APP).as_posix(), (None, ""))
        keys = [next(group for group in match.groups() if group) for match in patterns[path.suffix].finditer(text)]
        if helpers:  # literal keys of the first argument, also both branches of `cond ? 'a' : 'b'`
            for arg in re.findall(rf"(?<![\w.$])(?:{helpers})\(((?:[^,()]|\([^()]*\))*)", text):
                keys += [prefix + key for key in re.findall(r"(?:^|[?:])\s*['\"]([^'\"]+)['\"]", arg.strip())]
        unresolved.update(f"{path.relative_to(ROOT)}: {key}" for key in keys if not resolves(key))

    assert sorted(unresolved) == []


def test_catalog_keys_are_read_somewhere() -> None:
    """Every catalog key appears in app code, also through a helper prefix, or belongs to a runtime key family whose prefix still appears there."""
    tokens = set()
    for path in APP.rglob("*"):
        rel = path.relative_to(APP)
        if path.suffix not in {".py", ".js", ".html", ".json"} or {"i18n", "vendor"} & set(rel.parts):
            continue
        text = path.read_text(encoding="utf-8")
        for token in re.findall(r"[\w.-]+", text):
            parts = token.split(".")
            tokens.update(".".join(parts[i:j]) for i in range(len(parts)) for j in range(i + 1, len(parts) + 1))
        prefix = I18N_HELPERS.get(rel.as_posix(), ("", ""))[1]
        if prefix:
            tokens.update(prefix + literal for literal in re.findall(r"'(\w+)'", text))

    unread = [f"runtime key family without builder: {prefix}" for prefix in I18N_RUNTIME_KEY_FAMILIES if prefix not in tokens]
    for catalog, key, full in catalog_keys():
        if key == "_meta" or {key, full} & tokens or any(
            re.fullmatch(re.escape(prefix) + tail, name)
            for prefix, tail in I18N_RUNTIME_KEY_FAMILIES.items()
            for name in (key, full)
        ):
            continue
        unread.append(f"{catalog.relative_to(ROOT)}: {key}")

    assert sorted(unread) == []


# Visible template text that is the same in every language: units, product and
# protocol names, key caps, and German legal sources quoted by the German-only TKG module.
UNTRANSLATED_TEMPLATE_TEXT = {
    "BNetzA", "Breitbandmessung", "Bundesnetzagentur", "CSV", "esc", "DOCSIS", "DOCSight", "DOCSight -", "Desktop Preview:",
    "GitHub", "Host", "JSON", "MHz", "Markdown", "PNG", "Port", "Smokeping", "ThinkBroadband BQM", "Verbraucherzentrale",
    "· DOCSIS", "— Abs. 4", "— Dennis",
}
PLACEHOLDER_SAMPLE_RE = re.compile(r"://|@|^/")
PLACEHOLDER_SAMPLES = {"InternetSites.Google, InternetSites.Cloudflare"}  # SmokePing target names
TEMPLATE_JINJA_RE = re.compile(r"\{\{.*?\}\}|\{%.*?%\}|\{#.*?#\}", re.S)
TEMPLATE_UNIT_TEXT_RE = re.compile(r"^[\s/·()%,:.Ø-]*(?:(?:dBmV|dB|SNR|MER|MBit/s|Mbit/s|Min|Max|min|max|s)[\s/·()%,:.Ø-]*)+$")


def test_templates_have_no_hardcoded_visible_text() -> None:
    """Visible template text and labelling attributes come from the catalogs."""
    offenders = []
    for path in sorted([*TEMPLATES.rglob("*.html"), *MODULES.rglob("*.html")]):
        markup = TEMPLATE_JINJA_RE.sub(" ", path.read_text(encoding="utf-8"))
        soup = BeautifulSoup(markup, "html.parser")
        for node in soup.find_all(string=True):
            if node.parent.name in {"[document]", "script", "style", "code", "pre", "option"}:
                continue
            text = " ".join(node.split())
            if (
                re.search(r"[A-Za-z]{3,}", text)
                and '="' not in text  # attribute residue of tag-building macros
                and text not in UNTRANSLATED_TEMPLATE_TEXT
                and not TEMPLATE_UNIT_TEXT_RE.match(text)
                and type(node).__name__ == "NavigableString"
            ):
                offenders.append(f"{path.relative_to(ROOT)}: {text[:60]}")
        for tag in soup.find_all(True):
            for attribute in ("title", "aria-label", "alt", "placeholder"):
                value = " ".join(str(tag.get(attribute) or "").split())
                if attribute == "placeholder":
                    # Sample values (URLs, addresses, user names, ids) are fine; words are not.
                    if PLACEHOLDER_SAMPLE_RE.search(value) or value in PLACEHOLDER_SAMPLES:
                        continue
                    if re.search(r"\b[A-Z][a-z]{2,}\b|\b(?:e\.g|i\.e)\.", value):
                        offenders.append(f"{path.relative_to(ROOT)}: @placeholder={value[:60]}")
                elif re.search(r"[A-Za-z]{3,}", value) and value not in UNTRANSLATED_TEMPLATE_TEXT:
                    offenders.append(f"{path.relative_to(ROOT)}: @{attribute}={value[:60]}")

    assert offenders == []


# Generic words a module also defines for its own context. The module reads them
# with its prefix or from its own catalog, so the core text never stands in.
MODULE_KEYS_SHARED_WITH_CORE = {
    "comparison": {"metric"},
    "de_tkg_compensation": {"generate_letter", "next"},
    "modulation": {"downstream", "no_data", "upstream"},
    "reports": {"ds_channels", "speedtest_ping", "tariff", "us_channels"},
}


def test_module_catalogs_do_not_duplicate_core_keys() -> None:
    """Each text has one owner: a core key is not redefined by a module catalog."""
    core = set(read_json(APP_I18N_DIR / "en.json"))
    offenders = {}
    for catalog in sorted(MODULES.glob("*/i18n/en.json")):
        module = catalog.parents[1].name
        duplicated = (set(read_json(catalog)) & core) - MODULE_KEYS_SHARED_WITH_CORE.get(module, set())
        if duplicated:
            offenders[module] = sorted(duplicated)

    assert offenders == {}


def test_id_named_class_rules_are_applied_to_their_element() -> None:
    """A class rule named after an element id must also be on that element as a class.

    Moving inline styles into classes once left `#isp-icon-preview` without its
    `.isp-icon-preview` class, so the provider logo rendered at full size.
    """
    css_classes = set()
    for stylesheet in [*STATIC.glob("css/*.css"), *MODULES.glob("*/static/*.css")]:
        css_classes.update(re.findall(r"\.([A-Za-z][\w-]*)", re.sub(r"/\*.*?\*/", "", stylesheet.read_text(encoding="utf-8"), flags=re.S)))

    templates = sorted([*TEMPLATES.rglob("*.html"), *MODULES.rglob("*.html")])
    scripts = "\n".join(path.read_text(encoding="utf-8") for path in [*STATIC.glob("js/**/*.js"), *MODULES.glob("*/static/**/*.js")])
    applied = set()
    soups = {}
    for path in templates:
        soups[path] = BeautifulSoup(TEMPLATE_JINJA_RE.sub(" ", path.read_text(encoding="utf-8")), "html.parser")
        for tag in soups[path].find_all(class_=True):
            applied.update(tag.get("class"))

    offenders = []
    for path, soup in soups.items():
        for tag in soup.find_all(id=True):
            element_id = tag.get("id")
            if element_id not in css_classes or element_id in applied:
                continue
            # Scripts may add the class at runtime (classList, className or a class attribute in markup).
            if re.search(r"(?:classList\.(?:add|toggle)\(|className\s*\+?=\s*)['\"][^'\"]*\b" + re.escape(element_id) + r"\b"
                         r"|class=\\?['\"][^'\"]*\b" + re.escape(element_id) + r"\b", scripts):
                continue
            offenders.append(f"{path.relative_to(ROOT)}: #{element_id}")

    assert offenders == [], "\n".join(offenders)


def test_every_event_health_state_has_a_dot_color() -> None:
    """The "tolerated" dot once rendered empty because only three states had a rule."""
    script = (STATIC / "js" / "events.js").read_text(encoding="utf-8")
    states = re.search(r"var classes = \{([^}]*)\}", script).group(1)
    classes = set(re.findall(r": '([a-z]+)'", states)) | {"unknown"}
    css = (STATIC / "css" / "views.css").read_text(encoding="utf-8")
    missing = sorted(cls for cls in classes if not re.search(r"\.health-dot\." + cls + r"\s*\{", css))
    assert classes >= {"good", "tolerated", "marginal", "poor", "unknown"}
    assert missing == []


def test_european_language_pack_metadata() -> None:
    """Core locales are registered and have names and flags for the language selector."""
    assert set(LANGUAGES) == EUROPEAN_LANGUAGE_PACK
    offenders = []
    for code in sorted(EUROPEAN_LANGUAGE_PACK):
        path = APP_I18N_DIR / f"{code}.json"
        data = read_json(path)
        meta = data.get("_meta", {})
        if not meta.get("language_name") or meta.get("language_name") == code:
            offenders.append(f"{code}: missing native language_name")
        if not meta.get("flag"):
            offenders.append(f"{code}: missing flag")

    assert offenders == []


def test_european_language_pack_preserves_catalog_contracts() -> None:
    """Every catalog keeps key, list, type, and placeholder contracts intact and has no empty values."""
    offenders = []

    def walk(path_label: str, source: Any, target: Any) -> None:
        if not (target.strip() if isinstance(target, str) else target):
            offenders.append(f"{path_label}: empty value")
        if isinstance(source, dict) and isinstance(target, dict):
            missing = sorted(set(source) - set(target))
            extra = sorted(set(target) - set(source))
            if missing or extra:
                offenders.append(f"{path_label}: missing={missing[:5]} extra={extra[:5]}")
            for key in source:
                if key in target:
                    walk(f"{path_label}.{key}", source[key], target[key])
        elif isinstance(source, list) and isinstance(target, list):
            if len(source) != len(target) and not path_label.endswith(".isp_options"):
                offenders.append(f"{path_label}: list length {len(target)} != {len(source)}")
            for idx, (source_item, target_item) in enumerate(zip(source, target)):
                walk(f"{path_label}[{idx}]", source_item, target_item)
            # Extra ISP options have no English counterpart and must be plain text.
            for idx, extra_item in enumerate(target[len(source):], len(source)):
                walk(f"{path_label}[{idx}]", "", extra_item)
        elif isinstance(source, str) and isinstance(target, str):
            if "ZXQ" in target or "@@@" in target:
                offenders.append(f"{path_label}: leaked translation sentinel")
            if I18N_LEADING_SENTINEL_RE.search(target):
                offenders.append(f"{path_label}: leaked leading translation sentinel")
            if I18N_EMPTY_TAG_RE.search(target):
                offenders.append(f"{path_label}: empty HTML tag")
            for literal in I18N_PROTECTED_LITERALS:
                if literal in source and literal not in target:
                    offenders.append(f"{path_label}: missing protected literal {literal}")
            source_placeholders = Counter(I18N_PLACEHOLDER_RE.findall(source))
            target_placeholders = Counter(I18N_PLACEHOLDER_RE.findall(target))
            if source_placeholders != target_placeholders:
                offenders.append(f"{path_label}: placeholder mismatch")
        else:
            offenders.append(f"{path_label}: unexpected {type(target).__name__} value, en.json has {type(source).__name__}")

    i18n_dirs = [APP_I18N_DIR] + [MODULES / name / "i18n" for name in sorted(LOCALIZED_MODULES)]
    module_i18n_dirs = sorted(MODULES.glob("*/i18n"))
    for i18n_dir in module_i18n_dirs:
        if i18n_dir.parent.name in LOCALIZED_MODULES:
            continue
        module_catalogs = sorted(path for path in i18n_dir.glob("*.json") if path.name != "en.json")
        if module_catalogs:
            offenders.append(
                f"{i18n_dir.relative_to(ROOT)}: module catalogs must be en.json only; "
                f"found {[path.name for path in module_catalogs]}"
            )
    for i18n_dir in i18n_dirs:
        source_path = i18n_dir / "en.json"
        if not source_path.exists():
            continue
        source = read_json(source_path)
        for key, value in source.items():
            entries = (list(value.values()) if isinstance(value, dict) else value) if key in I18N_CONTAINER_KEYS else [value]
            if not isinstance(entries, list) or not all(isinstance(entry, str) for entry in entries):
                offenders.append(f"{source_path.relative_to(ROOT)}.{key}: text expected")
        for code in sorted(EUROPEAN_LANGUAGE_PACK):
            path = i18n_dir / f"{code}.json"
            data = read_json(path)
            walk(f"{path.relative_to(ROOT)}", source, data)

    assert offenders == []
