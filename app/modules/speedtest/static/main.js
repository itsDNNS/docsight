/* ═══ DOCSight Speedtest Module ═══ */

var _speedtestRawData = [];
var _speedtestAllData = [];
var _speedtestVisible = 50;
var _speedtestSortCol = 'timestamp';
var _speedtestSortDir = 'desc';
var _signalCache = {};
var _enrichedCache = {};

window.initSpeedtestView = function() {
    if (!document.getElementById('view-speedtest')) return;
    docsightSelectSegment('speedtest-tabs', 'data-value', docsightReadViewState('speedtest').range);
    loadSpeedtestHistory();
};

/* A range tab was picked: keep it in the URL, then filter. */
function speedtestRangeSelected() {
    docsightWriteViewState('speedtest', {range: getPillValue('speedtest-tabs') || '7'});
    filterSpeedtestData();
}

function formatSpeedtestTimestamp(ts) {
    return formatDocsightTime(ts, 'datetime');
}

/* No results at all: start a test where that is possible (not in demo mode),
   otherwise point at the Speedtest Tracker settings. */
function _showSpeedtestEmpty(noData) {
    var canRun = !!document.getElementById('speedtest-run-btn');
    DOCSightEmptyState.show(noData, {
        icon: 'gauge',
        title: T.speedtest_empty_title,
        text: T.speedtest_empty_desc,
        action: canRun
            ? {label: T.run_speedtest, onClick: runSpeedtest}
            : {label: T.gaming_speedtest_action, href: docsightUrl('/settings#mod-docsight_speedtest')},
        glossary: 'speedtest'
    });
}

function loadSpeedtestHistory() {
    var tbody = document.getElementById('speedtest-tbody');
    var table = document.getElementById('speedtest-table');
    var noData = document.getElementById('speedtest-no-data');
    var loading = document.getElementById('speedtest-loading');
    var moreWrap = document.getElementById('speedtest-show-more');
    if (!tbody || !table || !noData) return;
    tbody.replaceChildren();
    table.hidden = true;
    DOCSightEmptyState.hide(noData);
    if (loading) loading.hidden = false;
    if (moreWrap) moreWrap.hidden = true;
    _speedtestRawData = [];
    _speedtestAllData = [];
    _signalCache = {};
    _enrichedCache = {};
    _speedtestVisible = 50;
    fetch(docsightUrl('/api/speedtest?count=2000'))
        .then(function(r) { return r.json(); })
        .then(function(data) {
            if (loading) loading.hidden = true;
            if (!data || data.length === 0) {
                _showSpeedtestEmpty(noData);
                return;
            }
            _speedtestRawData = data;
            filterSpeedtestData();
        })
        .catch(function() {
            if (loading) loading.hidden = true;
            DOCSightEmptyState.showError(noData, {retry: loadSpeedtestHistory});
        });
}

function filterSpeedtestData() {
    var days = getPillValue('speedtest-tabs') || '7';
    var table = document.getElementById('speedtest-table');
    var noData = document.getElementById('speedtest-no-data');
    _speedtestVisible = 50;
    if (days === 'all') {
        _speedtestAllData = _speedtestRawData.slice();
    } else {
        var cutoff = new Date(Date.now() - parseInt(days) * 86400000);
        _speedtestAllData = _speedtestRawData.filter(function(r) {
            return docsightParseTime(r.timestamp) >= cutoff;
        });
    }
    sortSpeedtestData();
    if (_speedtestAllData.length === 0) {
        if (table) table.hidden = true;
        // There are results, just none in the selected period.
        DOCSightEmptyState.show(noData, {
            icon: 'clock',
            title: T.speedtest_empty_period_title,
            text: T.speedtest_empty_period_text,
            action: {
                label: T.speedtest_empty_period_action,
                onClick: function() { document.querySelector('#speedtest-tabs [data-value="all"]').click(); }
            },
            glossary: 'speedtest'
        });
        var cc = document.getElementById('speedtest-chart-container');
        if (cc) cc.hidden = true;
    } else {
        if (table) table.hidden = false;
        if (noData) DOCSightEmptyState.hide(noData);
        renderSpeedtestRows();
        renderSpeedtestChart();
    }
}

