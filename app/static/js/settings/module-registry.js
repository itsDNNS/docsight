'use strict';
DOCSightSettings.module_registry = function({showToast}) {
/* ── Community Module Registry ── */
var _registryFetching = false;

function refreshModuleRegistry() {
    var gallery = document.getElementById('module-registry-gallery');
    var empty = document.getElementById('module-registry-empty');
    var loading = document.getElementById('module-registry-loading');
    if (!gallery || _registryFetching) return;
    _registryFetching = true;

    if (loading) loading.hidden = false;
    if (empty) empty.hidden = true;
    gallery.hidden = true;

    DOCSightSettings.fetchRegistry('/api/modules/registry')
        .then(function(modules) {
            if (loading) loading.hidden = true;
            if (modules.length === 0) {
                gallery.hidden = true;
                if (empty) empty.hidden = false;
                return;
            }
            gallery.hidden = false;
            if (empty) empty.hidden = true;

            // Build cards — dynamic content assigned via textContent (inherently safe)
            _renderRegistryCards(gallery, modules);
            if (typeof lucide !== 'undefined') lucide.createIcons({nodes: [gallery]});
        })
        .catch(function() {
            if (loading) loading.hidden = true;
            if (empty) empty.hidden = true;
            gallery.textContent = '';
            var err = document.createElement('div');
            err.className = 'registry-empty';
            err.textContent = T.extensions_fetch_failed;
            gallery.appendChild(err);
            gallery.hidden = false;
            showToast(T.extensions_fetch_failed, false);
        })
        .finally(function() { _registryFetching = false; });
}

function _renderRegistryCards(gallery, modules) {
    while (gallery.firstChild) gallery.removeChild(gallery.firstChild);

    modules.forEach(function(mod) {
        var status = mod.status || 'not_installed';

        var card = document.createElement('div');
        card.className = 'module-registry-card';

        var info = document.createElement('div');
        info.className = 'registry-card-info';

        var nameRow = document.createElement('div');
        nameRow.className = 'registry-card-name';
        nameRow.textContent = mod.name || mod.id;
        if (mod.verified) {
            var vBadge = document.createElement('span');
            vBadge.className = 'module-badge badge-verified';
            vBadge.textContent = T.extensions_verified;
            nameRow.appendChild(vBadge);
        }

        var desc = document.createElement('div');
        desc.className = 'registry-card-desc';
        desc.textContent = mod.description || '';

        var meta = document.createElement('div');
        meta.className = 'registry-card-meta';
        var version = mod.update_available ? _v(mod.installed_version) + ' \u2192 ' + _v(mod.version) : _v(mod.version);
        meta.textContent = (mod.author || '') + ' \u00B7 ' + version + ' \u00B7 ';
        var statusSpan = document.createElement('span');
        if (status === 'not_installed') {
            statusSpan.textContent = T.extensions_not_installed;
        } else if (status === 'installed_disabled') {
            statusSpan.textContent = T.extensions_installed;
            statusSpan.className = 'registry-status-warn';
        } else {
            statusSpan.textContent = T.extensions_installed;
            statusSpan.className = 'registry-status-good';
        }
        meta.appendChild(statusSpan);

        info.appendChild(nameRow);
        info.appendChild(desc);
        info.appendChild(meta);

        var action = document.createElement('div');
        action.className = 'registry-card-action';

        var actions = status === 'not_installed' ? ['install'] : mod.update_available ? ['update', 'uninstall'] : ['uninstall'];
        actions.forEach(function(name) {
            var btn = document.createElement('button');
            btn.type = 'button';
            btn.className = 'btn btn-sm ' + _ACTIONS[name].idle;
            btn.textContent = T[_ACTIONS[name].text];
            btn.addEventListener('click', function(e) { _runModuleAction(e, mod, name); });
            action.appendChild(btn);
        });

        card.appendChild(info);
        card.appendChild(action);
        gallery.appendChild(card);
    });
}

var _ACTIONS = {
    install: {idle: 'btn-install', text: 'extensions_install', failed: 'extensions_install_failed', done: 'extensions_install_success'},
    update: {idle: 'btn-install', text: 'extensions_update', failed: 'extensions_update_failed', done: 'extensions_update_success'},
    uninstall: {idle: 'btn-uninstall', text: 'extensions_uninstall', failed: 'extensions_uninstall_failed', done: 'extensions_uninstall_success'},
};

function _v(version) {
    return 'v' + String(version || '').replace(/^v/, '');
}

function _runModuleAction(e, mod, action) {
    var btn = e.currentTarget;
    var idleClass = _ACTIONS[action].idle;
    var idleText = T[_ACTIONS[action].text];
    var failedText = T[_ACTIONS[action].failed];
    if (btn.dataset.confirmPending !== 'true') {
        btn.dataset.confirmPending = 'true';
        btn.className = 'btn btn-sm btn-confirm';
        btn.textContent = T.extensions_confirm;
        btn._resetTimer = setTimeout(function() {
            btn.dataset.confirmPending = 'false';
            btn.className = 'btn btn-sm ' + idleClass;
            btn.textContent = idleText;
        }, 3000);
        return;
    }
    clearTimeout(btn._resetTimer);
    btn.dataset.confirmPending = 'false';
    var buttons = Array.from(btn.parentNode.children);  // the card's other action waits too
    buttons.forEach(function(b) { b.disabled = true; });
    btn.textContent = '...';
    function fail(message) {
        showToast(message, false);
        buttons.forEach(function(b) { b.disabled = false; });
        btn.className = 'btn btn-sm ' + idleClass;
        btn.textContent = idleText;
    }

    var payload = {id: mod.id};
    if (action === 'install') payload.download_url = mod.download_url;
    fetch(docsightUrl('/api/modules/' + action), {
        method: 'POST',
        headers: {'Content-Type': 'application/json'},
        body: JSON.stringify(payload),
    })
    .then(function(r) {
        return r.json().then(function(data) {
            if (action !== 'uninstall' && r.status === 502 && data.error === 'Failed to fetch registry') {
                data.error = T.extensions_fetch_failed;
            }
            return data;
        });
    })
    .then(function(data) {
        if (data.success) {
            showToast(T[_ACTIONS[action].done], true);
            var banner = document.getElementById('module-restart-banner');
            if (banner) { banner.hidden = false; if (typeof lucide !== 'undefined') lucide.createIcons({nodes: [banner]}); }
            refreshModuleRegistry();
        } else {
            fail(data.error || failedText);
        }
    })
    .catch(function(err) { fail(failedText + ': ' + err.message); });
}
return {refreshModuleRegistry};
};
