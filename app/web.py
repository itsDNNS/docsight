"""Flask web UI for DOCSight – DOCSIS channel monitoring."""

import functools
import hashlib
import json
import logging
import os
import sqlite3
import time
from dataclasses import dataclass
from datetime import datetime
from collections.abc import Callable
from urllib.parse import urlsplit, urlencode

from flask import current_app, make_response, render_template, request, jsonify, redirect, session, send_from_directory, url_for
from markupsafe import Markup
from zoneinfo import available_timezones

from .config import DEFAULTS, MODULE_SECRET_KEYS, PASSWORD_MASK, POLL_MIN, POLL_MAX
from .analyzer import get_thresholds
from .base_path import normalize_base_path
from . import signal_health_view
from .desktop_runtime import desktop_runtime_payload
from .desktop_runtime_contract import DESKTOP_MODE_ENV
from .gaming_index import compute_gaming_index, missing_gaming_measurements
from .glossary import (
    get_glossary_categories,
    get_glossary_term,
    get_glossary_terms,
    glossary_term_views,
)
from .i18n import get_translations, LANGUAGES, LANG_FLAGS
from .maintainer_notices import coerce_dismissed_notice_ids, get_active_notices, get_notice_center
from .module_contributions import module_static_url
from .response_compression import compress_response
from .modules.bnetz.storage import BnetzStorage
from .modules.speedtest.storage import SpeedtestStorage
from .runtime import core_derived_storage, current_runtime
from .tz import guess_iana_timezone as _guess_iana_timezone, get_tz_name, to_local as _to_local
from .theme_contrast import low_contrast_modes
from .line_status import build_line_status
from .theme_catalog import THEME_PROPERTY, THEME_UNSAFE_VALUE
from .theme_registry import resolve_active_theme
from .web_locale import get_lang, get_setup_lang
from .version import get_app_version
from .web_auth import (
    require_auth, _get_admin_password, _authenticate_login, _get_login_csrf_token, _sync_auth_state,
    _set_first_admin_password, _open_without_password, password_setup_open, password_setup_pending,
)

# Classic HTML forms; login and password setup carry their own token, logging out changes nothing to protect.
_FORM_ENDPOINTS = {"login", "logout", "password_setup"}

_IANA_REGIONS = {"Africa", "America", "Antarctica", "Arctic", "Asia",
                 "Atlantic", "Australia", "Europe", "Indian", "Pacific"}

def _get_iana_timezones():
    """Return sorted list of IANA timezone names (no POSIX abbreviations)."""
    return ["UTC"] + sorted(
        tz for tz in available_timezones()
        if tz.split("/")[0] in _IANA_REGIONS
    )
