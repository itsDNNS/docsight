"""Tests for security-related web behavior."""

from app.runtime import current_runtime, get_runtime
from datetime import timedelta
import re

import pytest
from flask.testing import FlaskClient
from werkzeug.middleware.proxy_fix import ProxyFix

from app.app_factory import create_app
from app.config import ConfigManager

class TestSecurityHeaders:
    def test_headers_present(self, client, sample_analysis):
        current_runtime().update_state(analysis=sample_analysis)
        resp = client.get("/")
        assert resp.headers["X-Content-Type-Options"] == "nosniff"
        assert resp.headers["X-Frame-Options"] == "DENY"
        assert resp.headers["X-XSS-Protection"] == "1; mode=block"
        assert resp.headers["Referrer-Policy"] == "strict-origin-when-cross-origin"

    def test_csp_allows_only_own_scripts(self, client):
        directives = dict(
            part.strip().split(" ", 1)
            for part in client.get("/health").headers["Content-Security-Policy"].split(";")
        )
        assert directives["script-src"] == "'self'"
        assert directives["object-src"] == "'none'"
        assert directives["base-uri"] == "'none'"

    def test_headers_on_health(self, client):
        resp = client.get("/health")
        assert resp.headers["X-Content-Type-Options"] == "nosniff"


class TestCrossSiteRequests:
    @pytest.mark.parametrize(("method", "fetch_site", "refused"), [
        ("POST", "cross-site", True),
        ("POST", "same-site", True),  # another service on this host or a sibling subdomain
        ("PUT", "cross-site", True),
        ("POST", "same-origin", False),
        ("POST", "none", False),  # typed into the address bar or a bookmark
        ("POST", None, False),  # DOCSight's own pages over plain HTTP send no fetch metadata
    ])
    def test_other_websites_cannot_change_the_settings(self, client, method, fetch_site, refused):
        headers = {"Sec-Fetch-Site": fetch_site} if fetch_site else {}
        response = client.open("/api/config", method=method, headers=headers, json={"history_days": 7})

        assert (response.status_code == 403) is refused
        assert current_runtime().config_manager.get("history_days") == (0 if refused else 7)

    @pytest.mark.parametrize(("environ", "headers", "refused"), [
        ({"AUTH_DISABLED": "true"}, {}, True),  # a form another website posts over plain HTTP in the LAN
        ({"AUTH_DISABLED": "true"}, {"X-DOCSight-Request": "0"}, True),
        ({"AUTH_DISABLED": "true"}, {"Authorization": "Basic dXNlcjpwdw=="}, True),  # a login proxy's credentials
        ({"AUTH_DISABLED": "true"}, {"Authorization": "Bearer "}, True),
        ({"DOCSIGHT_DESKTOP_MODE": "1"}, {}, True),  # an older browser without Origin
        ({"AUTH_DISABLED": "true"}, {"X-DOCSight-Request": "1"}, False),  # DOCSight's own pages
        ({"AUTH_DISABLED": "true"}, {"Authorization": "Bearer dsk_token"}, False),  # API clients
    ])
    def test_without_a_password_writes_need_the_docsight_header(self, make_app, environ, headers, refused):
        app = make_app(environ=environ)
        response = FlaskClient(app, app.response_class).post("/api/config", headers=headers, json={"history_days": 7})

        assert (response.status_code == 403) is refused
        assert (get_runtime(app).config_manager.get("history_days") == 7) is not refused

    def test_logging_out_stays_a_plain_form(self, make_app):
        app = make_app()
        assert FlaskClient(app, app.response_class).post("/logout").status_code == 302

    def test_other_websites_may_still_read(self, client):
        assert client.get("/health", headers={"Sec-Fetch-Site": "cross-site"}).status_code == 200

    @pytest.mark.parametrize(("origin", "refused"), [
        ("https://attacker.example", True), ("null", True), ("http://127.0.0.1:8765", False),
    ])
    def test_the_desktop_app_also_checks_the_origin_of_older_browsers(self, tmp_path, origin, refused):
        manager = ConfigManager(str(tmp_path / "data"))
        app = create_app(config_manager=manager, environ={"DOCSIGHT_DESKTOP_MODE": "1"}, testing=True)

        response = app.test_client().post(
            "/api/config", headers={"Host": "127.0.0.1:8765", "Origin": origin}, json={"history_days": 7}
        )

        assert (response.status_code == 403) is refused
        assert manager.get("history_days") == (0 if refused else 7)

    @pytest.mark.parametrize(("environ", "origin", "refused"), [
        ({}, "http://localhost:8080", True),  # another service on the same LAN address
        ({}, "http://other.localhost", True),  # a sibling subdomain
        ({}, "https://localhost", True),
        ({}, "null", True),
        ({}, "http://[invalid", True),  # unparseable
        ({}, "http://localhost", False),
        ({"REVERSE_PROXY": "1"}, "http://localhost", True),  # the proxy reports HTTPS
        ({"REVERSE_PROXY": "1"}, "https://localhost", False),
    ])
    def test_signed_in_browsers_without_fetch_metadata_are_checked_by_origin(
        self, make_app, auth_config, environ, origin, refused
    ):
        app = make_app(config_manager=auth_config, environ=environ)
        client = app.test_client()
        client.environ_base["HTTP_X_FORWARDED_PROTO"] = "https"
        login_page = client.get("/login")
        csrf = re.search(rb'name="csrf_token" value="([^"]+)"', login_page.data).group(1).decode()
        assert client.post("/login", data={"password": "secret123", "csrf_token": csrf}).status_code == 302

        response = client.post("/api/config", headers={"Origin": origin}, json={"history_days": 7})

        assert (response.status_code == 403) is refused
        assert auth_config.get("history_days") == (0 if refused else 7)


