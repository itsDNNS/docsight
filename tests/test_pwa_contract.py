"""Behavioral regression checks for DOCSight PWA mount and offline contracts."""

from __future__ import annotations

import json
from pathlib import Path
import subprocess
from urllib.parse import urljoin

import pytest


ROOT = Path(__file__).resolve().parents[1]
MANIFEST = ROOT / "app" / "static" / "manifest.json"
SERVICE_WORKER = ROOT / "app" / "static" / "sw.js"
INDEX_TEMPLATE = ROOT / "app" / "templates" / "index.html"
DASHBOARD_SCRIPT = ROOT / "app" / "static" / "js" / "dashboard.js"
SERVICE_WORKER_REGISTRATION_SCRIPT = ROOT / "app" / "static" / "js" / "service-worker-registration.js"
BROWSER_CONTRACTS_SCRIPT = ROOT / "app" / "static" / "js" / "browser-contracts.js"


SW_NODE_HARNESS = r"""
const fs = require('fs');
const vm = require('vm');
const input = JSON.parse(fs.readFileSync(0, 'utf8'));
const listeners = {};
const operations = {added: [], deleted: [], opened: [], puts: [], fetched: [], notifications: [], focused: [], navigated: [], openedWindows: []};
let fetchCount = 0;
let runtimeStarted = false;

function cacheFor(name) {
  return {
    addAll: async function(urls) { operations.added.push({cache: name, urls: urls.slice()}); },
    match: async function(key) {
      if ((input.cachedShell || input.cachedShellHtml) && name === context.SHELL_CACHE && key === context.MOUNT_ROOT) {
        return new Response(input.cachedShellHtml || '<html><head></head><body>Cached DOCSight</body></html>', {
          status: 200,
          headers: {'Content-Type': 'text/html'}
        });
      }
      const url = typeof key === 'string' ? key : key.url;
      if (name === context.STATIC_CACHE && (input.cachedStatic || []).includes(url)) {
        return new Response('cached', {status: 200});
      }
      return null;
    },
    put: async function(key) {
      operations.puts.push({cache: name, key: typeof key === 'string' ? key : key.url});
      if (runtimeStarted && input.failCachePut) throw new Error('cache put failed');
    }
  };
}

const clientObjects = (input.clients || []).map(function(url) {
  return {
    url: url,
    focus: async function() { operations.focused.push(url); return this; },
    navigate: async function(target) { operations.navigated.push(target); return this; }
  };
});
const clients = {
  claim: async function() {},
  matchAll: async function() { return clientObjects; },
  openWindow: async function(target) { operations.openedWindows.push(target); return target; }
};
const context = {
  URL: URL,
  Headers: Headers,
  Response: Response,
  Promise: Promise,
  Object: Object,
  encodeURIComponent: encodeURIComponent,
  parseInt: parseInt,
  // The worker is served at <scope>sw.js, so its imports below the scope map to app/.
  importScripts: function(url) {
    const file = require('path').join(process.argv[1], '../..', url.slice(input.scope.length));
    vm.runInContext(fs.readFileSync(file, 'utf8'), context);
  },
  clients: clients,
  caches: {
    open: async function(name) {
      operations.opened.push(name);
      if (runtimeStarted && input.failCacheOpen) throw new Error('cache open failed');
      return cacheFor(name);
    },
    keys: async function() { return input.cacheKeys || []; },
    delete: async function(name) { operations.deleted.push(name); return true; }
  },
  fetch: async function(target) {
    fetchCount += 1;
    operations.fetched.push(typeof target === 'string' ? target : target.url);
    if (input.failFetch) throw new Error('offline');
    const response = new Response('<html><head></head><body>DOCSight</body></html>', {
      status: 200,
      headers: {'Content-Type': 'text/html'}
    });
    // A login redirect the browser followed: the final page answers with status 200.
    if (input.redirectToLogin) {
      Object.defineProperty(response, 'redirected', {value: true});
      Object.defineProperty(response, 'url', {value: new URL('login', input.scope).href});
    }
    return response;
  }
};
context.self = {
  location: new URL('sw.js', input.scope),
  registration: {
    scope: input.scope,
    showNotification: async function(title, options) {
      operations.notifications.push({title: title, options: options});
    }
  },
  clients: clients,
  addEventListener: function(name, handler) { listeners[name] = handler; },
  skipWaiting: function() {}
};
vm.createContext(context);
vm.runInContext(fs.readFileSync(process.argv[1], 'utf8'), context);

async function waitedEvent(extra) {
  let promise = Promise.resolve();
  const event = Object.assign({}, extra || {}, {
    waitUntil: function(value) { promise = Promise.resolve(value); }
  });
  return {event: event, wait: async function() { await promise; }};
}

async function probeFetch(probe) {
  const beforeFetch = fetchCount;
  const beforeOpened = operations.opened.length;
  let responsePromise = null;
  const pending = [];
  const event = {
    request: {
      method: probe.method,
      url: probe.url,
      mode: probe.mode || 'cors',
      headers: {get: function(name) { return name.toLowerCase() === 'accept' ? (probe.accept || '') : null; }}
    },
    respondWith: function(value) { responsePromise = Promise.resolve(value); },
    waitUntil: function(value) { pending.push(Promise.resolve(value)); }
  };
  listeners.fetch(event);
  let response = null;
  if (responsePromise) response = await responsePromise;
  await Promise.all(pending);
  const result = {
    responded: responsePromise !== null,
    fetches: fetchCount - beforeFetch,
    openedCaches: operations.opened.slice(beforeOpened)
  };
  if (input.inspectResponses) {
    result.status = response ? response.status : null;
    result.offlineHeader = response ? response.headers.get('X-DOCSight-Offline-Shell') : null;
    result.offlineMarked = response ? (await response.clone().text()).includes('name="docsight-offline-shell"') : false;
  }
  if (input.inspectBodies) {
    result.body = response ? await response.text() : '';
  }
  return result;
}

(async function() {
  const install = await waitedEvent();
  listeners.install(install.event);
  await install.wait();

  const activate = await waitedEvent();
  listeners.activate(activate.event);
  await activate.wait();
  runtimeStarted = true;

  const fetches = [];
  for (const probe of (input.fetches || [])) fetches.push(await probeFetch(probe));

  for (const payload of (input.pushPayloads || [])) {
    // A string stands for a push message that is not JSON.
    const push = await waitedEvent({data: {
      json: function() { if (typeof payload === 'string') throw new SyntaxError('not JSON'); return payload; },
      text: function() { return typeof payload === 'string' ? payload : ''; }
    }});
    listeners.push(push.event);
    await push.wait();
  }

  for (const target of (input.clickTargets || [])) {
    const click = await waitedEvent({
      notification: {data: {url: target}, close: function() {}}
    });
    listeners.notificationclick(click.event);
    await click.wait();
  }

  process.stdout.write(JSON.stringify({
    mountPath: context.MOUNT_PATH,
    mountRoot: context.MOUNT_ROOT,
    cacheNamespace: context.CACHE_NAMESPACE,
    shellCache: context.SHELL_CACHE,
    staticCache: context.STATIC_CACHE,
    shellUrls: Array.from(context.SHELL_URLS),
    criticalStaticUrls: Array.from(context.CRITICAL_STATIC_URLS),
    safeTargets: (input.safeTargets || []).map(function(value) { return context.safeNotificationUrl(value); }),
    fetches: fetches,
    operations: operations
  }));
})().catch(function(error) {
  process.stderr.write(error.stack || String(error));
  process.exit(1);
});
"""


