import assert from 'node:assert/strict';
import {createHash, webcrypto} from 'node:crypto';
import {readFileSync} from 'node:fs';
import vm from 'node:vm';
import {test} from 'node:test';

const source = readFileSync(new URL('../web/js/data-loader.js', import.meta.url), 'utf8');
const version = 'a'.repeat(64);
const release = 'b'.repeat(64);
const hash = text => createHash('sha256').update(text).digest('hex');
const original = {schemaVersion: 1, tournaments: {old: []}, rankingsDatesIndex: {'2026': {}}};
const updated = {...original, tournaments: {new: []}};

class Slot {
    constructor(key, html = 'baseline', fixed = false) {
        this.dataset = {wtargFragment: key};
        this.childNodes = [{text: html}];
        this.children = fixed ? [{hasAttribute: name => name === 'data-wtarg-static',
            cloneNode: () => ({text: 'fixed'})}] : [];
    }
    cloneNode() { return new Slot(this.dataset.wtargFragment); }
    set innerHTML(value) { this.html = value; this.childNodes = [{text: value}]; }
    querySelector() { return /<(script|iframe)\b/i.test(this.html) ? {} : null; }
    querySelectorAll() { return []; }
    prepend(...items) { this.childNodes.unshift(...items); }
    replaceChildren(...items) { this.childNodes = items; }
}

class SelectSlot extends Slot {
    constructor(selected, multiple = false) {
        super('SLOT');
        this.tagName = 'SELECT';
        this.multiple = multiple;
        this.setOptions(selected);
    }
    setOptions(selected) {
        this.childNodes = ['2026', '2025', '1983'].map((value, index) =>
            ({value, selected: selected.includes(index)}));
    }
    get options() { return this.childNodes; }
    get value() { return this.options[this.selectedIndex]?.value ?? ''; }
    get selectedIndex() { return this.options.findIndex(option => option.selected); }
    set selectedIndex(index) { this.options.forEach((option, position) => { option.selected = position === index; }); }
    cloneNode() { return new SelectSlot([], this.multiple); }
    set innerHTML(value) { this.html = value; this.setOptions(this.multiple ? [0, 1] : [0]); }
    replaceChildren(...items) {
        this.childNodes = items;
        // Native select removal/adoption can auto-select each remaining option as siblings move.
        this.selectedIndex = items.length - 1;
    }
}

function fixture() {
    const values = {
        bootstrap: {schemaVersion: 1, applicationVersion: version, data: updated, fragments: {SLOT: 'remote'}},
        identities: [{name: 'Player'}], history: [{TOURNAMENT: 'Example', matches: []}],
        'rankings-latest': {p: [['Fixture Player', 'ARG', '2000-01-01']], d: {'2026-11-09': [[1, 1000, 0]]}},
        'rankings-2026': {p: [['Fixture Player', 'ARG', '2000-01-01']], d: {'2026-11-02': [[2, 900, 0]]}},
    };
    const texts = Object.fromEntries(Object.entries(values).map(([key, value]) => [key, JSON.stringify(value)]));
    const manifest = {schemaVersion: 1, releaseId: release, sourceVersion: 'c'.repeat(64),
        applicationVersion: version, sourceFrozenAt: '2026-11-14T01:00:00Z', preparedAt: '2026-11-14T02:00:00Z',
        resources: Object.fromEntries(Object.entries(texts).map(([key, text]) => [key,
            {storage: key === 'bootstrap' ? 'd1' : 'asset', bytes: Buffer.byteLength(text), sha256: hash(text),
                parts: [{bytes: Buffer.byteLength(text), sha256: hash(text)}]}]))};
    return {manifest, texts};
}

