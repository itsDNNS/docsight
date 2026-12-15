'use strict';

/* Data, labels and ids reach DOCSight's HTML strings escaped, class tokens come
   from allowlists, and delegated actions only reach the page's own handlers. */

const assert = require('node:assert/strict');
const fs = require('node:fs');
const path = require('node:path');
const test = require('node:test');
const vm = require('node:vm');

const source = file => fs.readFileSync(path.join(__dirname, '../../app', file), 'utf8');
const HOSTILE = '"><img src=x onerror=alert(1)>';
const catalog = require('./english-catalog');
const hostileCatalog = () => new Proxy(catalog(), {
    get: (target, key) => (typeof key === 'string' ? HOSTILE + key : target[key]),
});
// Neither a tag nor an attribute may break out: an escaped quote reads &quot;, never ".
const assertInert = html => assert.doesNotMatch(String(html), /<img|"&gt;/i);

/* ── actions.js ── */

function matchesSimple(el, selector) {
    const match = /^([a-z]*)((?:\[[^\]]+\])*)((?:\.[\w-]+)*)$/.exec(selector);
    if (!match || (match[1] && el.tag !== match[1])) return false;
    const attrs = (match[2].match(/\[[^\]]+\]/g) || []).map(attr => attr.slice(1, -1));
    const classes = (match[3].match(/\.[\w-]+/g) || []).map(cls => cls.slice(1));
    return attrs.every(attr => el.hasAttribute(attr)) &&
        classes.every(cls => (el.attrs.class || '').split(' ').includes(cls));
}

class FakeElement {
    constructor(tag, attrs = {}, parentElement = null) {
        Object.assign(this, {tag, attrs, parentElement});
    }
    getAttribute(name) { return this.hasAttribute(name) ? this.attrs[name] : null; }
    hasAttribute(name) { return Object.prototype.hasOwnProperty.call(this.attrs, name); }
    matches(selector) {
        return selector.split(',').some(part => {
            const [parent, child] = part.split('>').map(s => s.trim());
            if (child === undefined) return matchesSimple(this, parent);
            return matchesSimple(this, child) && !!this.parentElement && matchesSimple(this.parentElement, parent);
        });
    }
    closest(selector) {
        for (let el = this; el; el = el.parentElement) if (el.matches(selector)) return el;
        return null;
    }
    contains(other) {
        for (let el = other; el; el = el.parentElement) if (el === this) return true;
        return false;
    }
}

function loadActions() {
    const listeners = {};
    const calls = [];
    const pills = [];
    const spy = name => function(...args) { calls.push([name, ...args]); };
    const page = {
        Element: FakeElement,
        document: {addEventListener(type, listener) { listeners[type] = listener; }},
        appHandler: spy('appHandler'),
        selectPill: (tab, callback) => pills.push(callback),
        // Bound functions print as native code, like the browser's own globals.
        open: spy('open').bind(null),
        fetch: spy('fetch').bind(null),
        setTimeout: spy('setTimeout').bind(null),
        postMessage: spy('postMessage').bind(null),
    };
    page.window = page;
    vm.runInNewContext(source('static/js/actions.js'), page);
    const click = el => listeners.click({target: el});
    return {page, calls, pills, click, change: el => listeners.change({target: el})};
}

test('delegated actions call the page handler with its JSON arguments', () => {
    const {calls, click, change} = loadActions();
    click(new FakeElement('button', {'data-action': 'appHandler', 'data-action-args': '[1,"x"]'}));
    const passing = new FakeElement('input', {'data-change-action': 'appHandler', 'data-action-pass': 'element', 'data-action-args': '[2]'});
    change(passing);
    click(new FakeElement('button', {'data-action': 'appHandler'}));
    assert.deepEqual(calls, [['appHandler', 1, 'x'], ['appHandler', passing, 2], ['appHandler']]);
});