def _run_service_worker(scope: str, **inputs: object) -> dict[str, object]:
    completed = subprocess.run(
        ["node", "-e", SW_NODE_HARNESS, str(SERVICE_WORKER)],
        input=json.dumps({"scope": scope, **inputs}),
        text=True,
        capture_output=True,
        check=True,
    )
    return json.loads(completed.stdout)


@pytest.mark.parametrize(
    ("manifest_url", "app_root"),
    [
        ("https://example.test/static/manifest.json", "https://example.test/"),
        (
            "https://example.test/docsight/static/manifest.json",
            "https://example.test/docsight/",
        ),
    ],
)
def test_base_manifest_urls_resolve_to_the_active_mount(manifest_url, app_root):
    manifest = json.loads(MANIFEST.read_text(encoding="utf-8"))

    assert "id" not in manifest
    assert manifest["lang"] == "en"
    assert manifest["display"] == "standalone"
    assert "network-monitoring" in manifest["categories"]
    assert urljoin(manifest_url, manifest["scope"]) == app_root
    assert urljoin(manifest_url, manifest["start_url"]) == f"{app_root}?source=pwa"
    assert {urljoin(manifest_url, item["src"]) for item in manifest["icons"]} == {
        f"{app_root}static/icon.png",
        f"{app_root}static/logo.svg",
    }
    assert {urljoin(manifest_url, item["url"]) for item in manifest["shortcuts"]} >= {
        f"{app_root}?source=pwa#live",
        f"{app_root}?source=pwa#events",
        f"{app_root}?source=pwa#channels",
    }
    assert {
        urljoin(manifest_url, icon["src"])
        for shortcut in manifest["shortcuts"]
        for icon in shortcut["icons"]
    } == {f"{app_root}static/icon.png"}
    assert {urljoin(manifest_url, shot["src"]) for shot in manifest["screenshots"]} == {
        f"{app_root}static/screenshots/dashboard-narrow.png",
        f"{app_root}static/screenshots/dashboard-wide.png",
    }


