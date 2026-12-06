"""PWA Web Push notification regression coverage."""

from __future__ import annotations

import json
from pathlib import Path
from unittest.mock import MagicMock, patch

import pytest
import requests

from app.config import ConfigManager, PASSWORD_MASK
from app.notifier import NotificationDispatcher, WebPushChannel, WebPushException
from app.storage import SnapshotStorage

from app.runtime import current_runtime


ROOT = Path(__file__).resolve().parents[1]
SETTINGS_TEMPLATE = ROOT / "app" / "templates" / "settings" / "notifications.html"
SETTINGS_JS = ROOT / "app" / "static" / "js" / "settings" / "notifications.js"


VALID_SUBSCRIPTION = {
    "endpoint": "https://push.example.test/send/abc123",
    "expirationTime": None,
    "keys": {"p256dh": "public-client-key", "auth": "auth-secret"},
}


def make_storage(tmp_path: Path) -> SnapshotStorage:
    return SnapshotStorage(str(tmp_path / "docsight.db"), max_days=7)


def make_config(tmp_path: Path, **overrides) -> ConfigManager:
    cfg = ConfigManager(str(tmp_path / "config"))
    data = {
        "notify_pwa_push_enabled": True,
        "notify_pwa_push_vapid_public_key": "BEl0-public-key",
        "notify_pwa_push_vapid_private_key": "private-vapid-key",
        "notify_pwa_push_vapid_subject": "mailto:admin@example.test",
        "notify_min_severity": "warning",
        "notify_cooldown": 3600,
        "notify_cooldowns": "{}",
    }
    data.update(overrides)
    cfg.save(data)
    return cfg


def test_pwa_push_subscription_storage_upserts_lists_and_deletes(tmp_path):
    storage = make_storage(tmp_path)

    created = storage.upsert_pwa_push_subscription(VALID_SUBSCRIPTION, user_agent="Firefox")
    updated = storage.upsert_pwa_push_subscription(
        {**VALID_SUBSCRIPTION, "keys": {"p256dh": "updated", "auth": "auth-secret"}},
        user_agent="Firefox Updated",
    )

    assert created["endpoint"] == VALID_SUBSCRIPTION["endpoint"]
    assert updated["id"] == created["id"]
    subscriptions = storage.list_pwa_push_subscriptions()
    assert len(subscriptions) == 1
    assert subscriptions[0]["subscription"]["keys"]["p256dh"] == "updated"
    assert subscriptions[0]["user_agent"] == "Firefox Updated"

    assert storage.delete_pwa_push_subscription(VALID_SUBSCRIPTION["endpoint"]) is True
    assert storage.list_pwa_push_subscriptions() == []


def test_pwa_push_status_endpoint_exposes_public_key_without_private_key(tmp_path, route_app):
    storage = make_storage(tmp_path)
    storage.upsert_pwa_push_subscription(VALID_SUBSCRIPTION, user_agent="Firefox")
    cfg = make_config(tmp_path)
    current_runtime().storage = storage
    current_runtime().config_manager = cfg

    resp = route_app.test_client().get("/api/notifications/pwa/status")

    assert resp.status_code == 200
    data = resp.get_json()
    assert data == {
        "enabled": True,
        "configured": True,
        "public_key": "BEl0-public-key",
        "subscription_count": 1,
    }
    assert "private" not in json.dumps(data).lower()
    assert "private-vapid-key" not in json.dumps(data)


@pytest.fixture
def push_api(tmp_path, route_app):
    storage = make_storage(tmp_path)
    current_runtime().storage = storage
    current_runtime().config_manager = make_config(tmp_path)
    return route_app.test_client(), storage


def test_pwa_push_subscribe_and_unsubscribe_api(push_api):
    client, storage = push_api
    subscribed = client.post("/api/notifications/pwa/subscribe", json={"subscription": VALID_SUBSCRIPTION})
    assert subscribed.status_code == 200
    assert subscribed.get_json()["success"] is True
    assert storage.count_pwa_push_subscriptions() == 1

    unsubscribed = client.post(
        "/api/notifications/pwa/unsubscribe",
        json={"endpoint": VALID_SUBSCRIPTION["endpoint"]},
    )
    assert unsubscribed.status_code == 200
    assert unsubscribed.get_json()["success"] is True
    assert storage.count_pwa_push_subscriptions() == 0