def _server_tz_info():
    """Return server timezone name and UTC offset in minutes."""
    now = datetime.now().astimezone()
    name = now.strftime("%Z") or time.tzname[0] or "UTC"
    offset_min = int(now.utcoffset().total_seconds() // 60)
    return name, offset_min

log = logging.getLogger("docsis.web")

DESKTOP_PREVIEW_NOTICE_ID = "docsight-desktop-preview-v0"
# Hidden like a notice once the user dismisses it.
ONBOARDING_CHECKLIST_ID = "docsight-onboarding-checklist-v1"
DESKTOP_PREVIEW_DOC_URL = "https://github.com/itsDNNS/docsight/wiki/Windows-Desktop-Preview"


def is_desktop_preview_mode() -> bool:
    """Return True when DOCSight runs as the local Desktop Preview build."""
    return os.environ.get(DESKTOP_MODE_ENV) == "1"


APP_VERSION = get_app_version()


def theme_css_declarations(tokens):
    """Render theme tokens as CSS custom property declarations for a <style> block.

    Values are emitted unescaped so quoted font names stay valid CSS. Theme data can
    come from community modules, so only well-formed custom property names are kept
    and values that could close the declaration, the rule, or the style element are
    dropped.
    """
    if not isinstance(tokens, dict):
        return Markup("")
    declarations = [
        f"{name}: {value};"
        for name, value in tokens.items()
        if isinstance(name, str) and isinstance(value, str)
        and THEME_PROPERTY.match(name) and not THEME_UNSAFE_VALUE.search(value)
    ]
    return Markup("\n        ".join(declarations))


def format_k(value):
    """Format large numbers with k/M suffix: 1200000 -> 1.2M, 132007 -> 132k, 5929 -> 5.9k."""
    try:
        value = int(value)
    except (ValueError, TypeError):
        return str(value)
    if value >= 1000000:
        # Million: 1.2M, 12M
        formatted = f"{value / 1000000:.1f}"
        if formatted.endswith(".0"):
            formatted = formatted[:-2]
        return formatted + "M"
    elif value >= 100000:
        return f"{value // 1000}k"
    elif value >= 1000:
        formatted = f"{value / 1000:.1f}"
        if formatted.endswith(".0"):
            formatted = formatted[:-2]
        return formatted + "k"
    return str(value)


def format_speed_value(value):
    """Format speed value: >= 1000 Mbps -> GBit value."""
    try:
        value = float(value)
    except (ValueError, TypeError):
        return "—"
    if value >= 1000:
        # Convert to GBit: 1094 -> 1.1
        return f"{value / 1000:.1f}"
    else:
        # Keep as Mbps: 544 -> 544
        return str(int(round(value)))


def format_speed_unit(value):
    """Return speed unit: >= 1000 Mbps -> 'GBit/s', else 'MBit/s'."""
    try:
        value = float(value)
    except (ValueError, TypeError):
        return ""
    return "GBit/s" if value >= 1000 else "MBit/s"


def format_uptime(seconds):
    """Format uptime seconds to human-readable string: '3d 12h 5m'."""
    try:
        seconds = int(seconds)
    except (ValueError, TypeError):
        return ""
    if seconds < 0:
        return ""
    days, rem = divmod(seconds, 86400)
    hours, rem = divmod(rem, 3600)
    minutes = rem // 60
    if days > 0:
        return f"{days}d {hours}h {minutes}m"
    if hours > 0:
        return f"{hours}h {minutes}m"
    return f"{minutes}m"


# ── Jinja2 Filters for timestamp display ──

def _jinja_localtime(value):
    """Jinja2 filter: convert UTC timestamp to local display time."""
    if not value or not isinstance(value, str):
        return value
    tz = get_tz_name(current_runtime().config_manager)
    return _to_local(value, tz) if tz else value.rstrip("Z")


def get_storage():
    """Get this application's snapshot storage, if configured."""
    return current_runtime().storage


def get_config_manager():
    """Get this application's configuration manager."""
    return current_runtime().config_manager


def get_modem_collector():
    """Get this application's modem collector, if running."""
    return current_runtime().modem_collector


def get_collectors():
    """Get this application's collectors."""
    return current_runtime().collectors


def get_module_loader():
    """Get the module loader instance."""
    return current_runtime().module_loader


def _get_dismissed_notice_ids():
    """Return locally persisted maintainer notice dismissals."""
    return coerce_dismissed_notice_ids(current_runtime().config_manager.get("dismissed_notice_ids", []))


def get_on_config_changed():
    """Get the config changed callback."""
    return current_runtime().on_config_changed


def get_last_manual_poll():
    """Get the timestamp of the last manual poll."""
    return current_runtime().get_last_manual_poll()


def set_last_manual_poll(value):
    """Set the timestamp of the last manual poll."""
    current_runtime().set_last_manual_poll(value)


def login():
    _sync_auth_state()
    if not _get_admin_password():
        return redirect(url_for("password_setup" if password_setup_pending() else "index"))
    lang = get_lang()
    t = get_translations(lang)
    theme = current_runtime().config_manager.get_theme()
    error = None
    error_key = None
    status = 200
    csrf_token = _get_login_csrf_token()
    if request.method == "POST":
        error_key, status = _authenticate_login()
        if error_key is None:
            return redirect(url_for("index"))
        fallback = (
            "Too many attempts. Try again later."
            if error_key == "login_rate_limited" else "Invalid password"
        )
        error = t.get(error_key, fallback)
    return render_template(
        "login.html", t=t, lang=lang, theme=theme, error=error, csrf_token=csrf_token,
        password_rejected=error_key == "login_failed",
    ), status


def password_setup():
    """Set the first admin password, possible only shortly after DOCSight starts."""
    _sync_auth_state()
    if not password_setup_pending():
        return redirect(url_for("index"))
    # Follow the browser like the setup does, but an anonymous visitor must not change the config.
    lang = get_setup_lang(persist=False)
    t = get_translations(lang)
    theme = current_runtime().config_manager.get_theme()
    error = None
    status = 200
    csrf_token = _get_login_csrf_token()
    if request.method == "POST":
        error_key, status = _set_first_admin_password()
        if error_key is None:
            return redirect(url_for("index"))
        error = t.get(error_key, "Could not set the password")
    return render_template(
        "password_setup.html", t=t, lang=lang, theme=theme, error=error, csrf_token=csrf_token,
        setup_open=password_setup_open(),
    ), status


def logout():
    session.clear()
    response = redirect(url_for("login"))
    # The browser drops its HTTP and back/forward cache copies of signed-in pages; the
    # service worker drops its cached dashboard once the login page loads.
    response.headers["Clear-Site-Data"] = '"cache"'
    return response


def inject_browser_url_bootstrap():
    """Expose only the canonical mount path needed by browser URL sinks."""
    return {
        "browser_url_bootstrap": {
            "basePath": normalize_base_path(request.environ.get("SCRIPT_NAME", "")),
        },
    }


@functools.lru_cache(maxsize=64)
def _cached_low_contrast_modes(canonical_theme_data: str) -> tuple[str, ...]:
    return tuple(low_contrast_modes(json.loads(canonical_theme_data)))


def _theme_low_contrast_modes(theme_data) -> list[str]:
    """The WCAG check runs once per distinct theme data instead of on every render."""
    try:
        canonical = json.dumps(theme_data, sort_keys=True)
    except (TypeError, ValueError):
        return low_contrast_modes(theme_data)
    return list(_cached_low_contrast_modes(canonical))


def inject_auth():
    """Make auth_enabled and module info available in all templates."""
    _config_manager = current_runtime().config_manager
    _module_loader = current_runtime().module_loader
    auth_enabled = bool(_get_admin_password())
    modules = _module_loader.get_enabled_modules() if _module_loader else []
    versions = {mod.id: mod.version for mod in modules}

    active_theme_data, active_theme_id = (
        resolve_active_theme(_config_manager.get("active_theme", ""), _module_loader.get_theme_modules())
        if _module_loader else (None, "")
    )

    # All themes with loaded data (enabled + disabled) for settings gallery
    all_theme_modules = [
        m for m in (_module_loader.get_theme_modules() if _module_loader else [])
        if m.theme_data
    ]
    all_theme_modules.sort(key=lambda mod: (mod.id != active_theme_id, mod.name.casefold()))

    desktop_mode = is_desktop_preview_mode()
    dismissed_notice_ids = _get_dismissed_notice_ids()
    return {
        "auth_enabled": auth_enabled,
        # Deliberately open: everyone who reaches DOCSight can change everything.
        "auth_open_warning": bool(current_app.config.get("DOCSIGHT_AUTH_DISABLED")) and not auth_enabled,
        # The module version in module file URLs lets a module update replace cached copies.
        "module_static_url": lambda module_id, filename, **values: module_static_url(
            module_id, filename, **{**values, "m": versions.get(module_id)}),
        "version": APP_VERSION,
        "update_available": current_runtime().update_checker.latest(),
        "modules": modules,
        "all_theme_modules": all_theme_modules,
        "theme_contrast_warnings": {
            mod.id: modes for mod in all_theme_modules
            if (modes := _theme_low_contrast_modes(mod.theme_data))
        },
        "active_theme_data": active_theme_data,
        "active_theme_id": active_theme_id,
        "theme_explicit": _config_manager.has_stored_value("theme"),
        "desktop_mode": desktop_mode,
        "desktop_preview_doc_url": DESKTOP_PREVIEW_DOC_URL,
        "desktop_preview_notice_id": DESKTOP_PREVIEW_NOTICE_ID,
        "desktop_preview_notice_dismissed": desktop_mode and DESKTOP_PREVIEW_NOTICE_ID in dismissed_notice_ids,
        "notice_center": get_notice_center(dismissed_notice_ids),
        "demo_mode_forced": _config_manager.is_demo_mode_forced(),
    }


def update_state(analysis=None, error=None, poll_interval=None, connection_info=None, device_info=None, speedtest_latest=None, weather_latest=None):
    """Update the shared web state from the main loop (thread-safe)."""
    current_runtime().update_state(
        analysis=analysis,
        error=error,
        poll_interval=poll_interval,
        connection_info=connection_info,
        device_info=device_info,
        speedtest_latest=speedtest_latest,
        weather_latest=weather_latest,
    )


def clear_speedtest_latest():
    """Clear the cached speedtest_latest from state (e.g. after server reset)."""
    current_runtime().clear_speedtest_latest()


def get_state() -> dict[str, object]:
    """Return a snapshot of the shared web state (thread-safe)."""
    return current_runtime().get_state()


def reset_modem_state():
    """Clear modem-specific dashboard state before switching drivers.

    Keeps unrelated collector data like speedtest/weather cache intact so
    the dashboard only drops the modem-derived sections while a new poll
    is starting.
    """
    current_runtime().reset_modem_state()


def service_worker():
    return send_from_directory(current_app.static_folder, "sw.js", mimetype="application/javascript")


def web_app_manifest():
    with open(os.path.join(current_app.static_folder, "manifest.json"), encoding="utf-8") as handle:
        manifest = json.load(handle)
    manifest["id"] = url_for("index")
    response = jsonify(manifest)
    response.mimetype = "application/manifest+json"
    return response


def _build_glossary_context(lang, selected_term_id=None):
    """Build static glossary view data for the app shell."""
    terms = sorted(get_glossary_terms(lang), key=lambda term: term["title"].casefold())
    categories = get_glossary_categories(lang)
    selected_term = get_glossary_term(selected_term_id, lang) if selected_term_id else None
    if not selected_term and terms:
        selected_term = terms[0]
    category_by_id = {category["id"]: category for category in categories}
    term_by_id = {term["id"]: term for term in terms}
    letter_groups: list[tuple[str, list[dict]]] = []
    for term in terms:
        letter = term["title"][:1].upper()
        if not letter_groups or letter_groups[-1][0] != letter:
            letter_groups.append((letter, []))
        letter_groups[-1][1].append(term)
    return {
        "glossary_terms": terms,
        "glossary_categories": categories,
        "glossary_category_by_id": category_by_id,
        "glossary_term_by_id": term_by_id,
        "glossary_letter_groups": letter_groups,
        "glossary_term_views": {term["id"]: glossary_term_views(term) for term in terms},
        "glossary_selected_term": selected_term,
    }


@require_auth
def glossary_page():
    """Compatibility endpoint for existing glossary deep links."""
    lang = get_lang()
    terms = {term["id"] for term in get_glossary_terms(lang)}
    hash_params = {}
    term_id = request.args.get("term", "")
    if term_id in terms:
        hash_params["term"] = term_id
    hash_query = f"?{urlencode(hash_params)}" if hash_params else ""
    return redirect(
        url_for("index", lang=lang, _anchor=f"glossary{hash_query}")
    )


def _onboarding_checklist(config_manager, demo_mode):
    """The overview's "Get more out of DOCSight" checklist after setup, or None.

    Each item reflects the saved configuration and links to its settings section.
    The checklist disappears once every item is done or the user dismisses it,
    and it does not show in demo mode.
    """
    if demo_mode or ONBOARDING_CHECKLIST_ID in _get_dismissed_notice_ids():
        return None
    module_loader = current_runtime().module_loader
    enabled = {module.id for module in (module_loader.get_enabled_modules() if module_loader else [])}
    candidates = [
        ("speedtest", "docsight.speedtest", config_manager.is_speedtest_configured, "sources"),
        ("connection_monitor", "docsight.connection_monitor",
         lambda: bool(config_manager.get("connection_monitor_enabled", False)), "sources"),
        ("notifications", None, config_manager.is_notify_configured, "notifications"),
        ("backup", "docsight.backup", config_manager.is_backup_configured, "data"),
    ]
    items = [
        {"id": item_id, "done": bool(is_done()), "section": section}
        for item_id, module_id, is_done, section in candidates
        if module_id is None or module_id in enabled
    ]
    done = sum(1 for item in items if item["done"])
    if not items or done == len(items):
        return None
    return {"id": ONBOARDING_CHECKLIST_ID, "items": items, "done": done, "total": len(items)}


def _web_link(value):
    """A configured address the browser may link to: http(s) only, else nothing."""
    text = (value or "").strip().rstrip("/")
    try:
        parts = urlsplit(text)
    except ValueError:
        return ""
    return text if parts.scheme in ("http", "https") and parts.netloc else ""


def _shell_nav_context(config_manager):
    """What the shared top navigation needs to know about configured sources."""
    return {
        "bqm_configured": bool(config_manager.is_bqm_configured() or config_manager.get("bqm_url")),
        "smokeping_configured": config_manager.is_smokeping_configured(),
        "smokeping_url": _web_link(config_manager.get("smokeping_url")),
        "speedtest_configured": config_manager.is_speedtest_configured(),
        "gaming_quality_enabled": config_manager.is_gaming_quality_enabled(),
        "segment_utilization_enabled": config_manager.is_segment_utilization_enabled(),
        "is_fritzbox": config_manager.get("modem_type") == "fritzbox",
        "bnetz_enabled": config_manager.is_bnetz_enabled(),
    }


def _modem_poll_status(state, now=None):
    """Where the modem polling stands, for the status line in the settings modem card."""
    if state.get("error"):
        return {"kind": "error", "error": state["error"]}
    last_at = state.get("last_update_at")
    if not last_at:
        return {"kind": "waiting"}
    minutes_ago = max(0, int(((now if now is not None else time.time()) - last_at) // 60))
    interval_minutes = max(1, int(state.get("poll_interval") or 0) // 60)
    return {
        "kind": "ok",
        "minutes_ago": minutes_ago,
        "next_in": max(0, interval_minutes - minutes_ago),
    }


@require_auth
def index():
    _config_manager = current_runtime().config_manager
    _storage = current_runtime().storage
    demo_mode = _config_manager.is_demo_mode()
    if not demo_mode and not _config_manager.is_configured():
        return redirect(url_for("setup"))

    theme = _config_manager.get_theme()
    lang = get_lang()
    t = get_translations(lang)

    isp_name = _config_manager.get("isp_name", "")
    report_customer_name = ""
    report_customer_number = ""
    report_customer_address = ""
    if not demo_mode:
        report_customer_name = _config_manager.get("report_customer_name", "")
        report_customer_number = _config_manager.get("report_customer_number", "")
        report_customer_address = _config_manager.get("report_customer_address", "")
    if demo_mode and not isp_name:
        isp_name = "Vodafone Kabel"
    nav = _shell_nav_context(_config_manager)
    gaming_quality_enabled = nav["gaming_quality_enabled"]
    bnetz_enabled = nav["bnetz_enabled"]
    state = current_runtime().get_state()
    speedtest_latest = state.get("speedtest_latest")
    booked_download = _config_manager.get("booked_download", 0)
    booked_upload = _config_manager.get("booked_upload", 0)
    conn_info = state.get("connection_info") or {}
    # Demo mode: derive booked speeds from connection info if not explicitly set
    if demo_mode:
        if not booked_download:
            booked_download = conn_info.get("max_downstream_kbps", 250000) // 1000
        if not booked_upload:
            booked_upload = conn_info.get("max_upstream_kbps", 40000) // 1000
    dev_info = state.get("device_info") or {}
    analysis = state["analysis"]
    gaming_index = compute_gaming_index(speedtest_latest) if gaming_quality_enabled else None
    gaming_missing = missing_gaming_measurements(speedtest_latest) if gaming_quality_enabled and not gaming_index else []
    bnetz_latest = None
    if _storage and bnetz_enabled:
        try:
            bnetz_latest = core_derived_storage(BnetzStorage).get_latest_bnetz()
        except sqlite3.Error as exc:
            log.warning("Latest BNetzA measurement unavailable (%s)", type(exc).__name__)
    # The downloads of the last 20 speedtests, oldest first, for the trace next to the latest one (skip None and historical 0).
    speedtest_trace = ""
    if _storage and speedtest_latest:
        try:
            recent = core_derived_storage(SpeedtestStorage).get_speedtest_results(limit=20)
            speedtest_trace = ",".join(f"{r['download_mbps']:g}" for r in reversed(recent) if r["download_mbps"])
        except sqlite3.Error as exc:
            log.warning("Recent speedtests unavailable (%s)", type(exc).__name__)

    is_fragment = request.args.get("fragment") == "dashboard"
    if is_fragment:
        # The fragment has no glossary view; Home only reads the speedtest term's levels.
        speedtest_term = get_glossary_term("speedtest", lang)
        glossary = {"glossary_term_by_id": {"speedtest": speedtest_term} if speedtest_term else {}}
    else:
        glossary = _build_glossary_context(lang, request.args.get("term"))

    context = dict(
        analysis=analysis,
        last_update=state["last_update"],
        snapshot_at=state.get("last_update_at"),
        poll_interval=state["poll_interval"],
        error=state["error"],
        theme=theme,
        isp_name=isp_name, connection_info=conn_info,
        report_customer_name=report_customer_name,
        report_customer_number=report_customer_number,
        report_customer_address=report_customer_address,
        speedtest_latest=speedtest_latest,
        booked_download=booked_download,
        booked_upload=booked_upload,
        uncorr_pct=signal_health_view.compute_uncorr_pct(analysis),
        has_us_ofdma=signal_health_view.has_us_ofdma(analysis),
        device_info=dev_info,
        demo_mode=demo_mode,
        onboarding_checklist=_onboarding_checklist(_config_manager, demo_mode),
        gaming_index=gaming_index,
        gaming_missing=gaming_missing,
        bnetz_latest=bnetz_latest,
        speedtest_trace=speedtest_trace,
        metric_ranges=signal_health_view.build_metric_ranges(analysis, get_thresholds()),
        line_status=build_line_status(analysis),
        home_snr_display=signal_health_view.build_home_snr_display_context(analysis),
        home_modulation_context=signal_health_view.build_home_modulation_context(analysis),
        capacity_context=signal_health_view.build_capacity_context(analysis, booked_download, booked_upload),
        t=t, lang=lang, languages=LANGUAGES, lang_flags=LANG_FLAGS,
        temperature_unit=_config_manager.get("temperature_unit", "celsius"),
        time_zone=get_tz_name(_config_manager),
        dashboard_notices=get_active_notices(
            dismissed_ids=_get_dismissed_notice_ids(),
            location="dashboard",
        ),
        **glossary,
        **nav,
    )
    # The dashboard refresh only needs the Home view and the current channel values. Their hash is
    # the ETag, so a refresh while the snapshot is unchanged costs a 304 and leaves the page alone.
    fragment_html = render_template("index.html", fragment=True, **context)
    etag = hashlib.sha256(fragment_html.encode()).hexdigest()[:32]
    if is_fragment:
        response = make_response(fragment_html)
        response.set_etag(etag)
        response.headers["Cache-Control"] = "private, no-cache"
        return response.make_conditional(request)
    # The full page embeds that same markup rather than rendering both blocks again, tagged with its ETag.
    marker = '<div id="channel-current-values">'
    dashboard_html, _, channel_tail = fragment_html.rpartition(marker)
    dashboard_tag = '<div id="view-dashboard" class="view active dashboard-view"'
    dashboard_html = dashboard_html.replace(dashboard_tag, f'{dashboard_tag} data-etag="&quot;{etag}&quot;"', 1)
    return render_template(
        "index.html", fragment=False, **context,
        rendered_dashboard=Markup(dashboard_html), rendered_channel_values=Markup(marker + channel_tail),
    )


def health():
    """Simple health check endpoint."""
    state = current_runtime().get_state()
    if state["analysis"]:
        return {"status": "ok", "docsis_health": state["analysis"]["summary"]["health"], "version": APP_VERSION}
    return {"status": "ok", "docsis_health": "waiting", "version": APP_VERSION}


def desktop_runtime():
    """Return authenticated process identity only for desktop loopback clients."""
    payload, status = desktop_runtime_payload(
        env=os.environ,
        remote_address=request.remote_addr,
        authorization=request.headers.get("Authorization"),
    )
    return jsonify(payload), status


@require_auth
def setup():
    _config_manager = current_runtime().config_manager
    if password_setup_pending():
        return redirect(url_for("password_setup"))
    if _config_manager.is_configured() or _config_manager.is_demo_mode():
        return redirect(url_for("index"))
    config = _config_manager.get_all(mask_secrets=True)
    lang = get_setup_lang()
    t = get_translations(lang)
    tz_name, tz_offset = _server_tz_info()
    from .drivers import get_driver_registry
    driver_registry = get_driver_registry()
    modem_types = driver_registry.get_available_drivers()
    driver_hints = driver_registry.get_driver_hints()
    modem_catalog = driver_registry.get_setup_catalog(other_label=t["setup_modem_other_group"])
    iana_tz = _guess_iana_timezone()
    theme = _config_manager.get_theme()
    return render_template("setup.html", config=config, poll_min=POLL_MIN, poll_max=POLL_MAX, poll_default=DEFAULTS["poll_interval"], t=t, lang=lang, languages=LANGUAGES, lang_flags=LANG_FLAGS, server_tz=tz_name, server_tz_offset=tz_offset, modem_types=modem_types, modem_catalog=modem_catalog, driver_hints=driver_hints, timezones=_get_iana_timezones(), iana_tz=iana_tz, theme=theme)


@require_auth
def settings():
    _config_manager = current_runtime().config_manager
    _module_loader = current_runtime().module_loader
    config = _config_manager.get_all(mask_secrets=True)
    theme = _config_manager.get_theme()
    lang = get_lang()
    t = get_translations(lang)
    tz_name, tz_offset = _server_tz_info()
    from .drivers import get_driver_registry
    driver_registry = get_driver_registry()
    modem_types = driver_registry.get_available_drivers()
    driver_hints = driver_registry.get_driver_hints()
    demo_mode = _config_manager.is_demo_mode()
    iana_tz = _guess_iana_timezone()
    # Warn if server TZ looks like a POSIX abbreviation (no DST support)
    tz_is_posix = bool(tz_name) and "/" not in tz_name and tz_name not in ("UTC",)
    all_modules = _module_loader.get_modules() if _module_loader else []
    nav = _shell_nav_context(_config_manager)
    return render_template(
        "settings.html",
        config=config,
        module_secret_fields=sorted(MODULE_SECRET_KEYS),
        saved_module_secret_fields=sorted(
            key for key in MODULE_SECRET_KEYS if config.get(key) == PASSWORD_MASK
        ),
        theme=theme,
        poll_min=POLL_MIN,
        poll_max=POLL_MAX,
        t=t,
        lang=lang,
        languages=LANGUAGES,
        lang_flags=LANG_FLAGS,
        server_tz=tz_name,
        server_tz_offset=tz_offset,
        modem_types=modem_types,
        driver_hints=driver_hints,
        demo_mode=demo_mode,
        timezones=_get_iana_timezones(),
        iana_tz=iana_tz,
        tz_is_posix=tz_is_posix,
        all_modules=all_modules,
        app_version=APP_VERSION,
        settings_notices=get_active_notices(
            dismissed_ids=_get_dismissed_notice_ids(),
            location="settings",
        ),
        modem_poll_status=_modem_poll_status(current_runtime().get_state()),
        glossary_terms=get_glossary_terms(lang),
        **nav,
    )


def refuse_cross_site_writes():
    """A request another website makes the browser send may read, but never change DOCSight.

    Without a password (desktop app, AUTH_DISABLED, demo) no session cookie stands in the way.
    Browsers state where a request comes from in Sec-Fetch-Site; when they leave it out, as
    over plain HTTP, the Origin has to match DOCSight's own scheme and host. Without either
    header, writes from a browser without a password need the X-DOCSight-Request header,
    which another website cannot make a browser send, or a Bearer API token.
    """
    if request.method in ("GET", "HEAD", "OPTIONS"):
        return None
    site = request.headers.get("Sec-Fetch-Site")
    origin = request.headers.get("Origin")
    if site is None and origin is not None:
        try:
            parsed = urlsplit(origin)
            same_origin = parsed.scheme == request.scheme and parsed.netloc == request.host
        except ValueError:
            same_origin = False
        site = "same-origin" if same_origin else "cross-site"
    if site not in (None, "same-origin", "none"):
        return jsonify({"error": "Requests from other websites cannot change DOCSight."}), 403
    # Browsers add Basic credentials of a login proxy to any form on their own, but never a Bearer token.
    bearer = request.headers.get("Authorization", "").startswith("Bearer ") and request.headers["Authorization"][7:].strip()
    if (site is None and _open_without_password() and request.endpoint not in _FORM_ENDPOINTS
            and not bearer and request.headers.get("X-DOCSight-Request") != "1"):
        return jsonify({"error": "Without a password, changes need the header X-DOCSight-Request: 1 or an API token."}), 403
    return None


def add_security_headers(response):
    response.headers["X-Content-Type-Options"] = "nosniff"
    response.headers["X-Frame-Options"] = "DENY"
    response.headers["Referrer-Policy"] = "strict-origin-when-cross-origin"
    response.headers["Strict-Transport-Security"] = "max-age=31536000; includeSubDomains"
    # Inline scripts stay allowed only while an enabled community module still needs them.
    inline_modules = current_app.extensions.get("docsight_inline_script_modules", ())
    script_src = "'self' 'unsafe-inline'" if inline_modules else "'self'"
    csp = (
        "default-src 'self'; "
        f"script-src {script_src}; "
        "style-src 'self' 'unsafe-inline' https://fonts.googleapis.com; "
        "font-src 'self' https://fonts.gstatic.com; "
        "img-src 'self' data: blob: https:; "
        "connect-src 'self'; "
        "object-src 'none'; "
        "base-uri 'none'"
    )
    # HTML has to pass the docsight policy (static/js/trusted-html.js). While an enabled
    # community module has not declared that it does, the browser only reports the rest.
    trusted_types = "require-trusted-types-for 'script'; trusted-types docsight"
    if current_app.extensions.get("docsight_trusted_types_report_only_modules", ()):
        response.headers["Content-Security-Policy-Report-Only"] = trusted_types
    else:
        csp = f"{csp}; {trusted_types}"
    response.headers["Content-Security-Policy"] = csp
    return response


@dataclass(frozen=True)
class RouteSpec:
    rule: str
    endpoint: str
    view: Callable
    methods: tuple[str, ...]


CORE_ROUTES = (
    RouteSpec("/login", "login", login, ("GET", "POST")),
    RouteSpec("/logout", "logout", logout, ("POST",)),
    RouteSpec("/password-setup", "password_setup", password_setup, ("GET", "POST")),
    RouteSpec("/", "index", index, ("GET",)),
    RouteSpec("/glossary", "glossary_page", glossary_page, ("GET",)),
    RouteSpec("/health", "health", health, ("GET",)),
    RouteSpec("/desktop-runtime", "desktop_runtime", desktop_runtime, ("GET",)),
    RouteSpec("/setup", "setup", setup, ("GET",)),
    RouteSpec("/settings", "settings", settings, ("GET",)),
    RouteSpec("/sw.js", "service_worker", service_worker, ("GET",)),
    RouteSpec("/static/manifest.json", "web_app_manifest", web_app_manifest, ("GET",)),
)
CORE_TEMPLATE_FILTERS = {
    "theme_css": theme_css_declarations,
    "fmt_k": format_k,
    "fmt_speed_value": format_speed_value,
    "fmt_speed_unit": format_speed_unit,
    "fmt_uptime": format_uptime,
    "localtime": _jinja_localtime,
}


def install_core_template_hooks(app) -> None:
    """Install non-route template and response hooks on one application."""
    for name, function in CORE_TEMPLATE_FILTERS.items():
        app.add_template_filter(function, name)
    app.context_processor(inject_browser_url_bootstrap)
    app.context_processor(inject_auth)
    app.before_request(refuse_cross_site_writes)
    app.after_request(add_security_headers)
    app.after_request(compress_response)
    app.register_error_handler(sqlite3.Error, storage_error_response)


def storage_error_response(exc):
    """Answer an API request whose database access failed with a fixed JSON error; details stay in the log."""
    if not request.path.startswith("/api/"):
        raise exc
    log.error("Database access failed for %s", request.path, exc_info=exc)
    return jsonify({"error": "Reading stored data failed. See the DOCSight log for details."}), 503