function sortSpeedtestData() {
    var col = _speedtestSortCol;
    var dir = _speedtestSortDir === 'asc' ? 1 : -1;
    _speedtestAllData.sort(function(a, b) {
        var va = a[col], vb = b[col];
        if (col === 'timestamp') {
            va = new Date(va || 0).getTime();
            vb = new Date(vb || 0).getTime();
        } else if (col === 'server_name') {
            return String(va || '').localeCompare(String(vb || '')) * dir;
        } else {
            va = _speedtestNum(va);
            vb = _speedtestNum(vb);
            va = va == null ? -Infinity : va;
            vb = vb == null ? -Infinity : vb;
        }
        if (va < vb) return -1 * dir;
        if (va > vb) return 1 * dir;
        return 0;
    });
}

function handleSpeedtestSort(col) {
    if (_speedtestSortCol === col) {
        _speedtestSortDir = _speedtestSortDir === 'asc' ? 'desc' : 'asc';
    } else {
        _speedtestSortCol = col;
        _speedtestSortDir = col === 'timestamp' ? 'desc' : 'asc';
    }
    var ths = document.querySelectorAll('#speedtest-table thead th');
    ths.forEach(function(th) {
        var active = th.getAttribute('data-col') === col;
        if (active) th.setAttribute('aria-sort', _speedtestSortDir === 'asc' ? 'ascending' : 'descending');
        else th.removeAttribute('aria-sort');
        var indicator = th.querySelector('.sort-indicator');
        if (indicator) indicator.textContent = active ? (_speedtestSortDir === 'asc' ? '▲' : '▼') : '';
    });
    sortSpeedtestData();
    _speedtestVisible = 50;
    renderSpeedtestRows();
    renderSpeedtestChart();
}

function computeMedian(arr) {
    if (arr.length === 0) return 0;
    var sorted = arr.slice().sort(function(a, b) { return a - b; });
    var mid = Math.floor(sorted.length / 2);
    return sorted.length % 2 ? sorted[mid] : (sorted[mid - 1] + sorted[mid]) / 2;
}

/* Booked speed in Mbps from the chart container; 0 when neither config nor modem knows it. */
function _speedtestBooked(direction) {
    var container = document.getElementById('speedtest-chart-container');
    var value = container ? Number(container.getAttribute('data-booked-' + direction)) : 0;
    return Number.isFinite(value) && value > 0 ? value : 0;
}

function _speedtestNum(value) {
    if (value == null || value === '') return null;
    var n = Number(value);
    return Number.isFinite(n) ? n : null;
}

/* Results below 80 % of the booked speed are flagged; without one, 80 % of the median. */
function _speedtestLimit(direction, values) {
    var booked = _speedtestBooked(direction);
    return (booked || computeMedian(values.filter(function(v) { return v != null; }))) * 0.8;
}

/* One table cell; data-label names the value in the stacked mobile layout. */
function _speedtestCell(columnClass, label, html, extraClass, title) {
    return '<td class="' + columnClass + (extraClass ? ' ' + extraClass : '') + '" data-label="' + escapeHtml(label) + '"'
        + (title ? ' title="' + escapeHtml(title) + '"' : '') + '>' + html + '</td>';
}

function _speedtestSpeedHtml(value, human, limit) {
    if (value == null) return '&#8212;';
    var cls = (limit > 0 && value < limit) ? ' class="val-bad"' : '';
    return '<strong' + cls + '>' + escapeHtml(human || (value + ' Mbps')) + '</strong>';
}

