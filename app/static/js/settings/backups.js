'use strict';
DOCSightSettings.backups = function({showToast, showTestResult}) {
/* ── Backup ── */
function downloadBackup() {
    var btn = document.getElementById('backup-download-btn');
    var el = document.getElementById('backup-download-result');
    btn.disabled = true;
    showTestResult(el, 'loading', T.backup_creating || 'Creating backup...');
    fetch(docsightUrl('/api/backup'), { method: 'POST' })
    .then(function(r) {
        if (!r.ok) return r.json().then(function(j) { throw new Error(j.error || 'Backup failed'); });
        var cd = r.headers.get('Content-Disposition') || '';
        var match = cd.match(/filename="?([^"]+)"?/);
        var fname = match ? match[1] : 'docsight_backup.tar.gz';
        return r.blob().then(function(blob) { return { blob: blob, fname: fname }; });
    })
    .then(function(res) {
        var a = document.createElement('a');
        a.href = URL.createObjectURL(res.blob);
        a.download = res.fname;
        document.body.appendChild(a);
        a.click();
        document.body.removeChild(a);
        URL.revokeObjectURL(a.href);
        showTestResult(el, 'ok', T.backup_success || 'Backup downloaded');
        btn.disabled = false;
    })
    .catch(function(err) {
        showTestResult(el, 'fail', err.message || T.network_error);
        btn.disabled = false;
    });
}

function backupNow() {
    var el = document.getElementById('backup-now-result');
    showTestResult(el, 'loading', T.backup_creating || 'Creating backup...');
    fetch(docsightUrl('/api/backup/scheduled'), { method: 'POST' })
    .then(function(r) { return r.json(); })
    .then(function(res) {
        if (res.success) {
            showTestResult(el, 'ok', (T.backup_saved || 'Backup saved') + ': ' + res.filename);
            loadBackupList();
        } else {
            showTestResult(el, 'fail', res.error || T.save_failed);
        }
    })
    .catch(function() {
        showTestResult(el, 'fail', T.network_error);
    });
}

/* The automatic backup card names the newest backup file it can see. */
function showLastBackup(backups) {
    var line = document.getElementById('backup-last-run');
    var text = document.getElementById('backup-last-run-text');
    if (!line || !text) return;
    var newest = backups.reduce(function(latest, b) {
        return b.modified && (!latest || b.modified > latest.modified) ? b : latest;
    }, null);
    line.hidden = !newest;
    if (newest) text.textContent = T.settings_status_last_backup.replace('{time}', formatDocsightTime(newest.modified));
}

function loadBackupList() {
    var el = document.getElementById('backup-list');
    if (!el) return;
    fetch(docsightUrl('/api/backup/list'))
    .then(function(r) { return r.json(); })
    .then(function(res) {
        var backups = Array.isArray(res) ? res : (res && Array.isArray(res.backups) ? res.backups : []);
        showLastBackup(backups);
        el.textContent = '';
        if (backups.length === 0) {
            var emptySpan = document.createElement('span');
            emptySpan.className = 'backup-list-empty';
            emptySpan.textContent = T.backup_none || 'No backups found';
            el.appendChild(emptySpan);
            return;
        }
        var table = document.createElement('table');
        table.className = 'data-table data-table-compact backup-table';
        var tbody = document.createElement('tbody');
        backups.forEach(function(b) {
            var sizeMB = (b.size / 1048576).toFixed(1);
            var date = b.modified ? formatDocsightTime(b.modified) : '';
            var tr = document.createElement('tr');

            var td1 = document.createElement('td');
            var codeEl = document.createElement('code');
            codeEl.className = 'backup-file';
            codeEl.textContent = b.filename;
            td1.appendChild(codeEl);
            tr.appendChild(td1);

            var td2 = document.createElement('td');
            td2.className = 'backup-meta';
            td2.textContent = date;
            tr.appendChild(td2);

            var td3 = document.createElement('td');
            td3.className = 'backup-meta dt-num';
            td3.textContent = sizeMB + ' MB';
            tr.appendChild(td3);

            var td4 = document.createElement('td');
            td4.className = 'backup-actions';
            var delBtn = document.createElement('button');
            delBtn.type = 'button';
            delBtn.className = 'btn btn-secondary btn-sm';
            var deleteLabel = ((T.backup_delete || 'Delete backup') + ' ' + b.filename).trim();
            delBtn.setAttribute('data-filename', b.filename);
            delBtn.setAttribute('aria-label', deleteLabel);
            delBtn.setAttribute('title', deleteLabel);
            delBtn.addEventListener('click', function() { deleteBackup(this.getAttribute('data-filename')); });
            var icon = document.createElement('i');
            icon.setAttribute('data-lucide', 'trash-2');
            icon.setAttribute('aria-hidden', 'true');
            delBtn.appendChild(icon);
            td4.appendChild(delBtn);
            tr.appendChild(td4);

            tbody.appendChild(tr);
        });
        table.appendChild(tbody);
        el.appendChild(table);
        if (typeof lucide !== 'undefined') lucide.createIcons();
    })
    .catch(function() {
        el.textContent = '';
        var errSpan = document.createElement('span');
        errSpan.className = 'backup-list-error';
        errSpan.textContent = T.network_error;
        el.appendChild(errSpan);
    });
}