@pytest.mark.parametrize(
    ("scope", "mount", "shell_urls", "critical_urls"),
    [
        (
            "https://example.test/",
            "",
            ["/", "/?source=pwa"],
            ["/static/manifest.json", "/static/logo.svg", "/static/icon.png"],
        ),
        (
            "https://example.test/docsight/",
            "/docsight",
            ["/docsight/", "/docsight/?source=pwa"],
            [
                "/docsight/static/manifest.json",
                "/docsight/static/logo.svg",
                "/docsight/static/icon.png",
            ],
        ),
    ],
)
def test_service_worker_derives_mounted_install_urls_from_registration_scope(
    scope, mount, shell_urls, critical_urls
):
    result = _run_service_worker(scope)

    assert result["mountPath"] == mount
    assert result["mountRoot"] == f"{mount}/"
    assert result["shellUrls"] == shell_urls
    assert result["criticalStaticUrls"] == critical_urls
    assert result["operations"]["added"] == [
        {"cache": result["staticCache"], "urls": critical_urls},
    ]
    shell_puts = [put["key"] for put in result["operations"]["puts"] if put["cache"] == result["shellCache"]]
    assert shell_puts == shell_urls


@pytest.mark.parametrize("mount", ["", "/docsight"])
def test_install_and_runtime_never_cache_a_login_redirect_as_the_shell(mount):
    origin = "https://example.test"
    result = _run_service_worker(
        f"{origin}{mount}/",
        redirectToLogin=True,
        fetches=[{"method": "GET", "url": f"{origin}{mount}/", "mode": "navigate"}],
    )

    assert [put for put in result["operations"]["puts"] if put["cache"] == result["shellCache"]] == []
    assert result["fetches"] == [{"responded": True, "fetches": 1, "openedCaches": []}]
    assert result["shellCache"] in result["operations"]["deleted"]


