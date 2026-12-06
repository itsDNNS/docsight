var CACHE_VERSION = 'v123';
/* The worker has its own Trusted Types context, so the shared URL checks are imported
   through a worker-side 'docsight' policy with the same-origin rule of trusted-html.js. */
function sameOriginScriptURL(url) {
  var parsed = new URL(url, self.location.href);
  if (parsed.origin !== self.location.origin) throw new TypeError('Scripts must come from DOCSight: ' + url);
  return parsed.href;
}
var SCRIPT_POLICY = self.trustedTypes
  ? self.trustedTypes.createPolicy('docsight', { createScriptURL: sameOriginScriptURL })
  : { createScriptURL: sameOriginScriptURL };
importScripts(SCRIPT_POLICY.createScriptURL('static/js/url-safety.js'));
var URL_SAFETY = self.DOCSightUrlSafety;
var REGISTRATION_SCOPE = new URL(self.registration.scope);

if (REGISTRATION_SCOPE.origin !== self.location.origin || REGISTRATION_SCOPE.pathname.slice(-1) !== '/') {
  throw new Error('DOCSight service worker requires a same-origin directory scope');
}

var MOUNT_PATH = REGISTRATION_SCOPE.pathname === '/'
  ? ''
  : REGISTRATION_SCOPE.pathname.slice(0, -1);
var MOUNT_ROOT = MOUNT_PATH + '/';
var CACHE_NAMESPACE = 'docsight-' + encodeURIComponent(REGISTRATION_SCOPE.pathname) + '-';
var SHELL_CACHE = CACHE_NAMESPACE + 'shell-' + CACHE_VERSION;
var STATIC_CACHE = CACHE_NAMESPACE + 'static-' + CACHE_VERSION;
var OFFLINE_SHELL_HEADERS = {
  'X-DOCSight-Offline-Shell': 'true'
};

function mountedUrl(logicalUrl) {
  return MOUNT_PATH + logicalUrl;
}

var SHELL_URLS = [
  mountedUrl('/'),
  mountedUrl('/?source=pwa')
];

var CRITICAL_STATIC_URLS = [
  mountedUrl('/static/manifest.json'),
  mountedUrl('/static/logo.svg'),
  mountedUrl('/static/icon.png')
];

function sameOrigin(url) {
  return url.origin === self.location.origin;
}

function isWithinMount(url) {
  if (!sameOrigin(url)) return false;
  if (!MOUNT_PATH) return url.pathname.charAt(0) === '/';
  return url.pathname === MOUNT_PATH || url.pathname.indexOf(MOUNT_ROOT) === 0;
}

function logicalPathname(url) {
  if (!MOUNT_PATH) return url.pathname;
  if (url.pathname === MOUNT_PATH) return '/';
  return url.pathname.slice(MOUNT_PATH.length);
}

function isApiRequest(url) {
  var pathname = logicalPathname(url);
  return pathname === '/api' || pathname.indexOf('/api/') === 0 || pathname === '/health';
}

function isStaticRequest(url) {
  var pathname = logicalPathname(url);
  return pathname.indexOf('/static/') === 0 || pathname.indexOf('/modules/') === 0;
}

function isShellRequest(request, url) {
  return request.mode === 'navigate' ||
    (request.headers.get('accept') || '').indexOf('text/html') !== -1 ||
    logicalPathname(url) === '/';
}

/* Only the dashboard itself is kept as the shell: a redirect (e.g. to the login
   page) never is, and neither is any other page such as /settings or /setup. */
function isCacheableShell(res) {
  return res.ok && !res.redirected;
}

function markOfflineShell(response) {
  if (!response) return response;
  return response.text().then(function(body) {
    var marker = '<meta name="docsight-offline-shell" content="true">';
    var markedBody = body.indexOf('name="docsight-offline-shell"') === -1
      ? body.replace('</head>', marker + '</head>')
      : body;
    var headers = new Headers(response.headers);
    Object.keys(OFFLINE_SHELL_HEADERS).forEach(function(key) {
      headers.set(key, OFFLINE_SHELL_HEADERS[key]);
    });
    return new Response(markedBody, {
      status: response.status,
      statusText: response.statusText,
      headers: headers
    });
  });
}

function handleApiRequest(request) {
  return fetch(request);
}

function dropShell() {
  return caches.delete(SHELL_CACHE).catch(function() {});
}

