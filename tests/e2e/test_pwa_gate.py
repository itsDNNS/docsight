"""PWA installability and offline behavior gate."""

from app.version import get_app_version
from urllib.parse import urlsplit

import pytest
from playwright.sync_api import Error as PlaywrightError, expect



def _open_authenticated_pwa(page, servers):
    app_url = servers["app_url"]
    page.goto(f"{app_url}/login", wait_until="domcontentloaded")
    if urlsplit(page.url).path.endswith("/login"):
        page.fill('input[name="password"]', servers["password"])
        page.click('button[type="submit"]')
        page.wait_for_load_state("networkidle")
    page.goto(f"{app_url}/?enable-sw-test=1")
    page.wait_for_load_state("networkidle")
    return app_url


def _chromium_app_id(page):
    session = page.context.new_cdp_session(page)
    try:
        return session.send("Page.getAppId").get("appId")
    except PlaywrightError as exc:
        message = str(exc).lower()
        if "page.getappid" in message and (
            "wasn't found" in message
            or "method not found" in message
            or "-32601" in message
        ):
            return None
        raise
    finally:
        session.detach()


def test_manifest_and_service_worker_resolve_to_each_mount(page, path_prefix_servers):
    """Manifest members and registration scope stay inside root and prefixed mounts."""
    requests = []
    page.on("request", lambda request: requests.append(request.url))
    app_url = _open_authenticated_pwa(page, path_prefix_servers)

    manifest = page.evaluate(
        """
        async () => {
            const manifestUrl = document.querySelector('link[rel="manifest"]').href;
            const res = await fetch(manifestUrl);
            const data = await res.json();
            const resolve = value => new URL(value, manifestUrl).href;
            const startUrl = resolve(data.start_url);
            const startUrlOrigin = new URL(startUrl).origin + '/';
            return {
                display: data.display,
                id: new URL(data.id, startUrlOrigin).href,
                rawId: data.id,
                startUrl,
                scope: resolve(data.scope),
                icons: data.icons.map(icon => resolve(icon.src)),
                shortcuts: data.shortcuts.map(shortcut => resolve(shortcut.url)),
                screenshots: data.screenshots.map(screenshot => resolve(screenshot.src))
            };
        }
        """
    )
    mounted_root = f"{app_url}/"
    assert manifest["id"] == mounted_root
    assert manifest["rawId"] == urlsplit(mounted_root).path
    assert manifest["display"] == "standalone"
    assert manifest["scope"] == mounted_root
    assert manifest["startUrl"] == f"{mounted_root}?source=pwa"
    assert set(manifest["icons"]) == {
        f"{mounted_root}static/icon.png",
        f"{mounted_root}static/logo.svg",
    }
    assert all(url.startswith(mounted_root) for url in manifest["shortcuts"])
    assert all(url.startswith(mounted_root) for url in manifest["screenshots"])

    chromium_app_id = _chromium_app_id(page)
    if chromium_app_id is not None:
        assert chromium_app_id == mounted_root

    sw_registration = page.evaluate(
        """
        async () => {
            if (!('serviceWorker' in navigator)) return null;
            const registration = await navigator.serviceWorker.ready;
            return registration && registration.active ? {
                scriptUrl: registration.active.scriptURL,
                scope: registration.scope
            } : null;
        }
        """
    )
    assert sw_registration == {
        "scriptUrl": f"{mounted_root}sw.js",
        "scope": mounted_root,
    }

    origin = f"{urlsplit(app_url).scheme}://{urlsplit(app_url).netloc}"
    mount_path = path_prefix_servers["mount_path"]
    same_origin_paths = [
        urlsplit(url).path for url in requests if url.startswith(f"{origin}/")
    ]
    assert f"{mount_path}/static/manifest.json" in same_origin_paths
    if mount_path:
        assert all(
            path == mount_path or path.startswith(f"{mount_path}/")
            for path in same_origin_paths
        )


def test_static_js_and_css_requests_include_app_version(page, live_server):
    """Rendered shell should version cache-first JS/CSS requests with the app version."""
    page.goto(f"{live_server}/")
    page.wait_for_load_state("networkidle")

    offenders = page.evaluate(
        r"""
        (expectedVersion) => Array.from(document.querySelectorAll('script[src], link[rel="stylesheet"][href]'))
            .map((el) => el.getAttribute('src') || el.getAttribute('href'))
            .filter(Boolean)
            .filter((raw) => {
                const url = new URL(raw, window.location.origin);
                return url.origin === window.location.origin
                    && (url.pathname.startsWith('/static/') || url.pathname.startsWith('/modules/'))
                    && /\.(js|css)$/.test(url.pathname)
                    && url.searchParams.get('v') !== expectedVersion;
            })
        """,
        get_app_version(),
    )

    assert offenders == []
    # Module files also carry the module version, so a module update replaces their cached copies.
    module_versions = page.evaluate(r"""() => Array.from(document.querySelectorAll('script[src], link[rel="stylesheet"][href]'))
        .map((el) => new URL(el.getAttribute('src') || el.getAttribute('href'), window.location.origin))
        .filter((url) => url.origin === window.location.origin && url.pathname.startsWith('/modules/'))
        .map((url) => url.searchParams.get('m'))""")
    assert module_versions and all(module_versions)