@pytest.mark.parametrize("page", ["/settings", "/login", "/setup", "/deep-link"])
def test_pages_other_than_the_dashboard_are_never_cached(page):
    result = _run_service_worker(
        "https://example.test/docsight/",
        fetches=[{"method": "GET", "url": f"https://example.test/docsight{page}", "mode": "navigate"}],
    )

    shell_puts = [put["key"] for put in result["operations"]["puts"] if put["cache"] == result["shellCache"]]
    assert shell_puts == result["shellUrls"], "only the install puts the dashboard shell"
    assert result["fetches"] == [{"responded": True, "fetches": 1, "openedCaches": []}]
    # Reaching the login page (logout, expired session) drops the signed-in shell.
    assert result["operations"]["deleted"] == ([result["shellCache"]] if page == "/login" else [])


def test_a_logout_request_drops_the_shell_without_answering_it():
    result = _run_service_worker(
        "https://example.test/docsight/",
        fetches=[{"method": "POST", "url": "https://example.test/docsight/logout"}],
    )

    assert result["operations"]["deleted"] == [result["shellCache"]]
    assert result["fetches"] == [{"responded": False, "fetches": 0, "openedCaches": []}]


def test_the_dashboard_is_cached_under_the_mount_root():
    result = _run_service_worker(
        "https://example.test/docsight/",
        fetches=[{"method": "GET", "url": "https://example.test/docsight/?source=pwa", "mode": "navigate"}],
    )

    assert result["operations"]["puts"][-1] == {"cache": result["shellCache"], "key": "/docsight/"}


def test_logout_tells_the_browser_to_drop_cached_pages(auth_config, route_app):
    from app.runtime import current_runtime

    current_runtime().config_manager = auth_config
    current_runtime().storage = None
    with route_app.test_client() as client:
        response = client.post("/logout")

    assert response.status_code == 302
    assert response.headers["Clear-Site-Data"] == '"cache"'


@pytest.mark.parametrize(
    ("scope", "mount"),
    [
        ("https://example.test/", ""),
        ("https://example.test/docsight/", "/docsight"),
    ],
)
def test_service_worker_classifies_requests_identically_at_root_and_prefix(
    scope, mount
):
    origin = "https://example.test"
    probes = [
        {"method": "GET", "url": f"{origin}{mount}/api/poll"},
        {"method": "GET", "url": f"{origin}{mount}/health"},
        {"method": "GET", "url": f"{origin}{mount}/static/app.js"},
        {"method": "GET", "url": f"{origin}{mount}/modules/example/main.js"},
        {"method": "GET", "url": f"{origin}{mount}/", "mode": "navigate"},
        {"method": "GET", "url": "https://outside.test/docsight/", "mode": "navigate"},
        {"method": "POST", "url": f"{origin}{mount}/api/poll"},
        {"method": "DELETE", "url": f"{origin}{mount}/static/app.js"},
    ]
    if mount:
        probes.insert(
            5,
            {"method": "GET", "url": f"{origin}/outside", "mode": "navigate"},
        )

    result = _run_service_worker(scope, fetches=probes)

    expected = [
        {"responded": True, "fetches": 1, "openedCaches": []},
        {"responded": True, "fetches": 1, "openedCaches": []},
        {"responded": True, "fetches": 1, "openedCaches": [result["staticCache"]]},
        {"responded": True, "fetches": 1, "openedCaches": [result["staticCache"]]},
        {"responded": True, "fetches": 1, "openedCaches": [result["shellCache"]]},
        {"responded": False, "fetches": 0, "openedCaches": []},
        {"responded": False, "fetches": 0, "openedCaches": []},
        {"responded": False, "fetches": 0, "openedCaches": []},
    ]
    if mount:
        expected.insert(5, {"responded": False, "fetches": 0, "openedCaches": []})
    assert result["fetches"] == expected


def test_cache_names_and_activation_cleanup_are_mount_isolated():
    root = _run_service_worker("https://example.test/")
    prefixed = _run_service_worker("https://example.test/docsight/")
    keys = [
        prefixed["shellCache"],
        prefixed["cacheNamespace"] + "shell-v1",
        root["cacheNamespace"] + "shell-v1",
        "another-app-cache-v1",
    ]

    activated = _run_service_worker(
        "https://example.test/docsight/",
        cacheKeys=keys,
    )

    assert root["cacheNamespace"] != prefixed["cacheNamespace"]
    assert activated["operations"]["deleted"] == [
        prefixed["cacheNamespace"] + "shell-v1"
    ]