function renderSpeedtestRows() {
    var tbody = document.getElementById('speedtest-tbody');
    var moreWrap = document.getElementById('speedtest-show-more');
    var moreBtn = document.getElementById('speedtest-more-btn');
    if (!tbody) return;
    tbody.replaceChildren();
    var dlLimit = _speedtestLimit('download', _speedtestAllData.map(function(d) { return _speedtestNum(d.download_mbps); }));
    var ulLimit = _speedtestLimit('upload', _speedtestAllData.map(function(d) { return _speedtestNum(d.upload_mbps); }));
    var show = Math.min(_speedtestVisible, _speedtestAllData.length);
    for (var i = 0; i < show; i++) {
        var r = _speedtestAllData[i];
        var dlVal = _speedtestNum(r.download_mbps);
        var ulVal = _speedtestNum(r.upload_mbps);
        var pingVal = _speedtestNum(r.ping_ms);
        var jitterVal = _speedtestNum(r.jitter_ms);
        var pingClass = pingVal != null && pingVal > 50 ? 'val-warn' : '';
        var jitterClass = jitterVal != null && jitterVal > 20 ? 'val-warn' : '';
        var tr = document.createElement('tr');
        if (r.smart_capture) tr.className = 'st-row-sc';
        var serverCell = r.server_name
            ? _speedtestCell('st-col-server', T.server, escapeHtml(r.server_name), '', '#' + String(r.server_id || ''))
            : _speedtestCell('st-col-server', T.server, r.server_id ? '#' + escapeHtml(String(r.server_id)) : '');
        var expandLabel = escapeHtml(T.speedtest_show_signal);
        var scBadge = r.smart_capture
            ? '<td class="st-sc-col"><span class="sc-badge">' + escapeHtml(T.sc_badge_label) + '</span></td>'
            : '<td class="st-sc-col"></td>';
        tr.innerHTML = docsightHTML('<td class="st-expand-col dt-lead"><button class="st-expand-btn" data-id="' + r.id + '" data-action="toggleSpeedtestSignal" data-action-pass="element"'
            + ' aria-label="' + expandLabel + '" title="' + expandLabel + '" aria-expanded="false" aria-controls="st-signal-' + r.id + '">'
            + '<i data-lucide="chevron-right" aria-hidden="true"></i></button></td>'
            + _speedtestCell('st-col-time dt-primary', T.timestamp, escapeHtml(formatSpeedtestTimestamp(r.timestamp)))
            + serverCell
            + _speedtestCell('st-col-dl dt-primary dt-num', T.download, _speedtestSpeedHtml(dlVal, r.download_human, dlLimit))
            + _speedtestCell('st-col-ul dt-num', T.upload, _speedtestSpeedHtml(ulVal, r.upload_human, ulLimit))
            + _speedtestCell('st-col-ping dt-num', T.ping, r.ping_ms == null ? '&#8212;' : escapeHtml(String(r.ping_ms)) + ' ms', pingClass)
            + _speedtestCell('st-col-jitter dt-num', T.jitter, r.jitter_ms == null ? '&#8212;' : escapeHtml(String(r.jitter_ms)) + ' ms', jitterClass)
            + _speedtestCell('st-col-loss dt-num', T.packet_loss, r.packet_loss_pct == null ? '&#8212;' : r.packet_loss_pct > 0 ? '<span class="val-warn">' + r.packet_loss_pct + '%</span>' : '0%')
            + scBadge);
        tbody.appendChild(tr);
    }
    if (moreWrap && moreBtn) {
        if (_speedtestAllData.length > _speedtestVisible) {
            moreWrap.hidden = false;
            moreBtn.textContent = T.show_more + ' (' + (_speedtestAllData.length - _speedtestVisible) + ')';
        } else {
            moreWrap.hidden = true;
        }
    }
    if (typeof lucide !== 'undefined') lucide.createIcons({nodes: [tbody]});
}

