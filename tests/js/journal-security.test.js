'use strict';

const assert = require('node:assert/strict');
const fs = require('node:fs');
const path = require('node:path');
const test = require('node:test');
const vm = require('node:vm');

// The journal's scripts, in the order the page loads them.
const source = ['static/js/journal-entry.js', 'static/js/journal-timeline.js', 'static/js/journal-cases.js', 'static/main.js']
    .map(file => fs.readFileSync(path.resolve(__dirname, '../../app/modules/journal', file), 'utf8'))
    .join('\n');

/* The page's shared scripts, then the journal. */
function runJournalPage(context) {
    for (const file of ['utils.js', 'trusted-html.js']) {
        vm.runInContext(fs.readFileSync(path.resolve(__dirname, '../../app/static/js', file), 'utf8'), context, {filename: file});
    }
    vm.runInContext(source, context, {filename: 'journal'});
}

function functionBody(name, nextName) {
    const start = source.indexOf(`function ${name}(`);
    const end = source.indexOf(`function ${nextName}(`, start + 1);
    assert.notEqual(start, -1, `${name} must exist`);
    assert.notEqual(end, -1, `${nextName} must follow ${name}`);
    return source.slice(start, end);
}

test('Journal attachments do not interpolate data into executable HTML', () => {
    const attachments = functionBody('renderAttachments', 'saveEntry');

    assert.doesNotMatch(attachments, /item\.innerHTML\s*=/);
    assert.doesNotMatch(attachments, /\.(?:innerHTML|outerHTML)\s*=|insertAdjacentHTML|\bonclick\b/);
});