async function boot({configure = '/', mutate = () => {}, fail = '', corrupt = '', fixed = false, tags = [],
    slotFactory, prepareContext = () => {}} = {}) {
    const f = fixture();
    mutate(f);
    const requests = [];
    const scripts = [];
    const slot = slotFactory ? slotFactory() : new Slot('SLOT', 'baseline', fixed);
    const status = {hidden: true, textContent: '', dataset: {}};
    const document = {
        readyState: 'complete',
        querySelector: selector => ({content: selector.includes('wtarg-api') ? configure : version}),
        getElementById: () => status,
        querySelectorAll: selector => selector.includes('data-wtarg-fragment') ? [slot] : tags,
        documentElement: {hasAttribute: () => false, classList: {remove() {}}},
        head: {appendChild(element) { scripts.push(element.src); element.onload(); }},
        createElement: () => ({}),
    };
    const context = {document, location: {origin: 'http://127.0.0.1:8765'}, console: {warn() {}, error() {}},
        crypto: webcrypto, TextEncoder, TextDecoder, AbortController, URL, setTimeout, clearTimeout,
        __WTARG_GENERATED_DATA__: structuredClone(original),
        async fetch(url) {
            requests.push(url);
            if (url.endsWith('/manifest')) return Response.json(f.manifest);
            const key = url.split('/resources/')[1]?.split('/parts/')[0];
            if (key === fail) return Response.json({error: 'failed'}, {status: 503});
            if (!(key in f.texts)) throw new Error('Unexpected resource URL');
            return Response.json({text: f.texts[key] + (key === corrupt ? 'x' : '')});
        }};
    context.window = context;
    prepareContext(context);
    vm.runInNewContext(source, context);
    await context.__WTARG_APP_READY__;
    return {context, slot, status, requests, scripts};
}

test('disabled read API leaves the complete static baseline and performs no fetch', async () => {
    const result = await boot({configure: ''});
    assert.deepEqual(result.requests, []);
    assert.deepEqual(result.context.WTARG_DATA, original);
    assert.equal(result.slot.childNodes[0].text, 'baseline');
    assert.equal(result.context.WTARG_READ_API, undefined);
});

test('a local preview can open saved current draws and schedules without a live API', async () => {
    const {context} = await boot({configure: ''});
    context.document.baseURI = 'http://127.0.0.1:8765/';
    const key = 'w-itf-fra-2026-001';
    const event = {key, name: 'W50 Example', country: 'FRA', start_date: '2026-11-18',
        end_date: '2026-11-22', types: ['MDS']};
    const draw = {fetched_at: '2026-11-18T12:00:00Z', matches: [], draw: {players: [{name: 'Example'}]}};
    const snapshots = new Map([
        ['/data/live/wtarg/v1/itf-draws.json', {tournaments: [event]}],
        [`/data/live/wtarg/v1/draw-results/itf/${key}/MDS.json`, draw],
        [`/data/live/wtarg/v1/order-of-play/${key}.json`, {name: event.name, days: [{date: event.start_date}]}],
    ]);
    context.Date = class extends Date {
        constructor(...args) { super(...(args.length ? args : ['2026-11-18T12:00:00Z'])); }
    };
    context.fetch = async url => {
        const path = new URL(url).pathname;
        assert.ok(snapshots.has(path));
        return Response.json({saved_at: draw.fetched_at, snapshot: snapshots.get(path)});
    };
    const [available] = await context.readLiveItfDraws();
    assert.equal(available.key, key);
    const result = await context.readLiveDrawResults(available.key, 'MDS');
    assert.equal(result.fetched_at, draw.fetched_at);
    assert.equal(result.draw.players[0].name, 'Example');
    const schedule = await context.readLiveOrderOfPlay(available.key);
    assert.equal(schedule.days[0].date, event.start_date);
});

test('ITF schedule-only editions appear in Draws and ranking reads include recent singles results', async () => {
    const {context} = await boot();
    const key = 'w-itf-fra-2026-001';
    const previous = {key, name: 'W50 Example', country: 'FRA',
        start_date: '2026-11-09', end_date: '2026-11-15', types: ['MDS']};
    const schedule = {name: previous.name, days: []};
    const routes = new Map([
        ['/wtarg/v1/itf-draws', {tournaments: [{...previous, start_date: '2026-11-18', end_date: '2026-11-22',
            types: [], has_order_of_play: true}]}],
        ['/wtarg/v1/itf-draws?rankings=1', {tournaments: [previous]}],
        [`/wtarg/v1/draw-results/itf/${key}/MDS?rankings=1`, {fetched_at: '2026-11-15T12:00:00Z', matches: []}],
        [`/wtarg/v1/order-of-play/${key}`, schedule],
    ]);
    context.Date = class extends Date {
        constructor(...args) { super(...(args.length ? args : ['2026-11-18T12:00:00Z'])); }
    };
    context.fetch = async url => {
        const {pathname, search} = new URL(url);
        return Response.json({snapshot: routes.get(pathname + search)});
    };
    const [available] = await context.readLiveItfDraws();
    assert.equal(available.has_order_of_play, true);
    const [recent] = await context.readLiveDrawCatalogue('itf', {forRankings: true});
    assert.equal(recent.key, key);
    assert.equal(recent.end_date, '2026-11-15');
    const result = await context.readLiveDrawResults(key, 'MDS', false, {forRankings: true});
    assert.equal(result.fetched_at, '2026-11-15T12:00:00Z');
    assert.equal((await context.readLiveOrderOfPlay(key)).name, schedule.name);
});