var _SPEEDTEST_HEALTH_BADGE = {good: 'badge-good', tolerated: 'badge-tolerated', marginal: 'badge-warn', warning: 'badge-warn', critical: 'badge-crit'};
var _SPEEDTEST_NBSP = ' ';

function _stEl(tag, className, text) {
    var node = document.createElement(tag);
    if (className) node.className = className;
    if (text != null) node.textContent = text;
    return node;
}

/* One label and value in the folded details. */
function _speedtestDetailItem(label, value) {
    var div = _stEl('div', 'st-sig-item');
    div.appendChild(_stEl('span', 'st-sig-label', label));
    div.appendChild(_stEl('span', 'st-sig-value', value));
    return div;
}

function _speedtestKpi(label, value, detail, tone) {
    var item = _stEl('div', 'snapshot-kpi' + (tone ? ' is-' + tone : ''));
    item.appendChild(_stEl('span', 'snapshot-kpi-label', label));
    item.appendChild(_stEl('strong', 'snapshot-kpi-value', value));
    if (detail) item.appendChild(_stEl('span', 'snapshot-kpi-detail', detail));
    return item;
}

function _ms(value) { return value + _SPEEDTEST_NBSP + 'ms'; }

/* Download and upload side by side, without breaking inside one. */
function _speedtestPair(dl, ul) {
    return [dl == null ? null : '↓' + _SPEEDTEST_NBSP + dl, ul == null ? null : '↑' + _SPEEDTEST_NBSP + ul]
        .filter(Boolean).join(' · ') || null;
}

/* The worst finding of the analyzer for a value: critical is bad, tolerated stays neutral, the rest warns. */
function _speedtestTone(issues, prefix) {
    var hits = issues.filter(function(issue) { return issue.indexOf(prefix) === 0; });
    if (hits.some(function(issue) { return /critical/.test(issue); })) return 'bad';
    return hits.some(function(issue) { return !/tolerated/.test(issue); }) ? 'warn' : '';
}

/* How much the latency rises under load over the idle ping; Waveform grades above 60 ms C and above 200 ms D. */
function _speedtestLoadLatency(data) {
    if (data.ping_ms == null || (data.dl_latency_iqm == null && data.ul_latency_iqm == null)) return null;
    var rise = function(iqm) { return iqm == null ? null : Math.max(0, Math.round(iqm - data.ping_ms)); };
    var dl = rise(data.dl_latency_iqm), ul = rise(data.ul_latency_iqm);
    var worst = Math.max(dl || 0, ul || 0);
    return {
        value: _speedtestPair(dl == null ? null : '+' + _ms(dl), ul == null ? null : '+' + _ms(ul)),
        detail: T.speedtest_detail_idle_ping + ' ' + _ms(data.ping_ms),
        tone: worst > 200 ? 'bad' : worst > 60 ? 'warn' : '',
    };
}

function _speedtestBytes(bytes) {
    if (bytes == null) return null;
    var size = bytes >= 1073741824 ? (bytes / 1073741824).toFixed(2) + ' GB' : bytes >= 1048576 ? (bytes / 1048576).toFixed(1) + ' MB' : (bytes / 1024).toFixed(0) + ' KB';
    return size.replace(' ', _SPEEDTEST_NBSP);
}

