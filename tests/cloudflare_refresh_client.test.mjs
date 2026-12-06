import assert from 'node:assert/strict';
import {readFileSync} from 'node:fs';
import vm from 'node:vm';
import {test} from 'node:test';

const source = readFileSync(new URL('../web/js/refresh.js', import.meta.url), 'utf8');
const oldRelease = 'a'.repeat(64), newRelease = 'b'.repeat(64), version = 'c'.repeat(64);
const settle = async () => { for (let index = 0; index < 6; index++) await new Promise(setImmediate); };

async function fixture(options = {}) {
    const baseState = {enabled: true, state: 'idle', progress: '', currentReleaseId: oldRelease, error: null};
    const f = {now: 1000000, requests: [], timers: new Map(), events: {}, documentEvents: {},
        reloads: 0, syncs: 0, storage: options.storage || new Map(),
        manifest: {schemaVersion: 1, releaseId: newRelease, applicationVersion: version}, ...options,
        state: {...baseState, ...options.state}};
    f.progress = {hidden: true, textContent: '', dataset: {}};
    let sequence = 0;
    const document = {visibilityState: 'visible',
        getElementById: id => id === 'wtarg-refresh-status' ? f.progress : null,
        querySelector: selector => ({content: selector.includes('wtarg-api') ? f.config ?? '/' : version}),
        addEventListener: (name, callback) => { f.documentEvents[name] = callback; }};
    const context = {document, URL, AbortController, TextDecoder, Uint8Array,
        location: {origin: 'http://127.0.0.1:8766', reload() { f.reloads++; }},
        sessionStorage: {getItem: key => f.storage.get(key), setItem: (key, value) => f.storage.set(key, value)},
        __WTARG_APP_READY__: Promise.resolve(), WTARG_READ_API: options.fallback ? undefined : {releaseId: oldRelease},
        syncUrlStateForTab() { f.syncs++; },
        addEventListener: (name, callback) => { f.events[name] = callback; },
        setTimeout(callback, delay) { const id = ++sequence; f.timers.set(id, {callback, at: f.now + delay}); return id; },
        clearTimeout(id) { f.timers.delete(id); },
        async fetch(url, init) {
            f.requests.push({url, init});
            assert.equal(init.method, 'GET');
            if (url.endsWith('/manifest')) return Response.json(f.manifest);
            return Response.json(f.state, {status: f.getCode || 200});
        }};
    context.window = context; f.context = context; f.document = document;
    vm.runInNewContext(source, context);
    await settle();
    f.advance = async milliseconds => {
        f.now += milliseconds;
        while (true) {
            const due = Array.from(f.timers).filter(([, timer]) => timer.at <= f.now).sort((a, b) => a[1].at - b[1].at)[0];
            if (!due) break;
            f.timers.delete(due[0]); due[1].callback(); await settle();
        }
    };
    return f;
}

test('static builds and invalid API configuration make no refresh requests', async () => {
    for (const config of ['', 'javascript:alert(1)', 'https://example.com/private']) {
        const f = await fixture({config});
        assert.deepEqual(f.requests, []);
        assert.equal(f.progress.hidden, true);
    }
});

test('a visible idle page adopts a new scheduled release without user input', async () => {
    const f = await fixture();
    f.state = {...f.state, state: 'complete', currentReleaseId: newRelease};
    await f.advance(299999);
    assert.equal(f.requests.length, 1);
    await f.advance(1);
    assert.deepEqual(f.requests.map(({url}) => new URL(url).pathname), [
        '/wtarg/v1/status', '/wtarg/v1/status', '/wtarg/v1/manifest',
    ]);
    assert.equal(f.reloads, 1);
    assert.equal(f.syncs, 1);
});

test('disabled collection and failed status preserve the current release', async () => {
    const disabled = await fixture({state: {enabled: false}});
    assert.match(disabled.progress.textContent, /not enabled/);
    const unavailable = await fixture({getCode: 503});
    assert.match(unavailable.progress.textContent, /status is unavailable/);
    assert.equal(unavailable.context.WTARG_READ_API.releaseId, oldRelease);
    assert.equal(unavailable.reloads, 0);
});