class TestReverseProxy:
    @pytest.mark.parametrize("value", ["false", "0", "off", "no", "invalid", "-1", "²"])
    def test_disabled_or_invalid_values_trust_no_proxy(self, make_app, value):
        app = make_app(environ={"REVERSE_PROXY": value})

        assert not isinstance(app.wsgi_app, ProxyFix)
        assert not app.config["SESSION_COOKIE_SECURE"]

    @pytest.mark.parametrize(("value", "hops"), [("true", 1), ("Yes", 1), ("on", 1), ("2", 2)])
    def test_enabled_values_trust_the_given_hops(self, make_app, value, hops):
        app = make_app(environ={"REVERSE_PROXY": value})

        assert isinstance(app.wsgi_app, ProxyFix)
        assert (app.wsgi_app.x_for, app.wsgi_app.x_proto) == (hops, hops)
        assert app.config["SESSION_COOKIE_SECURE"] is True


class TestSessionKeyPersistence:
    def test_session_key_file_created(self, tmp_path, make_app):
        data_dir = str(tmp_path / "data_sk")
        mgr = ConfigManager(data_dir)
        make_app(config_manager=mgr)
        import os
        assert os.path.exists(os.path.join(data_dir, ".session_key"))

    def test_session_key_persisted(self, tmp_path, make_app):
        data_dir = str(tmp_path / "data_sk2")
        mgr = ConfigManager(data_dir)
        key1 = make_app(config_manager=mgr).secret_key
        assert make_app(config_manager=mgr).secret_key == key1


class TestSessionLifetime:
    def test_default_is_thirty_days(self, tmp_path, make_app):
        app = make_app(config_manager=ConfigManager(str(tmp_path / "default_lifetime")), environ={})
        assert app.config["PERMANENT_SESSION_LIFETIME"] == timedelta(days=30)

    def test_operator_override(self, tmp_path, make_app):
        app = make_app(config_manager=ConfigManager(str(tmp_path / "custom_lifetime")), environ={"SESSION_LIFETIME_DAYS": "45"})
        assert app.config["PERMANENT_SESSION_LIFETIME"] == timedelta(days=45)

    def test_factory_enables_reverse_proxy_secure_cookie(self, tmp_path, make_app):
        app = make_app(config_manager=ConfigManager(str(tmp_path / "secure_cookie")), environ={"REVERSE_PROXY": "1"})
        assert app.config["SESSION_COOKIE_SECURE"] is True

    @pytest.mark.parametrize(
        ("configured", "expected_days"),
        [
            ("not-a-number", 30),
            ("", 30),
            ("0", 1),
            ("-10", 1),
            ("999999999999999999999999", 365),
        ],
    )
    def test_invalid_and_unsafe_values_are_defaulted_or_clamped(
        self, tmp_path, make_app, configured, expected_days
    ):
        app = make_app(
            config_manager=ConfigManager(str(tmp_path / f"lifetime_{expected_days}_{configured}")),
            environ={"SESSION_LIFETIME_DAYS": configured},
        )
        assert app.config["PERMANENT_SESSION_LIFETIME"] == timedelta(days=expected_days)
