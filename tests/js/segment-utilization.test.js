'use strict';
const assert = require('node:assert/strict');
const fs = require('node:fs');
const vm = require('node:vm');
const test = require('node:test');

const NOW = Date.parse('2026-10-04T20:00:00Z');
const HOUR = 3600000;

/* Correlation range tabs as rendered in index.html. */
function correlationTabs() {
    return ['1h', '6h', '1d', '2d', '3d', '7d', '30d', '90d'].map(function(value) {
        const classes = new Set(value === '1d' ? ['active'] : []);
        return {
            value,
            getAttribute(name) { return name === 'data-value' ? value : null; },
            setAttribute() {},
            classList: {
                toggle(name, on) { on ? classes.add(name) : classes.delete(name); },
                contains(name) { return classes.has(name); },
            },
        };
    });
}

function setup() {
    const tabs = correlationTabs();
    const c = vm.createContext({
        T: require('./english-catalog')(),
        document: {
            querySelectorAll(selector) { return selector === '#correlation-tabs .segmented-option' ? tabs : []; },
            getElementById(id) { return id === 'correlation-tabs' ? {querySelectorAll: () => tabs} : null; },
        },
        location: {hash: ''},
    });
    c.window = c;
    c.switchView = function(view) {
        // Correlation reads the active pill synchronously when the view opens.
        c.opened = {view, active: tabs.filter(t => t.classList.contains('active')).map(t => t.value)};
    };
    vm.runInContext(fs.readFileSync('app/static/js/chart-engine.js', 'utf8'), c);
    vm.runInContext(fs.readFileSync('app/static/js/segmented.js', 'utf8'), c);
    vm.runInContext(fs.readFileSync('app/static/js/view-state.js', 'utf8'), c);
    vm.runInContext(fs.readFileSync('app/static/js/segment-utilization.js', 'utf8'), c);
    return c;
}

function iso(msAgo) { return new Date(NOW - msAgo).toISOString(); }

test('open in correlation activates the range tab that holds the event', () => {
    for (const [hours, expected] of [[24, '1d'], [48, '2d'], [72, '3d'], [168, '7d']]) {
        const c = setup();
        c._fritzCableOpenInCorrelation(hours);
        assert.deepEqual(c.opened, {view: 'correlation', active: [expected]}, `${hours}h`);
    }
});

test('saturation events pick the smallest correlation range that contains them', () => {
    const c = setup();
    const pick = (ageHours) => c._fritzCablePickCorrelationHours(iso(ageHours * HOUR), iso(ageHours * HOUR - 10 * 60000), NOW);
    assert.equal(pick(2), 24);
    assert.equal(pick(30), 48);
    assert.equal(pick(60), 72);
    assert.equal(pick(6 * 24), 168);
    assert.equal(pick(8 * 24), null);
});

test('every offered event range opens correlation with exactly one active tab', () => {
    for (const ageHours of [1, 23, 30, 47, 60, 71, 100, 166]) {
        const c = setup();
        const hours = c._fritzCablePickCorrelationHours(iso(ageHours * HOUR), iso(ageHours * HOUR), NOW);
        c._fritzCableOpenInCorrelation(hours);
        assert.equal(c.opened.active.length, 1, `${ageHours}h old event`);
    }
});

function loadContext(lang = 'en') {
    const c = setup();
    Object.assign(c.document, {documentElement: {lang}, getElementById: () => ({style: {}})});
    c.docsightUrl = url => url;
    c.DOCSightEmptyState = {hide() {}};
    return c;
}

test('summary and events requests send the page language', () => {
    const c = loadContext('de');
    const urls = [];
    c.fetch = url => { urls.push(url); return new Promise(() => {}); };
    c.loadFritzCableData();
    c._fritzCableLoadEvents();
    assert.deepEqual(urls.map(url => /[?&]lang=de(&|$)/.test(url)), [true, true]);
});

