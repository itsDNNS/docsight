'use strict';

const assert = require('node:assert/strict');
const fs = require('node:fs');
const vm = require('node:vm');
const test = require('node:test');
const chartEngineContext = require('./chart-engine-context');

const engine = () => chartEngineContext({extra: {DOCSightCorrelationData: require('../../app/static/js/correlation-data.js')}});

const row = (timestamp, errors) => ({timestamp, ds_uncorrectable_errors: errors});

test('errors are counted per interval from the cumulative counter', () => {
    const e = engine();
    const buckets = e.docsightErrorBuckets([
        row('2026-10-07T08:05:00', 100),
        row('2026-10-07T08:20:00', 130),
        row('2026-10-07T08:50:00', 130),
        row('2026-10-07T09:10:00', null),
        row('2026-10-07T09:15:00', 180),
    ], '1d');
    assert.deepEqual(JSON.parse(JSON.stringify(buckets.map(b => [b.timestamp, b.errors]))), [
        ['2026-10-07T08:00:00', 30],
        ['2026-10-07T09:00:00', 50],
    ]);
});

test('a counter reset after a modem restart counts its new value, never a negative change', () => {
    const e = engine();
    const buckets = e.docsightErrorBuckets([
        row('2026-10-07T08:00:00', 5000),
        row('2026-10-07T09:00:00', 40),
        row('2026-10-07T10:00:00', 45),
    ], '1d');
    assert.deepEqual(Array.from(buckets, b => b.errors), [0, 40, 5]);
});

test('interval size follows the range and buckets follow wall-clock days', () => {
    const e = engine();
    assert.deepEqual(['1h', '6h', '1d', '2d', '3d', '7d', '30d', '90d'].map(e.docsightErrorBucketMinutes),
        [5, 15, 60, 120, 180, 360, 1440, 1440]);
    const days = e.docsightErrorBuckets([
        row('2026-10-06T23:50:00', 10),
        row('2026-10-07T00:10:00', 12),
    ], '30d');
    assert.deepEqual(Array.from(days, b => b.timestamp), ['2026-10-06T00:00:00', '2026-10-07T00:00:00']);
});

test('temperatures take the nearest reading within 90 minutes, from 30 days on the daily average', () => {
    const e = engine();
    // Like older Safari: only the ISO form with "T" parses.
    e.docsightParseTime = value => new Date(/^\d{4}-\d\d-\d\dT[\d:]+Z$/.test(value) ? value : NaN);
    const weather = [
        {timestamp: '2026-10-06 12:00:00Z', temperature: 9},
        {timestamp: '2026-10-07 08:00:00Z', temperature: 10},
        {timestamp: '2026-10-07 09:00:00Z', temperature: 12},
        {timestamp: '2026-10-07 10:00:00Z', temperature: null},
    ];
    const stamps = ['2026-10-07T08:20:00Z', '2026-10-07T10:20:00Z', '2026-10-07T11:00:00Z', '2026-10-08T00:00:00Z', ''];
    for (const [range, expected] of [['1h', [10, 12, null, null, null]], ['7d', [10, 12, null, null, null]],
                                     ['30d', [11, 11, 11, null, null]], ['90d', [11, 11, 11, null, null]]]) {
        assert.deepEqual(Array.from(e._alignWeatherToTimestamps(stamps, weather, range)), expected, range);
    }
    assert.equal(e._alignWeatherToTimestamps(stamps, [], '1d'), null);
});

test('trend weather reaches 90 minutes past the window while points take the nearest reading', () => {
    const e = engine();
    Object.assign(e.document, {querySelectorAll: () => []});
    e.DOCSightWindowShift = {create: () => ({param: () => '2026-10-08T12:20'}), fromParam: value => Date.parse(value + 'Z')};
    vm.runInContext(fs.readFileSync('app/static/js/trends.js', 'utf8'), e);
    for (const [range, start, end] of [['1h', '2026-10-08T09:50:00Z', '2026-10-08T13:50:00Z'],
                                       ['7d', '2026-10-01T10:50:00Z', '2026-10-08T13:50:00Z'],
                                       ['30d', '2026-09-08T12:20:00Z', '2026-10-08T12:20:00Z']]) {
        assert.deepEqual({...e._getWeatherRange(range)}, {start, end}, range);
    }
});

