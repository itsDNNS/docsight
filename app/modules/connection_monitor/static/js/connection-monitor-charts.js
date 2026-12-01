/**
 * Connection Monitor chart: one thin line per target on a logarithmic latency axis,
 * outages as bands and packet loss as a short strip along the bottom edge.
 * Uses renderChart() from chart-engine.js; dragging zooms and reports the visible period.
 */
/* global renderChart, charts, zoomPlugin, chartXRange, docsightThemeColor, docsightFormatXAxisLabels */
var CMCharts = (function() {
    'use strict';

    // Line colors come from the theme; the first target is drawn in a neutral tone. Accent and info
    // look alike in some themes, so the third line takes the warm tone the earlier palette had there.
    var SERIES_TOKENS = ['--text-secondary', '--info', '--warn', '--accent', '--good', '--crit'];
    var LOG_TICKS = [0.1, 1, 10, 100, 1000, 10000];
    // A log axis has no zero: faster answers sit on its floor; only timeouts (null) leave a gap.
    var LOG_FLOOR = 0.1;
    var lastRender = null;
    var rendering = false; // the chart reports its view once it is built, not while it restores a zoom

    function seriesToken(index) {
        return SERIES_TOKENS[index % SERIES_TOKENS.length];
    }

    /* 1-2-5 steps just outside the measured latencies, at least one decade apart. */
    function niceStep(value, up) {
        var decade = Math.pow(10, Math.floor(Math.log10(value)));
        var steps = up ? [1, 2, 5, 10] : [10, 5, 2, 1];
        return decade * steps.find(function(f) { return up ? f * decade >= value : f * decade <= value; });
    }

    function latencyAxisRange(values) {
        var min = Infinity;
        var max = 0;
        values.forEach(function(v) { min = Math.min(min, v); max = Math.max(max, v); });
        if (!max) return [1, 100];
        var lo = niceStep(Math.max(min / 1.15, LOG_FLOOR), false);
        return [lo, niceStep(Math.max(max * 1.15, lo * 10), true)];
    }

    function lossPctOf(sample) {
        if (sample.packet_loss_pct != null) return sample.packet_loss_pct;
        var count = sample.sample_count || 1;
        var timeouts = sample.timeout_count != null ? sample.timeout_count : (sample.timeout ? count : 0);
        return timeouts / count * 100;
    }

    /* Outages as faint bands with a fine top edge; per point in time the highest loss of the
       shown targets as a short strip along the bottom. A click on a band reports the outage. */
    function marksPlugin(outages, losses, onOutage) {
        var downX = null;
        return {
            hooks: {
                draw: [function(u) {
                    var ctx = u.ctx;
                    var dpr = window.devicePixelRatio || 1;
                    var bottom = u.bbox.top + u.bbox.height;
                    ctx.save();
                    ctx.beginPath();
                    ctx.rect(u.bbox.left, u.bbox.top, u.bbox.width, u.bbox.height);
                    ctx.clip();
                    outages.forEach(function(o) {
                        var x0 = u.valToPos(o.start, 'x', true);
                        var width = Math.max(u.valToPos(o.end, 'x', true) - x0, 2 * dpr);
                        ctx.fillStyle = docsightThemeColor('--crit', 0.12);
                        ctx.fillRect(x0, u.bbox.top, width, u.bbox.height);
                        ctx.fillStyle = docsightThemeColor('--crit', 0.9);
                        ctx.fillRect(x0, u.bbox.top, width, 2 * dpr);
                    });
                    var worst = {};
                    losses.forEach(function(l) {
                        if (u.series[l.seriesIdx].show === false) return;
                        worst[l.time] = Math.max(worst[l.time] || 0, l.pct);
                    });
                    Object.keys(worst).forEach(function(time) {
                        ctx.fillStyle = docsightThemeColor('--crit', Math.min(1, 0.35 + worst[time] / 25));
                        ctx.fillRect(u.valToPos(Number(time), 'x', true) - dpr, bottom - 3 * dpr, 2 * dpr, 3 * dpr);
                    });
                    ctx.restore();
                }],
                ready: [function(u) {
                    if (!onOutage || !outages.length) return;
                    u.over.addEventListener('pointerdown', function(e) { downX = e.offsetX; });
                    u.over.addEventListener('click', function(e) {
                        // A drag zooms; only a click opens an outage.
                        if (downX !== null && Math.abs(e.offsetX - downX) > 4) return;
                        var hit = outages.find(function(o) {
                            return e.offsetX >= u.valToPos(o.start, 'x') - 6 && e.offsetX <= u.valToPos(o.end, 'x') + 6;
                        });
                        if (hit) onOutage(hit);
                    });
                }]
            }
        };
    }

    /* Reports the visible period after a zoom, null for the whole range. */
    function reportView(u, onView) {
        if (onView) onView(u && u._zoomRange ? { start: u._zoomRange.min, end: u._zoomRange.max } : null);
    }

    /* Runs after zoomPlugin(): a zoom or reset that leaves the x bounds unchanged moves no scale,
       so the drag (setSelect) and the double-click report the view as well. */
    function viewPlugin(onView) {
        return {
            hooks: {
                setScale: [function(u, key) {
                    if (key === 'x' && !rendering) reportView(u, onView);
                }],
                setSelect: [function(u) { reportView(u, onView); }],
                ready: [function(u) {
                    u.over.addEventListener('dblclick', function() { reportView(u, onView); });
                }]
            }
        };
    }

    // Targets hidden with their number stay hidden across refreshes and range changes.
    var hiddenTargets = {};

    function isTargetHidden(targetId) {
        return !!hiddenTargets[targetId];
    }

    function setTargetHidden(targetId, hidden) {
        if (hidden) hiddenTargets[targetId] = true;
        else delete hiddenTargets[targetId];
        var chart = lastRender && charts[lastRender.containerId];
        var seriesIdx = lastRender && lastRender.seriesByTarget[targetId];
        if (chart && seriesIdx) chart.setSeries(seriesIdx, {show: !hidden});
    }

    /**
     * @param {string} containerId - DOM element ID
     * @param {Array} allTargetData - [{target: {id, label, host}, samples: [...]}]
     * @param {number|string} range - Selected range in seconds or a normalized range key.
     * @param {Array} outages - [{start, end}] in epoch seconds
     * @param {Object} handlers - {onView(view|null), onOutage(outage)}
     */
    function renderCombinedChart(containerId, allTargetData, range, outages, handlers) {
        if (!allTargetData || allTargetData.length === 0) return;
        handlers = handlers || {};
        lastRender = { containerId: containerId, args: Array.prototype.slice.call(arguments), seriesByTarget: {}, onView: handlers.onView };

        var timeMap = {};
        allTargetData.forEach(function(td) {
            td.samples.forEach(function(s) { timeMap[s.timestamp] = true; });
        });
        var timestamps = Object.keys(timeMap).map(Number).sort(function(a, b) { return a - b; });
        if (timestamps.length === 0) return;

        var axisRange = range != null
            ? (/^\d+$/.test(String(range)) ? String(range) + 's' : range)
            : String(Math.max(Math.round(timestamps[timestamps.length - 1] - timestamps[0]), 0)) + 's';
        var labels = docsightFormatXAxisLabels(timestamps, axisRange);

        var datasets = [];
        var losses = [];
        var values = [];
        allTargetData.forEach(function(td, tIdx) {
            // uPlot series[0] is the x-axis, so this target's line is series datasets.length + 1
            var seriesIdx = datasets.length + 1;
            var byTime = {};
            td.samples.forEach(function(s) { byTime[s.timestamp] = s; });
            lastRender.seriesByTarget[td.target.id] = seriesIdx;
            datasets.push({
                label: td.target.label + (td.target.host ? ' (' + td.target.host + ')' : ''),
                data: timestamps.map(function(t) {
                    var s = byTime[t];
                    if (!s) return null;
                    var loss = lossPctOf(s);
                    if (loss > 0) losses.push({ time: t, pct: loss, seriesIdx: seriesIdx });
                    if (s.latency_ms == null) return null;
                    var latency = Math.max(s.latency_ms, LOG_FLOOR);
                    values.push(latency);
                    return latency;
                }),
                color: docsightThemeColor(seriesToken(tIdx), 0.95),
                lineWidth: 1.5,
                show: !hiddenTargets[td.target.id],
                spanGaps: false
            });
        });

        var yRange = latencyAxisRange(values);
        // A refresh or redraw keeps the zoom (chart-engine restores it); the view is reported once.
        rendering = true;
        try {
            renderChart(containerId, labels, datasets, 'line', null, {
                // Points by time, so a pause in the monitoring shows as a gap.
                times: timestamps,
                scales: { y: { distr: 3, log: 10, range: function() { return yRange; } } },
                yAfterBuildTicks: function(axis) {
                    LOG_TICKS.concat(yRange).forEach(function(v) { if (v >= yRange[0] && v <= yRange[1] && !axis.ticks.some(function(t) { return t.value === v; })) axis.ticks.push({ value: v }); });
                },
                // uPlot leaves out ticks that would crowd a short axis; those come as null.
                yTickCallback: function(v) { return v == null ? '' : v + ' ms'; },
                zoomable: true,
                minHeight: 240,
                maxHeight: 380,
                heightRatio: 0.36,
                // The numbers above the chart are its legend.
                legend: false,
                tooltipLabelCallback: function(ctx) {
                    var val = ctx.parsed.y;
                    if (val == null) return '';
                    return ctx.dataset.label + ': ' + (val <= LOG_FLOOR ? '\u2264 ' : '') + val.toFixed(1) + ' ms';
                },
                plugins: [marksPlugin(outages || [], losses, handlers.onOutage), zoomPlugin(), viewPlugin(handlers.onView)]
            });
        } finally {
            rendering = false;
        }
        reportView(charts[containerId], handlers.onView);
    }

    /* Draws the last chart again, e.g. after the theme changed its colors. */
    function redraw() {
        if (lastRender) renderCombinedChart.apply(null, lastRender.args);
    }

    function resetZoom(containerId) {
        var chart = charts[containerId];
        if (!chart || !chart._zoomRange) return;
        chart._zoomRange = null;
        chart.setScale('x', chartXRange(chart));
        reportView(chart, lastRender && lastRender.onView); // also when the bounds did not move
    }

    return {
        renderCombinedChart: renderCombinedChart,
        redraw: redraw,
        resetZoom: resetZoom,
        isTargetHidden: isTargetHidden,
        setTargetHidden: setTargetHidden,
        latencyAxisRange: latencyAxisRange,
        seriesToken: seriesToken
    };
})();
