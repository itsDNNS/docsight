"""Smokeping module routes."""

from app.runtime import current_runtime
import logging
from urllib.parse import quote, urlparse

import requests as _requests

from flask import Blueprint, jsonify, make_response

from app.web_auth import require_auth

log = logging.getLogger("docsis.web")

bp = Blueprint("smokeping_module", __name__)


SMOKEPING_TIMESPANS = {
    "3h": "last_10800",
    "30h": "last_108000",
    "10d": "last_864000",
    "1y": "last_31104000",
}
_MAX_GRAPH_BYTES = 5 * 1024 * 1024


# ── Smokeping ──

@bp.route("/api/smokeping/targets")
@require_auth
def api_smokeping_targets():
    """Return list of configured Smokeping targets."""
    _config_manager = current_runtime().config_manager
    if not _config_manager.is_smokeping_configured():
        return jsonify([])
    raw = _config_manager.get("smokeping_targets", "")
    targets = [t.strip() for t in raw.split(",") if t.strip()]
    return jsonify(targets)


@bp.route("/api/smokeping/graph/<path:target>/<timespan>")
@require_auth
def api_smokeping_graph(target, timespan):
    """Proxy a Smokeping graph PNG."""
    _config_manager = current_runtime().config_manager
    if not _config_manager.is_smokeping_configured():
        return jsonify({"error": "Smokeping not configured"}), 404

    timespan_code = SMOKEPING_TIMESPANS.get(timespan)
    if not timespan_code:
        return jsonify({"error": "Invalid timespan"}), 400

    configured = [t.strip() for t in _config_manager.get("smokeping_targets", "").split(",")]
    if target not in configured:
        return jsonify({"error": "Unknown target"}), 404

    if ".." in target or "/" in target or "\\" in target:
        return jsonify({"error": "Invalid target"}), 400

    base_url = _config_manager.get("smokeping_url", "").strip().rstrip("/")
    parsed = urlparse(base_url)
    if parsed.scheme not in {"http", "https"} or not parsed.netloc:
        return jsonify({"error": "Invalid Smokeping URL"}), 400
    cache_url = f"{base_url}/cache/{quote(target.replace('.', '/'))}_{timespan_code}.png"

    content = bytearray()
    try:
        # Always trigger CGI to regenerate cache with fresh data; its page itself is not read.
        _requests.get(f"{base_url}/", params={"target": target}, timeout=10, allow_redirects=False, stream=True).close()
        with _requests.get(cache_url, timeout=10, allow_redirects=False, stream=True) as r:
            r.raise_for_status()
            for chunk in r.iter_content(64 * 1024):
                content += chunk
                if len(content) > _MAX_GRAPH_BYTES:
                    return jsonify({"error": "Smokeping graph too large"}), 502
    except Exception as e:
        log.warning("Smokeping proxy failed for %s/%s: %s", target, timespan, e)
        return jsonify({"error": "Failed to fetch graph"}), 502

    if not content.startswith(b"\x89PNG\r\n\x1a\n"):
        return jsonify({"error": "Invalid image response from Smokeping"}), 502

    resp = make_response(bytes(content))
    resp.headers["Content-Type"] = "image/png"
    resp.headers["X-Content-Type-Options"] = "nosniff"
    resp.headers["Cache-Control"] = "private, max-age=60"
    return resp
