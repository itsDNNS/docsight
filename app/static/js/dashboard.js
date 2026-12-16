var dashboardBootstrapElement = document.getElementById('docsight-dashboard-bootstrap');
var dashboardBootstrap = DOCSightBrowserContracts.parseDashboardBootstrapText(
    dashboardBootstrapElement && dashboardBootstrapElement.textContent
);
var T = dashboardBootstrap.translations;
var currentLang = dashboardBootstrap.language;
var TEMPERATURE_UNIT = dashboardBootstrap.temperatureUnit;
var CORRELATION_CM_AVAILABLE = dashboardBootstrap.connectionMonitorAvailable;
var DOCSIGHT_TIME_ZONE = dashboardBootstrap.timeZone;

/* Shared timestamp display in the UI language and configured time zone.
   style: 'datetime' (default), 'date' or 'time'. */
function formatDocsightTime(value, style, seconds) {
    return DOCSightBrowserContracts.formatTimestamp(value, {
        locale: currentLang || document.documentElement.lang || undefined,
        timeZone: DOCSIGHT_TIME_ZONE,
        style: style || 'datetime',
        seconds: !!seconds
    });
}

/* Absolute instant for chart positions; timestamps without an offset are
   wall-clock time in the configured zone. */
function docsightParseTime(value) {
    return DOCSightBrowserContracts.parseTimestamp(value, DOCSIGHT_TIME_ZONE);
}

/* Server-rendered times show in the UI language and zone; a refreshed Home section runs this again. */
function formatDocsightTimes(root) {
    root.querySelectorAll('time[data-docsight-time]').forEach(function(el) {
        var formatted = formatDocsightTime(el.getAttribute('datetime'), el.getAttribute('data-docsight-time'));
        if (formatted) el.textContent = formatted;
    });
}
formatDocsightTimes(document);

(function() {
    var LAST_KNOWN_STORAGE_KEY = 'docsight:last-known-dashboard-shell';

    function rememberOnlineShell() {
        if (!navigator.onLine) return;
        try {
            localStorage.setItem(LAST_KNOWN_STORAGE_KEY, new Date().toISOString());
        } catch (err) {
            /* Storage can be unavailable in hardened/private browser contexts. */
        }
    }

    // The sticky top bar and the toasts sit below the banner while it shows.
    function updateOfflineBannerHeight() {
        var banner = document.getElementById('offline-status-banner');
        document.documentElement.style.setProperty('--offline-banner-height', (banner ? banner.getBoundingClientRect().height : 0) + 'px');
    }

    function updateOfflineStatus() {
        var offlineMarker = document.querySelector('meta[name="docsight-offline-shell"][content="true"]');
        var offline = !navigator.onLine || !!offlineMarker || window.__DOCSIGHT_OFFLINE_SHELL__ === true;
        var banner = document.getElementById('offline-status-banner');
        var lastKnown = document.getElementById('offline-last-known');
        var refreshButton = document.getElementById('refresh-btn');
        document.documentElement.classList.toggle('is-offline', offline);
        document.body.classList.toggle('is-offline', offline);
        if (banner) banner.hidden = !offline;
        if (refreshButton) refreshButton.disabled = offline;
        if (lastKnown) {
            var stored = '';
            try { stored = localStorage.getItem(LAST_KNOWN_STORAGE_KEY) || ''; } catch (err) {}
            lastKnown.textContent = stored ? T.offline_last_known.replace('{time}', DOCSightBrowserContracts.formatLastKnownTimestamp(stored)) : T.offline_last_known_unavailable;
        }
        updateOfflineBannerHeight();
        if (!offline) rememberOnlineShell();
    }

    var bannerResizeTimer = null;
    window.updateOfflineStatus = updateOfflineStatus;
    window.addEventListener('online', updateOfflineStatus);
    window.addEventListener('offline', updateOfflineStatus);
    window.addEventListener('resize', function() {
        clearTimeout(bannerResizeTimer);
        bannerResizeTimer = setTimeout(updateOfflineBannerHeight, 100);
    });
    document.addEventListener('DOMContentLoaded', updateOfflineStatus);
    updateOfflineStatus();
})();

