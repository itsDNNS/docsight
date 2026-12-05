"""Notification dispatcher -- routes events to external channels (webhook, etc.)."""

from __future__ import annotations

import base64
import ipaddress
import json
import logging
import re
import socket
import threading
import time
from urllib.parse import quote, urlsplit

import http_ece
import requests
from cryptography.hazmat.primitives.asymmetric import ec
from py_vapid import Vapid

from .types import EventDict, NotificationPayload, NotificationTestResult
from .tz import utc_now

log = logging.getLogger("docsis.notifier")


class WebPushException(Exception):
    """A push service rejected a message; ``response`` carries its status."""

    def __init__(self, message, response=None):
        super().__init__(message)
        self.response = response


def _urlsafe_b64decode(value):
    value = value.encode() if isinstance(value, str) else value
    return base64.urlsafe_b64decode(value + b"=" * (-len(value) % 4))


def _require_public_endpoint(url):
    """Raise unless the push endpoint is HTTPS and every address its host resolves to is public."""
    if url.scheme != "https" or not url.hostname:
        raise WebPushException("Push endpoint must be an HTTPS URL")
    try:
        infos = socket.getaddrinfo(url.hostname, url.port or 443, proto=socket.IPPROTO_TCP)
    except (OSError, UnicodeError, ValueError):
        raise WebPushException("Push endpoint host cannot be resolved") from None
    if not infos:
        raise WebPushException("Push endpoint host cannot be resolved")
    for info in infos:
        ip = ipaddress.ip_address(info[4][0].split("%", 1)[0])
        if not ip.is_global or ip.is_multicast:
            raise WebPushException("Push endpoint resolves to a non-public address")


def webpush(subscription_info, data, vapid_private_key, vapid_claims, timeout=10):
    """Encrypt ``data`` for one browser subscription (RFC 8291) and post it with VAPID (RFC 8292)."""
    endpoint = subscription_info["endpoint"]
    url = urlsplit(endpoint)
    _require_public_endpoint(url)
    keys = subscription_info["keys"]
    body = http_ece.encrypt(
        data.encode(),
        private_key=ec.generate_private_key(ec.SECP256R1()),
        dh=_urlsafe_b64decode(keys["p256dh"]),
        auth_secret=_urlsafe_b64decode(keys["auth"]),
        version="aes128gcm",
    )
    claims = {**vapid_claims, "aud": f"{url.scheme}://{url.netloc}", "exp": int(time.time()) + 12 * 3600}
    headers = Vapid.from_string(private_key=vapid_private_key).sign(claims)
    headers.update({"Content-Encoding": "aes128gcm", "TTL": "0"})
    response = requests.post(endpoint, data=body, headers=headers, timeout=timeout, allow_redirects=False)
    if response.status_code > 202:
        raise WebPushException(f"Push failed: HTTP {response.status_code}", response=response)
    return response

SEVERITY_ORDER = {"info": 0, "warning": 1, "critical": 2}

_DISCORD_URL_RE = re.compile(
    r"https://(?:ptb\.|canary\.)?discord(?:app)?\.com/api(?:/v\d+)?/webhooks/\d+/[\w-]+(?:\?[\w=&]+)?\Z",
    re.IGNORECASE,
)

_DISCORD_EMBED_TITLE_MAX = 256
_DISCORD_EMBED_DESC_MAX = 4096
_DISCORD_EMBED_FIELD_NAME_MAX = 256
_DISCORD_EMBED_FIELD_VALUE_MAX = 1024
_DISCORD_EMBED_FIELDS_MAX = 25
_DISCORD_EMBED_TOTAL_MAX = 6000

DISCORD_SEVERITY_COLORS = {
    "info": 0x3498DB,       # blue
    "warning": 0xF39C12,    # amber
    "critical": 0xE74C3C,   # red
}


def _safe_endpoint_label(url: str) -> str:
    """Return a log-safe endpoint label with scheme, host, and optional port only."""

    try:
        parsed = urlsplit(str(url or ""))
    except ValueError:
        return "webhook endpoint"
    if not parsed.scheme or not parsed.hostname:
        return "webhook endpoint"
    host = parsed.hostname
    if ":" in host and not host.startswith("["):
        host = f"[{host}]"
    try:
        port = parsed.port
    except ValueError:
        port = None
    port_label = f":{port}" if port is not None else ""
    return f"{parsed.scheme}://{host}{port_label}"


