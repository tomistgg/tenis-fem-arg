(function loadGeneratedData(global) {
    'use strict';
    const baseline = global.__WTARG_GENERATED_DATA__;
    if (!baseline || baseline.schemaVersion !== 1) {
        const element = document.getElementById('wtarg-data-status');
        if (element) {
            element.hidden = false;
            element.textContent = 'The saved page could not be verified. Reload to try again.';
            element.dataset.state = 'error';
        }
        document.documentElement.classList.remove('app-booting');
        global.__WTARG_APP_READY__ = Promise.resolve(false);
        return;
    }
    global.WTARG_DATA = Object.freeze(baseline);
    delete global.__WTARG_GENERATED_DATA__;
    const HASH = /^[a-f0-9]{64}$/;
    const MAX_BYTES = 32 * 1024 * 1024;
    const meta = name => document.querySelector(`meta[name="${name}"]`)?.content || '';
    const status = (message, state) => {
        const element = document.getElementById('wtarg-data-status');
        if (!element) return;
        element.hidden = !message;
        element.textContent = message;
        element.dataset.state = state;
    };
    const record = value => value !== null && typeof value === 'object' && !Array.isArray(value);

    async function digest(bytes) {
        return Array.from(new Uint8Array(await global.crypto.subtle.digest('SHA-256', bytes)),
            byte => byte.toString(16).padStart(2, '0')).join('');
    }

    async function fetchJson(url, limit, timeout = 20000) {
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

    function releaseReader(origin, manifest) {
        const pending = new Map();
        const waiting = [];
        let active = 0;
        async function boundedFetch(url, limit, timeout) {
            if (active >= 4) await new Promise(resolve => waiting.push(resolve));
            else active++;
            try {
                return await fetchJson(url, limit, timeout);
            } finally {
                if (waiting.length) waiting.shift()();
                else active--;
            }
        }
        async function loadResource(key) {
            const descriptor = manifest.resources[key];
            if (!descriptor) throw new Error('This release does not contain the requested data.');
            const parts = new Array(descriptor.parts.length);
            const deadline = Date.now() + 60000;
            let next = 0;
            await Promise.all(Array.from({length: Math.min(4, parts.length)}, async () => {
                while (next < parts.length) {
                    const index = next++;
                    const expected = descriptor.parts[index];
                    const remaining = deadline - Date.now();
                    if (remaining <= 0) throw new Error('Saved data took too long to load.');
                    const url = `${origin}/wtarg/v1/releases/${manifest.releaseId}/resources/${key}/parts/${index}`;
                    const payload = await boundedFetch(url, expected.bytes * 6 + 128, Math.min(20000, remaining));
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
        return key => {
            if (!pending.has(key)) {
                pending.set(key, loadResource(key).catch(error => {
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
        const origin = apiOrigin(config);
        const applicationVersion = meta('wtarg-application-version');
        if (!HASH.test(applicationVersion)) throw new Error('The website code version is missing.');
        const manifest = validateManifest(await fetchJson(`${origin}/wtarg/v1/manifest`, 256 * 1024), applicationVersion);
        const read = releaseReader(origin, manifest);
        const payload = await read('bootstrap');
        for (const year of Object.keys(payload.data?.rankingsDatesIndex || {})) {
            if (!/^\d{4}$/.test(year) || !manifest.resources[`rankings-${year}`]) {
                throw new Error('A saved ranking archive is missing.');
            }
        }
        const staged = stageBootstrap(payload, applicationVersion);
        const identities = await read('identities');
        if (!Array.isArray(identities)) throw new Error('Saved player identities are invalid.');
        const reader = Object.freeze({releaseId: manifest.releaseId, manifest,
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
                try {
                    const value = await read(resource);
                    if (resource === 'history' && !Array.isArray(value)) {
                        throw new Error('The saved bundle is incompatible.');
                    }
                    global[name] = resource === 'history' ? value : expandRankings(value);
                } catch (error) {
                    status('Some saved data could not be loaded. Reload to retry.', 'error');
                    throw error;
                }
            }});
        try {
            for (const item of staged) {
                item.slot.replaceChildren(...item.children);
                restoreSelection(item.slot, item.selection);
            }
            global.WTARG_DATA = Object.freeze(payload.data);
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
        const old = Date.now() - Date.parse(manifest.sourceFrozenAt) > 2 * 60 * 60 * 1000;
        const saved = new Date(manifest.sourceFrozenAt).toLocaleString();
        status(`Saved data loaded. Snapshot: ${saved}.${old ? ' This snapshot is over two hours old.' : ''}`,
            old ? 'stale' : 'ready');
    }

    function loadScript(source, integrity) {
        return new Promise((resolve, reject) => {
            const script = document.createElement('script');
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
        if (config) {
            status('Loading saved data…', 'loading');
            try {
                await activateRemote(config);
            } catch (error) {
                console.warn('Saved-data release was not activated:', error);
                status('Saved data could not be loaded. Showing the bundled snapshot.', 'error');
            }
        }
        for (const tag of document.querySelectorAll('script[type="application/wtarg-script"]')) {
            const source = tag.dataset.src;
            if (global.WTARG_READ_API && source.split('?')[0] === 'data/player_aliases_wta_itf_bundle.js') continue;
            await loadScript(source, tag.dataset.integrity);
        }
        global.renderHistoryTable?.();
    }
    global.__WTARG_APP_READY__ = new Promise(resolve => {
        if (document.readyState === 'loading') document.addEventListener('DOMContentLoaded', resolve, {once: true});
        else resolve();
    }).then(start).catch(error => {
        status('Website code could not be loaded. Reload to retry.', 'error');
        document.documentElement.classList.remove('app-booting');
        throw error;
    });
})(window);