_SUBSCRIBE, _INVALID = "subscribe", "Invalid Web Push subscription"
_UNSUBSCRIBE, _NO_ENDPOINT = "unsubscribe", "Subscription endpoint is required"


@pytest.mark.parametrize(("route", "payload", "error"), [
    (_SUBSCRIBE, {"endpoint": "missing keys"}, _INVALID),
    (_SUBSCRIBE, {"subscription": "text"}, _INVALID),
    (_SUBSCRIBE, [VALID_SUBSCRIPTION], _INVALID),
    (_SUBSCRIBE, {"subscription": {**VALID_SUBSCRIPTION, "endpoint": " "}}, _INVALID),
    (_SUBSCRIBE, {"subscription": {**VALID_SUBSCRIPTION, "endpoint": "http://push.example.test/send/abc123"}}, _INVALID),
    (_SUBSCRIBE, {"subscription": {**VALID_SUBSCRIPTION, "endpoint": "https://"}}, _INVALID),
    (_SUBSCRIBE, {"subscription": {**VALID_SUBSCRIPTION, "keys": "text"}}, _INVALID),
    (_SUBSCRIBE, {"subscription": {**VALID_SUBSCRIPTION, "keys": {"p256dh": "public-client-key"}}}, _INVALID),
    (_UNSUBSCRIBE, {}, _NO_ENDPOINT),
    (_UNSUBSCRIBE, {"subscription": "text"}, _NO_ENDPOINT),
    (_UNSUBSCRIBE, [VALID_SUBSCRIPTION], _NO_ENDPOINT),
], ids=["no-keys", "not-an-object", "array-body", "blank-endpoint", "http-endpoint", "no-host", "keys-not-an-object",
        "no-auth-key", "unsubscribe-no-endpoint", "unsubscribe-not-an-object", "unsubscribe-array-body"])
def test_pwa_push_routes_reject_an_invalid_subscription(push_api, route, payload, error):
    client, storage = push_api
    resp = client.post(f"/api/notifications/pwa/{route}", json=payload)
    assert (resp.status_code, resp.get_json(), resp.content_type) == (
        400, {"success": False, "error": error}, "application/json"
    )
    assert storage.count_pwa_push_subscriptions() == 0


def test_config_masks_pwa_vapid_private_key(tmp_path):
    cfg = make_config(tmp_path)

    masked = cfg.get_all(mask_secrets=True)

    assert masked["notify_pwa_push_vapid_private_key"] == PASSWORD_MASK
    assert cfg.get("notify_pwa_push_vapid_private_key") == "private-vapid-key"


def test_web_push_channel_sends_safe_payload_to_all_subscriptions(tmp_path):
    storage = make_storage(tmp_path)
    storage.upsert_pwa_push_subscription(VALID_SUBSCRIPTION, user_agent="Firefox")
    channel = WebPushChannel(
        storage=storage,
        vapid_private_key="private-vapid-key",
        vapid_subject="mailto:admin@example.test",
    )

    with patch("app.notifier.webpush") as mock_webpush:
        assert channel.send({
            "severity": "critical",
            "event_type": "snr_change",
            "timestamp": "2026-05-22T10:00:00Z",
            "message": "SNR dropped",
            "details": {"secret_marker": "DO-NOT-PUSH", "threshold": 33.0},
        }) is True

    assert mock_webpush.call_count == 1
    call = mock_webpush.call_args.kwargs
    assert call["subscription_info"] == VALID_SUBSCRIPTION
    pushed = json.loads(call["data"])
    assert pushed["title"] == "DOCSight critical: Snr Change"
    assert pushed["body"] == "SNR dropped"
    assert pushed["url"] == "/?source=pwa#events"
    assert "DO-NOT-PUSH" not in call["data"]
    assert "threshold" not in call["data"]


