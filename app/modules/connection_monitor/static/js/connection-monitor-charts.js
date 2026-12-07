/**
 * Connection Monitor chart: one thin average line per target on a linear latency axis from 0 ms,
 * with a faint min/max band behind bucketed targets, outages as bands and packet loss along the bottom edge.
 * Uses renderChart() from chart-engine.js; dragging zooms and reports the visible period.
 */
/* global renderChart, charts, bandPlugin, zoomPlugin, chartXRange, docsightThemeColor, docsightFormatXAxisLabels */
var CMCharts = (function() {
    'use strict';

    // Line colors come from the theme; the first target is drawn in a neutral tone. Accent and info
    // look alike in some themes, so the third line takes the warm tone the earlier palette had there.
    var SERIES_TOKENS = ['--text-secondary', '--info', '--warn', '--accent', '--good', '--crit'];
    var lastRender = null;
    var rendering = false; // the chart reports its view once it is built, not while it restores a zoom

    function seriesToken(index) {
        return SERIES_TOKENS[index % SERIES_TOKENS.length];
    }

    /* 0 ms to max + 15% headroom, rounded up to half its decade (e.g. 26.45 -> 30). */
    function latencyAxisRange(max) {
        if (!(max > 0)) return [0, 100];
        var top = max * 1.15;
        var step = Math.pow(10, Math.floor(Math.log10(top))) / 2;
        return [0, +(Math.ceil(+(top / step).toPrecision(12)) * step).toPrecision(12)];
    }

    /* Highest visible value across shown lines (uPlot's dmax) and their bucket max bands in the current x view. */
    function visibleLatencyMax(u, dmax, bands) {
        var top = dmax > 0 ? dmax : 0;
        var keys = Object.keys(bands);
        if (!u || !keys.length) return top;
        // uPlot updates series[0].idxs before calling scales.y.range, while u.scales.x still holds the prior range.
        var idxs = u.series[0].idxs;
        var i0 = idxs ? idxs[0] : 0;
        var i1 = idxs ? idxs[1] : u.data[0].length - 1;
        keys.forEach(function(lineIdx) {
            if (u.series[lineIdx].show === false) return;
            var maxData = u.data[bands[lineIdx].maxIdx];
            for (var i = i0; i <= i1; i++) {
                if (maxData[i] != null && maxData[i] > top) top = maxData[i];
            }
        });
        return top;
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
        var bands = {};
        var bandPlugins = [];
        allTargetData.forEach(function(td, tIdx) {
            // uPlot series[0] is the x-axis, so this target's line is series datasets.length + 1
            var seriesIdx = datasets.length + 1;
            var byTime = {};
            td.samples.forEach(function(s) { byTime[s.timestamp] = s; });
            lastRender.seriesByTarget[td.target.id] = seriesIdx;
            var data = [], minData = [], maxData = [], hasBand = false;
            timestamps.forEach(function(t) {
                var s = byTime[t];
                var loss = s ? lossPctOf(s) : 0;
                if (loss > 0) losses.push({ time: t, pct: loss, seriesIdx: seriesIdx });
                var hasRange = !!(s && s.min_latency_ms != null && s.max_latency_ms != null);
                if (hasRange) hasBand = true;
                data.push(s && s.latency_ms != null ? s.latency_ms : null);
                minData.push(hasRange ? s.min_latency_ms : null);
                maxData.push(hasRange ? s.max_latency_ms : null);
            });
            var token = seriesToken(tIdx);
            datasets.push({
                label: td.target.label + (td.target.host ? ' (' + td.target.host + ')' : ''),
                data: data,
                color: docsightThemeColor(token, 0.95),
                lineWidth: 1.5,
                show: !hiddenTargets[td.target.id],
                spanGaps: false
            });
            if (hasBand) {
                var minIdx = datasets.length + 1, maxIdx = datasets.length + 2;
                datasets.push({ data: minData, color: 'transparent', label: '_min_' + tIdx, show: false, hideInLegend: true });
                datasets.push({ data: maxData, color: 'transparent', label: '_max_' + tIdx, show: false, hideInLegend: true });
                bands[seriesIdx] = { minIdx: minIdx, maxIdx: maxIdx };
                bandPlugins.push(bandPlugin(minIdx, maxIdx, docsightThemeColor(token, 0.25), seriesIdx));
            }
        });

        // A refresh or redraw keeps the zoom (chart-engine restores it); the view is reported once.
        rendering = true;
        try {
            renderChart(containerId, labels, datasets, 'line', null, {
                // Points by time, so a pause in the monitoring shows as a gap.
                times: timestamps,
                scales: { y: { range: function(u, dmin, dmax) { return latencyAxisRange(visibleLatencyMax(u, dmax, bands)); } } },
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
                    var text = ctx.dataset.label + ': ' + val.toFixed(1) + ' ms';
                    var band = bands[ctx.seriesIndex];
                    var data = band && charts[containerId] && charts[containerId].data;
                    if (data) {
                        var lo = data[band.minIdx][ctx.dataIndex], hi = data[band.maxIdx][ctx.dataIndex];
                        if (lo != null && hi != null) text += ' (' + lo.toFixed(1) + '\u2013' + hi.toFixed(1) + ')';
                    }
                    return text;
                },
                plugins: [marksPlugin(outages || [], losses, handlers.onOutage), zoomPlugin(), viewPlugin(handlers.onView)].concat(bandPlugins)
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