test('activation applies data, every fragment and identities together while preserving fixed children', async () => {
    const result = await boot({fixed: true});
    assert.equal(result.context.WTARG_READ_API.releaseId, release);
    assert.equal(result.context.WTARG_DATA.tournaments.new.length, 0);
    assert.equal(result.context.__WTA_PLAYER_MAPPING__[0].name, 'Player');
    assert.deepEqual(result.slot.childNodes.map(item => item.text), ['fixed', 'remote']);
    assert.equal(result.status.hidden, true);
    assert.equal(result.status.textContent, '');
});

for (const multiple of [false, true]) {
    test(`activation preserves ${multiple ? 'multiple' : 'single'} select options across DOM adoption`, async () => {
        const result = await boot({slotFactory: () => new SelectSlot([1], multiple)});
        assert.equal(result.context.WTARG_READ_API.releaseId, release);
        assert.deepEqual(result.slot.options.filter(option => option.selected).map(option => option.value),
            multiple ? ['2026', '2025'] : ['2026']);
    });

    test(`rollback restores the prior ${multiple ? 'multiple' : 'single'} select choices`, async () => {
        const selected = multiple ? [0, 2] : [1];
        const result = await boot({slotFactory: () => new SelectSlot(selected, multiple), prepareContext(context) {
            Object.defineProperty(context, '__WTA_PLAYER_MAPPING__', {configurable: true,
                set() { throw new Error('Injected activation failure after fragment adoption'); }});
        }});
        assert.equal(result.context.WTARG_READ_API, undefined);
        assert.deepEqual(result.context.WTARG_DATA, original);
        assert.deepEqual(result.slot.options.filter(option => option.selected).map(option => option.value),
            multiple ? ['2026', '1983'] : ['2025']);
    });
}

test('activation retains an opted-in player selection when replacing the options', async () => {
    const result = await boot({slotFactory: () => {
        const slot = new SelectSlot([1]);
        slot.dataset.wtargPreserveSelection = '';
        return slot;
    }});
    assert.equal(result.context.WTARG_READ_API.releaseId, release);
    assert.equal(result.slot.value, '2025');
});

for (const [name, mutate] of [
    ['incompatible code version', f => { f.manifest.applicationVersion = 'd'.repeat(64); }],
    ['missing required resource', f => { delete f.manifest.resources.history; }],
    ['incorrect size sum', f => { f.manifest.resources.bootstrap.bytes++; }],
    ['invalid part hash', f => { f.manifest.resources.bootstrap.parts[0].sha256 = 'wrong'; }],
    ['excessive resource size', f => { f.manifest.resources.bootstrap.bytes = 33 * 1024 * 1024; }],
    ['wrong storage type', f => { f.manifest.resources.bootstrap.storage = 'asset'; }],
    ['oversized part', f => { f.manifest.resources.bootstrap.parts[0].bytes = 1000001; }],
    ['invalid static backing release', f => { f.manifest.resources.history.assetReleaseId = '../private'; }],
    ['static backing on D1 data', f => { f.manifest.resources.bootstrap.assetReleaseId = 'd'.repeat(64); }],
]) {
    test(`a manifest with ${name} falls back before reading or changing website content`, async () => {
        const result = await boot({mutate});
        assert.equal(result.requests.length, 1);
        assert.equal(result.context.WTARG_READ_API, undefined);
        assert.deepEqual(result.context.WTARG_DATA, original);
        assert.equal(result.slot.childNodes[0].text, 'baseline');
        assert.equal(result.status.hidden, true);
        assert.equal(result.status.textContent, '');
    });
}

test('a corrupt bootstrap cannot partially replace the baseline', async () => {
    const result = await boot({corrupt: 'bootstrap'});
    assert.equal(result.context.WTARG_READ_API, undefined);
    assert.deepEqual(result.context.WTARG_DATA, original);
    assert.equal(result.slot.childNodes[0].text, 'baseline');
});

test('an identity download failure after valid HTML staging leaves all baseline content intact', async () => {
    const result = await boot({fail: 'identities'});
    assert.equal(result.context.WTARG_READ_API, undefined);
    assert.equal(result.context.__WTA_PLAYER_MAPPING__, undefined);
    assert.deepEqual(result.context.WTARG_DATA, original);
    assert.equal(result.slot.childNodes[0].text, 'baseline');
});