test('power and SNR bands cover their target ranges without gaps', () => {
    const e = engine();
    for (const zones of [e.DS_POWER_THRESHOLDS, e.DS_SNR_THRESHOLDS, e.US_POWER_THRESHOLDS]) {
        const bands = zones.filter(z => z.band).sort((a, b) => a.min - b.min);
        for (let i = 1; i < bands.length; i++) assert.equal(bands[i].min, bands[i - 1].max);
        const meta = zones.find(z => z.yMin !== undefined);
        assert.ok(bands[0].min <= meta.yMin && bands[bands.length - 1].max >= meta.yMax);
        assert.ok(bands.every(z => ['good', 'tolerated', 'marginal', 'critical'].includes(z.band)));
    }
});

test('low upstream power is drawn as marginal at most, high upstream power as critical', () => {
    const e = engine();
    const bands = e.US_POWER_THRESHOLDS.filter(z => z.band);
    const below = bands.filter(z => z.max <= 41);
    assert.ok(below.length > 0 && below.every(z => z.band !== 'critical'));
    assert.ok(bands.some(z => z.min >= 53 && z.band === 'critical'));
});

test('dense charts use the full width and move the outer labels inward', () => {
    const e = engine();
    const labels = Array.from({length: 200}, (_, i) => `10/${String(i % 30 + 1).padStart(2, '0')}, 08:${String(i % 60).padStart(2, '0')} AM`);
    e.renderChart('chart', labels, [{label: 'x', data: labels.map((_, i) => i)}], null, e.DS_POWER_THRESHOLDS);
    const chart = e.charts.chart;
    const range = chart.options.scales.x.range();
    assert.ok(range[0] >= -2 && range[1] <= 201, `x range ${range}`);
    const splits = chart.options.axes[0].splits();
    assert.ok(splits[0] > 0 && splits[splits.length - 1] < 199, `splits ${splits}`);
});

test('sparse charts keep a label at every point', () => {
    const e = engine();
    const labels = ['Mon', 'Tue', 'Wed'];
    e.renderChart('chart', labels, [{label: 'x', data: [1, 2, 3]}]);
    assert.deepEqual(Array.from(e.charts.chart.options.axes[0].splits()), [0, 1, 2]);
});

test('intervals without readings stay empty instead of closing the gap', () => {
    const e = engine();
    const buckets = e.docsightErrorBuckets([
        row('2026-10-07T08:10:00', 10),
        row('2026-10-07T11:10:00', 14),
    ], '1d');
    assert.deepEqual(Array.from(buckets, b => [b.timestamp.slice(11, 16), b.errors]),
        [['08:00', 0], ['09:00', null], ['10:00', null], ['11:00', 4]]);
});

test('bars keep colors that already carry alpha', () => {
    const e = engine();
    assert.equal(e.barFill('#f44336'), '#f44336cc');
    assert.equal(e.barFill('rgba(248,149,141,0.8)'), 'rgba(248,149,141,0.8)');
});

test('before/after periods count errors per slot from their own start', () => {
    const e = engine();
    const rows = [
        {timestamp: '2026-03-08T00:10:00Z', uncorr_errors: 100},
        {timestamp: '2026-03-08T00:40:00Z', uncorr_errors: 120},
        {timestamp: '2026-03-08T02:20:00Z', uncorr_errors: 15},
        {timestamp: '2026-03-08T02:50:00Z', uncorr_errors: null},
        {timestamp: '2026-03-09T00:00:00Z', uncorr_errors: 40},
    ];
    const start = Date.parse('2026-03-08T00:00:00Z');
    assert.deepEqual(Array.from(e.docsightErrorSlots(rows, start, 4, 60)), [20, null, 15, null]);
});

test('a counter that is missing for one poll counts no new errors when it returns', () => {
    const e = engine();
    const readings = require('./counter-coverage-gap.js');
    // The whole series; windows that end before the next comparable reading or at a poll
    // without the counter still reach their last poll; one that starts at such a poll.
    for (const [from, to, expected] of [[0, 7, [0, null, null, 10, null, null, 10]], [0, 3, [0, null, null]],
                                        [0, 5, [0, null, null, 10, null]], [4, 7, [null, null, 10]]]) {
        const window = readings.slice(from, to);
        assert.deepEqual(Array.from(e.docsightErrorBuckets(window, '1d'), b => b.errors), expected);
        const start = Date.parse(window[0].timestamp.slice(0, 13) + ':00:00Z');
        assert.deepEqual(Array.from(e.docsightErrorSlots(window, start, expected.length, 60, 'ds_uncorrectable_errors')), expected);
    }
});