@pytest.mark.parametrize("error, last_error, kept", [
    (WebPushException("gone", response=MagicMock(status_code=410)), "expired:410", 0),
    (WebPushException("rejected"), "HTTP unknown", 1),
    (requests.ConnectionError("offline"), "ConnectionError", 1),
])
def test_web_push_channel_removes_only_expired_subscriptions(tmp_path, error, last_error, kept):
    storage = make_storage(tmp_path)
    storage.upsert_pwa_push_subscription(VALID_SUBSCRIPTION, user_agent="Firefox")
    channel = WebPushChannel(storage, "private-vapid-key", "mailto:admin@example.test")

    with patch("app.notifier.webpush", side_effect=error):
        assert channel.send({"severity": "warning", "event_type": "test", "message": "Test"}) is False

    assert channel._last_error == last_error
    assert len(storage.list_pwa_push_subscriptions()) == kept


def test_settings_exposes_explicit_pwa_push_controls_without_auto_permission_prompt():
    template = SETTINGS_TEMPLATE.read_text(encoding="utf-8")
    js = SETTINGS_JS.read_text(encoding="utf-8")

    for needle in [
        'id="pwa-push-card"',
        'id="notify_pwa_push_enabled"',
        'id="notify_pwa_push_vapid_public_key"',
        'id="notify_pwa_push_vapid_private_key"',
        'id="notify_pwa_push_vapid_subject"',
        'id="pwa-push-status"',
        'data-action="subscribePwaPush"',
        'data-action="unsubscribePwaPush"',
    ]:
        assert needle in template
    assert 'data-saved-secret="true"' in template
    assert "function subscribePwaPush()" in js
    assert "function unsubscribePwaPush()" in js
    assert "refreshPwaPushStatus();" in js
    assert "pushManager.getSubscription()" in js
    assert "T.notify_pwa_push_not_subscribed" in js
    assert "Notification.requestPermission()" in js
    assert js.index("function subscribePwaPush()") < js.index("Notification.requestPermission()")
    for path in (
        "/api/notifications/pwa/status",
        "/api/notifications/pwa/subscribe",
        "/api/notifications/pwa/unsubscribe",
    ):
        assert f"docsightUrl('{path}')" in js


def test_dispatcher_adds_pwa_channel_and_reuses_severity_and_cooldown_controls(tmp_path):
    storage = make_storage(tmp_path)
    storage.upsert_pwa_push_subscription(VALID_SUBSCRIPTION, user_agent="Firefox")
    cfg = make_config(
        tmp_path,
        notify_min_severity="warning",
        notify_cooldowns=json.dumps({"disabled_event": 0}),
    )
    dispatcher = NotificationDispatcher(cfg, storage=storage)

    with patch("app.notifier.webpush") as mock_webpush:
        dispatcher.dispatch([
            {"timestamp": "2026-05-22T10:00:00Z", "severity": "info", "event_type": "low_info", "message": "Below", "details": {}},
            {"timestamp": "2026-05-22T10:00:01Z", "severity": "warning", "event_type": "disabled_event", "message": "Disabled", "details": {}},
            {"timestamp": "2026-05-22T10:00:02Z", "severity": "warning", "event_type": "signal_warning", "message": "Sent", "details": {}},
        ])
        dispatcher.dispatch([
            {"timestamp": "2026-05-22T10:00:03Z", "severity": "warning", "event_type": "signal_warning", "message": "Suppressed", "details": {}},
        ])

    assert mock_webpush.call_count == 1
    sent = json.loads(mock_webpush.call_args.kwargs["data"])
    assert sent["body"] == "Sent"



def _b64(raw: bytes) -> str:
    import base64
    return base64.urlsafe_b64encode(raw).rstrip(b"=").decode()


_PUBLIC_ADDRINFO = [(2, 1, 6, "", ("93.184.216.34", 443))]