test('Journal PDF actions do not interpolate incident names into inline handlers', () => {
    const timeline = functionBody('renderIncidentTimeline', '_renderTimelineChart');

    assert.doesNotMatch(timeline, /onclick=["']downloadIncidentPdf/);
});

const hostile = String.raw`'"\\'"\\');globalThis.injected = true;//<img src=x onerror="globalThis.injected=true">&quot;`.repeat(3);

// This DOM records HTML sinks without parsing them. Unexpected HTML construction
// fails immediately; listener dispatch never evaluates strings. URL properties
// record the assigned value (browser URL normalization is outside this test).
function journalHarness() {
    const nodes = new Map();
    const created = [];
    const htmlWrites = [];
    class Element {
        constructor(tagName) {
            this.tagName = tagName;
            this.children = [];
            this.className = '';
            this.style = {};
            this.listeners = new Map();
            this.disabled = false;
            this.clickCount = 0;
            this._text = '';
        }
        set textContent(value) {
            this._text = String(value);
            this.children = [];
        }
        get textContent() {
            return this._text + this.children.map(child => child.textContent).join('');
        }
        set innerHTML(value) {
            assert.doesNotMatch(value, /<[^>]*\son\w+\s*=/i, 'HTML must not contain inline handlers');
            assert.ok(
                value === '' || this.allowHeaderHTML || this.allowChartHTML ||
                (this.className === 'incident-timeline-pdf-btn' && value.startsWith('<svg ')),
                'Attachment data must not reach an HTML sink'
            );
            htmlWrites.push({node: this, value});
            this._text = '';
            this.children = [];
        }
        get innerHTML() {
            assert.fail('Do not read DOM-produced HTML for later restoration');
        }
        appendChild(child) {
            this.children.push(child);
            return child;
        }
        remove() {}
        addEventListener(type, listener) {
            assert.equal(typeof listener, 'function');
            this.listeners.set(type, [...(this.listeners.get(type) || []), listener]);
        }
        click() {
            if (this.disabled) return;
            this.clickCount++;
            for (const listener of this.listeners.get('click') || []) {
                listener.call(this, {type: 'click', target: this});
            }
        }
        querySelector(selector) {
            for (const child of this.children) {
                if (selector === '.' + child.className) return child;
                const match = child.querySelector?.(selector);
                if (match) return match;
            }
            return null;
        }
    }
    const document = {
        body: new Element('body'),
        createElement(tagName) {
            const node = new Element(tagName);
            created.push(node);
            return node;
        },
        createTextNode(value) { return {textContent: String(value)}; },
        getElementById(id) { return nodes.get(id) || null; },
        querySelector(selector) {
            for (const node of nodes.values()) {
                const match = node.querySelector(selector);
                if (match) return match;
            }
            return null;
        },
        addEventListener() {}
    };
    const context = vm.createContext({
        document,
        T: require('./english-catalog')(),
        URLSearchParams,
        // Keep hostile values intact to test the rendering boundary even when
        // upstream URL validation would reject them in the application.
        docsightUrl: value => '/docsight' + value,
        fetch: () => assert.fail('Unexpected fetch'),
        showToast: () => assert.fail('Unexpected toast')
    });
    context.window = context;
    runJournalPage(context);
    for (const id of ['header', 'entries', 'chart-card', 'signals', 'bnetz']) {
        nodes.set('incident-timeline-' + id, document.createElement('div'));
    }
    nodes.get('incident-timeline-header').allowHeaderHTML = true;
    const chart = document.createElement('div');
    chart.className = 'incident-timeline-chart-wrap';
    chart.allowChartHTML = true;
    nodes.get('incident-timeline-chart-card').appendChild(chart);
    return {context, document, nodes, created, htmlWrites};
}

test('attachment DOM preserves hostile names, URL properties, icons and original delete arguments', () => {
    const {context, document, htmlWrites, created} = journalHarness();
    const container = document.createElement('div');
    container.appendChild(document.createElement('stale'));
    const incidentId = 'incident-' + hostile;
    const attachments = ['image/png', 'application/pdf', 'text/plain', null].map((mime_type, index) => ({
        id: index === 3 ? 123 : 'attachment-' + index + hostile,
        filename: 'file-' + index + hostile,
        mime_type
    }));
    const deleted = [];
    context.deleteAttachment = (...args) => deleted.push(args);
    context.renderAttachments(attachments, container, incidentId);

    assert.equal(container.children.length, attachments.length);
    attachments.forEach((att, index) => {
        const item = container.children[index];
        assert.equal(item.className, 'attachment-item');
        const [thumb, info] = item.children;
        if (index === 0) {
            assert.equal(thumb.tagName, 'img');
            assert.equal(thumb.className, 'attachment-thumb');
            assert.equal(thumb.src, '/docsight/api/attachments/' + att.id);
            assert.equal(thumb.alt, '');
        } else {
            assert.equal(thumb.className, 'attachment-icon');
            assert.equal(thumb.textContent, index === 1 ? '\u{1F4C4}' : '\u{1F5CE}');
        }
        assert.equal(info.className, 'attachment-info');
        const [name, actions] = info.children;
        assert.equal(name.className, 'attachment-name');
        assert.equal(name.textContent, att.filename);
        assert.equal(name.children.length, 0);
        assert.equal(actions.className, 'attachment-actions');
        const [download, remove] = actions.children;
        assert.equal(download.tagName, 'a');
        assert.equal(download.href, '/docsight/api/attachments/' + att.id);
        assert.equal(download.download, '');
        assert.equal(download.title, 'Download');
        assert.equal(download.textContent, '\u2B07');
        assert.equal(remove.tagName, 'button');
        assert.equal(remove.type, 'button');
        assert.equal(remove.title, 'Delete');
        assert.equal(remove.textContent, '\u{1F5D1}');
        assert.equal(remove.listeners.get('click').length, 1);
    });
    assert.deepEqual(deleted, []);
    // Reverse order catches listeners accidentally sharing the last attachment.
    for (const item of [...container.children].reverse()) item.children[1].children[1].children[1].click();
    assert.deepEqual(deleted, [...attachments].reverse().map(att => [att.id, incidentId]));
    assert.equal(htmlWrites.length, 0);
    assert.ok(created.every(node => node.onclick === undefined));
    assert.equal(context.injected, undefined);
    context.renderAttachments([], container, incidentId);
    assert.equal(container.children.length, 0);
});

test('PDF buttons pass raw hostile and numeric incident values through click listeners', () => {
    const {context, document, nodes, htmlWrites} = journalHarness();
    const downloads = [];
    context.downloadIncidentPdf = (...args) => downloads.push(args);
    context.T.incident_download_pdf = 'PDF label ' + hostile;
    for (const id of ['incident-' + hostile, 42]) {
        const inc = {id, name: 'incident name ' + hostile, status: 'open'};
        context.renderIncidentTimeline({incident: inc});
        const header = nodes.get('incident-timeline-header');
        assert.equal(header.children.length, 1, 'Rerender must replace the previous PDF button');
        const button = document.querySelector('.incident-timeline-pdf-btn');
        assert.ok(button, 'PDF action must be a DOM-created button');
        assert.equal(button.tagName, 'button');
        assert.equal(button.type, 'button');
        assert.equal(button.onclick, undefined);
        assert.equal(button.textContent, ' ' + context.T.incident_download_pdf);
        assert.equal(button.listeners.get('click').length, 1);
        button.click();
        assert.deepEqual(downloads.at(-1), [inc.id, inc.name]);
    }
    for (const {node, value} of htmlWrites) {
        if (node === nodes.get('incident-timeline-header')) {
            assert.ok(value.includes(context.escapeHtml('incident name ' + hostile)));
            assert.ok(!value.includes('incident-' + hostile));
            assert.doesNotMatch(value, /<button|downloadIncidentPdf/);
        } else {
            assert.ok(!value.includes(hostile));
        }
    }
    assert.equal(downloads.length, 2);
    assert.equal(context.injected, undefined);
});

const mark = text => '<mark class="search-highlight">' + text + '</mark>';
for (const [text, query, expected] of [
    [`Don't work for 39 hours`, '39', `Don&#39;t work for ${mark('39')} hours`],
    ['Q&A amplifier', 'amp', `Q&amp;A ${mark('amp')}lifier`],
    ['say "hi"', 'quot', 'say &quot;hi&quot;'],
    ['Literal &amp; text', '&amp;', `Literal ${mark('&amp;amp;')} text`],
    ['AT&T outage', 't&t', `A${mark('T&amp;T')} outage`],
    ['<img src=x onerror=alert(1)> & <b>', '<b>', `&lt;img src=x onerror=alert(1)&gt; &amp; ${mark('&lt;b&gt;')}`],
    ['axb (a+b)* a.b', 'a.b', `axb (a+b)* ${mark('a.b')}`],
    ['axb (a+b)* a.b', '(A+B)*', `axb ${mark('(a+b)*')} a.b`],
    ['İstanbul link', 'stan', `İ${mark('stan')}bul link`],
    ['No match here', '', 'No match here'],
]) {
    test(`search highlight of ${JSON.stringify(query)} in ${JSON.stringify(text)} matches the text, not its escaping`, () => {
        const {context} = journalHarness();
        const html = context.highlightText(text, query);
        assert.equal(html, expected);
        assert.equal(html.replace(/<\/?mark[^>]*>/g, ''), context.escapeHtml(text));
    });
}

test('the case BNetzA list leaves out a direction that was not measured', () => {
    const {context, nodes, htmlWrites} = journalHarness();
    const bnetzDiv = nodes.get('incident-timeline-bnetz');
    bnetzDiv.allowChartHTML = true;
    context.formatDateDE = value => value;
    const row = {date: '2026-05-02', verdict: 'ok', download_max_tariff: 1000, download_measured_avg: 400.4, upload_max_tariff: 50, upload_measured_avg: 45.2};
    context.renderIncidentTimeline({
        incident: {id: 1, name: 'Slow line', status: 'open'},
        bnetz: [{...row, download_measured_avg: null}, {...row, upload_measured_avg: null}],
    });
    const html = String(htmlWrites.find(write => write.node === bnetzDiv).value);
    assert.deepEqual(html.match(/<span>[\u2191\u2193][^<]*<\/span>/g), ['<span>\u2191 45.2 / 50 Mbps</span>', '<span>\u2193 400.4 / 1000 Mbps</span>']);
});

test('the case BNetzA list says when a measurement has no verdict instead of claiming no deviation', () => {
    const {context, nodes, htmlWrites} = journalHarness();
    const bnetzDiv = nodes.get('incident-timeline-bnetz');
    bnetzDiv.allowChartHTML = true;
    context.formatDateDE = value => value;
    context.renderIncidentTimeline({
        incident: {id: 1, name: 'Slow line', status: 'open'},
        bnetz: ['unknown', 'ok', 'deviation'].map(verdict => ({date: '2026-05-02', verdict})),
    });
    const html = String(htmlWrites.find(write => write.node === bnetzDiv).value);
    assert.deepEqual(html.match(/incident-timeline-bnetz-verdict [^<]*/g), [
        'incident-timeline-bnetz-verdict val-muted">Not assessed',
        'incident-timeline-bnetz-verdict val-good">No deviation',
        'incident-timeline-bnetz-verdict val-crit">Deviation found',
    ]);
});

/* Records every HTML string the case views write, with every label, date and
   status hostile, so each one has to arrive escaped. */
function recordingJournal() {
    const writes = [];
    const XSS = '"><img src=x onerror=alert(1)>';
    class Node {
        constructor(tag) {
            Object.assign(this, {tag, children: [], attrs: {}, style: {}, dataset: {}, tBodies: [], className: '', hidden: false});
            this.classList = {add() {}, remove() {}, toggle() {}};
        }
        set innerHTML(value) { writes.push(value); this.children = []; }
        appendChild(child) { this.children.push(child); return child; }
        replaceChildren() { this.children = []; }
        setAttribute(name, value) { this.attrs[name] = String(value); }
        addEventListener() {}
        querySelector() { return new Node('div'); }
        querySelectorAll() { return []; }
    }
    const ids = ['incident-summary', 'incident-filter-bar', 'journal-table', 'journal-tbody', 'incident-timeline-table',
        ...['header', 'entries', 'chart-card', 'signals', 'bnetz'].map(id => 'incident-timeline-' + id)];
    const nodes = new Map(ids.map(id => [id, new Node('div')]));
    // Unknown verdict labels stay missing so their fallback is visible.
    const T = new Proxy(require('./english-catalog')(), {get: (t, key) => (typeof key === 'string' && !(key.startsWith('bnetz_verdict_') && !(key in t)) ? XSS + key : t[key])});
    const context = vm.createContext({
        T,
        document: {
            createElement: tag => new Node(tag),
            createTextNode: value => ({textContent: String(value)}),
            getElementById: id => nodes.get(id) || null,
            querySelector: () => null,
            querySelectorAll: () => [],
            addEventListener() {},
        },
        URLSearchParams,
        formatDateDE: value => XSS + value,
        formatDocsightTime: value => String(value),
        docsightParseTime: value => new Date(value),
    });
    context.window = context;
    runJournalPage(context);
    return {context, writes, XSS};
}

test('case summary, filter bar, timeline and journal table escape labels, dates and ids and allowlist the status class', () => {
    const {context, writes, XSS} = recordingJournal();
    const inc = {id: XSS, name: 'Slow line', status: XSS, start_date: '2026-05-01', end_date: '2026-05-03',
        description: 'desc', entry_count: XSS};
    context._incidentsData = [inc];
    context.renderIncidentBar([inc]);
    context.renderIncidentSummary(XSS);
    context.renderIncidentTimeline({
        incident: inc,
        entries: [{id: XSS, date: '2026-05-02', title: 't', attachment_count: XSS}],
        timeline: [
            {source: 'modem', timestamp: '2026-05-02T00:00:00', health: XSS, ds_snr_min: XSS, ds_power_avg: XSS, ds_uncorrectable_errors: XSS},
            {source: 'speedtest', timestamp: '2026-05-02T01:00:00', download_mbps: 100, upload_mbps: 10, ping_ms: XSS},
        ],
        bnetz: [{date: '2026-05-02', verdict: 'ok'}, {date: '2026-05-03', verdict: 'constructor'}],
    });
    context._bulkMode = true;
    context.renderJournalTable([{id: XSS, date: '2026-05-02', title: 't', description: 'd', attachment_count: XSS}], '');

    assert.ok(writes.length >= 8);
    for (const html of writes) assert.doesNotMatch(html, /<img|"&gt;/i);
    assert.match(writes.join(''), /bnetz-verdict val-good">.*bnetz-verdict val-muted">constructor</);
    const statusClasses = writes.join('').match(/incident-(?:summary|pill)-status-[^"\s]*/g);
    assert.deepEqual([...new Set(statusClasses)].sort(), ['incident-pill-status-open', 'incident-summary-status-open']);
    assert.match(writes.join(''), /class="st-health-badge health-unknown"/);
});

for (const outcome of ['success', 'http-error', 'network-error']) {
    test(`PDF download restores static SVG and text safely after ${outcome}`, async () => {
        const {context, document, nodes, created, htmlWrites} = journalHarness();
        // Exercise download completion independently of timeline construction.
        const button = document.createElement('button');
        button.className = 'incident-timeline-pdf-btn';
        button.textContent = 'Untrusted DOM content ' + hostile;
        nodes.get('incident-timeline-header').appendChild(button);
        if (outcome === 'success') context.T.incident_download_pdf = 'Translated ' + hostile;
        const clicks = [];
        button.addEventListener('click', () => clicks.push('clicked'));
        const queries = {lang: 'de', name: hostile, number: 'customer-42', address: 'Somewhere & here'};
        for (const [key, value] of Object.entries(queries)) nodes.set('report-' + key, {value});
        const requests = [];
        let finishFetch;
        context.fetch = url => {
            requests.push(url);
            return new Promise((resolve, reject) => {
                finishFetch = () => outcome === 'network-error'
                    ? reject(new Error('offline'))
                    : resolve({ok: outcome === 'success', blob: async () => 'pdf-blob'});
            });
        };
        const blobs = [], revoked = [], toasts = [];
        context.URL = {
            createObjectURL: blob => { blobs.push(blob); return 'blob:report'; },
            revokeObjectURL: url => revoked.push(url)
        };
        context.showToast = (...args) => toasts.push(args);
        const later = [];
        context.setTimeout = (fn, ms) => later.push([fn, ms]);
        const incidentId = 'incident-' + hostile;
        const incidentName = 'name-' + hostile;
        context.downloadIncidentPdf(incidentId, incidentName);
        assert.equal(button.disabled, true);
        assert.equal(button.textContent, '\u23F3');
        assert.deepEqual(requests, ['/docsight/api/incidents/' + incidentId + '/report?' + new URLSearchParams(queries)]);
        finishFetch();
        await new Promise(resolve => setImmediate(resolve));

        assert.equal(button.disabled, false);
        assert.equal(button.textContent, ' ' + context.T.incident_download_pdf);
        assert.equal(htmlWrites.length, 1);
        assert.equal(htmlWrites[0].node, button);
        assert.match(htmlWrites[0].value, /^<svg .*width="16" height="16"/);
        assert.match(htmlWrites[0].value, /<path .*<polyline .*<line .*<\/svg>$/);
        assert.ok(!htmlWrites[0].value.includes(hostile));
        button.click();
        assert.deepEqual(clicks, ['clicked'], 'Restoring content must preserve the listener');
        const anchors = created.filter(node => node.tagName === 'a');
        if (outcome === 'success') {
            assert.equal(anchors.length, 1);
            assert.equal(anchors[0].href, 'blob:report');
            assert.equal(anchors[0].clickCount, 1);
            assert.equal(anchors[0].download, 'DOCSight_Beschwerde_' + incidentName.replace(/[^a-zA-Z0-9]/g, '_') + '_' + new Date().toISOString().slice(0, 10) + '.pdf');
            assert.deepEqual(blobs, ['pdf-blob']);
            // The blob URL outlives the click so the browser can start the download.
            assert.deepEqual(revoked, []);
            assert.deepEqual(later.map(([, ms]) => ms), [1000]);
            later[0][0]();
            assert.deepEqual(revoked, ['blob:report']);
            assert.deepEqual(toasts, []);
        } else {
            assert.equal(anchors.length, 0);
            assert.deepEqual(revoked, []);
            assert.deepEqual(toasts, [['Network error', 'error']]);
        }
        assert.equal(context.injected, undefined);
    });
}