@pytest.mark.parametrize("mount", ["", "/docsight"])
def test_install_precaches_the_scripts_and_styles_the_cached_shell_loads(mount):
    """The first visit loads its assets before the worker controls the page; install caches them."""
    origin = "https://example.test"
    shell = (
        f'<html><head><link rel="stylesheet" href="{mount}/static/css/main.css?v=1.2">'
        f'<link rel="manifest" href="{mount}/static/manifest.json">'
        '<script src="https://cdn.example.org/lib.js"></script></head><body>'
        f'<script src="{mount}/static/js/dashboard.js?v=1.2"></script>'
        f'<script src="{mount}/modules/docsight.journal/static/main.js?v=1.2&amp;m=maint&#39;s&#34;build"></script>'
        f'<script src="{mount}/static/js/dashboard.js?v=1.2"></script>'
        f'<script src="{mount}/api/report.js"></script>'
        '<script src="/elsewhere/static/js/outside.js"></script>'
        "</body></html>"
    )
    expected = [
        f"{origin}{mount}/static/css/main.css?v=1.2",
        f"{origin}{mount}/static/js/dashboard.js?v=1.2",
        # Jinja escapes quotes in a module version; the browser requests the decoded URL.
        f"{origin}{mount}/modules/docsight.journal/static/main.js?v=1.2&m=maint%27s%22build",
    ]
    result = _run_service_worker(f"{origin}{mount}/", cachedShellHtml=shell)

    static_puts = [put["key"] for put in result["operations"]["puts"] if put["cache"] == result["staticCache"]]
    assert static_puts == expected
    assert [url for url in result["operations"]["fetched"] if url in expected] == expected


def test_install_survives_shell_assets_that_cannot_be_fetched():
    result = _run_service_worker(
        "https://example.test/",
        failFetch=True,
        cachedShellHtml='<html><body><script src="/static/js/dashboard.js?v=1"></script></body></html>',
    )

    assert result["operations"]["added"] == [
        {"cache": result["staticCache"], "urls": result["criticalStaticUrls"]},
    ]
    assert result["operations"]["puts"] == []


def test_offline_shell_uses_the_mounted_fallback_and_explicit_marker():
    result = _run_service_worker(
        "https://example.test/docsight/",
        failFetch=True,
        cachedShell=True,
        inspectResponses=True,
        fetches=[
            {
                "method": "GET",
                "url": "https://example.test/docsight/?source=pwa",
                "mode": "navigate",
            }
        ],
    )

    assert result["fetches"] == [
        {
            "responded": True,
            "fetches": 1,
            "openedCaches": [result["shellCache"]],
            "status": 200,
            "offlineHeader": "true",
            "offlineMarked": True,
        }
    ]


@pytest.mark.parametrize("offline", [False, True])
def test_dashboard_fragment_is_never_cached_and_reports_offline(offline):
    result = _run_service_worker(
        "https://example.test/docsight/",
        failFetch=offline,
        cachedShell=True,
        inspectResponses=True,
        fetches=[{"method": "GET", "url": "https://example.test/docsight/?fragment=dashboard", "accept": "*/*"}],
    )

    assert result["fetches"] == [
        {
            "responded": True,
            "fetches": 1,
            "openedCaches": [],
            "status": 503 if offline else 200,
            "offlineHeader": "true" if offline else None,
            "offlineMarked": False,
        }
    ]
    shell_puts = [put["key"] for put in result["operations"]["puts"] if put["cache"] == result["shellCache"]]
    assert shell_puts == ([] if offline else result["shellUrls"]), "only the install puts the dashboard shell"