@pytest.fixture
def public_dns():
    with patch("app.notifier.socket.getaddrinfo", return_value=_PUBLIC_ADDRINFO) as resolve:
        yield resolve


def _push_subscription(endpoint):
    from cryptography.hazmat.primitives import serialization
    from cryptography.hazmat.primitives.asymmetric import ec

    subscriber = ec.generate_private_key(ec.SECP256R1()).public_key().public_bytes(
        serialization.Encoding.X962, serialization.PublicFormat.UncompressedPoint)
    vapid = ec.generate_private_key(ec.SECP256R1())
    return (
        {"endpoint": endpoint, "keys": {"p256dh": _b64(subscriber), "auth": _b64(b"0" * 16)}},
        _b64(vapid.private_numbers().private_value.to_bytes(32, "big")),
    )


@pytest.mark.parametrize("address", [
    "127.0.0.1", "10.0.0.5", "192.168.1.1", "169.254.169.254", "100.64.0.1", "0.0.0.0", "224.0.0.1",
    "::1", "fe80::1%eth0", "fd00::1", "::ffff:127.0.0.1",
])
def test_web_push_refuses_endpoints_that_resolve_to_non_public_addresses(address):
    from app.notifier import webpush

    subscription, vapid_private = _push_subscription("https://push.example.test/x")
    with patch("app.notifier.socket.getaddrinfo", return_value=[*_PUBLIC_ADDRINFO, (10, 1, 6, "", (address, 443))]), \
            patch("app.notifier.requests.post") as post:
        with pytest.raises(WebPushException, match="non-public address"):
            webpush(subscription_info=subscription, data="x", vapid_private_key=vapid_private,
                    vapid_claims={"sub": "mailto:a@example.test"})
    post.assert_not_called()


@pytest.mark.parametrize(("endpoint", "error"), [
    ("https://push.invalid/x", "cannot be resolved"),
    ("http://push.example.test/x", "must be an HTTPS URL"),
    ("https:///x", "must be an HTTPS URL"),
], ids=["unresolvable", "plain-http", "no-host"])
def test_web_push_refuses_unusable_endpoints(endpoint, error):
    import socket

    from app.notifier import webpush

    subscription, vapid_private = _push_subscription(endpoint)
    with patch("app.notifier.socket.getaddrinfo", side_effect=socket.gaierror("no such host")), \
            patch("app.notifier.requests.post") as post:
        with pytest.raises(WebPushException, match=error):
            webpush(subscription_info=subscription, data="x", vapid_private_key=vapid_private,
                    vapid_claims={"sub": "mailto:a@example.test"})
    post.assert_not_called()


@pytest.mark.parametrize("endpoint", [
    "https://127.0.0.1/push",
    "https://10.1.2.3/push",
    "https://192.168.178.1:8443/push",
    "https://169.254.169.254/latest",
    "https://[::1]/push",
    "https://[fd00::1]/push",
    "https://localhost/push",
    "https://LOCALHOST./push",
    "https://printer.local/push",
    "https://push.example.test/" + "a" * 2048,
], ids=["loopback", "private-10", "private-192", "link-local", "ipv6-loopback", "ipv6-ula", "localhost",
        "localhost-fqdn", "mdns", "too-long"])
def test_pwa_push_storage_rejects_local_endpoints(tmp_path, endpoint):
    storage = make_storage(tmp_path)
    with pytest.raises(ValueError):
        storage.upsert_pwa_push_subscription({**VALID_SUBSCRIPTION, "endpoint": endpoint})
    assert storage.count_pwa_push_subscriptions() == 0


