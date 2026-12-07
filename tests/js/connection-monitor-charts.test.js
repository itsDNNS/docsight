'use strict';

const assert = require('node:assert/strict');
const fs = require('node:fs');
const vm = require('node:vm');
const test = require('node:test');
const chartEngineContext = require('./chart-engine-context');

function charts() {
    const rendered = [];
    const context = {
        renderChart: (id, labels, datasets, type, zones, opts) => rendered.push({id, labels, datasets, zones, opts}),
        bandPlugin: (minIdx, maxIdx, color, lineIdx) => ({band: {minIdx, maxIdx, color, lineIdx}}),
        zoomPlugin: () => ({zoom: true}),
        chartXRange: () => ({min: 0, max: 9}),
        docsightThemeColor: (token, alpha) => `${token}/${alpha}`,
        docsightFormatXAxisLabels: timestamps => timestamps.map(String),
        charts: {},
    };
    context.window = context;
    vm.runInNewContext(
        fs.readFileSync('app/modules/connection_monitor/static/js/connection-monitor-charts.js', 'utf8') +
        '\nwindow.CMCharts = CMCharts;',
        context,
    );
    const last = () => rendered[rendered.length - 1];
    return {
        api: context.CMCharts,
        context,
        rendered,
        last,
        render: (data, outages = [], handlers = {}) => context.CMCharts.renderCombinedChart('chart', data, 86400, outages, handlers),
        plugin: i => last().opts.plugins[i],
    };
}

function target(id, samples) {
    return {target: {id, label: 'Target ' + id, host: '192.0.2.' + id}, samples};
}

const raw = (values, extra = {}) => values.map((latency_ms, i) => ({timestamp: 1000 + i * 5, latency_ms, ...extra[i]}));

// A canvas stand-in that records filled rectangles and their colors.
function plotArea(series) {
    const fills = [];
    const ctx = {save() {}, restore() {}, beginPath() {}, rect() {}, clip() {}, fillRect(x, y, w, h) { fills.push({x, y, w, h, color: ctx.fillStyle}); }};
    const listeners = {};
    return {
        fills,
        listeners,
        u: {
            ctx,
            bbox: {left: 0, top: 0, width: 1000, height: 100},
            series: [{}, ...series.map(show => ({show}))],
            valToPos: value => value,
            over: {addEventListener: (type, fn) => { listeners[type] = fn; }},
        },
    };
}

test('the latency axis starts at 0 and rounds max + 15% up to half its decade', () => {
    const {api} = charts();
    for (const [max, expected] of [
        [23, [0, 30]],
        [26, [0, 30]],
        [27.5, [0, 35]],
        [1.4, [0, 2]],
        [16, [0, 20]],
        [0.05, [0, 0.06]],
        [180, [0, 250]],
        [170, [0, 200]],
        [99, [0, 150]],
        [40, [0, 50]],
        [100, [0, 150]],
        [0, [0, 100]],
        [null, [0, 100]],
        [undefined, [0, 100]],
    ]) {
        assert.deepEqual(Array.from(api.latencyAxisRange(max)), expected);
    }
});

test('one thin line per target on a linear axis from 0 ms, colored from the theme', () => {
    const view = charts();
    view.render([target(1, raw([1.1, 1.4])), target(2, raw([23, null]))]);
    const {datasets, zones, opts} = view.last();
    assert.equal(datasets.length, 2, 'no min/max bands');
    assert.equal(zones, null, 'no threshold zones');
    assert.deepEqual(Array.from(datasets, d => d.color), ['--text-secondary/0.95', '--info/0.95']);
    assert.deepEqual(Array.from(datasets, d => d.lineWidth), [1.5, 1.5]);
    assert.deepEqual(Array.from(datasets[1].data), [23, null]);
    assert.equal(opts.scales.y.distr, undefined);
    assert.equal(opts.scales.y.log, undefined);
    assert.equal(opts.yAfterBuildTicks, undefined);
    // Regression: ~1 ms and ~23 ms targets get [0, 30]; hiding the slower one rescales to [0, 2].
    assert.deepEqual(Array.from(opts.scales.y.range(null, 1.1, 23)), [0, 30]);
    assert.deepEqual(Array.from(opts.scales.y.range(null, 1.1, 1.4)), [0, 2]);
    assert.deepEqual(Array.from(opts.scales.y.range(null, null, null)), [0, 100]);
    assert.equal(opts.yTickCallback(0), '0 ms');
    assert.equal(opts.yTickCallback(10), '10 ms');
    assert.equal(opts.yTickCallback(null), '', 'a tick left out on a short axis stays blank');
    assert.deepEqual(Array.from(opts.times), [1000, 1005]);
    assert.equal(view.api.seriesToken(7), '--info');
});