/* The line at the time of the test as one sentence: verdict, reasons by severity, key values. */
function _speedtestLine(signal) {
    var line = _stEl('div', 'st-detail-line');
    var label = _stEl('span', 'st-sig-label', T.speedtest_detail_line);
    line.appendChild(label);
    if (!signal.found) {
        line.appendChild(_stEl('span', 'st-detail-why', signal.message || T.signal_no_snapshot));
        return line;
    }
    if (signal.snapshot_timestamp) label.title = T.signal_snapshot_time + ' ' + formatDocsightTime(signal.snapshot_timestamp, 'datetime');
    var health = signal.health === 'warning' ? 'marginal' : signal.health;
    var healthLabels = {good: T.health_good, tolerated: T.health_tolerated, marginal: T.health_marginal, critical: T.health_critical};
    line.appendChild(_stEl('span', 'badge ' + (_SPEEDTEST_HEALTH_BADGE[health] || ''), healthLabels[health] || health));
    var rank = function(issue) { return /critical/.test(issue) ? 0 : /tolerated/.test(issue) ? 2 : 1; };
    var issues = (signal.health_issues || []).slice().sort(function(a, b) { return rank(a) - rank(b); });
    var why = issues.map(function(issue) { return T['issue_' + issue]; }).filter(Boolean).join(' · ');
    if (why) line.appendChild(_stEl('span', 'st-detail-why', why));
    var lang = document.documentElement.lang || undefined;
    var values = [
        ['ds_power', signal.ds_power_avg == null ? null : 'DS ' + signal.ds_power_avg + _SPEEDTEST_NBSP + 'dBmV'],
        ['snr', signal.ds_snr_avg == null ? null : 'SNR ' + signal.ds_snr_avg + _SPEEDTEST_NBSP + 'dB'],
        ['us_power', signal.us_power_avg == null ? null : 'US ' + signal.us_power_avg + _SPEEDTEST_NBSP + 'dBmV'],
        // A counter since the modem started: only the analyzer's finding colours it, never its size.
        ['uncorr_errors', signal.ds_uncorrectable_errors == null ? null : Number(signal.ds_uncorrectable_errors).toLocaleString(lang) + _SPEEDTEST_NBSP + T.signal_uncorr],
    ];
    var figures = _stEl('span', 'st-detail-figures');
    values.forEach(function(entry) {
        if (entry[1] == null) return;
        var tone = _speedtestTone(issues, entry[0]);
        figures.appendChild(_stEl('span', tone ? 'val-' + tone : '', entry[1]));
    });
    if (figures.children.length) line.appendChild(figures);
    return line;
}

/* What the test measured beyond the table row first, the line at that time next, everything else folded away. */
function _renderSpeedtestDetail(signal, data, card) {
    card.textContent = '';
    var kpis = _stEl('div', 'snapshot-kpis st-detail-kpis');
    var load = _speedtestLoadLatency(data);
    if (load) kpis.appendChild(_speedtestKpi(T.speedtest_detail_load_latency, load.value, load.detail, load.tone));
    if (data.ping_low != null && data.ping_high != null) {
        var jitter = _speedtestPair(data.dl_latency_jitter, data.ul_latency_jitter);
        kpis.appendChild(_speedtestKpi(T.speedtest_detail_ping_range, _ms(data.ping_low + '–' + data.ping_high),
            jitter ? T.speedtest_detail_load_jitter + ' ' + jitter + _SPEEDTEST_NBSP + 'ms' : ''));
    }
    var server = [data.server_location, data.server_country, data.server_host].filter(Boolean);
    if (server.length) kpis.appendChild(_speedtestKpi(T.speedtest_detail_server, server[0], server.slice(1).join(' \u00B7 ')));
    if (kpis.children.length) card.appendChild(kpis);
    card.appendChild(_speedtestLine(signal));

    // An amount of data, not a speed: bytes the test moved and how long it took.
    var amount = function(bytes, ms) { return bytes == null ? null : _speedtestBytes(bytes) + (ms != null ? ' / ' + (ms / 1000).toFixed(1) + _SPEEDTEST_NBSP + 's' : ''); };
    var modulations = (signal.us_channels || []).map(function(ch, c) {
        return 'Ch' + (ch.channel_id != null ? ch.channel_id : c) + ' ' + (ch.modulation || '?');
    }).join(', ');
    var rows = [
        [T.speedtest_detail_isp, data.isp],
        [T.speedtest_detail_external_ip, data.external_ip],
        [T.speedtest_detail_server_ip, data.server_ip],
        [T.speedtest_detail_dl_latency, data.dl_latency_iqm == null ? null : data.dl_latency_iqm + ' / ' + (data.dl_latency_jitter != null ? data.dl_latency_jitter : '---') + ' ms'],
        [T.speedtest_detail_ul_latency, data.ul_latency_iqm == null ? null : data.ul_latency_iqm + ' / ' + (data.ul_latency_jitter != null ? data.ul_latency_jitter : '---') + ' ms'],
        [T.speedtest_detail_data, _speedtestPair(amount(data.dl_bytes, data.dl_elapsed_ms), amount(data.ul_bytes, data.ul_elapsed_ms))],
        [T.signal_ds_channels + ' / ' + T.signal_us_channels, signal.found ? (signal.ds_total || 0) + ' / ' + (signal.us_total || 0) : null],
        [T.signal_us_modulation, modulations || null],
    ].filter(function(row) { return row[1] != null; });
    var foot = _stEl('div', 'st-detail-foot');
    if (rows.length) {
        var more = _stEl('details', 'st-detail-more');
        more.appendChild(_stEl('summary', '', [T.speedtest_detail_more].concat([data.isp].filter(Boolean)).join(' · ')));
        var grid = _stEl('div', 'st-detail-grid');
        rows.forEach(function(row) { grid.appendChild(_speedtestDetailItem(row[0], row[1])); });
        more.appendChild(grid);
        foot.appendChild(more);
    }
    if (data.is_vpn) foot.appendChild(_stEl('span', 'badge badge-tolerated', T.speedtest_detail_vpn));
    if (data.result_url && data.result_url.indexOf('https://') === 0) {  // only https links
        var link = _stEl('a', 'st-ookla-link', '↗ ' + T.speedtest_detail_view_ookla);
        link.href = data.result_url; link.target = '_blank'; link.rel = 'noopener';
        foot.appendChild(link);
    }
    if (foot.children.length) card.appendChild(foot);
}