test('the hour repeated when clocks go back shares its intervals', () => {
    const e = engine();
    const buckets = e.docsightErrorBuckets([
        row('2026-10-25T02:45:00', 100),
        row('2026-10-25T02:05:00', 110),
        row('2026-10-25T02:20:00', 115),
        row('2026-10-25T03:05:00', 120),
    ], '6h');
    assert.deepEqual(Array.from(buckets, b => [b.timestamp.slice(11, 16), b.errors]),
        [['02:00', 10], ['02:15', 5], ['02:30', null], ['02:45', 0], ['03:00', 5]]);
});

test('stored polls without the counter or a channel count separate totals but add no interval', () => {
    const e = engine();
    const poll = (hour, errors, channels) => Object.assign({timestamp: `2026-10-07T${hour}:05:00`, ds_uncorrectable_channels: channels},
        errors === undefined ? {} : {ds_uncorrectable_errors: errors});
    // Older releases stored no channel count, and some summaries no counter at all.
    const legacy = [poll('08', 100, null), poll('09', 110, null), poll('14', null, null)];
    assert.deepEqual(Array.from(e.docsightErrorBuckets(legacy, '1d'), b => b.errors), [0, 10]);
    const omitted = [poll('08', 5000, 2), poll('09', undefined, null), poll('10', 70000, 2), poll('11', 70010, 2)];
    assert.deepEqual(Array.from(e.docsightErrorBuckets(omitted, '1d'), b => b.errors), [0, null, null, 10]);
});

test('the interval follows the compared span like the range presets', () => {
    const e = engine();
    assert.deepEqual([30, 360, 1439, 1440 * 7, 1440 * 30, 1440 * 365].map(e.docsightErrorBucketMinutesForSpan),
        [5, 15, 60, 360, 1440, 1440]);
    assert.equal(e.docsightErrorsTitle(360), 'Uncorrectable errors per 6 hours');
});

test('axis labels on short dense series keep one even gap that fits a label', () => {
    for (const n of [7, 9, 12, 17, 25, 50, 200, 1440]) {
        const e = engine();
        const labels = Array.from({length: n}, (_, i) => `0${i % 10}:${String(i % 60).padStart(2, '0')} PM`);
        e.renderChart('chart', labels, [{label: 'x', data: labels.map((_, i) => i)}]);
        const splits = Array.from(e.charts.chart.options.axes[0].splits());
        const gaps = splits.slice(1).map((value, i) => value - splits[i]);
        const evenGaps = gaps.slice(0, -1);
        assert.ok(evenGaps.every(gap => gap === evenGaps[0]), `n=${n} gaps ${gaps}`);
        // 600 px wide stub minus the 58 px axis and padding; "00:00 PM" is about 60 px plus 18 px of air.
        const pxPerPoint = (600 - 58 - 24) / (n - 1);
        assert.ok(gaps.every(gap => gap * pxPerPoint >= 60 + 18 - 0.01), `n=${n} gaps ${gaps}`);
    }
});

test('a pause much longer than the poll interval breaks the series and is reported as a gap', () => {
    const e = engine();
    const times = [0, 60, 120, 1000, 1060];
    const series = e.docsightTimeSeries(['a', 'b', 'c', 'd', 'e'], [{data: [1, 2, 3, 4, 5]}], times, null);
    assert.equal(series.interval, 60);
    assert.deepEqual(Array.from(series.labels), ['a', 'b', 'c', null, 'd', 'e']);
    assert.deepEqual(Array.from(series.data[0]), [1, 2, 3, null, 4, 5]);
    assert.deepEqual(Array.from(series.original), [0, 1, 2, null, 3, 4]);
    assert.deepEqual(JSON.parse(JSON.stringify(series.gaps)), [{start: 120, end: 1000}]);
    // The break point sits inside the gap, so the line ends at the last reading.
    assert.ok(series.times[3] > 120 && series.times[3] < 1000);
    // Regular polls have no gap.
    assert.deepEqual(Array.from(e.docsightTimeSeries(['a', 'b', 'c'], [{data: [1, 2, 3]}], [0, 60, 150], null).gaps), []);
});

test('runs of empty intervals are gaps in regular series such as the error bars', () => {
    const e = engine();
    const times = [0, 10, 20, 30, 40, 50, 60];
    assert.deepEqual(JSON.parse(JSON.stringify(e.docsightNullRunGaps(times, [1, null, null, null, 2, null, 3]))), [{start: 0, end: 40}]);
    // Short runs and runs at the ends are not gaps.
    assert.deepEqual(Array.from(e.docsightNullRunGaps(times, [1, null, 2, 3, 4, 5, 6])), []);
    assert.deepEqual(Array.from(e.docsightNullRunGaps(times, [null, null, null, null, 2, 3, 4])), []);
});