@pytest.mark.allow_browser_errors("offline, the signal API fetch fails on purpose; the hero chart logs the handled failure")
def test_offline_cached_shell_is_explicitly_read_only(
    page, context, path_prefix_servers, browser_errors
):
    """Online the shell records its time; offline, in the page and after a reload from the worker cache, it is read-only."""
    # Isolated runs report navigator.onLine === false; this page-scoped getter gives the page its online state
    # only once the test switches it on; the in-page 'online'/'offline' events are dispatched, the reload below is real.
    page.add_init_script("Object.defineProperty(navigator, 'onLine', {configurable: true, get: () => window.__testOnline === true});")
    page.clock.set_fixed_time("2026-10-02T12:00:00Z")
    # At this width the English last-known line wraps only once it carries the timestamp.
    page.set_viewport_size({"width": 1246, "height": 720})
    _open_authenticated_pwa(page, path_prefix_servers)
    page.evaluate("() => navigator.serviceWorker.ready")
    banner = page.locator("#offline-status-banner")
    page.evaluate("() => { window.__testOnline = true; window.dispatchEvent(new Event('online')); }")
    expect(banner).to_be_hidden()
    stored = page.evaluate("() => localStorage.getItem('docsight:last-known-dashboard-shell')")
    assert stored == "2026-10-02T12:00:00.000Z"
    last_known = "Last-known shell: " + page.evaluate("value => new Date(value).toLocaleString()", stored)
    # The shell's own scripts come from the worker's cache, not from what the browser happens to keep.
    cached_scripts = page.evaluate(
        """async () => {
            const names = (await caches.keys()).filter(name => name.includes('-static-'));
            const urls = [];
            for (const name of names) for (const request of await (await caches.open(name)).keys()) urls.push(new URL(request.url).pathname);
            return urls;
        }"""
    )
    assert any(path.endswith("/static/js/dashboard.js") for path in cached_scripts), cached_scripts

    page.evaluate("() => { window.__testOnline = false; window.dispatchEvent(new Event('offline')); }")
    expect(page.locator("#offline-last-known")).to_have_text(last_known)
    # The sticky top bar and toasts sit below the banner, measured with its final text.
    assert page.evaluate("() => getComputedStyle(document.documentElement).getPropertyValue('--offline-banner-height')") == f"{banner.bounding_box()['height']}px"
    context.set_offline(True)
    try:
        page.reload(wait_until="domcontentloaded")
        expect(banner).to_be_visible()
        expect(banner).to_contain_text("Offline")
        expect(banner).to_contain_text("read-only")
        expect(page.locator("#offline-last-known")).to_have_text(last_known)
        assert page.locator("#refresh-btn").is_disabled()
    finally:
        context.set_offline(False)
    unexpected = [e for e in browser_errors.errors if "[HeroChart] Failed to load data" not in e]
    assert unexpected == []


SHELL_ENTRIES = """async () => {
    const names = (await caches.keys()).filter(name => name.includes('-shell-'));
    let count = 0;
    for (const name of names) count += (await (await caches.open(name)).keys()).length;
    return count;
}"""


def test_logout_drops_the_cached_dashboard_shell(page, context, path_prefix_servers):
    """After logout neither the worker cache nor an offline reload shows the signed-in dashboard."""
    app_url = _open_authenticated_pwa(page, path_prefix_servers)
    page.evaluate("() => navigator.serviceWorker.ready")
    assert page.evaluate(SHELL_ENTRIES) > 0
    with page.expect_navigation():
        page.evaluate("() => document.querySelector('form[action$=\"/logout\"]').submit()")
    assert urlsplit(page.url).path.endswith("/login")
    assert page.evaluate(SHELL_ENTRIES) == 0
    context.set_offline(True)
    try:
        with pytest.raises(PlaywrightError):
            page.goto(f"{app_url}/", wait_until="domcontentloaded")
    finally:
        context.set_offline(False)


def test_an_offline_login_page_never_shows_the_cached_dashboard(page, context, path_prefix_servers):
    """Reaching the login page offline, as after a dropped logout, shows no dashboard and drops the cached one."""
    app_url = _open_authenticated_pwa(page, path_prefix_servers)
    page.evaluate("() => navigator.serviceWorker.ready")
    assert page.evaluate(SHELL_ENTRIES) > 0
    context.set_offline(True)
    try:
        for path in ("/login", "/"):
            with pytest.raises(PlaywrightError):
                page.goto(f"{app_url}{path}", wait_until="domcontentloaded")
    finally:
        context.set_offline(False)
