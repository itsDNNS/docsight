'use strict';

const assert = require('node:assert/strict');
const fs = require('node:fs');
const path = require('node:path');
const vm = require('node:vm');
const test = require('node:test');
const root = path.resolve(__dirname, '../..');

function element() {
    const classes = new Set();
    return {
        style: {setProperty() {}}, dataset: {}, innerHTML: '', textContent: '',
        classList: {
            add: name => classes.add(name), remove: name => classes.delete(name),
            contains: name => classes.has(name),
            toggle(name, on) { if (on) classes.add(name); else classes.delete(name); }
        },
        replaceChildren() { this.innerHTML = ''; },
        addEventListener() {}, removeEventListener() {},
        querySelectorAll: () => [], querySelector: () => null,
        setAttribute() {}, getAttribute: () => null,
    };
}

function browser(ids = [], hash = '') {
    const elements = Object.fromEntries(ids.map(id => [id, element()]));
    const listeners = {};
    const timers = new Map();
    let nextTimer = 0;
    let listenerCount = 0;
    const context = {
        document: {
            getElementById: id => elements[id] || null,
            querySelector: () => null,
            querySelectorAll: selector => selector === '.main-content > .view'
                ? Object.entries(elements).filter(([id]) => id.startsWith('view-')).map(([, el]) => el) : [],
            addEventListener() { listenerCount++; },
            documentElement: element(), body: element(), hidden: false,
        },
        location: {hash, pathname: '/docsight/', search: '?lang=en'},
        history: {replaceState(_state, _title, url) { context.location.hash = ''; context.replacedUrl = url; }},
        navigator: {onLine: true},
        localStorage: {getItem: () => null, setItem() {}},
        matchMedia: () => ({matches: false}),
        addEventListener(name, fn) { listenerCount++; listeners[name] = fn; },
        setTimeout(fn) { timers.set(++nextTimer, fn); return nextTimer; },
        clearTimeout(id) { timers.delete(id); },
        setInterval(fn) { timers.set(++nextTimer, fn); return nextTimer; },
        clearInterval(id) { timers.delete(id); },
        lucide: {createIcons() {}}, currentView: 'live', T: require('./english-catalog')(),
        DOCSightBrowserContracts: {parseDashboardBootstrapText: () => ({translations: {}})},
        fetch() { throw new Error('Unexpected fetch'); },
    };
    context.window = context;
    vm.createContext(context);
    run(context, 'app/static/js/trusted-html.js');
    run(context, 'app/static/js/view-state.js');
    return {context, elements, listeners, timers, listenerCount: () => listenerCount};
}

function run(context, file) {
    vm.runInContext(fs.readFileSync(path.join(root, file), 'utf8'), context, {filename: file});
}

