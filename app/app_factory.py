"""Deterministic Flask application construction for DOCSight."""

from __future__ import annotations

import logging
import os
from collections.abc import Callable, Mapping, Sequence
from datetime import timedelta
from typing import Any

from flask import Flask
from werkzeug.middleware.proxy_fix import ProxyFix

from . import web, web_auth
from .base_path import configure_base_path
from .config import reset_module_config_schema
from .i18n import reset_module_translations
from .module_inline_code import modules_with_inline_code, modules_needing_report_only
from .module_loader import ModuleLoader
from .version import get_app_version
from .registration import (
    RegistrationPlan,
    build_core_plan,
    canonical_manifest,
    existing_rules,
    manifest_fingerprint,
    register_plan,
    validate_plan,
)
from .runtime import (
    AuthStateStore,
    DocsightRuntime,
    LoginRateLimiter,
    UpdateChecker,
    attach_runtime,
)


LOG = logging.getLogger("docsis.web")
ModuleLoaderFactory = Callable[[Flask], Any | None]


def default_module_loader_factory(
    config_manager,
    *,
    builtin_base_path: str | None = None,
    search_paths: Sequence[str] | None = None,
) -> ModuleLoaderFactory:
    """Build a per-app module loader using this configuration's enabled set."""
    builtin_path = builtin_base_path or os.path.join(os.path.dirname(__file__), "modules")
    module_paths = list(search_paths or ())

    def build(app: Flask):
        loader = ModuleLoader(
            app,
            builtin_base_path=builtin_path,
            search_paths=module_paths,
            disabled_ids=config_manager.get_disabled_modules(),
        )
        loader.load_all()
        return loader

    return build


def apply_reverse_proxy(app: Flask, environ: Mapping[str, str]) -> None:
    """Install trusted reverse-proxy handling as the outer WSGI layer."""
    raw = environ.get("REVERSE_PROXY", "").strip().lower()
    if raw in {"", "0", "false", "no", "off"}:
        return
    if raw in {"true", "yes", "on"}:
        num_proxies = 1
    elif raw.isascii() and raw.isdigit():
        num_proxies = int(raw)
        if num_proxies <= 0:
            return
    else:
        LOG.warning("Ignoring invalid REVERSE_PROXY value %r; reverse proxy mode stays off", raw)
        return
    app.wsgi_app = ProxyFix(
        app.wsgi_app,
        x_for=num_proxies,
        x_proto=num_proxies,
        x_host=0,
        x_prefix=0,
    )
    app.config["SESSION_COOKIE_SECURE"] = True
    LOG.info(
        "Reverse proxy mode: trusting %d hop(s), secure cookies enabled",
        num_proxies,
    )


def create_app(
    *,
    config_manager,
    storage=None,
    on_config_changed: Callable[[], None] | None = None,
    module_loader_factory: ModuleLoaderFactory | None = None,
    environ: Mapping[str, str] | None = None,
    testing: bool = False,
) -> Flask:
    """Create one DOCSight application in a fixed order.

    The app starts from the core config schema and translation catalogs, which
    are shared by the process; apps in one process are created sequentially.
    Construction then resolves and validates the complete core/module plan before
    configuring the target app or applying process catalogs. It then attaches
    runtime state, applies the complete registration once, and wraps the
    base-path and reverse-proxy middleware.
    """
    if config_manager is None:
        raise TypeError("config_manager is required")
    env = os.environ if environ is None else environ

    reset_module_config_schema()
    reset_module_translations()
    core_plan = build_core_plan()
    planning_app = Flask("app.registration_planning", static_folder=None)
    planning_app.config["TESTING"] = testing
    planning_app.extensions["docsight_registration_deferred"] = True
    planning_app.extensions["docsight_registration_base_plan"] = core_plan
    loader = module_loader_factory(planning_app) if module_loader_factory else None
    module_plan = getattr(loader, "registration_plan", RegistrationPlan())
    complete_plan = core_plan.combined(module_plan)

    app = Flask("app.web", template_folder="templates")
    validate_plan(
        complete_plan,
        existing=existing_rules(app),
        existing_blueprints=tuple(app.blueprints),
    )
    desktop_mode = web_auth.desktop_mode_requested(env)
    app.config.update(
        SESSION_COOKIE_HTTPONLY=True,
        SESSION_COOKIE_SAMESITE="Lax",
        PERMANENT_SESSION_LIFETIME=timedelta(days=web_auth._session_lifetime_days(env)),
        SESSION_REFRESH_EACH_REQUEST=True,
        MAX_CONTENT_LENGTH=512 * 1024 * 1024,
        TESTING=testing,
        DOCSIGHT_AUTH_DISABLED=web_auth.auth_disabled_requested(env),
        DOCSIGHT_DESKTOP_MODE=desktop_mode,
        # The desktop app opens without a password and serves only this computer, so a page whose
        # own name merely points to 127.0.0.1 (DNS rebinding) must not reach it.
        TRUSTED_HOSTS=["127.0.0.1", "localhost"] if desktop_mode else None,
    )

    auth_state = AuthStateStore(config_manager.data_dir)
    app.secret_key = auth_state.load_or_create_session_key()
    runtime = DocsightRuntime(
        config_manager=config_manager,
        storage=storage,
        on_config_changed=on_config_changed,
        auth_state=auth_state,
        login_rate_limiter=LoginRateLimiter(
            max_attempts=web_auth._LOGIN_MAX_ATTEMPTS,
            window=web_auth._LOGIN_WINDOW,
            lockout_base=web_auth._LOGIN_LOCKOUT_BASE,
            max_tracked_ips=web_auth._LOGIN_MAX_TRACKED_IPS,
        ),
        update_checker=UpdateChecker(
            app_version=get_app_version(),
            is_enabled=config_manager.is_update_check_enabled,
        ),
    )
    attach_runtime(app, runtime)
    web_auth.bootstrap_auth_state(app, runtime)
    web_auth.announce_password_setup(app)
    register_plan(app, complete_plan)
    web.install_core_template_hooks(app)
    runtime.module_loader = loader
    configure_base_path(app, env)
    apply_reverse_proxy(app, env)
    fingerprint = manifest_fingerprint(canonical_manifest(app, loader))
    modules = getattr(loader, "get_modules", tuple)()
    for extension, found, warning in (
        ("docsight_inline_script_modules", modules_with_inline_code(modules),
         "Inline scripts stay allowed for community modules that need them: %s. "
         "Update these modules so DOCSight can block inline scripts."),
        ("docsight_trusted_types_report_only_modules", modules_needing_report_only(modules),
         "Trusted Types stay report-only for community modules that do not declare them: %s. "
         "Update these modules so DOCSight can enforce Trusted Types."),
    ):
        app.extensions[extension] = found
        if found:
            LOG.warning(warning, ", ".join(found))
    app.extensions["docsight_registration_fingerprint"] = fingerprint
    LOG.info("registration manifest sha256=%s", fingerprint)
    return app