test('delegated actions never reach browser built-ins or inherited properties', () => {
    const {calls, click} = loadActions();
    for (const name of ['open', 'fetch', 'setTimeout', 'postMessage', 'eval', 'Function', 'constructor', 'toString', '__proto__', 'missing']) {
        assert.doesNotThrow(() => click(new FakeElement('button', {'data-action': name, 'data-action-args': '["https://evil.test"]'})), name);
    }
    assert.deepEqual(calls, []);
});

test('malformed or non-array action arguments call nothing and throw nothing', () => {
    const {calls, click} = loadActions();
    for (const args of ['[1,', '{"0":1}', '"text"', '42', 'null']) {
        assert.doesNotThrow(() => click(new FakeElement('button', {'data-action': 'appHandler', 'data-action-args': args})), args);
    }
    assert.deepEqual(calls, []);
});

test('a pill group only passes on a page handler as its callback', () => {
    const {page, pills, click} = loadActions();
    for (const name of ['appHandler', 'open', 'constructor']) {
        const group = new FakeElement('div', {'data-pill-action': name, class: 'segmented'});
        click(new FakeElement('button', {class: 'segmented-option'}, group));
    }
    assert.deepEqual(pills, [page.appHandler, null, null]);
});

/* ── correlation.js ── */

function fakeRow() {
    return {
        attrs: {},
        setAttribute(name, value) { this.attrs[name] = String(value); },
        addEventListener() {},
        set innerHTML(value) { this.html = value; },
    };
}

test('the correlation table escapes every value and keeps the health class to known levels', () => {
    const rows = [];
    const tbody = {firstChild: null, appendChild: row => rows.push(row)};
    const page = {
        T: hostileCatalog(),
        docsightParseTime: value => new Date(value),
        formatDocsightTime: value => String(value),
        docsightHTML: html => html,
        ResizeObserver: class { observe() {} },
        document: {
            getElementById: id => (id === 'correlation-tbody' ? tbody : null),
            createElement: fakeRow,
            addEventListener() {},
        },
        DOCSightCorrelationData: require('../../app/static/js/correlation-data.js'),
        DOCSightCorrelationChart: {},
        DOCSightCorrelationLegend: require('../../app/static/js/correlation-legend.js'),
        DOCSightWindowShift: {create: () => ({})},
    };
    page.window = page;
    vm.createContext(page);
    vm.runInContext(source('static/js/utils.js'), page);
    vm.runInContext(source('static/js/correlation.js'), page);

    page.renderCorrelationTable([
        {source: 'modem', timestamp: '2026-01-01T00:00:00', health: HOSTILE, ds_snr_min: HOSTILE,
            ds_power_avg: HOSTILE, us_power_avg: HOSTILE, ds_uncorrectable_errors: HOSTILE},
        {source: 'speedtest', timestamp: '2026-01-01T01:00:00', download_mbps: 100, upload_mbps: 10, ping_ms: HOSTILE, jitter_ms: HOSTILE},
        {source: 'capture', timestamp: '2026-01-01T02:00:00', status: 'completed', linked_result_id: HOSTILE},
        {source: HOSTILE, timestamp: '2026-01-01T03:00:00'},
    ]);

    assert.equal(rows.length, 4);
    rows.forEach(row => assertInert(row.html));
    const modemRow = rows.find(row => row.attrs['data-src'] === 'modem');
    assert.match(modemRow.html, /class="st-health-badge health-unknown"/);
    assert.ok(rows.find(row => row.attrs['data-src'] === HOSTILE).html.includes('&lt;img src=x onerror=alert(1)&gt;'));
});

/* ── settings/smart-capture.js ── */