function _speedtestCached(cache, id, url) {
    if (cache[id]) return Promise.resolve(cache[id]);
    return fetch(docsightUrl(url)).then(function(r) {
        if (!r.ok) throw new Error(r.status);  // an error is not kept, the next opening asks again
        return r.json();
    }).then(function(data) { cache[id] = data; return data; });
}

function toggleSpeedtestSignal(btn) {
    var id = btn.getAttribute('data-id');
    var parentRow = btn.closest('tr');
    var detailRow = parentRow.nextElementSibling;
    // If detail row exists and belongs to this entry, toggle it
    if (detailRow && detailRow.classList.contains('st-signal-row')) {
        detailRow.remove();
        btn.classList.remove('open');
        btn.setAttribute('aria-expanded', 'false');
        return;
    }
    btn.classList.add('open');
    btn.setAttribute('aria-expanded', 'true');
    var newRow = _stEl('tr', 'st-signal-row dt-detail');
    newRow.id = 'st-signal-' + id;
    var td = _stEl('td');
    td.colSpan = parentRow.children.length;
    var card = _stEl('div', 'st-detail-card');
    card.appendChild(_stEl('span', 'st-detail-why', '...'));
    td.appendChild(card);
    newRow.appendChild(td);
    parentRow.after(newRow);
    Promise.all([
        _speedtestCached(_signalCache, id, '/api/speedtest/' + id + '/signal?lang=' + encodeURIComponent(document.documentElement.lang))
            .catch(function() { return {found: false, message: T.signal_error_loading}; }),
        _speedtestCached(_enrichedCache, id, '/api/speedtest/' + id).catch(function() { return {}; }),
    ]).then(function(parts) { _renderSpeedtestDetail(parts[0], parts[1], card); });
}

