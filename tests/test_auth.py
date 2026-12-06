"""Tests for web UI authentication."""

import json
import os
import re
import sqlite3
import threading
from datetime import datetime, timezone
from email.utils import parsedate_to_datetime

import pytest
from flask import session
from werkzeug.security import generate_password_hash

from app.blueprints import config_bp
from app.config import PASSWORD_MASK
from app.web_auth import (
    _LOGIN_CSRF_SESSION_KEY,
    _LOGIN_MAX_ATTEMPTS,
    _LOGIN_MAX_TRACKED_IPS,
    _authenticate_login,
    _get_client_ip,
    _keyed_sha256_hexdigest,
    _sync_auth_state,
)
import app.web_auth as web_auth
from app.config import HASH_PREFIXES, ConfigManager
from app.storage import SnapshotStorage
from app.runtime import current_runtime


def _login_csrf(client):
    resp = client.get("/login")
    match = re.search(rb'name="csrf_token" value="([^"]+)"', resp.data)
    assert match, "login form should include a CSRF token"
    return match.group(1).decode("utf-8")


def _login(client, credential=None):
    if credential is None:
        credential = "secret" + "123"
    return client.post(
        "/login",
        data={"password": credential, "csrf_token": _login_csrf(client)},
        follow_redirects=False,
    )


def test_keyed_sha256_digest_is_compatible_with_existing_auth_state_format():
    key = bytes(range(32))
    password_representation = (
        b"scrypt:32768:8:1$fixed-salt$fixed-password-hash"
    )

    digest = _keyed_sha256_hexdigest(
        key, b"docsight-admin-auth-state-v1\0" + password_representation
    )

    assert digest == "d9657a5a0e8823e7c611426f9e40f0ac2fd3af7c2df8479e90410f238bd89f31"


@pytest.fixture
def storage(tmp_path):
    """Provide a real SnapshotStorage for token tests."""
    return SnapshotStorage(str(tmp_path / "test_auth.db"), max_days=7)


@pytest.fixture
def auth_client(auth_config, route_app):
    current_runtime().config_manager = auth_config
    current_runtime().storage = None
    with route_app.test_client() as client:
        yield client


@pytest.fixture
def auth_client_with_storage(auth_config, storage, route_app):
    current_runtime().config_manager = auth_config
    current_runtime().storage = storage
    with route_app.test_client() as client:
        yield client


@pytest.fixture
def noauth_client(noauth_config, route_app):
    current_runtime().config_manager = noauth_config
    current_runtime().storage = None
    with route_app.test_client() as client:
        yield client


class TestAuthDisabled:
    def test_index_accessible(self, noauth_client):
        current_runtime().update_state(analysis={"summary": {"ds_total": 1, "us_total": 1, "ds_power_min": 0, "ds_power_max": 0, "ds_power_avg": 0, "us_power_min": 0, "us_power_max": 0, "us_power_avg": 0, "ds_snr_min": 0, "ds_snr_avg": 0, "ds_correctable_errors": 0, "ds_uncorrectable_errors": 0, "health": "good", "health_issues": []}, "ds_channels": [], "us_channels": []})
        resp = noauth_client.get("/")
        assert resp.status_code == 200

    def test_settings_accessible(self, noauth_client):
        resp = noauth_client.get("/settings")
        assert resp.status_code == 200

    def test_login_redirects_to_index(self, noauth_client):
        resp = noauth_client.get("/login")
        assert resp.status_code == 302