function handleShellRequest(request, url) {
  // Logout and an expired session end on the login page: the signed-in dashboard is not kept, not even offline.
  if (logicalPathname(url) === '/login') return dropShell().then(function() { return fetch(request); });
  return fetch(request)
    .then(function(res) {
      if (res.redirected && logicalPathname(new URL(res.url)) === '/login') return dropShell().then(function() { return res; });
      if (!isCacheableShell(res) || logicalPathname(url) !== '/') return res;
      return caches.open(SHELL_CACHE).then(function(cache) {
        return cache.put(MOUNT_ROOT, res.clone()).then(function() { return res; });
      }).catch(function() { return res; });
    }, function() {
      return caches.open(SHELL_CACHE)
        .then(function(cache) { return cache.match(MOUNT_ROOT); })
        .then(markOfflineShell);
    });
}

/* The dashboard refresh fragment is never a page to fall back to; offline it only
   reports that the cached shell is showing. */
function handleFragmentRequest(request) {
  return fetch(request).catch(function() {
    return new Response('', { status: 503, headers: OFFLINE_SHELL_HEADERS });
  });
}

/* Template URLs of module files carry the module version (m). A module's own imports do not,
   so a cached copy could outlive a module update: they come from the network, and from the
   cache only offline. */
function isUnversionedModuleAsset(url) {
  return logicalPathname(url).indexOf('/modules/') === 0 && !url.searchParams.get('m');
}

function handleNetworkFirstStatic(event) {
  var request = event.request;
  return fetch(request).then(function(res) {
    // The page gets the response at once; the worker keeps the copy for offline use afterwards.
    if (res.ok) {
      var copy = res.clone();
      event.waitUntil(caches.open(STATIC_CACHE)
        .then(function(cache) { return cache.put(request.url, copy); })
        .catch(function() { return undefined; }));
    }
    return res;
  }, function(error) {
    return caches.open(STATIC_CACHE)
      .then(function(cache) { return cache.match(request); })
      .then(function(cached) {
        if (cached) return cached;
        throw error;
      });
  });
}

function handleStaticRequest(request) {
  return caches.open(STATIC_CACHE).then(function(cache) {
    return cache.match(request).then(function(cached) {
      return { cache: cache, response: cached };
    }, function() {
      return { cache: null, response: null };
    });
  }, function() {
    return { cache: null, response: null };
  }).then(function(result) {
    if (result.response) return result.response;
    return fetch(request).then(function(res) {
      if (!res.ok || !result.cache) return res;
      return result.cache.put(request.url, res.clone()).then(
        function() { return res; },
        function() { return res; }
      );
    });
  });
}

/* Scripts and styles the cached shell loads. The first visit fetched them before
   this worker controlled the page, so without this the offline shell would
   depend on whatever the browser's own cache still holds. */