test('outages are bands and the strongest loss of the shown targets marks the bottom edge', () => {
    const view = charts();
    view.render([
        target(1, raw([10, 10, 10], {1: {packet_loss_pct: 50}})),
        target(2, raw([20, 20, 20], {1: {packet_loss_pct: 5}, 2: {packet_loss_pct: 80}})),
    ], [{start: 1000, end: 1004}]);
    const area = plotArea([true, false]);
    view.plugin(0).hooks.draw[0](area.u);
    const bands = area.fills.filter(f => f.h === 100);
    assert.deepEqual(bands.map(f => [f.x, f.w]), [[1000, 4]]);
    assert.match(bands[0].color, /^--crit\//);
    const strip = area.fills.filter(f => f.h === 3);
    // Target 2 is hidden: only the 50 % loss of target 1 is drawn.
    assert.deepEqual(strip.map(f => f.x + 1), [1005]);
    assert.equal(strip[0].color, '--crit/1');
});

test('a click on an outage band opens it, a drag zooms instead', () => {
    const view = charts();
    const opened = [];
    const outage = {start: 1000, end: 1010};
    view.render([target(1, raw([10, 10]))], [outage], {onOutage: o => opened.push(o)});
    const area = plotArea([true]);
    view.plugin(0).hooks.ready[0](area.u);
    area.listeners.pointerdown({offsetX: 1003});
    area.listeners.click({offsetX: 1003});
    area.listeners.pointerdown({offsetX: 900});
    area.listeners.click({offsetX: 960});
    area.listeners.pointerdown({offsetX: 500});
    area.listeners.click({offsetX: 500});
    assert.deepEqual(opened, [outage]);
});

test('the visible period is reported after a zoom and cleared on reset', () => {
    const view = charts();
    const views = [];
    view.render([target(1, raw([10, 10]))], [], {onView: v => views.push(v)});
    const setScale = view.plugin(2).hooks.setScale[0];
    const chart = {_zoomRange: {min: 1000, max: 2000}, setScale(key) { setScale(chart, key); }};
    setScale(chart, 'y');
    setScale(chart, 'x');
    view.context.charts.chart = chart;
    view.api.resetZoom('chart');
    // The render reports the whole range once; a zoom and its reset follow (the reset also reports
    // directly, for a zoom that did not move the bounds).
    assert.deepEqual(JSON.parse(JSON.stringify(views)), [null, {start: 1000, end: 2000}, null, null]);
    assert.equal(chart._zoomRange, null);
});

test('hidden targets stay hidden across renders and redraw repeats the last render', () => {
    const view = charts();
    const data = [target(1, raw([10])), target(2, raw([20]))];
    view.render(data);
    view.api.setTargetHidden(2, true);
    view.api.redraw();
    assert.equal(view.rendered.length, 2);
    assert.deepEqual(Array.from(view.last().datasets, d => d.show), [true, false]);
    assert.equal(view.api.isTargetHidden(2), true);
});

test('zero and sub-millisecond answers stay exact; only timeouts leave a gap', () => {
    const view = charts();
    view.render([target(1, raw([0, 0.05, null, 3]))]);
    const {datasets, opts} = view.last();
    assert.deepEqual(Array.from(datasets[0].data), [0, 0.05, null, 3]);
    assert.deepEqual(Array.from(opts.scales.y.range(null, 0, 3)), [0, 3.5]);
    assert.equal(opts.tooltipLabelCallback({parsed: {y: 0}, dataset: {label: 'Gateway'}}), 'Gateway: 0.0 ms');
    assert.equal(opts.tooltipLabelCallback({parsed: {y: 3}, dataset: {label: 'Gateway'}}), 'Gateway: 3.0 ms');
});

// The same chart drawn by the real chart engine with a stand-in for uPlot.
function withRealEngine() {
    const context = chartEngineContext({
        width: 800, height: 400,
        extra: {requestAnimationFrame: fn => fn(), DOCSightModal: {open() {}, close() {}}, localStorage: {getItem: () => null, setItem() {}}},
    });
    vm.runInNewContext(
        fs.readFileSync('app/modules/connection_monitor/static/js/connection-monitor-charts.js', 'utf8') +
        '\nwindow.CMCharts = CMCharts;',
        context,
    );
    return context;
}

test('the real chart engine draws a linear axis with uPlot ticks and keeps a zoom, reported once', () => {
    const context = withRealEngine();
    const views = [];
    const render = () => context.CMCharts.renderCombinedChart('cm-combined-chart', [target(1, raw([0.05, 2, 3]))], 3600, [], {onView: v => views.push(v)});
    render();
    let chart = context.charts['cm-combined-chart'];
    assert.equal(chart.options.scales.y.distr, undefined);
    assert.deepEqual(Array.from(chart.options.scales.y.range(chart, 0.05, 3)), [0, 3.5]);
    assert.equal(chart.options.axes[1].splits, undefined);
    assert.deepEqual(Array.from(chart.options.axes[1].values(chart, [0, 1, 3.5])), ['0 ms', '1 ms', '3.5 ms']);

    chart._zoomRange = {min: 1001, max: 1009};
    render();
    chart = context.charts['cm-combined-chart'];
    assert.deepEqual({...chart._zoomRange}, {min: 1001, max: 1009});
    assert.deepEqual(JSON.parse(JSON.stringify(views)), [null, {start: 1001, end: 1009}]);
});

test('min/max bands appear only for bucketed points, scale the axis, hide with targets, and break at gaps', () => {
    const bucket = (avg, min, max, extra = {}) => ({latency_ms: avg, min_latency_ms: min, max_latency_ms: max, ...extra});
    const samples = (specs, step = 60) => specs.map((s, i) => ({timestamp: 1000 + i * step, ...(typeof s === 'number' ? {latency_ms: s} : s)}));
    const twoTargets = [
        target(1, samples([bucket(21.6, 12, 150), bucket(20, 15, 25)])),
        target(2, samples([bucket(10, 8, 14), bucket(11, 9, 15)])),
    ];
    const oneBand = [{minIdx: 2, maxIdx: 3, color: '--text-secondary/0.25', lineIdx: 1}];
    const twoBands = [...oneBand, {minIdx: 5, maxIdx: 6, color: '--info/0.25', lineIdx: 4}];
    const tooltipLines = (chart, idx) => {
        let tip;
        const u = {over: {appendChild(el) { tip = el; }, offsetWidth: 500, offsetHeight: 200},
            series: chart.series, data: chart.data, cursor: {idx, left: 10, top: 10}};
        chart.options.plugins[0].hooks.init[0](u);
        chart.options.plugins[0].hooks.setCursor[0](u);
        return tip.children.slice(1).map(row => row.children[1].textContent);
    };

    for (const tc of [
        {
            name: 'raw-only data has no band series',
            data: [target(1, raw([10, 20]))],
            seriesCount: 1, bands: [], axis: [0, 25], tipIdx: 1, tip: ['Target 1 (192.0.2.1): 20.0 ms'],
        },
        {
            name: 'bucketed data adds hidden min/max series, covers spikes on the axis, and appends range in tooltip',
            data: twoTargets, seriesCount: 6, bands: twoBands, axis: [0, 200],
            zoomIdxs: [1, 1], zoomedAxis: [0, 30],
            tipIdx: 0, tip: ['Target 1 (192.0.2.1): 21.6 ms (12.0\u2013150.0)', 'Target 2 (192.0.2.2): 10.0 ms (8.0\u201314.0)'],
        },
        {
            name: 'blended range keeps bands and tooltip range only on bucketed points',
            data: [target(1, samples([bucket(20, 12, 80), 22]))],
            seriesCount: 3, bands: oneBand, axis: [0, 95], tipIdx: 1, tip: ['Target 1 (192.0.2.1): 22.0 ms'],
        },
        {
            name: 'hidden target hides its band and is ignored by the y axis',
            data: twoTargets, hideTarget: 1, seriesCount: 6, bands: twoBands,
            axis: [0, 20], tipIdx: 0, tip: ['Target 2 (192.0.2.2): 10.0 ms (8.0\u201314.0)'],
        },
        {
            name: 'a monitoring pause inserts nulls into band series and keeps tooltip aligned after the gap',
            data: [target(1, [
                {timestamp: 1000, ...bucket(10, 8, 15)},
                {timestamp: 1060, ...bucket(12, 9, 18)},
                {timestamp: 1120, ...bucket(11, 9, 16)},
                {timestamp: 5000, ...bucket(25, 14, 90)},
            ])],
            seriesCount: 3, bands: oneBand, axis: [0, 150], gapAt: 3,
            tipIdx: 4, tip: ['Target 1 (192.0.2.1): 25.0 ms (14.0\u201390.0)'],
        },
    ]) {
        const view = charts();
        view.render(tc.data);
        const {datasets, opts} = view.last();
        assert.equal(datasets.length, tc.seriesCount, tc.name);
        assert.deepEqual(Array.from(opts.plugins.filter(p => p.band), p => ({...p.band})), tc.bands, tc.name);
        for (const ds of datasets.filter(d => /^_(min|max)_/.test(d.label))) {
            assert.equal(ds.show, false, tc.name);
            assert.equal(ds.hideInLegend, true, tc.name);
        }

        const ctx = withRealEngine();
        ctx.CMCharts.renderCombinedChart('cm-combined-chart', tc.data, 86400, [], {});
        const chart = ctx.charts['cm-combined-chart'];
        if (tc.hideTarget) {
            ctx.CMCharts.setTargetHidden(tc.hideTarget, true);
            assert.equal(chart.series[tc.bands[tc.hideTarget - 1].lineIdx].show, false, tc.name);
        }
        const shownLineMax = Math.max(0, ...tc.data.filter(td => td.target.id !== tc.hideTarget)
            .flatMap(td => td.samples.map(s => s.latency_ms || 0)));
        assert.deepEqual(Array.from(chart.options.scales.y.range(chart, 0, shownLineMax)), tc.axis, tc.name);
        if (tc.zoomIdxs) {
            chart.series[0].idxs = tc.zoomIdxs;
            assert.deepEqual(Array.from(chart.options.scales.y.range(chart, 0, 20)), tc.zoomedAxis, tc.name + ' zoom');
        }
        if (tc.gapAt != null) {
            assert.deepEqual([chart.data[1][tc.gapAt], chart.data[2][tc.gapAt], chart.data[3][tc.gapAt]], [null, null, null], tc.name);
        }
        assert.deepEqual(tooltipLines(chart, tc.tipIdx), tc.tip, tc.name);
    }
});
