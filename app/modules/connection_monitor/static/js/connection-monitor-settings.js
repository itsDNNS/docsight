(function () {
    var listEl = document.getElementById('cm-targets-list');
    var addBtn = document.getElementById('cm-add-target-btn');
    var errorEl = document.getElementById('cm-targets-error');
    var bootstrapElement = document.getElementById('docsight-connection-monitor-settings-bootstrap');
    var i18n = DOCSightBrowserContracts.parseConnectionMonitorBootstrapText(
        bootstrapElement && bootstrapElement.textContent
    );

    function makeInput(id, value, placeholder) {
        var el = document.createElement('input');
        el.className = 'form-input';
        el.type = 'text';
        el.id = id;
        el.value = value || '';
        el.placeholder = placeholder || '';
        return el;
    }

    function makeLabel(forId, text) {
        var el = document.createElement('label');
        el.className = 'form-label';
        el.htmlFor = forId;
        el.textContent = text;
        return el;
    }

    var listFailed = false; // the list may be stale until a list load succeeds

    /* A failed request leaves the list as it is and says so below it. Actions
       are retried by repeating them; "Try again" stays while the list may be stale. */
    function showError() {
        errorEl.textContent = T.network_error + ' ';
        if (!listFailed) return;
        var retryBtn = document.createElement('button');
        retryBtn.type = 'button';
        retryBtn.className = 'btn btn-secondary btn-sm';
        retryBtn.textContent = T.empty_action_retry;
        retryBtn.addEventListener('click', loadTargets);
        errorEl.appendChild(retryBtn);
    }

    function request(path, options, done) {
        if (!listFailed) errorEl.textContent = '';
        docsightJson(path, options).then(done, showError);
    }

    function renderTarget(target) {
        var row = document.createElement('div');
        row.className = 'form-grid cols-2';
        row.style.cssText = 'align-items: end; margin-bottom: var(--space-sm);';
        row.dataset.targetId = target.id;

        // Label field
        var labelField = document.createElement('div');
        labelField.className = 'form-field';
        var labelInput = makeInput('cm-label-' + target.id, target.label, 'Gateway');
        labelInput.dataset.field = 'label';
        labelField.appendChild(makeLabel('cm-label-' + target.id, i18n.label));
        labelField.appendChild(labelInput);

        // Host field + remove button wrapper
        var hostField = document.createElement('div');
        hostField.className = 'cm-settings-target-host';

        var hostWrap = document.createElement('div');
        var hostInput = makeInput('cm-host-' + target.id, target.host, '8.8.8.8');
        hostInput.dataset.field = 'host';
        hostWrap.appendChild(makeLabel('cm-host-' + target.id, i18n.host));
        hostWrap.appendChild(hostInput);

        // TCP port of this target, used whenever it is probed over TCP
        // No HTML constraints: the list sits inside the settings form, whose saving they would block.
        var portWrap = document.createElement('div');
        portWrap.className = 'cm-settings-target-port';
        var portInput = makeInput('cm-port-' + target.id, String(target.tcp_port), '443');
        portInput.inputMode = 'numeric';
        portInput.dataset.field = 'tcp_port';
        portWrap.appendChild(makeLabel('cm-port-' + target.id, i18n.port));
        portWrap.appendChild(portInput);

        var removeBtn = document.createElement('button');
        removeBtn.type = 'button';
        removeBtn.className = 'btn btn-secondary btn-sm';
        removeBtn.style.flexShrink = '0';
        removeBtn.dataset.remove = target.id;

        var trashIcon = document.createElement('i');
        trashIcon.setAttribute('data-lucide', 'trash-2');
        trashIcon.style.cssText = 'width:14px;height:14px;';
        var removeText = document.createElement('span');
        removeText.style.marginLeft = '4px';
        removeText.textContent = i18n.remove;
        removeBtn.appendChild(trashIcon);
        removeBtn.appendChild(removeText);

        hostField.appendChild(hostWrap);
        hostField.appendChild(portWrap);
        hostField.appendChild(removeBtn);

        row.appendChild(labelField);
        row.appendChild(hostField);

        // Save on blur
        function flash(input, color) {
            input.style.borderColor = color;
            setTimeout(function () { input.style.borderColor = ''; }, 1500);
        }

        // A port outside 1-65535 goes back to the saved one, so the field never differs from the target.
        var savedPort = portInput.value;
        [labelInput, hostInput, portInput].forEach(function (input) {
            input.addEventListener('blur', function () {
                var value = input.value.trim();
                if (input === portInput) {
                    if (!/^[0-9]+$/.test(value) || +value < 1 || +value > 65535) {
                        if (value !== savedPort) flash(input, 'var(--crit)');
                        input.value = savedPort;
                        return;
                    }
                    value = +value;
                }
                if (!value) return;
                var patch = {};
                patch[input.dataset.field] = value;
                request('/api/connection-monitor/targets/' + target.id, {
                    method: 'PUT',
                    headers: {'Content-Type': 'application/json'},
                    body: JSON.stringify(patch)
                }, function () {
                    if (input === portInput) input.value = savedPort = String(value);
                    flash(input, 'var(--good)');
                });
            });
        });

        // Remove target
        removeBtn.addEventListener('click', function () {
            request('/api/connection-monitor/targets/' + removeBtn.dataset.remove, {method: 'DELETE'}, loadTargets);
        });

        if (window.lucide) window.lucide.createIcons({nameAttr: 'data-lucide', nodes: [row]});
        return row;
    }

    var listSeq = 0;

    // Loads overlap with adding and removing, which reload the list; only the latest load may draw.
    function loadTargets() {
        var seq = ++listSeq;
        errorEl.textContent = '';
        return docsightJson('/api/connection-monitor/targets').then(function (targets) {
            if (seq !== listSeq) return;
            listFailed = false;
            // An action that failed meanwhile keeps its message, without the retry.
            errorEl.querySelectorAll('button').forEach(function (button) { button.remove(); });
            while (listEl.firstChild) listEl.removeChild(listEl.firstChild);
            targets.forEach(function (target) {
                listEl.appendChild(renderTarget(target));
            });
            // Only an existing enabled target can be recorded; the chosen one stays chosen.
            var recorded = document.getElementById('connection_monitor_hop_record_target');
            var chosen = recorded.value;
            while (recorded.options.length > 1) recorded.remove(1);
            targets.forEach(function (target) { if (target.enabled) recorded.add(new Option(target.label, target.id)); });
            recorded.value = chosen;
            if (recorded.selectedIndex < 0) recorded.value = '0';
        }, function () {
            if (seq !== listSeq) return;
            listFailed = true;
            showError();
        });
    }

    addBtn.addEventListener('click', function () {
        request('/api/connection-monitor/targets', {
            method: 'POST',
            headers: {'Content-Type': 'application/json'},
            body: JSON.stringify({label: 'New target', host: ''})
        }, function (data) {
            loadTargets().then(function () {
                var hostInput = document.getElementById('cm-host-' + data.id);
                if (hostInput) hostInput.focus();
            });
        });
    });

    // Deferred scripts run before DOMContentLoaded; wait for it so later scripts are loaded too.
    if (document.readyState !== 'complete') {
        document.addEventListener('DOMContentLoaded', loadTargets);
    } else {
        loadTargets();
    }
})();
