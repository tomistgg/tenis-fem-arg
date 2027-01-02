            // ===== DRAWS =====
            let currentDrawTKey = '';
            let currentDrawType = 'MDS';
            let previousBracketType = 'MDS';
            const liveDraws = new Map();
            let liveItfEvents = new Map();
            let liveWtaEvents = new Map();
            let liveItfCatalogueCheck = null;

            let archiveMode = false;
            let archiveIndex;
            let archiveSelection;
            let archiveRequest = 0;
            let archivedMonth;
            let liveDrawType;

            async function readArchiveFile(name, hash) {
                const url = new URL('data/draw-archive/' + name + '.json.gz', document.baseURI);
                if (hash) url.searchParams.set('v', hash);
                const response = await fetch(url, {cache: hash ? 'default' : 'no-cache'});
                if (!response.ok) throw new Error('Archive file unavailable');
                const bytes = await response.arrayBuffer();
                if (hash && crypto.subtle) {
                    const digest = new Uint8Array(await crypto.subtle.digest('SHA-256', bytes));
                    if (Array.from(digest, b => b.toString(16).padStart(2, '0')).join('') !== hash) {
                        throw new Error('Archive checksum mismatch');
                    }
                }
                const stream = new Blob([bytes]).stream().pipeThrough(new DecompressionStream('gzip'));
                const [version, ...payload] = await new Response(stream).json();
                if (version !== 1) throw new Error('Unsupported draw archive');
                return payload;
            }

            function decodeArchiveDraw([slots, rounds, extra = [], origin], people, source) {
                const players = [], byes = [], matches = [], automatic = new Map();
                let positions = slots.map((slot, index) => {
                    const pos = index + 1;
                    if (slot === null) {
                        byes.push(pos);
                        return null;
                    }
                    const [ref, seed = '', entry = ''] = Array.isArray(slot) ? slot : [slot];
                    const [id, name, country] = people[ref];
                    const player = {pos, name, country, seed, entry: entry.toUpperCase()};
                    // Printed draw sheets can identify a player by name alone.
                    if (typeof id === 'number') player[source + '_id'] = String(id);
                    else player.archiveId = id;
                    players.push(player);
                    return pos;
                });
                rounds.forEach((row, round) => {
                    positions = row.map((result, match_num) => {
                        const pair = positions.slice(match_num * 2, match_num * 2 + 2);
                        if (!result || !result.length) {
                            const pos = result ? null : pair[0] || pair[1];
                            automatic.set(`${round + 1}:${match_num}`, pos);
                            return pos;
                        }
                        const [side, score] = result;
                        const winner_pos = pair[side];
                        matches.push({round: round + 1, match_num, score, winner_pos});
                        return winner_pos;
                    });
                });
                const labels = rounds.map((row, i) => {
                    if (currentDrawType === 'QS') return 'R' + (i + 1);
                    return {1: 'Final', 2: 'Semifinals', 4: 'Quarterfinals'}[row.length] || 'Round of ' + row.length * 2;
                });
                return {players, byes, matches, draw_size: slots.length, num_rounds: rounds.length,
                    round_labels: labels, extra, automatic, reconstructed: origin === 'reconstructed'};
            }

            function showExtraMatches(draw, container) {
                const players = new Map(draw.players.map(p => [p.pos, p]));
                const groups = new Map();
                const rounds = new Map();
                for (const [label, a, b, score, live] of draw.extra) {
                    const sections = label.startsWith('Group ') ? groups : rounds;
                    if (!sections.has(label)) sections.set(label, []);
                    const first = players.get(a);
                    sections.get(label).push(renderMatch(first, players.get(b), false, false, false, false,
                        score ? parseScore(score, !archiveMode) : null, score && !live ? first : null));
                }
                if (!archiveMode) {
                    for (const [label, count] of [['Quarterfinals', 4], ['Semifinals', 2], ['Final', 1]]) {
                        const matches = rounds.get(label) || [];
                        while (matches.length < count) {
                            matches.push('<div class="draw-match"><div class="draw-player draw-pending" data-ui-label>' +
                                'To be confirmed</div></div>');
                        }
                        rounds.set(label, matches);
                    }
                }
                const groupGrid = document.createElement('div');
                groupGrid.className = 'draw-groups';
                if (groups.size) container.append(groupGrid);
                const sortedGroups = [...groups].sort(([a], [b]) => a.localeCompare(b));
                for (const [label, matches] of [...sortedGroups, ...rounds]) {
                    const section = document.createElement('section');
                    section.className = 'archive-matches';
                    const title = groups.size && label === 'Final' ? 'Finals' : label;
                    const heading = window.WTARG_I18N?.translate(title) || title;
                    section.innerHTML = '<div class="draw-round-header">' + escapeHtml(heading) + '</div>' + matches.join('');
                    (groups.has(label) ? groupGrid : container).append(section);
                }
            }

            const archiveFilters = ['year', 'level', 'surface', 'region', 'sort'];
            const archiveLevelOrder = [
                'Grand Slam', 'WTA Finals', 'Olympic Games',
                'WTA 1000', 'Premier Mandatory', 'Premier 5', 'WTA 500', 'Premier', 'WTA Elite Trophy',
                'WTA 250', 'International', 'WTA 125', '125K',
                'W100', 'W75', 'W60', 'W50', 'W35', 'W25', 'W15',
            ];
            const archiveControl = name => document.getElementById('draw-archive-' + name);
            const archiveLevelColors = {
                'Grand Slam': '#eab30888', 'WTA Finals': '#db277788', 'Olympic Games': '#0d948888',
                'WTA Elite Trophy': '#db277755', 'WTA 1000': '#d946ef55', 'Premier Mandatory': '#d946ef55',
                'Premier 5': '#d946ef55', 'WTA 500': '#aa00ff88', 'Premier': '#aa00ff88',
                'WTA 250': '#0055ff88', 'International': '#0055ff88', 'WTA 125': '#ffaa0088', '125K': '#ffaa0088',
                W100: '#f9731688', W75: '#f59e0b88', W50: '#84cc1688', W35: '#22c55e88', W15: '#06b6d488',
            };
            const archiveRegionColors = {
                Europe: '#0055ff88', 'North America': '#ff111188', 'South America': '#00bb3388',
                Asia: '#ffaa0088', Oceania: '#aa00ff88', 'Middle East': '#ff660088', Africa: '#ff330088',
            };
            const archivePageSize = 40;
            let archivePage = 1;
            let archiveGmMin, archiveGmMax;

            function archiveState() {
                const state = {archive: archiveSelection?.key || 'list'};
                if (archiveSelection) {
                    state.type = currentDrawType;
                    if (currentDrawFilterRound) state.round = String(currentDrawFilterRound + 1);
                }
                for (const filter of archiveFilters) {
                    const value = archiveControl(filter).value;
                    if (value) state[filter] = value;
                }
                const query = archiveControl('search').value.trim();
                if (query) state.q = query;
                if (archivePage > 1) state.page = String(archivePage);
                return state;
            }

            function setArchiveMode(open, list = false) {
                archiveMode = open;
                document.getElementById('draw-current-toggle').setAttribute('aria-pressed', String(!open));
                archiveControl('toggle').setAttribute('aria-pressed', String(open));
                archiveControl('list').hidden = !list;
                archiveControl('back').hidden = !open || list;
                archiveControl('event').hidden = !open || list;
                document.querySelector('.draws-toolbar').hidden = list;
                document.getElementById('draws-tournament-picker').hidden = open;
                document.getElementById('draw-order-of-play').hidden = open;
                document.getElementById('draw-order-of-play-view').hidden = true;
                document.getElementById('draw-bracket-wrapper').hidden = list;
                document.getElementById('draw-round-hint').hidden = false;
                archiveControl('note').hidden = true;
            }

            function closeDrawArchive() {
                ++archiveRequest;
                archiveSelection = null;
                setArchiveMode(false);
                currentDrawType = liveDrawType;
                onDrawTournamentChange(document.getElementById('draws-tournament-select').value);
                void refreshLiveItfCatalogue();
            }

            function archiveEdition([key, start, end, name, country, surface, types], index, month, hash) {
                // Tournament season and start date can differ for events spanning New Year.
                const slamYear = key.match(/^w-sl-[a-z]{3}-01a-(\d{4})/)?.[1];
                const itfYear = key === 'w-itf-ken-2025-003' ? '2026' :
                    key.match(/^w-(?:itf|witf)-[a-z]{3}-(\d{4})-/)?.[1];
                const year = slamYear || itfYear || key.match(/^(?:wta|itf)-(\d{4})-/)?.[1] || start.slice(0, 4);
                const continent = window.WTARG_DATA.calendarPresentation?.continents?.[country] ||
                    (country === 'BDI' ? 'africa' : '');
                const region = {south_america: 'South America', north_central_america: 'North America',
                    europe: 'Europe', africa: 'Africa', asia: 'Asia', oceania: 'Oceania'}[continent] || '';
                const level = name === 'United Cup' ? 'WTA 500' : key.startsWith('w-sl-') ? 'Grand Slam' :
                    name.match(/^(WTA \d+|W\d+|WTA Finals|WTA Elite Trophy|International|Premier(?: Mandatory| 5)?|125K|Olympic Games)/)?.[0] || '';
                const location = name.startsWith(level) ? name.slice(level.length).replace(/^\s*[·–]\s*/, '').trim() : name;
                const isFinals = level === 'WTA Finals';
                const displayName = isFinals && location ? 'WTA Finals (' + location + ')' : name;
                const shortName = isFinals ? displayName : location.replace(/^\+H\s*|\s*\+H$/g, '') || name;
                const category = level + (location.includes('+H') ? '+H' : '');
                return {month, hash, index, key, date: start, name: displayName, shortName, category, country, types,
                    year, level, surface, region, scores: {},
                    search: normalizeSearchText([displayName, start, year, country, level, region, surface].join(' '))};
            }

            function applyArchiveScores(rows) {
                const editions = new Map(archiveIndex.map(item => [item.key, item]));
                let changed = false;
                for (const row of rows) {
                    const source = row.key.split('#')[0];
                    const wta = source.match(/\/tournaments\/(\d+)\/[^/]+\/(\d{4})\//);
                    const item = editions.get(wta ? 'wta-' + wta[2] + '-' + wta[1] : source);
                    const type = row.draw === 'Q' ? 'QS' : 'MDS';
                    if (!item || item.date !== row.startDate || !item.types.includes(type)) continue;
                    if (item.scores[type]?.status === 'complete') continue;
                    if (Number.isFinite(row.gm) && row.gm > 0 && row.gm <= 40 && item.scores[type] !== row) {
                        item.scores[type] = row;
                        changed = true;
                    }
                }
                if (changed) {
                    const scores = archiveIndex.flatMap(item => Object.values(item.scores).map(row => row.gm));
                    archiveGmMin = Math.min(...scores);
                    archiveGmMax = Math.max(...scores);
                }
                return changed;
            }

            function archiveStrength(item, missing = Infinity) {
                return item.scores.MDS?.gm ?? item.scores.QS?.gm ?? missing;
            }

            function archiveLabel(item) {
                return '<span class="draw-archive-option" translate="no"><time>' + escapeHtml(item.date) +
                    '</time>' + countryFlag(item.country, false) + '<span>' + escapeHtml(item.name) + '</span></span>';
            }

            function archiveDrawLink(item, type, label) {
                if (!item.types.includes(type)) return '';
                const href = 'tournaments/?archive=' + encodeURIComponent(item.key) + '&type=' + type;
                return '<a href="' + href + '" data-key="' + escapeHtml(item.key) + '" data-type="' + type +
                    '" aria-label="' + (type === 'MDS' ? 'Main Draw' : 'Qualifying') + ': ' +
                    escapeHtml(item.name) + '">' + label + '</a>';
            }

            function archiveAction(item, type, label) {
                const row = item.scores[type];
                let badge = '';
                if (row) {
                    const color = entryMenuGmBadgeColor(row.gm, archiveGmMin, archiveGmMax);
                    const partial = row.status !== 'complete';
                    const title = partial ? 'WTN calculated from a partial field' : 'WTN GM ' + row.gm.toFixed(2);
                    badge = '<span class="entry-gm-value" style="--archive-gm-color:' + color + '" title="' + title + '">' +
                        row.gm.toFixed(1) + '</span>';
                }
                const short = type === 'MDS' ? 'MD' : 'Q';
                return archiveDrawLink(item, type, '<span class="desktop-only">' + label + '</span>' +
                    '<span class="mobile-only" translate="no">' + short + '</span>' + badge);
            }

            function archiveTag(label, color) {
                return '<span class="archive-tag" style="--archive-tag-color:' + color + '">' + escapeHtml(label) + '</span>';
            }

            function archiveRow(item) {
                const year = item.date.slice(0, 4);
                const date = new Date(item.date).toLocaleDateString(
                    document.documentElement.lang === 'es' ? 'es-AR' : 'en-US', {month: 'short', day: 'numeric', timeZone: 'UTC'});
                const surface = escapeHtml(item.surface);
                const dot = '<span class="archive-court" data-surface="' + surface + '" title="' + surface + '"></span>';
                const category = archiveTag(item.category, archiveLevelColors[item.level]);
                const region = archiveTag(item.region, archiveRegionColors[item.region]);
                const title = '<span class="archive-name" translate="no">' + countryFlag(item.country, false) +
                    '<span class="archive-short-name">' + escapeHtml(item.shortName) + '</span>' + dot + '</span>';
                const type = item.types.includes('MDS') ? 'MDS' : 'QS';
                const actions = archiveAction(item, 'MDS', 'Main Draw') + archiveAction(item, 'QS', 'Qualifying');
                return '<tr><td class="archive-date"><span>' + date + '</span> <small>' + year + '</small></td>' +
                    '<td class="archive-category">' + category + '</td>' +
                    '<td class="archive-tournament">' + archiveDrawLink(item, type, title) + '</td>' +
                    '<td class="archive-region">' + region + '</td>' +
                    '<td class="archive-actions"><div class="archive-buttons">' + actions + '</div></td></tr>';
            }

            function renderArchiveTable() {
                const terms = normalizeSearchText(archiveControl('search').value).trim().split(/\s+/);
                const filters = archiveFilters.slice(0, -1).map(key => [key, archiveControl(key).value]);
                const filtered = archiveIndex.filter(item =>
                    filters.every(([key, value]) => !value || item[key] === value) &&
                    terms.every(term => item.search.includes(term)));
                const sort = archiveControl('sort').value;
                if (sort === 'strength') filtered.sort((a, b) => archiveStrength(a) - archiveStrength(b));
                if (sort === 'weakest') filtered.sort((a, b) => archiveStrength(b, -Infinity) - archiveStrength(a, -Infinity));
                if (sort === 'oldest') filtered.reverse();
                const limit = archivePage * archivePageSize;
                archiveControl('body').innerHTML = filtered.slice(0, limit).map(archiveRow).join('') ||
                    '<tr><td colspan="5">No tournaments for these filters.</td></tr>';
                archiveControl('more').hidden = filtered.length <= limit;
            }

            function refreshArchiveScores() {
                const year = archiveControl('year').value || archiveIndex[0]?.year;
                if (!/^20\d{2}$/.test(year) || !window.readSharedWtaSnapshot) return;
                const request = archiveRequest;
                window.readSharedWtaSnapshot('wtn-scores/' + year).then(snapshot => {
                    if (!Array.isArray(snapshot?.rows)) return;
                    const rows = snapshot.rows.filter(row => row?.year === year && typeof row.key === 'string' &&
                        typeof row.name === 'string' && typeof row.level === 'string' &&
                        /^\d{4}-\d{2}-\d{2}$/.test(row.startDate) && ['MD', 'Q'].includes(row.draw));
                    if (applyArchiveScores(rows) && request === archiveRequest && archiveMode && !archiveSelection) {
                        renderArchiveTable();
                    }
                });
            }

            async function showArchivedDraw(params = new URLSearchParams()) {
                const request = ++archiveRequest;
                const bracket = document.getElementById('draw-bracket');
                if (!archiveMode) liveDrawType = currentDrawType;
                archiveSelection = null;
                setArchiveMode(true, true);
                currentDrawFilterRound = 0;
                document.getElementById('draw-filter-reset').classList.remove('visible');
                bracket.classList.remove('draw-wtn');
                bracket.replaceChildren();
                updateDrawTypeButtons([]);
                try {
                    if (!archiveIndex) {
                        const [months] = await readArchiveFile('index');
                        if (request !== archiveRequest) return;
                        archiveIndex = Object.entries(months).reverse().flatMap(([month, [hash, rows]]) =>
                            rows.map((row, index) => archiveEdition(row, index, month, hash)).reverse());
                        applyArchiveScores(window.WTARG_DATA.wtnTournamentGm || []);
                        for (const filter of archiveFilters.slice(0, -1)) {
                            const available = new Set(archiveIndex.map(item => item[filter]).filter(Boolean));
                            let values = [...available].sort();
                            if (filter === 'year') values.reverse();
                            if (filter === 'level') {
                                const ordered = new Set([...archiveLevelOrder, ...values]);
                                values = [...ordered].filter(level => available.has(level));
                            }
                            for (const value of values) archiveControl(filter).add(new Option(value, value));
                        }
                    }
                    // Keep older United Cup links scoped to this tournament under its new category.
                    const unitedCup = slugStateValue(params.get('level')) === 'united-cup';
                    for (const key of archiveFilters) {
                        const control = archiveControl(key);
                        const value = unitedCup && key === 'level' ? 'WTA 500' : params.get(key);
                        control.value = findSelectValueBySlug(control, value);
                    }
                    archiveControl('search').value = params.get('q') || (unitedCup ? 'United Cup' : '');
                    archivePage = Math.max(1, Math.min(Math.ceil(archiveIndex.length / archivePageSize),
                        Number.parseInt(params.get('page'), 10) || 1));
                    const key = params.get('archive');
                    archiveSelection = archiveIndex.find(item => item.key === key);
                    if (key === 'latest') archiveSelection = archiveIndex.find(item => item.types.includes('MDS'));
                    if (!archiveSelection) {
                        renderArchiveTable();
                        const saved = history.state?.archiveTable;
                        const links = archiveControl('body').querySelectorAll('a[data-key]');
                        const previous = [...links].find(link => link.dataset.key === saved?.key &&
                            link.dataset.type === saved.type && link.parentElement.className === saved.source &&
                            link.getClientRects().length);
                        previous?.focus({preventScroll: true});
                        archiveControl('results').scrollTop = saved?.top || 0;
                        refreshArchiveScores();
                        syncUrlStateForTab('tournaments');
                        return;
                    }
                    setArchiveMode(true);
                    const {month, hash, types, index} = archiveSelection;
                    archiveControl('event').innerHTML = archiveLabel(archiveSelection);
                    const singles = types.filter(type => type === 'MDS' || type === 'QS');
                    currentDrawType = singles.includes(params.get('type')) ? params.get('type') : singles[0];
                    updateDrawTypeButtons(singles);
                    if (archivedMonth?.hash !== hash) {
                        const [people, blocks] = await readArchiveFile(month, hash);
                        if (request !== archiveRequest) return;
                        archivedMonth = {hash, people, blocks};
                    }
                    const block = archivedMonth.blocks[index][types.indexOf(currentDrawType)];
                    const provider = archiveSelection.key.startsWith('wta-') ? 'wta' : 'itf';
                    const draw = decodeArchiveDraw(block, archivedMonth.people, provider);
                    document.getElementById('draw-round-hint').hidden = !draw.num_rounds;
                    const issues = draw.num_rounds ? renderBracket(draw, bracket) : [];
                    if (issues.length) throw new Error('Invalid archived bracket');
                    if (draw.extra.length) showExtraMatches(draw, bracket);
                    if (draw.reconstructed) {
                        const note = archiveControl('note');
                        note.textContent = draw.num_rounds ? 'Reconstructed from match results' :
                            'Results by round · Original bracket unavailable';
                        note.hidden = false;
                    }
                    const round = Number(params.get('round'));
                    if (Number.isInteger(round) && round > 1 && round <= draw.num_rounds) filterDrawFromRound(round - 1);
                    syncUrlStateForTab('tournaments');
                } catch (error) {
                    if (request !== archiveRequest) return;
                    const target = archiveSelection ? bracket : archiveControl('body');
                    target.innerHTML = archiveSelection ? '<div class="draw-no-draws">No draw available</div>' :
                        '<tr><td colspan="5">No draw available</td></tr>';
                    console.warn('Draw archive', error.message);
                }
            }

            function initDrawArchive() {
                document.getElementById('draw-current-toggle').onclick = () => {
                    if (archiveMode) closeDrawArchive();
                };
                archiveControl('toggle').onclick = () => {
                    if (!archiveMode) void showArchivedDraw();
                    else if (archiveSelection) archiveControl('back').click();
                };
                archiveControl('back').onclick = () => {
                    if (history.state?.fromArchiveTable) history.back();
                    else void showArchivedDraw(new URLSearchParams({...archiveState(), archive: 'list'}));
                };
                const filters = document.querySelector('.draw-archive-filters');
                filters.onsubmit = event => event.preventDefault();
                function filter() {
                    if (!archiveIndex) return;
                    archivePage = 1;
                    archiveControl('results').scrollTop = 0;
                    renderArchiveTable();
                    syncUrlStateForTab('tournaments', {track: false});
                }
                archiveControl('search').oninput = filter;
                for (const name of archiveFilters) {
                    archiveControl(name).onchange = () => {
                        filter();
                        if (name === 'year') refreshArchiveScores();
                    };
                }
                archiveControl('more').onclick = () => {
                    archivePage++;
                    renderArchiveTable();
                    syncUrlStateForTab('tournaments', {track: false});
                };
                archiveControl('body').onclick = event => {
                    const link = event.target.closest('a[data-key]');
                    if (!link || event.ctrlKey || event.shiftKey || event.metaKey || event.altKey) return;
                    event.preventDefault();
                    const {key, type} = link.dataset;
                    const top = archiveControl('results').scrollTop;
                    const source = link.parentElement.className;
                    const params = new URLSearchParams({...archiveState(), archive: key, type});
                    const target = new URL(location.href);
                    target.search = params;
                    history.replaceState({archiveTable: {key, type, top, source}}, '', location.href);
                    history.pushState({fromArchiveTable: true}, '', target);
                    void showArchivedDraw(params);
                };
                window.addEventListener('wtarg-language-change', () => {
                    if (archiveMode && !archiveSelection && archiveIndex) renderArchiveTable();
                });
            }

            function drawTournamentGm(key, archive) {
                for (const [type, archiveKey] of [['MDS', key], ['QS', `${key}#qualifying`]]) {
                    const draw = drawsData[`${key}|${type}`];
                    const gm = entryWtnToNumber(draw?.wtn_gm ?? archive.get(archiveKey)?.gm);
                    if (gm !== null) return gm;
                    const players = draw?.players?.filter(player =>
                        player?.name && !/^(qualifier|bye|q|tbd)$/i.test(player.name.trim()));
                    if (players?.some(player => entryWtnToNumber(player.wtn) !== null)) {
                        return entryDrawStrengthGM(players, key);
                    }
                }
                return entryTournamentGm(entryPlayers(key), key);
            }

            function setDrawTournamentPickerLabel(container, option) {
                container.replaceChildren();
                if (!option) {
                    container.textContent = window.WTARG_I18N?.translate('Select tournament') || 'Select tournament';
                    return;
                }

                const country = (option.dataset.country || '').toUpperCase();
                const flagSlot = document.createElement('span');
                flagSlot.className = 'draws-tournament-flag';
                flagSlot.innerHTML = countryFlag(country, false);
                if (flagSlot.querySelector('img')) container.appendChild(flagSlot);

                const text = document.createElement('span');
                text.className = 'draws-tournament-name';
                text.textContent = option.textContent.trim();
                container.appendChild(text);
            }

            let drawTournamentPicker;

            function rebuildDrawTournamentOptions() {
                const select = document.getElementById('draws-tournament-select');
                const archive = new Map((window.WTARG_DATA.wtnTournamentGm || []).map(row => [row.key, row]));
                const categoryFor = option => option.dataset.level ||
                    liveItfEvents.get(option.value)?.level || liveWtaEvents.get(option.value)?.level ||
                    window.WTARG_DATA.schedule?.events?.[option.value]?.level || archive.get(option.value)?.level ||
                    option.textContent.match(/^(?:Grand\s*Slam|WTA\s*\d+|W\d+)\b/i)?.[0];
                drawTournamentPicker.rebuild((menu, addOption) => {
                    for (const group of select.children) {
                        if (group.tagName === 'OPTGROUP') {
                            const heading = document.createElement('div');
                            heading.className = 'draws-tournament-week';
                            heading.textContent = group.label;
                            menu.appendChild(heading);
                            sortTournamentsByCategoryThenGm(Array.from(group.children), categoryFor,
                                option => drawTournamentGm(option.value, archive)).forEach(addOption);
                        } else if (group.tagName === 'OPTION') {
                            addOption(group);
                        }
                    }
                });
            }

            function initDrawTournamentPicker() {
                if (drawTournamentPicker) {
                    drawTournamentPicker.sync();
                    return;
                }
                const picker = document.getElementById('draws-tournament-picker');
                if (!picker) return;
                drawTournamentPicker = createOptionPicker(picker, setDrawTournamentPickerLabel, onDrawTournamentChange);
                document.getElementById('draw-order-of-play')?.addEventListener('click', () => selectDrawType('OP'));
                initDrawArchive();
                rebuildDrawTournamentOptions();
            }

            function wtaDrawTournamentName(event) {
                if (event.grouped) return event.name;
                const saved = window.WTARG_DATA?.schedule?.events?.[event.key]?.name;
                if (saved) return saved.replace(/\s+\d+\s*$/, '').trim();
                return event.name.replace(/^(WTA\s*\d+\s+)(.+)$/i, (_, category, city) => {
                    if (city !== city.toUpperCase()) return category + city;
                    return category + city.replace(/\p{L}+/gu, word =>
                        word === 'DC' ? word : word[0] + word.slice(1).toLowerCase());
                });
            }

            function applyLiveDrawCatalogue(itf, wta) {
                const events = [...(itf || liveItfEvents.values()), ...(wta || liveWtaEvents.values())];
                if (JSON.stringify(events) === JSON.stringify([...liveItfEvents.values(), ...liveWtaEvents.values()])) return;
                const picker = document.getElementById('draws-tournament-picker');
                const select = document.getElementById('draws-tournament-select');
                if (!picker || !select) return;
                initDrawTournamentPicker();
                if (itf) liveItfEvents = new Map(itf.map(event => [event.key, event]));
                if (wta) liveWtaEvents = new Map(wta.map(event => [event.key, event]));
                select.querySelectorAll('option[data-live-itf]').forEach(option => {
                    if (!liveItfEvents.has(option.value) && !liveWtaEvents.has(option.value)) {
                        for (const type of ['MDS', 'QS', 'MDD']) liveDraws.delete(option.value + '|' + type);
                        option.remove();
                    }
                });
                select.querySelectorAll('optgroup[data-live-itf]:empty').forEach(group => group.remove());
                const existing = new Map(Array.from(select.options, option => [option.value, option]));
                for (const event of events) {
                    const isWta = liveWtaEvents.has(event.key);
                    const name = isWta ? wtaDrawTournamentName(event) : event.name;
                    const existingOption = existing.get(event.key);
                    if (existingOption) {
                        if (existingOption.dataset.liveItf || event.grouped) {
                            existingOption.textContent = name;
                            existingOption.dataset.country = event.country;
                        }
                        continue;
                    }
                    const monday = new Date(event.start_date + 'T00:00:00Z');
                    const daysSinceMonday = (monday.getUTCDay() + 6) % 7;
                    // The calendar skips a WTA opening week with fewer than four days of play.
                    const nextWeek = isWta && daysSinceMonday >= 4;
                    monday.setUTCDate(monday.getUTCDate() - daysSinceMonday + (nextWeek ? 7 : 0));
                    const week = 'WEEK OF ' + monday.toLocaleDateString('en-US', {
                        month: 'long', day: 'numeric', timeZone: 'UTC',
                    }).toUpperCase();
                    let group = Array.from(select.children).find(item => item.label === week);
                    if (!group) {
                        group = document.createElement('optgroup');
                        group.label = week;
                        group.dataset.liveItf = '1';
                        select.appendChild(group);
                    }
                    const option = new Option(name, event.key);
                    option.dataset.country = event.country;
                    option.dataset.liveItf = '1';
                    group.appendChild(option);
                }
                rebuildDrawTournamentOptions();
                if (archiveMode) return;
                if (!currentDrawTKey || (select.value !== currentDrawTKey && currentDrawType !== 'OP')) {
                    onDrawTournamentChange(select.value);
                } else {
                    const types = drawTypesFor(currentDrawTKey);
                    if (currentDrawType !== 'OP' && !types.includes(currentDrawType)) onDrawTournamentChange(currentDrawTKey);
                    else {
                        updateDrawTypeButtons(types);
                        void refreshLiveDraw();
                    }
                }
            }

            async function refreshLiveItfCatalogue() {
                if (_currentTabName !== 'tournaments' || document.visibilityState === 'hidden' || !window.readLiveItfDraws) return;
                if (!liveItfCatalogueCheck || Date.now() - liveItfCatalogueCheck.started >= 60000) {
                    liveItfCatalogueCheck = { started: Date.now(), pending: Promise.all([
                        window.readLiveItfDraws(), window.readLiveDrawCatalogue?.('wta'),
                    ]) };
                }
                const [itf, wta] = await liveItfCatalogueCheck.pending;
                if ((itf || wta) && _currentTabName === 'tournaments') applyLiveDrawCatalogue(itf, wta);
            }

            function drawTypesFor(key) {
                if (liveWtaEvents.get(key)?.grouped) return ['MDS'];
                const saved = new Set(drawsTournamentInfo[key]?.types || []);
                for (const type of (liveItfEvents.get(key) || liveWtaEvents.get(key))?.types || []) saved.add(type);
                return ['QS', 'MDS', 'MDD'].filter(type => saved.has(type));
            }

            function drawOrderOfPlayUrl(key) {
                const edition = wtaTournamentEdition(key);
                if (edition) {
                    const [id, season] = edition.split(':');
                    return `https://wtafiles.wtatennis.com/pdf/draws/${season}/${id}/OP.pdf`;
                }
                const path = window.WTARG_DATA?.itfTournamentLinks?.[key];
                if (typeof path !== 'string') return '';
                const match = /^\/en\/tournament\/[a-z\d][^\s/\\?#]*\/[a-z]{3}\/\d{4}\/(w-itf-[a-z]{3}-\d{4}-\d{1,6})\/?$/i.exec(path);
                if (match?.[1].toLowerCase() !== key) return '';
                return `https://www.world.tennis${path.replace(/\/$/, '')}/order-of-play/`;
            }

            function onDrawTournamentChange(tKey) {
                currentDrawTKey = tKey;
                const select = document.getElementById('draws-tournament-select');
                if (select && select.value !== tKey) select.value = tKey;
                drawTournamentPicker?.sync();
                const types = drawTypesFor(tKey);
                if (liveWtaEvents.get(tKey)?.grouped) {
                    currentDrawType = 'MDS';
                } else if (!types.length && liveItfEvents.get(tKey)?.has_order_of_play) {
                    currentDrawType = 'OP';
                } else if (currentDrawType !== 'OP' && types.length > 0 && !types.includes(currentDrawType)) {
                    currentDrawType = types[0];
                }
                updateDrawTypeButtons(types);
                loadDraw();
                syncUrlStateForTab('tournaments');
            }

            function selectDrawType(dtype) {
                if (archiveMode) {
                    void showArchivedDraw(new URLSearchParams({...archiveState(), type: dtype, round: ''}));
                    return;
                }
                if (dtype === 'OP') {
                    if (currentDrawType === 'OP') {
                        const types = drawTypesFor(currentDrawTKey);
                        if (!types.length) return;
                        dtype = types.includes(previousBracketType) ? previousBracketType : types[0];
                    } else {
                        previousBracketType = currentDrawType;
                    }
                }
                currentDrawType = dtype;
                const btns = document.querySelectorAll('.draw-type-btn');
                btns.forEach(b => b.classList.toggle('active', b.dataset.type === dtype));
                loadDraw();
                syncUrlStateForTab('tournaments');
            }

            function updateDrawTypeButtons(types) {
                const container = document.getElementById('draws-type-btns');
                container.innerHTML = '';
                const labels = {'MDS': 'Main Draw', 'QS': 'Qualifying', 'MDD': 'Doubles'};
                const shortLabels = {'MDS': 'MD', 'QS': 'Q', 'MDD': 'DB'};
                types.forEach(t => {
                    const btn = document.createElement('button');
                    btn.type = 'button';
                    btn.className = 'draw-type-btn' + (t === currentDrawType ? ' active' : '');
                    btn.dataset.type = t;
                    btn.setAttribute('aria-label', labels[t]);
                    const full = document.createElement('span');
                    full.className = 'desktop-only';
                    full.textContent = labels[t];
                    const short = document.createElement('span');
                    short.className = 'mobile-only';
                    short.translate = false;
                    short.textContent = shortLabels[t];
                    btn.append(full, short);
                    btn.onclick = () => selectDrawType(t);
                    container.appendChild(btn);
                });
            }

            function loadDraw() {
                currentDrawFilterRound = 0;
                document.getElementById('draw-filter-reset').classList.remove('visible');
                const schedule = currentDrawType === 'OP';
                const grouped = liveWtaEvents.get(currentDrawTKey)?.grouped;
                const button = document.getElementById('draw-order-of-play');
                button.hidden = !currentDrawTKey || grouped;
                button.setAttribute('aria-pressed', String(schedule));
                document.getElementById('draw-round-hint').hidden = schedule || grouped;
                document.getElementById('draw-bracket-wrapper').hidden = schedule;
                document.getElementById('draw-order-of-play-view').hidden = !schedule;
                if (schedule) {
                    void window.showDrawOrderOfPlay(currentDrawTKey, drawOrderOfPlayUrl(currentDrawTKey));
                    return;
                }
                renderSelectedDraw();
                void refreshLiveDraw();
            }

            function withSinglesDrawWtn(data, liveEntries) {
                const source = currentDrawTKey.startsWith('http') ? 'wta' : 'itf';
                const entries = [
                    ...(entryPlayers(currentDrawTKey) || []),
                    ...(source === 'wta' ? entryPlayers(currentDrawTKey + '#qual') || [] : []),
                    ...(liveEntries || []),
                ];
                const ratings = source === 'wta' ? manualWtaRatings() : new Map();
                for (const player of entries) {
                    if (player.player_id && entryWtnToNumber(player.wtn) !== null) {
                        ratings.set(String(player.player_id), player.wtn);
                    }
                }
                return {...data, players: data.players.map(player => {
                    if (!player?.name || player.members || player.name.includes(' / ') ||
                        entryWtnToNumber(player.wtn) !== null) return player;
                    const id = player[source + '_id'] || player.id;
                    const wtn = savedSinglesWtn(source, id) ?? ratings.get(String(id));
                    return entryWtnToNumber(wtn) !== null ? {...player, wtn} : player;
                })};
            }

            function renderSelectedDraw() {
                const key = currentDrawTKey + '|' + currentDrawType;
                const live = liveDraws.get(key);
                const snapshot = live?.snapshot;
                const saved = drawsData[key];
                const wta = liveWtaEvents.has(currentDrawTKey);
                let data = wta && snapshot?.draw || (saved?.players?.length ? saved : snapshot?.draw);
                if (wta && data === snapshot?.draw && saved?.players?.length && !data.extra) {
                    const byPosition = new Map(saved.players.map(player => [player.pos, player]));
                    data = { ...data, players: data.players.map(player => {
                        const previous = byPosition.get(player.pos);
                        const matches = previous && (previous.wta_id && player.wta_id
                            ? String(previous.wta_id) === String(player.wta_id) : isMatchWinner(previous.name, player.name));
                        return matches ? { ...player, name: previous.name, entry: player.entry || previous.entry,
                            wtn: entryWtnToNumber(previous.wtn) !== null ? previous.wtn : player.wtn } : player;
                    }) };
                }
                const bracket = document.getElementById('draw-bracket');
                const showWtn = _drawWtnVisible && ['MDS', 'QS'].includes(currentDrawType);
                bracket.classList.toggle('draw-wtn', showWtn);
                if (showWtn && data?.players?.length) data = withSinglesDrawWtn(data, live?.entries);
                if (data?.extra?.length) {
                    bracket.replaceChildren();
                    showExtraMatches(data, bracket);
                    return;
                }
                if (!data || !data.players || data.players.length === 0) {
                    bracket.innerHTML = '<div class="draw-no-draws">No draw available</div>';
                    return;
                }
                const issues = renderBracket(data, bracket, snapshot?.matches);
                if (issues.length) console.warn('Draw integrity check', key, issues);
            }

            async function refreshLiveDraw() {
                if (archiveMode) return;
                if (_currentTabName !== 'tournaments' || currentDrawType === 'OP' || document.visibilityState === 'hidden') return;
                const tournament = currentDrawTKey, type = currentDrawType;
                const key = tournament + '|' + type;
                if (!window.readLiveDrawResults || !drawsData[key]?.players?.length &&
                    !(liveItfEvents.get(tournament) || liveWtaEvents.get(tournament))?.types.includes(type)) return;
                const wta = liveWtaEvents.has(tournament);
                const previous = liveDraws.get(key);
                const sameSource = previous?.wta === wta;
                if (sameSource && Date.now() - previous.checked < 60000) return;
                const state = { ...previous, wta, checked: Date.now() };
                liveDraws.set(key, state);
                const needsEntries = _drawWtnVisible && tournament.startsWith('w-itf-') && ['MDS', 'QS'].includes(type);
                const [snapshot, entries] = await Promise.all([
                    window.readLiveDrawResults(tournament, type, wta),
                    needsEntries && window.readSharedWtaSnapshot?.('itfEntries')
                ]);
                if (liveDraws.get(key) !== state || !snapshot || !snapshot.matches.length && !snapshot.draw?.players?.length ||
                    sameSource && snapshot.fetched_at === previous.snapshot?.fetched_at &&
                    entries?.saved_at === previous.entriesVersion) return;
                state.snapshot = snapshot;
                state.entries = entries?.models?.find(model => model.key === tournament)?.players;
                state.entriesVersion = entries?.saved_at;
                if (archiveMode || _currentTabName !== 'tournaments' || tournament !== currentDrawTKey || type !== currentDrawType) return;
                const round = currentDrawFilterRound;
                renderSelectedDraw();
                if (round > 0) {
                    currentDrawFilterRound = 0;
                    filterDrawFromRound(round);
                }
            }

            function updateDraw() {
                initDrawTournamentPicker();
                if (archiveMode || readUrlParams().has('archive')) return;
                void refreshLiveItfCatalogue();
                if (readUrlParams().get('type')?.toUpperCase() === 'OP') return;
                const sel = document.getElementById('draws-tournament-select');
                if (!sel) return;
                if (!currentDrawTKey && sel.value) {
                    onDrawTournamentChange(sel.value);
                } else if (currentDrawTKey) {
                    loadDraw();
                }
            }

            function formatDrawName(player) {
                if (!player.name) return '';
                if (player.name.includes(' / ')) {
                    return player.name.split(' / ').map(name => formatDrawName({name})).join(' / ');
                }
                const wta = archiveMode ? Boolean(player.wta_id) : currentDrawTKey.startsWith('https://www.wtatennis.com/');
                const source = wta ? 'wta' : 'itf';
                const id = (wta ? player.wta_id : player.itf_id) || player.id;
                let name = player.name.replace(/\.\.\.$/, '').trim();
                const [family, given] = name.split(/,\s*/, 2);
                const fullName = given ? `${given} ${family}` : name;
                const canonical = findDisplayNameForIdentity(source, id, name) ||
                    (given && findDisplayNameForIdentity(source, '', fullName));
                if (canonical) return canonical;
                if (archiveMode && given && family) {
                    // Match punctuation variants the same way as the player's profile link.
                    const match = playerDirectory.resolve(fullName, {source, id, country: player.country});
                    if (match) return match.presentation_name || match.display_name;
                    return fullName.replace(/\p{L}+/gu, word =>
                        word === word.toUpperCase() ? word[0] + word.slice(1).toLowerCase() : word);
                }
                if (wta && id) name = given ? `${family.toUpperCase()}, ${given}` : family.toUpperCase();
                // Shorten names > 25 chars: "LASTNAME1 LASTNAME2, First" -> "LASTNAME1 L., First"
                if (name.length > 25) {
                    const ci = name.indexOf(',');
                    if (ci > 0) {
                        const last = name.substring(0, ci).trim();
                        const first = name.substring(ci + 1).trim();
                        const parts = last.split(/\s+/);
                        if (parts.length >= 2) {
                            // Keep first word of last name, abbreviate the rest
                            const shortened = parts[0] + ' ' + parts.slice(1).map(p => p.charAt(0) + '.').join(' ');
                            name = shortened + ', ' + first;
                        }
                    }
                }
                return name;
            }

            function parseScore(scoreStr, confirmed = false) {
                if (!scoreStr) return { sets: [], retired: false, walkover: false };
                const parts = scoreStr.trim().split(/\s+/);
                const sets = [];
                let retired = false;
                let defaulted = false;
                let walkover = false;
                for (const p of parts) {
                    if (p === 'RET' || p === 'DEF') {
                        retired = true;
                        defaulted = p === 'DEF';
                        continue;
                    }
                    if (p === 'W/O' || p === 'WO' || p === 'W.O.') { walkover = true; continue; }
                    // Accept both compact WTA-like set tokens ("64", "76(4)") and match-tiebreak tokens ("11-9").
                    // Also handle legacy compact match-tiebreak encoding like "119" (11-9) or "108" (10-8).
                    const mh = p.match(/^\[?(\d+)[-:\/](\d+)\]?(?:\((\d+)\))?$/);
                    if (mh) {
                        sets.push({ w: parseInt(mh[1], 10), l: parseInt(mh[2], 10), tb: mh[3] || null });
                        continue;
                    }
                    const mc = p.match(/^(\d+)(?:\((\d+)\))?$/);
                    if (mc) {
                        const digits = mc[1];
                        let w = null;
                        let l = null;
                        if (digits.length === 2) {
                            w = parseInt(digits.charAt(0), 10);
                            l = parseInt(digits.charAt(1), 10);
                        } else if (digits.length === 3) {
                            w = parseInt(digits.slice(0, 2), 10);
                            l = parseInt(digits.slice(2), 10);
                        } else if (digits.length === 4) {
                            w = parseInt(digits.slice(0, 2), 10);
                            l = parseInt(digits.slice(2), 10);
                        } else {
                            const mid = Math.floor(digits.length / 2);
                            w = parseInt(digits.slice(0, mid), 10);
                            l = parseInt(digits.slice(mid), 10);
                        }
                        if (!Number.isNaN(w) && !Number.isNaN(l)) {
                            sets.push({ w, l, tb: mc[2] || null });
                        }
                    }
                }
                // A verified archive result can include a partial set without a reason for the stoppage.
                if (!confirmed && !retired && !walkover) {
                    for (const s of sets) {
                        if (Math.max(s.w, s.l) < 6) {
                            return { sets: [], retired: false, walkover: false };
                        }
                    }
                }
                return { sets, retired, defaulted, walkover };
            }

            function isMatchWinner(playerName, winnerName) {
                if (!playerName || !winnerName) return false;
                if (playerName.includes(' / ') || winnerName.includes(' / ')) {
                    const team = playerName.split(' / ');
                    const winners = winnerName.split(' / ');
                    return team.length === 2 && winners.length === 2 &&
                        team.every((name, index) => isMatchWinner(name, winners[index]));
                }
                const truncated = winnerName.trim().endsWith('...');
                const normalize = name => name.trim().replace(/\.\.\.$/, '').normalize('NFD')
                    .replace(/\p{M}/gu, '').toUpperCase();
                const pNorm = normalize(playerName);
                const wNorm = normalize(winnerName);
                if (pNorm === wNorm) return true;
                // playerName is "LASTNAME, First" format; winnerName is "F. Lastname" format
                const commaIdx = pNorm.indexOf(',');
                if (commaIdx > 0) {
                    const playerLast = pNorm.substring(0, commaIdx).trim();
                    const playerInitial = pNorm.slice(commaIdx + 1).match(/\p{L}/u)?.[0];
                    const wm = wNorm.match(/^(\p{L})\p{L}*\.(?:\s*\p{L}+\.)*\s+(.+)$/u);
                    if (wm) {
                        if (playerInitial && playerInitial !== wm[1]) return false;
                        const winnerLast = wm[2].trim();
                        if (playerLast === winnerLast) return true;
                        // Handle truncated names like "Jimenez Kasints..." vs "JIMENEZ KASINTSEVA"
                        if (truncated && winnerLast.length >= 5 && playerLast.startsWith(winnerLast)) return true;
                    }
                }
                return false;
            }

            function getWinnerPlayer(match, players) {
                const matches = players.filter(player => isMatchWinner(player.name, match.winner_name));
                if (Number.isInteger(match.winner_pos)) {
                    const byPosition = players.find(player => player.pos === match.winner_pos);
                    return byPosition && (matches.length !== 1 || matches[0] === byPosition) ? byPosition : null;
                }
                return matches.length === 1 ? matches[0] : null;
            }

            function drawPlayerMembers(player) {
                return Array.isArray(player.members) && player.members.length ? player.members :
                    player.name?.includes(' / ') ? player.name.split(' / ').map(name => ({name})) : [player];
            }

            function drawPlayerKeys(player) {
                return drawPlayerMembers(player).flatMap(({itf_id, wta_id, id, archiveId, name, country}) => {
                    const playerId = itf_id || wta_id || id || archiveId;
                    if (playerId) return ['id:' + playerId];
                    const fullName = name?.normalize('NFD').replace(/\p{M}/gu, '').trim().toUpperCase();
                    return fullName ? ['name:' + (country || '') + ':' + fullName.replace(/\s+/g, ' ')] : [];
                });
            }

            function drawPlayerIdentity(player, tournamentKey) {
                const source = (archiveMode ? player.wta_id : tournamentKey.startsWith('http')) ? 'wta' : 'itf';
                const id = player[source + '_id'] || player.id;
                const [family, given] = player.name.split(/,\s*/, 2);
                return {name: given ? `${given} ${family}` : family, source, id, country: player.country};
            }

            function drawPlayerLink(player) {
                if (!player.name) return '';
                if (player.name.includes(' / ')) {
                    return player.name.split(' / ').map(name => drawPlayerLink({name})).join(' / ');
                }
                return playerLink(formatDrawName(player), drawPlayerIdentity(player, currentDrawTKey));
            }

            function renderPlayer(player, isBye, isQualifier, isWinner, isTop, scoreData, matchConcluded, showWalkover) {
                const isTeam = !!(player && Array.isArray(player.members) && player.members.length === 2);
                const flag = player && !isTeam ? countryFlag(player.country, false) : '';
                const flagHtml = isTeam ? '' : '<span class="country">' + flag + '</span>';
                let seedEntry = '<span class="seed-entry"></span>';
                if (player) {
                    let seText = '';
                    if (player.seed && player.entry) {
                        seText = '<span class="seed">' + escapeHtml(player.seed) + '/' + '</span><span class="entry">' + escapeHtml(player.entry) + '</span>';
                    } else if (player.seed) {
                        seText = '<span class="seed">' + escapeHtml(player.seed) + '</span>';
                    } else if (player.entry && player.name) {
                        seText = '<span class="entry">' + escapeHtml(player.entry) + '</span>';
                    }
                    seedEntry = '<span class="seed-entry">' + seText + '</span>';
                }
                let name = '';
                if (player && !isTeam) name = player.entry || '';
                else if (isBye) name = 'BYE';
                else if (isQualifier) name = 'Qualifier';
                const uiLabel = !player && (isBye || isQualifier) ? ' data-ui-label' : '';
                const stoppage = matchConcluded && !isWinner && scoreData?.retired
                    ? '<span class="stoppage"> (' + (scoreData.defaulted ? 'def.' : 'ret.') + ')</span>' : '';
                const nameHtml = isTeam
                    ? '<span class="name team-names">' + player.members.map((member, index) =>
                        '<span class="team-member"><span class="country">' + countryFlag(member.country, false) +
                        '</span><span class="team-member-name">' +
                        drawPlayerLink(member) + (index === player.members.length - 1 ? stoppage : '') +
                        '</span></span>').join('') + '</span>'
                    : '<span class="name"' + uiLabel + '>' + (player?.name ? drawPlayerLink(player) : escapeHtml(name)) +
                        stoppage + '</span>';
                const wtn = player && entryWtnToNumber(player.wtn);
                const wtnHtml = _drawWtnVisible && ['MDS', 'QS'].includes(currentDrawType) && wtn !== null
                    ? '<span class="draw-player-wtn" title="WTN">' + escapeHtml(String(player.wtn)) + '</span>'
                    : '';
                let setsHtml = '';
                if (scoreData && scoreData.sets && scoreData.sets.length > 0) {
                    const ss = scoreData.sets;
                    for (let i = 0; i < ss.length; i++) {
                        const s = ss[i];
                        const first = matchConcluded ? isWinner : isTop;
                        const myScore = first ? s.w : s.l;
                        const otherScore = first ? s.l : s.w;
                        // A lead in a live or interrupted set is not a set win.
                        const won = myScore >= 6 && (myScore - otherScore >= 2 || myScore === 7 && otherScore === 6);
                        const tb = s.tb && myScore < otherScore ? '<sup>' + escapeHtml(s.tb) + '</sup>' : '';
                        setsHtml += '<span class="set-score' + (won ? ' won' : '') + '">' + escapeHtml(myScore) + tb + '</span>';
                    }
                }
                if (matchConcluded && isWinner && showWalkover) {
                    setsHtml += '<span class="set-score won wo">W.O.</span>';
                }
                const cls = 'draw-player' + (isTeam ? ' team' : '') + (isWinner ? ' winner' : '');
                return '<div class="' + cls + '">' + flagHtml + seedEntry + nameHtml + wtnHtml + (setsHtml ? '<span class="sets">' + setsHtml + '</span>' : '') + '</div>';
            }

            function renderMatch(p1, p2, isBye1, isBye2, isQ1, isQ2, scoreData, winner) {
                const matchConcluded = !!winner;
                const showWalkover = !!scoreData?.walkover;
                const isWinner = player => winner && player && player.pos === winner.pos;
                return '<div class="draw-match">' +
                    renderPlayer(p1, isBye1, isQ1, isWinner(p1), true, scoreData, matchConcluded, showWalkover) +
                    renderPlayer(p2, isBye2, isQ2, isWinner(p2), false, scoreData, matchConcluded, showWalkover) +
                    '</div>';
            }

            function renderBracket(data, container, liveResults = []) {
                const roster = data.players || [];
                const matches = data.matches || [];
                const byePositions = data.byes || [];
                const drawSize = data.draw_size || roster.length;
                const pdfRoundLabels = data.round_labels || [];
                const numRounds = data.num_rounds || Math.ceil(Math.log2(drawSize));
                if (![roster, matches, byePositions, pdfRoundLabels].every(Array.isArray) ||
                    !Number.isInteger(drawSize) || drawSize < 2 || drawSize > 512 || drawSize % 2 ||
                    !Number.isInteger(numRounds) || numRounds < 1 || numRounds > Math.ceil(Math.log2(drawSize))) {
                    container.innerHTML = '';
                    return [{reason: 'Invalid draw layout'}];
                }
                const byes = new Set(byePositions);
                const issues = [];
                const playersByPos = new Map();
                const playerPositions = new Map();
                const invalidPositions = new Set();
                const validPosition = pos => Number.isInteger(pos) && pos >= 1 && pos <= drawSize;
                for (const player of roster) {
                    const pos = player?.pos;
                    if (!validPosition(pos)) {
                        issues.push({reason: 'Invalid draw position', pos});
                        continue;
                    }
                    if (playersByPos.has(pos)) {
                        issues.push({reason: 'Multiple entries at one draw position', pos});
                        invalidPositions.add(pos);
                    }
                    playersByPos.set(pos, player);
                    for (const key of drawPlayerKeys(player)) {
                        if (playerPositions.has(key)) {
                            const other = playerPositions.get(key);
                            issues.push({reason: 'Player entered more than once', positions: [other, pos], name: player.name});
                            invalidPositions.add(other);
                            invalidPositions.add(pos);
                        } else playerPositions.set(key, pos);
                    }
                }
                for (const pos of byes) {
                    if (!validPosition(pos) || playersByPos.has(pos)) {
                        issues.push({reason: 'Invalid bye position', pos});
                        byes.delete(pos);
                    }
                }
                for (const pos of invalidPositions) playersByPos.delete(pos);
                const players = [...playersByPos.values()];
                const matchMap = new Map();
                for (const match of matches) {
                    const score = String(match?.score || '').trim();
                    if (!score) continue;
                    const {round, match_num: slot} = match;
                    if (!Number.isInteger(round) || round < 1 || round > numRounds ||
                        !Number.isInteger(slot) || slot < 0 || slot >= Math.floor(drawSize / 2 ** round)) {
                        issues.push({reason: 'Result outside the bracket', round, slot});
                        continue;
                    }
                    const key = `${round}:${slot}`;
                    indexResult(matchMap, key, {...match, score});
                }
                const winners = new Map();
                const eliminated = new Set();
                const roundPositions = new Set();
                const liveItf = !archiveMode && currentDrawTKey.startsWith('w-itf-');
                const liveBySlot = new Map();
                for (const result of liveResults) {
                    const key = liveItf ? `${result.round}:${result.slot}` : result.node;
                    indexResult(liveBySlot, key, result);
                }
                container.dataset.drawType = currentDrawType;
                const isQualifying = (data.draw_type || '').toUpperCase().includes('QUAL') || currentDrawType === 'QS';

                function indexResult(index, key, result) {
                    if (!index.has(key)) {
                        index.set(key, result);
                        return;
                    }
                    const previous = index.get(key);
                    if (previous && ['winner_name', 'winner_pos', 'winner', 'loser', 'score']
                        .some(field => previous[field] !== result[field])) {
                        issues.push({reason: 'Conflicting results for one match', match: key});
                        index.set(key, null);
                    }
                }

                function matchWithLiveResult(roundNum, slot, p1, p2) {
                    const key = `${roundNum}:${slot}`;
                    const saved = matchMap.get(key);
                    const latest = liveBySlot.get(liveItf ? key : 2 ** (numRounds - roundNum) + slot);
                    if (saved?.winner_name || Number.isInteger(saved?.winner_pos) || saved === null ||
                        !p1 || !p2 || !latest?.score) return saved;
                    const nameKey = name => String(name || '').normalize('NFD').replace(/\p{M}/gu, '')
                        .toLowerCase().replace(/[^a-z0-9]/g, '');
                    const identity = player => liveItf ? String(player.itf_id || '') : nameKey(player.name);
                    const winner = liveItf ? latest.winner : nameKey(latest.winner);
                    const loser = liveItf ? latest.loser : nameKey(latest.loser);
                    const actual = identity(p1) === winner && identity(p2) === loser ? p1 :
                        identity(p2) === winner && identity(p1) === loser ? p2 : null;
                    if (!winner || !loser || winner === loser || !actual) {
                        issues.push({reason: 'Live result does not match the two players', round: roundNum, slot});
                        return saved;
                    }
                    return { winner_name: actual.name, winner_pos: actual.pos, score: latest.score };
                }

                function renderBracketMatch(round, slot, p1, p2, isBye1, isBye2, isQ1 = false, isQ2 = false) {
                    [p1, p2] = [p1, p2].map((player, side) => {
                        if (round > 1) {
                            const previous = winners.get(`${round - 1}:${slot * 2 + side}`);
                            if (previous && player?.pos !== previous.pos) {
                                issues.push({reason: 'Winner missing from the next match', round, slot, name: previous.name});
                                player = previous;
                            }
                        }
                        if (!player) return null;
                        if (roundPositions.has(player.pos) || eliminated.has(player.pos)) {
                            issues.push({reason: 'Duplicate or eliminated player in a round', round, slot, name: player.name});
                            return null;
                        }
                        roundPositions.add(player.pos);
                        return player;
                    });
                    const match = matchWithLiveResult(round, slot, p1, p2);
                    const score = String(match?.score || '').trim();
                    let winner = null;
                    const scoreData = score ? parseScore(score, archiveMode && Number.isInteger(match.winner_pos)) : null;
                    // Verified live brackets can omit the retirement marker. Legacy names also require a usable score.
                    if (scoreData && (Number.isInteger(match.winner_pos) ||
                        scoreData.sets.length || scoreData.walkover || scoreData.retired)) {
                        const half = 2 ** (round - 1);
                        const candidates = [p1, p2].flatMap((player, side) => {
                            if (player) return [player];
                            const start = (slot * 2 + side) * half;
                            return players.filter(({pos}) => pos > start && pos <= start + half && !eliminated.has(pos));
                        });
                        winner = getWinnerPlayer(match, candidates);
                        winners.set(`${round}:${slot}`, winner);
                        if (winner) {
                            for (const player of [p1, p2]) {
                                if (player && player.pos !== winner.pos) eliminated.add(player.pos);
                            }
                        } else issues.push({reason: 'Winner does not match an eligible player', round, slot, name: match.winner_name});
                    } else if (score) issues.push({reason: 'Invalid or unfinished score', round, slot});
                    return '<div class="draw-match-wrapper">' +
                        renderMatch(p1, p2, isBye1, isBye2, isQ1, isQ2, winner ? scoreData : null, winner) + '</div>';
                }

                function formatRoundLabel(label, roundIdx) {
                    const norm = (label || '').trim();
                    const numbered = /^(?:Round\s+(?:of\s+)?|Q(?:R)?|R)\d+$/i.test(norm);
                    if (isQualifying) {
                        if (numbered) {
                            const suffix = ['st', 'nd', 'rd'][roundIdx] || 'th';
                            return (roundIdx + 1) + suffix + ' Round';
                        }
                        return label;
                    }
                    if (/^(?:Round\s+|R)\d+$/i.test(norm) || /^(1st|2nd|3rd|4th)\s+Round$/i.test(norm)) {
                        const roundOf = Math.round(drawSize / Math.pow(2, roundIdx));
                        if (roundOf >= 2) return 'Round of ' + roundOf;
                    }
                    return label;
                }

                function getAdvancer(roundNum, matchNum) {
                    const key = `${roundNum}:${matchNum}`;
                    if (data.automatic?.has(key)) return playersByPos.get(data.automatic.get(key)) || null;
                    if (winners.has(key)) return winners.get(key);
                    if (roundNum === 1) {
                        const pos1 = matchNum * 2 + 1;
                        const pos2 = matchNum * 2 + 2;
                        const p1 = playersByPos.get(pos1) || null;
                        const p2 = playersByPos.get(pos2) || null;
                        const bye1 = byes.has(pos1);
                        const bye2 = byes.has(pos2);
                        if (bye1 && !bye2) return p2;
                        if (bye2 && !bye1) return p1;
                        return null;
                    }
                    return null;
                }

                function hasPlayerInRange(startPos, endPos) {
                    for (let pos = startPos; pos <= endPos; pos++) {
                        if (playersByPos.has(pos) || invalidPositions.has(pos)) return true;
                    }
                    return false;
                }

                let html = '';
                for (let r = 0; r < numRounds; r++) {
                    roundPositions.clear();
                    const rawLabel = r < pdfRoundLabels.length ? pdfRoundLabels[r] : 'R' + (r + 1);
                    const label = formatRoundLabel(rawLabel, r);
                    html += '<div class="draw-round" data-round="' + r + '"><div class="draw-round-header" role="button" tabindex="0" data-round="' + r + '" title="Show from this round">' + escapeHtml(label) + '</div>';

                    if (r === 0) {
                        const numMatches = Math.floor(drawSize / 2);
                        const treatEmptyFirstRoundQualAsBye = isQualifying;
                        for (let m = 0; m < numMatches; m++) {
                            const pos1 = m * 2 + 1;
                            const pos2 = m * 2 + 2;
                            const p1 = playersByPos.get(pos1) || null;
                            const p2 = playersByPos.get(pos2) || null;
                            const empty1 = !p1 && !invalidPositions.has(pos1);
                            const empty2 = !p2 && !invalidPositions.has(pos2);
                            const isBye1 = byes.has(pos1) || (treatEmptyFirstRoundQualAsBye && empty1);
                            const isBye2 = byes.has(pos2) || (treatEmptyFirstRoundQualAsBye && empty2);
                            const isQ1 = empty1 && !isBye1;
                            const isQ2 = empty2 && !isBye2;
                            html += renderBracketMatch(1, m, p1, p2, isBye1, isBye2, isQ1, isQ2);
                        }
                    } else {
                        const numMatches = Math.floor(drawSize / Math.pow(2, r + 1));
                        for (let m = 0; m < numMatches; m++) {
                            const p1 = getAdvancer(r, m * 2);
                            const p2 = getAdvancer(r, m * 2 + 1);
                            const groupStart = m * Math.pow(2, r + 1) + 1;
                            const halfSize = Math.pow(2, r);
                            const topStart = groupStart;
                            const topEnd = groupStart + halfSize - 1;
                            const botStart = groupStart + halfSize;
                            const botEnd = groupStart + Math.pow(2, r + 1) - 1;
                            const topHasPlayer = hasPlayerInRange(topStart, topEnd);
                            const botHasPlayer = hasPlayerInRange(botStart, botEnd);
                            const isBye1 = !p1 && !!p2 && !topHasPlayer;
                            const isBye2 = !p2 && !!p1 && !botHasPlayer;
                            html += renderBracketMatch(r + 1, m, p1, p2, isBye1, isBye2);
                        }
                    }
                    html += '</div>';
                }

                container.innerHTML = html;
                drawConnectors(container);
                return issues;
            }

            function getOffsetRelativeTo(el, ancestor) {
                let x = 0, y = 0;
                let current = el;
                while (current && current !== ancestor) {
                    x += current.offsetLeft;
                    y += current.offsetTop;
                    current = current.offsetParent;
                }
                return { x, y, w: el.offsetWidth, h: el.offsetHeight };
            }

            function drawConnectors(container) {
                const rounds = container.querySelectorAll('.draw-round');
                const oldSvg = container.querySelector('svg');
                if (oldSvg) oldSvg.remove();

                const svg = document.createElementNS('http://www.w3.org/2000/svg', 'svg');
                svg.style.cssText = 'position:absolute;top:0;left:0;pointer-events:none;';
                svg.setAttribute('width', container.scrollWidth);
                svg.setAttribute('height', container.scrollHeight);
                container.appendChild(svg);

                for (let r = 0; r < rounds.length - 1; r++) {
                    // Skip connectors from/to hidden rounds
                    if (rounds[r].classList.contains('hidden-round') || rounds[r + 1].classList.contains('hidden-round')) continue;
                    const currMatches = rounds[r].querySelectorAll('.draw-match-wrapper');
                    const nextMatches = rounds[r + 1].querySelectorAll('.draw-match-wrapper');

                    for (let m = 0; m < nextMatches.length; m++) {
                        const topIdx = m * 2;
                        const botIdx = m * 2 + 1;
                        if (topIdx >= currMatches.length) continue;

                        const topMatch = currMatches[topIdx];
                        const botMatch = botIdx < currMatches.length ? currMatches[botIdx] : null;
                        const nextMatch = nextMatches[m];

                        const topPos = getOffsetRelativeTo(topMatch, container);
                        const nextPos = getOffsetRelativeTo(nextMatch, container);

                        const xStart = topPos.x + topPos.w;
                        const xEnd = nextPos.x;
                        const xMid = (xStart + xEnd) / 2;

                        const yT = topPos.y + topPos.h / 2;
                        const yN = nextPos.y + nextPos.h / 2;

                        const pathT = document.createElementNS('http://www.w3.org/2000/svg', 'path');
                        pathT.setAttribute('d', `M${xStart},${yT} H${xMid} V${yN} H${xEnd}`);
                        pathT.setAttribute('fill', 'none');
                        pathT.setAttribute('stroke', '#cbd5e1');
                        pathT.setAttribute('stroke-width', '1');
                        svg.appendChild(pathT);

                        if (botMatch) {
                            const botPos = getOffsetRelativeTo(botMatch, container);
                            const yB = botPos.y + botPos.h / 2;
                            const pathB = document.createElementNS('http://www.w3.org/2000/svg', 'path');
                            pathB.setAttribute('d', `M${xStart},${yB} H${xMid} V${yN} H${xEnd}`);
                            pathB.setAttribute('fill', 'none');
                            pathB.setAttribute('stroke', '#cbd5e1');
                            pathB.setAttribute('stroke-width', '1');
                            svg.appendChild(pathB);
                        }
                    }
                }
            }

            let currentDrawFilterRound = 0;

            setInterval(() => {
                void refreshLiveItfCatalogue();
                void refreshLiveDraw();
            }, 60000);

            function filterDrawFromRound(r) {
                const container = document.getElementById('draw-bracket');
                const rounds = container.querySelectorAll('.draw-round');
                const resetBtn = document.getElementById('draw-filter-reset');

                if (currentDrawFilterRound === r) {
                    resetDrawFilter();
                    return;
                }

                currentDrawFilterRound = r;

                rounds.forEach((round, idx) => {
                    const header = round.querySelector('.draw-round-header');
                    if (idx < r) {
                        round.classList.add('hidden-round');
                    } else {
                        round.classList.remove('hidden-round');
                    }
                    if (header) {
                        header.classList.toggle('active-filter', idx === r);
                    }
                });

                resetBtn.classList.add('visible');
                // Redraw connectors after layout change
                setTimeout(() => drawConnectors(container), 50);
                syncUrlStateForTab('tournaments');
            }

            function resetDrawFilter() {
                const container = document.getElementById('draw-bracket');
                const rounds = container.querySelectorAll('.draw-round');
                const resetBtn = document.getElementById('draw-filter-reset');

                currentDrawFilterRound = 0;
                rounds.forEach(round => {
                    round.classList.remove('hidden-round');
                    const header = round.querySelector('.draw-round-header');
                    if (header) header.classList.remove('active-filter');
                });
                resetBtn.classList.remove('visible');
                setTimeout(() => drawConnectors(container), 50);
                syncUrlStateForTab('tournaments');
            }

            (function bindDrawRoundHeaderControls() {
                const container = document.getElementById('draw-bracket');
                if (!container || container._drawRoundHeaderBound) return;

                // Match widths change when a phone rotates or the layout switches breakpoints.
                new ResizeObserver(() => {
                    if (container.offsetWidth && container.querySelector('.draw-round')) drawConnectors(container);
                }).observe(container);

                function activateHeader(header) {
                    const round = Number.parseInt(header.getAttribute('data-round') || '', 10);
                    if (Number.isInteger(round)) filterDrawFromRound(round);
                }

                container.addEventListener('click', function(event) {
                    const header = event.target.closest('.draw-round-header');
                    if (!header || !container.contains(header)) return;
                    activateHeader(header);
                });

                container.addEventListener('keydown', function(event) {
                    if (event.key !== 'Enter' && event.key !== ' ') return;
                    const header = event.target.closest('.draw-round-header');
                    if (!header || !container.contains(header)) return;
                    event.preventDefault();
                    activateHeader(header);
                });

                container._drawRoundHeaderBound = true;
            })();

            initDrawTournamentPicker();

            // Constrain draw scroll: prevent scrolling left past initial position (scrollLeft=0)
            (function() {
                const wrapper = document.getElementById('draw-bracket-wrapper');
                if (!wrapper) return;
                wrapper.addEventListener('scroll', function() {
                    if (this.scrollLeft < 0) this.scrollLeft = 0;
                });
                // Touch-based constraint for mobile
                let touchStartX = 0;
                let scrollStartX = 0;
                wrapper.addEventListener('touchstart', function(e) {
                    touchStartX = e.touches[0].clientX;
                    scrollStartX = this.scrollLeft;
                }, { passive: true });
                wrapper.addEventListener('touchmove', function(e) {
                    if (this.scrollLeft < 0) this.scrollLeft = 0;
                    // If at left edge and trying to scroll further left, prevent
                    const dx = e.touches[0].clientX - touchStartX;
                    if (scrollStartX === 0 && dx > 0) {
                        this.scrollLeft = 0;
                    }
                }, { passive: true });
            })();

        