class TestAuthEnabled:
    def test_health_always_accessible(self, auth_client):
        current_runtime().update_state(analysis={"summary": {"ds_total": 1, "us_total": 1, "ds_power_min": 0, "ds_power_max": 0, "ds_power_avg": 0, "us_power_min": 0, "us_power_max": 0, "us_power_avg": 0, "ds_snr_min": 0, "ds_snr_avg": 0, "ds_correctable_errors": 0, "ds_uncorrectable_errors": 0, "health": "good", "health_issues": []}, "ds_channels": [], "us_channels": []})
        resp = auth_client.get("/health")
        assert resp.status_code == 200

    def test_login_page_renders(self, auth_client):
        resp = auth_client.get("/login")
        assert resp.status_code == 200
        assert b"DOCSight" in resp.data

    @pytest.mark.parametrize("password", ["wrong", ""])
    def test_login_wrong_password(self, auth_client, password):
        resp = auth_client.post("/login", data={"password": password, "csrf_token": _login_csrf(auth_client)})
        assert resp.status_code == 200  # stays on login page
        assert b"Invalid password" in resp.data

    def test_login_correct_password(self, auth_client):
        resp = _login(auth_client)
        assert resp.status_code == 302
        assert resp.headers["Location"] == "/"

    def test_login_cookie_is_persistent_for_thirty_days(self, auth_client):
        before = datetime.now(timezone.utc)
        resp = _login(auth_client)

        cookie = resp.headers["Set-Cookie"]
        expires_match = re.search(r"Expires=([^;]+)", cookie)
        assert expires_match
        expires = parsedate_to_datetime(expires_match.group(1))
        assert 29.9 <= (expires - before).total_seconds() / 86400 <= 30.1
        assert "HttpOnly" in cookie
        assert "SameSite=Lax" in cookie

    def test_permanent_cookie_is_refreshed_on_authenticated_requests(self, auth_client):
        _login(auth_client)

        resp = auth_client.get("/")

        assert "Expires=" in resp.headers["Set-Cookie"]
        assert "SameSite=Lax" in resp.headers["Set-Cookie"]

    def test_authenticated_session_is_permanent_and_contains_only_marker(self, auth_client, auth_config, route_app):
        _login(auth_client)
        cookie = auth_client.get_cookie(route_app.config["SESSION_COOKIE_NAME"])
        payload = route_app.session_interface.get_signing_serializer(route_app).loads(cookie.value)

        assert payload["_permanent"] is True
        assert payload["authenticated"] is True
        assert payload["auth_marker"]
        serialized_payload = json.dumps(payload)
        assert "secret123" not in serialized_payload
        assert auth_config.get("admin_password") not in serialized_payload
        assert "scrypt:" not in serialized_payload
        assert "pbkdf2:" not in serialized_payload

    def test_session_persists(self, auth_client):
        auth_client.post("/login", data={"password": "secret123", "csrf_token": _login_csrf(auth_client)})
        current_runtime().update_state(analysis={"summary": {"ds_total": 1, "us_total": 1, "ds_power_min": 0, "ds_power_max": 0, "ds_power_avg": 0, "us_power_min": 0, "us_power_max": 0, "us_power_avg": 0, "ds_snr_min": 0, "ds_snr_avg": 0, "ds_correctable_errors": 0, "ds_uncorrectable_errors": 0, "health": "good", "health_issues": []}, "ds_channels": [], "us_channels": []})
        resp = auth_client.get("/")
        assert resp.status_code == 200

    def test_logout_is_post_only_and_get_preserves_session(self, auth_client):
        _login(auth_client)

        get_response = auth_client.get("/logout")
        assert get_response.status_code == 405
        assert auth_client.get("/").status_code == 200

        post_response = auth_client.post("/logout")
        assert post_response.status_code == 302
        assert post_response.headers["Location"] == "/login"
        resp = auth_client.get("/")
        assert resp.status_code == 302
        assert "/login" in resp.headers["Location"]

    def test_logout_also_works_after_the_session_expired(self, auth_client):
        response = auth_client.post("/logout")

        assert response.status_code == 302
        assert response.headers["Location"] == "/login"

    def test_cookie_survives_reinitialization_with_same_data_dir(self, auth_client, auth_config, route_app):
        _login(auth_client)
        original_key = route_app.secret_key

        current_runtime().config_manager = ConfigManager(auth_config.data_dir)

        assert route_app.secret_key == original_key
        assert auth_client.get("/").status_code == 200

    def test_plaintext_password_upgrade_binds_to_saved_hash(self, tmp_path, route_app):
        data_dir = tmp_path / "legacy-password"
        data_dir.mkdir()
        (data_dir / "config.json").write_text(
            json.dumps({"modem_type": "generic", "admin_password": "legacy-password"}),
            encoding="utf-8",
        )
        manager = ConfigManager(str(data_dir))
        current_runtime().config_manager = manager
        current_runtime().storage = None
        client = route_app.test_client()

        response = _login(client, "legacy-password")

        assert response.status_code == 302
        assert manager.get("admin_password").startswith(("scrypt:", "pbkdf2:"))
        assert client.get("/").status_code == 200

        current_runtime().config_manager = ConfigManager(str(data_dir))
        assert client.get("/").status_code == 200

    @pytest.mark.parametrize("concurrent, expected", [
        pytest.param("legacy-password", (None, 302), id="same-password"),
        pytest.param("replacement-password", ("login_failed", 200), id="changed-password"),
    ])
    def test_plaintext_upgrade_keeps_a_password_saved_meanwhile(self, tmp_path, monkeypatch, route_app, concurrent, expected):
        (tmp_path / "config.json").write_text(json.dumps({"admin_password": "legacy-password"}), encoding="utf-8")
        manager = ConfigManager(str(tmp_path))
        current_runtime().config_manager = manager
        original = web_auth._admin_password_matches
        saved = []

        def matches_while_another_request_saves(stored, candidate):
            if not stored.startswith(HASH_PREFIXES):
                manager.save({"admin_password": concurrent})
                saved.append(manager.get("admin_password"))
            return original(stored, candidate)

        monkeypatch.setattr(web_auth, "_admin_password_matches", matches_while_another_request_saves)
        form = {"password": "legacy-password", "csrf_token": "t"}
        with route_app.test_request_context("/login", method="POST", data=form):
            session[_LOGIN_CSRF_SESSION_KEY] = "t"
            assert _authenticate_login() == expected

        assert [manager.get("admin_password")] == saved

    @pytest.mark.parametrize("stored, environment, password, expected", [
        pytest.param("secret123", None, "wrong", ("login_failed", 200), id="plaintext-wrong"),
        pytest.param("scrypt:abc$s$h", None, "x", ("login_failed", 200), id="malformed-scrypt"),
        pytest.param("pbkdf2:sha999:1$s$h", None, "x", ("login_failed", 200), id="malformed-pbkdf2"),
        pytest.param("pbkdf2:sha256:99999999999999999999$s$h", None, "x", ("login_failed", 200), id="pbkdf2-overflow"),
        pytest.param("", None, "secret123", ("login_failed", 200), id="empty"),
        pytest.param("", "env-password", "env-password", (None, 302), id="environment"),
    ])
    def test_login_leaves_stored_password_unchanged(
        self, tmp_path, monkeypatch, stored, environment, password, expected, route_app
    ):
        if environment:
            monkeypatch.setenv("ADMIN_PASSWORD", environment)
        config_path = tmp_path / "config.json"
        config_path.write_text(json.dumps({"admin_password": stored}), encoding="utf-8")
        current_runtime().config_manager = ConfigManager(str(tmp_path))

        form = {"password": password, "csrf_token": "t"}
        with route_app.test_request_context("/login", method="POST", data=form):
            session[_LOGIN_CSRF_SESSION_KEY] = "t"
            assert _authenticate_login() == expected

        assert json.loads(config_path.read_text(encoding="utf-8"))["admin_password"] == stored

    def test_cookie_fails_after_config_backed_password_changes(self, auth_client, auth_config):
        _login(auth_client)
        auth_config.save({"admin_password": "replacement-password"})

        resp = auth_client.get("/")

        assert resp.status_code == 302
        assert "/login" in resp.headers["Location"]

    def test_cookie_fails_after_environment_password_changes(self, tmp_path, monkeypatch, route_app):
        monkeypatch.setenv("ADMIN_PASSWORD", "environment-password")
        manager = ConfigManager(str(tmp_path / "env-auth"))
        manager.save({"modem_type": "generic"})
        current_runtime().config_manager = manager
        current_runtime().storage = None
        with route_app.test_client() as client:
            _login(client, "environment-password")
            assert client.get("/").status_code == 200

            monkeypatch.setenv("ADMIN_PASSWORD", "changed-environment-password")
            resp = client.get("/")

        assert resp.status_code == 302
        assert "/login" in resp.headers["Location"]

    def test_cookie_does_not_revive_after_environment_password_removal_and_reenable(
        self, tmp_path, monkeypatch, make_app
    ):
        monkeypatch.setenv("ADMIN_PASSWORD", "environment-password")
        manager = ConfigManager(str(tmp_path / "env-auth-reenabled"))
        manager.save({"modem_type": "generic"})
        application = make_app(config_manager=manager)
        with application.test_client() as client:
            _login(client, "environment-password")
            assert client.get("/").status_code == 200

            monkeypatch.delenv("ADMIN_PASSWORD")
            assert client.get("/").status_code == 200
            assert manager.get("admin_password") == ""

            monkeypatch.setenv("ADMIN_PASSWORD", "environment-password")
            resp = client.get("/")

        assert resp.status_code == 302
        assert "/login" in resp.headers["Location"]
        auth_state_path = os.path.join(manager.data_dir, ".auth_state")
        assert os.path.isfile(auth_state_path)
        if os.name != "nt":
            assert os.stat(auth_state_path).st_mode & 0o777 == 0o600

    def test_password_change_invalidates_current_and_other_sessions(self, auth_config, make_app):
        application = make_app(config_manager=auth_config)
        current = application.test_client()
        other = application.test_client()
        _login(current)
        _login(other)
        old_key = application.secret_key

        response = current.post("/api/config", json={"admin_password": "replacement-password"})

        assert response.status_code == 200
        assert application.secret_key != old_key
        session_key_path = os.path.join(auth_config.data_dir, ".session_key")
        assert os.path.isfile(session_key_path)
        if os.name != "nt":
            assert os.stat(session_key_path).st_mode & 0o777 == 0o600
        assert current.get("/").status_code == 302
        assert other.get("/").status_code == 302

    def test_password_removal_invalidates_sessions_before_password_is_reenabled(self, auth_config, route_app):
        current_runtime().config_manager = auth_config
        current_runtime().storage = None
        current = route_app.test_client()
        other = route_app.test_client()
        _login(current)
        _login(other)

        response = current.post("/api/config", json={"admin_password": ""})
        assert response.status_code == 200
        assert auth_config.get("admin_password") == ""

        # Setup behavior remains available while auth is disabled.
        response = current.post("/api/config", json={"admin_password": "secret123"})
        assert response.status_code == 200
        assert current.get("/").status_code == 302
        assert other.get("/").status_code == 302

    @pytest.mark.parametrize(
        "saved_data",
        [
            {"admin_password": "••••••••", "language": "de"},
            {"language": "de"},
            {"admin_password": "secret123"},
        ],
        ids=["saved-mask", "omitted-password", "same-password"],
    )
    def test_unchanged_password_saves_do_not_invalidate_sessions(self, auth_config, saved_data, route_app):
        current_runtime().config_manager = auth_config
        current_runtime().storage = None
        current = route_app.test_client()
        other = route_app.test_client()
        _login(current)
        _login(other)
        original_key = route_app.secret_key

        response = current.post("/api/config", json=saved_data)

        assert response.status_code == 200
        assert route_app.secret_key == original_key
        assert current.get("/").status_code == 200
        assert other.get("/").status_code == 200

    def test_password_hashed_not_plaintext(self, auth_config):
        stored = auth_config.get("admin_password")
        assert stored != "secret123"
        assert stored.startswith(("scrypt:", "pbkdf2:"))

    def test_login_rejects_missing_csrf_token(self, auth_client):
        resp = auth_client.post("/login", data={"password": "secret123"})
        assert resp.status_code == 400

    def test_login_rejects_non_ascii_csrf_token_without_crashing(self, auth_client):
        resp = auth_client.post("/login", data={"password": "secret123", "csrf_token": "ü"})
        assert resp.status_code == 400

    def test_invalid_csrf_during_lockout_does_not_extend_it(self, auth_config, route_app):
        current_runtime().config_manager = auth_config
        limiter = current_runtime().login_rate_limiter
        form = {"password": "secret123", "csrf_token": "forged"}
        with route_app.test_request_context("/login", method="POST", data=form):
            session[_LOGIN_CSRF_SESSION_KEY] = "t"
            for _ in range(_LOGIN_MAX_ATTEMPTS):
                limiter.record_failure(_get_client_ip())
            before = limiter.snapshot()

            assert _authenticate_login() == ("login_rate_limited", 200)

        assert limiter.snapshot() == before

    def test_signing_key_rotation_waits_for_the_auth_state_lock(self, auth_config, route_app):
        runtime = current_runtime()
        runtime.config_manager = auth_config
        runtime.auth_state.write_fingerprint("0" * 64)  # outdated, so the next sync rotates
        original_key = route_app.secret_key

        def sync():
            with route_app.app_context():
                _sync_auth_state()

        worker = threading.Thread(target=sync)
        with runtime.auth_state_lock:
            worker.start()
            worker.join(0.2)
            assert worker.is_alive()
            assert route_app.secret_key == original_key
        worker.join(5)

        assert not worker.is_alive()
        assert route_app.secret_key != original_key

    def test_password_change_is_saved_under_the_auth_state_lock(self, auth_client, auth_config, monkeypatch):
        _login(auth_client)
        lock = current_runtime().auth_state_lock
        original = auth_config.save
        held = []

        def held_by_another_thread():
            if lock.acquire(blocking=False):
                lock.release()
                return False
            return True

        def save(data):
            probe = threading.Thread(target=lambda: held.append(held_by_another_thread()))
            probe.start()
            probe.join()
            return original(data)

        monkeypatch.setattr(auth_config, "save", save)
        response = auth_client.post("/api/config", json={"admin_password": "replacement-password"})

        assert (response.status_code, held) == (200, [True])

    def test_a_save_without_a_new_password_keeps_sessions_when_the_password_changed_meanwhile(
        self, auth_client, auth_config, monkeypatch
    ):
        _login(auth_client)
        original = auth_config.save

        def save(data):
            original(data)
            original({"admin_password": generate_password_hash("changed-by-another-request")})

        invalidated = []
        monkeypatch.setattr(auth_config, "save", save)
        monkeypatch.setattr(config_bp, "_invalidate_admin_sessions", lambda: invalidated.append(True))
        response = auth_client.post("/api/config", json={"admin_password": PASSWORD_MASK, "history_days": 7})

        assert (response.status_code, invalidated) == (200, [])

    @pytest.mark.usefixtures("route_app")
    def test_login_attempt_tracking_is_bounded(self):
        limiter = current_runtime().login_rate_limiter
        for idx in range(_LOGIN_MAX_TRACKED_IPS + 25):
            limiter.record_failure(f"198.51.100.{idx}")
        assert len(limiter.snapshot()) <= _LOGIN_MAX_TRACKED_IPS


