/**
 * Hero Trend Chart - uPlot
 *
 * Displays inline SNR + Power trend in the hero card
 * Power (dBmV) and SNR (dB) share one numeric axis; the legend names each unit
 */
(function() {
    'use strict';

    var heroChartInstance = null;
    var heroResizeObs = null;
    var renderedData = null;
    var lastLoadFailed = false;
    var requestId = 0;
    var fittedHeight = 0;

    function getThemeColors() {
        var isDark = document.documentElement.getAttribute('data-theme') !== 'light';
        return {
            text: isDark ? 'rgba(224,224,224,0.9)' : 'rgba(30,30,30,0.9)',
            textMuted: isDark ? 'rgba(224,224,224,0.6)' : 'rgba(60,60,60,0.6)',
            grid: isDark ? 'rgba(255,255,255,0.05)' : 'rgba(0,0,0,0.08)',
            tooltipBg: isDark ? 'rgba(15,20,25,0.95)' : 'rgba(255,255,255,0.95)',
            tooltipBorder: isDark ? 'rgba(168,85,247,0.3)' : 'rgba(168,85,247,0.4)',
            placeholder: isDark ? 'rgba(224,224,224,0.5)' : 'rgba(60,60,60,0.5)'
        };
    }

    function destroyHero() {
        if (heroResizeObs) { heroResizeObs.disconnect(); heroResizeObs = null; }
        if (heroChartInstance) { heroChartInstance.destroy(); heroChartInstance = null; }
    }

    function getContainer() {
        var el = document.getElementById('hero-trend-chart');
        if (!el) return null;
        if (el.tagName === 'CANVAS') {
            var div = document.createElement('div');
            div.id = 'hero-trend-chart';
            div.style.width = '100%';
            div.style.height = '100%';
            el.parentNode.replaceChild(div, el);
            return div;
        }
        el.style.width = '100%';
        el.style.height = '100%';
        return el;
    }

    function initHeroChart(generation) {
        var series = window.DOCSightSignalSeries;
        if (generation == null) generation = series.generation();
        var id = ++requestId;
        var container = getContainer();
        if (!container) { destroyHero(); renderedData = null; return Promise.resolve(); }
        return series.get().then(function(data) {
            if (id !== requestId || !series.isCurrent(generation) || !container.isConnected) return;
            var cutoff = new Date(Date.now() - 24 * 60 * 60 * 1000);
            // Preserve the Hero's existing all-null row and local-time filtering.
            var filtered = data.filter(function(row) {
                return isDocsisTrendRow(row) && docsightParseTime(row.timestamp) >= cutoff;
            });
            renderedData = filtered;
            lastLoadFailed = false;
            destroyHero();
            container.textContent = '';
            if (filtered.length) renderChart(container, filtered);
            else renderEmptyChart(container);
        }).catch(function(err) {
            if (id !== requestId || !series.isCurrent(generation) || !container.isConnected) return;
            console.error('[HeroChart] Failed to load data:', err);
            if (!heroChartInstance) {
                lastLoadFailed = true;
                renderEmptyChart(container, true);
            }
        });
    }

    function isDocsisTrendRow(row) {
        return !!(row && (
            row.ds_power_avg != null ||
            row.us_power_avg != null ||
            row.ds_snr_avg != null
        ));
    }

    function heroTooltipPlugin(timestamps) {
        var tooltip;
        var overEl;
        function init(u) {
            overEl = u.over;
            tooltip = document.createElement('div');
            tooltip.className = 'uplot-tooltip';
            tooltip.style.display = 'none';
            tooltip.style.position = 'fixed';
            document.body.appendChild(tooltip);
        }
        function setCursor(u) {
            var idx = u.cursor.idx;
            var ts = idx == null ? null : timestamps[idx];
            if (!ts) { tooltip.style.display = 'none'; return; }
            var c = getThemeColors();
            tooltip.textContent = '';
            var header = document.createElement('div');
            header.style.cssText = 'font-weight:600;margin-bottom:4px;';
            header.textContent = formatHeroDate(ts);
            tooltip.appendChild(header);
            var units = ['', 'dBmV', 'dBmV', 'dB'];
            for (var i = 1; i < u.series.length; i++) {
                var s = u.series[i];
                if (!s.show) continue;
                var val = u.data[i][idx];
                if (val == null) continue;
                var color = s._stroke || s.stroke;
                if (typeof color === 'function') color = color(u, i);
                var row = document.createElement('div');
                row.style.cssText = 'display:flex;align-items:center;gap:6px;';
                var marker = document.createElement('span');
                marker.style.cssText = 'width:10px;height:3px;display:inline-block;border-radius:1px;background:' + color;
                var label = document.createElement('span');
                label.textContent = s.label + ': ' + val.toFixed(1) + ' ' + (units[i] || '');
                row.appendChild(marker);
                row.appendChild(label);
                tooltip.appendChild(row);
            }
            tooltip.style.display = 'block';
            tooltip.style.background = c.tooltipBg;
            tooltip.style.color = c.text;
            tooltip.style.border = '1px solid ' + c.tooltipBorder;
            var rect = overEl.getBoundingClientRect();
            var left = rect.left + u.cursor.left;
            var top = rect.top + u.cursor.top;
            // Forced reflow to measure dimensions is intentional for tooltip positioning
            var tw = tooltip.offsetWidth;
            var th = tooltip.offsetHeight;
            var x = left + 12;
            var y = top - th - 8;
            if (x + tw > window.innerWidth) x = left - tw - 12;
            if (y < 0) y = top + 12;
            tooltip.style.left = x + 'px';
            tooltip.style.top = y + 'px';
        }
        function destroy() {
            if (tooltip && tooltip.parentNode) tooltip.parentNode.removeChild(tooltip);
        }
        return { hooks: { init: [init], setCursor: [setCursor], destroy: [destroy] } };
    }

    function formatHeroDate(ts) {
        return docsightFormatAxisTime(docsightParseTime(ts), 'monthday-time');
    }

    function renderChart(container, data) {
        var c = getThemeColors();
        var timestamps = data.map(function(d) { return d.timestamp; });
        var ts = docsightTimeSeries(timestamps, [
            { data: data.map(function(d) { return d.ds_power_avg; }) },
            { data: data.map(function(d) { return d.us_power_avg; }) },
            { data: data.map(function(d) { return d.ds_snr_avg; }) }
        ], docsightTimesFromStamps(timestamps));
        var xData = ts.times;
        var pad = (ts.interval || 1) * DENSE_X_EDGE_PADDING;

        var wrap = container.parentElement;
        var width = container.offsetWidth || (wrap ? wrap.offsetWidth : 400);
        var height = (wrap ? wrap.offsetHeight : 100) || 100;

        var opts = {
            width: width,
            height: height,
            scales: {
                x: { time: false, range: function() { return [xData[0] - pad, xData[xData.length - 1] + pad]; } },
                y: {}
            },
            axes: [
                {
                    scale: 'x',
                    show: false
                },
                {
                    scale: 'y',
                    side: 3,
                    stroke: c.textMuted,
                    grid: { stroke: c.grid, width: 1 },
                    ticks: { stroke: c.grid, width: 1 },
                    font: '12px system-ui',
                    size: 42,
                    gap: 2
                }
            ],
            series: [
                { label: 'X' },
                {
                    label: T.chart_ds_power,
                    stroke: 'rgba(168,85,247,0.9)',
                    width: 2,
                    scale: 'y',
                    points: { show: false }
                },
                {
                    label: T.chart_us_power,
                    dash: [8, 4],
                    stroke: 'rgba(245,158,11,0.9)',
                    width: 2,
                    scale: 'y',
                    points: { show: false }
                },
                {
                    label: T.chart_snr,
                    dash: [2, 3],
                    stroke: 'rgba(59,130,246,0.9)',
                    width: 2,
                    scale: 'y',
                    points: { show: false }
                }
            ],
            cursor: { show: true, x: true, y: false, points: { show: false } },
            legend: { show: true, live: false, markers: { dash: function(u, i) { return ['solid', 'solid', 'dashed', 'dotted'][i]; } } },
            plugins: [heroTooltipPlugin(ts.labels), gapBandsPlugin(ts.gaps), touchScrubPlugin()]
        };

        heroChartInstance = new uPlot(opts, [xData].concat(ts.data), container);
        fitHeight(width, container.offsetHeight || height);

        heroResizeObs = new ResizeObserver(function(entries) {
            var w = Math.round(entries[0].contentRect.width);
            var h = Math.round(entries[0].contentRect.height);
            if (heroChartInstance && w > 0 && h > 0 && (Math.abs(w - heroChartInstance.width) > 5 || Math.abs(h - fittedHeight) > 5)) {
                fitHeight(w, h);
            }
        });
        heroResizeObs.observe(container);
    }

    // uPlot puts its legend below the plot, so the plot leaves room for it.
    function fitHeight(width, available) {
        var legend = heroChartInstance.root.querySelector('.u-legend');
        fittedHeight = available;
        heroChartInstance.setSize({ width: width, height: Math.max(80, available - (legend ? legend.offsetHeight : 0)) });
    }

    function renderEmptyChart(container, failed) {
        var c = getThemeColors();
        container.textContent = '';
        container.style.position = 'relative';
        var placeholder = document.createElement('div');
        placeholder.style.cssText = 'position:absolute;top:50%;left:50%;transform:translate(-50%,-50%);color:' + c.placeholder + ';font-size:13px;text-align:center;';
        placeholder.textContent = failed ? T.network_error : T.chart_no_history;
        container.appendChild(placeholder);
    }

    window.refreshHeroChart = function(generation) {
        return initHeroChart(generation == null ? window.DOCSightSignalSeries.refresh() : generation);
    };

    var themeToggle = document.getElementById('theme-toggle-sidebar');
    if (themeToggle) {
        themeToggle.addEventListener('change', function() {
            // Repaint cached values; a pending data request remains valid.
            if (renderedData === null && !lastLoadFailed) return;
            var container = getContainer();
            if (!container) return;
            destroyHero();
            container.textContent = '';
            if (renderedData && renderedData.length) renderChart(container, renderedData);
            else renderEmptyChart(container, lastLoadFailed);
        });
    }

    // Deferred scripts run before DOMContentLoaded; wait for it so later scripts are loaded too.
    if (document.readyState !== 'complete') {
        document.addEventListener('DOMContentLoaded', function() { initHeroChart(); });
    } else {
        initHeroChart();
    }
})();
