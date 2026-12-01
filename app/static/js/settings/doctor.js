'use strict';
DOCSightSettings.doctor = function({showTestResult}) {
/* ── Diagnostics report: run the doctor here and show what needs attention ── */
var LABELS = {pass: 'doctor_status_pass', warn: 'doctor_status_warn', fail: 'doctor_status_fail', skipped: 'doctor_status_skipped'};
var BADGES = {warn: 'badge-warn', fail: 'badge-crit'};

function _row(check) {
    var li = document.createElement('li');
    var badge = document.createElement('span');
    badge.className = 'badge ' + BADGES[check.status];
    badge.textContent = T[LABELS[check.status]];
    var text = document.createElement('span');
    text.textContent = check.id + ': ' + check.message;
    li.append(badge, ' ', text);
    // The affected modules, missing fields or error are only in the details.
    var details = Object.keys(check.details || {}).map(function(key) {
        var value = check.details[key];
        return key + ': ' + (typeof value === 'object' ? JSON.stringify(value) : value);
    });
    if (details.length) {
        var hint = document.createElement('div');
        hint.className = 'form-hint';
        hint.textContent = details.join(' · ');
        li.appendChild(hint);
    }
    return li;
}

function runDoctorCheck(btn) {
    var summary = document.getElementById('doctor-summary');
    var list = document.getElementById('doctor-results');
    btn.disabled = true;
    list.replaceChildren();
    showTestResult(summary, 'loading', T.loading);
    fetch(docsightUrl('/api/doctor')).then(function(r) {
        if (!r.ok) throw new Error(r.status);
        return r.json();
    }).then(function(report) {
        // Errors before warnings; the report lists them in check order.
        var problems = ['fail', 'warn'].flatMap(function(status) {
            return report.checks.filter(function(check) { return check.status === status; });
        });
        var counts = Object.keys(LABELS).map(function(status) { return T[LABELS[status]] + ': ' + report.summary[status]; });
        showTestResult(summary, report.summary.fail ? 'fail' : problems.length ? 'warn' : 'ok',
            counts.join(' · ') + (problems.length ? '' : ' – ' + T.doctor_report_clean));
        problems.forEach(function(check) { list.appendChild(_row(check)); });
    }).catch(function() {
        showTestResult(summary, 'fail', T.network_error);
    }).finally(function() {
        btn.disabled = false;
    });
}

return {runDoctorCheck};
};