MODULE_FILE = "https://example.test/docsight/modules/community.wan/static/"
NETWORK_BODY = "<html><head></head><body>DOCSight</body></html>"


@pytest.mark.parametrize(("cached", "requested", "offline", "body"), [
    ("https://example.test/docsight/static/js/app.js?v=1", None, False, "cached"),
    (MODULE_FILE + "main.js?v=1&m=3.3.4", None, False, "cached"),
    (MODULE_FILE + "main.js?v=1&m=3.3.4", MODULE_FILE + "main.js?v=1&m=3.3.5", False, "network"),  # module update
    (MODULE_FILE + "js/helper.mjs", None, False, "network"),  # an import without the module version
    (MODULE_FILE + "main.js?v=1&m=", None, False, "network"),  # an empty version is no version
    (MODULE_FILE + "js/helper.mjs", None, True, "cached"),  # offline, the cached copy answers
])
def test_a_module_update_replaces_cached_module_files(cached, requested, offline, body):
    result = _run_service_worker(
        "https://example.test/docsight/", cachedStatic=[cached], failFetch=offline,
        inspectBodies=True, fetches=[{"method": "GET", "url": requested or cached}],
    )
    assert result["fetches"][0]["body"] == ("cached" if body == "cached" else NETWORK_BODY)
    fetched = requested or cached
    stored = {"cache": result["staticCache"], "key": fetched} in result["operations"]["puts"]
    assert stored is (body == "network")  # a fresh copy replaces the cached one for offline use


@pytest.mark.parametrize("failure", ["open", "put"])
@pytest.mark.parametrize(
    "probe",
    [
        {
            "method": "GET",
            "url": "https://example.test/docsight/",
            "mode": "navigate",
        },
        {
            "method": "GET",
            "url": "https://example.test/docsight/static/app.js",
        },
    ],
    ids=["shell", "static"],
)
def test_successful_runtime_fetch_survives_cache_failures(probe, failure):
    result = _run_service_worker(
        "https://example.test/docsight/",
        failCacheOpen=failure == "open",
        failCachePut=failure == "put",
        inspectResponses=True,
        fetches=[probe],
    )

    assert result["fetches"] == [
        {
            "responded": True,
            "fetches": 1,
            "openedCaches": [
                result["shellCache"]
                if probe.get("mode") == "navigate"
                else result["staticCache"]
            ],
            "status": 200,
            "offlineHeader": None,
            "offlineMarked": False,
        }
    ]


def test_notification_targets_are_mounted_once_and_unsafe_targets_fall_back():
    fallback = "/docsight/?source=pwa#events"
    targets = [
        "/?source=pwa#events",
        "/settings#notifications",
        "/docsight/settings#notifications",
        "https://example.test/docsight/events?id=1#details",
        "https://evil.test/docsight/events",
        "//evil.test/docsight/events",
        "https://example.test/admin",
        "https://example.test/docsight-other/events",
        "/docsight/../admin",
        "/docsight/%2e%2e/admin",
        "/docsight/%252e%252e/admin",
        "/docsight/%GG",
        "/docsight\\admin",
        "/docsight/\u0000admin",
    ]
    result = _run_service_worker(
        "https://example.test/docsight/",
        safeTargets=targets,
    )

    assert result["safeTargets"] == [
        fallback,
        "/docsight/settings#notifications",
        "/docsight/settings#notifications",
        "/docsight/events?id=1#details",
        fallback,
        fallback,
        fallback,
        fallback,
        fallback,
        fallback,
        fallback,
        fallback,
        fallback,
        fallback,
    ]


