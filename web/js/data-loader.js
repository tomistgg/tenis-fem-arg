(function loadGeneratedData(global) {
    'use strict';
    const baseline = global.__WTARG_GENERATED_DATA__;
    if (!baseline || baseline.schemaVersion !== 1) {
        console.error('The bundled WTARG page data is invalid.');
        document.documentElement.classList.remove('app-booting');
        global.__WTARG_APP_READY__ = Promise.resolve(false);
        return;
    }
    global.WTARG_DATA = Object.freeze(baseline);
    global.WTARG_BUNDLED_INTEGRITY = baseline.baselineBundles || {};
    delete global.__WTARG_GENERATED_DATA__;
    const HASH = /^[a-f0-9]{64}$/;
    const MAX_BYTES = 32 * 1024 * 1024;
    const meta = name => document.querySelector(`meta[name="${name}"]`)?.content || '';
    const record = value => value !== null && typeof value === 'object' && !Array.isArray(value);

    async function digest(bytes) {
        return Array.from(new Uint8Array(await global.crypto.subtle.digest('SHA-256', bytes)),
            byte => byte.toString(16).padStart(2, '0')).join('');
    }

    async function fetchJson(url, limit, timeout = 20000, checksum = '') {
        const controller = new AbortController();
        const timer = setTimeout(() => controller.abort(), timeout);
        try {
            const response = await fetch(url, {cache: 'no-store', credentials: 'omit',
                redirect: 'error', signal: controller.signal, headers: {Accept: 'application/json'}});
            if (!response.ok || !response.headers.get('content-type')?.includes('application/json')) {
                throw new Error('Saved data could not be downloaded.');
            }
            const reader = response.body.getReader();
            const chunks = [];
            let size = 0;
            while (true) {
                const item = await reader.read();
                if (item.done) break;
                size += item.value.byteLength;
                if (size > limit) {
                    await reader.cancel();
                    throw new Error('Saved data exceeded its size limit.');
                }
                chunks.push(item.value);
            }
            const bytes = new Uint8Array(size);
            let offset = 0;
            for (const chunk of chunks) {
                bytes.set(chunk, offset);
                offset += chunk.byteLength;
            }
            if (checksum && await digest(bytes) !== checksum) throw new Error('Saved data failed verification.');
            return JSON.parse(new TextDecoder('utf-8', {fatal: true}).decode(bytes));
        } finally {
            clearTimeout(timer);
        }
    }

    function validateManifest(manifest, applicationVersion) {
        if (!record(manifest) || manifest.schemaVersion !== 1 || !HASH.test(manifest.releaseId) ||
            !HASH.test(manifest.sourceVersion) || manifest.applicationVersion !== applicationVersion ||
            !Number.isFinite(Date.parse(manifest.sourceFrozenAt)) ||
            !Number.isFinite(Date.parse(manifest.preparedAt)) || !record(manifest.resources)) {
            throw new Error('The saved release is incompatible with this website.');
        }
        const resources = Object.entries(manifest.resources);
        if (!resources.length || resources.length > 64 ||
            !['bootstrap', 'identities', 'history', 'rankings-latest'].every(key => manifest.resources[key])) {
            throw new Error('The saved release is incomplete.');
        }
        for (const [key, resource] of resources) {
            if (!/^(bootstrap|identities|history|rankings-latest|rankings-\d{4})$/.test(key) ||
                !record(resource) || !['d1', 'asset'].includes(resource.storage) ||
                key === 'bootstrap' && resource.storage !== 'd1' ||
                resource.assetReleaseId !== undefined && (resource.storage !== 'asset' || !HASH.test(resource.assetReleaseId)) ||
                !HASH.test(resource.sha256) || !Number.isInteger(resource.bytes) ||
                resource.bytes < 1 || resource.bytes > MAX_BYTES || !Array.isArray(resource.parts) ||
                !resource.parts.length || resource.parts.length > 256) {
                throw new Error('The saved release has an invalid resource.');
            }
            let total = 0;
            for (const part of resource.parts) {
                if (!record(part) || !HASH.test(part.sha256) || !Number.isInteger(part.bytes) ||
                    part.bytes < 1 || part.bytes > 1000000) {
                    throw new Error('The saved release has an invalid part.');
                }
                total += part.bytes;
            }
            if (total !== resource.bytes) throw new Error('Saved resource sizes do not match.');
        }
        return manifest;
    }

    function apiOrigin(config) {
        if (config === '/') return location.origin;
        const parsed = new URL(config);
        const loopback = ['localhost', '127.0.0.1', '[::1]'].includes(parsed.hostname);
        if ((parsed.protocol !== 'https:' && !(parsed.protocol === 'http:' && loopback)) ||
            parsed.username || parsed.password || parsed.search || parsed.hash || parsed.pathname !== '/') {
            throw new Error('The saved-data endpoint is invalid.');
        }
        return parsed.origin;
    }

    const sharedReads = new Map();
    const wtaEntryStorageKey = 'wtarg:wta-entry-lists:v1';
    const validWtaEntries = snapshot => record(snapshot) && Array.isArray(snapshot.models) &&
        Date.parse(snapshot.saved_at) <= Date.now();

    async function keepWtaEntries(live, saved = null) {
        let cached;
        try {
            cached = JSON.parse(global.localStorage.getItem(wtaEntryStorageKey));
        } catch { /* Storage can be disabled. */ }
        const bundled = saved ?? (validWtaEntries(live) ? null :
            await fetchJson(new URL('data/wta-entry-lists.json', document.baseURI), 2 * 1024 * 1024, 3000)
                .catch(() => null));
        const snapshot = [live, cached, bundled].filter(validWtaEntries)
            .sort((a, b) => Date.parse(b.saved_at) - Date.parse(a.saved_at))[0] || null;
        if (snapshot && snapshot.saved_at !== cached?.saved_at) {
            try {
                global.localStorage.setItem(wtaEntryStorageKey, JSON.stringify(snapshot));
            } catch { /* The website copy is also available on first visit. */ }
        }
        return snapshot;
    }

    const savedLiveUrl = path => {
        const url = new URL('data/live' + path, document.baseURI);
        url.pathname += '.json';
        return url;
    };
    const savedLiveCache = 'wtarg-live-data-v1';

    async function readRememberedSnapshot(path) {
        try {
            const cache = await global.caches.open(savedLiveCache);
            return await (await cache.match(savedLiveUrl(path)))?.json();
        } catch {
            return null;
        }
    }

    async function rememberSnapshot(path, snapshot, savedAt = new Date().toISOString()) {
        try {
            const cache = await global.caches.open(savedLiveCache);
            await cache.put(savedLiveUrl(path), new Response(JSON.stringify({saved_at: savedAt, snapshot})));
        } catch { /* The website copy is available without browser storage. */ }
    }

    async function readSavedSnapshot(path, limit, valid) {
        const [remembered, bundled] = await Promise.all([
            readRememberedSnapshot(path), fetchJson(savedLiveUrl(path), limit, 3000).catch(() => null),
        ]);
        const stamp = ({snapshot, saved_at}) =>
            Date.parse(snapshot.fetched_at || snapshot.saved_at || snapshot.date || snapshot.through || saved_at);
        const copies = [remembered, bundled].filter(copy => copy && valid(copy.snapshot));
        const latest = copies.sort((a, b) => stamp(b) - stamp(a))[0];
        if (latest && latest === bundled) await rememberSnapshot(path, latest.snapshot, latest.saved_at);
        return latest?.snapshot || null;
    }

    async function readPublicSnapshot(config, path, limit, valid, saved = null) {
        if (!config) return saved ?? readSavedSnapshot(path, limit, valid);
        const live = await Promise.resolve().then(() => fetchJson(`${apiOrigin(config)}${path}`, limit, 6000))
            .then(response => response?.snapshot).catch(() => null);
        if (!valid(live)) return saved ?? readSavedSnapshot(path, limit, valid);
        if (saved && Date.parse((await saved)?.saved_at) > Date.parse(live.saved_at)) return saved;
        await rememberSnapshot(path, live);
        return live;
    }

    async function readSavedRankingWeeks() {
        try {
            const cache = await global.caches.open(savedLiveCache);
            return {dates: (await cache.keys()).flatMap(({url}) => {
                const match = /\/data\/live\/data\/rankings\/(\d{4}-\d{2}-\d{2})\.json$/.exec(url);
                return match ? [match[1]] : [];
            })};
        } catch {
            return null;
        }
    }

    const validRankingSnapshot = value => Array.isArray(value?.rows) && Number.isFinite(Date.parse(value.date));
    const isCalendarSnapshot = version => value => value?.schema_version === version && Array.isArray(value.items) &&
        Number.isFinite(Date.parse(value.fetched_at));
    const savedFeedChecks = {
        rankings: validRankingSnapshot, calendar: isCalendarSnapshot(2), itfCalendar: isCalendarSnapshot(1),
        itfEntries: value => value?.schema_version === 1 && Array.isArray(value.models),
        bjkc: value => Array.isArray(value?.ties),
    };

    global.readSharedWtaSnapshot = function readSharedWtaSnapshot(resource, {savedOnly = false} = {}) {
        const path = { entries: '/entry-lists', rankings: '/data/rankings', calendar: '/data/wta-calendar',
            itfCalendar: '/wtarg/v1/itf-calendar', itfEntries: '/wtarg/v1/itf-entries',
            itfProfiles: '/wtarg/v1/itf-profiles', bjkc: '/wtarg/v1/bjkc-results', argRankingWeeks: '/wtarg/v1/arg-ranking-weeks',
            rankingWeeks: '/data/rankings/weeks' }[resource] ||
            (/^wtn-scores\/20\d{2}$/.test(resource) ? '/wtarg/v1/' + resource : null) ||
            (/^\d{4}-\d{2}-\d{2}$/.test(resource) ? '/data/rankings/' + resource : null);
        const config = meta('wtarg-api');
        if (!path || !config) return Promise.resolve(null);
        const previous = sharedReads.get(resource);
        if (previous && Date.now() - previous.started < 120000) return savedOnly ? previous.saved : previous.pending;
        const valid = savedFeedChecks[resource] ||
            (/^\d{4}-\d{2}-\d{2}$/.test(resource) ? value => validRankingSnapshot(value) && value.date === resource : null);
        const limit = 2 * 1024 * 1024;
        let saved = null;
        if (resource === 'entries') saved = keepWtaEntries(null);
        if (resource === 'itfEntries') saved = readSavedSnapshot(path, limit, valid);
        let pending;
        if (valid) {
            pending = readPublicSnapshot(config, path, limit, valid, saved);
        } else {
            pending = Promise.resolve().then(() => fetchJson(`${apiOrigin(config)}${path}`, limit, 6000))
                .then(response => record(response?.snapshot) ? response.snapshot : null)
                .catch(() => null);
            if (resource === 'entries') {
                pending = pending.then(async live => validWtaEntries(live) ? keepWtaEntries(live, await saved) : saved);
            }
            if (resource === 'rankingWeeks') pending = pending.then(snapshot => snapshot || readSavedRankingWeeks());
        }
        sharedReads.set(resource, {pending, saved, started: Date.now()});
        return savedOnly ? saved : pending;
    };

    global.readLiveOrderOfPlay = async function readLiveOrderOfPlay(tournament) {
        const config = meta('wtarg-api');
        if (tournament && !/^w-itf-[a-z]{3}-\d{4}-\d{1,6}$/.test(tournament)) return null;
        const path = '/wtarg/v1/order-of-play' + (tournament ? '/' + tournament : '');
        return readPublicSnapshot(config, path, 2 * 1024 * 1024, value => record(value));
    };

    global.readLiveDrawResults = async function readLiveDrawResults(tournament, type, hasLiveWtaDraw = false,
        { forRankings = false } = {}) {
        const config = meta('wtarg-api');
        let path;
        const itf = /^w-itf-[a-z]{3}-\d{4}-\d{1,6}$/.test(tournament);
        if (itf && ['MDS', 'QS'].includes(type)) {
            path = `itf/${tournament}/${type}`;
        } else if (type === 'MDS' || hasLiveWtaDraw && ['QS', 'MDD'].includes(type)) {
            const wta = /^https:\/\/www\.wtatennis\.com\/tournaments\/([1-9]\d{0,9})\/[^/]+\/(\d{4})\/player-list$/.exec(tournament);
            if (wta) path = `wta/${wta[1]}/${wta[2]}${hasLiveWtaDraw ? '/' + type : ''}`;
        }
        if (!path) return null;
        const base = `/wtarg/v1/draw-results/${path}`;
        const rankingQuery = itf && forRankings;
        const valid = value => Array.isArray(value?.matches) && Number.isFinite(Date.parse(value.fetched_at));
        const snapshot = await readPublicSnapshot(config, base + (rankingQuery ? '?rankings=1' : ''), 256 * 1024, valid)
            || (rankingQuery ? await readSavedSnapshot(base, 256 * 1024, valid) : null);
        return snapshot && { ...snapshot, matches: snapshot.matches.filter(match => record(match) &&
            typeof match.winner === 'string' && typeof match.loser === 'string' && typeof match.score === 'string') };
    };

    global.readLiveDrawCatalogue = async function readLiveDrawCatalogue(source, { forRankings = false } = {}) {
        const config = meta('wtarg-api');
        if (!['itf', 'wta'].includes(source)) return null;
        const rankings = forRankings && source === 'itf';
        const base = `/wtarg/v1/${source}-draws`;
        const valid = value => Array.isArray(value?.tournaments);
        const snapshot = await readPublicSnapshot(config, base + (rankings ? '?rankings=1' : ''), 128 * 1024, valid)
            || (rankings ? await readSavedSnapshot(base, 128 * 1024, valid) : null);
        if (snapshot) {
            const key = source === 'itf' ? /^w-itf-[a-z]{3}-\d{4}-\d{1,6}$/ :
                /^https:\/\/www\.wtatennis\.com\/tournaments\/[1-9]\d{0,9}\/[a-z\d-]+\/\d{4}\/player-list$/;
            const types = source === 'itf' ? ['QS', 'MDS'] : ['QS', 'MDS', 'MDD'];
            const lookaheadDays = source === 'wta' ? 4 : 2;
            const today = Date.parse(new Intl.DateTimeFormat('en-CA', {timeZone: 'Europe/Madrid',
                year: 'numeric', month: '2-digit', day: '2-digit'}).format(new Date()) + 'T00:00:00Z');
            return snapshot.tournaments.filter(event => record(event) && key.test(event.key) &&
                typeof event.name === 'string' && typeof event.country === 'string' &&
                /^\d{4}-\d{2}-\d{2}$/.test(event.start_date) && Number.isFinite(Date.parse(event.start_date)) &&
                Date.parse(event.end_date) >= today - (rankings ? 14 : 1) * 86400000 &&
                Date.parse(event.start_date) <= today + lookaheadDays * 86400000 &&
                Array.isArray(event.types) && (event.types.length || source === 'itf' && event.has_order_of_play === true) &&
                event.types.every(type => types.includes(type)));
        }
        return null;
    };
    global.readLiveItfDraws = () => global.readLiveDrawCatalogue('itf');

    global.readLiveScheduleRosters = async function readLiveScheduleRosters(source) {
        const config = meta('wtarg-api');
        if (!config || !['itf', 'wta'].includes(source)) return null;
        const snapshot = await readPublicSnapshot(config, `/wtarg/v1/${source}-schedule`, 256 * 1024,
            value => Array.isArray(value?.rosters) && value.rosters.length <= 256);
        if (snapshot) {
            const key = source === 'itf' ? /^w-itf-[a-z]{3}-\d{4}-\d{1,6}$/ :
                /^https:\/\/www\.wtatennis\.com\/tournaments\/[1-9]\d{0,9}\/[a-z\d-]+\/\d{4}\/player-list$/;
            return snapshot.rosters.filter(draw => record(draw) && key.test(draw.key) &&
                /^\d{4}-\d{2}-\d{2}$/.test(draw.start_date) && Number.isFinite(Date.parse(draw.start_date)) &&
                ['MDS', 'QS'].includes(draw.type) && typeof draw.name === 'string' && typeof draw.complete === 'boolean' &&
                typeof draw.country === 'string' && Array.isArray(draw.players) && draw.players.length <= 256 &&
                draw.players.every(player => record(player) && /^[1-9]\d{0,14}$/.test(player.id) &&
                    typeof player.name === 'string' && player.name.trim()));
        }
        return null;
    };
    global.readLiveItfSchedule = () => global.readLiveScheduleRosters('itf');

    let historyThrough = '';
    const historyEvents = new Map();
    let savedHistory = [];
    let pendingHistoryUpdates;
    const historyPath = '/wtarg/v1/match-history';
    const validHistoryBackup = value => Number.isFinite(Date.parse(value?.through)) && Array.isArray(value?.events) &&
        value.events.every(event => typeof event?.scope === 'string' && Array.isArray(event.rows));

    const historyRows = rows => rows.filter(row => record(row) && ['WTA', 'ITF'].includes(row.MATCH_TYPE) &&
        typeof row._matchId === 'string' && typeof row.TOURNAMENT_ID === 'string' &&
        /^\d{4}-\d{2}-\d{2}$/.test(row.DATE) && typeof row.SCORE === 'string' &&
        (row._winnerCountry === 'ARG' || row._loserCountry === 'ARG' ||
            row.MATCH_TYPE === 'WTA' && row.TOURNAMENT_ID === '2084' && row.DRAW === 'M'));

    async function restoreSavedHistory() {
        const snapshot = await readSavedSnapshot(historyPath, 16 * 1024 * 1024, validHistoryBackup);
        if (!snapshot) return;
        for (const {scope, rows} of snapshot.events) {
            historyEvents.set(scope, {serialized: JSON.stringify(rows), rows: historyRows(rows)});
        }
        savedHistory = [...historyEvents.values()].flatMap(event => event.rows);
        historyThrough = snapshot.through;
    }

    async function readHistoryUpdates(origin) {
        // A small overlap also covers an edition changing while older pages are loading.
        const since = historyThrough ? new Date(Date.parse(historyThrough) - 120000).toISOString() : '1900-01-01T00:00:00.000Z';
        const changes = new Map();
        let through = '', after = '';
        do {
            const query = new URLSearchParams({ updatedSince: since, through, after });
            const page = await fetchJson(`${origin}${historyPath}?${query}`, 1500000, 6000);
            if (!Array.isArray(page?.events)) {
                if (!historyThrough && !after && Array.isArray(page?.rows)) return null;
                throw new Error('Invalid match history updates.');
            }
            if (typeof page.through !== 'string' || new Date(page.through).toISOString() !== page.through ||
                page.through < historyThrough || through && page.through !== through ||
                page.next !== null && (typeof page.next !== 'string' || page.next <= after)) {
                throw new Error('Invalid match history cursor.');
            }
            for (const event of page.events) {
                if (typeof event?.scope !== 'string' || !Array.isArray(event.rows)) throw new Error('Invalid match history edition.');
                const serialized = JSON.stringify(event.rows);
                if (historyEvents.get(event.scope)?.serialized !== serialized) {
                    changes.set(event.scope, { serialized, rows: historyRows(event.rows) });
                }
            }
            through = page.through;
            after = page.next;
        } while (after);
        if (changes.size) {
            for (const [scope, event] of changes) historyEvents.set(scope, event);
            savedHistory = [...historyEvents.values()].flatMap(event => event.rows);
            await rememberSnapshot(historyPath,
                {through, events: [...historyEvents].map(([scope, event]) => ({scope, rows: event.rows}))});
        }
        historyThrough = through;
        return savedHistory;
    }

    global.readLiveMatchHistory = async function readLiveMatchHistory() {
        const config = meta('wtarg-api');
        if (!config) {
            if (!historyThrough) await restoreSavedHistory();
            return historyThrough ? savedHistory : null;
        }
        const bjkc = global.readSharedWtaSnapshot('bjkc');
        try {
            const origin = apiOrigin(config);
            pendingHistoryUpdates ||= (async () => {
                if (!historyThrough) await restoreSavedHistory();
                const first = !historyThrough;
                const saved = await readHistoryUpdates(origin);
                // New visitors share cached archive pages through midnight and then load today's changes.
                return first && saved ? readHistoryUpdates(origin).catch(() => saved) : saved;
            })().finally(() => { pendingHistoryUpdates = null; });
            const saved = await pendingHistoryUpdates.catch(error => {
                if (!historyThrough) throw error;
                return savedHistory;
            });
            const rows = saved ? [...saved] : [];
            if (!saved) {
                // Older Workers still expose the original start-date pagination.
                const frozen = Date.parse(global.WTARG_READ_API?.manifest?.sourceFrozenAt);
                const since = Number.isFinite(frozen) ? new Date(frozen - 60 * 86400000).toISOString().slice(0, 10) : '';
                let after = '';
                do {
                    const query = new URLSearchParams({ since, after });
                    const response = await fetchJson(`${origin}/wtarg/v1/match-history?${query}`, 1100000, 6000);
                    if (!Array.isArray(response?.rows) || response.next !== null &&
                        (typeof response.next !== 'string' || response.next <= after)) return null;
                    rows.push(...historyRows(response.rows));
                    after = response.next;
                } while (after);
            }
            const cup = await bjkc;
            for (const tie of cup?.ties || []) for (const match of tie.matches || []) {
                if (!match.score || !match.players?.length || !match.opponents?.length) continue;
                const arg = match.result === 'W';
                const winner = arg ? match.players : match.opponents, loser = arg ? match.opponents : match.players;
                const score = arg ? match.score : match.score.replace(/(\d+)-(\d+)/g, '$2-$1');
                rows.push({ MATCH_TYPE: 'Fed/BJK Cup', CATEGORY: 'Fed/BJK Cup', TOURNAMENT: tie.title,
                    TOURNAMENT_ID: tie.key, DATE: tie.date, ROUND: '', DRAW: match.players.length === 2 ? 'D' : 'M',
                    SURFACE: tie.surface, TOURNAMENT_COUNTRY: tie.venueCountry, SCORE: score, _matchId: match.id,
                    _winnerName: winner.map(player => player.name).join(' / '), _winnerCountry: winner[0].country,
                    _winnerId: winner[0].id, _loserName: loser.map(player => player.name).join(' / '),
                    _loserCountry: loser[0].country, _loserId: loser[0].id, _resultStatusDesc: match.status });
            }
            return rows;
        } catch {
            return savedHistory.length ? savedHistory : null;
        }
    };

    function releaseReader(origin, manifest) {
        const pending = new Map();
        const waiting = [];
        let active = 0;
        async function boundedFetch(url, limit, deadline) {
            if (active >= 4) await new Promise(resolve => waiting.push(resolve));
            else active++;
            try {
                const remaining = deadline - Date.now();
                if (remaining <= 0) throw new Error('Saved data took too long to load.');
                return await fetchJson(url, limit, Math.min(20000, remaining));
            } finally {
                if (waiting.length) waiting.shift()();
                else active--;
            }
        }
        async function loadResource(key, deadline) {
            const descriptor = manifest.resources[key];
            if (!descriptor) throw new Error('This release does not contain the requested data.');
            const parts = new Array(descriptor.parts.length);
            let next = 0;
            await Promise.all(Array.from({length: Math.min(4, parts.length)}, async () => {
                while (next < parts.length) {
                    const index = next++;
                    const expected = descriptor.parts[index];
                    const url = `${origin}/wtarg/v1/releases/${manifest.releaseId}/resources/${key}/parts/${index}`;
                    const payload = await boundedFetch(url, expected.bytes * 6 + 128, deadline);
                    if (!record(payload) || typeof payload.text !== 'string') {
                        throw new Error('A saved-data part is invalid.');
                    }
                    const bytes = new TextEncoder().encode(payload.text);
                    if (bytes.length !== expected.bytes || await digest(bytes) !== expected.sha256) {
                        throw new Error('A saved-data part failed its integrity check.');
                    }
                    parts[index] = payload.text;
                }
            }));
            const text = parts.join('');
            const bytes = new TextEncoder().encode(text);
            if (bytes.length !== descriptor.bytes || await digest(bytes) !== descriptor.sha256) {
                throw new Error('Saved data failed its integrity check.');
            }
            return JSON.parse(text);
        }
        return (key, deadline = Date.now() + 60000) => {
            if (!pending.has(key)) {
                pending.set(key, loadResource(key, deadline).catch(error => {
                    pending.delete(key);
                    throw error;
                }));
            }
            return pending.get(key);
        };
    }

    function selectionIndices(element) {
        return element.tagName === 'SELECT' ? Array.from(element.options)
            .flatMap((option, index) => option.selected ? [index] : []) : null;
    }

    function restoreSelection(element, indices) {
        if (indices === null) return;
        element.selectedIndex = -1;
        for (const index of indices) element.options[index].selected = true;
    }

    function stageBootstrap(payload, applicationVersion) {
        if (!record(payload) || payload.schemaVersion !== 1 || payload.applicationVersion !== applicationVersion ||
            !record(payload.data) || payload.data.schemaVersion !== 1 || !record(payload.fragments) ||
            Object.keys(payload.data).sort().join('|') !== Object.keys(baseline).sort().join('|')) {
            throw new Error('The saved website data is incompatible.');
        }
        for (const key of Object.keys(baseline)) {
            if (Array.isArray(payload.data[key]) !== Array.isArray(baseline[key]) ||
                typeof payload.data[key] !== typeof baseline[key] ||
                record(baseline[key]) && !record(payload.data[key]) ||
                baseline[key] === null && payload.data[key] !== null) {
                throw new Error('The saved website data has an invalid field.');
            }
        }
        const slots = Array.from(document.querySelectorAll('[data-wtarg-fragment]'));
        const keys = slots.map(slot => slot.dataset.wtargFragment);
        if (new Set(keys).size !== keys.length ||
            keys.sort().join('|') !== Object.keys(payload.fragments).sort().join('|')) {
            throw new Error('The saved website sections are incompatible.');
        }
        return slots.map(slot => {
            const html = payload.fragments[slot.dataset.wtargFragment];
            if (typeof html !== 'string') throw new Error('A saved website section is invalid.');
            const staged = slot.cloneNode(false);
            staged.innerHTML = html;
            if (staged.querySelector('script,iframe,object,embed,base,link,meta,style,form') ||
                Array.from(staged.querySelectorAll('*')).some(element => Array.from(element.attributes).some(attr =>
                    /^on/i.test(attr.name) || /^(?:href|src|action|xlink:href)$/i.test(attr.name) &&
                    /^\s*(?:javascript|vbscript|data):/i.test(attr.value)))) {
                throw new Error('A saved website section contains unsafe markup.');
            }
            const fixed = Array.from(slot.children).filter(child => child.hasAttribute('data-wtarg-static'));
            staged.prepend(...fixed.map(child => child.cloneNode(true)));
            return {slot, children: Array.from(staged.childNodes), previous: Array.from(slot.childNodes),
                selection: selectionIndices(staged), previousSelection: selectionIndices(slot)};
        });
    }

    function expandRankings(compact) {
        if (!record(compact) || !Array.isArray(compact.p) || !record(compact.d)) {
            throw new Error('Saved rankings are incompatible.');
        }
        const expanded = {};
        for (const [date, rows] of Object.entries(compact.d)) {
            if (!/^\d{4}-\d{2}-\d{2}$/.test(date) || !Array.isArray(rows)) {
                throw new Error('A saved ranking week is invalid.');
            }
            expanded[date] = rows.map(row => {
                const player = Array.isArray(row) && compact.p[row[2]];
                if (!Array.isArray(row) || row.length !== 3 || !Number.isInteger(row[2]) ||
                    !Array.isArray(player) || player.length !== 3) {
                    throw new Error('A saved ranking player is invalid.');
                }
                return {r: row[0], pts: row[1], n: player[0], c: player[1], d: player[2]};
            });
        }
        return expanded;
    }

    async function activateRemote(config) {
        const startupTimeout = 2000;
        const deadline = Date.now() + startupTimeout;
        const origin = apiOrigin(config);
        const applicationVersion = meta('wtarg-application-version');
        if (!HASH.test(applicationVersion)) throw new Error('The website code version is missing.');
        const manifest = validateManifest(
            await fetchJson(`${origin}/wtarg/v1/manifest`, 256 * 1024, startupTimeout), applicationVersion);
        const read = releaseReader(origin, manifest);
        const bundled = manifest.resources.bootstrap.sha256 === meta('wtarg-bootstrap-sha256');
        const [payload, identities] = await Promise.all([
            bundled ? null : read('bootstrap', deadline), read('identities', deadline),
        ]);
        const staged = bundled ? [] : stageBootstrap(payload, applicationVersion);
        const data = bundled ? baseline : payload.data;
        for (const year of Object.keys(data.rankingsDatesIndex || {})) {
            if (!/^\d{4}$/.test(year) || !manifest.resources[`rankings-${year}`]) {
                throw new Error('A saved ranking archive is missing.');
            }
        }
        if (!Array.isArray(identities)) throw new Error('Saved player identities are invalid.');
        const reader = Object.freeze({releaseId: manifest.releaseId, manifest,
            async loadPointsArchive() {
                const asset = manifest.rankingAssets;
                if (!asset || !HASH.test(asset.bundleId)
                        || !/^https:\/\/[a-f0-9]{8,40}\.[a-z0-9-]+\.pages\.dev$/.test(asset.origin)) {
                    throw new Error('The saved singles archive location is invalid.');
                }
                const bundle = await fetchJson(`${asset.origin}/manifest.json`, 1900000, 20000, asset.bundleId);
                const descriptor = bundle.points?.['points-archive.json'];
                if (!descriptor || !HASH.test(descriptor.sha256) || !Number.isInteger(descriptor.bytes)
                        || descriptor.bytes < 1 || descriptor.bytes > MAX_BYTES) {
                    throw new Error('The saved singles archive is missing.');
                }
                return fetchJson(`${asset.origin}/points-archive.json`, descriptor.bytes, 30000, descriptor.sha256);
            },
            async loadBundle(file) {
                let resource, name;
                if (file === 'data/history_data_bundle.js') {
                    resource = 'history'; name = '__WTA_HISTORY_DATA__';
                } else if (file === 'data/wta_rankings_latest_bundle.js') {
                    resource = 'rankings-latest'; name = '__WTA_RANKINGS_LATEST__';
                } else {
                    const match = /^data\/wta_rankings_(\d{4})_bundle\.js$/.exec(file);
                    if (!match) throw new Error('Unknown saved-data bundle.');
                    resource = `rankings-${match[1]}`; name = `__WTA_RANKINGS_${match[1]}__`;
                }
                const value = await read(resource);
                if (resource === 'history' && !Array.isArray(value)) {
                    throw new Error('The saved bundle is incompatible.');
                }
                global[name] = resource === 'history' ? value : expandRankings(value);
            }});
        try {
            for (const item of staged) {
                const currentValue = item.slot.dataset.wtargPreserveSelection === undefined ? null : item.slot.value;
                item.slot.replaceChildren(...item.children);
                const currentIndex = currentValue === null ? -1 :
                    Array.from(item.slot.options).findIndex(option => option.value === currentValue);
                restoreSelection(item.slot, currentIndex === -1 ? item.selection : [currentIndex]);
            }
            global.WTARG_DATA = Object.freeze({ ...data, manualTournaments: baseline.manualTournaments });
            global.__WTA_PLAYER_MAPPING__ = identities;
            global.WTARG_READ_API = reader;
        } catch (error) {
            for (const item of staged) {
                item.slot.replaceChildren(...item.previous);
                restoreSelection(item.slot, item.previousSelection);
            }
            global.WTARG_DATA = Object.freeze(baseline);
            delete global.__WTA_PLAYER_MAPPING__;
            delete global.WTARG_READ_API;
            throw error;
        }
    }

    function loadScript(source, integrity) {
        return new Promise((resolve, reject) => {
            const script = document.createElement('script');
            script.async = false;
            script.src = source;
            if (integrity) {
                script.integrity = integrity;
                script.crossOrigin = 'anonymous';
            }
            script.onload = resolve;
            script.onerror = () => reject(new Error('Website code could not be loaded.'));
            document.head.appendChild(script);
        });
    }

    async function start() {
        const config = meta('wtarg-api');
        if (document.documentElement.hasAttribute('data-entry-route')) {
            void global.readSharedWtaSnapshot('entries');
            void global.readSharedWtaSnapshot('itfEntries');
        }
        if (config) {
            try {
                await activateRemote(config);
            } catch (error) {
                console.warn('Saved-data release was not activated:', error);
            }
        }
        const scripts = [];
        for (const tag of document.querySelectorAll('script[type="application/wtarg-script"]')) {
            const source = tag.dataset.src;
            if (global.WTARG_READ_API && source.split('?')[0] === 'data/player_aliases_wta_itf_bundle.js') continue;
            scripts.push(loadScript(source, tag.dataset.integrity));
        }
        // Fetch scripts together while preserving their dependency order during execution.
        const results = await Promise.allSettled(scripts);
        const failed = results.find(result => result.status === 'rejected');
        if (failed) throw failed.reason;
        global.renderHistoryTable?.();
    }
    global.__WTARG_APP_READY__ = new Promise(resolve => {
        if (document.readyState === 'loading') document.addEventListener('DOMContentLoaded', resolve, {once: true});
        else resolve();
    }).then(start).catch(error => {
        console.error('WTARG could not initialize:', error);
        document.documentElement.classList.remove('app-booting');
        throw error;
    });
})(window);