@pytest.mark.parametrize(("expiration", "stored"), [
    (1767225600000, 1767225600000), (float("nan"), None), (float("inf"), None), (10**400, None), (True, None),
], ids=["timestamp", "nan", "infinity", "huge", "bool"])
def test_pwa_push_storage_keeps_only_known_subscription_fields(tmp_path, expiration, stored):
    storage = make_storage(tmp_path)
    storage.upsert_pwa_push_subscription({
        **VALID_SUBSCRIPTION,
        "expirationTime": expiration,
        "keys": {**VALID_SUBSCRIPTION["keys"], "extra": "x"},
        "headers": {"X-Injected": "1"},
        "padding": "x" * 10000,
    })
    assert storage.list_pwa_push_subscriptions()[0]["subscription"] == {
        "endpoint": VALID_SUBSCRIPTION["endpoint"],
        "expirationTime": stored,
        "keys": VALID_SUBSCRIPTION["keys"],
    }


@pytest.mark.usefixtures("public_dns")
def test_web_push_encrypts_for_the_subscriber_and_signs_with_vapid():
    """A real round trip: the subscriber's key decrypts the body, the VAPID key verifies the header."""
    import base64
    import os

    import http_ece
    from cryptography.hazmat.primitives import serialization
    from cryptography.hazmat.primitives.asymmetric import ec
    from py_vapid import Vapid02

    from app.notifier import webpush

    subscriber = ec.generate_private_key(ec.SECP256R1())
    subscriber_public = subscriber.public_key().public_bytes(
        serialization.Encoding.X962, serialization.PublicFormat.UncompressedPoint)
    auth = os.urandom(16)
    vapid = ec.generate_private_key(ec.SECP256R1())
    vapid_private = _b64(vapid.private_numbers().private_value.to_bytes(32, "big"))
    vapid_public = _b64(vapid.public_key().public_bytes(
        serialization.Encoding.X962, serialization.PublicFormat.UncompressedPoint))
    subscription = {
        "endpoint": "https://push.example.test/send/abc123",
        "keys": {"p256dh": _b64(subscriber_public), "auth": _b64(auth)},
    }

    with patch("app.notifier.requests.post", return_value=MagicMock(status_code=201)) as post:
        webpush(subscription_info=subscription, data='{"title":"T"}',
                vapid_private_key=vapid_private, vapid_claims={"sub": "mailto:admin@example.test"})

    endpoint, kwargs = post.call_args.args[0], post.call_args.kwargs
    assert endpoint == subscription["endpoint"]
    assert http_ece.decrypt(kwargs["data"], private_key=subscriber, auth_secret=auth, version="aes128gcm") == b'{"title":"T"}'
    headers = kwargs["headers"]
    assert headers["Content-Encoding"] == "aes128gcm"
    assert headers["TTL"] == "0"
    assert kwargs["timeout"] == 10
    assert kwargs["allow_redirects"] is False
    authorization = headers["Authorization"]
    assert f",k={vapid_public}" in authorization
    assert Vapid02.verify(authorization)
    token = authorization.split("t=", 1)[1].split(",", 1)[0]
    claims = json.loads(base64.urlsafe_b64decode(token.split(".")[1] + "=="))
    assert claims["aud"] == "https://push.example.test"
    assert claims["sub"] == "mailto:admin@example.test"


@pytest.mark.usefixtures("public_dns")
def test_web_push_raises_with_the_response_when_the_service_refuses():
    import pytest
    from app.notifier import WebPushException, webpush
    from cryptography.hazmat.primitives import serialization
    from cryptography.hazmat.primitives.asymmetric import ec

    subscriber = ec.generate_private_key(ec.SECP256R1()).public_key().public_bytes(
        serialization.Encoding.X962, serialization.PublicFormat.UncompressedPoint)
    vapid = ec.generate_private_key(ec.SECP256R1())
    subscription = {"endpoint": "https://push.example.test/x", "keys": {"p256dh": _b64(subscriber), "auth": _b64(b"0" * 16)}}
    gone = MagicMock(status_code=410)
    with patch("app.notifier.requests.post", return_value=gone):
        with pytest.raises(WebPushException) as raised:
            webpush(subscription_info=subscription, data="x",
                    vapid_private_key=_b64(vapid.private_numbers().private_value.to_bytes(32, "big")),
                    vapid_claims={"sub": "mailto:a@example.test"})
    assert raised.value.response is gone
