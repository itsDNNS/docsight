'use strict';
DOCSightSettings.smart_capture = function({showToast}) {
/* ── Smart Capture History ── */
// Note: uses innerHTML with escapeHtml() for all dynamic content, consistent with
// the existing pattern used throughout events.js, speedtest.js, and correlation.js.
function loadSmartCaptureHistory() {
    var loading = document.getElementById('sc-history-loading');
    var empty = document.getElementById('sc-history-empty');
    var tableWrap = document.getElementById('sc-history-table-wrap');
    var tbody = document.getElementById('sc-history-tbody');
    if (!tbody) return;

    if (loading) loading.hidden = false;
    if (empty) empty.hidden = true;
    if (tableWrap) tableWrap.hidden = true;

    fetch(docsightUrl('/api/smart-capture/executions?limit=50'))
        .then(function(r) { return r.json(); })
        .then(function(data) {
            if (loading) loading.hidden = true;
            var execs = data.executions || [];
            while (tbody.firstChild) tbody.removeChild(tbody.firstChild);
            if (execs.length === 0) {
                if (empty) empty.hidden = false;
                return;
            }
            if (tableWrap) tableWrap.hidden = false;
            var statusLabels = {
                completed: T.sc_status_completed,
                fired: T.sc_status_fired,
                pending: T.sc_status_pending,
                suppressed: T.sc_status_suppressed,
                expired: T.sc_status_expired
            };
            execs.forEach(function(ex) {
                var tr = document.createElement('tr');
                var ts = ex.created_at ? escapeHtml(formatDocsightTime(ex.created_at, 'datetime', true)) : '';
                var trigger = escapeHtml(ex.trigger_type || '');
                var knownStatus = Object.prototype.hasOwnProperty.call(statusLabels, ex.status);
                var statusClass = knownStatus ? ex.status : 'pending';
                var label = (knownStatus && statusLabels[ex.status]) || String(ex.status || '');
                var detail = '';
                if (ex.suppression_reason) {
                    detail = escapeHtml(ex.suppression_reason);
                } else if (ex.linked_result_id) {
                    detail = 'Result #' + escapeHtml(String(ex.linked_result_id));
                } else if (ex.last_error) {
                    detail = escapeHtml(ex.last_error);
                }
                // Dynamic content sanitized via escapeHtml before insertion
                tr.innerHTML = docsightHTML('<td class="sc-history-time dt-primary">' + ts + '</td>'
                    + '<td>' + trigger + '</td>'
                    + '<td class="dt-primary"><span class="sc-status-' + statusClass + '">' + escapeHtml(label) + '</span></td>'
                    + '<td class="sc-history-detail">' + detail + '</td>');
                tbody.appendChild(tr);
            });
            labelDataTable(document.getElementById('sc-history-table'));
            if (typeof lucide !== 'undefined') lucide.createIcons({nodes: [tbody]});
        })
        .catch(function() {
            if (loading) loading.hidden = true;
            if (empty) empty.hidden = false;
            showToast(T.sc_history_error, false);
        });
}

/* ── Smart Capture Guardrails Summary ── */
function formatDuration(seconds) {
    if (seconds >= 3600) return Math.round(seconds / 3600) + 'h';
    if (seconds >= 60) return Math.round(seconds / 60) + ' min';
    return seconds + 's';
}

function updateGuardrailsSummary() {
    var el = document.getElementById('sc-guardrails-summary');
    var cooldownEl = document.getElementById('sc_global_cooldown');
    var maxEl = document.getElementById('sc_max_actions_per_hour');
    var speedtestIntervalEl = document.getElementById('sc_speedtest_min_interval');
    var speedtestDailyEl = document.getElementById('sc_speedtest_max_actions_per_day');
    if (!el || !cooldownEl || !maxEl) return;
    var cooldown = parseInt(cooldownEl.value) || 0;
    var maxPerHour = parseInt(maxEl.value) || 1;
    var speedtestInterval = speedtestIntervalEl ? (parseInt(speedtestIntervalEl.value) || 0) : 0;
    var speedtestDaily = speedtestDailyEl ? (parseInt(speedtestDailyEl.value) || 0) : 0;
    el.textContent = T.sc_guardrails_summary
        .replace('%max%', maxPerHour)
        .replace('%cooldown%', formatDuration(cooldown))
        .replace('%speedtestMax%', speedtestDaily)
        .replace('%speedtestInterval%', formatDuration(speedtestInterval));
}

function init() {
    updateGuardrailsSummary();
    ['sc_global_cooldown', 'sc_max_actions_per_hour', 'sc_speedtest_min_interval', 'sc_speedtest_max_actions_per_day'].forEach(function(id) {
        var el = document.getElementById(id);
        if (el) el.addEventListener('input', updateGuardrailsSummary);
    });
}
return {init, loadSmartCaptureHistory};
};