def test_push_assets_and_notification_click_clients_stay_inside_mount():
    fallback = "/docsight/?source=pwa#events"
    result = _run_service_worker(
        "https://example.test/docsight/",
        clients=[
            "https://example.test/outside",
            "https://example.test/docsight/dashboard",
        ],
        pushPayloads=[{"title": "Signal", "url": "https://evil.test/escape"}],
        clickTargets=["https://example.test/admin"],
    )

    assert result["operations"]["notifications"] == [
        {
            "title": "Signal",
            "options": {
                "body": "Open DOCSight for the latest signal status.",
                "icon": "/docsight/static/icon.png",
                "badge": "/docsight/static/icon.png",
                "tag": "docsight-info",
                "data": {"url": fallback},
            },
        }
    ]
    assert result["operations"]["focused"] == [
        "https://example.test/docsight/dashboard"
    ]
    assert result["operations"]["navigated"] == [fallback]
    assert result["operations"]["openedWindows"] == []


def test_root_push_urls_remain_root_relative():
    result = _run_service_worker(
        "https://example.test/",
        safeTargets=["/?source=pwa#events", "https://example.test/settings"],
        pushPayloads=[{}],
    )

    assert result["safeTargets"] == ["/?source=pwa#events", "/settings"]
    options = result["operations"]["notifications"][0]["options"]
    assert options["icon"] == "/static/icon.png"
    assert options["badge"] == "/static/icon.png"
    assert options["data"]["url"] == "/?source=pwa#events"


def test_push_message_that_is_not_json_becomes_the_notification_body():
    result = _run_service_worker("https://example.test/", pushPayloads=["Modem offline", ""])

    notifications = result["operations"]["notifications"]
    assert [item["title"] for item in notifications] == ["DOCSight notification"] * 2
    assert [item["options"]["body"] for item in notifications] == [
        "Modem offline",
        "Open DOCSight for the latest signal status.",
    ]
    assert [item["options"]["data"]["url"] for item in notifications] == ["/?source=pwa#events"] * 2


def test_notification_click_does_not_focus_an_out_of_mount_client():
    fallback = "/docsight/?source=pwa#events"
    result = _run_service_worker(
        "https://example.test/docsight/",
        clients=["https://example.test/outside"],
        clickTargets=["//evil.test/escape"],
    )

    assert result["operations"]["focused"] == []
    assert result["operations"]["navigated"] == []
    assert result["operations"]["openedWindows"] == [fallback]


def test_index_template_exposes_honest_offline_state_and_scoped_pwa_lifecycle():
    template = INDEX_TEMPLATE.read_text(encoding="utf-8")
    dashboard = DASHBOARD_SCRIPT.read_text(encoding="utf-8")
    registration = SERVICE_WORKER_REGISTRATION_SCRIPT.read_text(encoding="utf-8")
    contracts = BROWSER_CONTRACTS_SCRIPT.read_text(encoding="utf-8")
    service_worker = SERVICE_WORKER.read_text(encoding="utf-8")

    assert 'id="offline-status-banner"' in template
    assert "updateOfflineStatus" in dashboard
    assert "T.offline_last_known_unavailable" in dashboard and "Last-known shell" not in dashboard
    assert "enable-sw-test" in contracts
    offline_text = json.loads((ROOT / "app/i18n/en.json").read_text(encoding="utf-8"))["offline_banner_text"]
    assert "{{ t.offline_banner_text }}" in template
    assert "read-only" in offline_text.lower()
    assert "last-known" in offline_text.lower()
    assert "__DOCSIGHT_OFFLINE_SHELL__" in dashboard
    assert 'meta[name="docsight-offline-shell"][content="true"]' in dashboard
    assert '<meta name="docsight-offline-shell" content="true">' in service_worker
    assert "<script>" not in service_worker
    assert "X-DOCSight-Offline-Shell" in dashboard
    assert "navigator.onLine && window.__DOCSIGHT_OFFLINE_SHELL__ !== true" in dashboard
    assert "registration.scope === docsightServiceWorkerScope" in registration
    assert "key.indexOf(docsightCacheNamespace) === 0" in registration
    assert "register(docsightScriptURL(docsightUrl('/sw.js')), { scope: docsightUrl('/'), updateViaCache: 'none' })" in registration