/* Background tint between neighbouring results: green when both reach the limit, red otherwise. */
function _speedtestTintPlugin(limit) {
    return {hooks: {drawAxes: [function(u) {
        var xs = u.data[0], dls = u.data[1];
        var ctx = u.ctx;
        ctx.save();
        for (var i = 0; i < xs.length - 1; i++) {
            if (dls[i] == null || dls[i + 1] == null) continue;
            var x1 = u.valToPos(xs[i], 'x', true), x2 = u.valToPos(xs[i + 1], 'x', true);
            ctx.fillStyle = dls[i] >= limit && dls[i + 1] >= limit ? 'rgba(34,197,94,0.06)' : 'rgba(239,68,68,0.06)';
            ctx.fillRect(x1, u.bbox.top, x2 - x1, u.bbox.height);
        }
        ctx.restore();
    }]}};
}

function renderSpeedtestChart() {
    var container = document.getElementById('speedtest-chart-container');
    if (!container || !document.getElementById('speedtest-chart')) return;
    // Sort data chronologically for chart (oldest first)
    var data = _speedtestAllData.slice().sort(function(a, b) {
        return docsightParseTime(a.timestamp) - docsightParseTime(b.timestamp);
    });
    if (data.length < 2) { container.hidden = true; return; }
    container.hidden = false;
    // Axis labels follow the range like Signal Trends; the tooltip names the full time.
    var range = getPillValue('speedtest-tabs') || '7';
    var hours = range === 'all' ? 'all' : Number(range) * 24;
    var labels = [], titles = [], times = [], dls = [], uls = [], pings = [];
    for (var i = 0; i < data.length; i++) {
        var t = docsightParseTime(data[i].timestamp);
        labels.push(docsightFormatXAxisLabel(t, hours));
        titles.push(formatSpeedtestTimestamp(data[i].timestamp));
        times.push(t.getTime() / 1000);
        dls.push(_speedtestNum(data[i].download_mbps));
        uls.push(_speedtestNum(data[i].upload_mbps));
        pings.push(_speedtestNum(data[i].ping_ms));
    }
    var limit = _speedtestLimit('download', dls);
    // The reference line marks the booked speed, or the 80 % median limit when none is known.
    var reference = _speedtestBooked('download') || limit;
    var maxSpeed = Math.max.apply(null, dls.concat(uls, [reference])) * 1.1 || 1;
    var maxPing = Math.max.apply(null, pings) * 1.1 || 1;
    var muted = getComputedStyle(document.documentElement).getPropertyValue('--muted').trim() || '#888';
    var pingLabel = T.speedtest_ping;
    renderChart('speedtest-chart', labels, [
        {label: T.speedtest_dl, data: dls, color: '#a855f7', fill: 'rgba(168,85,247,0.12)'},
        {label: T.speedtest_ul, data: uls, color: '#22c55e', fill: 'rgba(34,197,94,0.10)'},
        {label: pingLabel, data: pings, color: '#f59e0b', scale: 'ping'}
    ], null, [{yMin: 0, yMax: maxSpeed}, {value: reference, fill: false, lineColor: muted}], {
        times: times,
        tooltipTitles: titles,
        legend: false,
        heightRatio: 0.3,
        minHeight: 200,
        maxHeight: 280,
        scales: {ping: {range: function() { return [0, maxPing]; }}},
        axes: [{scale: 'ping', side: 1, stroke: muted, grid: {show: false}, ticks: {show: false},
            font: '12px system-ui', size: 40, gap: 4}],
        tooltipLabelCallback: function(ctx) {
            var ping = ctx.dataset.label === pingLabel;
            return ctx.dataset.label + ': ' + ctx.parsed.y.toFixed(ping ? 1 : 2) + (ping ? ' ms' : ' Mbps');
        },
        plugins: [_speedtestTintPlugin(limit)]
    });
}

function showMoreSpeedtest() {
    _speedtestVisible += 50;
    renderSpeedtestRows();
}

var _runElapsedTimer = null;

