"""Shared utility functions for modem drivers.

These helpers are duplicated across many drivers. Centralising them here
ensures consistent parsing behaviour and makes future changes propagate
automatically.
"""

import hashlib
import logging
import ssl

import requests
from requests.adapters import HTTPAdapter


def pbkdf2_sha256(key_material: bytes, salt: bytes, *, length: int = 16, iterations: int = 1000) -> bytes:
    """Derive PBKDF2-HMAC-SHA256 bytes.

    Args:
        key_material: Password or other secret bytes to derive from.
        salt: Salt bytes used for the derivation.
        length: Derived key length in bytes.
        iterations: PBKDF2 iteration count.
    """
    return hashlib.pbkdf2_hmac("sha256", key_material, salt, iterations, dklen=length)


def is_auth_error(exc: Exception) -> bool:
    """Whether a request failed with an HTTP 401 or 403 error."""
    return isinstance(exc, requests.HTTPError) and getattr(exc.response, "status_code", None) in {401, 403}


def request_error_summary(exc: Exception) -> str:
    """Error type and HTTP status only; request error texts can carry URLs, credentials and page fragments."""
    status = getattr(getattr(exc, "response", None), "status_code", None)
    return f"{type(exc).__name__} (HTTP {status})" if status else type(exc).__name__


def error_text(exc: Exception) -> str:
    """``request_error_summary`` for request errors; any other error keeps its own message."""
    return request_error_summary(exc) if isinstance(exc, requests.RequestException) else str(exc)


def fetch_failed(logger: logging.Logger, raise_on_error: bool, message: str, exc: Exception | None = None) -> dict:
    """Raise ``message`` as ``RuntimeError`` in strict mode, else log it and return an empty payload."""
    if raise_on_error and exc is not None:
        raise RuntimeError(message) from exc
    if raise_on_error:
        raise RuntimeError(message)
    logger.warning("%s", message)
    return {}


# ---------------------------------------------------------------------------
# TLS adapters for modems with legacy/weak certificates
# ---------------------------------------------------------------------------

def make_legacy_tls_adapter(
    sec_level: int = 1,
    *,
    legacy_server_connect: bool = False,
    minimum_supported_version: bool = False,
) -> HTTPAdapter:
    """Create an HTTPS adapter that accepts weak modem certificates.

    Many cable modems ship with self-signed certificates using short RSA/DH
    keys that modern OpenSSL (3.x) rejects at the default security level.
    This factory returns an adapter that lowers the security level just
    enough for the modem's TLS stack.

    Args:
        sec_level: OpenSSL security level (0 for CM8200A, 1 for others).
        legacy_server_connect: Allow servers without RFC 5746 secure
            renegotiation (``ssl.OP_LEGACY_SERVER_CONNECT``, when available).
        minimum_supported_version: Allow the oldest TLS version the local
            OpenSSL supports (old SURFboard firmware speaks only TLS 1.0/1.1).
    """
    return _LegacyTLSAdapter(
        sec_level=sec_level,
        legacy_server_connect=legacy_server_connect,
        minimum_supported_version=minimum_supported_version,
    )


class _LegacyTLSAdapter(HTTPAdapter):
    """HTTPS adapter for modems with weak TLS configurations."""

    def __init__(
        self,
        sec_level: int = 1,
        *,
        legacy_server_connect: bool = False,
        minimum_supported_version: bool = False,
        **kwargs,
    ):
        self._sec_level = sec_level
        self._legacy_server_connect = legacy_server_connect
        self._minimum_supported_version = minimum_supported_version
        super().__init__(**kwargs)

    def init_poolmanager(self, *args, **kwargs):
        from urllib3.util.ssl_ import create_urllib3_context
        ctx = create_urllib3_context()
        ctx.check_hostname = False
        ctx.verify_mode = ssl.CERT_NONE
        if self._legacy_server_connect and hasattr(ssl, "OP_LEGACY_SERVER_CONNECT"):
            ctx.options |= ssl.OP_LEGACY_SERVER_CONNECT
        if self._minimum_supported_version:
            ctx.minimum_version = ssl.TLSVersion.MINIMUM_SUPPORTED
        ctx.set_ciphers(f"DEFAULT:@SECLEVEL={self._sec_level}")
        kwargs["ssl_context"] = ctx
        super().init_poolmanager(*args, **kwargs)
