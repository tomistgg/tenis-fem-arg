        (function() {
            const VALID_TABS = new Set([
                'home',
                'upcoming',
                'entrylists',
                'draws',
                'calendar',
                'rankings',
                'player',
                'fedbcup',
                'tstrength',
                'planner',
            ]);

            function normalizePath(path) {
                const raw = (path || '/').replace(/\/+/g, '/');
                let out = raw.startsWith('/') ? raw : ('/' + raw);
                out = out.replace(/\/+/g, '/');
                return out;
            }

            function getBasePath() {
                const baseEl = document.querySelector('base');
                if (!baseEl) return '/';
                try {
                    const u = new URL(baseEl.href, location.origin);
                    let p = normalizePath(u.pathname || '/');
                    if (!p.endsWith('/')) p += '/';
                    return p;
                } catch (e) {
                    return '/';
                }
            }

            const BASE_PATH = getBasePath();
            window.SITE_BASE_PATH = BASE_PATH;
            const baseEl = document.querySelector('base');
            if (baseEl) {
                // Freeze to an absolute path so relative fetch/src paths keep working
                // after history.replaceState() changes the visible pathname.
                baseEl.setAttribute('href', BASE_PATH);
            }

            function tabToPath(tabName) {
                if (!VALID_TABS.has(tabName)) return '';
                if (tabName === 'home') return BASE_PATH;
                return normalizePath(BASE_PATH + tabName + '/');
            }

            const originalSwitchTab = window.switchTab;
            if (typeof originalSwitchTab !== 'function') return;

            window.switchTab = function(tabName, fromRoute = false) {
                let tab = (tabName || '').trim().toLowerCase();
                if (!VALID_TABS.has(tab)) {
                    originalSwitchTab(tabName);
                    return;
                }
                try {
                    let desired = tabToPath(tab);
                    const current = normalizePath(location.pathname || '/');
                    if (tab === 'player' && fromRoute && playerRoute(current)) desired = current;
                    let suffix = (current === desired || location.hash) ? (location.search || '') : '';
                    if (tab === 'player' && suffix && !playerRoute(desired)) {
                        const params = new URLSearchParams(suffix);
                        const profile = params.get('id') === 'all' ? null : profileIdentity(params);
                        const href = profile?.wtaId && playerHref(profile.name, profile);
                        if (href && playerRoute(href)) {
                            desired = BASE_PATH + href;
                            for (const field of ['id', 'name', 'country', 'dob']) params.delete(field);
                            suffix = params.size ? '?' + params : '';
                        }
                    }
                    if (desired && current !== desired) {
                        history.replaceState(null, '', desired + suffix);
                    } else if (location.hash) {
                        history.replaceState(null, '', (desired || current) + suffix);
                    }
                } catch (e) {}
                originalSwitchTab(tab);
            };

            function tabFromHash() {
                const raw = (location.hash || '').replace(/^#/, '').trim().toLowerCase();
                if (!raw) return '';
                return VALID_TABS.has(raw) ? raw : '';
            }

            function tabFromPath() {
                const base = BASE_PATH.toLowerCase();
                const fullPath = normalizePath((location.pathname || '/').toLowerCase());
                if (playerRoute(fullPath)) return 'player';
                let rel = fullPath.startsWith(base) ? fullPath.slice(base.length) : fullPath.replace(/^\/+/, '');
                rel = rel.replace(/index\.html$/, '');
                rel = rel.replace(/^\/+|\/+$/g, '');
                if (!rel) return 'home';
                return VALID_TABS.has(rel) ? rel : '';
            }

            function applyRoute() {
                const hash = location.hash.toLowerCase();
                if (hash === '#information') {
                    history.replaceState(null, '', '?id=all&view=firsts#player');
                } else if (hash === '#history' || hash === '#roadtogs') {
                    const params = new URLSearchParams(location.search);
                    const player = params.get('player')?.trim();
                    params.delete('player');
                    if (!player || player.toLowerCase() === 'all') {
                        params.set('id', 'all');
                    } else {
                        const key = player.match(/^(wta|itf|bjkc)[-:](\d+)$/i);
                        const saved = playerDirectory.resolve(player);
                        if (key) params.set('id', key[1].toLowerCase() + ':' + key[2]);
                        else if (saved) params.set('id', saved.player_key);
                        else params.set('name', deslugSearchValue(player));
                        if (hash === '#roadtogs') params.set('view', 'points');
                    }
                    history.replaceState(null, '', '?' + params + '#player');
                }
                const tab = tabFromHash() || tabFromPath();
                if (tab && tab !== 'home') {
                    window.switchTab(tab, true);
                    return;
                }
                try {
                    const saved = localStorage.getItem('lastTab');
                    if (saved && VALID_TABS.has(saved) && saved !== 'home') {
                        window.switchTab(saved);
                        return;
                    }
                } catch(e) {}
                if (tab) window.switchTab(tab);
            }

            if (document.readyState === 'loading') document.addEventListener('DOMContentLoaded', applyRoute);
            else applyRoute();
            window.addEventListener('hashchange', applyRoute);
            window.addEventListener('popstate', applyRoute);
        })();
        