function deleteBackup(filename) {
    docsightConfirm({
        title: T.delete,
        message: T.backup_delete_confirm || 'Delete this backup?',
        confirmText: T.delete,
        cancelText: T.cancel,
        danger: true
    }).then(function(confirmed) {
        if (!confirmed) return null;
        return fetch(docsightUrl('/api/backup/' + encodeURIComponent(filename)), { method: 'DELETE' });
    })
    .then(function(r) { return r ? r.json() : null; })
    .then(function(res) {
        if (!res) return;
        if (res.success) {
            loadBackupList();
        } else {
            showToast(res.error || T.save_failed, false);
        }
    })
    .catch(function() { showToast(T.network_error, false); });
}

/* ── Directory Browser ── */
var _browsePath = '/backup';

function openBrowseModal(opener) {
    var modal = document.getElementById('browse-modal');
    _browsePath = document.getElementById('backup_path').value || '/backup';
    var selected = document.getElementById('browse-selected-path');
    var status = document.getElementById('browse-status');
    if (selected) selected.textContent = _browsePath;
    if (status) status.textContent = T.loading;
    DOCSightModal.open(modal, {opener: opener || document.activeElement, labelledBy: 'browse-modal-title'});
    browseTo(_browsePath);
}

function closeBrowseModal() {
    DOCSightModal.close('browse-modal');
}

function selectBrowsePath() {
    document.getElementById('backup_path').value = _browsePath;
    document.getElementById('backup_path').dispatchEvent(new Event('input', {bubbles: true}));
    closeBrowseModal();
}

function browseTo(path) {
    _browsePath = path;
    var bc = document.getElementById('browse-breadcrumb');
    var dirs = document.getElementById('browse-dirs');
    var selected = document.getElementById('browse-selected-path');
    var status = document.getElementById('browse-status');
    bc.textContent = path;
    if (selected) selected.textContent = path;
    _showBrowseNote(dirs, 'browse-note', '\u23F3 ' + T.loading);
    if (status) status.textContent = T.loading;
    fetch(docsightUrl('/api/browse?path=' + encodeURIComponent(path)))
    .then(function(r) { return r.json(); })
    .then(function(res) {
        dirs.textContent = '';
        if (res.error) {
            _showBrowseNote(dirs, 'browse-note is-error', res.error);
            if (status) status.textContent = res.error;
            return;
        }
        _browsePath = res.path;
        bc.textContent = res.path;
        if (selected) selected.textContent = res.path;

        if (res.parent) {
            var parentItem = _createBrowseItem('..', res.parent, 'corner-left-up', true);
            dirs.appendChild(parentItem);
        }
        if (res.directories.length === 0 && !res.parent) {
            _showBrowseNote(dirs, 'browse-note is-empty', T.backup_empty_dir || 'Empty directory');
        }
        res.directories.forEach(function(d) {
            var item = _createBrowseItem(d.name, d.path, 'folder', false);
            dirs.appendChild(item);
        });
        if (status) {
            status.textContent = res.directories.length
                ? res.directories.length + ' ' + T.directories
                : (T.backup_empty_dir || 'Empty directory');
        }
        if (typeof lucide !== 'undefined') lucide.createIcons();
    })
    .catch(function() {
        _showBrowseNote(dirs, 'browse-note is-error', T.network_error);
        if (status) status.textContent = T.network_error;
    });
}

/* Replaces the directory list with one loading, empty or error line. */
function _showBrowseNote(dirs, className, text) {
    dirs.textContent = '';
    var note = document.createElement('div');
    note.className = className;
    note.textContent = text;
    dirs.appendChild(note);
}