test('segment charts prepare time axis once for DS and US with span-based minGap, date+time tooltips and cursorPoints', async () => {
    const DAY = 86400;
    const c = loadContext();
    const calls = [];
    c.document.getElementById = id => /-(message|content|ds-chart|us-chart)$/.test(id) ? {style: {}} : null;
    c.renderChart = (id, labels, datasets, type, zones, opts) => calls.push({id, labels, opts});

    for (const [range, spanSec, expectedMinGap] of [
        ['all', 0, 0], ['24h', 3600, 0], ['7d', 7 * DAY, 0],
        ['all', 7 * DAY + 1, 900], ['30d', 30 * DAY, 900], ['all', 30 * DAY + 1, 2700],
    ]) {
        calls.length = 0;
        const stamps = spanSec ? [iso(spanSec * 1000), iso(0)] : [iso(0)];
        const samples = stamps.map(timestamp => ({timestamp, ds_total: 20, ds_own: 5, us_total: 10, us_own: 2}));
        c._fritzCableRange = range;
        c.fetch = () => Promise.resolve({json: () => ({samples})});
        c.loadFritzCableData();
        await Promise.resolve();
        await Promise.resolve();
        const [ds, us] = calls;
        assert.deepEqual(calls.map(x => x.id), ['fritz-cable-ds-chart', 'fritz-cable-us-chart'], range);
        assert.deepEqual([ds.opts.minGap, us.opts.minGap], [expectedMinGap, expectedMinGap], `${range}/${spanSec}`);
        assert.deepEqual(ds.opts.times, c.docsightTimesFromStamps(stamps), `${range}/${spanSec}`);
        assert.equal(ds.opts.times, us.opts.times);
        assert.equal(ds.opts.tooltipTitles, us.opts.tooltipTitles);
        assert.deepEqual(ds.opts.tooltipTitles, c.docsightFormatXAxisLabels(stamps, '7d'), range);
        assert.ok(ds.opts.tooltipTitles.every(t => /^\d{2}-\d{2} \d{2}:\d{2}$/.test(t)), range);
        assert.equal(ds.labels === ds.opts.tooltipTitles, range === '7d');
        assert.deepEqual([ds.opts.cursorPoints, us.opts.cursorPoints], [true, true]);
        assert.deepEqual([ds.opts.zoomable, us.opts.zoomable], [true, true]);
        assert.equal(ds.opts.xValueCallback, us.opts.xValueCallback);
        assert.ok(ds.opts.plugins.some(p => p && p.hooks && p.hooks.setSelect));
    }
});

test('segment x-axis tick formatting follows visible zoom span across 24h and 30d boundaries', () => {
    const c = loadContext();
    const ts = Math.floor(NOW / 1000);
    const fmt = span => c.docsightFormatXAxisLabel(ts, span);
    const DAY_S = 86400;

    c._fritzCableRange = 'all';
    const axisAll = c._fritzCablePrepareAxis([{timestamp: iso(0)}]);
    assert.equal(axisAll.xValueCallback(null, {}), '');
    assert.equal(axisAll.xValueCallback(ts, {_zoomRange: null}), fmt('all'));
    for (const [spanSec, expectedStyle] of [
        [600, '24h'], [DAY_S, '24h'], [DAY_S + 1, '7d'],
        [7 * DAY_S, '7d'], [30 * DAY_S - 1, '7d'], [30 * DAY_S, '30d'], [45 * DAY_S, 'all'],
    ]) {
        assert.equal(axisAll.xValueCallback(ts, {_zoomRange: {min: ts - spanSec, max: ts}}), fmt(expectedStyle), `${spanSec}s`);
    }

    c._fritzCableRange = '7d';
    const axis7d = c._fritzCablePrepareAxis([{timestamp: iso(0)}]);
    assert.equal(axis7d.xValueCallback(ts, {}), fmt('7d'));
    assert.equal(axis7d.xValueCallback(ts, {_zoomRange: {min: ts - 3600, max: ts}}), fmt('24h'));
});

test('changing segment range clears both zoom ranges via range helper and view state, while same range keeps them', () => {
    const c = setup();
    const segTabs = ['24h', '7d', '30d', 'all'].map(v => ({
        getAttribute: a => a === 'data-range' ? v : null, setAttribute() {}, classList: {toggle() {}},
    }));
    c.URLSearchParams = URLSearchParams;
    c.document.getElementById = id => id === 'fritz-cable-range-tabs' ? {querySelectorAll: () => segTabs} : null;
    const zoom = {min: 1000, max: 2000};
    for (const [apply, expected] of [
        [() => c._fritzCableSetRange('all'), [zoom, zoom]],
        [() => c._fritzCableSetRange('7d'), [null, null]],
        [() => { c.location.hash = '#segment-utilization?range=7d'; c.applyFritzCableViewState(); }, [zoom, zoom]],
        [() => { c.location.hash = '#segment-utilization?range=24h'; c.applyFritzCableViewState(); }, [null, null]],
    ]) {
        c.charts['fritz-cable-ds-chart'] = {_zoomRange: zoom};
        c.charts['fritz-cable-us-chart'] = {_zoomRange: zoom};
        apply();
        assert.deepEqual([c.charts['fritz-cable-ds-chart']._zoomRange, c.charts['fritz-cable-us-chart']._zoomRange], expected);
    }
});