function _setRunBtnState(btn, loading) {
    if (_runElapsedTimer) { clearInterval(_runElapsedTimer); _runElapsedTimer = null; }
    if (loading) {
        btn.disabled = true;
        btn.textContent = '';
        var icon = document.createElement('i');
        icon.setAttribute('data-lucide', 'loader-2');
        icon.className = 'spin';
        btn.appendChild(icon);
        var textNode = document.createTextNode(' ' + T.speedtest_running + ' 0s');
        btn.appendChild(textNode);
        var startTime = Date.now();
        _runElapsedTimer = setInterval(function() {
            var elapsed = Math.round((Date.now() - startTime) / 1000);
            textNode.textContent = ' ' + T.speedtest_running + ' ' + elapsed + 's';
        }, 1000);
    } else {
        btn.disabled = false;
        btn.textContent = '';
        var playIcon = document.createElement('i');
        playIcon.setAttribute('data-lucide', 'play');
        btn.appendChild(playIcon);
        btn.appendChild(document.createTextNode(' ' + T.run_speedtest));
    }
    if (window.lucide) lucide.createIcons({nodes: [btn]});
}

async function runSpeedtest() {
    var btn = document.getElementById('speedtest-run-btn');
    if (!btn || btn.disabled) return;
    // One deadline for the whole run, counted from the click. Only the first outcome counts, and after
    // every wait the run stops once it has ended, so a late reply cannot start a test or a message.
    var done = false;
    var deadline = setTimeout(function() {
        finish(T.speedtest_timeout, 'warning');
    }, 150000);
    function finish(message, type) {
        if (done) return;
        done = true;
        clearTimeout(deadline);
        showToast(message, type);  // first, so a failing button refresh cannot hide it
        _setRunBtnState(btn, false);
    }
    try {
        _setRunBtnState(btn, true);
        // Fetch the current latest ID from the server (not stale cache)
        var reply = await fetch(docsightUrl('/api/speedtest?count=1'));
        var latest = await reply.json();
        if (done) return;
        if (!reply.ok) throw new Error('Speedtest results unavailable');
        var lastId = latest.length > 0 ? latest[0].id : 0;
        reply = await fetch(docsightUrl('/api/speedtest/run'), {method: 'POST'});
        var res = await reply.json().catch(function() { return {error: 'Unexpected response'}; });
        if (done) return;
        if (!reply.ok) return finish(res.error || 'Failed', 'error');
        // The queued test; older Speedtest Tracker versions do not name it, then a newer first row counts
        var queuedId = res.result_id;
        // Poll for the new result: wait 30s, then 5s after each answer, until the deadline
        for (var wait = 30000; ; wait = 5000) {
            await new Promise(function(resolve) { setTimeout(resolve, wait); });
            if (done) return;
            var r = await fetch(docsightUrl('/api/speedtest?count=10'))
                .then(function(resp) { return resp.json(); })
                .then(function(data) {
                    return (queuedId ? data : data.slice(0, 1)).find(function(row) {
                        return queuedId ? row.id === queuedId : row.id > lastId;
                    });
                })
                .catch(function() {});  // a failed poll only skips this attempt
            if (done) return;
            if (r) break;
        }
        if (_speedtestNum(r.download_mbps) == null || _speedtestNum(r.upload_mbps) == null) {
            finish(T.settings_status_failed, 'error');
        } else {
            finish(T.speedtest_complete + ': ' + r.download_mbps + ' / ' + r.upload_mbps + ' Mbps'
                + (_speedtestNum(r.ping_ms) == null ? '' : ', ' + r.ping_ms + ' ms'), 'success');
        }
        loadSpeedtestHistory();
    } catch (e) {
        finish(T.network_error, 'error');
    }
}

(function() {
    var ths = document.querySelectorAll('#speedtest-table thead th[data-col]');
    ths.forEach(function(th) {
        th.addEventListener('click', function() {
            handleSpeedtestSort(th.getAttribute('data-col'));
        });
    });
})();