function _createBrowseItem(label, targetPath, iconName, isMuted) {
    var div = document.createElement('div');
    div.className = isMuted ? 'browse-item is-parent' : 'browse-item';
    div.setAttribute('role', 'button');
    div.setAttribute('tabindex', '0');
    div.setAttribute('aria-label', label);
    div.addEventListener('click', function() { browseTo(targetPath); });
    div.addEventListener('keydown', function(event) {
        if (event.key !== 'Enter' && event.key !== ' ') return;
        event.preventDefault();
        browseTo(targetPath);
    });

    var icon = document.createElement('i');
    icon.setAttribute('data-lucide', iconName);
    div.appendChild(icon);

    var span = document.createElement('span');
    span.textContent = label;
    div.appendChild(span);

    return div;
}

/* ── Restore ── */
function validateSettingsRestore() {
    var file = document.getElementById('settings-restore-file').files[0];
    var meta = document.getElementById('settings-restore-meta');
    var el = document.getElementById('settings-restore-result');
    meta.hidden = true;
    el.style.display = 'none';
    if (!file) return;
    showTestResult(el, 'loading', T.restore_validating);
    DOCSightRestore.validate(file).then(function(res) {
        if (!res.valid) throw new Error(res.error || T.invalid_backup);
        if (document.getElementById('settings-restore-file').files[0] !== file) return;  // another file was picked meanwhile
        el.style.display = 'none';
        DOCSightRestore.describe(document.getElementById('settings-restore-meta-info'), res.meta,
            {version: T.restore_version, date: T.restore_date, tables: T.restore_tables},
            function(timestamp) { return formatDocsightTime(timestamp, 'datetime'); });
        meta.hidden = false;
    }).catch(function(err) {
        if (document.getElementById('settings-restore-file').files[0] === file) showTestResult(el, 'fail', err.message || T.network_error);
    });
}

function restoreFromSettings() {
    var input = document.getElementById('settings-restore-file');
    var file = input.files[0];
    var btn = document.getElementById('settings-restore-btn');
    var el = document.getElementById('settings-restore-result');
    if (!file) return;
    docsightConfirm({
        title: T.restore_title, message: T.restore_replace_warning,
        confirmText: T.restore_confirm, cancelText: T.cancel, danger: true
    }).then(function(confirmed) {
        if (!confirmed) return;
        btn.disabled = input.disabled = true;
        showTestResult(el, 'loading', T.restore_restoring);
        return DOCSightRestore.restore(file).then(function(res) {
            if (!res.success) throw new Error(res.error || T.restore_failed);
            showTestResult(el, 'ok', T.restore_success);
            // The dashboard shows the restored data, or leads to the setup when the backup has no configuration.
            setTimeout(function() { window.location.href = docsightUrl('/'); }, 2000);
        });
    }).catch(function(err) {
        showTestResult(el, 'fail', err.message || T.network_error);
        btn.disabled = input.disabled = false;
    });
}

function deleteHistoryBefore(btn) {
    var input = document.getElementById('history-delete-date');
    var el = document.getElementById('history-delete-result');
    var day = input.value;
    if (!day) { input.focus(); return; }
    docsightConfirm({
        title: T.history_delete_label, message: T.history_delete_confirm.replace('{date}', day),
        confirmText: T.history_delete_button, cancelText: T.cancel, danger: true
    }).then(function(confirmed) {
        if (!confirmed) return;
        btn.disabled = input.disabled = true;
        showTestResult(el, 'loading', T.loading);
        return fetch(docsightUrl('/api/history/delete-before'), {
            method: 'POST', headers: {'Content-Type': 'application/json'}, body: JSON.stringify({date: day})
        }).then(function(r) { return r.json(); }).then(function(res) {
            if (!res.success) throw new Error(res.error);
            showTestResult(el, 'ok', T.history_delete_done.replace('{count}', res.deleted));
        });
    }).catch(function(err) {
        showTestResult(el, 'fail', err.message || T.network_error);
    }).finally(function() {
        btn.disabled = input.disabled = false;
    });
}

function init() {
    var checkbox = document.getElementById('backup_enabled');
    var settings = document.getElementById('backup-auto-settings');
    if (checkbox && settings) checkbox.addEventListener('change', function() {
        settings.classList.toggle('is-off', !checkbox.checked);
        settings.toggleAttribute('inert', !checkbox.checked);
    });
}
return {init, downloadBackup, backupNow, loadBackupList, openBrowseModal, closeBrowseModal, selectBrowsePath, validateSettingsRestore, restoreFromSettings, deleteHistoryBefore};
};
