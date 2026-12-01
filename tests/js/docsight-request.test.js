'use strict';
const {test} = require('node:test');
const assert = require('node:assert/strict');
const fs = require('node:fs');
const vm = require('node:vm');

function pageFetch() {
    const sent = [];
    const window = {location: {origin: 'http://192.0.2.10:8765'}, fetch: request => { sent.push(request); return Promise.resolve(); }};
    window.window = window;
    const context = vm.createContext({window, Request, Headers, URL});
    context.Request = class extends Request {
        constructor(input, init) { super(new URL(input, window.location.origin), init); }
    };
    vm.runInContext(fs.readFileSync('app/static/js/docsight-request.js', 'utf8'), context);
    return {fetch: window.fetch, sent};
}

for (const [url, method, header] of [
    ['/api/config', 'POST', '1'],
    ['/api/modules/x/enable', 'DELETE', '1'],
    ['/api/config', 'GET', null],
    ['https://api.github.com/repos', 'POST', null],  // never to another site
]) {
    test(`${method} ${url} ${header ? 'carries' : 'does not carry'} the DOCSight header`, async () => {
        const page = pageFetch();
        await page.fetch(url, {method, body: method === 'GET' ? undefined : '{}'});
        assert.equal(page.sent[0].headers.get('X-DOCSight-Request'), header);
        assert.equal(page.sent[0].method, method);
    });
}

test('a request fetch cannot build is a rejected promise, as with fetch itself', async () => {
    const page = pageFetch();
    const result = page.fetch('/api/config', {method: 'POST', headers: {'bad header': 'x'}});
    await assert.rejects(result, TypeError);
    assert.equal(page.sent.length, 0);
});
