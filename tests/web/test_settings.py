"""Tests for settings and setup pages."""

import json
import re
from pathlib import Path
from types import SimpleNamespace

import pytest
from bs4 import BeautifulSoup

from app.config import ConfigManager
from app.module_config_registry import register_module_config
from app.runtime import current_runtime
from app import config as config_module
from tests.test_auth import _login
from tests.test_bqm import single_module_loader

SMART_CAPTURE_SELECTS = [
    "sc_trigger_modulation_direction",
    "sc_trigger_modulation_min_qam",
    "sc_trigger_health_level",
]
SMART_CAPTURE_INPUTS = [
    "sc_trigger_error_spike_min_delta",
    "sc_trigger_packet_loss_min_pct",
    "sc_global_cooldown",
    "sc_trigger_cooldown",
    "sc_max_actions_per_hour",
    "sc_speedtest_min_interval",
    "sc_speedtest_max_actions_per_day",
    "sc_speedtest_match_window",
]


def _rendered_panel(html: str, panel_id: str):
    soup = BeautifulSoup(html, "html.parser")
    panel = soup.find(id=panel_id)
    assert panel is not None
    return panel


class TestSettingsRoute:
    def test_settings_contains_comcast_xfinity_isp_option(self, client):
        resp = client.get("/settings?lang=en")
        assert resp.status_code == 200
        assert b"Comcast/Xfinity" in resp.data

    def test_settings_exports_runtime_module_secret_metadata(self, client, config_mgr):
        key = "community_runtime_secret"
        previous_keys = set(config_module.MODULE_SECRET_KEYS)
        previous_owners = dict(config_module.MODULE_SECRET_OWNERS)
        had_default = key in config_module.DEFAULTS
        previous_default = config_module.DEFAULTS.get(key)
        try:
            config_module.set_module_secret_registry(
                previous_keys | {key},
                {**previous_owners, key: "community.runtime"},
            )
            register_module_config(
                {key: ""}, module_id="community.runtime", builtin=False
            )
            config_mgr.save({key: "runtime-secret-value"})
            current_runtime().config_manager = config_mgr

            response = client.get("/settings?lang=en")
            html = response.data.decode("utf-8")

            assert response.status_code == 200
            soup = BeautifulSoup(html, "html.parser")
            bootstrap = soup.find("script", id="docsight-settings-bootstrap")
            assert bootstrap is not None
            assert bootstrap.get("type") == "application/json"
            bootstrap_data = json.loads(bootstrap.get_text())
            assert key in bootstrap_data["moduleSecretFields"]
            assert key in bootstrap_data["savedModuleSecretFields"]
            assert "runtime-secret-value" not in html
        finally:
            config_module.set_module_secret_registry(previous_keys, previous_owners)
            if had_default:
                config_module.DEFAULTS[key] = previous_default
            else:
                config_module.DEFAULTS.pop(key, None)

    def test_settings_bootstrap_falls_back_for_module_without_label_key(self, client):
        module = SimpleNamespace(
            id="community.runtime",
            name="Runtime Module",
            version="1.0.0",
            menu={},
            enabled=True,
            has_css=False,
            has_js=False,
            template_paths={"settings": "settings/about.html"},
        )

        previous_loader = current_runtime().module_loader
        current_runtime().module_loader = single_module_loader(module)
        try:
            response = client.get("/settings?lang=en")
        finally:
            current_runtime().module_loader = previous_loader

        assert response.status_code == 200
        soup = BeautifulSoup(response.get_data(as_text=True), "html.parser")
        bootstrap = soup.find("script", id="docsight-settings-bootstrap")
        assert bootstrap is not None
        data = json.loads(bootstrap.get_text())
        assert data["modules"] == [
            {"id": "community.runtime", "labelKey": "", "name": "Runtime Module"}
        ]

    def test_settings_extensions_panel_lists_rendered_feature_toggles(self, client):
        resp = client.get("/settings?lang=en")
        assert resp.status_code == 200
        panel = _rendered_panel(resp.data.decode("utf-8"), "panel-extensions")

        headings = [
            heading.get_text(" ", strip=True)
            for heading in panel.select(".toggle-section-divider")
        ]
        assert headings
        assert panel.select_one("#module-registry-refresh") is not None
        assert "Community Modules" in panel.get_text(" ", strip=True)

        rendered_rows = {
            row.select_one(".toggle-title").get_text(" ", strip=True): row
            for row in panel.select(".toggle-row")
            if row.select_one(".toggle-title")
        }
        assert "Gaming Quality Index" in rendered_rows
        assert "Segment Utilization" in rendered_rows
        assert (
            rendered_rows["Gaming Quality Index"].select_one(
                'input[name="gaming_quality_enabled"]'
            )
            is not None
        )
        assert (
            rendered_rows["Segment Utilization"].select_one(
                'input[name="segment_utilization_enabled"]'
            )
            is not None
        )
        assert "Requires FRITZ!OS 8.20 or newer" in rendered_rows[
            "Segment Utilization"
        ].get_text(" ", strip=True)

    def test_settings_bnetz_labels_distinguish_dashboard_and_file_watcher(self, client):
        resp = client.get("/settings?lang=en")
        assert resp.status_code == 200
        html = resp.data.decode("utf-8")

        assert "BNetzA measurement dashboard" in html
        assert "Shows manual BNetzA uploads and evidence on the dashboard" in html
        assert "use BNetzA File Watcher for automatic imports" in html

        manifest_path = Path(__file__).resolve().parents[2] / "app/modules/bnetz/manifest.json"
        manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
        assert manifest["name"] == "BNetzA File Watcher Module"
        assert "Automatic import module for BNetzA PDFs/CSVs" in manifest["description"]

    def test_settings_connection_includes_segment_toggle_for_fritzbox(self, client):
        resp = client.get("/settings?lang=en")
        assert resp.status_code == 200
        assert b'id="segment_utilization_enabled-title">Segment Utilization</span>' in resp.data
        assert b'name="segment_utilization_enabled"' in resp.data

    def test_settings_modules_shows_segment_disabled_status(self, client, config_mgr):
        config_mgr.save({"segment_utilization_enabled": False})
        current_runtime().config_manager = config_mgr
        resp = client.get("/settings?lang=en")
        assert resp.status_code == 200
        assert b"Segment Utilization" in resp.data
        assert not BeautifulSoup(resp.data, "html.parser").find(id="segment_utilization_enabled").has_attr("checked")

    def test_settings_render_in_the_app_shell_with_a_section_index(self, client):
        resp = client.get("/settings?lang=en")
        assert resp.status_code == 200
        html = resp.data.decode("utf-8")

        assert 'id="topnav"' in html
        assert 'id="settings-sidebar"' not in html
        assert re.search(r'<a class="topnav-icon-button topnav-settings active"[^>]+aria-current="page"', html)
        assert re.search(r'<nav class="settings-index" id="settings-index" aria-label="Settings sections"', html)
        index = html[html.index('id="settings-index"'):html.index("</nav>", html.index('id="settings-index"'))]
        sections = re.findall(r'data-section="([^"]+)"', index)
        assert sections == ["connection", "sources", "notifications", "evidence", "data",
                            "appearance", "access", "extensions", "about"]
        assert "onclick=" not in index

    def test_a_module_that_is_off_keeps_its_place_and_points_to_extensions(self, client, monkeypatch):
        weather = SimpleNamespace(
            id="docsight.weather", name="Weather", enabled=False,
            menu={"icon": "thermometer", "label_key": "docsight.weather.title"},
            template_paths={"settings": "weather_settings.html"}, has_css=False, has_js=False,
        )

        class Loader:
            def get_enabled_modules(self):
                return []

            def get_modules(self):
                return [weather]

            def get_theme_modules(self):
                return []

        monkeypatch.setattr(current_runtime(), "module_loader", Loader())
        html = client.get("/settings?lang=en").get_data(as_text=True)
        soup = BeautifulSoup(html, "html.parser")

        block = soup.select_one("#panel-sources #block-mod-docsight_weather")
        assert block is not None
        assert "settings-module-off" in block["class"]
        assert "Module is off. Turn it on in Extensions." in block.get_text(" ", strip=True)
        assert block.select_one('a[href="#extensions"]') is not None
        assert soup.select_one("#weather_enabled") is None

    def test_modem_card_shows_where_polling_stands(self, client, monkeypatch):
        runtime = current_runtime()
        monkeypatch.setattr(runtime, "get_state", lambda: {"last_update": None, "error": "Connection refused"})
        soup = BeautifulSoup(client.get("/settings?lang=en").get_data(as_text=True), "html.parser")
        status = soup.select_one("#panel-connection #modem-poll-status")
        assert "card-status-error" in status["class"]
        assert "The last reading failed: Connection refused" in status.get_text(" ", strip=True)

    def test_every_section_offers_help_from_the_wiki(self, client):
        soup = BeautifulSoup(client.get("/settings?lang=en").get_data(as_text=True), "html.parser")
        links = soup.select("a.card-help")
        assert links
        for link in links:
            assert link["href"].startswith("https://github.com/itsDNNS/docsight/wiki/")
            assert link.get("target") == "_blank" and "noopener" in link.get("rel", [])
        # The test app loads no modules, so the sources section has no cards here.
        for section in ["connection", "notifications", "evidence", "data", "appearance", "access", "extensions", "about"]:
            assert soup.select(f"#panel-{section} a.card-help"), section

    def test_every_settings_form_control_has_an_accessible_name(self, client):
        soup = BeautifulSoup(client.get("/settings?lang=en").get_data(as_text=True), "html.parser")
        labelled = {label.get("for") for label in soup.select("label[for]")}
        unnamed = []
        for control in soup.select("#settings-form input, #settings-form select, #settings-form textarea"):
            if control.get("type") == "hidden":
                continue
            wrapper = control.find_parent("label")
            named = (
                control.get("aria-label") or control.get("aria-labelledby")
                or (control.get("id") and control["id"] in labelled)
                or (wrapper is not None and wrapper.get_text(strip=True))
            )
            if not named:
                unnamed.append(control.get("id") or control.get("name") or str(control)[:80])
        assert unnamed == []

    def test_settings_icon_only_controls_have_accessible_names(self, client, config_mgr):
        config_mgr.save({"admin_password": "admin-secret-value"})
        current_runtime().config_manager = config_mgr
        _login(client, "admin-secret-value")

        resp = client.get("/settings?lang=en")
        assert resp.status_code == 200
        html = resp.data.decode("utf-8")

        assert re.search(r'<a class="topnav-icon-button topnav-settings[^"]*"[^>]+aria-label="Settings"', html)
        assert re.search(r'<button[^>]+id="nav-toggle-more"[^>]+aria-label="More"', html)
        assert re.search(r'<button[^>]+data-section="connection"[^>]+aria-current="page"', html)
        assert re.search(r'<button[^>]+data-action="copyToken"[^>]+aria-label="Copy to Clipboard"', html)
        assert re.search(r'<button[^>]+id="module-registry-refresh"[^>]+aria-label="Refresh"', html)

    def test_settings_notifications_channel_cards_render_compact_status_headers(self, client):
        resp = client.get("/settings?lang=en")
        assert resp.status_code == 200
        html = resp.data.decode("utf-8")

        for card_id in ["notification-webhook-card", "notification-apprise-card", "pwa-push-card"]:
            match = re.search(rf'<div class="[^"]*notification-channel-card[^"]*collapsed[^"]*" id="{card_id}"', html)
            assert match is not None
        assert 'data-channel-badge="webhook">Not configured</span>' in html
        assert 'data-channel-badge="apprise">Disabled</span>' in html
        assert 'data-channel-badge="pwa">Disabled</span>' in html
        assert 'aria-controls="notification-webhook-body"' in html
        assert 'id="notification-webhook-body" aria-hidden="true" inert' in html

    def test_settings_modem_status_indicator_starts_hidden_and_live(self, client):
        resp = client.get("/settings?lang=en")
        assert resp.status_code == 200
        html = resp.data.decode("utf-8")

        match = re.search(r'<div class="status-indicator" id="modem-status"[^>]*>', html)
        assert match is not None
        status_tag = match.group(0)
        assert "hidden" in status_tag
        assert 'role="status"' in status_tag
        assert 'aria-live="polite"' in status_tag
        assert 'id="dot-notifications"' not in html

    def test_settings_mqtt_status_indicator_starts_hidden_and_live(self):
        template = (Path(__file__).resolve().parents[2] / "app/modules/mqtt/templates/mqtt_settings.html").read_text(
            encoding="utf-8"
        )
        status = BeautifulSoup(template, "html.parser").select_one("#mqtt-status")

        assert status is not None
        assert "hidden" in status.attrs
        assert status.get("role") == "status"
        assert status.get("aria-live") == "polite"
        assert status.select_one("#mqtt-status-text") is not None

    def test_settings_smart_capture_uses_shared_form_classes(self, client):
        resp = client.get("/settings?lang=en")
        assert resp.status_code == 200
        html = resp.data.decode("utf-8")
        smart_capture = html[html.index('id="block-smart_capture"'):html.index('id="sc-dependent-content"')]
        guardrails = html[html.index('id="sc-dependent-content"'):html.index('id="sc-history-container"')]
        scoped_html = smart_capture + guardrails

        assert 'class="form-group"' not in scoped_html
        for control_id in SMART_CAPTURE_SELECTS:
            assert re.search(rf'<select[^>]+class="form-input form-select"[^>]+id="{control_id}"', scoped_html)
            assert re.search(rf'<label[^>]+class="form-label"[^>]+for="{control_id}"', scoped_html)
        for control_id in SMART_CAPTURE_INPUTS:
            assert re.search(rf'<input[^>]+class="form-input"[^>]+id="{control_id}"', scoped_html)
            assert re.search(rf'<label[^>]+class="form-label"[^>]+for="{control_id}"', scoped_html)

    def test_settings_admin_password_field_uses_saved_secret_placeholder(self, client, config_mgr):
        config_mgr.save({"admin_password": "admin-secret-value"})
        current_runtime().config_manager = config_mgr
        _login(client, "admin-secret-value")

        resp = client.get("/settings?lang=en")

        assert resp.status_code == 200
        html = resp.data.decode("utf-8")
        admin_match = re.search(r'<input[^>]+id="admin_password"[^>]*>', html)
        assert admin_match is not None
        admin_input = admin_match.group(0)
        assert "admin-secret-value" not in html
        assert "••••••••" not in admin_input
        assert 'value=""' in admin_input
        assert 'data-saved-secret="true"' in admin_input

    @pytest.mark.parametrize(("submitted", "expected"), [("0", 0), ("", 3600), ("900", 900)])
    def test_settings_notify_cooldown_roundtrip(self, client, config_mgr, submitted, expected):
        def save_and_render(payload):
            assert client.post("/api/config", json=payload).status_code == 200
            config_mgr.reload()
            assert config_mgr.get("notify_cooldown") == expected
            assert config_mgr.get("notify_cooldown", 3600) == expected
            resp = client.get("/settings?lang=en")
            assert resp.status_code == 200
            rendered = _rendered_panel(resp.get_data(as_text=True), "panel-notifications").select_one(
                "#notify_cooldown"
            )["value"]
            assert rendered == str(expected)
            return rendered

        rendered_value = save_and_render({"notify_cooldown": submitted})
        save_and_render({"notify_cooldown": rendered_value, "isp_name": "Telekom"})
        assert config_mgr.get("isp_name") == "Telekom"


class TestSetupRoute:
    def test_setup_redirects_when_configured(self, client):
        resp = client.get("/setup")
        assert resp.status_code == 302
        assert "/" == resp.headers["Location"]

    def test_setup_renders_when_unconfigured(self, tmp_path, app):
        mgr = ConfigManager(str(tmp_path / "data3"))
        current_runtime().config_manager = mgr
        with app.test_client() as c:
            resp = c.get("/setup")
            assert resp.status_code == 200
            assert b"DOCSight" in resp.data


class TestSettingsRender:
    def test_settings_renders(self, client):
        resp = client.get("/settings")
        assert resp.status_code == 200
