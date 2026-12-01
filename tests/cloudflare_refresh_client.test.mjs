import assert from 'node:assert/strict';
import {readFileSync} from 'node:fs';
import vm from 'node:vm';
import {test} from 'node:test';

const source = readFileSync(new URL('../web/js/refresh.js', import.meta.url), 'utf8');
const oldRelease = 'a'.repeat(64), newRelease = 'b'.repeat(64), version = 'c'.repeat(64);
const settle = async () => { for (let index = 0; index < 6; index++) await new Promise(setImmediate); };

async function fixture(options = {}) {
    const baseState = {enabled: true, jobId: null, state: 'idle', progress: '', nextRefreshAt: 0,
        nextCollectionAt: 0, currentReleaseId: oldRelease, lastSuccessAt: null, serverNow: 1000000, error: null};
    const f = {now: 1000000, requests: [], timers: new Map(), events: {}, documentEvents: {},
        reloads: 0, syncs: 0, storage: options.storage || new Map(),
        manifest: {schemaVersion: 1, releaseId: newRelease, applicationVersion: version}, ...options,
        state: {...baseState, ...options.state}};
    const element = () => ({hidden: true, disabled: false, textContent: '', dataset: {}, listeners: {},
        addEventListener(name, callback) { this.listeners[name] = callback; }});
    f.menu = element(); f.button = element(); f.progress = element();
    const elements = {'wtarg-refresh-menu': f.menu, 'wtarg-refresh-button': f.button, 'wtarg-refresh-status': f.progress};
    class Clock extends Date { static now() { return f.now; } }
    let sequence = 0;
    const document = {visibilityState: 'visible',
        getElementById: id => elements[id],
        querySelector: selector => ({content: selector.includes('wtarg-api') ? f.config ?? '/' : version}),
        addEventListener: (name, callback) => { f.documentEvents[name] = callback; }};
    const context = {document, Date: Clock, URL, AbortController, TextDecoder, Uint8Array,
        location: {origin: 'http://127.0.0.1:8766', reload() { f.reloads++; }},
        sessionStorage: {getItem: key => f.storage.get(key), setItem: (key, value) => f.storage.set(key, value)},
        __WTARG_APP_READY__: Promise.resolve(), WTARG_READ_API: {releaseId: oldRelease},
        syncUrlStateForTab() { f.syncs++; },
        addEventListener: (name, callback) => { f.events[name] = callback; },
        setTimeout(callback, delay) { const id = ++sequence; f.timers.set(id, {callback, at: f.now + delay}); return id; },
        clearTimeout(id) { f.timers.delete(id); },
        async fetch(url, init) {
            f.requests.push({url, init});
            if (url.endsWith('/manifest')) return Response.json(f.manifest);
            if (init.method === 'POST' && f.pendingPost) return f.pendingPost;
            return Response.json(f.state, {status: init.method === 'POST' ? f.postCode || 202 : f.getCode || 200});
        }};
    context.window = context; f.context = context; f.document = document;
    vm.runInNewContext(source, context);
    await settle();
    f.click = async () => { f.button.listeners.click(); await settle(); };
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
        assert.equal(f.menu.hidden, true);
    }
});

test('server-clock cooldown counts down locally without repeated network reads', async () => {
    const f = await fixture({now: 1000, state: {serverNow: 1000000, nextRefreshAt: 1120000}});
    assert.equal(f.button.textContent, 'Refresh (2:00)');
    assert.equal(f.button.disabled, true);
    await f.advance(60000);
    assert.equal(f.button.textContent, 'Refresh (1:00)');
    await f.advance(60000);
    assert.equal(f.button.disabled, false);
    assert.equal(f.requests.length, 1);
});

test('disabled collection and failed status preserve the current release', async () => {
    const disabled = await fixture({state: {enabled: false}});
    assert.equal(disabled.button.disabled, true);
    assert.match(disabled.progress.textContent, /not enabled/);
    const unavailable = await fixture({getCode: 503});
    assert.match(unavailable.progress.textContent, /status is unavailable/);
    assert.equal(unavailable.context.WTARG_READ_API.releaseId, oldRelease);
    assert.equal(unavailable.reloads, 0);
    unavailable.postCode = 401;
    await unavailable.click();
    assert.match(unavailable.progress.textContent, /could not be requested/);
    assert.equal(unavailable.reloads, 0);
});

test('Refresh sends one empty POST and reports a queue without claiming live collection', async () => {
    const f = await fixture();
    let resolvePost;
    f.pendingPost = new Promise(resolve => { resolvePost = resolve; });
    f.button.listeners.click(); f.button.listeners.click();
    await settle();
    assert.equal(f.requests.filter(request => request.init.method === 'POST').length, 1);
    const post = f.requests.find(request => request.init.method === 'POST');
    assert.equal(post.url, 'http://127.0.0.1:8766/wtarg/v1/refresh');
    assert.equal(post.init.body, undefined);
    assert.equal(post.init.credentials, 'omit');
    resolvePost(Response.json({...f.state, jobId: 'job', state: 'queued', nextCollectionAt: f.now + 7200000}));
    await settle();
    assert.equal(f.button.textContent, 'Update queued');
    assert.match(f.progress.textContent, /waiting for the collector/);
    assert.match(f.progress.textContent, /every two hours/);
    assert.doesNotMatch(f.progress.textContent, /live/i);
});

test('active polling pauses in a hidden page and visibility/focus requests coalesce', async () => {
    const f = await fixture({state: {state: 'queued', jobId: 'job'}});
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

test('initial terminal status never causes fallback reload loops; a user request can adopt it', async () => {
    const f = await fixture({state: {state: 'complete', currentReleaseId: newRelease}});
    delete f.context.WTARG_READ_API;
    f.events.focus(); await settle();
    assert.equal(f.reloads, 0);
    assert.equal(f.requests.some(request => request.url.endsWith('/manifest')), false);
    await f.click();
    assert.equal(f.reloads, 1);
});

test('incompatible releases and invalid status never replace current data', async () => {
    const f = await fixture({state: {state: 'queued', jobId: 'job'}});
    f.state = {...f.state, state: 'partial', currentReleaseId: newRelease};
    f.manifest.applicationVersion = 'd'.repeat(64);
    await f.advance(15000);
    assert.equal(f.reloads, 0);
    assert.match(f.progress.textContent, /newer website version/);
    assert.equal(f.context.WTARG_READ_API.releaseId, oldRelease);
    const malformed = await fixture({state: {nextRefreshAt: -1}});
    assert.match(malformed.progress.textContent, /status is unavailable/);
    assert.equal(malformed.reloads, 0);
});

test('server errors and progress are displayed as text and cooldown responses are authoritative', async () => {
    const f = await fixture();
    f.state = {...f.state, state: 'failed', progress: '<strong>Saved</strong>', error: '<img src=x onerror=alert(1)>',
        nextRefreshAt: f.now + 120000};
    f.postCode = 429;
    await f.click();
    assert.equal(f.button.disabled, true);
    assert.equal(f.button.textContent, 'Refresh (2:00)');
    assert.match(f.progress.textContent, /<img src=x onerror=alert\(1\)>/);
    assert.equal(f.progress.innerHTML, undefined);
    assert.equal(f.reloads, 0);
});
