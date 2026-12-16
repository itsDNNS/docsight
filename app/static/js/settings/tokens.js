'use strict';
DOCSightSettings.tokens = function({showToast}) {
/* ── API Token Management ── */
function _tokenCell(text) {
    var td = document.createElement('td');
    td.textContent = text;
    return td;
}

function loadApiTokens() {
    var table = document.getElementById('api-tokens-table');
    var body = document.getElementById('api-tokens-body');
    var empty = document.getElementById('api-tokens-empty');
    if (!table || !body) return;
    function setState(message) {
        body.replaceChildren();
        table.hidden = !!message;
        if (empty) {
            if (message) empty.textContent = message;
            empty.hidden = !message;
        }
    }
    fetch(docsightUrl('/api/tokens')).then(function(r) {
        if (!r.ok) throw new Error(r.status);
        return r.json();
    }).then(function(data) {
        if (!data || !Array.isArray(data.tokens)) throw new Error();
        var tokens = data.tokens.filter(function(t) { return !t.revoked; });
        if (tokens.length === 0) { setState(T.api_tokens_none); return; }
        setState(null);
        tokens.forEach(function(tk) {
            var tr = document.createElement('tr');
            tr.appendChild(_tokenCell(tk.name));
            var prefixTd = document.createElement('td');
            var code = document.createElement('code');
            code.textContent = tk.token_prefix + '...';
            prefixTd.appendChild(code);
            tr.appendChild(prefixTd);
            tr.appendChild(_tokenCell(tk.last_used_at || '\u2014'));
            var actionTd = document.createElement('td');
            actionTd.className = 'api-token-actions';
            var btn = document.createElement('button');
            btn.type = 'button';
            btn.className = 'btn btn-secondary btn-sm';
            btn.textContent = T.api_token_revoke;
            btn.setAttribute('data-token-id', tk.id);
            btn.setAttribute('data-token-name', tk.name);
            btn.addEventListener('click', function() {
                revokeToken(parseInt(this.getAttribute('data-token-id')), this.getAttribute('data-token-name'));
            });
            actionTd.appendChild(btn);
            tr.appendChild(actionTd);
            body.appendChild(tr);
        });
        labelDataTable(table);
    }).catch(function() { setState(T.empty_error_title); });
}

function createApiToken() {
    var inp = document.getElementById('api-token-name');
    var name = (inp.value || '').trim();
    if (!name) { inp.focus(); return; }
    fetch(docsightUrl('/api/tokens'), {
        method: 'POST',
        headers: {'Content-Type': 'application/json'},
        body: JSON.stringify({name: name})
    }).then(function(r) { return r.json().then(function(d) { return {ok: r.ok, data: d}; }); })
    .then(function(res) {
        if (!res.ok) { showToast(res.data.error || T.error_prefix, false); return; }
        inp.value = '';
        var banner = document.getElementById('api-token-created-banner');
        document.getElementById('api-token-plaintext').textContent = res.data.token;
        banner.hidden = false;
        loadApiTokens();
        if (typeof lucide !== 'undefined') lucide.createIcons({nodes: [banner]});
    }).catch(function() { showToast(T.error_prefix, false); });
}

/* Without a secure context (plain HTTP in the LAN) there is no Clipboard API. */
function _copyTokenFallback(text) {
    var area = document.createElement('textarea');
    area.value = text;
    area.setAttribute('readonly', '');
    area.style.position = 'fixed';
    area.style.opacity = '0';
    document.body.appendChild(area);
    area.select();
    area.setSelectionRange(0, text.length);
    var copied = false;
    try { copied = document.execCommand('copy'); } catch (e) { copied = false; }
    document.body.removeChild(area);
    showToast(copied ? T.api_token_copied : T.error_prefix, copied);
}

function copyToken() {
    var text = document.getElementById('api-token-plaintext').textContent;
    if (!navigator.clipboard || !navigator.clipboard.writeText) {
        _copyTokenFallback(text);
        return;
    }
    navigator.clipboard.writeText(text).then(function() {
        showToast(T.api_token_copied, true);
    }).catch(function() { _copyTokenFallback(text); });
}

function revokeToken(id, name) {
    var msg = T.api_token_revoke_confirm.replace('{name}', name);
    docsightConfirm({
        title: T.api_token_revoke,
        message: msg,
        confirmText: T.revoke,
        cancelText: T.cancel,
        danger: true
    }).then(function(confirmed) {
        if (!confirmed) return null;
        return fetch(docsightUrl('/api/tokens/' + id), {method: 'DELETE'});
    })
    .then(function(r) { return r ? r.json() : null; })
    .then(function(data) {
        if (!data) return;
        if (data.success) {
            showToast(T.api_token_revoked, true);
            document.getElementById('api-token-created-banner').hidden = true;
            loadApiTokens();
        } else {
            showToast(data.error || T.error_prefix, false);
        }
    }).catch(function() { showToast(T.error_prefix, false); });
}
return {loadApiTokens, createApiToken, copyToken};
};
