'use strict';

const assert = require('node:assert/strict');
const fs = require('node:fs');
const vm = require('node:vm');
const test = require('node:test');

function charts() {
    const rendered = [];
    const context = {
        renderChart: (id, labels, datasets, type, zones, opts) => rendered.push({id, labels, datasets, zones, opts}),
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

test('the latency axis runs between the 1-2-5 steps just outside the values', () => {
    const {api} = charts();
    assert.deepEqual(Array.from(api.latencyAxisRange([0.8, 2.9, 180])), [0.5, 500]);
    assert.deepEqual(Array.from(api.latencyAxisRange([1.9, 16, 170])), [1, 200]);
    assert.deepEqual(Array.from(api.latencyAxisRange([12, 99])), [10, 200]);
    assert.deepEqual(Array.from(api.latencyAxisRange([12, 40])), [10, 100]);
    assert.deepEqual(Array.from(api.latencyAxisRange([100])), [50, 500]);
    assert.deepEqual(Array.from(api.latencyAxisRange([])), [1, 100]);
});

test('one thin line per target on a logarithmic axis, colored from the theme', () => {
    const view = charts();
    view.render([target(1, raw([1.2, 1.4])), target(2, raw([12, null]))]);
    const {datasets, zones, opts} = view.last();
    assert.equal(datasets.length, 2, 'no min/max bands');
    assert.equal(zones, null, 'no threshold zones');
    assert.deepEqual(Array.from(datasets, d => d.color), ['--text-secondary/0.95', '--info/0.95']);
    assert.deepEqual(Array.from(datasets, d => d.lineWidth), [1.5, 1.5]);
    assert.deepEqual(Array.from(datasets[1].data), [12, null]);
    assert.equal(opts.scales.y.distr, 3);
    assert.deepEqual(Array.from(opts.scales.y.range()), [1, 20]);
    const ticks = [];
    opts.yAfterBuildTicks({ticks});
    assert.deepEqual(ticks.map(t => t.value), [1, 10, 20]);
    assert.equal(opts.yTickCallback(10), '10 ms');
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
    const setScale = view.plugin(1).hooks.setScale[0];
    const chart = {_zoomRange: {min: 1000, max: 2000}, setScale(key) { setScale(chart, key); }};
    setScale(chart, 'y');
    setScale(chart, 'x');
    view.context.charts.chart = chart;
    view.api.resetZoom('chart');
    assert.deepEqual(JSON.parse(JSON.stringify(views)), [{start: 1000, end: 2000}, null]);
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