class TestApiTokenAuth:
    """Tests for API token (Bearer) authentication."""

    def _login(self, client):
        client.post("/login", data={"password": "secret123", "csrf_token": _login_csrf(client)})

    def test_create_token_requires_session(self, auth_client_with_storage):
        """Token creation without session returns 401."""
        resp = auth_client_with_storage.post(
            "/api/tokens",
            data=json.dumps({"name": "test"}),
            content_type="application/json",
        )
        assert resp.status_code == 401

    @pytest.mark.parametrize("body", ["{not json", "[]", '"name"', '{"name": 5}', '{"name": null}', '{"name": "  "}'])
    def test_create_token_rejects_a_malformed_name(self, auth_client_with_storage, body):
        self._login(auth_client_with_storage)
        resp = auth_client_with_storage.post("/api/tokens", data=body, content_type="application/json")
        assert (resp.status_code, resp.get_json()) == (400, {"error": "Token name is required"})

    def test_create_and_use_bearer_token(self, auth_client_with_storage):
        """Create a token via session, then use it for Bearer auth."""
        self._login(auth_client_with_storage)
        resp = auth_client_with_storage.post(
            "/api/tokens",
            data=json.dumps({"name": "ci-test"}),
            content_type="application/json",
        )
        assert resp.status_code == 201
        data = resp.get_json()
        assert data["token"].startswith("dsk_")
        token = data["token"]

        # Use the token for an API request
        resp = auth_client_with_storage.get(
            "/api/snapshots",
            headers={"Authorization": f"Bearer {token}"},
        )
        assert resp.status_code == 200

    def test_invalid_token_returns_401(self, auth_client_with_storage):
        """An invalid Bearer token returns 401 JSON."""
        resp = auth_client_with_storage.get(
            "/api/snapshots",
            headers={"Authorization": "Bearer dsk_nope"},
        )
        assert resp.status_code == 401
        data = resp.get_json()
        assert "error" in data

    def test_token_validation_filters_by_prefix_before_hash_check(self, storage, monkeypatch):
        """Token validation should hash-check only rows with the presented token prefix."""
        bearer = "dsk_match1"
        checked_hashes = []

        with sqlite3.connect(storage.db_path) as conn:
            conn.execute(
                "INSERT INTO api_tokens (name, token_hash, token_prefix, created_at, revoked) VALUES (?, ?, ?, ?, 0)",
                ("wrong-prefix", "wrong-prefix-hash", "dsk_nope", "2026-01-01T00:00:00Z"),
            )
            conn.execute(
                "INSERT INTO api_tokens (name, token_hash, token_prefix, created_at, revoked) VALUES (?, ?, ?, ?, 0)",
                ("match", "match-hash", bearer[:8], "2026-01-01T00:00:00Z"),
            )
            conn.execute(
                "INSERT INTO api_tokens (name, token_hash, token_prefix, created_at, revoked) VALUES (?, ?, ?, ?, 1)",
                ("revoked-match", "revoked-hash", bearer[:8], "2026-01-01T00:00:00Z"),
            )

        def fake_check_password_hash(stored_hash, presented_token):
            checked_hashes.append(stored_hash)
            assert presented_token == bearer
            return stored_hash == "match-hash"

        monkeypatch.setattr("app.storage.tokens.check_password_hash", fake_check_password_hash)

        token_info = storage.validate_api_token(bearer)

        assert token_info is not None
        assert token_info["name"] == "match"
        assert checked_hashes == ["match-hash"]

    def test_token_validation_throttles_recent_last_used_writes(self, storage, monkeypatch):
        """A frequently used token remains valid without writing last_used_at every request."""
        bearer = "dsk_throt1"
        previous_last_used = "2026-01-01T00:00:30Z"
        with sqlite3.connect(storage.db_path) as conn:
            conn.execute(
                "INSERT INTO api_tokens (name, token_hash, token_prefix, created_at, last_used_at, revoked) "
                "VALUES (?, ?, ?, ?, ?, 0)",
                (
                    "recent",
                    generate_password_hash(bearer),
                    bearer[:8],
                    "2026-01-01T00:00:00Z",
                    previous_last_used,
                ),
            )

        monkeypatch.setattr("app.storage.tokens.utc_now", lambda: "2026-01-01T00:01:00Z")

        token_info = storage.validate_api_token(bearer)

        assert token_info is not None
        with sqlite3.connect(storage.db_path) as conn:
            last_used_at = conn.execute(
                "SELECT last_used_at FROM api_tokens WHERE token_prefix = ?", (bearer[:8],)
            ).fetchone()[0]
        assert last_used_at == previous_last_used

    def test_token_validation_updates_stale_last_used(self, storage, monkeypatch):
        """last_used_at still refreshes after the throttle window."""
        bearer = "dsk_stale1"
        with sqlite3.connect(storage.db_path) as conn:
            conn.execute(
                "INSERT INTO api_tokens (name, token_hash, token_prefix, created_at, last_used_at, revoked) "
                "VALUES (?, ?, ?, ?, ?, 0)",
                (
                    "stale",
                    generate_password_hash(bearer),
                    bearer[:8],
                    "2026-01-01T00:00:00Z",
                    "2026-01-01T00:00:00Z",
                ),
            )

        monkeypatch.setattr("app.storage.tokens.utc_now", lambda: "2026-01-01T00:01:01Z")

        assert storage.validate_api_token(bearer) is not None
        with sqlite3.connect(storage.db_path) as conn:
            last_used_at = conn.execute(
                "SELECT last_used_at FROM api_tokens WHERE token_prefix = ?", (bearer[:8],)
            ).fetchone()[0]
        assert last_used_at == "2026-01-01T00:01:01Z"

    def test_revoked_token_rejected(self, auth_client_with_storage):
        """A revoked token is no longer accepted."""
        self._login(auth_client_with_storage)
        resp = auth_client_with_storage.post(
            "/api/tokens",
            data=json.dumps({"name": "to-revoke"}),
            content_type="application/json",
        )
        token = resp.get_json()["token"]
        token_id = resp.get_json()["id"]

        # Revoke it
        resp = auth_client_with_storage.delete(f"/api/tokens/{token_id}")
        assert resp.status_code == 200

        # Log out so session doesn't mask the token check
        auth_client_with_storage.post("/logout")

        # Try to use the revoked token
        resp = auth_client_with_storage.get(
            "/api/snapshots",
            headers={"Authorization": f"Bearer {token}"},
        )
        assert resp.status_code == 401

    def test_token_list_shows_prefix_not_hash(self, auth_client_with_storage):
        """Token list returns prefix, not the hash."""
        self._login(auth_client_with_storage)
        auth_client_with_storage.post(
            "/api/tokens",
            data=json.dumps({"name": "list-test"}),
            content_type="application/json",
        )
        resp = auth_client_with_storage.get("/api/tokens")
        assert resp.status_code == 200
        tokens = resp.get_json()["tokens"]
        assert len(tokens) >= 1
        for tk in tokens:
            assert "token_hash" not in tk
            assert tk["token_prefix"].startswith("dsk_")

    def test_token_cannot_change_config(self, auth_client_with_storage, auth_config):
        original_language = auth_config.get("language")
        original_password = auth_config.get("admin_password")
        self._login(auth_client_with_storage)
        resp = auth_client_with_storage.post(
            "/api/tokens",
            json={"name": "config-attempt"},
        )
        token = resp.get_json()["token"]
        auth_client_with_storage.post("/logout")

        resp = auth_client_with_storage.post(
            "/api/config",
            json={"language": "de", "admin_password": "attacker-password"},
            headers={"Authorization": f"Bearer {token}"},
        )

        assert resp.status_code == 403
        assert auth_config.get("language") == original_language
        assert auth_config.get("admin_password") == original_password


def test_setup_page_needs_sign_in_once_a_password_exists(make_app, tmp_path):
    config = ConfigManager(str(tmp_path / "data"))
    config.save({"admin_password": "secret123", "language": "en"})
    client = make_app(config_manager=config, environ={}).test_client()

    response = client.get("/setup?lang=de")

    assert response.status_code == 302
    assert "/login" in response.headers["Location"]
    assert config.get("language") == "en"
    _login(client)
    assert client.get("/setup?lang=de").status_code == 200
    assert config.get("language") == "de"