class NotificationChannel:
    """Base class for notification channels; send() POSTs the JSON request built by _request()."""

    _last_error = ""

    def _request(self, payload: NotificationPayload) -> tuple[str, object, dict[str, str]]:
        """Return the URL, JSON body and headers for one notification."""
        raise NotImplementedError

    def send(self, payload: NotificationPayload) -> bool:
        """Send a notification payload. Returns True on success.

        Failures are logged with the safe label and the status or exception
        type, never the URL or the exception text.
        """
        try:
            url, body, headers = self._request(payload)
            requests.post(url, json=body, headers=headers, timeout=10).raise_for_status()
        except requests.HTTPError as e:
            self._last_error = f"HTTP {e.response.status_code if e.response is not None else 'unknown'}"
        except Exception as e:
            self._last_error = type(e).__name__
        else:
            self._last_error = ""
            return True
        log.warning("%s POST failed (%s): %s", self._log_name, self._log_label, self._last_error)
        return False


class WebhookChannel(NotificationChannel):
    """HTTP POST webhook — works with ntfy, Discord, Gotify, custom endpoints."""

    _log_name = "Webhook"

    def __init__(self, url, headers=None):
        self._url = url
        self._log_label = _safe_endpoint_label(url)
        self._headers = {"Content-Type": "application/json"}
        if headers:
            self._headers.update(headers)

    def _request(self, payload):
        return self._url, payload, self._headers


class AppriseChannel(NotificationChannel):
    """Apprise API channel using /notify or /notify/{config_key}."""

    _log_name = "Apprise"

    _TYPE_BY_SEVERITY = {
        "info": "info",
        "warning": "warning",
        "critical": "failure",
    }

    def __init__(self, base_url, config_key="", tag="", token=""):
        self._base_url = (base_url or "").rstrip("/")
        self._config_key = (config_key or "").strip()
        self._tag = (tag or "").strip()
        self._token = (token or "").strip()
        self._log_label = "Apprise API"

    @staticmethod
    def _format_body(payload: NotificationPayload) -> str:
        message = str(payload.get("message", ""))
        details = payload.get("details") or {}
        if not details:
            return message

        lines = []
        for key, value in details.items():
            if isinstance(value, (dict, list)):
                value = json.dumps(value, default=str)
            lines.append(f"{str(key).replace('_', ' ')}: {value}")
        return f"{message}\n\nDetails:\n" + "\n".join(lines)

    @classmethod
    def _format_payload(cls, payload: NotificationPayload) -> dict[str, object]:
        event_type = str(payload.get("event_type", "unknown"))
        severity = str(payload.get("severity", "info"))
        apprise_payload: dict[str, object] = {
            "title": f"DOCSight: {event_type.replace('_', ' ').title()}",
            "body": cls._format_body(payload),
            "type": cls._TYPE_BY_SEVERITY.get(severity, "info"),
            "format": "text",
        }
        return apprise_payload

    def _notify_url(self) -> str:
        if self._config_key:
            return f"{self._base_url}/notify/{quote(self._config_key, safe='')}"
        return f"{self._base_url}/notify"

    def _request(self, payload):
        apprise_payload = self._format_payload(payload)
        if self._tag:
            apprise_payload["tag"] = self._tag
        headers = {"Content-Type": "application/json"}
        if self._token:
            headers["Authorization"] = f"Bearer {self._token}"
        return self._notify_url(), apprise_payload, headers


class WebPushChannel(NotificationChannel):
    """Browser Web Push channel backed by persisted PWA subscriptions."""

    def __init__(self, storage, vapid_private_key: str, vapid_subject: str):
        self._storage = storage
        self._vapid_private_key = (vapid_private_key or "").strip()
        self._vapid_subject = (vapid_subject or "mailto:admin@example.com").strip()
        self._log_label = "PWA Web Push"

    @staticmethod
    def _notification_url(event_type: str) -> str:
        if event_type == "test":
            return "/?source=pwa#live"
        return "/?source=pwa#events"

    @classmethod
    def _format_payload(cls, payload: NotificationPayload) -> dict[str, object]:
        severity = str(payload.get("severity", "info") or "info")
        event_type = str(payload.get("event_type", "unknown") or "unknown")
        title = f"DOCSight {severity}: {event_type.replace('_', ' ').title()}"
        body = str(payload.get("message", "") or "DOCSight notification")
        return {
            "title": title[:100],
            "body": body[:240],
            "severity": severity,
            "event_type": event_type,
            "timestamp": payload.get("timestamp", utc_now()),
            "url": cls._notification_url(event_type),
        }

    def send(self, payload: NotificationPayload) -> bool:
        if not self._storage or not self._vapid_private_key:
            self._last_error = "Web Push is not configured"
            return False

        subscriptions = self._storage.list_pwa_push_subscriptions()
        if not subscriptions:
            self._last_error = "No browser subscriptions"
            return False

        data = json.dumps(self._format_payload(payload), separators=(",", ":"))
        errors = []
        expired = []
        delivered = 0
        for record in subscriptions:
            subscription = record.get("subscription") or {}
            endpoint = subscription.get("endpoint") or record.get("endpoint") or ""
            try:
                webpush(
                    subscription_info=subscription,
                    data=data,
                    vapid_private_key=self._vapid_private_key,
                    vapid_claims={"sub": self._vapid_subject},
                )
            except WebPushException as exc:
                status = getattr(exc.response, "status_code", "unknown")
                if status in (404, 410) and endpoint:
                    self._storage.delete_pwa_push_subscription(endpoint)
                    expired.append(f"expired:{status}")
                    continue
                errors.append(f"HTTP {status}")
                log.warning("Web Push POST failed (%s): HTTP %s", self._log_label, status)
            except Exception as exc:
                errors.append(type(exc).__name__)
                log.warning("Web Push POST failed (%s): %s", self._log_label, type(exc).__name__)
            else:
                delivered += 1

        if not delivered:
            errors += expired
        # A partial delivery counts as sent, so its cooldown holds; test() still reports the error.
        self._last_error = "; ".join(errors)
        return bool(delivered)


