(function coordinateRefresh(global) {
    'use strict';
    const ACTIVE = new Set(['queued', 'collecting', 'publishing']);
    const STATES = new Set(['idle', 'queued', 'collecting', 'publishing', 'complete', 'failed', 'partial']);
    const HASH = /^[a-f0-9]{64}$/;
    const meta = name => document.querySelector(`meta[name="${name}"]`)?.content || '';

    function apiOrigin(config) {
        if (config === '/') return location.origin;
        const value = new URL(config);
        const local = ['localhost', '127.0.0.1', '[::1]'].includes(value.hostname);
        if ((value.protocol !== 'https:' && !(value.protocol === 'http:' && local)) ||
            value.username || value.password || value.pathname !== '/' || value.search || value.hash) {
            throw new Error('Invalid refresh endpoint.');
        }
        return value.origin;
    }

    function validateState(value) {
        const text = item => typeof item === 'string' && item.length <= 2000;
        if (!value || typeof value !== 'object' || Array.isArray(value) || typeof value.enabled !== 'boolean' ||
            !STATES.has(value.state) || !text(value.progress) ||
            !['nextRefreshAt', 'nextCollectionAt', 'serverNow'].every(key =>
                Number.isSafeInteger(value[key]) && value[key] >= 0) ||
            value.jobId !== null && (typeof value.jobId !== 'string' || value.jobId.length > 128) ||
            value.currentReleaseId !== null && !HASH.test(value.currentReleaseId) ||
            value.lastSuccessAt !== null && (typeof value.lastSuccessAt !== 'string' ||
                !Number.isFinite(Date.parse(value.lastSuccessAt))) ||
            value.error !== null && !text(value.error)) {
            throw new Error('Invalid refresh status.');
        }
        return value;
    }

    async function readJson(origin, path, method = 'GET', limit = 65536) {
        const controller = new AbortController();
        const timer = setTimeout(() => controller.abort(), 20000);
        try {
            const response = await fetch(origin + path, {method, credentials: 'omit', cache: 'no-store',
                redirect: 'error', signal: controller.signal, headers: {Accept: 'application/json'}});
            if (![200, 202, 429].includes(response.status) ||
                !response.headers.get('content-type')?.includes('application/json')) {
                throw new Error('Refresh request failed.');
            }
            const reader = response.body.getReader();
            const chunks = [];
            let size = 0;
            while (true) {
                const {done, value} = await reader.read();
                if (done) break;
                size += value.byteLength;
                if (size > limit) {
                    await reader.cancel();
                    throw new Error('Refresh response is too large.');
                }
                chunks.push(value);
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

    function initialize() {
        const config = meta('wtarg-api');
        const menu = document.getElementById('wtarg-refresh-menu');
        const button = document.getElementById('wtarg-refresh-button');
        const progress = document.getElementById('wtarg-refresh-status');
        if (!config || !menu || !button || !progress) return;
        let origin;
        try { origin = apiOrigin(config); }
        catch { return; }
        menu.hidden = false;
        let state = null, busy = false, requested = false, observedActive = false, reloading = false;
        let serverOffset = 0, pollTimer, tickTimer;
        const reloads = new Set();
        const visible = () => document.visibilityState !== 'hidden';
        const message = (text, phase) => {
            progress.hidden = !text;
            progress.textContent = text;
            progress.dataset.state = phase;
        };
        const remaining = () => Math.max(0, (state?.nextRefreshAt || 0) - (Date.now() + serverOffset));

        function render() {
            const seconds = Math.ceil(remaining() / 1000);
            button.disabled = busy || reloading || state?.enabled === false || ACTIVE.has(state?.state) || seconds > 0;
            button.textContent = reloading ? 'Loading update…' : busy ? 'Checking…' :
                state?.state === 'queued' ? 'Update queued' : ACTIVE.has(state?.state) ? 'Updating…' :
                    seconds ? `Refresh (${Math.floor(seconds / 60)}:${String(seconds % 60).padStart(2, '0')})` : 'Refresh data';
        }

        function scheduleTick() {
            clearTimeout(tickTimer);
            if (visible() && remaining() > 0) tickTimer = setTimeout(() => {
                render();
                scheduleTick();
            }, 1000);
        }

        function schedulePoll() {
            clearTimeout(pollTimer);
            if (!reloading && visible() && ACTIVE.has(state?.state)) {
                pollTimer = setTimeout(() => refreshStatus(), 15000);
            }
        }

        function showState() {
            if (!state.enabled) {
                message('Data collection is not enabled yet. The current saved data is still available.', 'disabled');
                return;
            }
            let text;
            if (state.state === 'queued') {
                const due = state.nextCollectionAt > Date.now() + serverOffset ?
                    ` Next collection: ${new Date(state.nextCollectionAt).toLocaleString()}.` : '';
                text = `Update queued; waiting for the collector.${due} ITF data is collected every two hours.`;
            } else if (state.state === 'collecting') text = 'Updating data…';
            else if (state.state === 'publishing') text = 'Saving the update…';
            else if (state.state === 'complete') text = 'Update finished.';
            else if (state.state === 'partial') text = 'Update finished with some unavailable sources.';
            else if (state.state === 'failed') text = 'Update failed. The previous saved data is still shown.';
            else text = 'ITF data is collected every two hours.';
            if (state.progress) text += ' ' + state.progress;
            if (state.error) text += ' ' + state.error;
            message(text, state.state);
        }

        async function loadAcceptedUpdate() {
            if (!['complete', 'partial'].includes(state.state) || !(requested || observedActive) ||
                !state.currentReleaseId || state.currentReleaseId === global.WTARG_READ_API?.releaseId) return;
            const manifest = await readJson(origin, '/wtarg/v1/manifest', 'GET', 256 * 1024);
            const applicationVersion = meta('wtarg-application-version');
            if (manifest?.schemaVersion !== 1 || !HASH.test(manifest.releaseId) || !HASH.test(applicationVersion) ||
                manifest.applicationVersion !== applicationVersion) {
                message('The data update needs a newer website version. Reload after the website is updated.', 'error');
                return;
            }
            if (manifest.releaseId === global.WTARG_READ_API?.releaseId) return;
            const key = 'wtarg:refresh-reloaded:' + manifest.releaseId;
            let attempted = reloads.has(key);
            try { attempted ||= global.sessionStorage.getItem(key) === '1'; }
            catch { /* Browser storage is optional; initial completed jobs never trigger a reload. */ }
            if (attempted) return;
            reloads.add(key);
            try { global.sessionStorage.setItem(key, '1'); } catch { /* The in-page guard remains active. */ }
            try { global.syncUrlStateForTab?.(); } catch { /* Keep the existing URL when optional filter sync fails. */ }
            reloading = true;
            message('Update finished. Loading the saved data…', 'complete');
            render();
            global.location.reload();
        }

        async function request(method) {
            if (busy || reloading) return;
            busy = true;
            clearTimeout(pollTimer);
            render();
            try {
                state = validateState(await readJson(origin,
                    method === 'POST' ? '/wtarg/v1/refresh' : '/wtarg/v1/status', method));
                serverOffset = state.serverNow - Date.now();
                observedActive ||= ACTIVE.has(state.state);
                showState();
                try { await loadAcceptedUpdate(); }
                catch { message('The update finished, but its saved data could not be checked. Reload to retry.', 'error'); }
                if (!ACTIVE.has(state.state)) { requested = false; observedActive = false; }
            } catch {
                message(method === 'POST' ? 'Refresh could not be requested. The current data is still shown.' :
                    'Refresh status is unavailable. The current data is still shown.', 'error');
            } finally {
                busy = false;
                render();
                scheduleTick();
                schedulePoll();
            }
        }

        function refreshStatus() {
            if (visible()) return request('GET');
        }
        button.addEventListener('click', () => {
            if (button.disabled || busy) return;
            requested = true;
            message('Requesting an update…', 'queued');
            void request('POST');
        });
        document.addEventListener('visibilitychange', () => {
            if (visible()) { render(); scheduleTick(); void refreshStatus(); }
            else { clearTimeout(pollTimer); clearTimeout(tickTimer); }
        });
        global.addEventListener('focus', () => { void refreshStatus(); });
        global.addEventListener('pagehide', () => { clearTimeout(pollTimer); clearTimeout(tickTimer); });
        render();
        void refreshStatus();
    }

    Promise.resolve(global.__WTARG_APP_READY__).then(initialize).catch(() => {});
})(window);
