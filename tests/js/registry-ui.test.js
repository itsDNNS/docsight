'use strict';

const {test} = require('node:test');
const assert = require('node:assert/strict');
const fs = require('node:fs');
const vm = require('node:vm');

const T = require('./english-catalog')();
const tick = () => new Promise(resolve => setImmediate(resolve));
const SOURCES = ['themes', 'module-registry'].map(name => fs.readFileSync(`app/static/js/settings/${name}.js`, 'utf8'));

function makeNode() {
    const children = [];
    let text = '';
    return {
        hidden: false,
        get textContent() { return text + children.map(c => c.textContent).join(''); },
        set textContent(v) { children.length = 0; text = String(v); },
        appendChild(c) { children.push(c); return c; },
    };
}

const FAILURES = [
    ['HTTP 502 with empty array body', async () => ({ok: false, status: 502, json: async () => []})],
    ['network rejection', async () => { throw new Error('offline'); }],
    ['non-array payload', async () => ({ok: true, status: 200, json: async () => ({error: 'bad'})})],
];
const NODE_IDS = ['module-registry-gallery', 'module-registry-empty', 'module-registry-loading', 'registry-gallery'];

test('registries show persistent fetch error instead of empty state and recover on retry', async t => {
    for (const kind of ['modules', 'themes']) {
        for (const [label, fail] of FAILURES) {
            await t.test(`${kind}: ${label}`, async () => {
                const nodes = Object.fromEntries(NODE_IDS.map(id => [id, makeNode()]));
                const queue = [fail, async () => ({ok: true, status: 200, json: async () => []})];
                const toasts = [], urls = [];
                const ctx = vm.createContext({
                    DOCSightSettings: {}, T,
                    document: {getElementById: id => nodes[id] || null, createElement: makeNode},
                    docsightUrl: path => '/prefix' + path,
                    fetch(url) {
                        urls.push(url);
                        return queue.shift()();
                    },
                });
                SOURCES.forEach(src => vm.runInContext(src, ctx));
                const isModules = kind === 'modules';
                const run = isModules
                    ? ctx.DOCSightSettings.module_registry({showToast: (...a) => toasts.push(a)}).refreshModuleRegistry
                    : ctx.DOCSightSettings.themes({}).loadThemeRegistryIfNeeded;
                const gallery = nodes[isModules ? 'module-registry-gallery' : 'registry-gallery'];
                const empty = nodes['module-registry-empty'];
                const loading = nodes['module-registry-loading'];

                run();
                await tick();
                assert.equal(gallery.textContent, T.extensions_fetch_failed);
                if (isModules) {
                    assert.equal(loading.hidden, true);
                    assert.equal(empty.hidden, true);
                    assert.equal(gallery.hidden, false);
                    assert.deepEqual(toasts, [[T.extensions_fetch_failed, false]]);
                }

                run();
                await tick();
                if (isModules) {
                    assert.equal(loading.hidden, true);
                    assert.equal(empty.hidden, false);
                    assert.equal(gallery.hidden, true);
                } else {
                    assert.equal(gallery.textContent, T.themes_all_installed);
                }
                assert.deepEqual(urls, [`/prefix/api/${kind}/registry`, `/prefix/api/${kind}/registry`]);
            });
        }
    }
});