test('time axis labels stay a label apart however unevenly the points are spaced', () => {
    const e = engine();
    // Two stretches of polls with a long pause between them.
    const times = [];
    for (let t = 0; t <= 6000; t += 300) times.push(t);
    for (let t = 20000; t <= 26000; t += 300) times.push(t);
    const labels = times.map((_, i) => `0${i % 10}:00 PM`);
    const range = [-150, 26150];
    const splits = Array.from(e.buildTimeSplits(times, labels, range, 500, 60));
    const px = splits.map(t => (t - range[0]) / (range[1] - range[0]) * 500);
    assert.ok(px.every((x, i) => i === 0 || x - px[i - 1] >= 78), `splits ${splits}`);
    assert.ok(px.every(x => x >= 26 && x <= 474), `inset ${px}`);
    assert.ok(splits.some(t => t <= 6000) && splits.some(t => t >= 20000), 'both stretches are labelled');
});

test('charts with times place points by time and map clicks back to the caller', () => {
    const e = engine();
    const times = [0, 60, 120, 1000, 1060];
    e.renderChart('chart', ['a', 'b', 'c', 'd', 'e'], [{label: 'x', data: [1, 2, 3, 4, 5]}], null, null, {times});
    const chart = e.charts.chart;
    assert.equal(chart.data[0].length, 6);
    assert.equal(chart.data[0][4], 1000);
    assert.deepEqual(Array.from(chart._docsightOriginal), [0, 1, 2, null, 3, 4]);
    assert.equal(e.docsightGapLabel(880).title, 'No data');
    assert.equal(e.docsightGapLabel(880).duration, '15 min');
    assert.equal(e.docsightGapLabel(6 * 3600 + 900).duration, '6 h 15 min');
    assert.equal(e.docsightGapLabel(29 * 3600).duration, '1 d 5 h');
});

test('a single point on a time axis stays in view as a dot with its label', () => {
    const e = engine();
    e.renderChart('chart', ['06:23 AM'], [{label: 'x', data: [4.5]}], null, null, {times: [1791440580]});
    const chart = e.charts.chart;
    const [min, max] = chart.options.scales.x.range();
    assert.ok(min < 1791440580 && max > 1791440580, `range ${min}..${max}`);
    assert.deepEqual(Array.from(chart.options.axes[0].splits()), [1791440580]);
    assert.equal(chart.options.series[1].points.show, true);
});

test('a zoom survives a redraw of the same data but not a window it no longer covers', () => {
    const e = engine();
    const scales = [];
    e.uPlot.prototype.setScale = function(key, range) { scales.push(range); };
    e.requestAnimationFrame = fn => fn();
    const times = [1000, 1060, 1120, 1180, 1240];
    const draw = (t) => e.renderChart('chart', t.map(String), [{label: 'x', data: [1, 2, 3, 4, 5]}], null, null, {times: t, zoomable: true});
    draw(times);
    e.charts.chart._zoomRange = {min: 1060, max: 1180};
    draw(times);
    assert.deepEqual(e.charts.chart._zoomRange, {min: 1060, max: 1180});
    // The refresh moves a window that ends now a little; the zoom still overlaps it.
    e.charts.chart._zoomRange = {min: 1000, max: 1120};
    draw(times.map(t => t + 60));
    assert.deepEqual(e.charts.chart._zoomRange, {min: 1000, max: 1120});
    draw(times.map(t => t - 86400));
    assert.equal(e.charts.chart._zoomRange, undefined);
    assert.equal(scales.length, 2);
});

test('an axis on the right leaves less room, so the time labels spread out further', () => {
    const times = Array.from({length: 60}, (_, i) => i * 900);
    const labels = times.map(() => '04:54 PM');
    const render = axes => {
        const e = engine();
        e.renderChart('chart', labels, [{label: 'x', data: times.map(() => 1)}], null, null, {times, axes});
        const chart = e.charts.chart;
        return {splits: Array.from(chart.options.axes[0].splits()), range: chart.options.scales.x.range()};
    };
    const wide = render(undefined);
    const narrow = render([{scale: 'ping', side: 1, size: 120}]);
    assert.ok(narrow.splits.length < wide.splits.length, `${narrow.splits.length} vs ${wide.splits.length}`);
    // On the plot that is really left (600 px minus both axes), labels stay a label (60 px) plus 18 px apart.
    const plot = 600 - 58 - 120 - 24, [min, max] = narrow.range;
    const px = narrow.splits.map(t => (t - min) / (max - min) * plot);
    assert.ok(px.every((x, i) => i === 0 || x - px[i - 1] >= 78), `${px}`);
});