class DiscordWebhookChannel(NotificationChannel):
    """Discord-native webhook channel with rich embed formatting."""

    _log_name = "Discord webhook"

    def __init__(self, url):
        self._url = url
        self._log_label = "Discord webhook"

    @staticmethod
    def _format_embed(payload: NotificationPayload) -> dict[str, object]:
        """Convert a DOCSight notification payload into a Discord embed."""
        severity = payload.get("severity", "info")
        event_type = payload.get("event_type", "unknown")
        message = payload.get("message", "")
        details = payload.get("details") or {}
        timestamp = payload.get("timestamp", utc_now())

        title = f"{severity.upper()}: {event_type.replace('_', ' ').title()}"
        embed = {
            "title": title[:_DISCORD_EMBED_TITLE_MAX],
            "description": message[:_DISCORD_EMBED_DESC_MAX],
            "color": DISCORD_SEVERITY_COLORS.get(severity, 0x95A5A6),
            "timestamp": timestamp,
            "footer": {"text": "DOCSight"},
        }

        footer_text = embed["footer"]["text"]
        total_chars = len(embed["title"]) + len(embed["description"]) + len(footer_text)
        fields = []
        for key, value in details.items():
            if isinstance(value, (dict, list)):
                value = json.dumps(value, default=str)
            name = str(key).replace("_", " ").title().strip()[:_DISCORD_EMBED_FIELD_NAME_MAX] or "-"
            val_str = str(value).strip()[:_DISCORD_EMBED_FIELD_VALUE_MAX] or "-"
            total_chars += len(name) + len(val_str)
            if total_chars > _DISCORD_EMBED_TOTAL_MAX:
                break
            fields.append({
                "name": name,
                "value": val_str,
                "inline": len(val_str) < 40,
            })
            if len(fields) >= _DISCORD_EMBED_FIELDS_MAX:
                break
        if fields:
            embed["fields"] = fields

        return embed

    def _request(self, payload):
        return self._url, {"embeds": [self._format_embed(payload)]}, {"Content-Type": "application/json"}


def is_discord_webhook_url(url: str) -> bool:
    """Check if a URL is a Discord webhook endpoint."""
    return bool(_DISCORD_URL_RE.match(url))


