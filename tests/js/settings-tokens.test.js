'use strict';

const assert = require('node:assert/strict');
const fs = require('node:fs');
const path = require('node:path');
const test = require('node:test');
const vm = require('node:vm');

const T = require('./english-catalog')();
const SOURCE = fs.readFileSync(path.join(__dirname, '../../app/static/js/settings/tokens.js'), 'utf8');

const el = init => ({
    children: [], textContent: '', hidden: false, ...init,
    appendChild(child) { this.children.push(child); return child; },
    replaceChildren(...nodes) { this.children = nodes; },
    setAttribute() {}, addEventListener() {},
});

function createView() {
    let reply;
    const table = el({hidden: true}), body = el(), empty = el({textContent: T.api_tokens_none});
    const byId = {'api-tokens-table': table, 'api-tokens-body': body, 'api-tokens-empty': empty};
    const page = {
        DOCSightSettings: {}, T, docsightUrl: url => url, labelDataTable() {},
        fetch: () => (typeof reply === 'function' ? reply() : Promise.resolve(reply)),
        document: {getElementById: id => byId[id] || null, createElement: () => el()},
    };
    vm.runInNewContext(SOURCE, page);
    const {loadApiTokens} = page.DOCSightSettings.tokens({showToast() {}});
    return {
        table, body, empty,
        async load(next) { reply = next; loadApiTokens(); await new Promise(setImmediate); },
    };
}

function assertMessage(view, text) {
    assert.equal(view.table.hidden, true);
    assert.equal(view.body.children.length, 0);
    assert.equal(view.empty.hidden, false);
    assert.equal(view.empty.textContent, text);
}

for (const [label, response] of [
    ['HTTP 401', Response.json({error: 'Unauthorized'}, {status: 401})],
    ['HTTP 401 with tokens: []', Response.json({error: 'Unauthorized', tokens: []}, {status: 401})],
    ['HTTP 500', Response.json({error: 'Server error'}, {status: 500})],
    ['HTTP 500 with tokens: []', Response.json({error: 'Server error', tokens: []}, {status: 500})],
    ['network error', () => Promise.reject(new TypeError('Failed to fetch'))],
    ['broken JSON', new Response('{broken', {status: 200})],
    ['missing tokens', Response.json({})],
    ['null payload', Response.json(null)],
    ['null tokens', Response.json({tokens: null})],
    ['wrong-typed tokens', Response.json({tokens: 'invalid'})],
]) {
    test(`loadApiTokens shows error text instead of empty state on ${label}`, async () => {
        const view = createView();
        await view.load(response);
        assertMessage(view, T.empty_error_title);
    });
}

test('loadApiTokens handles active/revoked tokens, error and empty-list recovery on the same view', async () => {
    const view = createView();
    await view.load(Response.json({tokens: [
        {id: 1, name: 'Active', token_prefix: 'dsk_1', last_used_at: null, revoked: false},
        {id: 2, name: 'Revoked', token_prefix: 'dsk_2', last_used_at: null, revoked: true},
    ]}));
    assert.equal(view.table.hidden, false);
    assert.equal(view.empty.hidden, true);
    assert.deepEqual(view.body.children.map(row => row.children[0].textContent), ['Active']);

    await view.load(Response.json({error: 'Expired', tokens: []}, {status: 401}));
    assertMessage(view, T.empty_error_title);

    await view.load(Response.json({tokens: []}));
    assertMessage(view, T.api_tokens_none);
});