function readTooltip(e, chart, idx) {
    const made = [];
    e.document.createElement = () => {
        const el = {style: {}, children: [], textContent: '', appendChild(c) { this.children.push(c); }};
        made.push(el);
        return el;
    };
    const tooltip = chart.options.plugins[0].hooks;
    const u = {over: {appendChild() {}, offsetWidth: 500, offsetHeight: 200}, series: chart.options.series,
        data: chart.data, cursor: {idx, left: 10, top: 10}};
    tooltip.init[0](u);
    tooltip.setCursor[0](u);
    return made;
}

test('tooltip titles follow the caller points across a gap', () => {
    const e = engine();
    e.renderChart('chart', ['a', 'b', 'c', 'd'], [{label: 'x', data: [1, 2, 3, 4]}], null, null,
        {times: [0, 60, 120, 6000], tooltipTitles: ['first', 'second', 'third', 'fourth']});
    const chart = e.charts.chart;
    assert.deepEqual(Array.from(chart._docsightOriginal), [0, 1, 2, null, 3]);
    assert.equal(readTooltip(e, chart, 4).find(el => el.className === 'uplot-tooltip-time').textContent, 'fourth');
});

test('minGap raises the gap threshold strictly for mixed rollups while real gaps still break and map tooltips', () => {
    const e = engine();
    for (const [last, expected] of [[1020, []], [1021, [{start: 120, end: 1021}]]]) {
        assert.deepEqual(JSON.parse(JSON.stringify(
            e.docsightTimeSeries(['a', 'b', 'c', 'd'], [{data: [1, 2, 3, 4]}], [0, 60, 120, last], null, 900).gaps
        )), expected);
    }
    // Mixed 15m (900s), 5m (300s) and 1m (60s) rollups under >30d minGap (2700s) plus a 1h gap (3600s).
    const times = [0, 900, 1800, 2100, 2400, 2460, 2520, 2580, 2640, 2700, 2760, 6360, 6420];
    const titles = times.map((_, i) => `t${i}`);
    e.renderChart('chart', titles.map(() => 'x'), [{label: 'Total', data: times.map((_, i) => i + 1)}], 'line', null,
        {times, minGap: 2700, tooltipTitles: titles});
    const chart = e.charts.chart;
    const x = Array.from(chart.data[0]);
    assert.deepEqual([x[1] - x[0], x[3] - x[2], x[5] - x[4]], [900, 300, 60]);
    const gapIdx = chart._docsightOriginal.indexOf(null);
    assert.equal(gapIdx, 11);
    assert.equal(chart._docsightOriginal.filter(v => v === null).length, 1);
    assert.equal(chart.data[1][gapIdx], null);
    const made = readTooltip(e, chart, gapIdx + 1);
    assert.equal(made.find(el => el.className === 'uplot-tooltip-time').textContent, 't11');
    assert.ok(made.some(el => el.textContent === 'Total: 12.00'));
});

test('tooltip stays inside the plot horizontally across cursor positions and narrow plots', () => {
    const e = engine();
    e.document.createElement = () => ({style: {}, appendChild() {}});
    const hooks = e.tooltipPlugin(['12:00']).hooks;
    let tooltip;
    const u = {
        over: {appendChild(el) { tooltip = el; }, offsetWidth: 0, offsetHeight: 200},
        series: [{}, {label: 'Target', show: true, stroke: '#fff'}],
        data: [[0], [10]],
        cursor: {idx: 0, left: 0, top: 80},
    };
    hooks.init[0](u);
    for (const [plotW, tw, left, expected] of [
        [350, 223, 35, 47],   // left edge: fits right of cursor
        [350, 223, 140, 0],   // middle: flip goes negative (-95), clamped to 0
        [350, 223, 315, 80],  // right edge: flips left and fits
        [350, 223, 370, 127], // past right edge: clamped so right edge stays in plot
        [180, 223, 90, 0],    // tooltip wider than plot: starts at 0
    ]) {
        u.over.offsetWidth = plotW;
        tooltip.offsetWidth = tw;
        tooltip.offsetHeight = 60;
        u.cursor.left = left;
        hooks.setCursor[0](u);
        assert.equal(tooltip.style.left, `${expected}px`, `plotW=${plotW} tw=${tw} left=${left}`);
    }
});