test('Speedtest rows distinguish missing measurements from measured zero', () => {
    const {context, elements} = browser(['speedtest-tbody']);
    const rows = [];
    context.document.createElement = () => element();
    elements['speedtest-tbody'].appendChild = row => rows.push(row.innerHTML);
    context.escapeHtml = value => String(value);
    context.formatDocsightTime = value => String(value);
    run(context, 'app/modules/speedtest/static/main.js');
    context._speedtestAllData = [
        {id: 1, download_mbps: 100, upload_mbps: 20, ping_ms: null, jitter_ms: null, packet_loss_pct: null},
        {id: 2, download_mbps: 100, upload_mbps: 20, ping_ms: 0, jitter_ms: 0, packet_loss_pct: 0},
        {id: 3, download_mbps: null, upload_mbps: null, ping_ms: null, jitter_ms: null, packet_loss_pct: null},
        {id: 4, download_mbps: 0, upload_mbps: 0, ping_ms: '<b>x</b>', jitter_ms: 0, packet_loss_pct: 0},
        {id: 5, download_mbps: 100, upload_mbps: null, ping_ms: 10, jitter_ms: 1, packet_loss_pct: 0},
    ];
    context.renderSpeedtestRows();
    assert.equal((rows[0].match(/&#8212;/g) || []).length, 3);
    assert.doesNotMatch(rows[0], /null|0%/);
    assert.match(rows[1], /0 ms/);
    assert.match(rows[1], /0%/);
    assert.equal((rows[2].match(/&#8212;/g) || []).length, 5);
    assert.doesNotMatch(rows[2], /null|Mbps|val-bad/);
    assert.match(rows[3], /0 Mbps.*0 Mbps.*<b>x<\/b> ms/);
    assert.match(rows[4], /100 Mbps/);
    assert.equal((rows[4].match(/&#8212;/g) || []).length, 1);
    assert.doesNotMatch(rows[4], /null|val-bad/);
});

test('Speedtest chart keeps missing speeds null, real zero at 0, excludes null from median and skips tint over null', () => {
    const {context} = browser(['speedtest-chart-container', 'speedtest-chart']);
    let chartArgs;
    Object.assign(context, {
        getPillValue: () => '7', docsightParseTime: v => new Date(v),
        docsightFormatXAxisLabel: () => 't', formatDocsightTime: v => v,
        getComputedStyle: () => ({getPropertyValue: () => '#888'}),
        renderChart: (...args) => { chartArgs = args; },
    });
    run(context, 'app/modules/speedtest/static/main.js');
    context._speedtestAllData = [
        {id: 1, timestamp: '2026-01-01T10:00:00Z', download_mbps: 100, upload_mbps: 20, ping_ms: 10},
        {id: 2, timestamp: '2026-01-01T11:00:00Z', download_mbps: null, upload_mbps: null, ping_ms: null},
        {id: 3, timestamp: '2026-01-01T12:00:00Z', download_mbps: 0, upload_mbps: 0, ping_ms: 0},
        {id: 4, timestamp: '2026-01-01T13:00:00Z', download_mbps: 100, upload_mbps: 20, ping_ms: 10},
    ];
    context.renderSpeedtestChart();
    const [, , datasets, , zones, opts] = chartArgs;
    assert.deepEqual(Array.from(datasets, d => Array.from(d.data)), [[100, null, 0, 100], [20, null, 0, 20], [10, null, 0, 10]]);
    assert.equal(zones[1].value, 80); // median of [100, 0, 100] is 100 (null excluded)
    const rects = [];
    const ctx = {save() {}, restore() {}, fillRect(x, _y, w) { rects.push([x, w]); }};
    opts.plugins[0].hooks.drawAxes[0]({
        data: [[0, 1, 2, 3], [100, null, 0, 100]], ctx, bbox: {top: 0, height: 100}, valToPos: x => x * 10,
    });
    assert.deepEqual(rects, [[20, 10]]);
});

function speedtestDetail(signal, data) {
    const {context} = browser();
    context.document.createElement = tag => ({...element(), tag, children: [], appendChild(child) { this.children.push(child); }});
    context.formatDocsightTime = (value, style) => `${style} ${value}`;
    context.document.documentElement.lang = 'en';
    run(context, 'app/modules/speedtest/static/main.js');
    const card = context.document.createElement('div');
    context._renderSpeedtestDetail(signal, data, card);
    const text = node => node.children.length ? node.children.map(text).join(' | ') : node.textContent;
    return Object.fromEntries(card.children.map(part => [part.className || part.tag, part.children.map(child => [child.className, text(child)])]));
}

test('Speedtest detail leads with what the test measured, then the line at that time, then folded details', () => {
    const parts = speedtestDetail({
        found: true, health: 'critical', health_issues: ['ds_power_tolerated', 'uncorr_errors_critical'], snapshot_timestamp: '2026-12-01T07:08:00Z',
        ds_power_avg: 4.5, ds_snr_avg: 38.5, us_power_avg: null, ds_uncorrectable_errors: 18200,
        ds_total: 33, us_total: 4, us_channels: [{channel_id: 0, modulation: '16QAM'}],
    }, {isp: 'Cable ISP', is_vpn: true, ping_ms: 16, ping_low: 13.6, ping_high: 16.9, dl_latency_iqm: 86.2, dl_latency_jitter: 16, ul_latency_iqm: 15.5,
        server_location: 'Frankfurt', server_country: 'Germany', server_host: 'speedtest.example.net', dl_bytes: 1267000000, dl_elapsed_ms: 9400,
        result_url: 'https://www.speedtest.net/result/1'});

    assert.deepEqual(parts['snapshot-kpis st-detail-kpis'], [
        ['snapshot-kpi is-warn', 'Latency under load | ↓ +70 ms · ↑ +0 ms | Idle ping 16 ms'],
        ['snapshot-kpi', 'Ping Range | 13.6–16.9 ms | Jitter under load ↓ 16 ms'],
        ['snapshot-kpi', 'Server | Frankfurt | Germany · speedtest.example.net'],
    ]);
    assert.deepEqual(parts['st-detail-line'], [
        ['st-sig-label', 'Line at test time'], ['badge badge-crit', 'Critical'],
        ['st-detail-why', 'Uncorrectable error share critical · Downstream power slightly out of spec'],
        ['st-detail-figures', 'DS 4.5 dBmV | SNR 38.5 dB | 18,200 uncorr.'],
    ]);
    const [details, vpn, link] = parts['st-detail-foot'];
    assert.equal(details[1].split(' | ')[0], 'Details · Cable ISP');
    assert.ok(details[1].includes('Data transferred | ↓ 1.18 GB / 9.4 s'));  // an amount, not a speed
    assert.ok(details[1].endsWith('US Modulation | Ch0 16QAM'));
    assert.deepEqual([vpn, link], [['badge badge-tolerated', 'VPN'], ['st-ookla-link', '↗ View on Speedtest.net']]);
});

test('Speedtest detail without a snapshot or measurements shows the reason and no empty sections', () => {
    assert.deepEqual(speedtestDetail({found: false, message: 'No snapshot near this test'}, {}),
        {'st-detail-line': [['st-sig-label', 'Line at test time'], ['st-detail-why', 'No snapshot near this test']]});
});

test('Latency under load is graded like Waveform: above 60 ms C, above 200 ms D', () => {
    const tone = iqm => speedtestDetail({found: false}, {ping_ms: 10, dl_latency_iqm: iqm})['snapshot-kpis st-detail-kpis'][0][0];
    assert.deepEqual([50, 75, 260].map(tone), ['snapshot-kpi', 'snapshot-kpi is-warn', 'snapshot-kpi is-bad']);
});

test('A failed detail request is not kept, so opening the row again asks again', async () => {
    const {context} = browser();
    let calls = 0;
    context.docsightUrl = url => url;
    context.fetch = () => { calls++; return Promise.resolve({ok: false, status: 500, json: () => Promise.resolve({error: 'x'})}); };
    run(context, 'app/modules/speedtest/static/main.js');
    const cache = {};
    await assert.rejects(context._speedtestCached(cache, 7, '/api/speedtest/7'));
    await assert.rejects(context._speedtestCached(cache, 7, '/api/speedtest/7'));
    assert.deepEqual([calls, Object.keys(cache)], [2, []]);
});

test('Speedtest signal detail requests the page language', () => {
    const {context} = browser();
    const urls = [];
    context.document.documentElement.lang = 'de';
    context.document.createElement = () => ({...element(), appendChild() {}});
    context.docsightUrl = url => url;
    context.fetch = url => { urls.push(url); return new Promise(() => {}); };
    run(context, 'app/modules/speedtest/static/main.js');
    const row = {nextElementSibling: null, children: [], after() {}};
    context.toggleSpeedtestSignal({...element(), getAttribute: () => '7', closest: () => row});
    assert.equal(urls[0], '/api/speedtest/7/signal?lang=de');
});

test('Speedtest rows name their expand toggle and show the server name', () => {
    const {context, elements} = browser(['speedtest-tbody']);
    const rows = [];
    context.document.createElement = () => element();
    elements['speedtest-tbody'].appendChild = row => rows.push(row.innerHTML);
    context.escapeHtml = value => String(value).replace(/&/g, '&amp;');
    context.formatDocsightTime = value => String(value);
    run(context, 'app/modules/speedtest/static/main.js');
    context._speedtestAllData = [
        {id: 7, server_id: 34567, server_name: '1&1 Versatel - Dusseldorf', download_mbps: 100, upload_mbps: 20},
        {id: 8, server_id: 12345, download_mbps: 100, upload_mbps: 20},
    ];
    context.renderSpeedtestRows();
    assert.match(rows[0], /aria-label="Show signal at this time"/);
    assert.match(rows[0], /aria-expanded="false"/);
    assert.match(rows[0], /aria-controls="st-signal-7"/);
    assert.match(rows[0], /<td class="st-col-server" data-label="Server" title="#34567">1&amp;1 Versatel - Dusseldorf<\/td>/);
    assert.match(rows[1], /<td class="st-col-server" data-label="Server">#12345<\/td>/);
    for (const column of ['time', 'dl', 'ul', 'ping', 'jitter', 'loss']) {
        assert.match(rows[0], new RegExp('<td class="st-col-' + column + '[^"]*" data-label="[^"]+"'));
    }
});

const runRow = id => ({id, download_mbps: id, upload_mbps: 1, ping_ms: 1});
const ranTest = id => `success: Speedtest complete: ${id} / 1 Mbps, 1 ms`;
const ranLong = 'warning: Speedtest is taking longer than expected. Refresh to check.';
const [before, failed] = [[runRow(100)], 'error: Network error'];
// 101 finishes between the click (newest cached: 100) and the queued 102. A 'slow' request answers only at the
// given second, or never, and a 'broken' one then fails; 'throw' fails before it is sent, 500 answers with an
// error. The deadline is at 150 s.
for (const [label, queuedId, first, polls, answerAt, toast, sent, posts] of [
    ['reports the test it queued', 102, before, [[runRow(101), runRow(100)], [runRow(102), runRow(101)]], null,
        ranTest(102), 2, 1],
    ['compares only the first row without a queued id', null, before, [[runRow(100), runRow(101)], [runRow(101)]], null,
        ranTest(101), 2, 1],
    ['waits for a slow answer without sending another poll', 102, before, ['slow'], 100, ranTest(102), 1, 1],
    ['times out once when a poll never gets an answer', 102, before, ['slow'], null, ranLong, 1, 1],
    ['ignores an answer after the deadline', 102, before, ['slow'], 160, ranLong, 1, 1],
    ['stops polling at the deadline', 102, before, Array(30).fill([runRow(101)]), null, ranLong, 24, 1],
    ['starts no test when the first answer comes after the deadline', 102, 'slow', [], 160, ranLong, 0, 0],
    ['ignores a first answer that fails after the deadline', 102, 'broken', [], 160, ranLong, 0, 0],
    ['starts no test when the first request fails', 102, 500, [], null, failed, 0, 0],
    ['ends once when a request throws', 102, 'throw', [], null, failed, 0, 0],
    ['reports failure when queued test has no speeds', 102, before, [[{id: 102, download_mbps: null, upload_mbps: null, ping_ms: null}]],
        null, 'error: The last reading failed', 1, 1],
    ['reports failure when one speed is missing', 102, before, [[{id: 102, download_mbps: 102, upload_mbps: null, ping_ms: 5}]],
        null, 'error: The last reading failed', 1, 1],
    ['omits ping when complete pair has null ping', 102, before, [[{id: 102, download_mbps: 102, upload_mbps: 1, ping_ms: null}]],
        null, 'success: Speedtest complete: 102 / 1 Mbps', 1, 1],
    ['keeps measured zero speeds as complete', 102, before, [[{id: 102, download_mbps: 0, upload_mbps: 0, ping_ms: 0}]],
        null, 'success: Speedtest complete: 0 / 0 Mbps, 0 ms', 1, 1],
]) {
    test(`Run Speedtest ${label}`, async () => {
        const {context, elements} = browser(['speedtest-run-btn']);
        const toasts = [], timers = [], intervals = [], counts = {sent: 0, posts: 0};
        let now = 0, answer;
        Object.assign(context, {
            docsightUrl: url => url, showToast: (message, type) => toasts.push(type + ': ' + message),
            setTimeout: (fn, ms) => { const timer = {fn, at: now + ms}; timers.push(timer); return timer; },
            clearTimeout: timer => { timer.at = Infinity; },
            setInterval: fn => intervals.push(fn), clearInterval: id => { intervals[id - 1] = () => {}; },
        });
        context.document.createElement = context.document.createTextNode = () => element();
        elements['speedtest-run-btn'].appendChild = () => {};
        const reply = (body, ok = true) => Promise.resolve({ok, json: async () => body});
        context.fetch = (url, options) => {
            if (options && options.method === 'POST') return counts.posts++, reply({success: true, result_id: queuedId});
            const spec = url.endsWith('count=1') ? first : (counts.sent++, polls.shift());
            if (spec === 'throw') throw new TypeError('Failed to fetch');
            const late = spec === 'broken' ? Promise.resolve({json: () => Promise.reject(new SyntaxError('not JSON'))})
                : reply(url.endsWith('count=1') ? before : [runRow(102)]);
            if (['slow', 'broken'].includes(spec)) return new Promise(resolve => { answer = () => resolve(late); });
            return spec === 500 ? reply({error: 'unavailable'}, false) : reply(spec);
        };
        run(context, 'app/modules/speedtest/static/main.js');
        context.runSpeedtest();
        for (; now < 200000; now += 5000) {  // every five seconds the due timers fire
            for (const timer of timers.filter(t => t.at <= now)) { timer.at = Infinity; timer.fn(); }
            intervals.forEach(fn => fn());
            if (answer && now === answerAt * 1000) answer();
            await new Promise(resolve => setImmediate(resolve));
        }
        assert.deepEqual([toasts, counts, elements['speedtest-run-btn'].disabled], [[toast], {sent, posts}, false]);
    });
}

for (const name of ['journal', 'bqm', 'speedtest']) {
    test(`${name} loads on Settings and its hook is safe without dashboard globals`, () => {
        const {context, timers} = browser();
        run(context, `app/modules/${name}/static/main.js`);
        const hook = `init${name[0].toUpperCase()}${name.slice(1)}View`;
        assert.equal(typeof context[hook], 'function');
        context[hook]();
        context[hook]();
        assert.equal(timers.size, 0);
    });
}

for (const hash of ['#journal', '#bqm', '#speedtest', '#unknown?mode=timeline']) {
    test(`unavailable initial ${hash} returns to live and clears the hash`, () => {
        const {context, elements} = browser(['topnav', 'topnav-backdrop', 'theme-toggle-sidebar', 'view-dashboard'], hash);
        context.initJournalView = context.initBqmView = context.initSpeedtestView = () => assert.fail('Unavailable module initialized');
        run(context, 'app/static/js/topnav.js');
        run(context, 'app/static/js/dashboard.js');
        run(context, 'app/static/js/dashboard-routing.js');
        assert.equal(context.location.hash, '');
        assert.equal(context.currentView, 'live');
        assert.equal(elements['view-dashboard'].classList.contains('active'), true);
    });
}

test('routing accepts optional hooks, repeated activation, deactivated views and browser back', () => {
    const {context, elements, listeners} = browser(['topnav', 'topnav-backdrop', 'theme-toggle-sidebar', 'view-dashboard', 'view-speedtest']);
    const checks = [];
    Object.assign(context, {URL, fetch: url => { checks.push(new URL(url).searchParams.get('fragment')); return new Promise(() => {}); }});
    context.location.href = 'http://docsight.test/docsight/?lang=en';
    run(context, 'app/static/js/topnav.js');
    run(context, 'app/static/js/dashboard.js');
    context.switchView('speedtest');
    assert.equal(elements['view-speedtest'].classList.contains('active'), true);
    let calls = 0;
    context.initSpeedtestView = () => calls++;
    context.switchView('speedtest');
    context.switchView('speedtest');
    assert.equal(calls, 2);
    delete elements['view-speedtest'];
    context.location.hash = '#speedtest';
    listeners.hashchange();
    assert.equal(context.currentView, 'live');
    assert.equal(context.location.hash, '');
    assert.equal(calls, 2);
    assert.equal(elements['view-dashboard'].classList.contains('active'), true);
    assert.deepEqual(checks, ['dashboard'], 'coming back to Home checks for a new reading once');
});

test('BQM repeated activation retains one timer and fixed listeners, leaving cancels it', () => {
    const {context, timers, listenerCount} = browser(['view-bqm']);
    context.todayStr = () => '2026-09-05';
    run(context, 'app/modules/bqm/static/main.js');
    context._bqmDatesLoaded = true;
    context.renderBqmCalendar = () => {};
    let loads = 0;
    context.loadBqmLive = () => loads++;
    context.currentView = 'bqm';
    const before = listenerCount();
    for (let i = 0; i < 5; i++) context.initBqmView();
    assert.equal(timers.size, 1);
    assert.equal(listenerCount(), before);
    const [timerId, tick] = timers.entries().next().value;
    timers.delete(timerId);
    const beforeTick = loads;
    tick();
    assert.equal(loads, beforeTick + 1);
    assert.equal(timers.size, 1);
    context.stopBqmLiveRefresh();
    assert.equal(timers.size, 0);
});

test('Journal and Speedtest activation does not rebind listeners or start timers', () => {
    for (const name of ['journal', 'speedtest']) {
        const {context, timers, listenerCount} = browser([`view-${name}`]);
        run(context, `app/modules/${name}/static/main.js`);
        let loads = 0;
        context.loadJournal = context.loadSpeedtestHistory = () => loads++;
        context.loadIncidents = () => {};
        const before = listenerCount();
        const hook = `init${name[0].toUpperCase()}${name.slice(1)}View`;
        for (let i = 0; i < 5; i++) context[hook]();
        assert.equal(loads, 5);
        assert.equal(timers.size, 0);
        assert.equal(listenerCount(), before);
    }
});

test('Evidence retains unavailable status and hint while omitting impossible view actions', () => {
    const {context, elements} = browser(['evidence-items', 'view-journal']);
    run(context, 'app/static/js/utils.js');
    run(context, 'app/modules/evidence/static/main.js');
    const items = ['journal', 'bqm', 'speedtest'].map(key => ({
        key, status: 'unavailable', hint_key: 'missing',
        action: key === 'journal' ? {view: 'journal', action: 'add_note'} : {view: key}
    }));
    context._evidenceRenderItems(items);
    const html = elements['evidence-items'].innerHTML;
    assert.match(html, /data-evidence-view="journal"/);
    assert.doesNotMatch(html, /data-evidence-view="(?:bqm|speedtest)"/);
    assert.equal((html.match(/evidence-status-unavailable/g) || []).length, 3);
    assert.equal((html.match(/Review this evidence source/g) || []).length, 3);
    delete elements['view-journal'];
    context._evidenceRenderItems(items);
    const unavailableHtml = elements['evidence-items'].innerHTML;
    assert.doesNotMatch(unavailableHtml, /data-evidence-view="journal"/);
    assert.doesNotMatch(unavailableHtml, /data-evidence-action="add_note"/);
});

test('comparison health labels use the translated state names', () => {
    const {context} = browser();
    context.T = {health_good: 'Gut', 'docsight.comparison.health_unknown': 'Unbekannt'};
    run(context, 'app/modules/comparison/static/main.js');
    assert.equal(context._cmpTopHealth({good: 96, unknown: 4}), 'Gut (96%)');
    assert.equal(context._cmpTopHealth({good: 1, unknown: 3}), 'Unbekannt (75%)');
    assert.equal(context._cmpTopHealth({}), '-');
});

test('evidence status icons ship in the vendored icon subset', () => {
    const {context} = browser();
    run(context, 'app/modules/evidence/static/main.js');
    const bundle = fs.readFileSync(path.join(root, 'app/static/vendor/lucide.min.js'), 'utf8');
    for (const status of ['present', 'stale', 'missing', 'optional', 'not_applicable', 'unavailable', 'something-else']) {
        const icon = context._evidenceStatusIcon(status);
        assert.ok(bundle.includes('"' + icon + '":'), status + ' -> ' + icon);
    }
});

test('comparison fields show local time and send the matching UTC instant', () => {
    const previousTz = process.env.TZ;
    process.env.TZ = 'Europe/Berlin';
    try {
        const {context} = browser();
        run(context, 'app/modules/comparison/static/main.js');
        assert.equal(context._cmpFmtDT(new Date(2026, 2, 1, 15, 30), 0, 0), '2026-03-01T00:00');
        assert.equal(context._cmpToISO('2026-03-01T00:00'), '2026-02-28T23:00:00Z');
        assert.equal(context._cmpToISO('2026-07-01T00:00'), '2026-06-30T22:00:00Z');
        assert.equal(context._cmpToISO(''), '');
        assert.equal(context._cmpToISO('not a date'), '');
    } finally {
        if (previousTz === undefined) delete process.env.TZ;
        else process.env.TZ = previousTz;
    }
});