test('the smart capture history escapes every value and keeps the status class to known states', async () => {
    const rows = [];
    const tbody = {firstChild: null, appendChild: row => rows.push(row)};
    const page = {
        DOCSightSettings: {}, T: hostileCatalog(), docsightUrl: url => url, docsightHTML: html => html,
        formatDocsightTime: value => String(value),
        fetch: async () => ({json: async () => ({executions: [
            {created_at: HOSTILE, trigger_type: HOSTILE, status: HOSTILE, linked_result_id: HOSTILE},
            {status: 'completed', last_error: HOSTILE},
        ]})}),
        document: {getElementById: id => (id === 'sc-history-tbody' ? tbody : null), createElement: fakeRow},
    };
    vm.createContext(page);
    vm.runInContext(source('static/js/utils.js'), page);
    vm.runInContext(source('static/js/settings/smart-capture.js'), page);
    page.DOCSightSettings.smart_capture({showToast: () => assert.fail('history failed')}).loadSmartCaptureHistory();
    await new Promise(setImmediate);
    assert.equal(rows.length, 2);
    rows.forEach(row => assertInert(row.html));
    assert.deepEqual(rows.map(row => /sc-status-([^"]*)"/.exec(row.html)[1]), ['pending', 'completed']);
});

/* ── events.js ── */

function loadEvents() {
    const page = {
        T: hostileCatalog(),
        docsightUrl: url => url,
        formatDocsightTime: value => String(value),
        DOCSightEventLogData: require('../../app/static/js/event-log-data.js'),
        document: {getElementById: () => null, querySelectorAll: () => [], addEventListener() {}},
        fetch: () => ({then: () => ({then: () => ({catch() {}})})}),
        setInterval() {},
        console,
    };
    page.window = page;
    vm.createContext(page);
    vm.runInContext(source('static/js/utils.js'), page);
    vm.runInContext(source('static/js/events.js'), page);
    return page;
}

test('event days, runs and rows escape ids, keys, day names and labels', () => {
    const page = loadEvents();
    const event = id => ({id, timestamp: '2026-01-01T00:00:00', severity: HOSTILE, event_type: 'error_spike',
        details: {delta: 5, prev: 1, current: 6}});
    const html = page._eventDayHtml({day: HOSTILE, items: [
        {kind: 'event', event: event(HOSTILE)},
        {kind: 'group', key: 'g' + HOSTILE, eventType: 'error_spike', severity: HOSTILE,
            events: [event(HOSTILE + 'a'), event(HOSTILE + 'b')], newest: event(HOSTILE + 'a'), oldest: event(HOSTILE + 'b')},
    ]});
    assertInert(html);
    assert.doesNotMatch(html, /ev-sev-"/);
    assert.match(html, /class="ev-row ev-group ev-sev-info/);
    assert.ok(html.includes('id="events-day-&quot;&gt;&lt;img'));
});

/* ── utils.js ── */

function loadUtils(globals = {}) {
    const page = {...globals};
    vm.runInNewContext(source('static/js/utils.js'), page);
    return page;
}

function redacted(text, toggles = ['customers']) {
    const page = loadUtils({document: {getElementById: id => ({checked: toggles.includes(id.replace('export-redact-', ''))})}});
    page.exportRawText = text;
    return page.getExportPreviewText();
}

test('customer redaction keeps covering its formats', () => {
    assert.equal(redacted('Customer ref: K-123456'), '[redacted-customer]');
    assert.equal(redacted('Kundennummer: 123 456 789\nnext'), '[redacted-customer]\nnext');
    assert.equal(redacted('Kundennummer: 12 345 678'), '[redacted-customer]');
    assert.equal(redacted('Account: A 12345'), '[redacted-customer]');
    assert.equal(redacted('account no. ABC-123'), '[redacted-customer]');
    assert.equal(redacted('customerid 99887'), '[redacted-customer]');
    assert.equal(redacted('Contract #XY12345'), '[redacted-customer]');
    assert.equal(redacted('Contact: dennis@example.net'), 'Contact: [redacted-customer]');
    assert.equal(redacted('DOCSIS health: warning'), 'DOCSIS health: warning');
});

test('email redaction removes the full address under every toggle combination with customers enabled', () => {
    for (const toggles of [['customers'], ['customers', 'ips'], ['customers', 'hostnames'], ['customers', 'ips', 'hostnames']]) {
        for (const email of ['dennis@example.net', 'first.last@example.net', 'K-123@example.net']) {
            assert.equal(redacted('Contact: ' + email, toggles), 'Contact: [redacted-customer]');
        }
    }
});

test('IP redaction covers IPv4, IPv6 short forms and prefixes while keeping times and punctuation intact', () => {
    for (const ip of ['203.0.113.45', '2001:db8::42', '2001:0db8:85a3:0000:0000:8a2e:0370:7334',
        '::1', '::', '2001:db8::', '2a02:8109::/48', '::ffff:192.0.2.1/128', '2001:db8::ffff:192.0.2.1']) {
        assert.equal(redacted('Addr: ' + ip, ['ips']), 'Addr: [redacted-ip]', ip);
    }
    for (const [input, expected, toggles] of [
        ['IP:2001:db8::42 and IP:2001:db8::/48', 'IP:[redacted-ip] and IP:[redacted-ip]', ['ips']],
        ['2001:db8::1: failed', '[redacted-ip]: failed', ['ips']],
        ['Time: 12:34:56, note foo::bar and DOCSIS 3.1', 'Time: 12:34:56, note foo::bar and DOCSIS 3.1', ['ips']],
        ['IP: 203.0.113.45 Host: fritzbox.local Time: 12:34:56', 'IP: 203.0.113.45 Host: [redacted-hostname] Time: 12:34:56', ['hostnames']],
        ['Account: 2001:db8::/48 Host: fritzbox.local', 'Account: [redacted-ip] Host: [redacted-hostname]', ['ips', 'hostnames', 'customers']],
    ]) {
        assert.equal(redacted(input, toggles), expected);
    }
});

test('customer redaction stays linear on long whitespace and separator runs', () => {
    for (const hostile of [
        'customer' + ' '.repeat(50000) + '!',
        'customer ' + ' \t'.repeat(25000) + '!',
        'customer A' + ' -'.repeat(25000) + '!',
        'account no.' + ' '.repeat(50000) + '#',
    ]) {
        const started = process.hrtime.bigint();
        redacted(hostile);
        assert.ok(process.hrtime.bigint() - started < 500_000_000n, 'redaction took longer than 500 ms');
    }
});

test('the copy button shows the confirmation as text and restores its own label after repeated copies', async () => {
    let restore = null;
    const button = {textContent: '\u{1F4CB} Copy letter text', dataset: {}};
    const page = loadUtils({
        T: {copied: HOSTILE},
        navigator: {clipboard: {writeText: async () => {}}},
        setTimeout: fn => { restore = fn; return 1; },
        clearTimeout() {},
        document: {getElementById: id => (id === 'report-copy-btn' ? button
            : id === 'report-complaint-text' ? {value: 'letter', select() {}, setSelectionRange() {}} : null)},
    });
    page.copyComplaint();
    await new Promise(setImmediate);
    page.copyComplaint();
    await new Promise(setImmediate);
    assert.equal(button.textContent, '✓ ' + HOSTILE);
    restore();
    assert.equal(button.textContent, '\u{1F4CB} Copy letter text');
});

/* ── Lifecycle and robustness ── */

test('a malformed percent escape in the channel hash yields no parameters instead of throwing', () => {
    const page = {location: {hash: '#channels?mode=timeline&range=%E0%A4%A'}, URLSearchParams,
        document: {addEventListener() {}}};
    page.window = page;
    vm.runInNewContext(source('static/js/channels.js'), page);
    assert.deepEqual({...page.parseChannelHash()}, {});
    page.location.hash = '#channels?mode=compare&range=7d';
    assert.deepEqual({...page.parseChannelHash()}, {mode: 'compare', range: '7d'});
});

test('reopening the events view without filters in the hash resets every filter to its default', () => {
    const pressed = el => el.attrs['aria-pressed'];
    const control = attrs => ({attrs, classList: {toggle() {}},
        getAttribute(name) { return this.attrs[name]; }, setAttribute(name, value) { this.attrs[name] = value; }});
    const tabs = ['', 'info', 'warning', 'critical'].map(severity => control({'data-severity': severity}));
    const pill = control({}), toggle = {checked: true};
    const controls = {'device-filter-pill': pill, 'hide-operational-toggle': toggle};
    const page = {
        T: catalog(), URLSearchParams, setInterval() {}, docsightUrl: url => url,
        location: {hash: '#events?severity=warning&device=1&operational=shown'},
        document: {
            getElementById: id => controls[id] || null,
            querySelectorAll: selector => (selector === '#events-severity-tabs [data-severity]' ? tabs : []),
            addEventListener() {},
        },
        fetch: () => new Promise(() => {}),
    };
    page.window = page;
    vm.createContext(page);
    for (const file of ['view-state.js', 'event-log-data.js', 'events.js']) vm.runInContext(source('static/js/' + file), page);
    const filters = () => [...vm.runInContext('[_currentSeverityFilter, _deviceOnlyFilter, _hideOperational]', page)];

    page.applyEventsViewState();
    assert.deepEqual(filters(), ['warning', true, false]);
    assert.deepEqual(tabs.map(pressed), ['false', 'false', 'true', 'false']);
    assert.equal(pressed(pill), 'true');
    assert.equal(toggle.checked, false);

    page.location.hash = '#events';
    page.applyEventsViewState();
    assert.deepEqual(filters(), ['', false, true]);
    assert.deepEqual(tabs.map(pressed), ['true', 'false', 'false', 'false']);
    assert.equal(pressed(pill), 'false');
    assert.equal(toggle.checked, true);
});

test('copying a new API token without the Clipboard API falls back to a temporary textarea', () => {
    const toasts = [], body = [];
    let copiedText = null;
    const page = {
        DOCSightSettings: {}, T: catalog(), navigator: {},
        document: {
            getElementById: id => (id === 'api-token-plaintext' ? {textContent: 'dsk_secret'} : null),
            createElement: () => ({style: {}, setAttribute() {}, select() {}, setSelectionRange() { copiedText = this.value; }}),
            execCommand: command => command === 'copy' && copiedText !== null,
            body: {appendChild: el => body.push(el), removeChild: el => body.splice(body.indexOf(el), 1)},
        },
    };
    vm.runInNewContext(source('static/js/settings/tokens.js'), page);
    page.DOCSightSettings.tokens({showToast: (...args) => toasts.push(args)}).copyToken();
    assert.equal(copiedText, 'dsk_secret');
    assert.equal(body.length, 0);
    assert.deepEqual(toasts, [[page.T.api_token_copied, true]]);
});

test('destroying a chart cancels its pending resize', () => {
    const timers = new Map(), cleared = [], elements = new Map();
    let nextTimer = 0, observed = null;
    function Chart(options, data) {
        Object.assign(this, {options, data, width: 400, destroy() {}, setSize() {}, setScale() {}});
    }
    Chart.paths = {bars: () => () => {}, stepped: () => () => {}};
    const element = () => ({tagName: 'DIV', style: {}, offsetWidth: 800, offsetHeight: 400, closest: () => null});
    const page = {
        document: {getElementById(id) {
            if (!elements.has(id)) elements.set(id, element());
            return elements.get(id);
        }, documentElement: {lang: 'en', getAttribute: () => 'dark'}},
        uPlot: Chart, T: {},
        setTimeout: fn => { timers.set(++nextTimer, fn); return nextTimer; },
        clearTimeout: id => { cleared.push(id); timers.delete(id); },
        requestAnimationFrame() {},
        ResizeObserver: class { constructor(fn) { observed = fn; } observe() {} disconnect() {} },
        DOCSightModal: {open() {}, close() {}},
    };
    page.window = page;
    vm.runInNewContext(source('static/js/chart-engine.js'), page);
    page.renderChart('chart', ['a', 'b'], [{label: 'x', data: [1, 2]}], 'line', null, {});
    const before = new Set(timers.keys());
    observed([{contentRect: {width: 700}}]);
    const resizeTimer = [...timers.keys()].find(id => !before.has(id));
    assert.ok(resizeTimer, 'the resize was not scheduled');
    page.charts.chart.destroy();
    assert.ok(cleared.includes(resizeTimer));
    assert.ok(!timers.has(resizeTimer));
});