function shellAssetUrls(html) {
  var urls = [];
  var pattern = /<(?:script|link)\b[^>]*?\b(?:src|href)="([^"]+)"/g;
  var match;
  while ((match = pattern.exec(html))) {
    var url;
    try {
      // Undo the HTML escaping Jinja applies to attribute values (a module version may hold a quote).
      url = new URL(match[1].replace(/&#39;/g, "'").replace(/&#34;/g, '"').replace(/&amp;/g, '&'), REGISTRATION_SCOPE);
    } catch (error) {
      continue;
    }
    if (!isWithinMount(url) || !isStaticRequest(url) || !/\.(?:js|css)$/.test(url.pathname)) continue;
    if (urls.indexOf(url.href) === -1) urls.push(url.href);
  }
  return urls;
}

/* Best effort: a missing asset must not keep the worker from installing. */
function precacheShellAssets() {
  return caches.open(SHELL_CACHE)
    .then(function(cache) { return cache.match(MOUNT_ROOT); })
    .then(function(response) { return response ? response.text() : ''; })
    .then(function(html) {
      var urls = shellAssetUrls(html);
      if (!urls.length) return undefined;
      return caches.open(STATIC_CACHE).then(function(cache) {
        return Promise.all(urls.map(function(url) {
          return fetch(url).then(function(res) {
            return res.ok ? cache.put(url, res) : undefined;
          }).catch(function() { return undefined; });
        }));
      });
    })
    .catch(function() { return undefined; });
}

self.addEventListener('install', function(event) {
  event.waitUntil(
    Promise.all([
      caches.open(SHELL_CACHE)
        .then(function(cache) {
          return Promise.all(SHELL_URLS.map(function(url) {
            return fetch(url).then(function(res) {
              return isCacheableShell(res) ? cache.put(url, res) : undefined;
            }).catch(function() { return undefined; });
          }));
        })
        .then(precacheShellAssets),
      caches.open(STATIC_CACHE).then(function(cache) { return cache.addAll(CRITICAL_STATIC_URLS); })
    ])
  );
  self.skipWaiting();
});

self.addEventListener('activate', function(event) {
  var expectedCaches = [SHELL_CACHE, STATIC_CACHE];
  event.waitUntil(
    Promise.all([
      caches.keys().then(function(keys) {
        return Promise.all(keys.filter(function(key) {
          return key.indexOf(CACHE_NAMESPACE) === 0 && expectedCaches.indexOf(key) === -1;
        }).map(function(key) { return caches.delete(key); }));
      }),
      self.clients.claim()
    ])
  );
});

self.addEventListener('fetch', function(event) {
  var request = event.request;
  var url = new URL(request.url);
  if (!isWithinMount(url)) return;
  if (request.method === 'POST' && logicalPathname(url) === '/logout') event.waitUntil(dropShell());
  if (request.method !== 'GET') return;

  if (isApiRequest(url)) {
    event.respondWith(handleApiRequest(request));
    return;
  }

  if (isStaticRequest(url)) {
    event.respondWith(isUnversionedModuleAsset(url) ? handleNetworkFirstStatic(event) : handleStaticRequest(request));
    return;
  }

  if (url.searchParams.get('fragment') === 'dashboard') {
    event.respondWith(handleFragmentRequest(request));
    return;
  }

  if (isShellRequest(request, url)) {
    event.respondWith(handleShellRequest(request, url));
  }
});

function validatedNotificationTarget(targetUrl) {
  if (typeof targetUrl !== 'string' || !targetUrl || targetUrl.length > 4096) return null;
  if (URL_SAFETY.hasControlCharacter(targetUrl) || targetUrl.indexOf('\\') !== -1 || !URL_SAFETY.hasValidPercentEscapes(targetUrl)) return null;
  if (targetUrl.indexOf('//') === 0) return null;

  var isAbsolute = targetUrl.charAt(0) !== '/';
  var rawInternal = targetUrl;
  var parsed;
  if (isAbsolute) {
    var absoluteMatch = targetUrl.match(/^[A-Za-z][A-Za-z0-9+.-]*:\/\/[^/?#]*/);
    if (!absoluteMatch) return null;
    try {
      parsed = new URL(targetUrl);
    } catch (error) {
      return null;
    }
    if (parsed.origin !== self.location.origin) return null;
    rawInternal = targetUrl.slice(absoluteMatch[0].length) || '/';
    if (rawInternal.charAt(0) !== '/') rawInternal = '/' + rawInternal;
  } else if (targetUrl.charAt(1) === '/') {
    return null;
  }

  if (!URL_SAFETY.hasSafeEncodedPath(URL_SAFETY.pathnameOf(rawInternal))) return null;

  try {
    parsed = new URL(rawInternal, self.location.origin);
  } catch (error) {
    return null;
  }
  if (parsed.origin !== self.location.origin) return null;

  var mounted = !MOUNT_PATH || parsed.pathname === MOUNT_PATH || parsed.pathname.indexOf(MOUNT_ROOT) === 0;
  if (mounted) return parsed.pathname + parsed.search + parsed.hash;
  if (isAbsolute) return null;
  return MOUNT_PATH + parsed.pathname + parsed.search + parsed.hash;
}

function fallbackNotificationUrl() {
  return mountedUrl('/?source=pwa#events');
}

function safeNotificationUrl(targetUrl) {
  return validatedNotificationTarget(targetUrl) || fallbackNotificationUrl();
}

self.addEventListener('push', function(event) {
  var fallback = {
    title: 'DOCSight notification',
    body: 'Open DOCSight for the latest signal status.',
    url: fallbackNotificationUrl(),
    severity: 'info'
  };
  var payload = fallback;
  try {
    if (event.data) payload = Object.assign({}, fallback, event.data.json());
  } catch (error) {
    payload = Object.assign({}, fallback, { body: event.data.text() });
  }
  event.waitUntil(self.registration.showNotification(payload.title || fallback.title, {
    body: payload.body || fallback.body,
    icon: mountedUrl('/static/icon.png'),
    badge: mountedUrl('/static/icon.png'),
    tag: 'docsight-' + (payload.event_type || payload.severity || 'notification'),
    data: { url: safeNotificationUrl(payload.url || fallback.url) }
  }));
});

function isMountedClient(client) {
  try {
    return isWithinMount(new URL(client.url));
  } catch (error) {
    return false;
  }
}

self.addEventListener('notificationclick', function(event) {
  event.notification.close();
  var targetUrl = safeNotificationUrl(
    event.notification.data && event.notification.data.url
  );
  event.waitUntil(clients.matchAll({ type: 'window', includeUncontrolled: true }).then(function(clientList) {
    for (var i = 0; i < clientList.length; i += 1) {
      var client = clientList[i];
      if (isMountedClient(client) && 'focus' in client) {
        return client.focus().then(function(focusedClient) {
          if (isMountedClient(focusedClient) && 'navigate' in focusedClient) {
            return focusedClient.navigate(targetUrl);
          }
          return focusedClient;
        });
      }
    }
    if (clients.openWindow) return clients.openWindow(targetUrl);
    return undefined;
  }));
});