class NotificationDispatcher:
    """Routes events through severity filter and cooldown to notification channels."""

    def __init__(self, config_mgr, storage=None):
        self._config_mgr = config_mgr
        self._storage = storage
        # key -> last_sent_timestamp, where key is either event_type or
        # event_type:severity when a severity-specific cooldown is configured.
        self._cooldown_tracker = {}
        self._lock = threading.Lock()

    def _get_cooldown_overrides(self) -> dict[str, int]:
        try:
            data = json.loads(self._config_mgr.get("notify_cooldowns", "{}"))
        except (json.JSONDecodeError, TypeError):
            return {}
        if not isinstance(data, dict):
            return {}
        return data

    @staticmethod
    def _coerce_cooldown(value, default: int) -> int:
        try:
            return int(value)
        except (ValueError, TypeError):
            return default

    def _get_channels(self) -> list[NotificationChannel]:
        channels = []
        url = self._config_mgr.get("notify_webhook_url")
        if url:
            if is_discord_webhook_url(url):
                channels.append(DiscordWebhookChannel(url))
            else:
                headers = {}
                token = self._config_mgr.get("notify_webhook_token")
                if token:
                    headers["Authorization"] = f"Bearer {token}"
                channels.append(WebhookChannel(url, headers))

        if self._config_mgr.get("notify_apprise_enabled"):
            apprise_url = self._config_mgr.get("notify_apprise_url")
            if apprise_url:
                channels.append(AppriseChannel(
                    apprise_url,
                    config_key=self._config_mgr.get("notify_apprise_key") or "",
                    tag=self._config_mgr.get("notify_apprise_tag") or "",
                    token=self._config_mgr.get("notify_apprise_token") or "",
                ))
        if self._config_mgr.get("notify_pwa_push_enabled") and self._storage:
            vapid_public_key = self._config_mgr.get("notify_pwa_push_vapid_public_key") or ""
            vapid_private_key = self._config_mgr.get("notify_pwa_push_vapid_private_key") or ""
            if vapid_public_key and vapid_private_key:
                channels.append(WebPushChannel(
                    self._storage,
                    vapid_private_key=vapid_private_key,
                    vapid_subject=self._config_mgr.get("notify_pwa_push_vapid_subject"),
                ))
        return channels

    def dispatch(self, events: list[EventDict]) -> None:
        """Send qualifying events to all configured channels."""
        channels = self._get_channels()
        if not channels:
            return
            
        for event in events:
            claim = self._claim(event)
            if claim is None:
                continue
            payload = self._build_payload(event)
            sent = False
            for channel in channels:
                try:
                    if channel.send(payload):
                        sent = True
                except Exception as e:
                    log.warning(
                        "Notification failed (%s): %s",
                        type(channel).__name__, type(e).__name__,
                    )
            if not sent:
                self._release(*claim)

    def _should_send(self, event) -> bool:
        return self._claim(event) is not None

    def _release(self, severity_key: str, claimed_at: float, previous: float | None) -> None:
        """Undo a cooldown claim whose notification reached no channel."""
        with self._lock:
            if self._cooldown_tracker.get(severity_key) != claimed_at:
                return
            if previous is None:
                del self._cooldown_tracker[severity_key]
            else:
                self._cooldown_tracker[severity_key] = previous

    def _claim(self, event) -> tuple[str, float, float | None] | None:
        """Reserve the cooldown slot for ``event``; None when it must not be sent."""
        severity = self._severity(event)
        min_severity = str(self._config_mgr.get("notify_min_severity", "warning") or "warning").lower()
        if SEVERITY_ORDER.get(severity, 0) < SEVERITY_ORDER.get(min_severity, 1):
            return None

        # Cooldown per event_type and severity. Exact event_type:severity
        # overrides take precedence. Legacy event-only overrides still provide
        # the cooldown value for every severity of that event, but non-disabled
        # cooldown tracking remains severity-specific.
        event_type = str(event.get("event_type", "unknown") or "unknown")

        default_cooldown = self._coerce_cooldown(
            self._config_mgr.get("notify_cooldown", 3600),
            3600,
        )

        overrides = self._get_cooldown_overrides()
        severity_key = f"{event_type}:{severity}"
        if severity_key in overrides:
            cooldown = overrides[severity_key]
        else:
            cooldown = overrides.get(event_type, default_cooldown)

        cooldown = self._coerce_cooldown(cooldown, default_cooldown)

        if cooldown == 0:  # 0 = disabled, never send this type/severity
            return None
        with self._lock:
            now = time.time()
            previous = self._cooldown_tracker.get(severity_key)
            if previous is not None and (now - previous) < cooldown:
                return None
            self._cooldown_tracker[severity_key] = now
        return severity_key, now, previous

    @staticmethod
    def _severity(event) -> str:
        return str(event.get("severity") or "info").lower()

    @staticmethod
    def _build_payload(event: EventDict) -> NotificationPayload:
        return {
            "source": "docsight",
            "timestamp": event.get("timestamp", utc_now()),
            "severity": NotificationDispatcher._severity(event),
            "event_type": event.get("event_type", "unknown"),
            "message": event.get("message", ""),
            "details": event.get("details", {}),
        }

    def test(self) -> NotificationTestResult:
        """Send a test notification to all channels. Returns {success, error}."""
        channels = self._get_channels()
        if not channels:
            return {"success": False, "error": "No notification channels configured"}
        payload = {
            "source": "docsight",
            "timestamp": utc_now(),
            "severity": "info",
            "event_type": "test",
            "message": "DOCSight test notification",
            "details": {"test": True},
        }
        errors = []
        for channel in channels:
            try:
                if not channel.send(payload) or channel._last_error:
                    errors.append(f"{type(channel).__name__}: {channel._last_error}")
            except Exception as e:
                log.warning(
                    "Notification test failed for channel %s: %s",
                    type(channel).__name__,
                    type(e).__name__,
                )
                errors.append(f"{type(channel).__name__}: test failed; check server logs")
        if errors:
            return {"success": False, "error": "; ".join(errors)}
        return {"success": True}