test('a slow manifest and identity download share one startup deadline', async () => {
    let now = 0;
    const timeouts = [];
    const result = await boot({tags: [{dataset: {src: 'app.js'}}], prepareContext(context) {
        const fetch = context.fetch;
        context.Date = class extends Date { static now() { return now; } };
        context.setTimeout = (callback, timeout) => {
            timeouts.push(timeout);
            return setTimeout(callback, timeout === 500 ? 0 : timeout);
        };
        context.fetch = (url, options) => {
            if (url.endsWith('/manifest')) now += 1500;
            if (url.includes('/resources/identities/')) {
                return new Promise((_, reject) => {
                    options.signal.addEventListener('abort', () => reject(options.signal.reason), {once: true});
                });
            }
            return fetch(url);
        };
    }});
    assert.deepEqual(timeouts, [2000, 500, 500]);
    assert.deepEqual(result.scripts, ['app.js']);
    assert.equal(result.context.WTARG_READ_API, undefined);
    assert.equal(result.slot.childNodes[0].text, 'baseline');
});

test('an unsafe fragment rejects activation before any DOM mutation', async () => {
    const result = await boot({mutate(f) {
        const value = JSON.parse(f.texts.bootstrap);
        value.fragments.SLOT = '<script>window.injected=true</script>';
        f.texts.bootstrap = JSON.stringify(value);
        const d = f.manifest.resources.bootstrap;
        d.bytes = Buffer.byteLength(f.texts.bootstrap); d.sha256 = hash(f.texts.bootstrap);
        d.parts = [{bytes: d.bytes, sha256: d.sha256}];
    }});
    assert.equal(result.context.WTARG_READ_API, undefined);
    assert.equal(result.slot.childNodes[0].text, 'baseline');
});

test('lazy data uses the accepted release and expands compact ranking rows without executing scripts', async () => {
    const result = await boot();
    await result.context.WTARG_READ_API.loadBundle('data/history_data_bundle.js');
    await result.context.WTARG_READ_API.loadBundle('data/wta_rankings_latest_bundle.js');
    await result.context.WTARG_READ_API.loadBundle('data/wta_rankings_2026_bundle.js');
    assert.equal(result.context.__WTA_HISTORY_DATA__[0].TOURNAMENT, 'Example');
    assert.equal(result.context.__WTA_RANKINGS_LATEST__['2026-11-09'][0].n, 'Fixture Player');
    assert.equal(result.context.__WTA_RANKINGS_2026__['2026-11-02'][0].r, 2);
    assert.equal(result.requests.filter(url => url.endsWith('/manifest')).length, 1);
    assert.ok(result.requests.slice(1).every(url => url.includes(`/releases/${release}/`)));
    assert.deepEqual(result.scripts, []);
});

test('a lazy failure keeps the accepted release and never loads a static data script', async () => {
    const result = await boot({corrupt: 'history'});
    await assert.rejects(result.context.WTARG_READ_API.loadBundle('data/history_data_bundle.js'));
    assert.equal(result.context.WTARG_READ_API.releaseId, release);
    assert.equal(result.context.__WTA_HISTORY_DATA__, undefined);
    assert.deepEqual(result.scripts, []);
    assert.equal(result.status.hidden, true);
    assert.equal(result.status.textContent, '');
    await assert.rejects(result.context.WTARG_READ_API.loadBundle('data/not-allowed.js'));
});

test('updated D1 history and retained static ranking assets keep the same pinned URLs', async () => {
    const result = await boot({mutate(f) {
        f.manifest.resources.history.storage = 'd1';
        f.manifest.resources['rankings-2026'].assetReleaseId = 'd'.repeat(64);
    }});
    assert.equal(result.context.WTARG_READ_API.releaseId, release);
    await result.context.WTARG_READ_API.loadBundle('data/history_data_bundle.js');
    await result.context.WTARG_READ_API.loadBundle('data/wta_rankings_2026_bundle.js');
    assert.equal(result.context.__WTA_HISTORY_DATA__[0].TOURNAMENT, 'Example');
    assert.ok(result.requests.slice(1).every(url => url.includes(`/releases/${release}/`)));
});

test('versioned bundled identities cannot replace an accepted API identity directory', async () => {
    const result = await boot({tags: [{dataset: {src: 'data/player_aliases_wta_itf_bundle.js?v=baseline'}}]});
    assert.equal(result.context.WTARG_READ_API.releaseId, release);
    assert.equal(result.context.__WTA_PLAYER_MAPPING__[0].name, 'Player');
    assert.deepEqual(result.scripts, []);
});
