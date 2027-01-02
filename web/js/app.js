            const tournamentData = window.WTARG_DATA.tournaments;
            const _localScriptPromises = {};
            function _loadLocalScriptOnce(src) {
                if (_localScriptPromises[src]) return _localScriptPromises[src];
                _localScriptPromises[src] = new Promise((resolve, reject) => {
                    if (!src) {
                        reject(new Error('Missing script src'));
                        return;
                    }
                    const script = document.createElement('script');
                    const version = document.querySelector?.('meta[name="wtarg-baseline-version"]')?.content;
                    script.src = version ? src + (src.includes('?') ? '&' : '?') + 'v=' + version : src;
                    const integrity = window.WTARG_BUNDLED_INTEGRITY?.[src];
                    if (integrity) {
                        script.integrity = integrity;
                        script.crossOrigin = 'anonymous';
                    }
                    script.async = true;
                    script.dataset.localBundle = src;
                    script.onload = () => {
                        resolve();
                    };
                    script.onerror = () => {
                        _localScriptPromises[src] = null;
                        reject(new Error('Failed to load ' + src));
                    };
                    document.head.appendChild(script);
                });
                return _localScriptPromises[src];
            }

            function loadDataBundle(src) {
                return window.WTARG_READ_API?.loadBundle(src).catch(() => _loadLocalScriptOnce(src)) ||
                    _loadLocalScriptOnce(src);
            }

            const URL_STATE_TABS = new Set([
                'home', 'upcoming', 'entrylists', 'tournaments', 'calendar', 'rankings',
                'player', 'fedbcup', 'planner'
            ]);
            const CALENDAR_VIEWS = { calendar: 'calendar', upcoming: 'schedule', planner: 'planner' };

            function pageForTab(tab) {
                return Object.hasOwn(CALENDAR_VIEWS, tab) ? 'calendar' : tab;
            }

            let _currentTabName = 'home';
            let _urlStateApplying = false;
            let _urlStateSwitching = false;
            let _urlStateRestoreSeq = 0;
            let _entryWtnVisible = readUrlParams().has('wtn');
            let _drawWtnVisible = readUrlParams().has('wtn');

            function normalizeUrlPath(path) {
                let out = (path || '/').toString().replace(/\/+$/g, '/');
                out = out.startsWith('/') ? out : ('/' + out);
                out = out.replace(/\/+/g, '/');
                return out;
            }

            function getUrlBasePath() {
                if (window.SITE_BASE_PATH) return window.SITE_BASE_PATH;
                const baseEl = document.querySelector('base');
                if (!baseEl) return '/';
                try {
                    const u = new URL(baseEl.href, location.origin);
                    let p = normalizeUrlPath(u.pathname || '/');
                    if (!p.endsWith('/')) p += '/';
                    return p;
                } catch (e) {
                    return '/';
                }
            }

            function tabPathForUrlState(tabName) {
                const base = getUrlBasePath();
                const tab = (tabName || 'home').toString().trim().toLowerCase();
                if (!URL_STATE_TABS.has(tab) || tab === 'home') return base;
                return normalizeUrlPath(base + pageForTab(tab) + '/');
            }

            function trackedFullUrl() {
                return location.pathname + location.search + (location.hash || '');
            }

            function normalizeSearchText(value) {
                return String(value ?? '').normalize('NFD').replace(/\p{M}/gu, '').toLowerCase();
            }

            function slugStateValue(value) {
                return normalizeSearchText(value).trim()
                    .replace(/&/g, ' and ')
                    .replace(/[^a-z0-9]+/g, '-')
                    .replace(/^-+|-+$/g, '')
                    .replace(/-+/g, '-');
            }

            function deslugSearchValue(value) {
                return (value || '').toString().trim().replace(/-/g, ' ');
            }

            function stateSlugMatches(value, slug) {
                const wanted = slugStateValue(slug);
                if (!wanted) return false;
                const raw = (value == null ? '' : String(value)).trim().toLowerCase();
                return raw === wanted || slugStateValue(value) === wanted;
            }

            function entryTournamentStateSlugFromKey(key) {
                const raw = (key == null ? '' : String(key)).trim();
                if (!raw) return '';
                const wta = raw.match(/\/tournaments\/([^\/?#]+)\/([^\/?#]+)\/([^\/?#]+)\/player-list/i);
                if (wta) return slugStateValue(wta[1] + '-' + wta[2] + '-' + wta[3] +
                    (raw.endsWith('#qual') ? '-qualifying' : ''));
                return slugStateValue(raw);
            }

            function readUrlParams() {
                try {
                    return new URLSearchParams(location.search || '');
                } catch (e) {
                    return new URLSearchParams();
                }
            }

            function splitUrlStateList(value) {
                const raw = (value || '').toString().trim();
                if (!raw) return [];
                if (raw === 'none') return [];
                return raw.split(',').map(part => slugStateValue(part)).filter(Boolean);
            }

            function setStateParam(params, key, value, options = {}) {
                if (value == null) return;
                if (Array.isArray(value)) {
                    const items = value.map(v => options.raw ? String(v).trim() : slugStateValue(v)).filter(Boolean);
                    if (!items.length) return;
                    params.set(key, items.join(','));
                    return;
                }
                const raw = String(value).trim();
                if (!raw) return;
                params.set(key, options.raw ? raw : slugStateValue(raw));
            }

            function writeUrlStateForTab(tabName, state, options = {}) {
                const tab = (tabName || _currentTabName || 'home').toString().trim().toLowerCase();
                if (!URL_STATE_TABS.has(tab)) return;
                const params = new URLSearchParams();
                if (tab === 'player' && state?.id !== 'all') {
                    // Keep the profile path and any fallback identity fields verbatim.
                    const identity = readUrlParams();
                    for (const field of ['id', 'name', 'country', 'dob', 'cutoff']) {
                        if (identity.has(field)) params.set(field, identity.get(field));
                    }
                }
                if (pageForTab(tab) === 'calendar' && tab !== 'calendar') params.set('view', CALENDAR_VIEWS[tab]);
                Object.keys(state || {}).forEach(key => {
                    const value = state[key];
                    const raw = key === 'q' || key === 'date' || key === 'asrank' || key === 'vsrank' || key === 'type' || key === 'draw' || key === 'metric'
                        || (tab === 'planner' && ['compare', 'schedule', 'results'].includes(key));
                    setStateParam(params, key, value, { raw });
                });
                let query = params.toString().replace(/%2C/g, ',');
                const wtnVisible = tab === 'entrylists'
                    ? _entryWtnVisible
                    : (tab === 'tournaments' && !state?.archive && state?.type !== 'OP' ? _drawWtnVisible : false);
                if (wtnVisible) query += (query ? '&' : '') + 'wtn';
                const querySuffix = query ? ('?' + query) : '';
                const isLocalFile = location.protocol === 'file:';
                // A file:// page may only replace history with the same physical
                // file. Pointing it at /rankings/ raises a SecurityError after the
                // rankings have rendered, which previously looked like a data-load
                // failure. Keep local state on app.html and use the tab hash.
                const profilePath = tab === 'player' && state?.id !== 'all' && playerRoute(location.pathname);
                const target = isLocalFile
                    ? location.href.split(/[?#]/)[0] + querySuffix + '#' + pageForTab(tab)
                    : (profilePath ? location.pathname : tabPathForUrlState(tab)) + querySuffix;
                const current = isLocalFile
                    ? location.href
                    : location.pathname + location.search;
                if (current !== target) {
                    try {
                        history.replaceState(tab === 'tournaments' && state?.archive ? history.state : null, '', target);
                    } catch (err) {
                        // URL synchronization is optional and must never break data rendering.
                        console.warn('URL state update skipped:', err);
                    }
                }
                if (options.track !== false) trackCurrentUrlState();
            }

            function trackCurrentUrlState() {
                if (_urlStateApplying) return;
                const full = trackedFullUrl();
                if (window.trackVisit) window.trackVisit(full);
            }

            function syncUrlStateForTab(tabName, options = {}) {
                const tab = (tabName || _currentTabName || 'home').toString().trim().toLowerCase();
                if (_urlStateApplying || _urlStateSwitching) return;
                if (tab !== _currentTabName) return;
                writeUrlStateForTab(tab, collectUrlStateForTab(tab), options);
            }
            window.syncUrlStateForTab = syncUrlStateForTab;

            function restoreAndSyncUrlStateForTab(tabName) {
                const tab = (tabName || _currentTabName || 'home').toString().trim().toLowerCase();
                const seq = ++_urlStateRestoreSeq;
                Promise.resolve(restoreUrlStateForTab(tab))
                    .catch(err => console.warn('URL filter restore skipped:', err))
                    .finally(() => {
                        if (seq === _urlStateRestoreSeq) syncUrlStateForTab(tab, { track: true });
                    });
            }

            function findSelectValueBySlug(select, slug) {
                if (!select || !slug) return '';
                const wanted = slugStateValue(slug);
                const options = Array.from(select.options || []);
                const exact = options.find(opt => (opt.value || '').toString().trim().toLowerCase() === wanted);
                if (exact) return exact.value;
                const byValue = options.find(opt => stateSlugMatches(opt.value, wanted));
                if (byValue) return byValue.value;
                const byText = options.find(opt => stateSlugMatches(opt.textContent, wanted));
                return byText ? byText.value : '';
            }

            function setSelectValueFromSlug(select, slug) {
                const value = findSelectValueBySlug(select, slug);
                if (!value && slugStateValue(slug)) return false;
                select.value = value;
                if (window.jQuery && $(select).data('select2')) {
                    $(select).val(value).trigger('change.select2');
                }
                return true;
            }
            window.setSelectValueFromSlug = setSelectValueFromSlug;

            function getSelectedCheckboxValues(selector, attrName) {
                return Array.from(document.querySelectorAll(selector))
                    .filter(cb => cb.checked)
                    .map(cb => cb.getAttribute(attrName) || '')
                    .filter(Boolean);
            }

            function collectCheckboxGroupState(selector, attrName) {
                const toggles = Array.from(document.querySelectorAll(selector));
                if (!toggles.length) return null;
                const selected = toggles
                    .filter(cb => cb.checked)
                    .map(cb => cb.getAttribute(attrName) || '')
                    .filter(Boolean);
                if (selected.length === toggles.length) return null;
                return selected.length ? selected : 'none';
            }

            function restoreCheckboxGroupState(params, key, selector, attrName) {
                if (!params.has(key)) return;
                const raw = params.get(key) || '';
                const selected = new Set(splitUrlStateList(raw));
                document.querySelectorAll(selector).forEach(cb => {
                    const value = cb.getAttribute(attrName) || '';
                    cb.checked = raw === 'none' ? false : selected.has(slugStateValue(value));
                });
            }

            function collectUpcomingUrlState() {
                const input = document.getElementById('s');
                const state = input && input.value.trim() ? { q: slugStateValue(input.value) } : {};
                const page = window.schedulePage();
                if (page) state.scope = 'all';
                if (page > 1) state.page = page;
                return state;
            }

            function restoreUpcomingUrlState(params) {
                const page = Number(params.get('page'));
                window.setSchedulePage(params.get('scope') === 'all' ? (Number.isSafeInteger(page) && page > 0 ? page : 1) : 0);
                if (!params.has('q')) return;
                const input = document.getElementById('s');
                if (!input) return;
                input.value = deslugSearchValue(params.get('q'));
                filter();
            }

            function collectEntryListUrlState() {
                const active = document.querySelector('#view-entrylists .entry-menu-item.active');
                const state = {};
                if (active) state.t = entryTournamentStateSlugFromKey(active.getAttribute('data-key')) || entryMenuNameForItem(active);
                if (_prioFilterActive) state.prio = '1';
                if (_entryWithdrawalsActive) state.view = 'withdrawals';
                return state;
            }

            async function restoreEntryListUrlState(params) {
                if (_currentTabName !== 'entrylists') return;
                addManualEntryLists();
                const seq = _urlStateRestoreSeq;
                const tSlug = params.get('t');
                const stillViewing = () => _currentTabName === 'entrylists' && _urlStateRestoreSeq === seq;
                const renderSelection = settled => {
                    const items = [...document.querySelectorAll('#view-entrylists .entry-menu-item')];
                    const available = items.filter(item => entryPlayers(item.dataset.key)?.length);
                    const requested = tSlug && available.find(item => [entryTournamentStateSlugFromKey(item.dataset.key),
                        item.dataset.key, entryMenuNameForItem(item)].some(value => stateSlugMatches(value, tSlug)));
                    const selected = requested || ((!tSlug || settled) &&
                        (available.find(item => item.classList.contains('active')) || available[0]));
                    if (!selected) return false;
                    markEntryTournament(selected, Boolean(requested));
                    _entrySelectedKey = selected.dataset.key;
                    _entryWtnVisible = params.has('wtn');
                    if (params.has('prio')) {
                        _prioFilterActive = ['1', 'true', 'yes'].includes((params.get('prio') || '').toLowerCase());
                    }
                    _entryWithdrawalsActive = params.get('view') === 'withdrawals';
                    updateEntryList(selected.dataset.key, entryMenuNameForItem(selected));
                    return true;
                };

                let shown = renderSelection(false);
                if (!shown) setEntryListState('loading');
                const refreshLists = [['entries', applySharedWtaEntries], ['itfEntries', applySharedItfEntries]]
                    .map(async ([resource, apply]) => {
                        const live = window.readSharedWtaSnapshot?.(resource);
                        const applied = resource === 'entries' ? _sharedEntriesSavedAt : _itfEntriesVersion;
                        const saved = applied ? null : window.readSharedWtaSnapshot?.(resource, {savedOnly: true});
                        for (const pending of [saved, live]) {
                            const snapshot = await pending;
                            if (!snapshot) continue;
                            await window.__WTARG_APP_READY__;
                            if (!stillViewing()) return;
                            if (!apply(snapshot)) continue;
                            if (shown) updateEntryList();
                            else shown = renderSelection(false);
                        }
                    });
                const refreshDraws = readEntryDraws().then(async draws => {
                    await window.__WTARG_APP_READY__;
                    if (!stillViewing() || !hidePublishedEntries(draws)) return;
                    if (shown) updateEntryList();
                    else shown = renderSelection(false);
                });
                const refreshSeeds = refreshManualEntrySeeds().then(changed => {
                    if (changed && shown && stillViewing()) updateEntryList();
                });
                await Promise.allSettled([...refreshLists, refreshDraws, refreshSeeds]);
                if (!stillViewing()) return;
                if (!shown && !renderSelection(true)) setEntryListState('empty');
                void fillEntryMenuSurfaces();
            }

            function collectCalendarUrlState() {
                const state = {};
                const levels = collectCheckboxGroupState('[data-cal-filter-toggle]', 'data-cal-filter-toggle');
                const continents = collectCheckboxGroupState('[data-cal-continent-toggle]', 'data-cal-continent-toggle');
                const surfaces = collectCheckboxGroupState('[data-cal-surface-toggle]', 'data-cal-surface-toggle');
                if (levels !== null) state.level = levels;
                if (continents !== null) state.continent = continents;
                if (surfaces !== null) state.surface = surfaces;
                const changesToggle = document.getElementById('calendar-changes-toggle');
                if (changesToggle && changesToggle.getAttribute('aria-expanded') === 'false') state.changes = '0';
                return state;
            }

            function restoreCalendarUrlState(params) {
                restoreCheckboxGroupState(params, 'level', '[data-cal-filter-toggle]', 'data-cal-filter-toggle');
                restoreCheckboxGroupState(params, 'continent', '[data-cal-continent-toggle]', 'data-cal-continent-toggle');
                restoreCheckboxGroupState(params, 'surface', '[data-cal-surface-toggle]', 'data-cal-surface-toggle');
                setCalendarChangesExpanded(
                    !params.has('changes')
                    || !['0', 'false', 'no', 'closed'].includes((params.get('changes') || '').toLowerCase())
                );
                applyCalendarFilters();
            }

            function collectRankingsUrlState() {
                const state = {};
                const search = document.getElementById('rankings-search');
                if (search && search.value.trim()) state.q = slugStateValue(search.value);
                if (showArgOnly) state.scope = 'arg';
                if (_rankingsMode !== 'current') state.mode = _rankingsMode;
                if (_rankingsMode === 'old' || _rankingsMode === 'future') state.date = _rankingsDisplayedDate;
                return state;
            }

            async function restoreRankingsUrlState(params) {
                const seq = _urlStateRestoreSeq;
                const [snapshot, weeks] = await Promise.all(['rankings', 'rankingWeeks']
                    .map(resource => window.readSharedWtaSnapshot?.(resource)));
                await window.__WTARG_APP_READY__;
                if (_currentTabName !== 'rankings' || seq !== _urlStateRestoreSeq) return;
                addRankingWeeks(weeks);
                if (snapshot) useSharedRankings(snapshot);
                const search = document.getElementById('rankings-search');
                if (search && params.has('q')) search.value = deslugSearchValue(params.get('q'));
                if (params.has('scope')) {
                    showArgOnly = (params.get('scope') || '').toLowerCase() === 'arg';
                    const btn = document.getElementById('rankings-toggle-btn');
                    const view = document.getElementById('view-rankings');
                    if (btn) btn.innerHTML = showArgOnly ? 'Show ALL' : 'Show <img class="btn-flag-icon" src="assets/argentina.png" alt="ARG">';
                    if (view) view.classList.toggle('rankings-show-all', !showArgOnly);
                }
                const date = params.get('date');
                return showRankingMode(params.get('mode') || (date && date !== latestRankingDate() ? 'old' : 'current'), date);
            }

            function collectFedBjkUrlState() {
                if (!fedBjkRecords.hidden) return {view: 'records'};
                return {
                    player: fedBjkPlayerSelect.value,
                    captain: fedBjkCaptainSelect.value,
                    oppcountry: fedBjkCountrySelect.value,
                    surface: fedBjkSurfaceSelect.value
                };
            }

            function restoreFedBjkUrlState(params) {
                fedBjkPlayerSelect.value = findSelectValueBySlug(fedBjkPlayerSelect, params.get('player'));
                fedBjkCaptainSelect.value = findSelectValueBySlug(fedBjkCaptainSelect, params.get('captain'));
                fedBjkCountrySelect.value = findSelectValueBySlug(fedBjkCountrySelect, params.get('oppcountry'));
                fedBjkSurfaceSelect.value = findSelectValueBySlug(fedBjkSurfaceSelect, params.get('surface'));
                filterFedBjk();
                showFedBjkRecords(params.get('view') === 'records');
            }

            const HISTORY_URL_MULTI_FILTERS = [
                ['surface', 'filter-surface'],
                ['round', 'filter-round'],
                ['result', 'filter-result'],
                ['year', 'filter-year'],
                ['oppcountry', 'filter-opponent-country'],
                ['entry', 'filter-player-entry'],
                ['seed', 'filter-seed']
            ];

            const historyTourLabels = {
                GS: 'Grand Slams', 'Fed/BJK Cup': 'Fed/BJK Cup', WTA: 'WTA TOUR', ITF: 'ITF / WTT', OG: 'Olympic Games'
            };
            const historyCategoryOrder = [
                'Grand Slams', 'Fed/BJK Cup', 'WTA TOUR', 'WTA 1000', 'WTA 500', 'WTA 250', 'WTA 125',
                'ITF / WTT', 'W100', 'W80', 'W75', 'W60', 'W50', 'W40', 'W35', 'W25', 'W15', 'W10', 'Olympic Games'
            ];

            function historyCategorySlugs(params) {
                // Older links used a separate type filter. A specific category already identifies its tour.
                const categories = splitUrlStateList(params.get('category'));
                const values = categories.length ? categories : splitUrlStateList(params.get('type'));
                const aliases = { gs: 'grand-slams', og: 'olympic-games', wta: 'wta-tour', itf: 'itf-wtt',
                    '125k': 'wta-125', '125k-series': 'wta-125' };
                return values.map(value => aliases[value] || value);
            }

            function applyFilterOptionSlugs(filterId, slugs) {
                const container = document.getElementById(filterId);
                if (!container || !slugs.length) return false;
                const selected = new Set(slugs.map(slugStateValue).filter(Boolean));
                let matched = false;
                container.querySelectorAll('.filter-option').forEach(option => {
                    const value = option.getAttribute('data-value') || option.textContent || '';
                    const isSelected = selected.has(slugStateValue(value));
                    option.classList.toggle('selected', isSelected);
                    option.setAttribute('aria-pressed', isSelected ? 'true' : 'false');
                    if (isSelected) matched = true;
                });
                return matched;
            }

            function collectHistoryUrlState() {
                const state = profileHistoryPlayer === '__ALL__' ? {id: 'all'} : {};
                if (!document.getElementById('profile-firsts').hidden) {
                    state.view = 'firsts';
                    const metric = document.getElementById('milestones-historical-metric').value;
                    if (metric !== 'ranked') state.metric = metric;
                    return state;
                }
                if (!document.getElementById('profile-points').hidden) state.view = 'points';
                const filters = getHistoryFilterSelectionState();
                if (filters.surfaces.length) state.surface = filters.surfaces;
                if (filters.rounds.length) state.round = filters.rounds;
                if (filters.results.length) state.result = filters.results;
                if (filters.years.length) state.year = filters.years;
                if (filters.tournament) state.t = filters.tournament;
                if (filters.categories.length) state.category = filters.categories;
                if (filters.opponent) state.opp = filters.opponent;
                if (filters.opponentCountries.length) state.oppcountry = filters.opponentCountries;
                if (filters.playerEntries.length) state.entry = filters.playerEntries;
                if (filters.seeds.length) state.seed = filters.seeds;
                if (filters.asRankVal !== null) {
                    state.asrank = String(filters.asRankVal);
                    if (filters.asRankMode !== 'higher') state.asmode = filters.asRankMode;
                }
                if (filters.vsRankVal !== null) {
                    state.vsrank = String(filters.vsRankVal);
                    if (filters.vsRankMode !== 'higher') state.vsmode = filters.vsRankMode;
                }
                return state;
            }

            function applyHistoryUrlFilters(params) {
                HISTORY_URL_MULTI_FILTERS.forEach(([paramName, filterId]) => {
                    applyFilterOptionSlugs(filterId, splitUrlStateList(params.get(paramName)));
                });
                applyFilterOptionSlugs('filter-category', historyCategorySlugs(params));

                const tournSelect = document.getElementById('filter-tournament-select');
                const tournSlug = params.get('t') || params.get('tournament');
                if (tournSelect && tournSlug && !setSelectValueFromSlug(tournSelect, tournSlug)) {
                    // Older Cup links used the group or opponent after the stage name.
                    const cup = currentPlayerData.find(row => getRowMatchType(row) === 'Fed/BJK Cup' &&
                        stateSlugMatches(`Fed/BJK Cup ${row.TOURNAMENT?.split(' - ').pop()}`, tournSlug));
                    if (cup) setSelectValueFromSlug(tournSelect, historyTournamentName(cup, 'Fed/BJK Cup'));
                }

                const oppSelect = document.getElementById('filter-opponent-select');
                if (oppSelect && params.has('opp')) setSelectValueFromSlug(oppSelect, params.get('opp'));

                const asRankInput = document.getElementById('filter-as-rank');
                const asRankMode = document.getElementById('filter-as-rank-mode');
                const vsRankInput = document.getElementById('filter-vs-rank');
                const vsRankMode = document.getElementById('filter-vs-rank-mode');
                if (asRankInput && params.has('asrank')) asRankInput.value = (params.get('asrank') || '').replace(/\D/g, '');
                if (vsRankInput && params.has('vsrank')) vsRankInput.value = (params.get('vsrank') || '').replace(/\D/g, '');
                if (asRankMode && ['higher', 'lower'].includes(params.get('asmode'))) asRankMode.value = params.get('asmode');
                if (vsRankMode && ['higher', 'lower'].includes(params.get('vsmode'))) vsRankMode.value = params.get('vsmode');
                applyHistoryFilters();
            }

            function collectDrawsUrlState() {
                if (archiveMode) return archiveState();
                const state = {};
                const select = document.getElementById('draws-tournament-select');
                const key = currentDrawTKey || (select ? select.value : '');
                if (key) state.t = entryTournamentStateSlugFromKey(key) || key;
                if (currentDrawType) state.type = currentDrawType;
                if (currentDrawType !== 'OP' && currentDrawFilterRound > 0) {
                    state.round = String(currentDrawFilterRound + 1);
                }
                return state;
            }

            async function restoreDrawsUrlState(params) {
                _drawWtnVisible = params.has('wtn');
                if (params.has('archive')) {
                    await showArchivedDraw(params);
                    return;
                }
                if (archiveMode) closeDrawArchive();
                const select = document.getElementById('draws-tournament-select');
                const tournament = params.get('t');
                const requestedType = (params.get('type') || '').toUpperCase();
                const resolveKey = () => Array.from(select?.options || []).find(option =>
                    entryTournamentStateSlugFromKey(option.value) === slugStateValue(tournament))?.value
                    || findSelectValueBySlug(select, tournament);
                const seq = _urlStateRestoreSeq;
                const stale = () => _currentTabName !== 'tournaments' || seq !== _urlStateRestoreSeq;
                let key = resolveKey();
                // The live catalogue can supply the first tournament on an empty page.
                // Resolve it before recording a visit with only the default draw type.
                if ((!key && !select?.value) || (tournament && (!key || requestedType && requestedType !== 'OP' &&
                    !drawTypesFor(key).includes(requestedType)))) {
                    await refreshLiveItfCatalogue();
                    if (stale()) return;
                    key = resolveKey();
                }
                if (!key && tournament && requestedType === 'OP') {
                    key = await window.resolveSavedOrderOfPlay(tournament) || slugStateValue(tournament);
                    if (stale()) return;
                }
                if (!key && select?.value) key = select.value;
                if (requestedType) currentDrawType = requestedType;
                if (key) {
                    if (select) select.value = key;
                    onDrawTournamentChange(key);
                }
                const round = parseInt(params.get('round') || '', 10);
                if (requestedType !== 'OP' && Number.isInteger(round) && round > 1) filterDrawFromRound(round - 1);
            }

            function collectUrlStateForTab(tabName) {
                switch (tabName) {
                    case 'upcoming': return collectUpcomingUrlState();
                    case 'entrylists': return collectEntryListUrlState();
                    case 'tournaments': return collectDrawsUrlState();
                    case 'calendar': return collectCalendarUrlState();
                    case 'rankings': return collectRankingsUrlState();
                    case 'player': return profileHistoryPlayer ? collectHistoryUrlState() : {};
                    case 'fedbcup': return collectFedBjkUrlState();
                    case 'planner': return collectPlannerUrlState();
                    default: return {};
                }
            }

            async function restoreUrlStateForTab(tabName) {
                const params = readUrlParams();
                const seq = _urlStateRestoreSeq;
                _urlStateApplying = true;
                try {
                    switch (tabName) {
                        case 'upcoming': restoreUpcomingUrlState(params); break;
                        case 'entrylists': await restoreEntryListUrlState(params); break;
                        case 'tournaments': await restoreDrawsUrlState(params); break;
                        case 'calendar': restoreCalendarUrlState(params); break;
                        case 'rankings': await restoreRankingsUrlState(params); break;
                        case 'fedbcup': restoreFedBjkUrlState(params); break;
                        case 'planner': await restorePlannerUrlState(params); break;
                        case 'player': {
                            const route = playerRoute(location.pathname);
                            if (route) {
                                params.set('id', route.key);
                                if (!playerDirectory.resolve('', {key: route.key})) params.set('name', route.name);
                            }
                            await showPlayerProfile(params);
                            break;
                        }
                    }
                } finally {
                    if (seq === _urlStateRestoreSeq) _urlStateApplying = false;
                }
            }
            const playerMapping = window.__WTA_PLAYER_MAPPING__ || {};

            function normalizeHistoryPlayerName(rawName, source, playerId) {
                const name = (rawName || '').toString().trim();
                if (!name) return name;
                if (name.includes('/')) {
                    return name.split('/').map(part => {
                        const trimmed = part.trim();
                        return trimmed ? normalizeHistoryPlayerName(trimmed, source, '') : trimmed;
                    }).join(' / ');
                }
                const mapped = getDisplayNameForIdentity(source, playerId, name);
                return (mapped || name).toString();
            }

            function normalizeHistoryRow(row) {
                if (!row || typeof row !== 'object' || Array.isArray(row)) return row;
                const normalized = { ...row };
                const source = historyIdentitySource(normalized);
                [
                    '_winnerName', '_loserName', 'winnerName', 'loserName',
                    'winner_name', 'loser_name', 'PLAYER', 'OPPONENT', 'RIVAL',
                    'player', 'opponent', 'rival'
                ].forEach(field => {
                    const value = normalized[field];
                    if (typeof value === 'string' && value.trim() && !value.includes('/')) {
                        const fieldLower = field.toLowerCase();
                        const side = fieldLower.includes('winner')
                            ? 'winner'
                            : fieldLower.includes('loser') ? 'loser' : '';
                        const playerId = side ? normalized[`_${side}Id`] : '';
                        normalized[field] = normalizeHistoryPlayerName(value, source, playerId);
                    }
                });
                return normalized;
            }

            function expandHistoryData(rows) {
                if (!Array.isArray(rows) || !rows.length) return rows;
                const first = rows[0];
                if (!first || typeof first !== 'object' || Array.isArray(first) || !Array.isArray(first.rows)) return rows;
                const expanded = [];
                rows.forEach(group => {
                    if (!group || typeof group !== 'object' || Array.isArray(group) || !Array.isArray(group.rows)) return;
                    const shared = {};
                    Object.keys(group).forEach(key => {
                        if (key !== 'rows') shared[key] = group[key];
                    });
                    group.rows.forEach(row => {
                        if (!row || typeof row !== 'object' || Array.isArray(row)) return;
                        const merged = { ...shared, ...row };
                        [
                            'PLAYER', 'ENTRY', 'SEED', 'RESULT',
                            'RIVAL_ENTRY', 'RIVAL_SEED', 'RIVAL', 'RIVAL_COUNTRY'
                        ].forEach(field => {
                            if (!(field in merged)) merged[field] = '';
                        });
                        expanded.push(merged);
                    });
                });
                return expanded;
            }

            function normalizeHistoryData(rows) {
                const expanded = expandHistoryData(rows);
                if (!Array.isArray(expanded)) return expanded;
                // BJK Cup ties can list a winner for an unplayed rubber with no score or result.
                return expanded.filter(row => {
                    if (!isTeamEventRow(row)) return true;
                    const status = (row._resultStatusDesc || '').trim().toLowerCase();
                    return status !== 'not played' && Boolean((row.SCORE || '').trim() || status);
                }).map(normalizeHistoryRow);
            }

            let historyData = window.__WTA_HISTORY_DATA__ || null;
            let _historyDataNormalized = false;
            let _historyDataPromise = null;
            function ensureHistoryDataLoaded() {
                if (Array.isArray(historyData)) {
                    if (!_historyDataNormalized) {
                        historyData = normalizeHistoryData(historyData);
                        window.__WTA_HISTORY_DATA__ = historyData;
                        _historyDataNormalized = true;
                    }
                    return Promise.resolve(historyData);
                }
                if (window.__WTA_HISTORY_DATA__ && Array.isArray(window.__WTA_HISTORY_DATA__)) {
                    historyData = normalizeHistoryData(window.__WTA_HISTORY_DATA__);
                    window.__WTA_HISTORY_DATA__ = historyData;
                    _historyDataNormalized = true;
                    return Promise.resolve(historyData);
                }
                if (_historyDataPromise) return _historyDataPromise;
                _historyDataPromise = loadDataBundle('data/history_data_bundle.js')
                    .then(() => {
                        const d = window.__WTA_HISTORY_DATA__;
                        if (!Array.isArray(d)) throw new Error('History bundle did not initialize');
                        historyData = normalizeHistoryData(d);
                        window.__WTA_HISTORY_DATA__ = historyData;
                        _historyDataNormalized = true;
                        _historyDataPromise = null;
                        return historyData;
                    })
                    .catch(err => {
                        _historyDataPromise = null;
                        throw err;
                    });
                return _historyDataPromise;
            }

            let recentHistoryCheck = null;
            let recentHistoryRows = [];
            let combinedHistory = null;

            function checkRecentHistory() {
                if (!window.readLiveMatchHistory) return Promise.resolve(recentHistoryRows);
                if (!recentHistoryCheck || Date.now() - recentHistoryCheck.started >= 60000) {
                    recentHistoryCheck = { started: Date.now(), pending: window.readLiveMatchHistory().then(rows => {
                        if (rows && JSON.stringify(rows) !== JSON.stringify(recentHistoryRows)) {
                            recentHistoryRows = rows;
                        }
                        return recentHistoryRows;
                    }) };
                }
                return recentHistoryCheck.pending;
            }

            async function loadMatchHistory() {
                const [base, live] = await Promise.all([ensureHistoryDataLoaded(), checkRecentHistory()]);
                if (!live.length) return base;
                if (combinedHistory?.base === base && combinedHistory.live === live) return combinedHistory.rows;
                const matchKey = row => {
                    // Legacy United Cup rows use 9999 and can reuse a match ID across stages.
                    if (row.MATCH_TYPE === 'WTA' && (row.TOURNAMENT_ID === '2084' || row.TOURNAMENT === 'United Cup')) {
                        return JSON.stringify(['United Cup', row.DATE.slice(0, 4), row.ROUND,
                            ...[row._winnerId || row._winnerName, row._loserId || row._loserName].sort()]);
                    }
                    return JSON.stringify([row.MATCH_TYPE, row.TOURNAMENT_ID,
                        row.MATCH_TYPE === 'WTA' ? row.DATE?.slice(0, 4) : '', row._matchId]);
                };
                const legacyKey = row => JSON.stringify([row.MATCH_TYPE, row.TOURNAMENT_ID,
                    row.DATE?.slice(0, 4), row.DRAW, row.ROUND, row._winnerId || row._winnerName, row._loserId || row._loserName]);
                const keys = new Set();
                const oldKeys = new Set();
                const editionKey = row => JSON.stringify([row.MATCH_TYPE, row.TOURNAMENT_ID, row.DATE?.slice(0, 4)]);
                const acceptedNames = new Map();
                for (const row of base) {
                    if (row._matchId) keys.add(matchKey(row));
                    else oldKeys.add(legacyKey(row));
                    if (row.TOURNAMENT_ID && row.TOURNAMENT && (row.MATCH_TYPE === 'WTA' || row.MATCH_TYPE === 'ITF')) {
                        const edition = editionKey(row);
                        if (!acceptedNames.has(edition)) acceptedNames.set(edition, row.TOURNAMENT);
                        else if (acceptedNames.get(edition) !== row.TOURNAMENT) acceptedNames.set(edition, null);
                    }
                }
                const additions = [];
                for (const row of live) {
                    // The combined history powers All Argentine Players and Argentine milestones.
                    if (row.TOURNAMENT_ID === '2084' && row._winnerCountry !== 'ARG' && row._loserCountry !== 'ARG') continue;
                    const key = matchKey(row);
                    if (keys.has(key) || oldKeys.has(legacyKey(row))) continue;
                    keys.add(key);
                    additions.push(normalizeHistoryRow({...row, TOURNAMENT: acceptedNames.get(editionKey(row)) || row.TOURNAMENT}));
                }
                const rows = additions.length ? [...additions, ...base] : base;
                combinedHistory = { base, live, rows };
                return rows;
            }

            const pointsDistribution = window.WTARG_DATA.pointsDistribution;
            const itfDrawSizes = window.WTARG_DATA.itfDrawSizes;
            const wtaDrawSizes = window.WTARG_DATA.wtaDrawSizes;
            const historicalDrawSlots = window.WTARG_DATA.historicalDrawSlots;
            const gsCutoffs = window.WTARG_DATA.gsCutoffs;
            const drawsData = window.WTARG_DATA.draws;
            const drawsTournamentInfo = window.WTARG_DATA.drawsTournamentInfo;
            const _iocToIso2 = {AFG:'af',ALB:'al',ALG:'dz',AND:'ad',ANG:'ao',ARG:'ar',ARM:'am',ASA:'as',AUS:'au',AUT:'at',AZE:'az',BAH:'bs',BAR:'bb',BDI:'bi',BEL:'be',BEN:'bj',BGR:'bg',BIH:'ba',BLR:'by',BOL:'bo',BOT:'bw',BRA:'br',BUL:'bg',CAL:'nc',CAM:'kh',CAN:'ca',CHE:'ch',CHI:'cl',CHL:'cl',CHN:'cn',CIV:'ci',CMR:'cm',COD:'cd',COL:'co',CRC:'cr',CRO:'hr',CUB:'cu',CUW:'cw',CYP:'cy',CZE:'cz',CZS:'cz',DEN:'dk',DEU:'de',DNK:'dk',DOM:'do',DZA:'dz',ECU:'ec',EGY:'eg',ERI:'er',ESA:'sv',ESP:'es',EST:'ee',FIJ:'fj',FIN:'fi',FRA:'fr',FRG:'de',GAB:'ga',GBR:'gb',GEO:'ge',GER:'de',GHA:'gh',GLP:'gp',GRB:'gb',GRE:'gr',GRC:'gr',GUA:'gt',GUF:'gf',HAI:'ht',HKG:'hk',HON:'hn',HRV:'hr',HUN:'hu',IDN:'id',INA:'id',IND:'in',IRI:'ir',IRL:'ie',IRN:'ir',ISR:'il',ITA:'it',JAM:'jm',JOR:'jo',JPN:'jp',KAZ:'kz',KEN:'ke',KGZ:'kg',KHM:'kh',KOR:'kr',KOS:'xk',KSA:'sa',LAO:'la',LAT:'lv',LIE:'li',LTU:'lt',LUX:'lu',LVA:'lv',MAD:'mg',MAR:'ma',MAS:'my',MDA:'md',MEX:'mx',MGL:'mn',MKD:'mk',MLI:'ml',MLT:'mt',MNE:'me',MON:'mc',MRI:'mu',MTQ:'mq',MOZ:'mz',NAM:'na',NCA:'ni',NCD:'nc',NED:'nl',NEP:'np',NET:'nl',NGA:'ng',NGR:'ng',NLD:'nl',NOR:'no',NZL:'nz',OMA:'om',OMN:'om',PAK:'pk',PAN:'pa',PAR:'py',PER:'pe',PHI:'ph',PHL:'ph',PLE:'ps',PNG:'pg',POL:'pl',POR:'pt',PRT:'pt',PRY:'py',PUR:'pr',PYF:'pf',QAT:'qa',ROC:'ru',ROM:'ro',ROU:'ro',RSA:'za',RUS:'ru',SAF:'za',SAM:'ws',SEN:'sn',SGP:'sg',SIN:'sg',SLO:'si',SMR:'sm',SRB:'rs',SRI:'lk',SUI:'ch',SVK:'sk',SVN:'si',SWE:'se',SYR:'sy',TCH:'cz',THA:'th',TKM:'tm',TOG:'tg',TPE:'tw',TRI:'tt',TTO:'tt',TUN:'tn',TUR:'tr',UAE:'ae',UKR:'ua',URU:'uy',USA:'us',UZB:'uz',VEN:'ve',VIE:'vn',XKX:'xk',ZAM:'zm',ZIM:'zw'};
            const _localFlags = new Set(['AHO','YUG','SCG','CIS','URS','GLP']);
            function countryFlag(code, showCode) {
                if (!code || code === '-') return escapeHtml(code || '');
                const rawCode = String(code);
                const upper = rawCode.toUpperCase();
                const safeCode = escapeHtml(rawCode);
                if (_localFlags.has(upper)) {
                    const img = `<img src="data/flags/${upper.toLowerCase()}.svg" alt="${safeCode}" title="${safeCode}" style="display:inline-block;box-sizing:border-box;vertical-align:middle;margin-right:3px;width:18px;height:13px;border:0.5px solid #000;transform:translateY(-1px)">`;
                    return showCode === false ? img : img + safeCode;
                }
                const iso = _iocToIso2[upper];
                if (!iso) return safeCode;
                const img = `<img src="https://purecatamphetamine.github.io/country-flag-icons/3x2/${iso.toUpperCase()}.svg" alt="${safeCode}" title="${safeCode}" style="display:inline-block;box-sizing:border-box;vertical-align:middle;margin-right:3px;width:18px;height:13px;border:0.5px solid #000;transform:translateY(-1px)">`;
                return showCode === false ? img : img + safeCode;
            }
            // Icon swapping is CSS-driven via [data-theme="dark"]; JS only
            // manages the data-theme attribute, localStorage, and the label.
            function _syncHomeDarkBtn(isDark) {
                const lbl = document.getElementById('home-dark-label');
                if (lbl) lbl.textContent = isDark ? 'Light Mode' : 'Dark Mode';
            }
            function toggleDarkMode() {
                const isDark = document.documentElement.getAttribute('data-theme') === 'dark';
                if (isDark) {
                    document.documentElement.removeAttribute('data-theme');
                    localStorage.setItem('theme', 'light');
                } else {
                    document.documentElement.setAttribute('data-theme', 'dark');
                    localStorage.setItem('theme', 'dark');
                }
                _syncHomeDarkBtn(!isDark);
            }
            _syncHomeDarkBtn(document.documentElement.getAttribute('data-theme') === 'dark');

            function toggleMobileMenu() {
                const sidebar = document.getElementById('sidebar');
                sidebar.classList.toggle('mobile-hidden');
            }

            // Close mobile menu when clicking outside
            document.addEventListener('click', function(event) {
                const sidebar = document.getElementById('sidebar');
                const menuToggle = document.querySelector('.mobile-menu-toggle');

                if (window.innerWidth <= 768) {
                    if (!sidebar.contains(event.target) && !menuToggle.contains(event.target)) {
                        sidebar.classList.add('mobile-hidden');
                    }
                }
            });

            function calendarDisplayName(name, presentation) {
                const cleaned = String(name || '').replace(/\s+-\s+(?:Carribean|Caribbean) Islands(?=\))/gi, '')
                    .replace(/\s*\(\s*moved\s+from\b[^)]*\)/gi, '').trim().replace(/^GrandSlam /i, 'Grand Slam ');
                const override = Object.hasOwn(presentation.names, cleaned) ? presentation.names[cleaned] : cleaned;
                return Object.entries(presentation.cities).reduce((text, [from, to]) => text.replaceAll(from, to), override);
            }

            function calendarCountry(name, country, presentation) {
                return Object.entries(presentation.territories)
                    .find(([territory]) => name.includes(territory))?.[1] || country;
            }

            function compactCalendarName(name, presentation) {
                return Object.entries(presentation.compactNames).reduce(
                    (text, [from, to]) => text.replaceAll(from, to), name.replace(/\s+\d+\s*$/, '')
                ).trim();
            }

            // Close mobile menu when tab is clicked
            let homeLocked = false;
            let calendarFiltersInitialized = false;
            function closeAllCalendarDropdowns() {
                const toolbar = document.getElementById('calendar-toolbar');
                if (!toolbar) return;
                toolbar.querySelectorAll('.cal-dd.open').forEach(dd => {
                    dd.classList.remove('open');
                    const btn = dd.querySelector('[data-cal-dd-btn]');
                    if (btn) btn.setAttribute('aria-expanded', 'false');
                });
            }
            function initCalendarDropdowns() {
                const toolbar = document.getElementById('calendar-toolbar');
                if (!toolbar) return;
                if (toolbar.dataset.calDdInit === '1') return;
                toolbar.dataset.calDdInit = '1';

                toolbar.addEventListener('click', function(e) {
                    const all = e.target.closest('.cal-dd-all');
                    if (all) {
                        for (const option of all.parentElement.querySelectorAll('input')) option.checked = true;
                        applyCalendarFilters();
                        return;
                    }
                    const btn = e.target.closest('[data-cal-dd-btn]');
                    if (!btn) return;
                    const dd = btn.closest('.cal-dd');
                    if (!dd) return;
                    const wasOpen = dd.classList.contains('open');
                    closeAllCalendarDropdowns();
                    if (!wasOpen) {
                        dd.classList.add('open');
                        btn.setAttribute('aria-expanded', 'true');
                    }
                    e.preventDefault();
                });

                if (!window.__calendarDdDocInit) {
                    window.__calendarDdDocInit = true;
                    document.addEventListener('click', function(e) {
                        const tb = document.getElementById('calendar-toolbar');
                        if (!tb) return;
                        if (!tb.contains(e.target)) closeAllCalendarDropdowns();
                    });
                    document.addEventListener('keydown', function(e) {
                        if (e.key === 'Escape') closeAllCalendarDropdowns();
                    });
                }
            }
            function initCalendarHorizontalScroll() {
                const view = document.getElementById('view-calendar');
                if (!view) return;
                if (view.dataset.calHScrollInit === '1') return;
                const wrapper = view.querySelector('.table-wrapper');
                if (!wrapper) return;
                view.dataset.calHScrollInit = '1';

                function hasHorizontalOverflow() {
                    return (wrapper.scrollWidth - wrapper.clientWidth) > 2;
                }

                view.addEventListener('wheel', function(e) {
                    if (e.ctrlKey) return;
                    if (e.target && e.target.closest && e.target.closest('.cal-dd-panel')) return;
                    let delta = 0;
                    if (e.deltaX && Math.abs(e.deltaX) > 0) delta = e.deltaX;
                    else if (e.shiftKey && e.deltaY && Math.abs(e.deltaY) > 0) delta = e.deltaY;
                    if (!delta) return;
                    if (!hasHorizontalOverflow()) return;
                    wrapper.scrollLeft += delta;
                    e.preventDefault();
                }, { passive: false });

                wrapper.addEventListener('wheel', function(e) {
                    if (e.ctrlKey) return;
                    if (e.shiftKey) return;
                    if (e.target && e.target.closest && e.target.closest('.cal-dd-panel')) return;
                    if (!hasHorizontalOverflow()) return;
                    if (!e.deltaY || Math.abs(e.deltaY) < 1) return;
                    if (e.deltaX && Math.abs(e.deltaX) > Math.abs(e.deltaY)) return;
                    const before = wrapper.scrollLeft;
                    wrapper.scrollLeft += e.deltaY;
                    if (wrapper.scrollLeft !== before) e.preventDefault();
                }, { passive: false });

                let dragging = false;
                let dragStartX = 0;
                let dragStartScrollLeft = 0;
                wrapper.addEventListener('mousedown', function(e) {
                    if (e.button !== 0) return;
                    if (!hasHorizontalOverflow()) return;
                    dragging = true;
                    wrapper.classList.add('dragging');
                    dragStartX = e.pageX;
                    dragStartScrollLeft = wrapper.scrollLeft;
                });
                window.addEventListener('mouseup', function() {
                    dragging = false;
                    wrapper.classList.remove('dragging');
                });
                window.addEventListener('mousemove', function(e) {
                    if (!dragging) return;
                    const dx = e.pageX - dragStartX;
                    wrapper.scrollLeft = dragStartScrollLeft - dx;
                });

            }
            function setCalendarChangesExpanded(expanded) {
                const toggle = document.getElementById('calendar-changes-toggle');
                const panel = document.getElementById('calendar-changes-panel');
                if (!toggle || !panel) return;
                toggle.setAttribute('aria-expanded', expanded ? 'true' : 'false');
                panel.hidden = !expanded;
            }
            function initCalendarChangesPanel() {
                const toggle = document.getElementById('calendar-changes-toggle');
                const panel = document.getElementById('calendar-changes-panel');
                if (!toggle || !panel || toggle.dataset.initialized === '1') return;
                toggle.dataset.initialized = '1';
                toggle.addEventListener('click', function() {
                    const expanded = toggle.getAttribute('aria-expanded') !== 'true';
                    setCalendarChangesExpanded(expanded);
                    syncUrlStateForTab('calendar', { track: true });
                });
            }
            function applyCalendarFilters() {
                const levelToggles = document.querySelectorAll('[data-cal-filter-toggle]');
                const continentToggles = document.querySelectorAll('[data-cal-continent-toggle]');
                const surfaceToggles = document.querySelectorAll('[data-cal-surface-toggle]');
                if (!levelToggles.length && !continentToggles.length && !surfaceToggles.length) return;

                for (const all of document.querySelectorAll('.cal-dd-all')) {
                    all.setAttribute('aria-pressed', String(!all.parentElement.querySelector('input:not(:checked)')));
                }

                const activeLevels = new Set();
                levelToggles.forEach(cb => { if (cb.checked) activeLevels.add(cb.dataset.calFilterToggle); });

                const activeContinents = new Set();
                continentToggles.forEach(cb => { if (cb.checked) activeContinents.add(cb.dataset.calContinentToggle); });

                const activeSurfaces = new Set();
                surfaceToggles.forEach(cb => { if (cb.checked) activeSurfaces.add(cb.dataset.calSurfaceToggle); });

                document.querySelectorAll('#view-calendar tr[data-cal-row-continent]').forEach(row => {
                    const rowCont = row.dataset.calRowContinent || '';
                    let show = true;
                    if (continentToggles.length && rowCont && !activeContinents.has(rowCont)) show = false;
                    row.style.display = show ? '' : 'none';
                });
                document.querySelectorAll('#view-calendar [data-cal-filter]').forEach(el => {
                    const levelKey = el.dataset.calFilter || '';
                    const contKey = el.dataset.calContinent || '';
                    const surfKey = el.dataset.calSurface || '';

                    let visible = true;
                    if (levelToggles.length && levelKey && !activeLevels.has(levelKey)) visible = false;
                    if (continentToggles.length && contKey && !activeContinents.has(contKey)) visible = false;
                    if (surfaceToggles.length && surfKey && !activeSurfaces.has(surfKey)) visible = false;

                    el.style.display = visible ? '' : 'none';
                });

                syncUrlStateForTab('calendar');
            }
            function initCalendarFilters() {
                if (calendarFiltersInitialized) {
                    applyCalendarFilters();
                    return;
                }
                initCalendarDropdowns();
                initCalendarHorizontalScroll();
                initCalendarChangesPanel();
                const toggles = document.querySelectorAll('[data-cal-filter-toggle], [data-cal-continent-toggle], [data-cal-surface-toggle]');
                if (!toggles.length) return;
                toggles.forEach(cb => cb.addEventListener('change', applyCalendarFilters));
                calendarFiltersInitialized = true;
                applyCalendarFilters();
            }
            function _milestonesCell(items) {
                if (!Array.isArray(items) || !items.length) return '<span class="text-muted">—</span>';
                return items.map(item => `<div class="milestones-achiever"><span class="milestones-position">${escapeHtml(item.position)}-</span> ${playerLink(item.name, {country: 'ARG'})} <span class="milestones-date">(${escapeHtml(item.date)})</span></div>`).join('');
            }

            function _milestonesRenderHistorical() {
                const tbody = document.getElementById('milestones-historical-body');
                if (!tbody) return;
                const metricSelect = document.getElementById('milestones-historical-metric');
                const metric = metricSelect ? metricSelect.value : 'ranked';
                const rows = (window.WTARG_DATA.milestones || {}).historical || [];
                tbody.innerHTML = rows.map(row => `<tr><th scope="row">${escapeHtml(row.year)}</th><td>${_milestonesCell(row[metric])}</td></tr>`).join('');
            }

            function renderMilestonesCareer(player) {
                const career = document.getElementById('milestones-career');
                career.hidden = !player;
                if (!player) return;
                const lastRanked = document.getElementById('milestones-last-ranked');
                lastRanked.hidden = !player.lastRankedWeek;
                lastRanked.textContent = player.lastRankedWeek ? `Last week with WTA ranking: ${player.lastRankedWeek}` : '';
                document.getElementById('milestones-ever-total').textContent = `Total ever WTA points earned: ${player.totalEverPoints}`;
                const expiredRows = player.expiredRows || [];
                const expiredSection = document.getElementById('milestones-expired-section');
                expiredSection.hidden = !expiredRows.length;
                document.getElementById('milestones-expired-body').innerHTML = expiredRows.map(row =>
                    `<tr><td>${escapeHtml(row.date)}</td><td>${escapeHtml(row.tournament)}</td><td>${escapeHtml(row.round)}</td><td>${escapeHtml(row.points)}</td></tr>`
                ).join('');
            }
            function switchTab(tabName) {
                if (tabName === 'home' && homeLocked) {
                    _urlStateSwitching = false;
                    return;
                }
                closeHistoryFilters(false);
                _currentTabName = (tabName || 'home').toString().trim().toLowerCase() || 'home';
                _urlStateSwitching = true;
                document.querySelectorAll('.menu-item').forEach(el => {
                    el.classList.remove('active');
                    el.removeAttribute('aria-current');
                });
                const page = pageForTab(tabName);
                const btn = document.getElementById('btn-' + page);
                if (btn) {
                    btn.classList.add('active');
                    btn.setAttribute('aria-current', 'page');
                }

                if (tabName !== 'home') {
                    homeLocked = true;
                    const homeView = document.getElementById('view-home');
                    if (homeView) homeView.style.display = 'none';
                    document.body.classList.remove('home-mode');
                } else {
                    document.body.classList.add('home-mode');
                }

                document.body.classList.toggle('calendar-mode', page === 'calendar');
                const calendar = document.getElementById('calendar-page');
                calendar.hidden = page !== 'calendar';
                if (!calendar.hidden) {
                    for (const button of calendar.querySelectorAll('.calendar-views button')) {
                        const panelId = button.getAttribute('aria-controls');
                        const selected = panelId === 'view-' + tabName;
                        button.setAttribute('aria-pressed', String(selected));
                        document.getElementById(panelId).hidden = !selected;
                    }
                }

                document.getElementById('view-entrylists').style.display = (tabName === 'entrylists') ? 'flex' : 'none';

                document.getElementById('view-rankings').style.display = (tabName === 'rankings') ? 'flex' : 'none';
                const profile = document.getElementById('view-player');
                if (tabName === 'player') {
                    document.getElementById('milestones-career').hidden = true;
                    document.getElementById('profile-history-results').hidden = true;
                    document.getElementById('profile-points-results').hidden = true;
                } else if (profile.style.display === 'flex') {
                    profilePointsSelection = null;
                    profileHistoryPlayer = '';
                    currentPlayerData = [];
                    _historyPagedMatches = [];
                    document.getElementById('history-body').replaceChildren();
                }
                document.getElementById('view-fedbcup').style.display = (tabName === 'fedbcup') ? 'flex' : 'none';
                document.getElementById('view-tournaments').style.display = (tabName === 'tournaments') ? 'block' : 'none';
                profile.style.display = (tabName === 'player') ? 'flex' : 'none';
                if (tabName !== 'player') document.title = 'WTARG';

                if (tabName === 'entrylists') {
                    setEntryMenuCollapsed(false);
                }
                if (tabName === 'tournaments') updateDraw();
                if (tabName === 'calendar') {
                    initCalendarFilters();
                    void window.refreshCalendar?.();
                }
                if (tabName === 'fedbcup') {
                    void refreshFedBjk();
                }

                applyMobileHistoryLayout();
                syncEntryMenuToggle();

                if (tabName !== 'home' && tabName !== 'player') {
                    try { localStorage.setItem('lastTab', page); } catch(e) {}
                }

                _urlStateSwitching = false;
                restoreAndSyncUrlStateForTab(tabName);

                // Close mobile menu after selecting
                if (window.innerWidth <= 768) {
                    document.getElementById('sidebar').classList.add('mobile-hidden');
                }
            }

            document.body.classList.add('home-mode');
            if (document.readyState === 'loading') document.addEventListener('DOMContentLoaded', initCalendarFilters);
            else initCalendarFilters();

            function createOptionPicker(picker, renderLabel, onChoose) {
                const toggle = picker.querySelector('.picker-toggle');
                const current = picker.querySelector('.picker-current');
                const menu = picker.querySelector('.picker-menu');
                const select = picker.querySelector('select');

                function sync() {
                    renderLabel(current, select.selectedOptions[0]);
                    for (const item of menu.querySelectorAll('.picker-option')) {
                        const selected = item.value === select.value;
                        item.classList.toggle('selected', selected);
                        item.setAttribute('aria-selected', String(selected));
                    }
                }

                function setOpen(open) {
                    menu.hidden = !open;
                    toggle.setAttribute('aria-expanded', String(open));
                    if (open) (menu.querySelector('.selected') || menu.querySelector('.picker-option'))?.focus();
                }

                function addOption(option) {
                    const item = document.createElement('button');
                    item.type = 'button';
                    item.className = 'picker-option';
                    item.value = option.value;
                    item.tabIndex = -1;
                    item.setAttribute('role', 'option');
                    renderLabel(item, option);
                    item.addEventListener('click', () => {
                        select.value = option.value;
                        onChoose(option.value);
                        setOpen(false);
                        toggle.focus();
                    });
                    menu.appendChild(item);
                }

                function rebuild(buildOptions) {
                    const focused = menu.contains(document.activeElement) ? document.activeElement.value : null;
                    menu.replaceChildren();
                    buildOptions(menu, addOption);
                    sync();
                    if (focused !== null) {
                        const replacement = [...menu.querySelectorAll('.picker-option')].find(item => item.value === focused);
                        (replacement || toggle).focus();
                    }
                }

                toggle.addEventListener('click', () => setOpen(menu.hidden));
                toggle.addEventListener('keydown', event => {
                    if (event.key !== 'ArrowDown' && event.key !== 'ArrowUp') return;
                    event.preventDefault();
                    setOpen(true);
                });
                menu.addEventListener('keydown', event => {
                    const options = [...menu.querySelectorAll('.picker-option')];
                    const index = options.indexOf(document.activeElement);
                    if (event.key === 'Escape') {
                        event.preventDefault();
                        setOpen(false);
                        toggle.focus();
                    } else if (event.key === 'ArrowDown' || event.key === 'ArrowUp') {
                        event.preventDefault();
                        const offset = event.key === 'ArrowDown' ? 1 : -1;
                        options[(index + offset + options.length) % options.length]?.focus();
                    } else if (event.key === 'Home' || event.key === 'End') {
                        event.preventDefault();
                        options[event.key === 'Home' ? 0 : options.length - 1]?.focus();
                    } else if (event.key === 'Tab') {
                        setOpen(false);
                        toggle.focus();
                    }
                });
                document.addEventListener('click', event => {
                    if (!picker.contains(event.target)) setOpen(false);
                });
                return {sync, rebuild, close: () => setOpen(false)};
            }

            const fedBjkSeries = document.getElementById('fedbcup-series');
            const fedBjkRecords = document.getElementById('fedbcup-records');
            const fedBjkSeriesToggle = document.getElementById('fedbcup-series-toggle');
            const fedBjkRecordsToggle = document.getElementById('fedbcup-records-toggle');
            const fedBjkRecordTables = fedBjkRecords.querySelectorAll('table');
            const fedBjkMobileRecords = window.matchMedia('(max-width: 768px)');
            const fedBjkRecordHeader = document.getElementById('fedbcup-record-picker');
            const fedBjkRecordSelect = fedBjkRecordHeader.querySelector('select');
            fedBjkSeriesToggle.onclick = () => showFedBjkRecords(false);
            fedBjkRecordsToggle.onclick = () => showFedBjkRecords(true);

            for (const table of fedBjkRecordTables) {
                const title = table.querySelector('.desktop-only');
                fedBjkRecordSelect.add(new Option(title.textContent, table.dataset.record));
            }
            const fedBjkRecordPicker = createOptionPicker(fedBjkRecordHeader, (label, option) => {
                label.textContent = option.textContent;
            }, () => {
                syncFedBjkRecordLayout();
                fedBjkRecordPicker.sync();
                window.scrollTo(0, 0);
            });
            fedBjkRecordPicker.rebuild((menu, addOption) => [...fedBjkRecordSelect.options].forEach(addOption));
            window.addEventListener('wtarg-language-change', fedBjkRecordPicker.sync);

            function syncFedBjkRecordLayout() {
                for (const table of fedBjkRecordTables) {
                    const selected = table.dataset.record === fedBjkRecordSelect.value;
                    table.parentElement.hidden = fedBjkMobileRecords.matches && !selected;
                    if (selected && !table.contains(fedBjkRecordHeader)) {
                        table.tHead.rows[0].cells[1].append(fedBjkRecordHeader);
                    }
                }
            }

            fedBjkMobileRecords.addEventListener('change', syncFedBjkRecordLayout);
            syncFedBjkRecordLayout();

            function showFedBjkRecords(show) {
                fedBjkRecordPicker.close();
                fedBjkSeries.hidden = show;
                fedBjkRecords.hidden = !show;
                fedBjkSeriesToggle.setAttribute('aria-pressed', String(!show));
                fedBjkRecordsToggle.setAttribute('aria-pressed', String(show));
                syncFedBjkSeriesWidths();
                if (show) renderFedBjkRecords();
                syncUrlStateForTab('fedbcup');
            }

            function renderFedBjkRecords() {
                const players = new Map();
                // Include completed matches even when the Series filters hide them.
                for (const row of fedBjkSeries.querySelectorAll('tbody tr[data-result="W"], tbody tr[data-result="L"]')) {
                    const tie = row.closest('.bjkc-series-block').dataset.tieKey;
                    const discipline = row.dataset.type === 'S' ? 'singles' : 'doubles';
                    const result = row.dataset.result === 'W' ? 'wins' : 'losses';
                    for (const name of row.dataset.player.split('|')) {
                        if (!name) continue;
                        if (!players.has(name)) {
                            players.set(name, {
                                name, ties: new Set(),
                                total: {wins: 0, losses: 0},
                                singles: {wins: 0, losses: 0},
                                doubles: {wins: 0, losses: 0}
                            });
                        }
                        const player = players.get(name);
                        player.ties.add(tie);
                        player.total[result]++;
                        player[discipline][result]++;
                    }
                }

                for (const table of fedBjkRecordTables) {
                    const category = table.dataset.record;
                    const ties = category === 'ties';
                    const standings = [...players.values()].map(player => ({
                        name: player.name,
                        count: ties ? player.ties.size : player[category].wins,
                        losses: ties ? 0 : player[category].losses
                    })).filter(player => player.count || player.losses);
                    standings.sort((a, b) => b.count - a.count || a.losses - b.losses || a.name.localeCompare(b.name));

                    let rank = 0;
                    table.tBodies[0].innerHTML = standings.map(({name, count, losses}, index) => {
                        if (count !== standings[index - 1]?.count) rank = index + 1;
                        const record = ties ? count : `${count}–${losses}`;
                        return `<tr><td>${rank}</td><td>${playerLink(name, {country: 'ARG'})}</td><td>${record}</td></tr>`;
                    }).join('') || '<tr><td colspan="3">No results found</td></tr>';
                }
            }

            const fedBjkPlayerSelect = document.getElementById('fedbcup-player-filter');
            const fedBjkCaptainSelect = document.getElementById('fedbcup-captain-filter');
            const fedBjkCountrySelect = document.getElementById('fedbcup-country-filter');
            const fedBjkSurfaceSelect = document.getElementById('fedbcup-surface-filter');
            function createFedBjkPicker(select, allLabel, translateOptions = false) {
                const picker = createOptionPicker(select.parentElement, (label, option) => {
                    label.translate = !option?.value || translateOptions;
                    label.textContent = option?.value ? option.textContent : allLabel;
                    if (select === fedBjkCountrySelect && option?.value) {
                        label.insertAdjacentHTML('afterbegin', countryFlag(option.value, false));
                        label.querySelector('img')?.setAttribute('aria-hidden', 'true');
                    }
                    if (option?.dataset.surface) {
                        const dot = document.createElement('span');
                        dot.className = 'archive-court';
                        dot.dataset.surface = option.dataset.surface;
                        label.prepend(dot);
                    }
                }, filterFedBjk);
                picker.rebuild((menu, addOption) => [...select.options].forEach(addOption));
                return picker;
            }

            const fedBjkPlayerPicker = createFedBjkPicker(fedBjkPlayerSelect, 'All Players');
            const fedBjkCaptainPicker = createFedBjkPicker(fedBjkCaptainSelect, 'All Captains');
            const fedBjkCountryPicker = createFedBjkPicker(fedBjkCountrySelect, 'All Countries', true);
            const fedBjkSurfacePicker = createFedBjkPicker(fedBjkSurfaceSelect, 'All Surfaces', true);

            function populateFedBjkCountries() {
                const countries = new Map();
                for (const block of document.querySelectorAll('.bjkc-series-block')) {
                    // Older saved pages only have the flag and the opponent table heading.
                    const code = block.dataset.opponent || block.querySelector('.bjkc-header-title img')?.alt;
                    if (!code) continue;
                    block.dataset.opponent = code;
                    const name = block.dataset.opponentName || block.querySelector('thead th:last-child')?.textContent.trim();
                    if (!countries.has(code)) countries.set(code, name || code);
                }
                const translate = window.WTARG_I18N?.translate || (name => name);
                const ordered = [...countries].sort((a, b) => translate(a[1]).localeCompare(translate(b[1])));
                const selected = fedBjkCountrySelect.value;
                fedBjkCountrySelect.options.length = 1;
                for (const [code, name] of ordered) fedBjkCountrySelect.add(new Option(name, code));
                fedBjkCountrySelect.value = selected;
                fedBjkCountryPicker.rebuild((menu, addOption) => [...fedBjkCountrySelect.options].forEach(addOption));
            }

            function fedBjkDebutName(row) {
                return (row.cells[1].querySelector('.desktop-only, a') || row.cells[1]).textContent.trim();
            }

            function populateFedBjkPlayers(ties = []) {
                const select = fedBjkPlayerSelect;
                const selected = select.value;
                const rows = [...document.getElementById('national-body').rows];
                const number = row => Number(row.cells[0].textContent);
                const digits = Math.max(2, String(Math.max(0, ...rows.map(number))).length);
                const names = new Set(window.WTARG_DATA.bjkcPlayers);
                for (const tie of ties) {
                    for (const match of tie.matches) {
                        for (const player of match.players || []) names.add(fedBjkName(player));
                    }
                }
                select.options.length = 1;
                for (const row of rows.sort((a, b) => number(a) - number(b))) {
                    const name = fedBjkDebutName(row);
                    const label = '#' + String(number(row)).padStart(digits, '0');
                    names.delete(name);
                    select.add(new Option(label + ' ' + name, name));
                }
                // A scheduled player can appear in a tie before playing her first match.
                for (const name of names) {
                    if (name) select.add(new Option(name, name));
                }
                if (selected) select.value = selected;
                fedBjkPlayerPicker.rebuild((menu, addOption) => [...select.options].forEach(addOption));
            }

            function fedBjkName(player) {
                return getDisplayNameForIdentity('bjkc', player.id, player.name);
            }

            function fedBjkLinks(players) {
                return players.map(player => playerLink(fedBjkName(player),
                    {source: 'bjkc', id: player.id, country: player.country})).join(' / ');
            }

            function appendFedBjkDebuts(ties) {
                const table = document.getElementById('national-body');
                if (!table) return;
                const saved = [...table.rows].filter(row => !row.hasAttribute('data-live-debut'));
                const seen = new Set(saved.map(row => normalizeSearchText(fedBjkDebutName(row))));
                const cutoff = saved.map(row => row.cells[2]?.textContent.trim()).filter(Boolean).sort().at(-1) || '';
                let number = Math.max(0, ...saved.map(row => Number(row.cells[0]?.textContent) || 0));
                for (const row of table.querySelectorAll('[data-live-debut]')) row.remove();
                const matches = ties.flatMap(tie => tie.matches.map(match => ({ ...match, tie })))
                    .filter(match => match.score && match.started && /^\d{4}-\d{2}-\d{2}$/.test(match.date) && match.date > cutoff)
                    .sort((a, b) => a.date.localeCompare(b.date) || a.started.localeCompare(b.started) || a.order - b.order);
                for (const match of matches) {
                    const players = match.players.map(player => ({ ...player, displayName: fedBjkName(player) }));
                    const debuts = players.filter(player => player.displayName && !seen.has(normalizeSearchText(player.displayName)))
                        .sort((a, b) => a.surname.localeCompare(b.surname) || a.displayName.localeCompare(b.displayName));
                    for (const player of debuts) {
                        seen.add(normalizeSearchText(player.displayName));
                        const row = table.insertRow();
                        row.dataset.liveDebut = '1';
                        row.insertCell().textContent = String(++number);
                        const playerCell = row.insertCell();
                        playerCell.style.fontWeight = 'bold';
                        playerCell.innerHTML = fedBjkLinks([player]);
                        if (debuts.length > 1) {
                            const note = document.createElement('small');
                            note.textContent = ' Debuted together';
                            playerCell.append(note);
                        }
                        row.insertCell().textContent = match.date;
                        row.insertCell().textContent = match.tie.title;
                        row.insertCell().innerHTML = fedBjkLinks(players.filter(partner => partner !== player));
                        row.insertCell().innerHTML = fedBjkLinks(match.opponents);
                        const score = row.insertCell();
                        score.className = match.result === 'W' ? 'score-win' : 'score-loss';
                        const badge = document.createElement('span');
                        badge.className = 'score-badge';
                        badge.textContent = match.score;
                        score.append(badge);
                    }
                }
            }

            function addFedBjkSurface(header, court) {
                const info = courtSurfaceInfo(court.surface, court.inOrOutdoor);
                const block = header.closest('.bjkc-series-block');
                block.dataset.setting = info.setting.toLowerCase();
                block.dataset.surface = info.surfaceClass;
                header.insertAdjacentHTML('beforeend', courtSurfaceLabel(info, true));
            }

            for (const header of document.querySelectorAll('.bjkc-header-meta')) {
                addFedBjkSurface(header, header.dataset);
            }

            function populateFedBjkSurfaces() {
                const courts = new Map();
                const settings = new Set();
                for (const block of document.querySelectorAll('.bjkc-series-block')) {
                    const {surface, setting} = block.dataset;
                    if (!setting) continue;
                    settings.add(setting);
                    if (surface) courts.set(`${surface}-${setting}`, surface);
                }
                const selected = fedBjkSurfaceSelect.value;
                fedBjkSurfaceSelect.options.length = 1;
                for (const [key, surface] of [...courts].sort()) {
                    const name = surface[0].toUpperCase() + surface.slice(1);
                    const setting = key.endsWith('-indoor') ? 'Indoor' : 'Outdoor';
                    const option = new Option(`${name} (${setting})`, key);
                    option.dataset.surface = name;
                    fedBjkSurfaceSelect.add(option);
                }
                if (settings.has('indoor')) fedBjkSurfaceSelect.add(new Option('Indoor', 'indoor'));
                if (settings.has('outdoor')) fedBjkSurfaceSelect.add(new Option('Outdoor', 'outdoor'));
                fedBjkSurfaceSelect.value = selected;
                fedBjkSurfacePicker.rebuild((menu, addOption) => [...fedBjkSurfaceSelect.options].forEach(addOption));
            }

            function updateFedBjkTieScore(block) {
                const wins = block.querySelectorAll('tbody [data-result="W"]').length;
                const losses = block.querySelectorAll('tbody [data-result="L"]').length;
                const badge = block.querySelector('.bjkc-tie-score');
                badge.textContent = `${wins}-${losses}`;
                // Older ties could have five matches. Count the team ahead, once it has at least two wins.
                const decided = wins !== losses && Math.max(wins, losses) >= 2;
                badge.dataset.tieResult = decided ? (wins > losses ? 'W' : 'L') : '';
                badge.style.background = wins > losses ? '#bbf7d0' : '#fecaca';
                badge.style.color = wins > losses ? '#166534' : '#991b1b';
            }

            let fedBjkSavedAt = '';
            async function refreshFedBjk() {
                const feed = await window.readSharedWtaSnapshot?.('bjkc');
                if (_currentTabName !== 'fedbcup' || feed?.schema_version !== 1 || !Array.isArray(feed.ties) ||
                    feed.saved_at === fedBjkSavedAt) return;
                const container = document.getElementById('fedbcup-view-series');
                const blocks = new Map([...container.querySelectorAll('[data-tie-key]')].map(block => [block.dataset.tieKey, block]));
                let playedCount = container.querySelectorAll('details.bjkc-series-block').length;
                const currentCaptain = fedBjkCaptainSelect.options[fedBjkCaptainSelect.options.length - 1].value;
                const ties = feed.ties.filter(tie => typeof tie.key === 'string' && Array.isArray(tie.matches));
                for (const tie of ties.sort((a, b) => String(a.date).localeCompare(String(b.date)))) {
                    let block = blocks.get(tie.key);
                    if (block?.classList.contains('bjkc-walkover')) continue;
                    if (!block) {
                        const country = tie.country || tie.matches[0]?.opponents?.[0]?.country;
                        const opponent = tie.opponent || country || '';
                        const flag = countryFlag(country, false);
                        const captain = tie.captain || currentCaptain;
                        const footer = captain ? '<tfoot><tr><td colspan="3"><span>Captain:</span> ' +
                            `<span translate="no">${escapeHtml(captain)}</span></td></tr></tfoot>` : '';
                        block = document.createElement('details');
                        block.className = 'bjkc-series-block';
                        block.dataset.tieKey = tie.key;
                        block.dataset.captain = captain;
                        block.dataset.opponent = country || '';
                        block.dataset.opponentName = opponent;
                        const number = String(++playedCount).padStart(3, '0');
                        block.innerHTML = '<summary class="bjkc-series-header"><span class="bjkc-header-meta">' +
                            `<span class="bjkc-tie-number">#${number}</span><span class="bjkc-header-date"></span></span>` +
                            '<span class="bjkc-header-title"></span><span class="bjkc-header-side"><span class="bjkc-tie-score"></span>' +
                            '</span><span class="bjkc-header-arrow" aria-hidden="true"></span></summary>' +
                            '<div class="content-card"><div class="table-wrapper"><table class="bjkc-series-table">' +
                            '<thead><tr>' +
                            `<th>${countryFlag('ARG', false)} Argentina</th><th>SCORE</th><th>${flag} ${escapeHtml(opponent)}</th>` +
                            `</tr></thead><tbody></tbody>${footer}</table></div></div>`;
                        block.querySelector('.bjkc-header-date').textContent = tie.date;
                        addFedBjkSurface(block.querySelector('.bjkc-header-meta'), tie);
                        const title = block.querySelector('.bjkc-header-title');
                        title.textContent = /\bvs\b/i.test(tie.title) ? tie.title : `${tie.title} vs ${opponent}`;
                        title.insertAdjacentHTML('beforeend', ' ' + flag);
                        container.prepend(block);
                        blocks.set(tie.key, block);
                    }
                    const body = block.querySelector('tbody');
                    for (const row of body.querySelectorAll('[data-live-match]')) row.remove();
                    const existing = new Set([...body.rows].map(row => row.dataset.matchId));
                    for (const match of tie.matches) {
                        if (existing.has(match.id) || !Array.isArray(match.players) || !Array.isArray(match.opponents)) continue;
                        const names = match.players.map(fedBjkName);
                        const row = body.insertRow();
                        row.dataset.matchId = match.id;
                        row.dataset.liveMatch = '1';
                        row.dataset.player = names.join('|');
                        row.dataset.type = names.length > 1 ? 'D' : 'S';
                        row.dataset.result = match.score ? match.result : '';
                        row.insertCell().innerHTML = fedBjkLinks(match.players);
                        row.cells[0].style.fontWeight = 'bold';
                        const score = row.insertCell();
                        score.className = match.score ? (match.result === 'W' ? 'score-win' : 'score-loss') : '';
                        const badge = document.createElement('span');
                        badge.className = 'score-badge';
                        badge.textContent = [match.score, match.status && `(${match.status})`].filter(Boolean).join(' ');
                        score.append(badge);
                        row.insertCell().innerHTML = fedBjkLinks(match.opponents);
                    }
                    updateFedBjkTieScore(block);
                }
                appendFedBjkDebuts(ties);
                populateFedBjkPlayers(ties);
                populateFedBjkCountries();
                populateFedBjkSurfaces();
                fedBjkSavedAt = feed.saved_at;
                _fedBjkSeriesWidth = 0;
                filterFedBjk();
                syncFedBjkSeriesWidths();
                if (!fedBjkRecords.hidden) renderFedBjkRecords();
            }

            let _fedBjkSeriesWidth = 0;
            function syncFedBjkSeriesWidths() {
                const view = document.getElementById('view-fedbcup');
                const series = document.getElementById('fedbcup-view-series');
                if (!view || !series) return;
                if (window.innerWidth <= 768) {
                    view.style.removeProperty('--bjkc-series-width');
                    return;
                }
                if (_fedBjkSeriesWidth) {
                    view.style.setProperty('--bjkc-series-width', _fedBjkSeriesWidth + 'px');
                    return;
                }
                if (getComputedStyle(view).display === 'none') return;

                const blocks = Array.from(series.querySelectorAll('details.bjkc-series-block'));
                if (!blocks.length) return;
                // A direct link to Records can arrive before the first Series measurement.
                const wasHidden = fedBjkSeries.hidden;
                fedBjkSeries.hidden = false;
                const openStates = blocks.map(function(block) { return block.open; });
                view.style.removeProperty('--bjkc-series-width');
                blocks.forEach(function(block) { block.open = true; });

                _fedBjkSeriesWidth = Math.ceil(blocks.reduce(function(widest, block) {
                    const header = block.querySelector('.bjkc-series-header');
                    const table = block.querySelector('.bjkc-series-table');
                    return Math.max(
                        widest,
                        block.scrollWidth,
                        header ? header.scrollWidth : 0,
                        table ? table.scrollWidth : 0
                    );
                }, 0));

                blocks.forEach(function(block, index) { block.open = openStates[index]; });
                fedBjkSeries.hidden = wasHidden;
                if (_fedBjkSeriesWidth) {
                    view.style.setProperty('--bjkc-series-width', _fedBjkSeriesWidth + 'px');
                }
            }

            populateFedBjkPlayers();
            populateFedBjkCountries();
            populateFedBjkSurfaces();
            window.addEventListener('wtarg-language-change', populateFedBjkCountries);
            filterFedBjk();

            function filterFedBjk() {
                const player = fedBjkPlayerSelect.value;
                const captain = fedBjkCaptainSelect.value;
                const country = fedBjkCountrySelect.value;
                const surface = fedBjkSurfaceSelect.value;
                fedBjkPlayerPicker.sync();
                fedBjkCaptainPicker.sync();
                fedBjkCountryPicker.sync();
                fedBjkSurfacePicker.sync();
                const visibleBlocks = [];
                let sw = 0, sl = 0, dw = 0, dl = 0, seriesWins = 0, seriesLosses = 0;
                let hasResults = false;
                for (const block of document.querySelectorAll('.bjkc-series-block')) {
                    const matchesSurface = !surface || surface === block.dataset.setting ||
                        surface === `${block.dataset.surface}-${block.dataset.setting}`;
                    const matchesTie = matchesSurface && (!captain || block.dataset.captain === captain) &&
                        (!country || block.dataset.opponent === country);
                    let visible = matchesTie && !player;
                    for (const row of block.querySelectorAll('tbody tr')) {
                        const matchesPlayer = !player || (row.dataset.player || '').split('|').includes(player);
                        row.style.display = matchesPlayer ? '' : 'none';
                        if (!matchesTie || !matchesPlayer) continue;
                        visible = true;
                        if (!row.dataset.result) continue;
                        if (row.dataset.type === 'S') {
                            if (row.dataset.result === 'W') sw++;
                            else sl++;
                        } else if (row.dataset.result === 'W') dw++;
                        else dl++;
                    }
                    block.style.display = visible ? '' : 'none';
                    if (!visible) continue;
                    hasResults = true;
                    if (block.classList.contains('bjkc-walkover')) continue;
                    const badge = block.querySelector('.bjkc-tie-score');
                    if (!badge.hasAttribute('data-tie-result')) updateFedBjkTieScore(block);
                    if (badge.dataset.tieResult === 'W') seriesWins++;
                    if (badge.dataset.tieResult === 'L') seriesLosses++;
                    visibleBlocks.push(block);
                }
                visibleBlocks.forEach(function(block, index) { block.open = index === 0; });
                document.getElementById('fedbcup-empty').hidden = hasResults;
                document.getElementById('fedbcup-singles-record').textContent = `${sw}-${sl}`;
                document.getElementById('fedbcup-doubles-record').textContent = `${dw}-${dl}`;
                document.getElementById('fedbcup-series-record').textContent = `${seriesWins}-${seriesLosses}`;
                syncUrlStateForTab('fedbcup');
            }

            function applyMobileHistoryLayout() {
                const historyLayout = document.querySelector('#profile-history .history-layout');
                if (!historyLayout) return;

                const filterPanel = historyLayout.querySelector('.filter-panel');
                const historyContent = historyLayout.querySelector('.history-content');
                if (!filterPanel || !historyContent) return;

                // The panel stays in the desktop rail in the DOM; mobile CSS presents it as a sheet.
                if (historyContent.contains(filterPanel)) {
                    historyLayout.insertBefore(filterPanel, historyContent);
                }
                syncHistoryFilterSheetMode();
            }

            let _historyFilterReturnFocus = null;
            let historyFiltersMobile = null;

            function getHistoryActiveFilterCount(filterState) {
                const state = filterState || getHistoryFilterSelectionState();
                const multiValueKeys = [
                    'surfaces', 'rounds', 'results', 'years', 'categories',
                    'opponentCountries', 'playerEntries', 'seeds'
                ];
                let count = multiValueKeys.reduce((total, key) => total + state[key].length, 0);
                if (state.tournament) count += 1;
                if (state.opponent) count += 1;
                if (state.asRankVal !== null) count += 1;
                if (state.vsRankVal !== null) count += 1;
                return count;
            }

            function updateHistoryMobileFilterButton(filterState) {
                const button = document.getElementById('history-mobile-filter-btn');
                const label = document.getElementById('history-mobile-filter-label');
                if (!button || !label) return;
                const count = getHistoryActiveFilterCount(filterState);
                label.textContent = count ? `Filters · ${count}` : 'Filters';
                button.classList.toggle('has-active-filters', count > 0);
                button.setAttribute('aria-label', count ? `Filters, ${count} active` : 'Filters, no active filters');
            }

            function syncHistoryFilterSheetMode() {
                const panel = document.getElementById('history-filter-panel');
                const button = document.getElementById('history-mobile-filter-btn');
                if (!panel || !button) return;
                const mobile = window.innerWidth <= 768;
                if (mobile !== historyFiltersMobile) {
                    historyFiltersMobile = mobile;
                    panel.querySelectorAll('.history-filter-dropdown').forEach(dropdown => {
                        dropdown.open = false;
                    });
                }
                const available = mobile;
                if (!available) document.body.classList.remove('history-filters-open');
                const isOpen = available && document.body.classList.contains('history-filters-open');
                button.setAttribute('aria-expanded', isOpen ? 'true' : 'false');
                if (mobile) {
                    panel.setAttribute('role', 'dialog');
                    panel.setAttribute('aria-modal', 'true');
                    panel.setAttribute('aria-labelledby', 'history-filter-sheet-title');
                    panel.setAttribute('aria-hidden', isOpen ? 'false' : 'true');
                } else {
                    panel.removeAttribute('role');
                    panel.removeAttribute('aria-modal');
                    panel.removeAttribute('aria-labelledby');
                    panel.removeAttribute('aria-hidden');
                }
            }

            function openHistoryFilters() {
                if (window.innerWidth > 768) return;
                _historyFilterReturnFocus = document.activeElement;
                document.body.classList.add('history-filters-open');
                syncHistoryFilterSheetMode();
                const closeButton = document.querySelector('.history-filter-sheet-close');
                if (closeButton) requestAnimationFrame(() => closeButton.focus({ preventScroll: true }));
            }

            function closeHistoryFilters(restoreFocus = true) {
                const wasOpen = document.body.classList.contains('history-filters-open');
                document.body.classList.remove('history-filters-open');
                if (wasOpen) historyFilterPanel.querySelectorAll('.history-filter-dropdown[open]').forEach(dropdown => {
                    dropdown.open = false;
                });
                syncHistoryFilterSheetMode();
                if (restoreFocus && wasOpen && _historyFilterReturnFocus && document.contains(_historyFilterReturnFocus)) {
                    _historyFilterReturnFocus.focus({ preventScroll: true });
                }
                _historyFilterReturnFocus = null;
            }

            document.addEventListener('keydown', function(event) {
                if (!event.defaultPrevented && event.key === 'Escape' && document.body.classList.contains('history-filters-open')) {
                    closeHistoryFilters();
                }
            });

            function formatSeed(seed) {
                if (seed === null || seed === undefined) return '';
                const text = String(seed).trim();
                if (!text) return '';
                const num = Number(text);
                if (!Number.isNaN(num) && Number.isInteger(num)) {
                    return String(num);
                }
                return text;
            }

            function buildHistoryPlayerCell(row, side) {
                const name = getDisplayName(row[side + 'Name']);
                const rankText = String(row[side + 'Rank'] || '').trim();
                const rankHtml = rankText && rankText !== '-' ? `#${escapeHtml(rankText)}` : (name === 'Bye' ? '' : '# -');
                const country = String(row[side + 'Country'] || '').trim();
                const flagHtml = country && country !== '-' ? countryFlag(country, false) : '';
                const seed = formatSeed(row[side + 'Seed']);
                const entry = row[side + 'Entry'];
                const details = [entry, seed].filter(value => value && value !== '0').join('/');
                const label = details ? ` <span class="history-entry">(${escapeHtml(details)})</span>` : '';
                return `<span class="history-player-cell">
                    <span class="history-player-rank">${rankHtml}</span>
                    <span class="history-player-flag">${flagHtml}</span>
                    <span class="history-player-name">${playerLink(name, {
                        source: historyPlayerSource(row, side), id: row[side + 'Id'], country
                    })}${label}</span>
                </span>`;
            }

            const _drItfDrawLookup = {};
            itfDrawSizes.forEach(t => {
                const key = (t.tournamentName || '') + '|' + (t.date || '');
                _drItfDrawLookup[key] = t.mainDrawSize;
                const weekMatch = (t.tournamentName || '').match(/^(.+?)\s*\(Week \d+\)$/);
                if (weekMatch) {
                    _drItfDrawLookup[weekMatch[1].trim() + '|' + (t.date || '')] = t.mainDrawSize;
                }
            });
            const _drWtaDrawLookup = {};
            wtaDrawSizes.forEach(t => {
                if (!t.tournamentId) return;
                const normId = String(parseInt(t.tournamentId) || t.tournamentId);
                _drWtaDrawLookup[normId] = t.mainDrawSize;
            });
            const _drCategoryDrawSize = {
                'GS': 128, 'WTA 1000': 96,
                'WTA 500': 32, 'WTA 250': 32, 'WTA 125': 32,
                '125K': 32, '125K Series': 32,
                'W100': 32, 'W75': 32, 'W50': 32, 'W35': 32, 'W15': 32
            };
            function _drHistoricalKeys(tournamentId, date, tournamentName) {
                const year = String(date || '').slice(0, 4);
                if (!year) return [];
                const keys = [];
                if (tournamentId) {
                    const normId = String(parseInt(tournamentId) || tournamentId).trim();
                    if (normId) keys.push('id|' + normId + '|' + year);
                }
                const normName = String(tournamentName || '').trim().toUpperCase();
                if (normName) keys.push('name|' + normName + '|' + year);
                return keys;
            }
            function _drHistoricalDrawSize(tournamentId, date, tournamentName) {
                const keys = _drHistoricalKeys(tournamentId, date, tournamentName);
                for (const key of keys) {
                    const slotSize = historicalDrawSlots[key];
                    if (slotSize) return slotSize;
                }
                return null;
            }
            function _drResolveDrawSize(tournamentId, date, tournamentName, category, matchType) {
                if ((matchType === 'WTA' || matchType === 'GS') && tournamentId) {
                    const normId = String(parseInt(tournamentId) || tournamentId);
                    const sz = _drWtaDrawLookup[normId];
                    if (sz) return sz;
                }
                if (matchType === 'WTA' || matchType === 'GS') {
                    const sz = _drHistoricalDrawSize(tournamentId, date, tournamentName);
                    if (sz) return sz;
                }
                if (matchType === 'ITF') {
                    const sz = _drItfDrawLookup[(tournamentName || '') + '|' + (date || '')];
                    if (sz) return sz;
                    const historicalSz = _drHistoricalDrawSize(tournamentId, date, tournamentName);
                    if (historicalSz) return historicalSz;
                }
                return _drCategoryDrawSize[category] || 32;
            }

            function displayRound(round, tournamentId, date, tournamentName, category, matchType, draw) {
                if (!round) return '';
                const roundText = (round || '').toString().trim();
                const roundUpper = roundText.toUpperCase();
                if (roundUpper.startsWith('ROUND ROBIN')) return 'RR';
                const qualifyingRound = roundUpper.match(/^Q(?:R)?(\d+)$/);
                if (qualifyingRound) return 'QR' + qualifyingRound[1];
                // Qualifying draw: keep one canonical QR1/QR2/QR3 notation.
                if (draw === 'Q') {
                    const _qMap = {'1st Round':'QR1','2nd Round':'QR2','3rd Round':'QR3','4th Round':'QR4'};
                    return _qMap[roundText] || roundText;
                }
                // Team/non-individual draws: normalize round names
                if (draw !== 'M') {
                    const _tMap = {'Round Robin':'RR','Last 32':'R32','Last 16':'R16','Last 8':'QF','Quarter Finals':'QF','Semi Finals':'SF','Final':'F'};
                    return _tMap[roundText] || roundText;
                }
                if (roundText === 'Final') return 'F';
                if (roundText === 'Semi-finals' || roundText === 'Semi Finals') return 'SF';
                if (roundText === 'Quarter-finals' || roundText === 'Quarter Finals') return 'QF';
                const drawSize = _drResolveDrawSize(tournamentId, date, tournamentName, category, matchType);
                const _ordinalNum = {'1st Round':1,'2nd Round':2,'3rd Round':3,'4th Round':4,'5th Round':5}[roundText];
                if (_ordinalNum !== undefined) {
                    const nextPow2 = Math.pow(2, Math.ceil(Math.log2(drawSize)));
                    const n = nextPow2 / Math.pow(2, _ordinalNum - 1);
                    if (n <= 2) return 'F';
                    if (n <= 4) return 'SF';
                    if (n <= 8) return 'QF';
                    return 'R' + n;
                }
                return roundText;
            }

            // Format date string to yyyy-MM-dd
            function formatDate(dateStr) {
                if (!dateStr) return '';
                const parts = dateStr.split('/');
                if (parts.length === 3) {
                    return parts[2] + '-' + parts[1].padStart(2, '0') + '-' + parts[0].padStart(2, '0');
                }
                const d = new Date(dateStr);
                if (isNaN(d)) return dateStr;
                return d.getFullYear() + '-' + String(d.getMonth() + 1).padStart(2, '0') + '-' + String(d.getDate()).padStart(2, '0');
            }

            // Helper function to get display name from player mapping
            // Build reverse lookup cache for O(1) name resolution
            const _displayNameCache = {};
            const _displayNameBySourceId = {wta: {}, itf: {}, bjkc: {}};
            const _ambiguousNameKeys = new Set();
            (function() {
                function registerSourceId(source, playerId, canonicalName) {
                    const sourceKey = (source || '').toString().trim().toLowerCase();
                    const id = (playerId || '').toString().trim();
                    const display = (canonicalName || '').toString().trim();
                    if (!sourceKey || !id || !display || !_displayNameBySourceId[sourceKey]) return;
                    _displayNameBySourceId[sourceKey][id] = display;
                }

                function registerName(canonicalName, rawName) {
                    const canonical = (canonicalName || '').toString().trim();
                    const raw = (rawName || '').toString().trim();
                    if (!canonical && !raw) return;
                    const display = canonical || raw;
                    _displayNameCache[display.toUpperCase()] = display;
                    if (raw) {
                        const rawKey = raw.toUpperCase();
                        if (_ambiguousNameKeys.has(rawKey)) return;
                        const previous = _displayNameCache[rawKey];
                        if (previous && previous !== display) {
                            delete _displayNameCache[rawKey];
                            _ambiguousNameKeys.add(rawKey);
                        } else {
                            _displayNameCache[rawKey] = display;
                        }
                    }
                }

                if (Array.isArray(playerMapping)) {
                    for (const item of playerMapping) {
                        if (!item || typeof item !== 'object') continue;
                        const canonical = item.presentation_name || item.display_name || item.wta_name || item.itf_name || item.bjkc_name || '';
                        if (!canonical) continue;
                        registerSourceId('wta', item.wta_id, canonical);
                        registerSourceId('itf', item.itf_id, canonical);
                        registerSourceId('bjkc', item.bjkc_id, canonical);
                        (item.additional_wta_ids || []).forEach(id => registerSourceId('wta', id, canonical));
                        (item.additional_itf_ids || []).forEach(id => registerSourceId('itf', id, canonical));
                        (item.additional_bjkc_ids || []).forEach(id => registerSourceId('bjkc', id, canonical));
                        registerName(canonical, canonical);
                        registerName(canonical, item.display_name);
                        registerName(canonical, item.wta_name);
                        registerName(canonical, item.itf_name);
                        registerName(canonical, item.bjkc_name);
                        if (Array.isArray(item.aliases)) {
                            for (const alias of item.aliases) {
                                registerName(canonical, alias);
                            }
                        }
                    }
                } else {
                    for (const [displayName, aliases] of Object.entries(playerMapping)) {
                        if (!displayName) continue;
                        registerName(displayName, displayName);
                        if (!Array.isArray(aliases)) continue;
                        for (const alias of aliases) {
                            registerName(displayName, alias);
                        }
                    }
                }
            })();

            function findDisplayNameForIdentity(source, playerId, rawName) {
                const sourceKey = (source || '').toString().trim().toLowerCase();
                const id = (playerId || '').toString().trim();
                const byId = _displayNameBySourceId[sourceKey];
                if (byId && id && Object.hasOwn(byId, id)) return byId[id];
                const key = (rawName || '').toString().trim().toUpperCase();
                return _ambiguousNameKeys.has(key) ? '' : _displayNameCache[key] || '';
            }

            function getDisplayNameForIdentity(source, playerId, rawName) {
                return findDisplayNameForIdentity(source, playerId, rawName) || getDisplayName(rawName);
            }

            function historyIdentitySource(row) {
                const value = ((row && row.MATCH_TYPE) || '').toString().trim().toUpperCase();
                if (value === 'ITF') return 'itf';
                if (['WTA', 'GS', 'OG', 'UNITED CUP'].includes(value)) return 'wta';
                if (value.includes('BJK') || value.includes('FED CUP')) return 'bjkc';
                return value.toLowerCase();
            }

            function historyPlayerSource(row, side) {
                const source = historyIdentitySource(row);
                // Older Slam and tour results use ITF identifiers alongside WTA identifiers.
                return source === 'wta' && /^800\d{6}$/.test(row[side + 'Id']) ? 'itf' : source;
            }

            function getDisplayName(upperCaseName) {
                const normalizedKey = (upperCaseName || '').toString().trim().toUpperCase();
                const cached = _displayNameCache[normalizedKey];
                if (cached) return cached;
                // If not found, convert to title case (handling hyphens)
                const result = normalizedKey.split(' ').map(word => {
                    if (word.includes('-')) {
                        return word.split('-').map(part =>
                            part.charAt(0).toUpperCase() + part.slice(1).toLowerCase()
                        ).join('-');
                    }
                    return word.charAt(0).toUpperCase() + word.slice(1).toLowerCase();
                }).join(' ');
                return result;
            }

            const selectSearchDefaults = $.fn.select2.defaults;
            const defaultSelectMatch = selectSearchDefaults.defaults.matcher;
            selectSearchDefaults.set('matcher', (params, option) => {
                const match = defaultSelectMatch(params, option);
                if (match || option.children?.length) return match;
                const query = normalizeSearchText(params.term).trim();
                return normalizeSearchText(option.text).includes(query) ? option : null;
            });

            $(document).ready(function() {
                // Initialize sidebar state for mobile
                if (window.innerWidth <= 768) {
                    document.getElementById('sidebar').classList.add('mobile-hidden');
                }

                applyMobileHistoryLayout();
                updateHistoryMobileFilterButton();

                // Handle window resize
                window.addEventListener('resize', function() {
                    if (window.innerWidth > 768) {
                        document.getElementById('sidebar').classList.remove('mobile-hidden');
                    } else {
                        document.getElementById('sidebar').classList.add('mobile-hidden');
                    }
                    applyMobileHistoryLayout();
                    syncFedBjkSeriesWidths();
                });
            });

            function filter() {
                const q = normalizeSearchText(document.getElementById('s').value);
                document.querySelectorAll('#tb tr').forEach(row => {
                    const matches = normalizeSearchText(row.dataset.name).includes(q);
                    row.classList.toggle('hidden', !matches);
                });
                syncUrlStateForTab('upcoming');
            }
            let showArgOnly = false;
            function toggleRankingsScope() {
                showArgOnly = !showArgOnly;
                const btn = document.getElementById('rankings-toggle-btn');
                const view = document.getElementById('view-rankings');
                if (btn) btn.innerHTML = showArgOnly ? 'Show ALL' : 'Show <img class="btn-flag-icon" src="assets/argentina.png" alt="ARG">';
                if (view) view.classList.toggle('rankings-show-all', !showArgOnly);
                filterRankings();
            }
            function updateRankingsRowParity() {
                let visibleIndex = 0;
                document.querySelectorAll('#rankings-body tr').forEach(row => {
                    row.classList.remove('rankings-visible-odd', 'rankings-visible-even');
                    if (row.classList.contains('hidden') || row.classList.contains('rankings-system-row')) return;
                    row.classList.add(visibleIndex % 2 === 0 ? 'rankings-visible-odd' : 'rankings-visible-even');
                    visibleIndex += 1;
                });
            }
            function filterRankings() {
                const q = normalizeSearchText(document.getElementById('rankings-search').value);
                document.querySelectorAll('#rankings-body tr').forEach(row => {
                    if (row.classList.contains('rankings-system-row')) {
                        row.classList.remove('hidden');
                        return;
                    }
                    const text = normalizeSearchText(row.querySelector('.ranking-player')?.textContent || row.textContent);
                    const nat = row.getAttribute('data-country') || (row.children[2] ? row.children[2].textContent.trim().toUpperCase() : '');
                    const matchesSearch = text.includes(q);
                    const matchesCountry = !showArgOnly || nat === 'ARG';
                    row.classList.toggle('hidden', !(matchesSearch && matchesCountry));
                });
                updateRankingsRowParity();
                syncUrlStateForTab('rankings');
            }
            const _rankingBundleCaches = {};
            const _rankingBundlePromises = {};
            const _rankingsLatestDate = window.WTARG_DATA.rankingsLatestDate;
            const _savedRankingWeeks = new Map();
            let _sharedRanking = null;
            function rankingPlayers(snapshot) {
                const {date, rows} = snapshot;
                if (!/^\d{4}-\d{2}-\d{2}$/.test(date) ||
                    !Array.isArray(rows) || rows.length < 1000 || rows.length > 4000 ||
                    rows.some(row => !Number.isInteger(row?.rank) || !Number.isInteger(row.points) ||
                        typeof row.name !== 'string' || typeof row.country !== 'string' || typeof row.dob !== 'string')) return null;
                return rows.map(row => ({r: row.rank, pts: row.points, id: String(row.id || ''),
                    n: getDisplayNameForIdentity('wta', row.id, row.name), c: row.country, d: row.dob}));
            }
            function registerRankingDate(date) {
                const [year, month, day] = date.split('-');
                const monthIndex = (_rankingsDatesIndex[year] ||= {});
                const days = (monthIndex[Number(month)] ||= []);
                if (!days.includes(Number(day))) days.push(Number(day));
                const years = document.getElementById('rankings-year-select');
                if (![...years.options].some(option => option.value === year)) {
                    const following = [...years.options].findIndex(option => option.value < year);
                    years.add(new Option(year, year), following < 0 ? years.options.length : following);
                }
            }
            function addRankingWeeks(snapshot) {
                for (const date of Array.isArray(snapshot?.dates) ? snapshot.dates : []) {
                    if (!/^\d{4}-\d{2}-\d{2}$/.test(date) || !Number.isFinite(Date.parse(date))) continue;
                    if (!_savedRankingWeeks.has(date)) _savedRankingWeeks.set(date, null);
                    registerRankingDate(date);
                }
            }
            function latestRankingDate() {
                return [_rankingsLatestDate, _sharedRanking?.date || '', ..._savedRankingWeeks.keys()].sort().at(-1);
            }
            function useSharedRankings(snapshot) {
                if (snapshot.date < (_sharedRanking?.date || _rankingsLatestDate)) return;
                const players = rankingPlayers(snapshot);
                if (!players) return;
                _sharedRanking = {date: snapshot.date, players};
                if (_savedRankingWeeks.has(snapshot.date)) _savedRankingWeeks.set(snapshot.date, players);
                registerRankingDate(snapshot.date);
            }
            async function currentRankingPlayers(snapshot) {
                if (snapshot) useSharedRankings(snapshot);
                const date = _sharedRanking?.date || _rankingsLatestDate;
                if (!date) return [];
                return (await _loadRankingDataForDate(date))[date] || [];
            }
            function _rankingBundleForDate(dateStr) {
                if (dateStr === _rankingsLatestDate) {
                    return { file: 'data/wta_rankings_latest_bundle.js', globalName: '__WTA_RANKINGS_LATEST__' };
                }
                const year = parseInt(String(dateStr || '').split('-')[0]);
                return {
                    file: `data/wta_rankings_${year}_bundle.js`,
                    globalName: `__WTA_RANKINGS_${year}__`
                };
            }
            async function _loadRankingDataForDate(dateStr) {
                if (_sharedRanking?.date === dateStr) return {[dateStr]: _sharedRanking.players};
                if (_savedRankingWeeks.has(dateStr)) {
                    let players = _savedRankingWeeks.get(dateStr);
                    if (!players) {
                        const snapshot = await window.readSharedWtaSnapshot?.(dateStr);
                        if (snapshot?.date === dateStr) players = rankingPlayers(snapshot);
                        if (players) _savedRankingWeeks.set(dateStr, players);
                    }
                    if (players) return {[dateStr]: players};
                }
                const info = _rankingBundleForDate(dateStr);
                const file = info.file;
                if (_rankingBundleCaches[file]) return Promise.resolve(_rankingBundleCaches[file]);
                if (_rankingBundlePromises[file]) return _rankingBundlePromises[file];
                const existing = window[info.globalName];
                if (existing && typeof existing === 'object') {
                    _rankingBundleCaches[file] = existing;
                    return Promise.resolve(existing);
                }
                _rankingBundlePromises[file] = loadDataBundle(file)
                    .then(() => {
                        const data = window[info.globalName];
                        if (!data || typeof data !== 'object') {
                            throw new Error('Ranking bundle did not initialize: ' + file);
                        }
                        _rankingBundleCaches[file] = data;
                        _rankingBundlePromises[file] = null;
                        return data;
                    })
                    .catch(err => {
                        console.error('Failed to load ' + file + ':', err);
                        _rankingBundlePromises[file] = null;
                        throw err;
                    });
                return _rankingBundlePromises[file];
            }
            function rankingCell(value, className = '') {
                if (value == null || value === '') return '<td class="rankings-empty">-</td>';
                return `<td${className ? ` class="${className}"` : ''}>${value}</td>`;
            }

            function rankingPlayerCell(name, country, playing = false, identity = {}) {
                if (!name) return rankingCell('');
                const flag = countryFlag(country || '', false);
                const label = escapeHtml(name);
                const formatted = playing ? label.replace(/^(\S+)(\s+)/, '<span class="rankings-first-name">$1</span>$2') : label;
                const prefix = flag ? `<span class="rankings-player-flag">${flag}</span> ` : '';
                const link = playerLink(name, {source: 'wta', country, ...identity}, formatted);
                return rankingCell(`<span class="rankings-player-label">${prefix}${link}</span>`, 'ranking-player');
            }

            function _renderRankingRows(players) {
                const tbody = document.getElementById('rankings-body');
                let html = '';
                players.forEach(p => {
                    const dob = (p.d || '').split('T')[0];
                    const name = (p.n || '').toLowerCase().replace(/(^|\s)(\S)/g, (_, b, c) => b + c.toUpperCase());
                    html += `<tr data-country="${escapeHtml((p.c || '').toUpperCase())}">${rankingCell(escapeHtml(p.r))}
                        ${rankingPlayerCell(name, p.c, false, {id: p.id, dob})}${rankingCell(escapeHtml(p.pts))}${rankingCell(escapeHtml(dob))}</tr>`;
                });
                tbody.innerHTML = html;
                filterRankings();
            }
            const _rankingsDatesIndex = window.WTARG_DATA.rankingsDatesIndex;
            const _rankingMonthNames = ['Jan','Feb','Mar','Apr','May','Jun','Jul','Aug','Sep','Oct','Nov','Dec'];
            function _populateRankingMonths(year, selectMonth, selectDay) {
                const sel = document.getElementById('rankings-month-select');
                const months = Object.keys(_rankingsDatesIndex[year] || {}).map(Number).sort((a,b)=>a-b);
                const chosenM = (selectMonth != null && months.includes(+selectMonth)) ? +selectMonth : months[months.length-1];
                sel.innerHTML = months.map(m => {
                    const isSel = (m === chosenM) ? ' selected' : '';
                    return `<option value="${m}"${isSel}>${_rankingMonthNames[m-1]}</option>`;
                }).join('');
                _populateRankingDays(year, chosenM, selectDay);
            }
            function _populateRankingDays(year, monthNum, selectDay) {
                const sel = document.getElementById('rankings-day-select');
                const days = ((_rankingsDatesIndex[year] || {})[String(monthNum)] || []).slice().sort((a,b)=>a-b);
                const chosenD = (selectDay != null && days.includes(+selectDay)) ? +selectDay : days[days.length-1];
                sel.innerHTML = days.map(d => {
                    const isSel = (d === chosenD) ? ' selected' : '';
                    return `<option value="${d}"${isSel}>${d}</option>`;
                }).join('');
            }
            function onRankingYearChange(year) {
                _populateRankingMonths(year, null, null);
            }
            function onRankingMonthChange() {
                const year = document.getElementById('rankings-year-select').value;
                const month = +document.getElementById('rankings-month-select').value;
                _populateRankingDays(year, month, null);
            }
            function archiveRankingDate(date) {
                const official = latestRankingDate();
                const available = Object.entries(_rankingsDatesIndex).flatMap(([year, months]) =>
                    Object.entries(months).flatMap(([month, days]) => days.map(day =>
                        `${year}-${String(month).padStart(2, '0')}-${String(day).padStart(2, '0')}`)));
                return available.includes(date) && date < official ? date
                    : available.filter(week => week < official).sort().at(-1);
            }
            function setArchiveRankingPicker(date) {
                const [year, month, day] = date.split('-');
                document.getElementById('rankings-year-select').value = year;
                _populateRankingMonths(year, +month, +day);
            }
            function applyRankingSelection() {
                const year = document.getElementById('rankings-year-select').value;
                const month = document.getElementById('rankings-month-select').value;
                const day = document.getElementById('rankings-day-select').value;
                if (!year || !month || !day) return;
                closeRankingPicker(true);
                const date = `${year}-${month.padStart(2, '0')}-${day.padStart(2, '0')}`;
                return showRankingMode(date === latestRankingDate() ? 'current' : 'old', date);
            }
            function _renderRankingSkeleton(rowCount) {
                const tbody = document.getElementById('rankings-body');
                if (!tbody) return;
                const widths = ['40%', '80%', '60%', '65%', '55%', '75%', '50%', '70%', '45%', '60%'];
                let html = '';
                for (let i = 0; i < rowCount; i++) {
                    const w = widths[i % widths.length];
                    html += '<tr class="skeleton-row">'
                          + '<td><span class="skeleton-bar" style="width:24px"></span></td>'
                          + '<td><span class="skeleton-bar" style="width:' + w + '"></span></td>'
                          + '<td><span class="skeleton-bar" style="width:40px"></span></td>'
                          + '<td><span class="skeleton-bar" style="width:60px"></span></td>'
                          + '</tr>';
                }
                tbody.innerHTML = html;
            }
            const rankingColumns = {
                current: [['RANK', 55], ['PLAYER'], ['POINTS', 70], ['DOB', 100]],
                live: [['RANK', 55], ['CHR', 48], ['PLAYER'], ['PTS', 58], ['GAIN', 56], ['PLAYING'],
                    ['RND', 44], ['NEXT', 58], ['MAX', 58]],
                future: [['RANK', 55], ['CHR', 48], ['PLAYER'], ['PTS', 72], ['EXPIRED', 80]]
            };
            let _rankingLoadSeq = 0, _rankingsMode = 'current', _rankingsDisplayedDate = '', _rankingsOldDate = '';
            let _rankingsFutureDate = '', _openRankingPicker = null;

            function closeRankingPicker(restoreFocus = false) {
                if (!_openRankingPicker) return;
                const {button, panel} = _openRankingPicker;
                _openRankingPicker = null;
                panel.hidden = true;
                button.setAttribute('aria-expanded', 'false');
                if (restoreFocus) button.focus();
            }

            function toggleRankingPicker(button) {
                const wasOpen = _openRankingPicker?.button === button;
                closeRankingPicker();
                if (wasOpen) return;
                const panel = document.getElementById(button.getAttribute('aria-controls'));
                if (button.dataset.rankingMode === 'old') {
                    const date = archiveRankingDate(_rankingsOldDate);
                    if (date) setArchiveRankingPicker(date);
                } else {
                    const {future} = rankingProjectionDates(latestRankingDate());
                    panel.innerHTML = future.map(week => `<button type="button" data-ranking-week="${week}"
                        aria-pressed="${week === _rankingsFutureDate}">${week}</button>`).join('');
                }
                panel.hidden = false;
                button.setAttribute('aria-expanded', 'true');
                _openRankingPicker = {button, panel};
                const selected = panel.querySelector('[aria-pressed="true"]');
                if (selected) panel.scrollTop = selected.offsetTop - panel.clientHeight / 2;
                (selected || panel.querySelector('select, button'))?.focus({preventScroll: true});
            }

            function rankingStatusRow(message, className = 'cell-state-info') {
                const span = (rankingColumns[_rankingsMode] || rankingColumns.current).length;
                document.getElementById('rankings-body').innerHTML =
                    `<tr class="rankings-system-row"><td colspan="${span}" class="${className}">${escapeHtml(message)}</td></tr>`;
            }

            function showRankingMode(requestedMode, date) {
                _rankingsMode = ['old', 'live', 'future'].includes(requestedMode) ? requestedMode : 'current';
                const projected = ['live', 'future'].includes(_rankingsMode);
                const view = document.getElementById('view-rankings');
                const notice = document.getElementById('rankings-live-notice');
                notice.hidden = true;
                view.dataset.rankingView = _rankingsMode;
                for (const button of view.querySelectorAll('[data-ranking-mode]')) {
                    const selected = button.dataset.rankingMode === _rankingsMode;
                    button.classList.toggle('active', selected);
                    button.setAttribute('aria-pressed', selected);
                    const dateLabel = button.querySelector('.rankings-picked-date');
                    if (dateLabel) dateLabel.hidden = true;
                }
                const columnLabels = rankingColumns[_rankingsMode] || rankingColumns.current;
                document.getElementById('rankings-columns').innerHTML = columnLabels.map(([label, width]) => {
                    const heading = label === 'RANK'
                        ? '<span class="desktop-only">RANK</span><span class="mobile-only">RK</span>' : label;
                    return `<th scope="col"${width ? ` style="width:${width}px"` : ''}>${heading}</th>`;
                }).join('');
                const dateLabel = view.querySelector('[data-ranking-mode][aria-pressed="true"] .rankings-picked-date');
                const official = latestRankingDate();
                if (_rankingsMode === 'old') {
                    date = archiveRankingDate(date || _rankingsOldDate);
                    if (!date) {
                        ++_rankingLoadSeq;
                        _rankingsDisplayedDate = '';
                        rankingStatusRow('No older rankings are available.');
                        syncUrlStateForTab('rankings');
                        return;
                    }
                    dateLabel.textContent = date;
                    dateLabel.hidden = false;
                    setArchiveRankingPicker(date);
                    return switchRankingWeek(date);
                }
                if (!projected) return switchRankingWeek(official);
                const days = rankingProjectionDates(official);
                const target = _rankingsMode === 'live' ? days.live : days.future.includes(date) ? date : days.future[0];
                if (_rankingsMode === 'live' && days.notices.length) {
                    notice.replaceChildren(...days.notices.map(message => {
                        const line = document.createElement('span');
                        line.textContent = message;
                        return line;
                    }));
                    notice.hidden = false;
                }
                if (_rankingsMode === 'future') {
                    _rankingsFutureDate = target;
                    dateLabel.textContent = target;
                    dateLabel.hidden = false;
                }
                _rankingsDisplayedDate = target;
                syncUrlStateForTab('rankings');
                return renderRankingsProjection(official, target, days, _rankingsMode);
            }

            async function renderRankingsProjection(official, target, days, mode) {
                const loadSeq = ++_rankingLoadSeq;
                rankingStatusRow('Calculating ranking projection…');
                try {
                    const data = await _loadRankingDataForDate(official);
                    const base = data[official];
                    if (!base?.length) throw new Error('The official WTA ranking is unavailable.');
                    const {rows} = await projectRankings(base, official, target, days, mode);
                    if (loadSeq !== _rankingLoadSeq) return;
                    if (!rows.length) {
                        rankingStatusRow('No players have enough points for this projected week.');
                        return;
                    }
                    document.getElementById('rankings-body').innerHTML = rows.map(row => {
                        const gap = row.chr === null ? Infinity : row.r - row.chr;
                        const chrClass = gap <= 0 ? 'rankings-chr-match' : gap <= 10 ? 'rankings-chr-near' : '';
                        const chr = escapeHtml(row.chr);
                        const details = mode === 'live'
                            ? rankingCell(escapeHtml(row.gain > 0 ? `+${row.gain}` : row.gain),
                                row.gain > 0 ? 'rankings-gain-positive' : row.gain < 0 ? 'rankings-gain-negative' : '')
                                + rankingCell(row.playing.map(tournament => window.scheduleTournamentBadge(tournament).outerHTML)
                                    .join(''), 'rankings-playing')
                                + rankingCell(row.playing.map(({round}) => `<span>${escapeHtml(round)}</span>`).join(''),
                                    'rankings-round') + rankingCell(escapeHtml(row.next)) + rankingCell(escapeHtml(row.max))
                            : rankingCell(escapeHtml(row.expired), row.expired < 0 ? 'rankings-expired' : '');
                        return `<tr data-country="${escapeHtml(row.c.toUpperCase())}">${rankingCell(escapeHtml(row.r))}
                            ${rankingCell(chrClass ? `<span class="rankings-chr-badge ${chrClass}">${chr}</span>` : chr)}
                            ${rankingPlayerCell(row.n, row.c, row.playing.length > 0, row)}
                            ${rankingCell(escapeHtml(row.pts))}${details}</tr>`;
                    }).join('');
                    filterRankings();
                } catch (error) {
                    if (loadSeq !== _rankingLoadSeq) return;
                    console.error('Failed to calculate ranking projection:', error);
                    rankingStatusRow('Ranking projection could not be calculated. Please try again.', 'cell-state-error');
                }
            }

            function switchRankingWeek(dateStr) {
                if (_rankingsMode === 'old' && dateStr >= latestRankingDate()) return showRankingMode('current');
                if (_rankingsMode === 'old') _rankingsOldDate = dateStr;
                _rankingsDisplayedDate = dateStr;
                const loadSeq = ++_rankingLoadSeq;
                const controls = ['rankings-year-select','rankings-month-select','rankings-day-select','rankings-load-btn'].map(id => document.getElementById(id));
                controls.forEach(el => { if(el) { el.disabled = true; el.style.opacity = '0.5'; } });
                _renderRankingSkeleton(15);
                return _loadRankingDataForDate(dateStr)
                    .then(data => {
                        if (loadSeq !== _rankingLoadSeq) return;
                        const players = data[dateStr];
                        if (players) _renderRankingRows(players);
                        else rankingStatusRow('No rankings found for the selected date.');
                    })
                    .catch(err => {
                        if (loadSeq !== _rankingLoadSeq) return;
                        console.error('Failed to load rankings data:', err);
                        rankingStatusRow('Rankings could not be loaded. Please try again.', 'cell-state-error');
                    })
                    .finally(() => {
                        if (loadSeq !== _rankingLoadSeq) return;
                        controls.forEach(el => { if(el) { el.disabled = false; el.style.opacity = '1'; } });
                        syncUrlStateForTab('rankings');
                    });
            }
            const rankingModes = document.querySelector('.rankings-modes');
            rankingModes.addEventListener('click', event => {
                const button = event.target.closest('button');
                if (!button) return;
                if (button.hasAttribute('aria-expanded')) {
                    toggleRankingPicker(button);
                } else if (button.dataset.rankingWeek) {
                    closeRankingPicker(true);
                    void showRankingMode('future', button.dataset.rankingWeek);
                } else if (button.dataset.rankingMode) {
                    closeRankingPicker();
                    void showRankingMode(button.dataset.rankingMode);
                }
            });
            rankingModes.addEventListener('keydown', event => {
                if (event.key !== 'Escape' || !_openRankingPicker) return;
                event.stopPropagation();
                closeRankingPicker(true);
            });
            function dismissRankingPicker(event) {
                if (_openRankingPicker && !_openRankingPicker.button.parentElement.contains(event.target)) {
                    closeRankingPicker();
                }
            }
            document.addEventListener('click', dismissRankingPicker);
            document.addEventListener('focusin', dismissRankingPicker);
            _populateRankingMonths(window.WTARG_DATA.rankingsLatestYear, window.WTARG_DATA.rankingsLatestMonth, window.WTARG_DATA.rankingsLatestDay);
            function entryMenuNameForItem(el) {
                if (!el) return '';
                const nameEl = el.querySelector('.entry-menu-name');
                return nameEl ? nameEl.textContent.trim() : el.textContent.trim();
            }

            function entryByPos(a, b) {
                return (Number(a.pos_num ?? 999) - Number(b.pos_num ?? 999))
                    || String(a.name || '').localeCompare(String(b.name || ''));
            }

            function entryGetDisplayMain(players, isITF) {
                const safe = (players || []).filter(Boolean);
                const main = safe.filter(p => p.type === 'MAIN').sort(entryByPos);
                if (!_prioFilterActive || !isITF) return main;
                const qual = safe.filter(p => p.type === 'QUAL').sort(entryByPos);
                const alt = safe.filter(p => p.type === 'ALT').sort(entryByPos);
                const mainJRPrio1 = main.filter(p => (p.entry === 'JR' || p.entry === 'JA') && p.priority === '1');
                const mainRegular = main.filter(p => p.entry !== 'JR' && p.entry !== 'JA');
                const regularSpots = main.length - mainJRPrio1.length;
                const pool = [
                    ...mainRegular.filter(p => p.priority === '1'),
                    ...qual.filter(p => p.priority === '1'),
                    ...alt.filter(p => p.priority === '1'),
                ];
                return [
                    ...pool.slice(0, regularSpots),
                    ...mainJRPrio1,
                ];
            }

            const _itfMainPlaceholderNames = new Map([
                ['(available slot)', '(Available Slot)'],
                ['(special exempt)', '(Special Exempt)'],
            ]);

            function itfEntryPlaceholder(name) {
                return _itfMainPlaceholderNames.get(String(name || '').toLowerCase());
            }

            function entryFillITFMainPlaceholders(mainPlayers, qualPlayers) {
                const main = (mainPlayers || []).filter(Boolean);
                const quals = (qualPlayers || []).filter(Boolean);
                if (!main.length || !quals.length) return main;

                let qualIndex = 0;
                let replaced = false;
                const filled = main.map(p => {
                    if (itfEntryPlaceholder(p.name) && qualIndex < quals.length) {
                        replaced = true;
                        return quals[qualIndex++];
                    }
                    return p;
                });

                return replaced ? filled : main;
            }

            function entryWtnToNumber(wtn) {
                if (Number.isFinite(wtn)) return wtn > 0 ? wtn : null;
                const text = String(wtn ?? '').trim();
                if (!/^\d+(?:\.\d+)?$/.test(text)) return null;
                const value = parseFloat(text);
                return Number.isFinite(value) && value > 0 ? value : null;
            }

            function entryRankDisplay(player) {
                const rank = String(player?.rank ?? '').trim();
                if (rank === 'SR' && Number.isInteger(player.entry_rank) && player.entry_rank > 0) {
                    return `${player.entry_rank} (SR)`;
                }
                return rank && rank !== '-' ? rank : '-';
            }

            function entryWtnDisplay(player) {
                return entryWtnToNumber(player?.wtn) === null ? '-' : String(player.wtn);
            }

            function savedSinglesWtn(source, id) {
                if (!id) return;
                const data = window.WTARG_DATA;
                if (source === 'wta') return data.wtaSinglesWtn?.[id];
                if (data.itfSinglesWtn?.[id] != null) return data.itfSinglesWtn[id];
                const wtaId = playerDirectory.resolve('', {source: 'itf', id})?.wta_id;
                return data.wtaSinglesWtn?.[wtaId];
            }

            function entryDrawStrengthGM(players, key) {
                const list = manualEntryLists.get(key);
                const missingWtn = list ? null : 30;
                if (list?.teamRoster) {
                    // Pick the highest-ranked entrant before checking whether she has a singles WTN.
                    const leaders = new Map();
                    for (const player of players || []) {
                        if (!player?.country || !Number.isInteger(player.rank) || player.rank < 1) continue;
                        const leader = leaders.get(player.country);
                        if (!leader || player.rank < leader.rank) leaders.set(player.country, player);
                    }
                    players = [...leaders.values()];
                }
                const wtns = (players || []).filter(p => p && !itfEntryPlaceholder(p.name))
                    .map(p => entryWtnToNumber(p.wtn) ?? missingWtn)
                    .filter(wtn => wtn !== null);
                if (!wtns.length) return null;
                const logSum = wtns.reduce((acc, v) => acc + Math.log(v), 0);
                return Math.exp(logSum / wtns.length);
            }

            let _entryMenuGmMin = 0;
            let _entryMenuGmMax = 0;

            function styleEntryStrengthBadge(el, gm) {
                const gmEl = el ? el.querySelector('.entry-gm-value') : null;
                if (!gmEl) return;
                gmEl.style.background = Number.isFinite(gm) ? entryMenuGmBadgeColor(gm, _entryMenuGmMin, _entryMenuGmMax) : '#94a3b8';
                gmEl.style.color = '#1a1a1a';
                gmEl.setAttribute('aria-pressed', String(_entryWtnVisible));
                gmEl.title = _entryWtnVisible ? 'Hide WTN column' : 'Show WTN column';
            }

            function toggleEntryWtn() {
                _entryWtnVisible = !_entryWtnVisible;
                updateEntryList();
            }

            function setEntryDrawStrength(players, key = '', allPlayers = null, byPosFn = null) {
                const el = document.getElementById('entry-strength');
                if (!el) return;
                const isQual = String(key || '').includes('#qual');
                const isITF = !!key && entryPlayerSource(key) === 'itf';
                let gmPlayers = players || [];
                if (isQual && (!gmPlayers || gmPlayers.length === 0)) {
                    const sorter = byPosFn || ((a, b) => (Number((a && a.pos_num) ?? 999) - Number((b && b.pos_num) ?? 999)) || String((a && a.name) || '').localeCompare(String((b && b.name) || '')));
                    gmPlayers = (allPlayers || []).filter(p => p && p.type === 'QUAL').sort(sorter);
                } else if (isITF) {
                    const sorter = byPosFn || ((a, b) => (Number((a && a.pos_num) ?? 999) - Number((b && b.pos_num) ?? 999)) || String((a && a.name) || '').localeCompare(String((b && b.name) || '')));
                    const qualPlayers = (allPlayers || []).filter(p => p && p.type === 'QUAL').sort(sorter);
                    gmPlayers = entryFillITFMainPlaceholders(gmPlayers, qualPlayers);
                }
                const gm = entryDrawStrengthGM(gmPlayers, key);
                el.innerHTML = '<button type="button" class="entry-gm-value" aria-pressed="' +
                    String(_entryWtnVisible) + '" title="' +
                    (_entryWtnVisible ? 'Hide WTN column' : 'Show WTN column') +
                    '" onclick="toggleEntryWtn()">' + (gm ? gm.toFixed(1) : '-') + '</button>';
                styleEntryStrengthBadge(el, gm);
            }

            function entryMenuGmBadgeColor(gm, min, max) {
                if (!Number.isFinite(gm)) return '#94a3b8';
                if (!Number.isFinite(min) || !Number.isFinite(max) || max <= min) return 'rgba(148,163,184,0.65)';
                const t = Math.max(0, Math.min(1, (gm - min) / (max - min)));
                if (t < 0.25) {
                    const p = t / 0.25;
                    const r = Math.round(34 + p * (234 - 34));
                    const g = Math.round(197 + p * (179 - 197));
                    const b = Math.round(94 + p * (8 - 94));
                    return `rgba(${r},${g},${b},0.72)`;
                }
                if (t < 0.5) {
                    const p = (t - 0.25) / 0.25;
                    const r = Math.round(234 + p * (239 - 234));
                    const g = Math.round(179 + p * (140 - 179));
                    const b = Math.round(8 + p * (16 - 8));
                    return `rgba(${r},${g},${b},0.72)`;
                }
                if (t < 0.75) {
                    const p = (t - 0.5) / 0.25;
                    const r = Math.round(239 + p * (239 - 239));
                    const g = Math.round(140 + p * (68 - 140));
                    const b = Math.round(16 + p * (68 - 16));
                    return `rgba(${r},${g},${b},0.72)`;
                }
                const p = (t - 0.75) / 0.25;
                const r = Math.round(239 + p * (220 - 239));
                const g = Math.round(68 + p * (38 - 68));
                const b = Math.round(68 + p * (38 - 68));
                return `rgba(${r},${g},${b},0.72)`;
            }

            function sortTournamentsByCategoryThenGm(items, categoryFor, gmFor) {
                // Match the generated Entry Lists order in utils.get_tournament_sort_order.
                const categories = [
                    'GRANDSLAM', 'WTA1000', 'WTA500', 'WTA250', 'WTA125',
                    'W100', 'W75', 'W60', 'W50', 'W35', 'W25', 'W15',
                ];
                const categoryOrder = new Map(categories.map((category, index) => [category, index]));
                const rows = items.map(item => {
                    const category = String(categoryFor(item) || '').replace(/\s+/g, '').toUpperCase();
                    if (!categoryOrder.has(category)) categoryOrder.set(category, categoryOrder.size);
                    const gm = gmFor(item);
                    return { item, category: categoryOrder.get(category), gm: Number.isFinite(gm) ? gm : Infinity };
                });
                rows.sort((a, b) => a.category - b.category || a.gm - b.gm);
                return rows.map(({ item }) => item);
            }

            function sortEntryMenuByCategoryThenGm(rows) {
                const gmByItem = new Map(rows.map(row => [row.item, row.gm]));
                document.querySelectorAll('#view-entrylists .entry-menu-week').forEach(weekHeader => {
                    const items = [];
                    let nextWeek = weekHeader.nextElementSibling;
                    while (nextWeek && nextWeek.classList.contains('entry-menu-item')) {
                        items.push(nextWeek);
                        nextWeek = nextWeek.nextElementSibling;
                    }
                    if (items.length < 2) return;

                    sortTournamentsByCategoryThenGm(items, item => item.dataset.level, item => gmByItem.get(item))
                        .forEach(item => weekHeader.parentNode.insertBefore(item, nextWeek));
                });
            }

            function balanceEntryMenuRows() {
                const balanceClasses = ['entry-row-size-1', 'entry-row-size-2', 'entry-row-size-3'];
                document.querySelectorAll('#view-entrylists .entry-menu-week').forEach(weekHeader => {
                    const items = [];
                    let nextItem = weekHeader.nextElementSibling;
                    while (nextItem && nextItem.classList.contains('entry-menu-item')) {
                        items.push(nextItem);
                        nextItem = nextItem.nextElementSibling;
                    }
                    items.forEach(item => item.classList.remove(...balanceClasses));
                    const count = items.length;
                    const remainder = count % 4;
                    if (remainder === 1 && count >= 5) {
                        items.slice(0, 2).forEach(item => item.classList.add('entry-row-size-2'));
                        items.slice(2, 5).forEach(item => item.classList.add('entry-row-size-3'));
                    } else if (remainder) {
                        items.slice(0, remainder).forEach(item => item.classList.add(`entry-row-size-${remainder}`));
                    }
                });
            }

            function entryTournamentGm(players, key) {
                if (!players?.length) return null;
                const qualPlayers = players.filter(p => p && p.type === 'QUAL').sort(entryByPos);
                if (key.includes('#qual')) return entryDrawStrengthGM(qualPlayers, key);
                const isITF = entryPlayerSource(key) === 'itf';
                const main = entryGetDisplayMain(players, isITF);
                return entryDrawStrengthGM(isITF ? entryFillITFMainPlaceholders(main, qualPlayers) : main, key);
            }

            function updateEntryMenuLabels() {
                const items = Array.from(document.querySelectorAll('#view-entrylists .entry-menu-item'));
                const rows = [];
                items.forEach(item => {
                    const key = item.getAttribute('data-key') || '';
                    const players = entryPlayers(key);
                    if (!players) return;
                    const list = manualEntryLists.get(key);
                    if (list?.teamRoster) {
                        list.rankRequest ||= loadTeamRanks(list).catch(() => { list.rankRequest = null; });
                    }
                    const gm = entryTournamentGm(players, key);
                    rows.push({ item, gm, gmEl: item.querySelector('.entry-menu-gm-value') });
                });
                const gmValues = rows.map(row => row.gm).filter(Number.isFinite);
                _entryMenuGmMin = gmValues.length ? Math.min(...gmValues) : 0;
                _entryMenuGmMax = gmValues.length ? Math.max(...gmValues) : 0;
                rows.forEach(({ gm, gmEl }) => {
                    if (!gmEl) return;
                    gmEl.textContent = Number.isFinite(gm) ? gm.toFixed(1) : '-';
                    gmEl.style.background = Number.isFinite(gm) ? entryMenuGmBadgeColor(gm, _entryMenuGmMin, _entryMenuGmMax) : '#94a3b8';
                    gmEl.style.color = '#1a1a1a';
                });
                sortEntryMenuByCategoryThenGm(rows);
                balanceEntryMenuRows();
                const headerGm = document.querySelector('#entry-strength');
                if (headerGm) {
                    const headerText = headerGm.querySelector('.entry-gm-value');
                    const current = headerText ? parseFloat(String(headerText.textContent || '').replace(/[^\d.]/g, '')) : NaN;
                    styleEntryStrengthBadge(headerGm, current);
                }
            }

            function isMobileEntryLists() {
                return window.matchMedia('(max-width: 900px)').matches;
            }

            function syncEntryMenuToggle() {
                const view = document.getElementById('view-entrylists');
                const btn = document.getElementById('btn-open-entry-menu');
                if (!view || !btn) return;
                const shouldShow = isMobileEntryLists() && view.classList.contains('entry-menu-collapsed');
                btn.hidden = !shouldShow;
            }

            function setEntryMenuCollapsed(collapsed) {
                const view = document.getElementById('view-entrylists');
                if (!view) return;
                view.classList.toggle('entry-menu-collapsed', !!collapsed);
                syncEntryMenuToggle();
            }

            function openEntryTournamentList() {
                setEntryMenuCollapsed(false);
            }

            window.addEventListener('resize', () => {
                syncEntryMenuToggle();
                syncEntryWithdrawalLabel();
            });

            function markEntryTournament(el, collapse) {
                document.querySelectorAll('#view-entrylists .entry-menu-item').forEach(item => item.classList.remove('active'));
                el.classList.add('active');
                if (collapse && isMobileEntryLists()) setEntryMenuCollapsed(true);
            }

            function selectEntryTournament(el) {
                markEntryTournament(el, true);
                updateEntryList(el.dataset.key, entryMenuNameForItem(el));
            }
            document.querySelector('#view-entrylists .entry-menu')?.addEventListener('click', event => {
                const item = event.target.closest('.entry-menu-item');
                if (item) selectEntryTournament(item);
            });




            let _prioFilterActive = false;
            let _entryWithdrawalsActive = false;
            let _entrySelectedKey = '';
            let _sharedEntryPlayers = new Map();
            let _sharedWithdrawals = new Map();
            let _sharedEntriesSavedAt = '';
            let _liveItfEntries = new Map();
            let _itfEntriesVersion = '';
            const publishedMainDraws = new Set();
            const madridToday = new Intl.DateTimeFormat('en-CA', {
                timeZone: 'Europe/Madrid', year: 'numeric', month: '2-digit', day: '2-digit',
            });
            const manualEntryListData = Object.entries(window.WTARG_DATA.manualTournaments?.entryLists || {});
            const manualQualifyingLists = new Map(manualEntryListData.flatMap(([key, list]) => {
                const edition = key.endsWith('#qual') && wtaTournamentEdition(key.slice(0, -5));
                return edition ? [[edition, { ...list, key }]] : [];
            }));
            function manualListPlayers(list, previous = []) {
                const byId = new Map(previous.map(player => [player.player_id, player]));
                return [['MAIN', list.main], ['QUAL', list.qualifying], ['ALT', list.alternates]].flatMap(([type, players]) =>
                    (players || []).map(([name, country, rank, wtn, player_id], index) => ({
                        ...byId.get(player_id), name, country, rank, player_id, type,
                        wtn: entryWtnToNumber(wtn) === null ? savedSinglesWtn('wta', player_id) ?? wtn : wtn,
                        pos: String(index + 1), pos_num: index + 1,
                    })));
            }

            const manualEntryLists = new Map(manualEntryListData
                .filter(([, list]) => list.endDate >= madridToday.format(new Date()))
                .map(([key, list]) => [key, { ...list, players: manualListPlayers(list) }]));

            function manualWtaRatings() {
                const ratings = new Map();
                for (const [key, list] of manualEntryLists) {
                    if (!key.startsWith('http')) continue;
                    for (const entry of list.players) {
                        if (entryWtnToNumber(entry.wtn) !== null) ratings.set(String(entry.player_id), entry.wtn);
                    }
                }
                return ratings;
            }

            function teamRosterPlayers(players) {
                const ratings = manualWtaRatings();
                return players.map((player, index) => ({
                    ...player, player_id: player.wta_id,
                    wtn: savedSinglesWtn('wta', player.wta_id) ?? ratings.get(String(player.wta_id)),
                    type: 'MAIN', pos: String(index + 1), pos_num: index + 1,
                }));
            }

            // Team events use the same verified players as Schedule, grouped by the official roster.
            for (const event of window.WTARG_DATA.manualTournaments?.schedule || []) {
                const week = event.weeks.at(-1);
                const end = Date.parse(week + 'T00:00:00Z') + 7 * 86400000;
                if (!event.players[0]?.team || Date.parse(madridToday.format(new Date())) >= end) continue;
                const players = teamRosterPlayers(event.players);
                manualEntryLists.set(event.id, { ...event, week, players, teamRoster: true });
            }

            function applyManualEntrySeeds(list, rankings) {
                const nameKey = name => normalizeSearchText(getDisplayName(name)).replace(/[^\p{L}\p{N}]/gu, '');
                const byName = new Map();
                for (const row of rankings) {
                    if (!Number.isInteger(row.r) || row.r < 1) continue;
                    const key = nameKey(row.n);
                    if (!byName.has(key)) byName.set(key, []);
                    byName.get(key).push(row);
                }
                const candidates = list.players.flatMap(player => {
                    const matches = byName.get(nameKey(player.name)) || [];
                    const sameCountry = matches.length > 1 ? matches.filter(row => row.c === player.country) : matches;
                    return sameCountry.length === 1 ? [{player, rank: sameCountry[0].r}] : [];
                });
                const seeds = new Map();
                for (const type of ['MAIN', 'QUAL']) {
                    candidates.filter(({player}) => player.type === type)
                        .sort((a, b) => a.rank - b.rank || a.player.name.localeCompare(b.player.name))
                        .slice(0, 32).forEach(({player}, index) => seeds.set(player, index + 1));
                }
                let changed = false;
                for (const player of list.players) {
                    const seed = seeds.get(player);
                    if (player.seed !== seed) changed = true;
                    player.seed = seed;
                }
                return changed;
            }

            async function entryRankingPlayers(date) {
                const snapshot = await window.readSharedWtaSnapshot?.(date);
                const players = snapshot?.date === date && rankingPlayers(snapshot);
                if (players?.length) return players;
                const [year, month, day] = date.split('-').map(Number);
                if (!_rankingsDatesIndex[year]?.[month]?.includes(day)) return null;
                const bundle = await _loadRankingDataForDate(date).catch(() => null);
                return bundle?.[date];
            }

            async function refreshManualEntrySeeds(today = madridToday.format(new Date())) {
                const lists = [...manualEntryLists.values()].filter(list => list.level === 'Grand Slam' &&
                    list.endDate >= today);
                let current;
                const currentRanking = async () => {
                    const snapshot = await window.readSharedWtaSnapshot?.('rankings');
                    if (snapshot?.date >= (_rankingsLatestDate || '') && snapshot.date <= today) {
                        const players = rankingPlayers(snapshot);
                        if (players) return {date: snapshot.date, players};
                    }
                    const date = _rankingsLatestDate;
                    const bundle = date && await _loadRankingDataForDate(date).catch(() => null);
                    return {date, players: bundle?.[date]};
                };
                const changed = await Promise.all(lists.map(async list => {
                    const monday = new Date(`${list.week}T00:00:00Z`);
                    monday.setUTCDate(monday.getUTCDate() - 7);
                    const target = monday.toISOString().slice(0, 10);
                    let date = target;
                    let players = target <= today ? await entryRankingPlayers(target) : null;
                    if (!players?.length) {
                        if (list.seedRankingDate === target) return false;
                        ({date, players} = await (current ||= currentRanking()));
                        if (date !== target && (list.seedRankingDate === target || date < (list.seedRankingDate || ''))) {
                            return false;
                        }
                    }
                    if (!players?.length) return false;
                    list.seedRankingDate = date;
                    return applyManualEntrySeeds(list, players);
                }));
                return changed.some(Boolean);
            }

            function entryListForModel(list, model, side) {
                const main = side === 'main';
                const asOf = main ? model?.mainAsOf : model?.qualifyingAsOf;
                if (!(model?.verified?.[side] || model?.retained) || model.sources?.[side] !== list.source ||
                    !asOf || asOf < list.asOf || !Array.isArray(model[side])) return list;
                const count = model[side].length;
                if (main ? count < 104 || count > 112 : count !== 128) return list;
                const saved = new Map([...list[side], ...(list.alternates || [])].map(row => [row[4], row[3]]));
                const rows = players => players.map(player => [
                    player.name, player.country, player.entry_type === 'other' ? player.rank + ' (WC)' : entryRankDisplay(player),
                    window.WTARG_DATA.wtaSinglesWtn?.[player.id] ?? saved.get(player.id), player.id,
                ]);
                const updated = { ...list, asOf, [side]: rows(model[side]),
                    withdrawals: (main ? model.mainWithdrawals : model.withdrawals) || [] };
                if (!main) updated.alternates = rows(model.alternates || []);
                return updated;
            }

            function entryPlayerSource(key) {
                return key.startsWith('http') || manualEntryLists.get(key)?.teamRoster ? 'wta' : 'itf';
            }

            function entryPlayers(key) {
                const players = _liveItfEntries.get(key)?.players || _sharedEntryPlayers.get(key) ||
                    window.WTARG_DATA.tournaments?.[key] || tournamentData[key];
                const saved = manualQualifyingLists.has(wtaTournamentEdition(key))
                    ? players?.filter(player => !['QUAL', 'ALT'].includes(player.type)) : players;
                const manual = manualEntryLists.get(key)?.players;
                if (!manual?.length) return saved;
                const manualDraws = new Set(manual.map(player => player.type));
                return [...manual, ...(saved || []).filter(player => !manualDraws.has(player.type))];
            }

            function wtaTournamentEdition(key) {
                return /^https:\/\/www\.wtatennis\.com\/tournaments\/(\d+)\/[a-z\d-]+\/(\d{4})\/player-list$/i.exec(key)
                    ?.slice(1).join(':');
            }

            async function readEntryDraws() {
                const catalogues = await Promise.all(['wta', 'itf'].map(source => window.readLiveDrawCatalogue?.(source)));
                return catalogues.flatMap(draws => draws || []);
            }

            function entryDrawKey(key) {
                return wtaTournamentEdition(key) || key;
            }

            function hidePublishedEntries(draws) {
                if (!draws?.length) return false;
                for (const draw of draws) {
                    if (draw.types.includes('MDS')) publishedMainDraws.add(entryDrawKey(draw.key));
                }
                const menu = document.querySelector('#view-entrylists .entry-menu');
                const hidden = [...menu.querySelectorAll('.entry-menu-item')]
                    .filter(item => publishedMainDraws.has(entryDrawKey(item.dataset.key)));
                if (!hidden.length) return false;
                for (const item of hidden) item.remove();
                for (const heading of menu.querySelectorAll('.entry-menu-week')) {
                    if (!heading.nextElementSibling?.classList.contains('entry-menu-item')) heading.remove();
                }
                if (!menu.querySelector('.entry-menu-item.active')) menu.querySelector('.entry-menu-item')?.classList.add('active');
                return true;
            }

            function setEntryMenuSurface(item, value) {
                if (typeof value !== 'string') return;
                const surface = /\b(hard|clay|grass|carpet)\b/i.exec(value)?.[0].toLowerCase();
                const marker = item.querySelector('.entry-menu-dot');
                if (!surface || !marker || marker.dataset.surface === surface) return;
                const label = surface[0].toUpperCase() + surface.slice(1) + ' court';
                marker.dataset.surface = surface;
                marker.title = label;
                marker.setAttribute('aria-label', label);
            }

            async function fillEntryMenuSurfaces() {
                const pending = new Map();
                const saved = window.WTARG_DATA.entryCalendarSurfaces || {};
                for (const marker of document.querySelectorAll('#view-entrylists .entry-menu-dot[data-surface=""]')) {
                    const item = marker.closest('.entry-menu-item');
                    const key = item.dataset.key.replace(/#qual$/, '');
                    const edition = wtaTournamentEdition(key);
                    const calendarKey = edition ? `wta:${edition}` : `itf:${key}`;
                    if (Object.hasOwn(saved, calendarKey)) setEntryMenuSurface(item, saved[calendarKey]);
                    else if (edition || key.startsWith('w-itf-')) pending.set(marker, calendarKey);
                }
                if (!pending.size) return;
                const keys = [...pending.values()];
                const [wta, itf] = await Promise.all([
                    keys.some(key => key.startsWith('wta:')) && window.readSharedWtaSnapshot?.('calendar'),
                    keys.some(key => key.startsWith('itf:')) && window.readSharedWtaSnapshot?.('itfCalendar'),
                ]);
                const surfaces = new Map();
                if (Array.isArray(wta?.items)) {
                    for (const event of wta.items) surfaces.set(`wta:${event?.tournamentGroup?.id}:${event?.year}`, event?.surface);
                }
                if (Array.isArray(itf?.items)) {
                    for (const event of itf.items) surfaces.set(event?.key, event?.surface);
                }
                for (const [marker, key] of pending) {
                    if (marker.isConnected && !marker.dataset.surface) {
                        setEntryMenuSurface(marker.closest('.entry-menu-item'), surfaces.get(key));
                    }
                }
            }

            function addManualEntryLists() {
                const menu = document.querySelector('#view-entrylists .entry-menu');
                const visible = new Map([...menu.querySelectorAll('.entry-menu-item')].map(item => [item.dataset.key, item]));
                for (const [key, list] of manualEntryLists) {
                    if (publishedMainDraws.has(entryDrawKey(key))) continue;
                    const item = visible.get(key) || addLiveEntryMenuItem(menu, key, new Date(list.week + 'T00:00:00Z'),
                        list, 'manualEntryList');
                    setEntryMenuSurface(item, list.surface);
                }
            }

            function addLiveEntryMenuItem(menu, key, week, model, source) {
                const weekDate = week.toISOString().slice(0, 10);
                const headings = [...menu.querySelectorAll('.entry-menu-week')];
                let heading = headings.find(item => item.dataset.entryWeek === weekDate);
                if (!heading) {
                    heading = document.createElement('div');
                    heading.className = 'entry-menu-week';
                    heading.dataset.entryWeek = weekDate;
                    heading.dataset.sharedWtaWeek = '';
                    heading.textContent = new Intl.DateTimeFormat('en-US', {month: 'long', day: 'numeric', timeZone: 'UTC'})
                        .format(week).toUpperCase();
                    menu.insertBefore(heading, headings.find(item => item.dataset.entryWeek > weekDate) || null);
                }
                const item = document.createElement('div');
                item.dataset[source] = '';
                item.className = 'entry-menu-item';
                item.dataset.key = key;
                item.dataset.level = model.level;
                const presentation = window.WTARG_DATA.calendarPresentation;
                const name = calendarDisplayName(model.label || model.name, presentation);
                const host = model.countryCode || model.country;
                const country = calendarCountry(name, typeof host === 'string' ? host : '', presentation);
                item.dataset.country = country;
                const surfaceDot = '<span class="tournament-surface-dot entry-menu-dot" data-surface="" ' +
                    'role="img" title="Surface unconfirmed" aria-label="Surface unconfirmed"></span>';
                const gmBadge = '<span class="entry-menu-gm" title="WTN geometric mean"><span class="entry-menu-gm-value">-</span></span>';
                item.innerHTML = `<div class="entry-menu-top">${surfaceDot}<span class="entry-menu-level">${escapeHtml(model.level)}</span>` +
                    `<span class="entry-menu-flag">${countryFlag(country, false)}</span>${gmBadge}</div>` +
                    `<div class="entry-menu-name">${escapeHtml(compactCalendarName(name, presentation))}</div>`;
                let last = heading;
                while (last.nextElementSibling?.classList.contains('entry-menu-item')) last = last.nextElementSibling;
                last.after(item);
                return item;
            }

            function applySharedWtaEntries(snapshot) {
                const today = new Date(`${madridToday.format(new Date())}T00:00:00Z`);
                const nextWeek = +today + (7 - (today.getUTCDay() + 6) % 7) * 86400000;
                const version = `${snapshot.saved_at}|${nextWeek}`;
                if (version === _sharedEntriesSavedAt || !(Date.parse(snapshot.saved_at) <= Date.now()) ||
                    !Array.isArray(snapshot.models)) return false;
                const menu = document.querySelector('#view-entrylists .entry-menu');
                if (!menu) return false;
                const saved = window.WTARG_DATA.tournaments || tournamentData;
                const keys = new Map(Object.keys(saved).filter(key => wtaTournamentEdition(key))
                    .map(key => [wtaTournamentEdition(key), key]));
                for (const key of manualEntryLists.keys()) {
                    const edition = wtaTournamentEdition(key);
                    if (edition) keys.set(edition, key);
                }
                const ratings = manualWtaRatings();
                const visible = new Map([...menu.querySelectorAll('.entry-menu-item')].map(item => [item.dataset.key, item]));
                const next = new Map();
                const withdrawals = new Map();
                for (const model of snapshot.models) {
                    const sourceKey = `https://www.wtatennis.com${model?.player_list_path || ''}`;
                    const id = wtaTournamentEdition(sourceKey);
                    const week = Date.parse(model?.week + 'T00:00:00Z');
                    if (!id || publishedMainDraws.has(id) || !(week >= nextWeek) ||
                        typeof model.name !== 'string' || typeof model.level !== 'string' ||
                        !Array.isArray(model.main) || !Array.isArray(model.qualifying)) continue;
                    const key = keys.get(id) || sourceKey;
                    for (const [side, listKey] of [['main', key], ['qualifying', key + '#qual']]) {
                        const savedList = manualEntryLists.get(listKey);
                        if (!savedList?.[side]) continue;
                        const list = entryListForModel(savedList, model, side);
                        if (list !== savedList) {
                            Object.assign(savedList, list, { players: manualListPlayers(list, savedList.players) });
                        }
                    }
                    const previous = saved[key] || [];
                    const previousById = new Map(previous.map(player => [String(player.player_id || ''), player]));
                    const players = [['MAIN', model.main], ['QUAL', model.qualifying]].flatMap(([type, list]) => {
                        if (!list.length || list.some(player => !/^\d+$/.test(player?.id) || typeof player.name !== 'string')) {
                            return previous.filter(player => player.type === type);
                        }
                        return list.map((player, index) => {
                            const previousPlayer = previousById.get(player.id);
                            return {...previousPlayer,
                                player_id: player.id, name: getDisplayNameForIdentity('wta', player.id, player.name),
                                country: String(player.country || '-'), rank: Object.hasOwn(player, 'rank')
                                    ? player.rank ?? '-' : previousPlayer?.rank ?? '-', type,
                                special_ranking: player.special_ranking, entry_rank: player.entry_rank,
                                entry_rank_inferred: player.entry_rank_inferred,
                                wtn: savedSinglesWtn('wta', player.id) ?? ratings.get(player.id) ?? previousPlayer?.wtn,
                                ...(Object.hasOwn(player, 'seed_rank') ? {seed_rank: player.seed_rank, seed: player.seed} : {}),
                                pos: String(index + 1), pos_num: index + 1};
                        });
                    });
                    if (!players.length) continue;
                    next.set(key, [...players, ...previous.filter(player => !['MAIN', 'QUAL'].includes(player.type))]);
                    const cutoff = new Date(week - 2 * 86400000).toISOString().slice(0, 10);
                    const current = new Set(players.map(player => String(player.player_id)));
                    const seen = new Set();
                    const removals = [];
                    for (const change of Array.isArray(model.changes) ? model.changes : []) {
                        if (!change || !/^\d+$/.test(change.player_id) || seen.has(change.player_id)) continue;
                        seen.add(change.player_id);
                        if (change.action !== 'removed' || change.confirmed !== true || current.has(change.player_id) ||
                            !/^\d{4}-\d{2}-\d{2}$/.test(change.date) || change.date >= cutoff || typeof change.name !== 'string') continue;
                        const draw = change.draw === 'main' ? 'MD' : 'Q';
                        removals.push({date: change.date, player_id: change.player_id,
                            name: getDisplayNameForIdentity('wta', change.player_id, change.name),
                            country: String(change.country || '-'), rank: change.rank ?? '-',
                            position: Number.isInteger(change.pos) ? `${change.pos}-${draw}` : '—'});
                    }
                    if (removals.length) withdrawals.set(key, removals);
                    const item = visible.get(key) || addLiveEntryMenuItem(menu, key, new Date(week), model, 'sharedWta');
                    visible.set(key, item);
                    setEntryMenuSurface(item, model.surface);
                }
                for (const item of menu.querySelectorAll('[data-shared-wta]')) {
                    if (!next.has(item.dataset.key)) item.remove();
                }
                for (const heading of menu.querySelectorAll('[data-shared-wta-week]')) {
                    if (!heading.nextElementSibling?.classList.contains('entry-menu-item')) heading.remove();
                }
                _sharedEntryPlayers = next;
                _sharedWithdrawals = withdrawals;
                _sharedEntriesSavedAt = version;
                if (!menu.querySelector('.entry-menu-item.active')) menu.querySelector('.entry-menu-item')?.classList.add('active');
                return true;
            }

            function applySharedItfEntries(snapshot) {
                if (snapshot.schema_version !== 1 || !Array.isArray(snapshot.models)) return false;
                const rankWeeks = snapshot.models.map(model => model?.entry_rank_date || '').join(',');
                const specialRanks = snapshot.models.filter(model => Array.isArray(model?.players)).flatMap(model => model.players
                    .filter(player => player.special_ranking).map(player => [model.key, player.player_id, player.rank]));
                const version = `${snapshot.saved_at}|${snapshot.models.length}|${rankWeeks}|${specialRanks}`;
                if (version === _itfEntriesVersion) return false;
                const menu = document.querySelector('#view-entrylists .entry-menu');
                if (!menu) return false;
                const visible = new Map([...menu.querySelectorAll('.entry-menu-item')].map(item => [item.dataset.key, item]));
                const entries = new Map();
                for (const model of snapshot.models) {
                    if (!/^w-itf-[a-z]{3}-\d{4}-\d{1,6}$/.test(model?.key) || !Array.isArray(model.players) ||
                        !model.players.length || typeof model.name !== 'string' || typeof model.level !== 'string' ||
                        manualEntryLists.has(model.key)) continue;
                    const start = new Date(model.startDate + 'T00:00:00Z');
                    if (!Number.isFinite(start.getTime())) continue;
                    const saved = new Map((window.WTARG_DATA.tournaments?.[model.key] || [])
                        .filter(player => player.player_id).map(player => [String(player.player_id), player]));
                    const players = model.players.map(player => {
                        const previous = saved.get(player.player_id);
                        const wtn = entryWtnToNumber(previous?.wtn) !== null ? previous.wtn : player.wtn;
                        return { ...player,
                            name: itfEntryPlaceholder(player.name) || getDisplayNameForIdentity('itf', player.player_id, player.name),
                            seed_rank: player.seed_rank ?? previous?.seed_rank,
                            seed: player.seed ?? previous?.seed,
                            wtn: entryWtnToNumber(wtn) === null ? savedSinglesWtn('itf', player.player_id) ?? wtn : wtn };
                    });
                    entries.set(model.key, { ...model, players });
                    if (publishedMainDraws.has(model.key) || window.WTARG_DATA.schedule?.events?.[model.key]?.closed) continue;
                    start.setUTCDate(start.getUTCDate() - (start.getUTCDay() + 6) % 7);
                    const item = visible.get(model.key) || addLiveEntryMenuItem(menu, model.key, start, model, 'sharedItf');
                    visible.set(model.key, item);
                    setEntryMenuSurface(item, model.surface);
                }
                for (const item of menu.querySelectorAll('[data-shared-itf]')) {
                    if (!entries.has(item.dataset.key)) item.remove();
                }
                for (const heading of menu.querySelectorAll('[data-shared-wta-week]')) {
                    if (!heading.nextElementSibling?.classList.contains('entry-menu-item')) heading.remove();
                }
                _liveItfEntries = entries;
                _itfEntriesVersion = version;
                if (!menu.querySelector('.entry-menu-item.active')) menu.querySelector('.entry-menu-item')?.classList.add('active');
                return true;
            }

            let _sharedViewCheckedAt = 0;
            window.refreshSharedWtaView = async function refreshSharedWtaView() {
                const tab = _currentTabName;
                if (_urlStateApplying || !['entrylists', 'rankings'].includes(tab) ||
                    Date.now() - _sharedViewCheckedAt < 300000) return;
                _sharedViewCheckedAt = Date.now();
                const resources = tab === 'entrylists' ? ['entries', 'itfEntries'] : ['rankings', 'rankingWeeks'];
                const [snapshot, other, draws, seedsChanged] = await Promise.all([
                    ...resources.map(resource => window.readSharedWtaSnapshot?.(resource)),
                    tab === 'entrylists' ? readEntryDraws() : null,
                    tab === 'entrylists' ? refreshManualEntrySeeds() : false,
                ]);
                if (_currentTabName !== tab) return;
                if (tab === 'entrylists') {
                    const drawsChanged = hidePublishedEntries(draws);
                    const wtaChanged = snapshot && applySharedWtaEntries(snapshot);
                    const itfChanged = other && applySharedItfEntries(other);
                    if (drawsChanged || wtaChanged || itfChanged || seedsChanged) updateEntryList();
                    await fillEntryMenuSurfaces();
                } else {
                    addRankingWeeks(other);
                    if (snapshot) useSharedRankings(snapshot);
                    if (_rankingsMode !== 'old' && latestRankingDate()) {
                        await showRankingMode(_rankingsMode, _rankingsDisplayedDate);
                    }
                }
            };

            function entryWithdrawalsAvailable(key) {
                if (manualEntryLists.get(key)?.teamRoster) return false;
                if (key.startsWith('http')) return true;
                const deadline = _liveItfEntries.get(key)?.deadline || window.WTARG_DATA?.entryWithdrawals?.[key]?.deadline;
                // Match the refresh pipeline's calendar day, independent of the visitor's timezone.
                const today = madridToday.format(new Date());
                return !!deadline && today >= deadline;
            }

            function entryWithdrawalLabel() {
                if (isMobileEntryLists()) {
                    return _entryWithdrawalsActive ? 'Entry List' : 'Withdrawals';
                }
                return _entryWithdrawalsActive ? 'Show E-List' : 'Show Withdrawals';
            }

            function syncEntryWithdrawalLabel() {
                const btn = document.getElementById('btn-prio1');
                if (!btn || !_entrySelectedKey || !entryWithdrawalsAvailable(_entrySelectedKey)) return;
                btn.textContent = entryWithdrawalLabel();
            }

            function togglePrio1() {
                if (entryWithdrawalsAvailable(_entrySelectedKey)) {
                    _entryWithdrawalsActive = !_entryWithdrawalsActive;
                    _prioFilterActive = false;
                } else {
                    _prioFilterActive = !_prioFilterActive;
                }
                updateEntryList();
            }

            function renderEntryWithdrawals(key, body) {
                // The shared WTA edition has one history, but manual qualifying has its own page.
                const qualifying = key.endsWith('#qual');
                const edition = qualifying ? key.slice(0, -5) : key;
                const split = manualEntryLists.has(edition + '#qual');
                const manual = manualEntryLists.get(key)?.withdrawals || [];
                const rows = manual.map(row => ({ ...row, position: `${row.pos}-${qualifying ? 'Q' : 'MD'}` }));
                const saved = window.WTARG_DATA?.entryWithdrawals?.[edition]?.rows || [];
                for (const row of [...saved, ...(_sharedWithdrawals.get(edition) || [])]) {
                    if (split && row.position.endsWith('-Q') !== qualifying) continue;
                    if (manual.some(player => player.player_id === row.player_id || player.name === row.name)) continue;
                    if (!rows.some(player => player.name === row.name && player.date === row.date)) rows.push(row);
                }
                for (const row of _liveItfEntries.get(key)?.withdrawals || []) {
                    const name = getDisplayNameForIdentity('itf', row.player_id, row.name);
                    if (rows.some(saved => saved.name === name && saved.date === row.date)) continue;
                    const draw = { MAIN: 'MD', QUAL: 'Q', ALT: 'ALT' }[row.type];
                    rows.push({ ...row, name, position: row.pos && draw ? `${row.pos}-${draw}` : '—' });
                }
                rows.sort((a, b) => b.date.localeCompare(a.date));
                body.replaceChildren();
                if (!rows.length) {
                    const cell = body.insertRow().insertCell();
                    cell.colSpan = 4;
                    cell.className = 'cell-state-info';
                    cell.textContent = 'No withdrawals recorded.';
                    return;
                }
                rows.forEach(player => {
                    const row = body.insertRow();
                    const position = row.insertCell();
                    position.className = 'entry-pos-col';
                    position.textContent = player.position;
                    const name = row.insertCell();
                    name.className = 'entry-player-col';
                    name.style.textAlign = 'left';
                    // Provider names are text, never markup.
                    name.insertAdjacentHTML('beforeend', countryFlag(player.country, false) + ' ');
                    name.insertAdjacentHTML('beforeend', playerLink(player.name, {
                        source: entryPlayerSource(key), id: player.player_id, country: player.country
                    }));
                    const rank = row.insertCell();
                    rank.className = 'entry-rank-col';
                    rank.textContent = player.rank || '-';
                    const date = row.insertCell();
                    date.className = 'entry-date-col';
                    date.textContent = player.date;
                });
            }

            function renderRows(list, isMain, isITF, renumber, showSeed, seedMap = null, showWtn = _entryWtnVisible) {
                const prioCell = p => isITF ? `<td class="entry-pr-col">${escapeHtml(p.priority||'')}</td>` : '';
                const seedCell = p => {
                    if (!showSeed) return '';
                    if (seedMap && seedMap.has(p)) return `<td class="entry-seed-col">${seedMap.get(p)}</td>`;
                    return `<td class="entry-seed-col">${Number.isInteger(p.seed) ? p.seed : '-'}</td>`;
                };
                let html = '';
                list.forEach((p, i) => {
                    const displayPos = renumber ? (i + 1) : p.pos;
                    const bold = isMain ? 'font-weight:bold;' : '';
                    const flag = (p.country && p.country !== '-') ? countryFlag(p.country, false) + ' ' : '';
                    const nameDisplay = p.name.startsWith('(')
                        ? (isITF && itfEntryPlaceholder(p.name)) || p.name
                        : getDisplayName(p.name.toUpperCase());
                    const wtnCell = showWtn ? `<td class="entry-wtn-col">${escapeHtml(entryWtnDisplay(p))}</td>` : '';
                    const srTitle = p.entry_rank_inferred || p.special_ranking === 'inferred' ? ' title="Inferred Special Ranking"' :
                        p.special_ranking === 'official' ? ' title="Special Ranking"' : '';
                    const link = playerLink(nameDisplay, {source: isITF ? 'itf' : 'wta', id: p.player_id, country: p.country});
                    html += `<tr><td class="entry-pos-col">${escapeHtml(displayPos)}</td><td class="entry-player-col" style="text-align:left;${bold}">${flag}${link}</td>${seedCell(p)}${wtnCell}<td class="entry-rank-col"${srTitle}>${escapeHtml(entryRankDisplay(p))}</td>${prioCell(p)}</tr>`;
                });
                return html;
            }

            function teamRosterRows(players) {
                const groups = new Map();
                for (const player of players) {
                    if (!groups.has(player.group)) groups.set(player.group, []);
                    groups.get(player.group).push(player);
                }
                return [...groups].map(([group, roster]) => {
                    roster.sort((a, b) => (a.rank ?? Infinity) - (b.rank ?? Infinity) || a.name.localeCompare(b.name));
                    const heading = `<tr class="divider-row"><td colspan="${_entryWtnVisible ? 4 : 3}">${escapeHtml(group)}</td></tr>`;
                    return heading + renderRows(roster, true, false, true, false);
                }).join('');
            }

            async function loadTeamRanks(list) {
                const rankings = list.entryRankDate
                    ? await entryRankingPlayers(list.entryRankDate)
                    : await currentRankingPlayers(await window.readSharedWtaSnapshot('rankings'));
                if (!rankings?.length) throw new Error('Entry rankings unavailable');
                const ranks = new Map();
                for (const row of rankings) {
                    const identity = {source: 'wta', id: row.id, country: row.c, dob: row.d};
                    const id = row.id || playerDirectory.resolve(row.n, identity)?.wta_id;
                    if (id) ranks.set(String(id), row.r);
                }
                for (const player of list.players) player.rank = ranks.get(player.wta_id);
                if (_currentTabName !== 'entrylists') return;
                if (_entrySelectedKey === list.id) {
                    document.getElementById('entry-body').innerHTML = teamRosterRows(list.players);
                    setEntryDrawStrength(list.players, list.id);
                }
                updateEntryMenuLabels();
            }

            function entryListTableMarkup(key) {
                const players = entryPlayers(key);
                if (!players?.length) return '<p class="op-card-note">No entry list available yet.</p>';
                const isITF = entryPlayerSource(key) === 'itf';
                const showSeed = players.some(player => Number.isInteger(player.seed));
                const cols = (isITF ? 4 : 3) + (showSeed ? 1 : 0);
                const main = players.filter(player => player.type === 'MAIN').sort(entryByPos);
                const qual = players.filter(player => player.type === 'QUAL').sort(entryByPos);
                const alt = players.filter(player => player.type === 'ALT').sort(entryByPos);
                let rows = renderRows(main, true, isITF, false, showSeed, null, false);
                if (qual.length) {
                    if (!key.endsWith('#qual')) rows += `<tr class="divider-row"><td colspan="${cols}">QUALIFYING</td></tr>`;
                    rows += renderRows(qual, false, isITF, false, showSeed, null, false);
                }
                if (alt.length) {
                    rows += `<tr class="divider-row"><td colspan="${cols}">ALTERNATES</td></tr>`;
                    rows += renderRows(alt, false, isITF, false, showSeed, null, false);
                }
                return `<table class="op-entry-table${isITF ? ' entry-itf' : ''}"><thead><tr>`
                    + '<th class="entry-pos-col" style="width:35px;min-width:35px">#</th>'
                    + '<th class="entry-player-col">PLAYER</th>'
                    + (showSeed ? '<th class="entry-seed-col" style="width:35px">S</th>' : '')
                    + '<th class="entry-rank-col" style="width:70px">E-Rank</th>'
                    + (isITF ? '<th class="entry-pr-col" style="width:35px"><span class="entry-pr-desktop-label">PRIO</span><span class="entry-pr-mobile-label">PR</span></th>' : '')
                    + '</tr></thead><tbody>' + rows + '</tbody></table>';
            }

            function setEntryListState(state) {
                const view = document.getElementById('view-entrylists');
                if (view.dataset.entryState === state) return;
                view.dataset.entryState = state;
                document.getElementById('entrylists-table').setAttribute('aria-busy', String(state === 'loading'));
                if (state !== 'ready') document.getElementById('entry-status').textContent = state === 'empty'
                    ? 'No entry list available yet.' : 'Loading entry lists...';
            }

            function updateEntryList(key, name) {
                if (!key) {
                    const active = document.querySelector('#view-entrylists .entry-menu-item.active');
                    if (!active) {
                        setEntryListState('empty');
                        return;
                    }
                    key = active.getAttribute('data-key');
                    name = entryMenuNameForItem(active);
                }
                const body = document.getElementById('entry-body');
                if (_entrySelectedKey !== key) {
                    _entryWithdrawalsActive = false;
                    _entrySelectedKey = key;
                }
                document.getElementById('entry-title').textContent = name || 'Entry List';
                const players = entryPlayers(key) || [];
                setEntryListState('ready');
                const list = manualEntryLists.get(key);
                const teamRoster = list?.teamRoster;
                const isITF = entryPlayerSource(key) === 'itf';
                const withdrawalsAvailable = entryWithdrawalsAvailable(key);
                if (withdrawalsAvailable) _prioFilterActive = false;
                else _entryWithdrawalsActive = false;
                document.getElementById('entry-prio-header').style.display = isITF && !_entryWithdrawalsActive ? '' : 'none';
                const btn = document.getElementById('btn-prio1');
                btn.hidden = Boolean(teamRoster);
                if (!isITF) _prioFilterActive = false;
                btn.textContent = withdrawalsAvailable
                    ? entryWithdrawalLabel()
                    : (_prioFilterActive ? 'Show All' : 'Show Prio 1');
                btn.setAttribute('aria-pressed', String(_entryWithdrawalsActive || _prioFilterActive));
                const table = document.getElementById('entrylists-table');
                table.classList.toggle('entry-itf', isITF);
                table.classList.toggle('entry-withdrawals', _entryWithdrawalsActive);
                document.getElementById('entry-date-header').style.display = _entryWithdrawalsActive ? '' : 'none';
                const showSeed = players.some(p => Number.isInteger(p.seed));
                document.getElementById('entry-seed-header').style.display = showSeed && !_entryWithdrawalsActive ? '' : 'none';
                document.getElementById('entry-wtn-header').style.display = _entryWtnVisible && !_entryWithdrawalsActive ? '' : 'none';
                if (teamRoster) {
                    body.innerHTML = teamRosterRows(players);
                    setEntryDrawStrength(players, key);
                    updateEntryMenuLabels();
                    syncEntryMenuToggle();
                    syncUrlStateForTab('entrylists');
                    return;
                }
                if (_entryWithdrawalsActive) {
                    renderEntryWithdrawals(key, body);
                    setEntryDrawStrength(players.filter(p => p.type === 'MAIN'), key, players, entryByPos);
                    updateEntryMenuLabels();
                    syncEntryMenuToggle();
                    syncUrlStateForTab('entrylists');
                    return;
                }
                let html = '';
                const rankScore = p => {
                    const r = String((p.special_ranking ? p.current_rank : p.rank) || '');
                    const m = r.match(/\d+(\.\d+)?/);
                    const n = m ? parseFloat(m[0]) : 9999;
                    if (r.startsWith('WTN')) return [2, n];
                    if (r.startsWith('ITF')) return [1, n];
                    return [0, n];
                };
                const byRank = (a, b) => {
                    const [ta, na] = rankScore(a);
                    const [tb, nb] = rankScore(b);
                    return (ta - tb) || (na - nb) || String(a.name || '').localeCompare(String(b.name || ''));
                };
                const main = players.filter(p => p.type === 'MAIN').sort(entryByPos);
                const qual = players.filter(p => p.type === 'QUAL').sort(entryByPos);
                const alt = players.filter(p => p.type === 'ALT').sort(entryByPos);
                const cols = (isITF ? 4 : 3) + (_entryWtnVisible ? 1 : 0) + (showSeed ? 1 : 0);
                const qualifyingDivider = key.endsWith('#qual')
                    ? ''
                    : `<tr class="divider-row"><td colspan="${cols}">QUALIFYING</td></tr>`;
                let displayMain = main;
                let displayQual = qual;
                let displayAlt = alt;
                let prioSeedMap = null;

                if (_prioFilterActive) {
                    // JR prio1 players go at the bottom; non-prio1 JR spots filled from qual/alt
                    const mainJRPrio1 = main.filter(p => (p.entry === 'JR' || p.entry === 'JA') && p.priority === '1');
                    const mainRegular = main.filter(p => p.entry !== 'JR' && p.entry !== 'JA');
                    const regularSpots = main.length - mainJRPrio1.length;
                    const pool = [
                        ...mainRegular.filter(p => p.priority === '1'),
                        ...qual.filter(p => p.priority === '1'),
                        ...alt.filter(p => p.priority === '1'),
                    ];
                    displayMain = [
                        ...pool.slice(0, regularSpots),
                        ...mainJRPrio1,
                    ];
                    const seedSlots = Math.max(0, ...main
                        .map(p => Number.isInteger(p.seed) ? p.seed : 0));
                    const seedRankValue = p => {
                        const n = Number(p.seed_rank);
                        return Number.isFinite(n) && n > 0 ? n : null;
                    };
                    const bySeedRank = (a, b) => {
                        const sa = Number.isInteger(a.seed) ? a.seed : 9999;
                        const sb = Number.isInteger(b.seed) ? b.seed : 9999;
                        if (sa !== sb) return sa - sb;
                        const ra = seedRankValue(a);
                        const rb = seedRankValue(b);
                        if (ra !== null || rb !== null) {
                            return ((ra ?? 9999) - (rb ?? 9999)) || byRank(a, b);
                        }
                        return byRank(a, b);
                    };
                    const prioSeedCandidates = displayMain
                        .filter(p => !(String(p.name || '').startsWith('(')))
                        .sort(bySeedRank)
                        .slice(0, seedSlots);
                    prioSeedMap = new Map(prioSeedCandidates.map((p, i) => [p, i + 1]));
                    const remainingPool = pool.slice(regularSpots);
                    displayQual = remainingPool.slice(0, qual.length);
                    displayAlt  = remainingPool.slice(qual.length);
                    html += renderRows(displayMain, true, isITF, true, showSeed, prioSeedMap);
                    if (displayQual.length > 0) {
                        html += qualifyingDivider;
                        html += renderRows(displayQual, false, isITF, true, showSeed);
                    }
                    if (displayAlt.length > 0) {
                        html += `<tr class="divider-row"><td colspan="${cols}">ALTERNATES</td></tr>`;
                        html += renderRows(displayAlt, false, isITF, true, showSeed);
                    }
                } else {
                    html += renderRows(displayMain, true, isITF, false, showSeed);
                    if (qual.length > 0) {
                        html += qualifyingDivider;
                        html += renderRows(qual, false, isITF, false, showSeed);
                    }
                    if (alt.length > 0) {
                        html += `<tr class="divider-row"><td colspan="${cols}">ALTERNATES</td></tr>`;
                        html += renderRows(alt, false, isITF, false, showSeed);
                    }
                }
                body.innerHTML = html || `<tr><td colspan="${cols}" class="cell-state-info">No entry list available yet.</td></tr>`;
                setEntryDrawStrength(displayMain, key, players, entryByPos);
                updateEntryMenuLabels();
                syncEntryMenuToggle();
                syncUrlStateForTab('entrylists');
            }


            let currentPlayerData = [];

            function getRowMatchType(row) {
                const explicit = (row['MATCH_TYPE'] || row['matchType'] || '').toString().trim();
                if (explicit) return explicit;

                // Backward-compatible fallback for older rows without matchType.
                const category = row.CATEGORY || '';
                if (category === 'GS' || category === 'OG' || category === 'Fed/BJK Cup') return category;
                return /\b(?:ITF|W\d+)\b/i.test(category + ' ' + (row.TOURNAMENT || '')) ? 'ITF' : 'WTA';
            }

            function historyCategoryLabels(row) {
                const type = getRowMatchType(row);
                const tour = historyTourLabels[type];
                const category = row.CATEGORY || '';
                if (type !== 'WTA' && type !== 'ITF') return [tour || category || type];
                if (!category) return [tour];
                const level = ['125K', '125K Series'].includes(category) ? 'WTA 125' : category;
                return [tour, level];
            }

            function getRowYear(row) {
                const dateStr = (row['DATE'] || '').toString().trim();
                const match = dateStr.match(/^(\d{4})/);
                return match ? match[1] : '';
            }

            function getResultLabel(row, isWinner) {
                const statusDesc = (row['_resultStatusDesc'] || '').toString().toLowerCase();
                const scoreText = (row['SCORE'] || '').toString().toLowerCase();
                const isRet = statusDesc.includes('retired') || statusDesc.includes('ret.') || scoreText.includes('ret.');
                const isDef = statusDesc.includes('default') || statusDesc.includes('def.') || scoreText.includes('def.');

                if (isWinner) {
                    if (isRet) return 'Wins by RET';
                    if (isDef) return 'Wins by DEF';
                    return 'Wins';
                }
                if (isRet) return 'Losses by RET';
                if (isDef) return 'Losses by DEF';
                return 'Losses';
            }

            function isTeamEventRow(row) {
                const matchType = (row['MATCH_TYPE'] || row['matchType'] || '').toString();
                const category = (row['CATEGORY'] || row['tournamentCategory'] || '').toString();
                const tournament = (row['TOURNAMENT'] || row['tournamentName'] || '').toString();
                return (
                    matchType === 'Fed/BJK Cup' ||
                    category.includes('Fed/BJK Cup') ||
                    tournament.includes('BJK') ||
                    tournament.includes('Fed Cup')
                );
            }

            function isDoublesHistoryRow(row) {
                const wName = (row['_winnerName'] || '').toString();
                const lName = (row['_loserName'] || '').toString();
                const playerName = (row['PLAYER'] || '').toString();
                const opponentName = (row['OPPONENT'] || '').toString();
                return (
                    wName.includes('/') ||
                    lName.includes('/') ||
                    playerName.includes('/') ||
                    opponentName.includes('/')
                );
            }

            function getHistoryPerspective(row, selectedPlayer) {
                if (typeof row._profileWon === 'boolean') return {isWinner: row._profileWon};
                const winnerNameRaw = (row['_winnerName'] || "").toString().toUpperCase();
                const loserNameRaw = (row['_loserName'] || "").toString().toUpperCase();
                const winnerNameNormalized = getDisplayName(winnerNameRaw).toUpperCase();
                const loserNameNormalized = getDisplayName(loserNameRaw).toUpperCase();
                const winnerCountry = (row['_winnerCountry'] || '').toString().trim().toUpperCase();
                const loserCountry = (row['_loserCountry'] || '').toString().trim().toUpperCase();

                // Always keep the ARG side in PLAYER when only one side is ARG.
                if (winnerCountry === 'ARG' && loserCountry !== 'ARG') {
                    return {
                        isWinner: true,
                        winnerNameRaw,
                        loserNameRaw,
                        winnerNameNormalized,
                        loserNameNormalized
                    };
                }
                if (loserCountry === 'ARG' && winnerCountry !== 'ARG') {
                    return {
                        isWinner: false,
                        winnerNameRaw,
                        loserNameRaw,
                        winnerNameNormalized,
                        loserNameNormalized
                    };
                }

                // If both are ARG (or neither), preserve selected-player perspective when possible.
                if (selectedPlayer && selectedPlayer !== '__ALL__') {
                    if (winnerNameNormalized === selectedPlayer) {
                        return {
                            isWinner: true,
                            winnerNameRaw,
                            loserNameRaw,
                            winnerNameNormalized,
                            loserNameNormalized
                        };
                    }
                    if (loserNameNormalized === selectedPlayer) {
                        return {
                            isWinner: false,
                            winnerNameRaw,
                            loserNameRaw,
                            winnerNameNormalized,
                            loserNameNormalized
                        };
                    }
                }

                return {
                    isWinner: true,
                    isAllArgentine: selectedPlayer === '__ALL__' && winnerCountry === 'ARG' && loserCountry === 'ARG',
                    winnerNameRaw,
                    loserNameRaw,
                    winnerNameNormalized,
                    loserNameNormalized
                };
            }

            function _formatTournName(name, category, matchType) {
                if (!name) return '';
                name = name.replace(/\s*\(\s*moved\s+from\b[^)]*\)/gi, '').trim();
                if ((matchType || '').toUpperCase() === 'ITF' || (category || '').toUpperCase() === 'GS') return name;
                if (name.toUpperCase().includes('MALLORCA')) return 'WTA 125 Mallorca';
                if (matchType === 'Fed/BJK Cup') {
                    const stage = name.split(' - ', 1)[0];
                    if (/^play[- ]?offs$/i.test(stage)) return 'Fed/BJK Cup Playoffs';
                    if (/^qualifiers$/i.test(stage)) return 'Fed/BJK Cup Qualifiers';
                }
                const displayCategory = category && category.toUpperCase() === 'WT' ? 'World Tour' : (category && category.toUpperCase() === 'OG' ? '' : category);
                const sep = name.lastIndexOf(' - ');
                let label = sep === -1 ? name : name.slice(sep + 3).split(',')[0].trim();
                if (/^(?:WTA 125|125K(?: Series)?)$/i.test(displayCategory || '')) {
                    label = label.replace(/(?:^|\s+)(?:WTA\s+)?125(?:K(?:\s+Series)?)?(?=\s|$)/gi, '').trim();
                }
                return [displayCategory, label].filter(Boolean).join(' ');
            }

            function getRoundFilterLabel(row) {
                const roundValue = (row['ROUND'] || '').toString().trim();
                if (!roundValue) return '';
                const abbr = displayRound(roundValue, row['TOURNAMENT_ID'] || '', row['DATE'] || '',
                    row['TOURNAMENT'] || '', row['CATEGORY'] || '', row['MATCH_TYPE'] || '', row['DRAW'] || '');
                return isTeamEventRow(row) ? 'Team - ' + abbr : abbr;
            }

            function escapeHtml(value) {
                return String(value ?? '').replace(/[&<>"']/g, ch => ({
                    '&': '&amp;',
                    '<': '&lt;',
                    '>': '&gt;',
                    '"': '&quot;',
                    "'": '&#39;'
                }[ch]));
            }

            function normalizeHistoryFilterValues(values) {
                if (Array.isArray(values)) return values.filter(Boolean);
                return values ? [values] : [];
            }

            function mergeUniqueHistoryFilterValues(values, selectedValues) {
                const merged = [];
                const seen = new Set();
                [...normalizeHistoryFilterValues(values), ...normalizeHistoryFilterValues(selectedValues)].forEach(value => {
                    if (!value || seen.has(value)) return;
                    seen.add(value);
                    merged.push(value);
                });
                return merged;
            }

            function getHistoryFilterSelectionState() {
                const tournSelect = document.getElementById('filter-tournament-select');
                const oppSelect = document.getElementById('filter-opponent-select');
                const asRankInput = document.getElementById('filter-as-rank');
                const asRankModeEl = document.getElementById('filter-as-rank-mode');
                const vsRankInput = document.getElementById('filter-vs-rank');
                const vsRankModeEl = document.getElementById('filter-vs-rank-mode');

                return {
                    surfaces: getSelectedFilterValues('filter-surface'),
                    rounds: getSelectedFilterValues('filter-round'),
                    results: getSelectedFilterValues('filter-result'),
                    years: getSelectedFilterValues('filter-year'),
                    tournament: tournSelect ? tournSelect.value : '',
                    categories: getSelectedFilterValues('filter-category'),
                    opponent: oppSelect ? oppSelect.value : '',
                    opponentCountries: getSelectedFilterValues('filter-opponent-country'),
                    playerEntries: getSelectedFilterValues('filter-player-entry'),
                    seeds: getSelectedFilterValues('filter-seed'),
                    asRankVal: asRankInput && asRankInput.value ? parseInt(asRankInput.value, 10) : null,
                    asRankMode: asRankModeEl ? asRankModeEl.value : 'higher',
                    vsRankVal: vsRankInput && vsRankInput.value ? parseInt(vsRankInput.value, 10) : null,
                    vsRankMode: vsRankModeEl ? vsRankModeEl.value : 'higher'
                };
            }

            function rowMatchesHistoryFilters(row, filterState, selectedPlayer, excludedFilterKey = '') {
                if (isDoublesHistoryRow(row)) return false;

                const perspective = getHistoryPerspective(row, selectedPlayer);
                const isWinner = perspective.isWinner;
                const surface = row['SURFACE'] || '';
                const roundFilterLabel = getRoundFilterLabel(row);
                const resultLabel = getResultLabel(row, isWinner);
                const rowYear = getRowYear(row);
                const tournamentDisplay = _formatTournName(row['TOURNAMENT'] || '', row['CATEGORY'] || '', getRowMatchType(row));
                const opponentName = isWinner ? (row['_loserName'] || '') : (row['_winnerName'] || '');
                const opponentDisplay = opponentName ? getDisplayName(opponentName.toUpperCase()) : '';
                const opponentCountry = isWinner ? (row['_loserCountry'] || '') : (row['_winnerCountry'] || '');
                const playerEntry = isWinner ? (row['_winnerEntry'] || '') : (row['_loserEntry'] || '');
                const playerSeed = isWinner ? (row['_winnerSeed'] || '') : (row['_loserSeed'] || '');
                const hasSeed = playerSeed ? 'Yes' : 'No';

                if (excludedFilterKey !== 'surface' && filterState.surfaces.length > 0 && !filterState.surfaces.includes(surface)) return false;
                if (excludedFilterKey !== 'round' && filterState.rounds.length > 0 && !filterState.rounds.includes(roundFilterLabel)) return false;
                if (excludedFilterKey !== 'result' && filterState.results.length > 0 && !filterState.results.includes(resultLabel)) return false;
                if (excludedFilterKey !== 'year' && filterState.years.length > 0 && !filterState.years.includes('Career')) {
                    const wantLast52 = filterState.years.includes('Last 52');
                    const otherYears = filterState.years.filter(y => y !== 'Last 52');
                    let pass = false;
                    if (wantLast52) {
                        const today = new Date();
                        const dayOfWeek = today.getDay() === 0 ? 6 : today.getDay() - 1; // Mon=0
                        const weekStart = new Date(today);
                        weekStart.setDate(today.getDate() - dayOfWeek);
                        weekStart.setHours(0, 0, 0, 0);
                        const cutoff = new Date(weekStart);
                        cutoff.setDate(weekStart.getDate() - 51 * 7);
                        const rowDate = new Date(row['DATE'] || '');
                        if (!isNaN(rowDate) && rowDate >= cutoff) pass = true;
                    }
                    if (!pass && otherYears.length > 0 && otherYears.includes(rowYear)) pass = true;
                    if (!pass) return false;
                }
                if (excludedFilterKey !== 'tournament' && filterState.tournament && tournamentDisplay !== filterState.tournament) return false;
                if (excludedFilterKey !== 'category' && filterState.categories.length &&
                    !historyCategoryLabels(row).some(label => filterState.categories.includes(label))) return false;
                if (excludedFilterKey !== 'opponent' && filterState.opponent) {
                    if (opponentDisplay !== filterState.opponent) return false;
                }
                if (excludedFilterKey !== 'opponentCountry' && filterState.opponentCountries.length > 0 && !filterState.opponentCountries.includes(opponentCountry)) return false;
                if (excludedFilterKey !== 'playerEntry' && filterState.playerEntries.length > 0 && !filterState.playerEntries.includes(playerEntry)) return false;
                if (excludedFilterKey !== 'seed' && filterState.seeds.length > 0 && !filterState.seeds.includes(hasSeed)) return false;
                if (excludedFilterKey !== 'asRank' && filterState.asRankVal !== null) {
                    const pr = parseInt(isWinner ? (row['_winnerRank'] || '') : (row['_loserRank'] || ''), 10);
                    if (isNaN(pr)) return false;
                    if (filterState.asRankMode === 'higher' && pr > filterState.asRankVal) return false;
                    if (filterState.asRankMode === 'lower' && pr < filterState.asRankVal) return false;
                }
                if (excludedFilterKey !== 'vsRank' && filterState.vsRankVal !== null) {
                    const vr = parseInt(isWinner ? (row['_loserRank'] || '') : (row['_winnerRank'] || ''), 10);
                    if (isNaN(vr)) return false;
                    if (filterState.vsRankMode === 'higher' && vr > filterState.vsRankVal) return false;
                    if (filterState.vsRankMode === 'lower' && vr < filterState.vsRankVal) return false;
                }

                return true;
            }

            function collectHistoryFilterValues(sourceRows, filterState, selectedPlayer, excludedFilterKey, valueGetter) {
                const values = new Set();
                (Array.isArray(sourceRows) ? sourceRows : []).forEach(row => {
                    if (!rowMatchesHistoryFilters(row, filterState, selectedPlayer, excludedFilterKey)) return;
                    for (const value of normalizeHistoryFilterValues(valueGetter(row))) values.add(value);
                });
                return Array.from(values);
            }

            let profileHistoryPlayer = '';

            function populateFilters(playerMatches, selectedState = null) {
                const selectionState = selectedState || getHistoryFilterSelectionState();
                const selectedPlayer = profileHistoryPlayer;

                const surfaces = collectHistoryFilterValues(playerMatches, selectionState, selectedPlayer, 'surface', row => row['SURFACE'] || '');
                const rounds = collectHistoryFilterValues(playerMatches, selectionState, selectedPlayer, 'round', row => getRoundFilterLabel(row));
                const resultsSet = new Set(collectHistoryFilterValues(playerMatches, selectionState, selectedPlayer, 'result', row => getResultLabel(row, getHistoryPerspective(row, selectedPlayer).isWinner)));
                const years = collectHistoryFilterValues(playerMatches, selectionState, selectedPlayer, 'year', row => getRowYear(row));
                const tournaments = collectHistoryFilterValues(playerMatches, selectionState, selectedPlayer, 'tournament', row => _formatTournName(row['TOURNAMENT'] || '', row['CATEGORY'] || '', getRowMatchType(row)));
                const categories = collectHistoryFilterValues(playerMatches, selectionState, selectedPlayer, 'category', historyCategoryLabels);
                const opponents = collectHistoryFilterValues(playerMatches, selectionState, selectedPlayer, 'opponent', row => {
                    const perspective = getHistoryPerspective(row, selectedPlayer);
                    const opponentName = perspective.isWinner ? (row['_loserName'] || '') : (row['_winnerName'] || '');
                    return opponentName ? getDisplayName(opponentName.toUpperCase()) : '';
                });
                const opponentCountries = collectHistoryFilterValues(playerMatches, selectionState, selectedPlayer, 'opponentCountry', row => {
                    const perspective = getHistoryPerspective(row, selectedPlayer);
                    return perspective.isWinner ? (row['_loserCountry'] || '') : (row['_winnerCountry'] || '');
                });
                const playerEntries = collectHistoryFilterValues(playerMatches, selectionState, selectedPlayer, 'playerEntry', row => {
                    const perspective = getHistoryPerspective(row, selectedPlayer);
                    return perspective.isWinner ? (row['_winnerEntry'] || '') : (row['_loserEntry'] || '');
                });
                const seeds = collectHistoryFilterValues(playerMatches, selectionState, selectedPlayer, 'seed', row => {
                    const perspective = getHistoryPerspective(row, selectedPlayer);
                    const playerSeed = perspective.isWinner ? (row['_winnerSeed'] || '') : (row['_loserSeed'] || '');
                    return playerSeed ? 'Yes' : 'No';
                });

                // Show the standard controls until a player's results determine the available choices.
                if (!selectedPlayer) {
                    surfaces.push('Clay', 'Grass', 'Hard', 'Ind. Clay', 'Ind. Hard');
                    playerEntries.push('JR', 'LL', 'Q', 'WC');
                    seeds.push('Yes', 'No');
                    ['Wins', 'Losses', 'Wins by RET', 'Losses by RET'].forEach(result => resultsSet.add(result));
                }
                const orderedResults = [
                    'Wins',
                    'Losses',
                    'Wins by RET',
                    'Losses by RET',
                    'Wins by DEF',
                    'Losses by DEF'
                ].filter(r => resultsSet.has(r));
                const orderedYears = Array.from(new Set(years)).sort((a, b) => Number(b) - Number(a));
                orderedYears.unshift('Last 52');
                orderedYears.unshift('Career');

                populateFilterOptions('filter-surface', Array.from(new Set(surfaces)).sort((a, b) => a.localeCompare(b)), selectionState.surfaces);
                const roundOrderForFilter = {
                    'QR1': 1, 'QR2': 2, 'QR3': 3, 'QR4': 4,
                    'R128': 5, 'R64': 6, 'R32': 7, 'R16': 8,
                    'QF': 9, 'SF': 10, 'F': 11,
                    'Team - RR': 12, 'Team - R32': 13, 'Team - R16': 14,
                    'Team - QF': 15, 'Team - SF': 16, 'Team - F': 17,
                };
                const orderedRounds = Array.from(new Set(rounds)).sort((a, b) => {
                    const oa = roundOrderForFilter[a] ?? 99;
                    const ob = roundOrderForFilter[b] ?? 99;
                    return oa !== ob ? oa - ob : a.localeCompare(b);
                });
                populateFilterOptions('filter-round', orderedRounds, selectionState.rounds);
                populateFilterOptions('filter-result', orderedResults, selectionState.results);
                populateFilterOptions('filter-year', orderedYears, selectionState.years);
                populateTournamentSelect(Array.from(new Set(tournaments)).sort((a, b) => a.localeCompare(b)), selectionState.tournament);
                const categoryRank = label => {
                    const index = historyCategoryOrder.indexOf(label);
                    return index === -1 ? historyCategoryOrder.length : index;
                };
                categories.sort((a, b) => categoryRank(a) - categoryRank(b) || a.localeCompare(b));
                populateFilterOptions('filter-category', categories, selectionState.categories);
                populateOpponentSelect(Array.from(new Set(opponents)).sort((a, b) => a.localeCompare(b)), selectionState.opponent);
                populateFilterOptions('filter-opponent-country', Array.from(new Set(opponentCountries)).sort((a, b) => a.localeCompare(b)), selectionState.opponentCountries);
                populateFilterOptions('filter-player-entry', Array.from(new Set(playerEntries)).sort((a, b) => a.localeCompare(b)), selectionState.playerEntries);
                populateFilterOptions('filter-seed', Array.from(new Set(seeds)), selectionState.seeds);
            }

            function populateFilterOptions(filterId, values, selectedValues = []) {
                const container = document.getElementById(filterId);
                if (!container) return;
                const selectedList = normalizeHistoryFilterValues(selectedValues);
                const selectedSet = new Set(selectedList);
                const options = mergeUniqueHistoryFilterValues(values, selectedList);
                const search = container.parentElement.querySelector('.filter-search');
                const scrollTop = container.scrollTop;
                const focusedValue = container.contains(document.activeElement) ? document.activeElement.dataset.value : null;
                let html = '';
                for (const value of options) {
                    const selectedClass = selectedSet.has(value) ? ' selected' : '';
                    const pressed = selectedSet.has(value) ? 'true' : 'false';
                    const label = filterId === 'filter-result'
                        ? value.replace('Wins by ', 'W by ').replace('Losses by ', 'L by ')
                        : value;
                    html += `<button type="button" class="filter-option${selectedClass}" data-value="${escapeHtml(value)}" aria-pressed="${pressed}">${escapeHtml(label)}</button>`;
                }
                container.innerHTML = html || '<span class="filter-empty">No options</span>';
                if (focusedValue) {
                    const button = Array.from(container.children).find(child => child.dataset.value === focusedValue);
                    button?.focus({ preventScroll: true });
                }
                if (!search) return;
                const summary = container.closest('.history-filter-dropdown').querySelector('summary');
                summary.textContent = selectedList.length > 1
                    ? `${selectedList.length} selected`
                    : selectedList[0] || summary.dataset.placeholder;
                summary.title = selectedList.join(', ');
                summary.classList.toggle('has-selection', selectedList.length > 0);
                search.hidden = options.length <= 12;
                if (search.hidden) {
                    search.value = '';
                } else {
                    container.insertAdjacentHTML('beforeend', '<span class="filter-empty" hidden>No results found</span>');
                    filterHistoryOptions(search);
                }
                container.scrollTop = scrollTop;
            }

            function filterHistoryOptions(search) {
                const container = document.getElementById(search.getAttribute('aria-controls'));
                const query = normalizeSearchText(search.value).trim();
                let found = false;
                for (const option of container.querySelectorAll('.filter-option')) {
                    const value = option.dataset.value;
                    const label = window.WTARG_I18N?.translate(value) || value;
                    option.hidden = !normalizeSearchText(label).includes(query) && !normalizeSearchText(value).includes(query);
                    if (!option.hidden) found = true;
                }
                container.querySelector('.filter-empty').hidden = found;
                container.scrollTop = 0;
            }

            function resetHistoryOptionSearches() {
                for (const search of historyFilterPanel.querySelectorAll('.filter-search')) {
                    if (!search.value) continue;
                    search.value = '';
                    filterHistoryOptions(search);
                }
            }

            function populateTournamentSelect(tournaments, selectedTournament = '') {
                const select = document.getElementById('filter-tournament-select');
                if (!select) return;
                const selectedValue = selectedTournament || '';
                const optionValues = mergeUniqueHistoryFilterValues(tournaments, selectedValue).sort((a, b) => a.localeCompare(b));

                if ($(select).data('select2')) {
                    $(select).select2('destroy');
                }

                let html = '<option value="">All Tournaments</option>';
                optionValues.forEach(tournament => {
                    if (tournament) {
                        html += `<option value="${escapeHtml(tournament)}">${escapeHtml(tournament)}</option>`;
                    }
                });
                select.innerHTML = html;

                $(select).select2({
                    placeholder: 'All Tournaments',
                    allowClear: true,
                    width: '100%'
                });
                $(select).val(selectedValue).trigger('change.select2');

                $(select).off('change').on('change', function() {
                    const selectedText = this.options[this.selectedIndex] ? this.options[this.selectedIndex].text : 'All Tournaments';
                    const rendered = this.nextElementSibling
                        ? this.nextElementSibling.querySelector('.select2-selection__rendered')
                        : null;
                    if (rendered) {
                        rendered.textContent = selectedText;
                        rendered.title = selectedText;
                    }
                    // Clearing a Select2 value toggles its menu after the change handler returns.
                    // Let that finish before rebuilding the filter controls.
                    queueMicrotask(applyHistoryFilters);
                });
            }

            function populateOpponentSelect(opponents, selectedOpponent = '') {
                const select = document.getElementById('filter-opponent-select');
                if (!select) return;
                const selectedValue = selectedOpponent || '';
                const optionValues = mergeUniqueHistoryFilterValues(opponents, selectedValue).sort((a, b) => a.localeCompare(b));

                // Destroy existing Select2 if it exists
                if ($(select).data('select2')) {
                    $(select).select2('destroy');
                }

                // Clear and populate options
                let html = '<option value="">All Opponents</option>';
                optionValues.forEach(opponent => {
                    if (opponent) {
                        html += `<option value="${escapeHtml(opponent)}">${escapeHtml(opponent)}</option>`;
                    }
                });
                select.innerHTML = html;

                // Initialize Select2 with search
                $(select).select2({
                    placeholder: 'All Opponents',
                    allowClear: true,
                    width: '100%'
                });
                $(select).val(selectedValue).trigger('change.select2');

                // Auto-apply filters when selection changes
                $(select).off('change').on('change', function() {
                    const selectedText = this.options[this.selectedIndex] ? this.options[this.selectedIndex].text : 'All Opponents';
                    const rendered = this.nextElementSibling
                        ? this.nextElementSibling.querySelector('.select2-selection__rendered')
                        : null;
                    if (rendered) {
                        rendered.textContent = selectedText;
                        rendered.title = selectedText;
                    }
                    queueMicrotask(applyHistoryFilters);
                });
            }

            function toggleFilterOption(event, element) {
                // Mobile taps are additive; desktop keeps Ctrl/Cmd+Click multi-select.
                const additiveSelection = event.ctrlKey || event.metaKey || window.innerWidth <= 768;
                if (!additiveSelection) {
                    // Plain desktop click - deselect all others in this group first
                    const siblings = element.parentElement.querySelectorAll('.filter-option');
                    siblings.forEach(sib => {
                        if (sib !== element) {
                            sib.classList.remove('selected');
                            sib.setAttribute('aria-pressed', 'false');
                        }
                    });
                    const dropdown = element.closest('.history-filter-dropdown');
                    if (dropdown) {
                        dropdown.open = false;
                        dropdown.querySelector('summary').focus({ preventScroll: true });
                    }
                }

                // Toggle this option
                element.classList.toggle('selected');
                element.setAttribute('aria-pressed', element.classList.contains('selected') ? 'true' : 'false');

                // Auto-apply filters
                applyHistoryFilters();
            }

            const historyFilterPanel = document.getElementById('history-filter-panel');
            if (historyFilterPanel) {
                historyFilterPanel.addEventListener('toggle', event => {
                    const dropdown = event.target;
                    if (!dropdown.matches('.history-filter-dropdown')) return;
                    if (!dropdown.open) {
                        const search = dropdown.querySelector('.filter-search');
                        if (search.value) {
                            search.value = '';
                            filterHistoryOptions(search);
                        }
                        return;
                    }
                    const list = dropdown.querySelector('.filter-options');
                    const selected = list.querySelector('.filter-option.selected');
                    if (selected) list.scrollTop += selected.getBoundingClientRect().top - list.getBoundingClientRect().top;
                    if (historyFiltersMobile) {
                        const menu = dropdown.querySelector('.history-filter-menu');
                        const trigger = dropdown.querySelector('summary').getBoundingClientRect();
                        const top = historyFilterPanel.querySelector('.history-filter-sheet-header').getBoundingClientRect().bottom;
                        const bottom = historyFilterPanel.getBoundingClientRect().bottom;
                        const needed = menu.offsetHeight + 4;
                        const opensUp = bottom - trigger.bottom < needed && trigger.top - top >= needed;
                        dropdown.classList.toggle('opens-up', opensUp);
                        const overflow = menu.getBoundingClientRect().bottom - bottom;
                        if (overflow > 0) historyFilterPanel.scrollTop += overflow;
                    }
                }, true);
                document.addEventListener('click', event => {
                    const open = historyFilterPanel.querySelector('.history-filter-dropdown[open]');
                    if (open && !event.composedPath().includes(open.closest('.filter-group'))) open.open = false;
                });
                historyFilterPanel.addEventListener('keydown', event => {
                    if (event.key !== 'Escape') return;
                    const open = historyFilterPanel.querySelector('.history-filter-dropdown[open]');
                    if (open) {
                        event.preventDefault();
                        open.open = false;
                        open.querySelector('summary').focus();
                    }
                });
                historyFilterPanel.addEventListener('input', event => {
                    if (event.target.matches('.filter-search')) filterHistoryOptions(event.target);
                });
                historyFilterPanel.addEventListener('click', function(event) {
                    const element = event.target.closest ? event.target.closest('.filter-option') : null;
                    if (!element || !historyFilterPanel.contains(element)) return;
                    toggleFilterOption(event, element);
                });
            }

            function getSelectedFilterValues(filterId) {
                const container = document.getElementById(filterId);
                const selectedOptions = container.querySelectorAll('.filter-option.selected');
                return Array.from(selectedOptions).map(option => option.getAttribute('data-value'));
            }

            function updateHistoryCounter(matches, selectedPlayer) {
                const counter = document.getElementById('history-wl-counter');
                if (!counter) return;

                const nonWO = (matches || []).filter(row =>
                    !isDoublesHistoryRow(row) &&
                    !['Walkover', 'Bye'].includes(row['_resultStatusDesc'] || '')
                );
                const total = nonWO.length;
                if (!selectedPlayer || total === 0) {
                    counter.textContent = `Matches: ${total}`;
                    return;
                }
                if (selectedPlayer === '__ALL__') {
                    let wins = 0, argVsArg = 0;
                    nonWO.forEach(row => {
                        const wc = (row['_winnerCountry'] || '').toUpperCase();
                        const lc = (row['_loserCountry'] || '').toUpperCase();
                        if (wc === 'ARG' && lc === 'ARG') { argVsArg++; }
                        else if (wc === 'ARG') { wins++; }
                    });
                    const losses = total - wins - argVsArg;
                    const flag = countryFlag('ARG', false);
                    counter.innerHTML = `Matches: ${total} (${wins}-${losses}) · ${argVsArg} ${flag} vs ${flag}`;
                    return;
                }

                let wins = 0;
                nonWO.forEach(row => {
                    if (getHistoryPerspective(row, selectedPlayer).isWinner) wins += 1;
                });
                const losses = total - wins;
                counter.textContent = `Matches: ${total} (${wins}-${losses})`;
            }

            function applyHistoryFilters() {
                const selectedPlayer = profileHistoryPlayer;
                const filterState = getHistoryFilterSelectionState();
                updateHistoryMobileFilterButton(filterState);

                // Filter the data (if nothing selected in a category, show all)
                const filtered = currentPlayerData.filter(row => rowMatchesHistoryFilters(row, filterState, selectedPlayer));

                populateFilters(currentPlayerData, filterState);
                renderFilteredMatches(filtered, selectedPlayer);
                if (selectedPlayer) syncUrlStateForTab('player');
            }

            function clearHistoryFilters() {
                resetHistoryOptionSearches();
                // Remove selected class from all filter options
                document.querySelectorAll('.filter-option.selected').forEach(option => {
                    option.classList.remove('selected');
                    option.setAttribute('aria-pressed', 'false');
                });
                $('#filter-tournament-select, #filter-opponent-select').val('').trigger('change.select2');
                // Reset rank filters
                const asRankInput = document.getElementById('filter-as-rank');
                const vsRankInput = document.getElementById('filter-vs-rank');
                const asRankMode = document.getElementById('filter-as-rank-mode');
                const vsRankMode = document.getElementById('filter-vs-rank-mode');
                if (asRankInput) asRankInput.value = '';
                if (vsRankInput) vsRankInput.value = '';
                if (asRankMode) asRankMode.value = 'higher';
                if (vsRankMode) vsRankMode.value = 'higher';
                // Auto-apply filters (which will show all matches since nothing is selected)
                applyHistoryFilters();
            }

            const HISTORY_PAGE_SIZE = 1000;
            let _historyPagedMatches = [];
            let _historyPagedPlayer = '';
            let _historyCurrentPage = 1;

            function renderFilteredMatches(matches, selectedPlayer) {
                const tbody = document.getElementById('history-body');
                matches = (matches || []).filter(row => !isDoublesHistoryRow(row));
                updateHistoryCounter(matches, selectedPlayer);

                if (matches.length === 0) {
                    _historyPagedMatches = [];
                    if (selectedPlayer) {
                        tbody.innerHTML = '<tr><td class="cell-state-error">No matches found with the selected filters.</td></tr>';
                    } else {
                        tbody.replaceChildren();
                    }
                    _updateHistoryPagination(0, 1);
                    return;
                }

                // Round priority (lower = higher in table)
                const roundOrder = {
                    'Final': 1, 'Semi-finals': 2, 'Quarter-finals': 3,
                    '4th Round': 4, '3rd Round': 5, '2nd Round': 6, '1st Round': 7,
                    'QR4': 8, 'QR3': 9, 'QR2': 10, 'QR1': 11,
                    'Semi Finals': 12, 'Quarter Finals': 13,
                    'Last 16': 14, 'Last 32': 15, 'Round Robin': 16
                };
                function getRoundOrder(round) {
                    return roundOrder[round] || 99;
                }

                // Sort by date descending, then by round order ascending
                matches.sort((a, b) => {
                    const dateA = formatDate(a['DATE'] || '1900-01-01');
                    const dateB = formatDate(b['DATE'] || '1900-01-01');
                    if (dateA !== dateB) return dateB.localeCompare(dateA);
                    return getRoundOrder(a['ROUND'] || '') - getRoundOrder(b['ROUND'] || '');
                });

                _historyPagedMatches = matches;
                _historyPagedPlayer = selectedPlayer;
                _renderHistoryPage(1);
            }

            // Older saved history lacks the host country. Use the same edition in the site's tournament data.
            const historyHosts = new Map();
            for (const event of window.WTARG_DATA.planner?.events || []) {
                if (event.country) historyHosts.set(`${event.source}:${event.tournamentId}:${event.season}`, event.country);
            }
            for (const event of window.WTARG_DATA.tstrength || []) {
                if (event.country) historyHosts.set(`WTA:${event.id}:${event.year}`, event.country);
            }

            function historyTournamentName(row, type) {
                const name = row.TOURNAMENT || '';
                const category = row.CATEGORY || '';
                if (/^(?:United Cup|WTA Finals)$/i.test(name)) return name;
                const displayName = _formatTournName(name, category, type);
                if (type !== 'ITF' || /^W\d+(?:\+H)?\s/i.test(displayName)) return displayName;
                const city = displayName.replace(/^\$[\d,]+(?:\+H)?\s*/i, '');
                return [category, city].filter(Boolean).join(' ');
            }

            function courtSurfaceInfo(value, inOrOutdoor = '') {
                const surface = (value || '').trim();
                const surfaceClass = /\b(hard|clay|grass|carpet)\b/i.exec(surface)?.[0].toLowerCase() || '';
                const indoor = inOrOutdoor === 'I' || /^(?:I|Ind)\.|\bindoor\b/i.test(surface);
                const setting = surface || inOrOutdoor ? (indoor ? 'Indoor' : 'Outdoor') : '';
                return {surface, surfaceClass, setting, inOrOutdoor};
            }

            function courtSurfaceLabel({surface, surfaceClass, setting, inOrOutdoor}, compact = false) {
                const label = compact
                    ? `<span class="desktop-only">${setting}</span>` +
                      `<span class="mobile-only" data-i18n-key="Short ${setting}">${setting.slice(0, 3).toUpperCase()}</span>`
                    : setting;
                const title = compact && inOrOutdoor === 'I' && surfaceClass
                    ? 'Ind. ' + surfaceClass[0].toUpperCase() + surfaceClass.slice(1) : surface;
                return `<span class="history-surface" data-surface="${surfaceClass}" title="${escapeHtml(title)}">${label}</span>`;
            }

            function historyTournamentHeader(row, type, country) {
                const name = historyTournamentName(row, type);
                return `<tr class="history-tournament"><td>
                    <div class="history-tournament-header">
                        ${courtSurfaceLabel(courtSurfaceInfo(row.SURFACE))}
                        <strong class="history-tournament-name" translate="no">${countryFlag(country, false)}${escapeHtml(name)}</strong>
                    </div>
                </td></tr>`;
            }

            function historyMatch(row, date, selectedPlayer) {
                const { isWinner, isAllArgentine } = getHistoryPerspective(row, selectedPlayer);
                const roundClass = isAllArgentine ? 'argentina' : isWinner ? 'won' : 'lost';
                const player = buildHistoryPlayerCell(row, isWinner ? '_winner' : '_loser');
                const opponent = buildHistoryPlayerCell(row, isWinner ? '_loser' : '_winner');
                const round = displayRound(row.ROUND, row.TOURNAMENT_ID, row.DATE, row.TOURNAMENT,
                    row.CATEGORY, row.MATCH_TYPE, row.DRAW);
                const score = row._resultStatusDesc === 'Bye' ? '' : (row.SCORE || '').trim();
                const day = row._tournamentWeek || date;
                const week = row._tournamentWeek ? '<small>Week of</small>' : '';
                const dateLabel = escapeHtml(day).replace(/^(\d{4})-(\d{2})-(\d{2})$/, '$3/$2<small>$1</small>');
                const { sets, walkover } = parseScore(score.toUpperCase().replace(/\b(RET|DEF)\.$/, '$1'));
                const status = score.match(/\b(ret|def)\.?$/i)?.[1].toLowerCase();
                const setScores = (side, other) => {
                    const winner = side === 'w';
                    const cells = sets.map((set, index) => {
                        const games = set[side];
                        const opponentGames = set[other];
                        // A retirement or default can leave the last set unfinished.
                        const interrupted = status && index === sets.length - 1;
                        const wonSet = games > opponentGames && (!interrupted ||
                            (games >= 6 && (games - opponentGames >= 2 || games === 7)));
                        const tiebreak = set.tb && games < opponentGames ? `<sup>${set.tb}</sup>` : '';
                        return `<span class="${wonSet ? 'set-won' : ''}">${games}${tiebreak}</span>`;
                    });
                    const content = sets.length ? cells.join('') : (winner && !status ? escapeHtml(score) : '');
                    return `<span class="history-sets" role="group" aria-label="${winner ? 'Win' : 'Loss'}">${content}</span>`;
                };
                const winnerScores = walkover ? '<span class="history-sets history-walkover">W/O</span>' : setScores('w', 'l');
                const loserScores = walkover ? '' : setScores('l', 'w');
                return `<tr class="history-match"><td>
                    <div class="history-match-details">
                        <div class="history-match-meta">
                            <time datetime="${escapeHtml(day)}">${week}${dateLabel}</time>
                            <span class="history-round ${roundClass}">${escapeHtml(round)}${status ? `<small class="history-status">(${status}.)</small>` : ''}</span>
                        </div>
                        ${player}
                        ${isWinner ? winnerScores : loserScores}
                        ${opponent}
                        ${isWinner ? loserScores : winnerScores}
                    </div>
                </td></tr>`;
            }

            function _renderHistoryPage(page) {
                const total = _historyPagedMatches.length;
                const totalPages = Math.ceil(total / HISTORY_PAGE_SIZE);
                _historyCurrentPage = Math.max(1, Math.min(page, totalPages));
                const start = (_historyCurrentPage - 1) * HISTORY_PAGE_SIZE;
                const pageMatches = _historyPagedMatches.slice(start, start + HISTORY_PAGE_SIZE);
                const selectedPlayer = _historyPagedPlayer;

                const groups = new Map();
                for (const row of pageMatches) {
                    const date = formatDate(row.DATE || '');
                    const type = getRowMatchType(row);
                    // Fed/BJK Cup IDs identify individual ties within the same event.
                    const event = type === 'Fed/BJK Cup'
                        ? row.TOURNAMENT || row.TOURNAMENT_ID
                        : row.TOURNAMENT_ID || row.TOURNAMENT;
                    const key = `${type}:${event}:${date.slice(0, 4)}`;
                    if (!groups.has(key)) {
                        const country = row.TOURNAMENT_COUNTRY || historyHosts.get(key);
                        groups.set(key, [historyTournamentHeader(row, type, country)]);
                    }
                    groups.get(key).push(historyMatch(row, date, selectedPlayer));
                }
                document.getElementById('history-body').innerHTML = Array.from(groups.values(), group => group.join('')).join('');
                _updateHistoryPagination(total, _historyCurrentPage);
            }

            function _updateHistoryPagination(total, currentPage) {
                renderPagination(document.getElementById('history-pagination'), total, currentPage, HISTORY_PAGE_SIZE,
                    _renderHistoryPage);
            }

            function renderPagination(container, total, currentPage, pageSize, renderPage) {
                if (!container) return;
                const totalPages = Math.ceil(total / pageSize);
                container.hidden = totalPages <= 1;
                if (container.hidden) {
                    container.style.display = 'none';
                    return;
                }
                const start = (currentPage - 1) * pageSize + 1;
                const end = Math.min(currentPage * pageSize, total);
                const prevDisabled = currentPage === 1 ? 'disabled' : '';
                const nextDisabled = currentPage === totalPages ? 'disabled' : '';
                container.style.display = 'flex';
                container.innerHTML =
                    `<button class="history-page-btn" ${prevDisabled}>&#9664; Prev</button>` +
                    `<span>${start}-${end} of ${total}</span>` +
                    `<button class="history-page-btn" ${nextDisabled}>Next &#9654;</button>`;
                const [prev, next] = container.querySelectorAll('.history-page-btn');
                prev.addEventListener('click', () => renderPage(currentPage - 1));
                next.addEventListener('click', () => renderPage(currentPage + 1));
            }

            setInterval(async () => {
                const tab = _currentTabName;
                if (document.visibilityState === 'hidden') return;
                if (tab === 'fedbcup') { void refreshFedBjk(); return; }
                if (tab === 'player' && !document.getElementById('profile-firsts').hidden) {
                    void window.refreshMilestones?.();
                    return;
                }
                if (!(tab === 'player' && profileHistoryPlayer) && tab !== 'planner') return;
                const previous = recentHistoryRows;
                await checkRecentHistory();
                if (_rtgsArchive && previous !== recentHistoryRows) _rtgsUpdateUnitedCup(recentHistoryRows);
                if (tab === 'planner' && _currentTabName === tab) { void window.refreshPlannerInputs?.(); return; }
                if (previous === recentHistoryRows || _currentTabName !== tab) return;
                if (profileHistoryPlayer !== '__ALL__') {
                    await refreshProfileCupResults(previous, recentHistoryRows);
                    return;
                }
                const rows = await loadMatchHistory();
                if (_currentTabName !== 'player' || profileHistoryPlayer !== '__ALL__') return;
                currentPlayerData = rows.filter(row => !isDoublesHistoryRow(row));
                const page = _historyCurrentPage;
                applyHistoryFilters();
                if (page > 1) _renderHistoryPage(page);
            }, 60000);
