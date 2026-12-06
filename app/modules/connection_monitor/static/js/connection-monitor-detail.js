/**
 * Connection Monitor detail view: one number per target, one latency chart, the outage list.
 * Fetches all targets in parallel; zooming the chart narrows the numbers to the visible period.
 */
/* global CMCharts, DOCSightWindowShift, charts */
(function() {
    'use strict';

    var currentRange = 3600; // 1h default
    var targets = null; // the enabled targets, null until the target list loaded
    var refreshTimer = null;
    var lastResolution = 'raw';
    var pinnedDayView = null; // { date: 'YYYY-MM-DD', start: epoch, end: epoch } when viewing a pinned day
    var cmWindow = null; // the arrows next to the range tabs; created in init()
    var lastTargetData = null; // the targets with their range statistics, as last drawn
    var chartView = null; // {start, end} while the chart is zoomed, null for the whole range
    var EXPERT_STORAGE_KEY = 'docsight.connectionMonitor.expert';

    // End of the shown window in epoch seconds: now, or the past end the arrows moved to.
    function windowEnd() {
        var end = cmWindow && cmWindow.param();
        return end ? DOCSightWindowShift.fromParam(end) / 1000 : Date.now() / 1000;
    }

    function inPastWindow() {
        return !!(cmWindow && cmWindow.param());
    }

    function writeViewState() {
        var tab = document.querySelector('#cm-range-tabs .segmented-option.active');
        docsightWriteViewState('connection-monitor', {
            range: tab ? tab.textContent.trim() : null,
            end: cmWindow ? cmWindow.param() : null
        });
    }

    function updateRefreshInterval() {
        if (refreshTimer) clearInterval(refreshTimer);
        // Pinned days and windows in the past do not change; only "now" refreshes.
        if (pinnedDayView || inPastWindow()) return;
        var interval = currentRange <= 86400 ? 10000 : 60000;
        refreshTimer = setInterval(function() {
            var view = document.getElementById('cm-detail-view');
            if (view && view.closest('.view.active')) {
                loadData();
            }
        }, interval);
    }

    function getMaxPointsForRange(seconds) {
        return seconds >= 86400 ? 1440 : 0;
    }

    /* The range tabs are a data-pill-action group; the selected tab carries the range. */
    window.cmRangeTabSelected = function() {
        var tab = document.querySelector('#cm-range-tabs .segmented-option.active');
        if (!tab) return;
        writeViewState();
        window.cmSetRange(tab, Number(tab.getAttribute('data-cm-range')));
    };

    /* "#connection-monitor?range=7d&end=2026-10-05T20:00" opens the monitor with that window. */
    function applyRangeFromUrl() {
        var state = docsightReadViewState('connection-monitor');
        var range = state.range;
        var tab = Array.prototype.find.call(document.querySelectorAll('#cm-range-tabs .segmented-option'), function(b) {
            return b.textContent.trim() === range;
        });
        if (cmWindow) cmWindow.restore(state.end);
        if (!tab) return;
        currentRange = Number(tab.getAttribute('data-cm-range'));
        syncSegments('cm-range-tabs', function(b) { return b === tab; });
    }

    window.cmSetRange = function(btn, seconds) {
        // Choosing the shown range again reloads it and keeps a zoom; another range starts whole.
        if (seconds !== currentRange || pinnedDayView) resetView();
        pinnedDayView = null;
        currentRange = seconds;
        document.querySelectorAll('[data-cm-range]').forEach(function(b) {
            b.classList.remove('active');
        });
        btn.classList.add('active');
        if (cmWindow) cmWindow.sync();
        updatePinButton();
        loadData();
        updateRefreshInterval();
    };

    function getExportWindow() {
        if (pinnedDayView) {
            return { start: pinnedDayView.start, end: pinnedDayView.end };
        }
        var end = windowEnd();
        return { start: end - currentRange, end: end };
    }

    function triggerExport(url) {
        var a = document.createElement('a');
        a.href = url;
        a.download = '';
        document.body.appendChild(a);
        a.click();
        document.body.removeChild(a);
    }

    window.cmExportCsv = function(targetId) {
        var range = getExportWindow();
        triggerExport(docsightUrl('/api/connection-monitor/export/' + targetId + '?start=' + range.start + '&end=' + range.end + '&resolution=' + lastResolution));
    };

    window.cmExportRawLog = function(targetId) {
        var range = getExportWindow();
        triggerExport(docsightUrl('/api/connection-monitor/export/' + targetId + '?start=' + range.start + '&end=' + range.end + '&resolution=raw&format=pinglog'));
    };

    // --- Pin Button ---

    function pinCurrentDay() {
        var ts = Math.floor(Date.now() / 1000);
        docsightJson('/api/connection-monitor/pinned-days', {
            method: 'POST',
            headers: { 'Content-Type': 'application/json' },
            body: JSON.stringify({ timestamp: ts })
        }).then(loadPinnedDays, showRequestError);
    }

    function failureText() {
        return T.network_error;
    }

    function showRequestError() {
        showToast(failureText(), 'error');
    }

    function updatePinButton() {
        var btn = document.getElementById('cm-pin-day-btn');
        var bar = document.getElementById('cm-pinned-days-bar');
        var daysContainer = document.getElementById('cm-pinned-days');
        var label = document.getElementById('cm-pinned-label');
        if (!btn || !bar || !daysContainer) return;

        // "Pin this day" pins today, so it only fits the 1d window that ends now.
        var showPinAction = currentRange === 86400 && !pinnedDayView && !inPastWindow();
        var hasPinnedDays = daysContainer.children.length > 0;

        btn.hidden = !showPinAction;
        if (label) label.hidden = !hasPinnedDays;
        bar.hidden = !(showPinAction || hasPinnedDays);
    }

    // --- Pinned Days Bar ---

    function loadPinnedDays() {
        docsightJson('/api/connection-monitor/pinned-days')
            .then(renderPinnedDays)
            .catch(function() {}); // The bar only adds shortcuts; the view works without it.
    }

    function renderPinnedDays(days) {
        var bar = document.getElementById('cm-pinned-days-bar');
        var container = document.getElementById('cm-pinned-days');
        if (!bar || !container) return;

        container.textContent = '';
        if (days.length === 0) {
            updatePinButton();
            return;
        }

        days.forEach(function(day) {
            var chip = document.createElement('span');
            chip.className = 'cm-pinned-chip';

            var viewBtn = document.createElement('button');
            viewBtn.type = 'button';
            viewBtn.className = 'cm-chip-btn';
            viewBtn.setAttribute('aria-pressed', pinnedDayView && pinnedDayView.date === day.date ? 'true' : 'false');
            if (pinnedDayView && pinnedDayView.date === day.date) {
                viewBtn.classList.add('active');
            }

            var label = day.label ? day.date + ' (' + day.label + ')' : day.date;
            var textSpan = document.createElement('span');
            textSpan.textContent = label;
            viewBtn.appendChild(textSpan);
            viewBtn.onclick = function() {
                viewPinnedDay(day.date, day.utc_start, day.utc_end);
            };

            var removeBtn = document.createElement('button');
            removeBtn.type = 'button';
            removeBtn.textContent = '\u00d7';
            removeBtn.className = 'cm-chip-remove';
            var removeLabelRoot = document.getElementById('cm-detail-view');
            var removeLabel = removeLabelRoot ? (removeLabelRoot.dataset.lRemove || 'Remove') : 'Remove';
            removeBtn.setAttribute('aria-label', removeLabel + ' ' + label);
            removeBtn.onclick = function(e) {
                e.stopPropagation();
                var removedActiveDay = pinnedDayView && pinnedDayView.date === day.date;
                docsightJson('/api/connection-monitor/pinned-days/' + day.date, { method: 'DELETE' })
                    .then(function() {
                        if (removedActiveDay) {
                            resetView();
                            pinnedDayView = null;
                            syncSegments('cm-range-tabs', function(b) { return Number(b.dataset.cmRange) === currentRange; });
                            updatePinButton();
                            loadData();
                            updateRefreshInterval();
                        }
                        loadPinnedDays();
                    }, showRequestError);
            };

            chip.appendChild(viewBtn);
            chip.appendChild(removeBtn);
            container.appendChild(chip);
        });
        updatePinButton();
    }

    function viewPinnedDay(dateStr, utcStart, utcEnd) {
        resetView();
        pinnedDayView = {
            date: dateStr,
            start: utcStart,
            end: utcEnd
        };
        // A pinned day replaces a past window; the arrows start from now again.
        if (cmWindow) cmWindow.restore(null);
        writeViewState();

        // Deactivate range buttons
        document.querySelectorAll('[data-cm-range]').forEach(function(b) {
            b.classList.remove('active');
        });
        updatePinButton();

        if (refreshTimer) { clearInterval(refreshTimer); refreshTimer = null; }

        loadData();
        loadPinnedDays(); // refresh to highlight active
    }

    function init() {
        cmWindow = DOCSightWindowShift.create('cm', {
            hours: function() { return currentRange / 3600; },
            onChange: function() {
                resetView();
                // Stepping from a pinned day goes back to the range tabs.
                if (pinnedDayView) {
                    pinnedDayView = null;
                    syncSegments('cm-range-tabs', function(b) { return Number(b.dataset.cmRange) === currentRange; });
                    loadPinnedDays();
                }
                writeViewState();
                updatePinButton();
                loadData();
                updateRefreshInterval();
            },
            swipeArea: document.getElementById('cm-charts-section')
        });

        var pinBtn = document.getElementById('cm-pin-day-btn');
        if (pinBtn) {
            pinBtn.onclick = pinCurrentDay;
        }

        // The download menu closes on Escape and on a click elsewhere.
        var more = document.getElementById('cm-more');
        if (more && !more.dataset.bound) {
            more.dataset.bound = '1';
            document.addEventListener('click', function(event) {
                if (more.open && !more.contains(event.target)) more.open = false;
            });
            more.addEventListener('keydown', function(event) {
                if (event.key !== 'Escape' || !more.open) return;
                more.open = false;
                more.querySelector('summary').focus();
            });
        }

        var expert = document.getElementById('cm-expert-switch');
        if (expert && !expert.dataset.bound) {
            expert.dataset.bound = '1';
            var stored = false;
            try { stored = window.localStorage.getItem(EXPERT_STORAGE_KEY) === '1'; } catch (e) { /* optional */ }
            setExpert(stored);
            window.addEventListener('pagehide', stopHops);
            document.addEventListener('visibilitychange', function() { syncHops(); });
            var view = document.getElementById('cm-detail-view').closest('.view');
            var shown = view.classList.contains('active');
            new MutationObserver(function() {
                if (view.classList.contains('active') === shown) return;
                shown = !shown;
                syncHops();
            }).observe(view, {attributes: true, attributeFilter: ['class']});
            document.getElementById('cm-hops-continue').addEventListener('click', function() { syncHops(true); });
            document.querySelectorAll('#cm-hops-mode [data-hops-mode]').forEach(function(button) {
                button.addEventListener('click', function() {
                    if (button.dataset.hopsMode === hopMode) return;
                    hopMode = button.dataset.hopsMode;
                    selectSegment(button);
                    // The other view's table is not shown while this one loads.
                    document.getElementById('cm-hops-table').hidden = true;
                    document.getElementById('cm-hops-status').textContent = '';
                    syncHops();
                });
            });
            expert.addEventListener('click', function() {
                var on = expert.getAttribute('aria-checked') !== 'true';
                setExpert(on);
                try { window.localStorage.setItem(EXPERT_STORAGE_KEY, on ? '1' : '0'); } catch (e) { /* optional */ }
            });
            // Escape shows the whole range again while the monitor is shown, the focus is in it (or
            // nowhere), and nothing else that closes with Escape is open: the download menu, a hint
            // or an open dialog or side panel (they close on Escape themselves).
            document.addEventListener('keydown', function(event) {
                if (event.key !== 'Escape' || !chartView || event.defaultPrevented) return;
                var view = document.getElementById('cm-detail-view');
                var focus = document.activeElement;
                if (!view.closest('.view.active') || (focus && focus !== document.body && !view.contains(focus))) return;
                if (event.target.closest('#cm-more, .glossary-hint') || document.querySelector('dialog[open], [role="dialog"]:not([hidden])')) return;
                CMCharts.resetZoom('cm-combined-chart');
            });
            // Line colors come from the theme; a theme switch draws a shown chart again.
            new MutationObserver(function() {
                var section = document.getElementById('cm-charts-section');
                if (lastTargetData && !section.hidden && section.closest('.view.active')) CMCharts.redraw();
            }).observe(document.documentElement, {attributes: true, attributeFilter: ['data-theme']});
        }

        docsightJson('/api/connection-monitor/capability')
            .then(function(data) {
                var el = document.getElementById('cm-capability-info');
                if (!el) return;
                var isTcp = data.method === 'tcp';
                var label = isTcp
                    ? (el.dataset.methodTcp || 'TCP')
                    : (el.dataset.methodIcmp || 'ICMP');

                // Badge
                var badge = document.createElement('span');
                badge.className = 'cm-mode-badge ' + (isTcp ? 'tcp' : 'icmp');
                badge.textContent = (el.dataset.modeBadge || '{method} mode').replace('{method}', label);
                el.appendChild(badge);

                // Glossary hint with popover (only for TCP)
                if (isTcp && el.dataset.hintTcp) {
                    var hint = document.createElement('span');
                    hint.className = 'glossary-hint';
                    var icon = document.createElement('i');
                    icon.setAttribute('data-lucide', 'info');
                    var popover = document.createElement('div');
                    popover.className = 'glossary-popover';
                    popover.textContent = el.dataset.hintTcp;
                    hint.appendChild(icon);
                    hint.appendChild(popover);
                    el.appendChild(hint);
                    if (window.lucide) lucide.createIcons({nodes: [hint]});
                    if (typeof window.initGlossaryHints === 'function') window.initGlossaryHints();
                }
            })
            .catch(function() {}); // Without the probe mode badge the view still works.

        applyRangeFromUrl();
        loadTargets();
        loadPinnedDays();

        updateRefreshInterval();
    }

    var targetSeq = 0;

    function loadTargets() {
        // A refresh or range change can start another load; only the latest one may draw.
        var seq = ++targetSeq;
        docsightJson('/api/connection-monitor/targets')
            .then(function(data) {
                if (seq !== targetSeq) return;
                targets = data.filter(function(t) { return t.enabled; });
                if (targets.length > 0) {
                    loadData();
                    updatePinButton();
                    initTracerouteTargetSelect();
                } else {
                    showNoData('targets');
                }
            })
            .catch(function() {
                if (seq === targetSeq) showNoData('error', loadTargets);
            });
    }

    var loadSeq = 0;

    function loadData() {
        // Until a target list loaded, refreshes and range changes try the list again.
        if (!targets) { loadTargets(); return; }
        if (targets.length === 0) { showNoData('targets'); return; }
        // Steps, range clicks and the refresh overlap; only the latest load may draw.
        var seq = ++loadSeq;

        var start, end;
        if (pinnedDayView) {
            start = pinnedDayView.start;
            end = pinnedDayView.end;
        } else {
            end = windowEnd();
            start = end - currentRange;
        }
        var maxPoints = pinnedDayView ? 0 : getMaxPointsForRange(currentRange);

        // Fetch samples for ALL targets in parallel
        var samplePromises = targets.map(function(t) {
            var query = '?start=' + start + '&end=' + end + '&limit=0';
            if (pinnedDayView) {
                query += '&resolution=raw';
            } else if (maxPoints > 0) {
                query += '&max_points=' + maxPoints;
            }
            return docsightJson('/api/connection-monitor/samples/' + t.id + query)
                .then(function(data) { return { target: t, samples: data.samples, meta: data.meta }; });
        });

        var statsPromise = docsightJson('/api/connection-monitor/stats?start=' + start + '&end=' + end);

        // Fetch outages for ALL targets in parallel
        var outagePromises = targets.map(function(t) {
            return docsightJson('/api/connection-monitor/outages/' + t.id + '?start=' + start + '&end=' + end)
                .then(function(outages) { return { target: t, outages: outages }; });
        });

        Promise.all([Promise.all(samplePromises), Promise.all(outagePromises), statsPromise])
            .then(function(results) {
                if (seq !== loadSeq) return;
                var allTargetData = results[0];
                var allOutageData = results[1];
                var statsByTarget = results[2] || {};

                allTargetData.forEach(function(td) {
                    td.stats = statsByTarget[td.target.id] || null;
                });

                var hasSamples = allTargetData.some(function(td) {
                    return td.samples && td.samples.length > 0;
                });
                if (!hasSamples) { showNoData('range'); return; }

                var meta = allTargetData.length > 0 ? allTargetData[0].meta : null;
                if (meta && meta.resolution) lastResolution = meta.resolution;
                lastWindow = {start: start, end: end};
                hideNoData();
                lastTargetData = allTargetData;
                if (!chartView) renderNumbers(allTargetData);
                var outages = renderOutages(groupOutages(allOutageData));
                var chartRange = pinnedDayView ? 86400 : currentRange;
                CMCharts.renderCombinedChart('cm-combined-chart', allTargetData, chartRange, outages, {
                    onView: showChartView,
                    onOutage: openOutage
                });
                renderExportLinks();
                renderRawLogLinks();
                renderResolutionIndicator(meta);
            })
            .catch(function() {
                if (seq === loadSeq) showNoData('error', loadData);
            });
    }

    function textEl(tag, className, text) {
        var el = document.createElement(tag);
        if (className) el.className = className;
        if (text != null) el.textContent = text;
        return el;
    }

    function formatMs(value) {
        return value == null ? '\u2013' : value.toFixed(value < 100 ? 1 : 0);
    }

    /* One number per target: average latency of the visible period, P95 and loss below.
       Pressing a number shows or hides the target in the chart; the numbers are its legend. */
    function renderNumbers(allTargetData, viewStats) {
        var container = document.getElementById('cm-target-numbers');
        if (!container || !allTargetData) return;
        var lossLabel = container.dataset.lLoss || '{value} loss';
        container.textContent = '';
        allTargetData.forEach(function(td, index) {
            var stats = (viewStats ? viewStats[td.target.id] : td.stats) || {};
            var pct = stats.packet_loss_pct;
            var item = document.createElement('button');
            item.type = 'button';
            item.className = 'cm-number';
            item.setAttribute('aria-pressed', String(!CMCharts.isTargetHidden(td.target.id)));
            item.dataset.targetId = td.target.id;
            var label = item.appendChild(textEl('span', 'cm-number-label'));
            label.appendChild(textEl('span', 'cm-number-dot')).style.background = 'var(' + CMCharts.seriesToken(index) + ')';
            label.appendChild(textEl('span', 'cm-number-name', td.target.label));
            var value = item.appendChild(textEl('span', 'cm-number-value', formatMs(stats.avg_latency_ms)));
            if (stats.avg_latency_ms != null) {
                value.appendChild(document.createTextNode(' '));
                value.appendChild(textEl('small', '', container.dataset.lAvg || 'ms avg'));
            }
            item.appendChild(textEl('span', 'cm-number-facts', 'P95 ' + formatMs(stats.p95_latency_ms) + ' ms \u00b7 '))
                .appendChild(textEl('span', 'cm-number-loss' + (pct > 0 ? ' is-loss' : ''),
                    lossLabel.replace('{value}', pct != null ? pct.toFixed(2) + ' %' : '\u2013')));
            item.addEventListener('click', function() {
                var show = item.getAttribute('aria-pressed') !== 'true';
                item.setAttribute('aria-pressed', String(show));
                CMCharts.setTargetHidden(td.target.id, !show);
            });
            container.appendChild(item);
        });
    }

    var viewSeq = 0;
    var shownViewKey = null; // the zoom the numbers belong to, per data load

    /* The chart reports its visible period after a zoom; the numbers follow it. A restored zoom
       can be reported twice for one load; it is fetched once. */
    function showChartView(view) {
        var key = (view ? view.start + ':' + view.end : 'all') + ':' + loadSeq;
        if (key === shownViewKey) return;
        shownViewKey = key;
        var seq = ++viewSeq;
        var wasZoomed = !!chartView;
        chartView = view;
        // Every chart draw reports its view once, so the recorded hops follow each load and zoom.
        if (hopMode === 'period') syncHops();
        var line = document.getElementById('cm-view-line');
        if (!view) {
            // Already on the whole range: the numbers of this load are shown.
            if (!wasZoomed && line.firstChild) return;
            line.textContent = '';
            line.appendChild(textEl('span', 'cm-zoom-hint', line.dataset.lHint || ''));
            if (wasZoomed) renderNumbers(lastTargetData);
            return;
        }
        line.textContent = '';
        line.appendChild(textEl('span', '', (line.dataset.lSelection || '{start} to {end}')
            .replace('{start}', formatDocsightTime(view.start, 'datetime'))
            .replace('{end}', formatDocsightTime(view.end, 'datetime'))));
        var clear = line.appendChild(textEl('button', 'cm-view-clear', line.dataset.lClear || 'Show whole range'));
        clear.type = 'button';
        clear.addEventListener('click', function() {
            CMCharts.resetZoom('cm-combined-chart');
            document.getElementById('cm-combined-chart').focus(); // the button is gone; the chart keeps the focus
        });
        docsightJson('/api/connection-monitor/stats?start=' + view.start + '&end=' + view.end)
            .then(function(stats) { if (seq === viewSeq) renderNumbers(lastTargetData, stats || {}); })
            .catch(function() {
                // The numbers stay on the whole range and say so.
                if (seq !== viewSeq) return;
                shownViewKey = null; // the same zoom can be tried again
                renderNumbers(lastTargetData);
                line.appendChild(textEl('span', 'cm-view-error', failureText()));
            });
    }

    /* Back to the whole range without drawing: a new range, window or pinned day follows, or no chart is shown. */
    function resetView() {
        ++viewSeq;
        chartView = null;
        shownViewKey = null;
        var chart = charts['cm-combined-chart'];
        if (chart) chart._zoomRange = null;
        document.getElementById('cm-view-line').textContent = '';
    }

    function setExpert(on) {
        var expert = document.getElementById('cm-expert-switch');
        var panel = document.getElementById('cm-traceroute-panel');
        if (expert) expert.setAttribute('aria-checked', String(on));
        // Only a change of what is shown starts or stops the hops; loads and zooms reach them through the chart.
        if (!panel || panel.hidden === !on) return;
        panel.hidden = !on;
        syncHops();
    }

    function renderExportLinks() {
        var container = document.getElementById('cm-export-links');
        if (!container) return;
        container.textContent = '';
        targets.forEach(function(t) {
            var btn = document.createElement('button');
            btn.type = 'button';
            btn.className = 'cm-more-item';
            btn.textContent = t.label;
            btn.onclick = function() { closeMoreMenu(); window.cmExportCsv(t.id); };
            container.appendChild(btn);
        });
    }

    function closeMoreMenu() {
        var more = document.getElementById('cm-more');
        if (more) more.open = false;
    }

    function renderRawLogLinks() {
        var container = document.getElementById('cm-raw-log-links');
        if (!container) return;
        var root = document.getElementById('cm-detail-view');
        var downloadLabel = root ? (root.dataset.lRawLogDownload || 'Download raw log') : 'Download raw log';
        container.textContent = '';
        targets.forEach(function(t) {
            var btn = document.createElement('button');
            btn.type = 'button';
            btn.className = 'cm-more-item';
            btn.textContent = t.label;
            btn.setAttribute('aria-label', downloadLabel + ': ' + t.label);
            btn.onclick = function() { closeMoreMenu(); window.cmExportRawLog(t.id); };
            container.appendChild(btn);
        });
    }

    /* Outages of several targets that start within 60 s of each other are one outage. */
    function groupOutages(allOutageData) {
        var flat = [];
        allOutageData.forEach(function(od) {
            (od.outages || []).forEach(function(o) { flat.push({ target: od.target, outage: o }); });
        });
        flat.sort(function(a, b) { return (a.outage.start || 0) - (b.outage.start || 0); });

        var grouped = [];
        flat.forEach(function(item) {
            var o = item.outage;
            var g = grouped.find(function(other) { return Math.abs((other.start || 0) - (o.start || 0)) < 60; });
            if (g) {
                if (g.targets.indexOf(item.target) === -1) g.targets.push(item.target);
                // Use widest window
                if (o.end && g.end && o.end > g.end) g.end = o.end;
                if (!o.end) { g.end = null; g.ongoing = true; }
                g.duration = Math.max(g.duration || 0, o.duration_seconds || 0);
            } else {
                grouped.push({ targets: [item.target], start: o.start, end: o.end, duration: o.duration_seconds || 0, ongoing: !o.end });
            }
        });
        grouped.forEach(function(g) { g.end = g.end || Date.now() / 1000; });
        return grouped.sort(function(a, b) { return (b.start || 0) - (a.start || 0); });
    }

    var shownOutages = [];

    // An outage is known by its start, so one that another target joins stays open and focused.
    function outageKey(g) {
        return String(g.start);
    }

    /* Returns the outages as listed. A refresh that brings the same outages keeps the list, so open
       entries and the focus stay; otherwise open entries and the focused one are restored. */
    function renderOutages(grouped) {
        var list = document.getElementById('cm-outage-list');
        var signature = grouped.map(function(g) {
            return outageKey(g) + ':' + g.targets.map(function(t) { return t.id; }) + ':' + (g.ongoing ? '' : g.end);
        }).join('|');
        if (list.dataset.signature === signature) {
            shownOutages.forEach(function(g, i) { g.end = grouped[i].end; });
            return shownOutages;
        }
        var open = {};
        var focused = null;
        shownOutages.forEach(function(g) {
            if (g.row.getAttribute('aria-expanded') === 'true') open[outageKey(g)] = true;
            if (g.row === document.activeElement) focused = outageKey(g);
        });
        list.dataset.signature = signature;
        shownOutages = grouped;
        list.textContent = '';
        if (grouped.length === 0) {
            list.appendChild(textEl('li', 'cm-outage-empty', T['docsight.connection_monitor.cm_outage_none']));
            return grouped;
        }
        grouped.forEach(function(g, index) {
            var item = document.createElement('li');
            var row = textEl('button', 'cm-outage-row');
            row.type = 'button';
            row.setAttribute('aria-expanded', 'false');
            row.setAttribute('aria-controls', 'cm-outage-detail-' + index);
            [
                ['cm-outage-when', formatDocsightTime(g.start, 'datetime', true)],
                ['cm-outage-duration' + (g.ongoing ? ' cm-outage-ongoing' : ''),
                    g.ongoing ? T['docsight.connection_monitor.cm_outage_ongoing'] : (g.duration ? formatDuration(g.duration) : '\u2014')],
                ['cm-outage-targets', g.targets.map(function(t) { return t.label; }).join(', ')]
            ].forEach(function(cell) { row.appendChild(textEl('span', cell[0], cell[1])); });
            var detail = textEl('div', 'cm-outage-detail');
            detail.id = 'cm-outage-detail-' + index;
            detail.hidden = true;
            row.addEventListener('click', function() { toggleOutage(g, row, detail); });
            g.row = row;
            item.appendChild(row);
            item.appendChild(detail);
            list.appendChild(item);
            if (open[outageKey(g)]) toggleOutage(g, row, detail);
            if (focused === outageKey(g)) row.focus({ preventScroll: true });
        });
        return grouped;
    }

    /* Opens the outage the chart band belongs to and brings it into view. */
    function openOutage(g) {
        if (!g.row) return;
        if (g.row.getAttribute('aria-expanded') !== 'true') g.row.click();
        g.row.scrollIntoView({ block: 'center', behavior: matchMedia('(prefers-reduced-motion: reduce)').matches ? 'auto' : 'smooth' });
        g.row.focus({ preventScroll: true });
    }

    /* An outage shows the traceroutes recorded when it was detected, one per target that has one.
       A failed request says so; opening the outage again loads it again. */
    function toggleOutage(g, row, detail) {
        var open = row.getAttribute('aria-expanded') !== 'true';
        row.setAttribute('aria-expanded', String(open));
        detail.hidden = !open;
        if (!open || detail.dataset.loaded) return;
        // Opening again while a load runs starts a new one; only the latest may write.
        var seq = detail.dataset.seq = String(Number(detail.dataset.seq || 0) + 1);
        var current = function() { return detail.dataset.seq === seq; };
        detail.className = 'cm-outage-detail';
        detail.textContent = '';
        var query = '?start=' + (g.start - 60) + '&end=' + (g.end + 600) + '&limit=10';
        Promise.all(g.targets.map(function(t) {
            return docsightJson('/api/connection-monitor/traces/' + t.id + query).then(function(traces) {
                return { target: t, trace: traces.find(function(trace) { return trace.trigger_reason === 'outage'; }) };
            });
        })).then(function(results) {
            if (!current()) return;
            var found = results.filter(function(r) { return r.trace; });
            if (!found.length) {
                detail.classList.add('cm-muted');
                detail.textContent = document.getElementById('cm-outage-panel').dataset.lNoTrace || '';
                return;
            }
            return Promise.all(found.map(function(r) {
                var block = detail.appendChild(textEl('div', 'cm-outage-trace'));
                block.appendChild(textEl('p', 'cm-outage-trace-target', r.target.label));
                return renderTraceHops(block, r.trace.id);
            }));
        }).then(function() {
            if (current()) detail.dataset.loaded = '1';
        }).catch(function() {
            if (!current()) return;
            detail.textContent = '';
            detail.appendChild(textEl('p', 'dt-empty', failureText()));
        });
    }

    function appendMessageRow(tbody, columns, text) {
        var row = document.createElement('tr');
        var cell = document.createElement('td');
        cell.colSpan = columns;
        cell.className = 'dt-empty';
        cell.textContent = text;
        row.appendChild(cell);
        tbody.appendChild(row);
    }

    // Outage durations arrive with one decimal; whole seconds keep the output clean.
    function formatDuration(seconds) {
        seconds = Math.round(seconds);
        var h = Math.floor(seconds / 3600);
        var m = Math.floor((seconds % 3600) / 60);
        var s = seconds % 60;
        if (typeof Intl.DurationFormat === 'function') {
            try {
                return new Intl.DurationFormat(document.documentElement.lang || undefined, {style: 'narrow'})
                    .format(h ? {hours: h, minutes: m} : {minutes: m, seconds: s});
            } catch (error) { /* invalid page language: use the fallback */ }
        }
        if (seconds < 60) return s + 's';
        if (seconds < 3600) return m + 'm ' + s + 's';
        return h + 'h ' + m + 'm';
    }

    function renderResolutionIndicator(meta) {
        var el = document.getElementById('cm-resolution-indicator');
        if (!el || !meta) return;
        var labels = {
            'raw': el.dataset.labelRaw || 'Raw samples',
            '1min': el.dataset.label1min || '1-min averages',
            '5min': el.dataset.label5min || '5-min averages',
            '1hr': el.dataset.label1hr || '1-hour averages'
        };
        if (pinnedDayView) {
            el.textContent = T['docsight.connection_monitor.cm_pinned_day_status'].replace('{date}', pinnedDayView.date);
            el.style.display = 'block';
            return;
        }
        if (meta.mixed && Array.isArray(meta.tiers_used) && meta.tiers_used.length > 0) {
            el.textContent = meta.tiers_used.map(function(tier) {
                return labels[tier] || tier;
            }).join(' + ');
        } else {
            el.textContent = labels[meta.resolution] || meta.resolution;
        }
        el.style.display = 'block';
    }

    /* 'targets': nothing enabled to probe; 'range': targets, but no samples in the period;
       'error': the request failed, `retry` repeats it. */
    function showNoData(kind, retry) {
        var noData = document.getElementById('cm-no-data');
        var chartsEl = document.getElementById('cm-charts-section');
        var outagePanel = document.getElementById('cm-outage-panel');
        var more = document.getElementById('cm-more');
        var resolutionEl = document.getElementById('cm-resolution-indicator');
        if (noData && kind === 'error') {
            DOCSightEmptyState.showError(noData, {retry: retry});
        } else if (noData && kind === 'range') {
            DOCSightEmptyState.showRange(noData, {tabs: 'cm-range-tabs', text: noData.dataset.rangeText, glossary: 'connection_monitor'});
        } else if (noData) {
            DOCSightEmptyState.show(noData, {
                icon: 'radar',
                title: noData.dataset.emptyTitle,
                text: noData.dataset.emptyText,
                action: {label: noData.dataset.emptyAction, href: noData.dataset.emptyHref},
                glossary: 'connection_monitor'
            });
        }
        resetView();
        lastTargetData = null;
        if (chartsEl) chartsEl.hidden = true;
        if (outagePanel) outagePanel.hidden = true;
        document.getElementById('cm-traceroute-panel').hidden = true;
        stopHops();
        if (more) { more.open = false; more.hidden = true; }
        ['cm-target-numbers', 'cm-outage-list', 'cm-export-links', 'cm-raw-log-links', 'cm-resolution-indicator'].forEach(function(id) {
            var el = document.getElementById(id);
            if (el) el.textContent = '';
        });
        shownOutages = [];
        delete document.getElementById('cm-outage-list').dataset.signature;
        if (resolutionEl) resolutionEl.style.display = 'none';
    }

    function hideNoData() {
        var noData = document.getElementById('cm-no-data');
        var chartsEl = document.getElementById('cm-charts-section');
        var outagePanel = document.getElementById('cm-outage-panel');
        var more = document.getElementById('cm-more');
        DOCSightEmptyState.hide(noData);
        if (chartsEl) chartsEl.hidden = false;
        if (outagePanel) outagePanel.hidden = false;
        if (more) more.hidden = false;
        setExpert(document.getElementById('cm-expert-switch').getAttribute('aria-checked') === 'true');
    }

    // --- Traceroute ---

    var trSelectedTargetId = null;
    var trResultTimer = null;

    function cmT(key, fallback) { return T['docsight.connection_monitor.traceroute.' + key] || fallback; }

    function initTracerouteTargetSelect() {
        var container = document.getElementById('cm-traceroute-target-select');
        if (!container || targets.length === 0) return;
        container.textContent = '';

        targets.forEach(function(t, i) {
            var btn = document.createElement('button');
            btn.className = 'cm-chip-btn' + (i === 0 ? ' active' : '');
            btn.textContent = t.label;
            btn.dataset.targetId = t.id;
            btn.onclick = function() {
                container.querySelectorAll('.cm-chip-btn').forEach(function(b) { b.classList.remove('active'); });
                btn.classList.add('active');
                trSelectedTargetId = t.id;
                loadTraceHistory();
                syncHops();
            };
            container.appendChild(btn);
        });

        trSelectedTargetId = targets[0].id;
        loadTraceHistory();
        syncHops();
    }

    /* Expert mode measures every hop to the selected target live. The server keeps measuring while
       this page asks every few seconds; turning expert mode off, leaving the view or hiding the tab
       stops it. After 15 minutes a measurement ends and goes on only when asked to. */
    var HOPS_POLL_MS = 5000;
    var hopTimer = null;
    var hopsTarget = null; // the target the server measures for this page, null while nothing runs
    var hopSeq = 0;
    var hopMode = 'live'; // 'period': the recorded hops of the chart's range or zoom
    var lastWindow = null; // the range of the latest load

    function stopHops() {
        ++hopSeq; // a request still on its way may neither draw nor plan the next one
        clearTimeout(hopTimer);
        if (hopsTarget) fetch(docsightUrl('/api/connection-monitor/hops/' + hopsTarget), {method: 'DELETE', keepalive: true}).catch(function() {});
        hopsTarget = null;
    }

    function syncHops(restart) {
        var panel = document.getElementById('cm-traceroute-panel');
        if (!trSelectedTargetId || !panel || panel.hidden || !panel.closest('.view.active')) {
            stopHops();
            return;
        }
        if (document.hidden) {
            // A hidden tab only pauses; the server ends the measurement if nobody asks for a minute.
            ++hopSeq;
            clearTimeout(hopTimer);
            return;
        }
        if (hopMode === 'period') {
            stopHops(); // nothing needs to be measured live meanwhile
            var view = chartView || lastWindow;
            if (!view) return;
            var periodSeq = ++hopSeq;
            docsightJson('/api/connection-monitor/hops/' + trSelectedTargetId + '?start=' + view.start + '&end=' + view.end)
                .then(function(data) { return data; }, function() { return {failure: true}; })
                .then(function(data) { if (periodSeq === hopSeq) renderHops(data); });
            return;
        }
        clearTimeout(hopTimer);
        // A new target takes over on the server; no stop request for the previous one.
        hopsTarget = trSelectedTargetId;
        var seq = ++hopSeq;
        // The body is always read, so a refusal does not keep the request open.
        fetch(docsightUrl('/api/connection-monitor/hops/' + hopsTarget + (restart === true ? '?restart=1' : '')), {method: 'POST'})
            .then(function(r) { return r.json().then(function(data) { return r.ok ? data : Promise.reject(r.status); }); })
            .then(function(data) { return data; }, function(status) { return {failure: status}; })
            .then(function(data) {
                if (seq !== hopSeq) return;
                renderHops(data);
                // Nothing measures any more once the measurement ended or cannot run here.
                if (data.expired || data.failure === 409) hopsTarget = null;
                else hopTimer = setTimeout(syncHops, HOPS_POLL_MS);
            });
    }

    function renderHops(data) {
        var box = document.getElementById('cm-hops');
        var table = document.getElementById('cm-hops-table');
        var tbody = document.getElementById('cm-hops-tbody');
        var target = targets.find(function(t) { return t.id === trSelectedTargetId; });
        var ok = !data.failure;
        document.getElementById('cm-hops-title').textContent = box.dataset.lTitle.replace('{target}', target ? target.label : '');
        var period = ok && !data.started;
        var none = period && !data.hops.length;
        document.getElementById('cm-hops-note').hidden = !(data.failure === 409 || (none && data.available === false));
        document.getElementById('cm-hops-ended').hidden = !data.expired;
        document.getElementById('cm-hops-unrecorded').hidden = !(none && !data.recording);
        document.getElementById('cm-hops-period-empty').hidden = !(none && data.recording && data.available !== false);
        var status = [];
        if (period) {
            // Buckets that overlap a short zoom count whole; the status says how coarse the values are.
            var resolution = document.getElementById('cm-resolution-indicator').dataset;
            if (data.hops.length && data.resolution) status.push(data.resolution >= 3600 ? resolution.label1hr : resolution.label5min);
        } else if (ok && !data.expired) {
            status.push(box.dataset.lStatus.replace('{time}', formatDocsightTime(data.started, 'time')).replace('{rounds}', data.rounds));
            if (data.failed) status.push(box.dataset.lFailed.replace('{count}', data.failed));
            if (data.rounds && !data.reached_target) status.push(box.dataset.lUnreached);
        } else if (!ok && data.failure !== 409) {
            status.push(failureText());
        }
        document.getElementById('cm-hops-status').textContent = status.join(' \u00b7 ');
        table.hidden = !ok || !data.hops.length;
        if (!ok) return;
        // Positions on a logarithmic scale from the decade below the fastest to the slowest answer.
        var fastest = data.hops.reduce(function(m, h) { return h.min_ms > 0 ? Math.min(m, h.min_ms) : m; }, Infinity);
        var low = Math.pow(10, Math.floor(Math.log10(isFinite(fastest) ? Math.max(fastest, 0.1) : 1)));
        var peak = data.hops.reduce(function(m, h) { return Math.max(m, h.max_ms || 0); }, low * 10);
        var pos = function(ms) { return (Math.log(Math.max(ms, low) / low) / Math.log(peak / low) * 100) + '%'; };
        tbody.textContent = '';
        data.hops.forEach(function(h) {
            var silent = h.avg_ms == null;
            var tr = document.createElement('tr');
            tr.appendChild(textEl('td', 'dt-num', String(h.hop_index)));
            var host = textEl('td', 'cm-hop-host');
            if (silent) {
                host.appendChild(textEl('span', 'cm-muted', '*')).setAttribute('aria-hidden', 'true');
                host.appendChild(textEl('span', 'sr-only', box.dataset.lNoAnswer));
            }
            h.addresses.forEach(function(a) {
                host.appendChild(textEl('span', 'cm-hop-name', a.host || a.ip));
                if (a.host) host.append(' ', textEl('span', 'cm-hop-ip', a.ip));
                host.append(' ');
            });
            tr.appendChild(host);
            tr.appendChild(textEl('td', 'dt-num', String(h.sent)));
            // A hop that never answers is shown as such, not as a loss: many routers do not answer probes.
            tr.appendChild(silent ? textEl('td', 'dt-num cm-muted', box.dataset.lNoAnswer)
                : textEl('td', 'dt-num' + (h.loss_pct > 0 ? ' cm-hop-loss' : ''), h.loss_pct.toFixed(2) + ' %'));
            tr.appendChild(textEl('td', 'dt-num', formatMs(h.avg_ms)));
            tr.appendChild(textEl('td', 'dt-num', formatMs(h.jitter_ms)));
            var range = textEl('td', 'cm-hop-range', silent ? '\u2013' : null);
            if (!silent) {
                var bar = textEl('span', 'cm-hop-bar');
                bar.setAttribute('aria-hidden', 'true');
                var span = bar.appendChild(document.createElement('i'));
                span.style.left = pos(h.min_ms);
                span.style.width = 'calc(' + pos(h.max_ms) + ' - ' + pos(h.min_ms) + ')';
                bar.appendChild(document.createElement('b')).style.left = pos(h.avg_ms);
                range.append(bar, textEl('span', 'cm-hop-range-text', formatMs(h.min_ms) + '\u2013' + formatMs(h.max_ms)));
            }
            tr.appendChild(range);
            tbody.appendChild(tr);
        });
        labelDataTable(table);
    }

    var traceSeq = 0;

    function loadTraceHistory() {
        if (!trSelectedTargetId) return;
        // Target clicks and manual runs overlap; only the latest load may draw.
        var seq = ++traceSeq;
        docsightJson('/api/connection-monitor/traces/' + trSelectedTargetId)
            .catch(function() { return null; })
            .then(function(traces) {
                if (seq === traceSeq) renderTraceHistory(traces);
            });
    }

    /* null: the request failed; pressing a target loads its history again. */
    function renderTraceHistory(traces) {
        var tbody = document.getElementById('cm-traceroute-tbody');
        var table = document.getElementById('cm-traceroute-table');
        var noTraces = document.getElementById('cm-traceroute-no-traces');
        if (!tbody || !table) return;

        tbody.textContent = '';

        if (traces && traces.length === 0) {
            table.hidden = true;
            if (noTraces) noTraces.style.display = 'block';
            return;
        }

        table.hidden = false;
        if (noTraces) noTraces.style.display = 'none';
        if (!traces) {
            appendMessageRow(tbody, 6, failureText());
            return;
        }

        // Find target label
        var targetLabel = '';
        targets.forEach(function(t) {
            if (t.id === trSelectedTargetId) targetLabel = t.label;
        });

        traces.forEach(function(trace) {
            var tr = document.createElement('tr');
            tr.className = 'cm-trace-row';

            var detailId = 'cm-trace-detail-' + String(trace.id).replace(/[^a-zA-Z0-9_-]/g, '-');
            var tdTarget = document.createElement('td');
            var toggleBtn = document.createElement('button');
            toggleBtn.type = 'button';
            toggleBtn.className = 'cm-trace-toggle';
            toggleBtn.textContent = targetLabel;
            toggleBtn.setAttribute('aria-expanded', 'false');
            toggleBtn.setAttribute('aria-controls', detailId);
            toggleBtn.onclick = function() { toggleTraceDetail(tr, trace.id, toggleBtn, detailId); };
            tdTarget.appendChild(toggleBtn);

            var tdTime = document.createElement('td');
            tdTime.textContent = formatDocsightTime(trace.timestamp, 'datetime', true);

            var tdHops = document.createElement('td');
            tdHops.className = 'dt-num';
            tdHops.textContent = trace.hop_count;

            var tdFp = document.createElement('td');
            tdFp.className = 'cm-fingerprint';
            tdFp.textContent = trace.route_fingerprint ? trace.route_fingerprint.substring(0, 12) : '\u2014';

            var tdReached = document.createElement('td');
            var reachedSpan = document.createElement('span');
            if (trace.reached_target) {
                reachedSpan.className = 'cm-reached-badge yes';
                reachedSpan.textContent = '\u2713';
            } else {
                reachedSpan.className = 'cm-reached-badge no';
                reachedSpan.textContent = '\u2717';
            }
            tdReached.appendChild(reachedSpan);

            var tdTrigger = document.createElement('td');
            tdTrigger.textContent = trace.trigger_reason ? cmT('trigger_' + trace.trigger_reason, trace.trigger_reason) : '\u2014';

            tr.appendChild(tdTarget);
            tr.appendChild(tdTime);
            tr.appendChild(tdHops);
            tr.appendChild(tdFp);
            tr.appendChild(tdReached);
            tr.appendChild(tdTrigger);
            tbody.appendChild(tr);
        });
        labelDataTable(document.getElementById('cm-traceroute-table'));
    }

    function toggleTraceDetail(row, traceId, toggleButton, detailId) {
        var control = toggleButton || row.querySelector('.cm-trace-toggle');
        // If already expanded, collapse
        var existing = row.nextElementSibling;
        if (existing && existing.classList.contains('trace-detail-row')) {
            existing.remove();
            if (control) control.setAttribute('aria-expanded', 'false');
            return;
        }
        // Remove any other expanded detail row
        var table = row.closest('table');
        if (table) {
            table.querySelectorAll('.trace-detail-row').forEach(function(r) { r.remove(); });
            table.querySelectorAll('.cm-trace-toggle[aria-expanded="true"]').forEach(function(btn) {
                btn.setAttribute('aria-expanded', 'false');
            });
        }
        if (control) control.setAttribute('aria-expanded', 'true');

        var detailRow = document.createElement('tr');
        detailRow.className = 'trace-detail-row dt-detail';
        if (detailId) detailRow.id = detailId;
        var td = document.createElement('td');
        td.colSpan = 6;
        detailRow.appendChild(td);
        row.parentNode.insertBefore(detailRow, row.nextSibling);

        renderTraceHops(td, traceId).catch(function() {}); // the cell already says it failed
    }

    /* The hops of one stored traceroute as a compact table inside `container`. */
    function renderTraceHops(container, traceId) {
        return docsightJson('/api/connection-monitor/trace/' + traceId)
            .then(function(data) {
                var hops = data.hops || [];
                if (hops.length === 0) {
                    container.textContent = '\u2014';
                } else {
                    var hopTable = document.createElement('table');
                    hopTable.className = 'data-table data-table-compact';
                    var thead = document.createElement('thead');
                    var headRow = document.createElement('tr');
                    [[cmT('hop'), true], [cmT('ip_address')], [cmT('hostname')],
                     [cmT('latency'), true], [cmT('probes_responded'), true]].forEach(function(column) {
                        var th = document.createElement('th');
                        if (column[1]) th.className = 'dt-num';
                        th.textContent = column[0];
                        headRow.appendChild(th);
                    });
                    thead.appendChild(headRow);
                    hopTable.appendChild(thead);

                    var hopsBody = document.createElement('tbody');
                    hops.forEach(function(hop) {
                        var htr = document.createElement('tr');
                        var tdIdx = document.createElement('td');
                        tdIdx.className = 'dt-num';
                        tdIdx.textContent = hop.hop_index;

                        var tdIp = document.createElement('td');
                        tdIp.className = 'cm-hop-ip';
                        tdIp.textContent = hop.hop_ip || '*';

                        var tdHost = document.createElement('td');
                        tdHost.textContent = hop.hop_host || '\u2014';

                        var tdLat = document.createElement('td');
                        tdLat.className = 'dt-num';
                        if (hop.latency_ms !== null && hop.latency_ms !== undefined) {
                            tdLat.textContent = hop.latency_ms.toFixed(2) + ' ms';
                        } else {
                            tdLat.textContent = '*';
                            tdLat.classList.add('cm-muted');
                        }

                        var tdProbes = document.createElement('td');
                        tdProbes.className = 'dt-num';
                        tdProbes.textContent = hop.probes_responded !== undefined ? hop.probes_responded + '/3' : '\u2014';

                        htr.appendChild(tdIdx);
                        htr.appendChild(tdIp);
                        htr.appendChild(tdHost);
                        htr.appendChild(tdLat);
                        htr.appendChild(tdProbes);
                        hopsBody.appendChild(htr);
                    });
                    hopTable.appendChild(hopsBody);
                    labelDataTable(hopTable);
                    container.appendChild(hopTable);
                }
            })
            .catch(function() {
                container.classList.add('dt-empty');
                container.textContent = failureText();
                throw new Error('trace request failed');
            });
    }

    function renderTracerouteResult(data) {
        var resultDiv = document.getElementById('cm-traceroute-result');
        if (!resultDiv) return;
        resultDiv.textContent = '';

        if (data.error) {
            resultDiv.style.display = 'block';
            var errBox = document.createElement('div');
            errBox.className = 'cm-traceroute-alert error';
            errBox.textContent = data.error;
            resultDiv.appendChild(errBox);
            return;
        }

        resultDiv.style.display = 'block';
        var reached = data.reached_target;

        var box = document.createElement('div');
        box.className = 'cm-traceroute-alert ' + (reached ? 'ok' : 'error');

        var statusSpan = document.createElement('span');
        statusSpan.textContent = cmT(reached ? 'reached' : 'not_reached');
        box.appendChild(statusSpan);

        var infoText = document.createTextNode(' \u2014 ' + data.hop_count + ' ' + cmT('hops'));
        box.appendChild(infoText);

        if (data.route_fingerprint) {
            var fpText = document.createTextNode(', ' + cmT('fingerprint') + ': ');
            box.appendChild(fpText);
            var fpCode = document.createElement('code');
            fpCode.className = 'cm-fingerprint';
            fpCode.textContent = data.route_fingerprint.substring(0, 12);
            box.appendChild(fpCode);
        }

        resultDiv.appendChild(box);
        // Auto-hide after 8s
        trResultTimer = setTimeout(function() { resultDiv.style.display = 'none'; }, 8000);
    }

    window.cmRunTraceroute = function() {
        if (!trSelectedTargetId) return;
        var btn = document.getElementById('cm-traceroute-btn');
        if (!btn) return;

        var label = btn.querySelector('span');
        var origText = label ? label.textContent : btn.textContent;
        clearTimeout(trResultTimer); // an earlier result must not hide this run's result
        btn.disabled = true;
        btn.classList.add('is-running');
        if (label) label.textContent = btn.dataset.running || 'Running traceroute...';
        else btn.textContent = btn.dataset.running || 'Running traceroute...';

        fetch(docsightUrl('/api/connection-monitor/traceroute/' + trSelectedTargetId), { method: 'POST' })
            // Refusals carry their reason as JSON; any other failure renders as a failed request.
            .then(function(r) {
                return r.json().then(function(data) {
                    return r.ok ? data : {error: data.error || failureText()};
                });
            })
            .catch(function() { return {error: failureText()}; })
            .then(function(data) {
                btn.disabled = false;
                btn.classList.remove('is-running');
                if (label) label.textContent = origText;
                else btn.textContent = origText;
                renderTracerouteResult(data);
                if (!data.error) {
                    loadTraceHistory();
                }
            });
    };

    // Deferred scripts run before DOMContentLoaded; wait for it so later scripts are loaded too.
    if (document.readyState !== 'complete') {
        document.addEventListener('DOMContentLoaded', init);
    } else {
        init();
    }
})();