test('idle and legacy queued states stay quiet and do not start a fast poll', async () => {
    for (const state of ['idle', 'queued']) {
        const f = await fixture({state: {state, progress: 'Queued for the scheduled collector.'}});
        assert.equal(f.progress.hidden, true);
        assert.equal(f.progress.textContent, '');
        await f.advance(15000);
        assert.equal(f.requests.length, 1);
    }
});

test('active polling pauses in a hidden page and visibility/focus requests coalesce', async () => {
    const f = await fixture({state: {state: 'collecting'}});
    await f.advance(15000);
    assert.equal(f.requests.length, 2);
    f.document.visibilityState = 'hidden'; f.documentEvents.visibilitychange();
    await f.advance(60000);
    assert.equal(f.requests.length, 2);
    f.state.state = 'collecting'; f.document.visibilityState = 'visible';
    f.documentEvents.visibilitychange(); f.events.focus(); await settle();
    assert.equal(f.requests.length, 3);
    assert.match(f.progress.textContent, /Updating data/);
    f.state.state = 'failed'; await f.advance(15000);
    const count = f.requests.length;
    await f.advance(60000);
    assert.equal(f.requests.length, count);
    assert.match(f.progress.textContent, /previous saved data/);
});

test('a completed observed job synchronizes URL state and reloads one compatible release', async () => {
    const f = await fixture({state: {state: 'collecting', jobId: 'job'}});
    f.state = {...f.state, state: 'complete', currentReleaseId: newRelease};
    await f.advance(15000);
    assert.equal(f.syncs, 1);
    assert.equal(f.reloads, 1);
    assert.equal(f.storage.get('wtarg:refresh-reloaded:' + newRelease), '1');
    assert.equal(f.context.WTARG_READ_API.releaseId, oldRelease);
    await f.advance(60000); f.events.focus(); await settle();
    assert.equal(f.reloads, 1);
    const again = await fixture({storage: f.storage, state: {state: 'collecting', jobId: 'job'}});
    again.state = {...again.state, state: 'complete', currentReleaseId: newRelease};
    await again.advance(15000);
    assert.equal(again.reloads, 0);
});

test('initial terminal status leaves the static fallback in place until new collection is observed', async () => {
    const f = await fixture({fallback: true, state: {state: 'complete', currentReleaseId: newRelease}});
    f.events.focus(); await settle();
    assert.equal(f.reloads, 0);
    assert.equal(f.requests.some(request => request.url.endsWith('/manifest')), false);
    f.state.state = 'collecting';
    await f.advance(300000);
    f.state.state = 'complete';
    await f.advance(15000);
    assert.equal(f.reloads, 1);
});

test('incompatible releases and invalid status never replace current data', async () => {
    const f = await fixture({state: {state: 'collecting'}});
    f.state = {...f.state, state: 'partial', currentReleaseId: newRelease};
    f.manifest.applicationVersion = 'd'.repeat(64);
    await f.advance(15000);
    assert.equal(f.reloads, 0);
    assert.match(f.progress.textContent, /newer website version/);
    assert.equal(f.context.WTARG_READ_API.releaseId, oldRelease);
    const malformed = await fixture({state: {currentReleaseId: [oldRelease]}});
    assert.match(malformed.progress.textContent, /status is unavailable/);
    assert.equal(malformed.reloads, 0);
});

test('server errors and progress are displayed as text', async () => {
    const f = await fixture();
    f.state = {...f.state, state: 'failed', progress: '<strong>Saved</strong>', error: '<img src=x onerror=alert(1)>'};
    f.events.focus(); await settle();
    assert.match(f.progress.textContent, /<img src=x onerror=alert\(1\)>/);
    assert.equal(f.progress.innerHTML, undefined);
    assert.equal(f.reloads, 0);
});