test('bandPlugin reduces per pixel column, splits polygons at nulls, draws single columns, and hides with its line', () => {
    const e = engine();
    for (const [name, xs, min, max, show, expectedPolys, expectedRects] of [
        ['continuous', [0, 1, 2], [10, 12, 11], [20, 25, 18], true, [[[0, 20], [1, 25], [2, 18], [2, 11], [1, 12], [0, 10]]], []],
        ['dense pixel columns', [10.1, 10.4, 10.7, 11.2, 12.1], [15, 12, 14, 16, 13], [25, 260, 22, 40, 20], true,
            [[[10, 260], [11, 40], [12, 20], [12, 13], [11, 14], [10, 12]]], []],
        ['middle gap', [0, 1, 2, 3, 4], [10, 12, null, 11, 13], [20, 25, null, 18, 22], true,
            [[[0, 20], [1, 25], [1, 12], [0, 10]], [[3, 18], [4, 22], [4, 13], [3, 11]]], []],
        ['edge and partial nulls', [0, 1, 2, 3, 4], [null, 10, 12, 14, null], [null, 20, 25, null, null], true,
            [[[1, 20], [2, 25], [2, 12], [1, 10]]], []],
        ['isolated bucket', [0, 1, 2], [null, 10, null], [null, 50, null], true, [], [[1, 10, 1, 40]]],
        ['hidden line', [0, 1], [10, 12], [20, 25], false, [], []],
    ]) {
        const polys = [], rects = [];
        let path = null;
        const ctx = {
            save() {}, restore() {}, rect() {}, clip() {}, closePath() {},
            beginPath() { path = []; },
            moveTo(x, y) { path.push([x, y]); },
            lineTo(x, y) { path.push([x, y]); },
            fill() { polys.push(path); },
            fillRect(x, y, w, h) { rects.push([x, y, w, h]); },
        };
        const u = {
            ctx, bbox: {left: 0, top: 0, width: 100, height: 100},
            data: [xs, [], min, max],
            series: [{}, {show}, {scale: 'y'}, {scale: 'y'}],
            valToPos: v => v,
        };
        e.bandPlugin(2, 3, 'rgba(0,0,0,0.25)', 1).hooks.drawAxes[0](u);
        assert.deepEqual(polys, expectedPolys, name);
        assert.deepEqual(rects, expectedRects, name);
    }
});

test('zoomed time splits pass plot to xValueCallback and size ticks in O(1) without overlap', () => {
    const e = engine();
    const times = Array.from({length: 400}, (_, i) => 1791000000 + i * 3600);
    const wide = '10/07, 08:00 AM';
    let calls = 0;
    const cb = (v, u) => { calls++; return u && u._zoomRange ? wide : '10-07'; };
    e.renderChart('chart', times.map(() => '10-07'), [{label: 'x', data: times.map(() => 1)}], 'line', null, {
        times, zoomable: true, xValueCallback: cb,
    });
    const axis = e.charts.chart.options.axes[0];
    const zoom = {min: times[10], max: times[10] + 3 * 86400};
    const u = {bbox: {width: 500}, _zoomRange: zoom};
    calls = 0;
    const splits = Array.from(axis.splits(u, 0, zoom.min, zoom.max));
    assert.ok(calls <= 4 && splits.length >= 2, `calls=${calls} splits=${splits.length}`);
    const px = splits.map(t => (t - zoom.min) / (zoom.max - zoom.min) * 500);
    const minGap = e.estimateLongestLabelWidth([wide], 40) + 18;
    assert.ok(px.every((x, i) => i === 0 || x - px[i - 1] >= minGap), `overlapping zoomed ticks: ${px}`);
    assert.deepEqual(Array.from(axis.values(u, splits)), splits.map(() => wide));
    assert.deepEqual(Array.from(axis.values({_zoomRange: null}, [times[0]])), ['10-07']);
    e.renderChart('bqm', ['a', 'b'], [{label: 'x', data: [1, 2]}], 'line', null, {
        xData: [100, 200], zoomable: true, xValueCallback: v => `t:${v}`,
    });
    assert.deepEqual(Array.from(e.charts.bqm.options.axes[0].values({}, [100, 200])), ['t:100', 't:200']);
});
