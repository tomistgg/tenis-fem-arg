(function coordinateRefresh(global) {
    'use strict';
    const ACTIVE = new Set(['collecting', 'publishing']);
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
            value.currentReleaseId !== null &&
                (typeof value.currentReleaseId !== 'string' || !HASH.test(value.currentReleaseId)) ||
            value.error !== null && !text(value.error)) {
            throw new Error('Invalid refresh status.');
        }
        return value;
    }

    async function readJson(origin, path, limit = 65536) {
        const controller = new AbortController();
        const timer = setTimeout(() => controller.abort(), 20000);
        try {
            const response = await fetch(origin + path, {method: 'GET', credentials: 'omit', cache: 'no-store',
                redirect: 'error', signal: controller.signal, headers: {Accept: 'application/json'}});
            if (!response.ok || !response.headers.get('content-type')?.includes('application/json')) {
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
        const progress = document.getElementById('wtarg-refresh-status');
        if (!config || !progress) return;
        let origin;
        try { origin = apiOrigin(config); }
        catch { return; }
        let state = null, busy = false, observedActive = false, reloading = false;
        let pollTimer;
        const reloads = new Set();
        const visible = () => document.visibilityState !== 'hidden';
        const message = (text, phase) => {
            progress.hidden = !text;
            progress.textContent = text;
            progress.dataset.state = phase;
        };

        function schedulePoll() {
            clearTimeout(pollTimer);
            if (!reloading && visible()) {
                pollTimer = setTimeout(refreshStatus, ACTIVE.has(state?.state) ? 15000 : 300000);
            }
        }

        function showState() {
            if (!state.enabled) {
                message('Data collection is not enabled yet. The current saved data is still available.', 'disabled');
                return;
            }
            if (state.state === 'idle' || state.state === 'queued') {
                message('', state.state);
                return;
            }
            let text;
            if (state.state === 'collecting') text = 'Updating data…';
            else if (state.state === 'publishing') text = 'Saving the update…';
            else if (state.state === 'complete') text = 'Update finished.';
            else if (state.state === 'partial') text = 'Update finished with some unavailable sources.';
            else text = 'Update failed. The previous saved data is still shown.';
            if (state.progress) text += ' ' + state.progress;
            if (state.error) text += ' ' + state.error;
            message(text, state.state);
        }

        async function loadAcceptedUpdate() {
            const loaded = global.WTARG_READ_API?.releaseId;
            if (!state.currentReleaseId || state.currentReleaseId === loaded) return;
            if (!loaded && !(observedActive && ['complete', 'partial'].includes(state.state))) return;
            const manifest = await readJson(origin, '/wtarg/v1/manifest', 256 * 1024);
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
            catch { /* Browser storage is optional. */ }
            if (attempted) return;
            reloads.add(key);
            try { global.sessionStorage.setItem(key, '1'); } catch { /* The in-page guard remains active. */ }
            try { global.syncUrlStateForTab?.(); } catch { /* Keep the existing URL when optional filter sync fails. */ }
            reloading = true;
            message('Update finished. Loading the saved data…', 'complete');
            global.location.reload();
        }

        async function refreshStatus() {
            if (!visible() || busy || reloading) return;
            busy = true;
            clearTimeout(pollTimer);
            try {
                state = validateState(await readJson(origin, '/wtarg/v1/status'));
                observedActive ||= ACTIVE.has(state.state);
                showState();
                try { await loadAcceptedUpdate(); }
                catch { message('The update finished, but its saved data could not be checked. Reload to retry.', 'error'); }
                if (!ACTIVE.has(state.state)) observedActive = false;
            } catch {
                message('Update status is unavailable. The current data is still shown.', 'error');
            } finally {
                busy = false;
                schedulePoll();
            }
        }

        document.addEventListener('visibilitychange', () => {
            if (visible()) void refreshStatus();
            else clearTimeout(pollTimer);
        });
        global.addEventListener('focus', () => { void refreshStatus(); });
        global.addEventListener('pagehide', () => clearTimeout(pollTimer));
        void refreshStatus();
    }

    Promise.resolve(global.__WTARG_APP_READY__).then(initialize).catch(() => {});
})(window);
