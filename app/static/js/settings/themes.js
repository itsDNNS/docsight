'use strict';
DOCSightSettings.fetchRegistry = function(path) {
    return fetch(docsightUrl(path))
        .then(function(r) {
            if (r.ok === false) throw new Error();
            return r.json();
        })
        .then(function(items) {
            if (!Array.isArray(items)) throw new Error();
            return items;
        });
};
DOCSightSettings.themes = function({showToast, guardUnsaved, saveInstantly}) {
/* ── Theme Toggle ── */
function initThemeToggle() {
    var appearanceCheck = document.getElementById('theme-toggle-appearance');

    /* The head bootstrap already resolved the theme; mirror it */
    var current = document.documentElement.getAttribute('data-theme');
    if (appearanceCheck) appearanceCheck.checked = current !== 'light';
    updatePaletteDots(current);
}

function toggleThemeFromAppearance(input) {
    var theme = input.checked ? 'dark' : 'light';
    document.documentElement.setAttribute('data-theme', theme);
    localStorage.setItem('docsis-theme', theme);
    updatePaletteDots(theme);
    saveInstantly({theme: true});
}

function applyFontToggle(input) {
    var useSystem = input.checked;
    var el = document.getElementById('font-override');
    var hidden = document.getElementById('font_family');
    if (hidden) hidden.value = useSystem ? 'system' : 'outfit';
    if (useSystem) {
        if (!el) {
            el = document.createElement('style');
            el.id = 'font-override';
            el.textContent = ':root { --font-sans: system-ui, -apple-system, "Segoe UI", Roboto, sans-serif; }';
            document.head.appendChild(el);
        }
    } else if (el) {
        el.remove();
    }
    saveInstantly();
}

/* Each card shows five of its theme's colors for the current mode; a theme
   without a light palette shows its dark one. */
var PALETTE_FALLBACK = {'--bg': '#111', '--surface': '#222', '--accent': '#7c3aed', '--good': '#10b981', '--crit': '#ef4444'};

function updatePaletteDots(mode) {
    var keys = Object.keys(PALETTE_FALLBACK);
    document.querySelectorAll('.theme-card').forEach(function(card) {
        var colors = JSON.parse(card.getAttribute('data-theme-' + mode) || '{}');
        if (!Object.keys(colors).length) colors = JSON.parse(card.getAttribute('data-theme-dark') || '{}');
        card.querySelectorAll('.palette-dot').forEach(function(dot, i) {
            if (keys[i]) dot.style.background = colors[keys[i]] || PALETTE_FALLBACK[keys[i]];
        });
    });
}

/* ── Theme System ── */
var _previewingThemeId = null;

function previewTheme(button) {
    var card = button.closest('.theme-card');
    cancelPreview();
    var themeId = card.getAttribute('data-theme-id');
    var preview = document.createElement('style');
    preview.id = 'theme-preview-vars';
    document.head.appendChild(preview);
    var active = document.getElementById('theme-module-vars');
    if (active) active.disabled = true;
    ['dark', 'light'].forEach(function(mode) {
        var vars = JSON.parse(card.getAttribute('data-theme-' + mode) || '{}');
        var index = preview.sheet.insertRule('[data-theme="' + mode + '"] {}', preview.sheet.cssRules.length);
        var style = preview.sheet.cssRules[index].style;
        Object.keys(vars).forEach(function(key) { style.setProperty(key, vars[key]); });
    });

    _previewingThemeId = themeId;
    var overlay = document.getElementById('theme-preview-overlay');
    var nameEl = document.getElementById('preview-theme-name');
    if (nameEl) nameEl.textContent = card.getAttribute('data-theme-name') || themeId;
    if (overlay) overlay.hidden = false;
}

function cancelPreview() {
    var preview = document.getElementById('theme-preview-vars');
    if (preview) preview.remove();
    var active = document.getElementById('theme-module-vars');
    if (active) active.disabled = false;
    _previewingThemeId = null;
    var overlay = document.getElementById('theme-preview-overlay');
    if (overlay) overlay.hidden = true;
}

function applyPreviewedTheme() {
    if (_previewingThemeId) {
        applyTheme(_previewingThemeId);
    }
}

function applyTheme(themeId) {
    guardUnsaved().then(function(proceed) {
        if (!proceed) return;
        fetch(docsightUrl('/api/modules/' + themeId + '/enable'), { method: 'POST' })
            .then(function(r) { return r.json(); })
            .then(function(data) {
                if (data.success) {
                    location.reload();
                } else {
                    showToast(data.error || T.theme_apply_failed, false);
                }
            })
            .catch(function(err) {
                showToast(T.error_prefix + ': ' + err.message, false);
            });
    });
}


/* ── Theme Registry ── */
var _themeRegistryFetching = false;
var _themeRegistryLoaded = false;

function loadThemeRegistryIfNeeded() {
    if (_themeRegistryLoaded || _themeRegistryFetching) return;
    refreshRegistry();
}

function _renderRegistryMessage(gallery, text) {
    gallery.textContent = '';
    var box = document.createElement('div');
    box.className = 'empty-state';
    var msg = document.createElement('p');
    msg.textContent = text;
    box.appendChild(msg);
    gallery.appendChild(box);
}

function refreshRegistry() {
    var gallery = document.getElementById('registry-gallery');
    if (!gallery || _themeRegistryFetching) return;
    _themeRegistryFetching = true;
    _renderRegistryMessage(gallery, T.loading);

    DOCSightSettings.fetchRegistry('/api/themes/registry')
        .then(function(themes) {
            _themeRegistryLoaded = true;
            if (!themes.length) {
                _renderRegistryMessage(gallery, T.themes_all_installed);
                return;
            }
            gallery.textContent = '';
            themes.forEach(function(theme) {
                var card = document.createElement('div');
                card.className = 'theme-card glass';

                var info = document.createElement('div');
                info.className = 'theme-info';
                var name = document.createElement('div');
                name.className = 'theme-name';
                name.textContent = theme.name;
                var desc = document.createElement('div');
                desc.className = 'theme-desc';
                desc.textContent = theme.description || '';
                var meta = document.createElement('div');
                meta.className = 'theme-meta';
                var ver = document.createElement('span');
                ver.textContent = 'v' + theme.version;
                var auth = document.createElement('span');
                auth.textContent = theme.author || '';
                meta.appendChild(ver);
                meta.appendChild(auth);
                info.appendChild(name);
                info.appendChild(desc);
                info.appendChild(meta);

                var actions = document.createElement('div');
                actions.className = 'theme-actions';
                var btn = document.createElement('button');
                btn.type = 'button';
                btn.className = 'btn btn-primary btn-sm';
                btn.textContent = T.theme_install;
                btn.addEventListener('click', function() {
                    installTheme(theme.id, theme.download_url);
                });
                actions.appendChild(btn);

                card.appendChild(info);
                card.appendChild(actions);
                gallery.appendChild(card);
            });
            lucide.createIcons({nodes: [gallery]});
        })
        .catch(function() {
            _themeRegistryLoaded = false;
            _renderRegistryMessage(gallery, T.extensions_fetch_failed);
        })
        .finally(function() { _themeRegistryFetching = false; });
}

function installTheme(themeId, downloadUrl) {
    fetch(docsightUrl('/api/themes/install'), {
        method: 'POST',
        headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify({ id: themeId, download_url: downloadUrl }),
    })
        .then(function(r) {
            return r.json().then(function(data) {
                if (r.status === 409) data.error = T.theme_install_failed;
                else if (r.status === 502 && data.error === 'Failed to fetch registry') data.error = T.theme_registry_failed;
                return data;
            });
        })
        .then(function(data) {
            if (data.success) {
                showToast(T.theme_installed, true);
                refreshRegistry();
            } else {
                showToast(data.error || T.theme_install_failed, false);
            }
        })
        .catch(function(err) {
            showToast(T.error_prefix + ': ' + err.message, false);
        });
}
return {init: initThemeToggle, toggleThemeFromAppearance, applyFontToggle, previewTheme, cancelPreview, applyPreviewedTheme, applyTheme, loadThemeRegistryIfNeeded, refreshRegistry};
};