(function() {
    'use strict';

    /* ── Theme ── */
    var themeToggle = document.getElementById('theme-toggle-sidebar');
    function updateThemeState() {
        var isDark = document.documentElement.getAttribute('data-theme') !== 'light';
        themeToggle.checked = isDark;
        var mc = document.querySelector('meta[name="theme-color"]');
        if (mc) mc.setAttribute('content', isDark ? '#06080f' : '#f8f6f3');
    }
    updateThemeState();
    themeToggle.addEventListener('change', function() {
        var next = this.checked ? 'dark' : 'light';
        document.documentElement.setAttribute('data-theme', next);
        localStorage.setItem('docsis-theme', next);
        var mc = document.querySelector('meta[name="theme-color"]');
        if (mc) mc.setAttribute('content', next === 'dark' ? '#06080f' : '#f8f6f3');
    });

    /* ── Top navigation: destinations switch views in place ── */
    var topnav = document.getElementById('topnav');
    DOCSightNav.onView = function(view) { switchView(view); };

    /* ── Pill tab helpers ── */
    window.selectPill = function(btn, callback) {
        selectSegment(btn);
        if (callback) callback();
    };
    window.getPillValue = function(containerId) {
        var active = document.querySelector('#' + containerId + ' .segmented-option.active');
        return active ? active.dataset.value : null;
    };

    /* Views switched while the page is still loading are the initial route;
       later switches move focus so keyboard and screen reader users follow. */
    var viewFocusEnabled = false;
    document.addEventListener('DOMContentLoaded', function() { viewFocusEnabled = true; });

    function viewTitle(view, target) {
        var link = topnav.querySelector('.nav-item[data-view="' + view + '"]');
        var title = link && link.getAttribute('data-nav-title');
        if (!title && target) {
            var heading = target.querySelector('.view-page-title');
            title = heading && heading.textContent.trim();
        }
        return title || '';
    }

    function viewFocusTarget(target) {
        return (target && target.querySelector('.view-page-title')) || target;
    }

    function focusActiveView() {
        var target = document.querySelector('.main-content > .view.active');
        var focusTarget = viewFocusTarget(target) || document.getElementById('main-content');
        if (!focusTarget) return;
        if (!focusTarget.hasAttribute('tabindex')) focusTarget.setAttribute('tabindex', '-1');
        focusTarget.focus({ preventScroll: true });
    }

    function announceView(view, target) {
        var title = view === 'live' ? '' : viewTitle(view, target);
        document.title = title ? title + ' · DOCSight' : 'DOCSight';
        if (viewFocusEnabled) focusActiveView();
    }

    var skipLink = document.getElementById('skip-link');
    if (skipLink) {
        skipLink.addEventListener('click', function(event) {
            event.preventDefault();
            focusActiveView();
        });
    }

    function switchView(view, skipHash) {
        var targetId = view === 'live' ? 'view-dashboard' : 'view-' + view;
        var target = document.getElementById(targetId);
        if (!target) {
            view = 'live';
            target = document.getElementById('view-dashboard');
            history.replaceState(null, '', location.pathname + location.search);
            skipHash = true;
        }
        var backToHome = view === 'live' && currentView !== 'live';
        currentView = view;
        if (!skipHash) location.hash = view === 'live' ? '' : view;
        DOCSightNav.sync(view);
        // Generic: remove active from all views, add to target
        document.querySelectorAll('.main-content > .view').forEach(function(v) {
            v.classList.remove('active');
        });
        if (target) target.classList.add('active');
        announceView(view, target);

        stopAutoRefresh();
        if (typeof stopBqmLiveRefresh === 'function') stopBqmLiveRefresh();

        // View-specific init callbacks
        if (view === 'live') {
            startAutoRefresh();
            if (backToHome) {
                refreshData();  // Coming back to Home shows what changed meanwhile.
                // A theme switched elsewhere skipped the hidden traces; draw them in the current colors.
                if (typeof window.redrawSparklines === 'function') window.redrawSparklines();
            }
        } else if (view === 'bqm') {
            if (typeof window.initBqmView === 'function') window.initBqmView();
        } else if (view === 'smokeping') {
            if (typeof loadSmokepingGraphs === 'function') loadSmokepingGraphs();
        } else if (view === 'speedtest') {
            if (typeof window.initSpeedtestView === 'function') window.initSpeedtestView();
        } else if (view === 'journal') {
            if (typeof window.initJournalView === 'function') window.initJournalView();
        } else if (view === 'events') {
            if (typeof applyEventsViewState === 'function') applyEventsViewState();
            if (typeof loadEvents === 'function') loadEvents();
        } else if (view === 'channels') {
            if (typeof initChannelView === 'function') initChannelView();
        } else if (view === 'correlation') {
            applyCorrelationViewState();
            loadCorrelationData();
        } else if (view === 'bnetz') {
            if (typeof loadBnetzData === 'function') loadBnetzData();
        } else if (view === 'trends') {
            if (typeof applyTrendsViewState === 'function') applyTrendsViewState();
            if (typeof updateTrendTabs === 'function') updateTrendTabs();
            if (typeof loadTrends === 'function') loadTrends(_trendRange);
        } else if (view === 'modulation') {
            if (typeof initModulation === 'function') initModulation();
        } else if (view === 'comparison') {
            if (typeof initComparison === 'function') initComparison();
        } else if (view === 'evidence') {
            if (typeof initEvidence === 'function') initEvidence();
        } else if (view.indexOf('mod-') === 0) {
            /* Generic module init: mod-docsight-comparison → initComparison */
            var parts = view.replace('mod-docsight-', '').split('-');
            var fnName = 'init' + parts.map(function(w) { return w.charAt(0).toUpperCase() + w.slice(1); }).join('');
            if (typeof window[fnName] === 'function') window[fnName]();
        } else if (view === 'segment-utilization') {
            if (typeof applyFritzCableViewState === 'function') applyFritzCableViewState();
            if (typeof loadFritzCableData === 'function') loadFritzCableData();
        }

        // Re-initialize Lucide icons after view switch
        lucide.createIcons();

        // The events feed response already includes its filtered badge count.
        if (view !== 'events' && typeof refreshEventBadge === 'function') refreshEventBadge();
    }
    window.switchView = switchView;

    /* ── Hash-based view routing ── */
    function viewFromHash() {
        var h = location.hash.replace('#', '');
        if (!h) return 'live';
        // Strip query params (e.g. #channels?mode=timeline → channels)
        var view = h.split('?')[0];
        return view;
    }
    window.addEventListener('hashchange', function() {
        var v = viewFromHash();
        var targetId = v === 'live' ? 'view-dashboard' : 'view-' + v;
        if (v !== currentView || !document.getElementById(targetId)) switchView(v, true);
        else if (v === 'channels' && typeof initChannelView === 'function') initChannelView();
    });

    /* ── Auto refresh: a cheap check every minute; Home only changes when what it shows did ── */
    var refreshTimer = null;
    var REFRESH_MS = 60000;
    var fragmentEtag = document.getElementById('view-dashboard').getAttribute('data-etag') || '';

    function startAutoRefresh() {
        stopAutoRefresh();
        refreshTimer = setInterval(function() {
            if (currentView === 'live' && !document.hidden) refreshData();
        }, REFRESH_MS);
    }
    function stopAutoRefresh() {
        if (refreshTimer) { clearInterval(refreshTimer); refreshTimer = null; }
    }
    // A tab that comes back checks at once instead of waiting for the next minute.
    document.addEventListener('visibilitychange', function() {
        if (document.hidden || currentView !== 'live') return;
        updateSnapshotAge();
        refreshData();
    });

    /* The age of the reading in the Home meta row, short like the uptime next to it ("4m", "1h 5m", "2d 3h");
       screen readers and the tooltip get "Last reading N min ago". */
    function updateSnapshotAge() {
        var el = document.getElementById('snapshot-age');
        var at = el ? Number(el.getAttribute('data-snapshot-at')) * 1000 : NaN;
        if (!at || !isFinite(at)) return;
        var minutes = Math.max(0, Math.floor((Date.now() - at) / 60000));
        var age = minutes === 0 ? T.settings_status_last_poll_now : T.settings_status_last_poll.replace('{minutes}', minutes);
        var h = Math.floor(minutes / 60), d = Math.floor(h / 24);
        el.dateTime = new Date(at).toISOString();
        var visible = el.querySelector('.snapshot-age-time');
        visible.textContent = d ? d + 'd ' + (h % 24) + 'h' : h ? h + 'h ' + (minutes % 60) + 'm' : minutes ? minutes + 'm' : '<1m';
        visible.title = age;  // On the part screen readers skip, so the sentence is read once
        el.querySelector('.snapshot-age-text').textContent = age;
    }
    updateSnapshotAge();
    setInterval(updateSnapshotAge, 30000);

    /* A stable selector for an element the user is on, so it can be found again in the new markup. */
    function nodeKey(el) {
        if (!el || !el.closest) return null;
        if (el.id) return '#' + CSS.escape(el.id);
        var seg = el.closest('.ls-seg[data-selector]');
        if (seg) {
            if (!seg.dataset.direction || !seg.dataset.selector) return null;
            return '.line-status .ls-seg[data-direction="' + CSS.escape(seg.dataset.direction) + '"][data-selector="' + CSS.escape(seg.dataset.selector) + '"]';
        }
        var panel = el.closest('.ls-detail[id]');
        if (!panel) return null;
        if (el.dataset.step) return '#' + CSS.escape(panel.id) + ' .ls-detail-step[data-step="' + CSS.escape(el.dataset.step) + '"]';
        return el.classList.contains('ls-detail-close') ? '#' + CSS.escape(panel.id) + ' .ls-detail-close' : null;
    }

    var htmlRefreshId = 0;

    // Gives the browser a chance to handle input between the steps of a refresh.
    function yieldToMain() {
        if (window.scheduler && typeof window.scheduler.yield === 'function') return window.scheduler.yield();
        return new Promise(function(resolve) { setTimeout(resolve, 0); });
    }

    function dashboardFragmentUrl() {
        var url = new URL(window.location.href);
        url.hash = '';
        url.searchParams.set('fragment', 'dashboard');
        return url.toString();
    }

    function redirectIfLoginRequired(r) {
        var loginPath = docsightUrl('/login');
        var target = r.redirected ? new URL(r.url) : null;
        if (r.status !== 401 && (!target || target.origin !== window.location.origin || target.pathname !== loginPath)) return false;
        window.location.assign(loginPath);
        return true;
    }

    /* force skips the ETag, for a refresh the user asked for; a routine check never cancels it. */
    var forcedRefresh = false;
    function refreshData(force) {
        if (forcedRefresh && !force) return;
        forcedRefresh = !!force;
        var refreshId = ++htmlRefreshId;
        var generation = null;
        var newEtag = '';
        function current() {
            if (refreshId !== htmlRefreshId) throw new Error('Stale dashboard HTML');
        }
        var swapped = [];
        fetch(dashboardFragmentUrl(), {cache: 'no-store', headers: fragmentEtag && !force ? {'If-None-Match': fragmentEtag} : {}})
            .then(function(r) {
                current();
                if (r.headers && r.headers.get('X-DOCSight-Offline-Shell') === 'true') {
                    window.__DOCSIGHT_OFFLINE_SHELL__ = true;
                    if (typeof window.updateOfflineStatus === 'function') window.updateOfflineStatus();
                    throw new Error('Offline shell fallback');
                }
                if (r.status === 304) return null;  // Nothing Home shows has changed.
                // An expired session redirects to the login page, which is no Home.
                if (!r.ok || r.redirected) {
                    redirectIfLoginRequired(r);
                    throw new Error('Dashboard refresh failed: ' + r.status);
                }
                newEtag = r.headers.get('ETag') || '';
                return r.text();
            })
            .then(function(html) {
                current();
                return html && yieldToMain().then(function() { return html; });
            })
            .then(function(html) {
                current();
                var doc = html && new DOMParser().parseFromString(docsightHTML(html), 'text/html');
                return doc && yieldToMain().then(function() { return doc; });
            })
            .then(function(doc) {
                current();
                if (!doc) return null;
                var freshDash = doc.querySelector('#view-dashboard');
                var currentDash = document.querySelector('#view-dashboard');
                if (!freshDash || !currentDash) throw new Error('No Home in the dashboard refresh');
                generation = window.DOCSightSignalSeries.invalidate();
                var scrollY = window.scrollY;
                var focused = document.activeElement;
                var focusKey = nodeKey(focused);
                var openSegments = Array.from(document.querySelectorAll('.line-status .ls-seg[aria-expanded="true"]'), nodeKey);

                // Save expanded channel groups by label text
                var openGroupLabels = [];
                document.querySelectorAll('details.channel-group[open], .docsis-group.open').forEach(function(el) {
                    var s = el.querySelector('summary, .docsis-group-header');
                    if (s) openGroupLabels.push(s.textContent.trim());
                });

                // Replace dashboard content
                // Parts the client fills (charts, the Connection Monitor summary, recent events) move
                // into the new tree as they are, so they never show up empty or lose a canvas bitmap.
                // The server markup marks them; the client may have rebuilt one (the Hero chart) under the same id.
                freshDash.querySelectorAll('[data-preserve-node][id]').forEach(function(fresh) {
                    var node = currentDash.querySelector('#' + CSS.escape(fresh.id));
                    if (!node) return;
                    if (fresh.dataset.sparkValues !== undefined) node.dataset.sparkValues = fresh.dataset.sparkValues;  // a new speedtest
                    fresh.replaceWith(node);
                });
                currentDash.replaceChildren.apply(currentDash, Array.from(freshDash.childNodes));
                swapped.push(currentDash);
                fragmentEtag = newEtag;  // Only a Home that really shows this answer takes its tag.

                // The Channels page shows the same snapshot's tables and family readings.
                var freshValues = doc.querySelector('#channel-current-values');
                var currentValues = document.querySelector('#channel-current-values');
                if (freshValues && currentValues) {
                    var familiesOpen = !!currentValues.querySelector('#channel-families[open]');
                    currentValues.replaceChildren.apply(currentValues, Array.from(freshValues.childNodes));
                    var families = currentValues.querySelector('#channel-families');
                    if (families && familiesOpen) families.setAttribute('open', '');
                    swapped.push(currentValues);
                }

                // Restore expanded channel groups
                document.querySelectorAll('details.channel-group, .docsis-group').forEach(function(el) {
                    var s = el.querySelector('summary, .docsis-group-header');
                    if (s && openGroupLabels.indexOf(s.textContent.trim()) !== -1) {
                        if (el.matches('details.channel-group')) el.setAttribute('open', '');
                        else el.classList.add('open');
                        var toggle = el.querySelector('.docsis-group-toggle');
                        if (toggle) toggle.setAttribute('aria-expanded', 'true');
                    }
                });

                var swappedY = window.scrollY;
                // An open channel day opens again with the new readings (a channel that is gone stays closed);
                // focus and scroll come back once those days are drawn.
                Promise.all(openSegments.map(function(key) {
                    var seg = key && document.querySelector(key);
                    return seg && window.DOCSightLineStatus ? window.DOCSightLineStatus.open(seg) : null;
                })).catch(function() {}).then(function() {
                    // A newer refresh owns the page now, or the user left Home meanwhile.
                    if (refreshId !== htmlRefreshId || currentView !== 'live') return;
                    // Only what the swap took away comes back: not a focus or scroll the user changed since.
                    var focus = focused && focused.isConnected ? focused : focusKey && document.querySelector(focusKey);
                    if (focus && (!document.activeElement || document.activeElement === document.body)) focus.focus({preventScroll: true});
                    if (window.scrollY === swappedY) window.scrollTo(window.scrollX, scrollY);
                });

                // Lucide icons, glossary keyboard access and local times are lost with the replaced nodes
                if (swapped.length) lucide.createIcons({nodes: swapped});
                swapped.forEach(formatDocsightTimes);
                if (typeof window.initGlossaryHints === 'function') window.initGlossaryHints();
                updateSnapshotAge();
                return yieldToMain();
            })
            .then(function() {
                current();
                if (generation !== null) {
                    // Fetch current signals while preserving the rendered Hero, and redraw the sparklines
                    if (typeof window.refreshHeroChart === 'function') window.refreshHeroChart(generation);
                    if (typeof window.refreshSparklines === 'function') window.refreshSparklines(generation);
                }

                if (typeof window.loadHomeEvents === 'function') window.loadHomeEvents();

                // Refresh event badge count (respecting current filters)
                if (typeof window.refreshEventBadge === 'function') {
                    window.refreshEventBadge();
                }
            })
            .catch(function(err) {
                if (refreshId !== htmlRefreshId) return;
                console.warn('Auto-refresh failed:', err);
            })
            .then(function() {
                if (refreshId === htmlRefreshId) forcedRefresh = false;
            });
    }

    if (currentView === 'live') startAutoRefresh();

    /* ── Fast initial refresh while waiting for first poll ── */
    (function() {
        var waiting = document.querySelector('#view-dashboard .waiting');
        if (!waiting) return;
        var fastTimer = setInterval(function() {
            if (document.hidden) return;
            refreshData();
            /* Stop fast polling once waiting spinner is gone */
            if (!document.querySelector('#view-dashboard .waiting')) {
                clearInterval(fastTimer);
            }
        }, 5000);
        /* Safety: stop after 5 minutes regardless */
        setTimeout(function() { clearInterval(fastTimer); }, 300000);
    })();

    /* ── Manual Poll (Refresh Button) ── */
    var refreshBtn = document.getElementById('refresh-btn');
    if (refreshBtn) {
        refreshBtn.addEventListener('click', function() {
            if (refreshBtn.disabled) return;
            refreshBtn.disabled = true;
            refreshBtn.classList.add('spinning');
            fetch(docsightUrl('/api/poll'), {method: 'POST'})
                .then(function(r) { return redirectIfLoginRequired(r) ? null : r.json(); })
                .then(function(data) {
                    if (!data) return;
                    if (data.success) {
                        showToast(T.refresh_success, 'success');
                        refreshData(true);
                    } else {
                        showToast(data.error || 'Error', 'error');
                    }
                })
                .catch(function() { showToast(T.network_error, 'error'); })
                .finally(function() {
                    refreshBtn.classList.remove('spinning');
                    setTimeout(function() {
                        if (navigator.onLine && window.__DOCSIGHT_OFFLINE_SHELL__ !== true) refreshBtn.disabled = false;
                    }, 10000);
                });
        });
    }

    /* type: 'success' (also 'ok' or true), 'error' (also false) or 'info', so callers
       written for the settings page's boolean showToast read the same here.
       options.action {label, onClick} adds a button (Undo) and keeps the toast for
       options.duration (6 s); hovering or focusing it pauses the time, so keyboard
       users reach the button. options.onExpire runs when the time runs out without
       the action, and also when a newer toast replaces this one. */
    var toastTimer = null;
    var toastState = null;
    function hideToast() {
        clearTimeout(toastTimer);
        toastState = null;
        document.getElementById('toast').classList.remove('show');
    }
    function startToastTimer(state) {
        state.started = Date.now();
        clearTimeout(toastTimer);
        toastTimer = setTimeout(function() {
            if (toastState !== state) return;
            hideToast();
            if (state.onExpire) state.onExpire();
        }, state.remaining);
    }
    function showToast(msg, type, options) {
        var opts = options || {};
        var toast = document.getElementById('toast');
        var tone = type === false ? 'error' : ({ok: 'success', error: 'error', info: 'info'}[type] || 'success');
        // A replaced toast still settles what it was waiting for.
        var previous = toastState;
        if (previous && previous.onExpire) previous.onExpire();
        var state = {remaining: opts.duration || (opts.action ? 6000 : 3000), onExpire: opts.onExpire || null};
        toastState = state;
        toast.textContent = '';
        var text = document.createElement('span');
        text.className = 'toast-text';
        text.textContent = msg;
        toast.appendChild(text);
        if (opts.action) {
            var button = document.createElement('button');
            button.type = 'button';
            button.className = 'toast-action';
            button.textContent = opts.action.label;
            button.addEventListener('click', function() {
                if (toastState !== state) return;
                hideToast();
                opts.action.onClick();
            });
            toast.appendChild(button);
            var progress = document.createElement('span');
            progress.className = 'toast-progress';
            progress.setAttribute('aria-hidden', 'true');
            progress.style.animationDuration = state.remaining + 'ms';
            toast.appendChild(progress);
        }
        toast.className = 'toast toast-' + tone + ' show' + (opts.action ? ' toast-with-action' : '');
        startToastTimer(state);
    }
    function pauseToast() {
        var state = toastState;
        if (!state || state.paused) return;
        state.paused = true;
        clearTimeout(toastTimer);
        state.remaining = Math.max(1000, state.remaining - (Date.now() - state.started));
        document.getElementById('toast').classList.add('toast-paused');
    }
    function resumeToast(event) {
        var state = toastState;
        var toast = document.getElementById('toast');
        if (!state || !state.paused || toast.matches(':hover') || toast.contains(event && event.relatedTarget)) return;
        state.paused = false;
        toast.classList.remove('toast-paused');
        startToastTimer(state);
    }
    (function() {
        var toast = document.getElementById('toast');
        if (!toast) return;
        toast.addEventListener('mouseenter', pauseToast);
        toast.addEventListener('focusin', pauseToast);
        toast.addEventListener('mouseleave', resumeToast);
        toast.addEventListener('focusout', resumeToast);
    })();
    window.showToast = showToast;

    /* ── Init ── */
    // Store initial hash for deferred routing (after external scripts load)
    var _initHash = viewFromHash();
    window._pendingView = (_initHash && _initHash !== 'live') ? _initHash : null;

    document.addEventListener('DOMContentLoaded', function() {
        DOCSightNav.sync(currentView || 'live');
    });

})();
