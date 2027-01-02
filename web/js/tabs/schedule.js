(function () {
    'use strict';

    const DAY = 86400000;
    const PAGE_SIZE = 100;
    const dateFormat = new Intl.DateTimeFormat('en-US', { month: 'long', day: 'numeric', timeZone: 'UTC' });
    const madridDate = new Intl.DateTimeFormat('en-CA', { timeZone: 'Europe/Madrid',
        year: 'numeric', month: '2-digit', day: '2-digit' });
    const dateString = value => new Date(value).toISOString().slice(0, 10);
    const dateNumber = value => /^\d{4}-\d{2}-\d{2}$/.test(value) ? Date.parse(value + 'T00:00:00Z') : NaN;
    const monday = value => value - (new Date(value).getUTCDay() + 6) % 7 * DAY;
    const nameKey = name => getDisplayName(String(name).trim().toUpperCase()).toUpperCase().normalize('NFD')
        .replace(/[\u0300-\u036f]/g, '').replace(/\s+/g, ' ');
    const wtaId = key => /^https:\/\/www\.wtatennis\.com\/tournaments\/(\d+)\/[a-z\d-]+\/(\d{4})\/player-list$/i
        .exec(key)?.slice(1).join(':');
    const drawName = (source, id, label) => {
        const [last, given] = String(label || '').split(/,\s*/, 2);
        return getDisplayNameForIdentity(source, id, given ? `${given} ${last}` : last);
    };
    const formatName = name => name.replace(/\s*\(\s*moved\s+from\b[^)]*\)/gi, '').replace(/\s+\d+\s*$/, '')
        .replace('Sharm ElSheikh', 'Sharm ES').trim();
    const order = { MAIN: 0, QUAL: 1, ALT: 2 };
    const surfaceClass = surface => {
        const lower = String(surface || '').toLowerCase();
        return 'cal-' + (['clay', 'carpet', 'grass'].find(item => lower.includes(item)) || 'hard');
    };

    function firstScheduleWeek(today) {
        const currentWeek = monday(today);
        const qualifyingThisWeek = [...manualQualifyingLists.values()].some(list =>
            dateNumber(list.week) === currentWeek && today <= dateNumber(list.endDate));
        return currentWeek + (new Date(today).getUTCDay() === 1 || qualifyingThisWeek ? 0 : 7 * DAY);
    }

    function scheduleWeeks(base, events, today, first) {
        const candidates = [...(base.weeks || []), ...Array.from(events, event => event.week)].map(dateNumber);
        const start = candidates.includes(first) ? first : monday(today) + 7 * DAY;
        return Array.from({ length: 4 }, (_, index) => dateString(start + index * 7 * DAY));
    }

    function scheduleData(base, wta, itf, today, { itfEntries, wtaRosters, rankings, profile, all } = {}) {
        const first = firstScheduleWeek(today);
        const events = new Map(Object.entries(base.events));
        const wtaKeys = new Map([...events.keys()].flatMap(key => wtaId(key) ? [[wtaId(key), key]] : []));
        const excluded = new Set(base.wtaExcludedIds);
        const players = new Map();
        const profileKey = profile && nameKey(profile.name);
        const includes = (name, country, source, id) => profile
            ? profileMatchesPlayer(profile, name, { country, source, id })
            : all || country === 'ARG';
        function playerKey(name, identity) {
            if (profile) return profileKey;
            if (!all) return nameKey(name);
            return playerDirectory.resolve(name, identity)?.player_key || `${identity.country}:${nameKey(name)}`;
        }

        let rows = base.rows.filter(row => !profile || includes(row.player, 'ARG'))
            .map(row => ({ ...row, player: playerKey(row.player, {country: 'ARG'}) }));
        const rowKey = (key, type, player) => `${key}|${type}|${player}`;
        const savedRows = new Map(rows.map(row => [rowKey(row.key, row.type, row.player), row]));

        if (!profile) {
            const live = rankings?.rows;
            const validLive = live?.length >= 1000 && live.some(player => Number(player.rank) === 1);
            let ranked = all ? rankings : [];
            if (validLive) {
                ranked = live.map(player => ({ n: player.name, c: player.country, id: player.id, r: player.rank }));
            }
            for (const player of ranked) {
                if ((!all && player.c !== 'ARG') || typeof player.n !== 'string' || !player.n.trim()) continue;
                const name = getDisplayNameForIdentity('wta', player.id, player.n);
                const identity = { source: 'wta', id: player.id, country: player.c, dob: player.d };
                players.set(playerKey(name, identity), { ...identity, name, ranked: true, rank: Number(player.r) });
            }
            base.players.forEach((player, index) => {
                const identity = { country: 'ARG', source: 'wta' };
                const key = playerKey(player.key, identity);
                if (!players.has(key)) {
                    players.set(key, { ...identity, name: player.name, ranked: player.ranked && !ranked.length, rank: index + 1 });
                }
            });
        }

        function rowFor(event, key, type, name, position, identity = { country: 'ARG' }) {
            const player = playerKey(name, identity);
            if (!players.has(player)) players.set(player, { ...identity, name, ranked: false });
            const previous = savedRows.get(rowKey(key, type, player));
            return { key, week: event.week, type, player, position, priority: previous?.priority ?? 9999,
                confirmed: previous?.confirmed || false };
        }

        // The saved Schedule rows cover Argentina. The entry lists also include international players.
        if (profile || all) for (const [key, event] of events) {
            if (event.closed || dateNumber(event.week) < first) continue;
            const source = wtaId(key) ? 'wta' : 'itf';
            for (const entry of entryPlayers(key) || []) {
                if (!isProfileName(entry.name) || !Object.hasOwn(order, entry.type) ||
                    !includes(entry.name, entry.country, source, entry.player_id)) continue;
                const identity = { source, country: entry.country, id: entry.player_id };
                const name = getDisplayNameForIdentity(source, entry.player_id, entry.name);
                const row = rowFor(event, key, entry.type, name, entry.pos_num, identity);
                const id = rowKey(key, entry.type, row.player);
                if (savedRows.has(id)) continue;
                row.priority = Number(entry.priority) || 9999;
                savedRows.set(id, row);
                rows.push(row);
            }
        }

        for (const model of wta?.models || []) {
            const source = `https://www.wtatennis.com${model?.player_list_path || ''}`;
            const id = wtaId(source);
            if (!id || excluded.has(id.split(':')[0]) || !Number.isFinite(dateNumber(model.week)) ||
                dateNumber(model.week) < first || typeof model.name !== 'string' || typeof model.level !== 'string' ||
                /roland garros|us open/i.test(model.name)) continue;
            const key = wtaKeys.get(id) || source;
            const saved = events.get(key);
            if (saved?.closed) continue;
            const event = { name: saved?.name || formatName(typeof model.label === 'string' ? model.label :
                `${model.level} ${model.name}`), week: model.week, level: model.level,
                country: model.countryCode || saved?.country || model.country, surface: model.surface || saved?.surface };
            const published = code => new Set((window.WTARG_DATA.draws?.[`${key}|${code}`]?.players || [])
                .map(player => nameKey(drawName('wta', player.wta_id, player.name))).filter(Boolean));
            const main = published('MDS'), qual = published('QS');
            const replacements = [];
            const fallback = window.WTARG_DATA.manualTournaments?.entryLists?.[key];
            const manualMain = fallback?.main && entryListForModel(fallback, model, 'main').main;
            for (const [type, field] of [['MAIN', 'main'], ['QUAL', 'qualifying']]) {
                const manual = field === 'main' && manualMain?.length;
                const list = manual ? manualMain.map(([name, country, , , id]) => ({ name, country, id })) : model[field];
                if (!Array.isArray(list) || !list.length ||
                    list.some(player => !/^\d+$/.test(player?.id) || typeof player.name !== 'string' || !player.name.trim())) continue;
                const known = row => row.key === key && row.type === type;
                const replacementsForType = list.flatMap((player, index) => {
                    if (!includes(player.name, String(player.country).toUpperCase(), 'wta', player.id)) return [];
                    const name = getDisplayNameForIdentity('wta', player.id, player.name);
                    if (!name) return [];
                    const row = rowFor(event, key, type, name, index + 1,
                        { source: 'wta', id: player.id, country: player.country });
                    const keyName = nameKey(name);
                    if (type === 'MAIN' && main.size && !main.has(keyName) ||
                        type === 'QUAL' && qual.size && !qual.has(keyName) && !main.has(keyName)) return [];
                    return [row];
                });
                const names = new Set(replacementsForType.map(row => row.player));
                const complete = manual || model.verified?.[field] === true && list.every(player => /^[a-z]{3}$/i.test(player.country));
                rows = rows.filter(row => !known(row) || row.confirmed || !complete && !names.has(row.player));
                replacements.push(...replacementsForType);
            }
            if (replacements.length) {
                const entered = new Set(replacements.map(row => row.player));
                rows = rows.filter(row => row.key !== key || row.type !== 'ALT' || !entered.has(row.player));
                rows.push(...replacements);
            }
            events.set(key, event);
        }

        if (itfEntries?.schema_version === 1) for (const model of itfEntries.models || []) {
            const key = model?.key, start = dateNumber(model?.startDate);
            if (!/^w-itf-[a-z]{3}-\d{4}-\d{1,6}$/.test(key) || !Number.isFinite(start) || monday(start) < first ||
                typeof model.name !== 'string' || typeof model.level !== 'string' || !Array.isArray(model.players)) continue;
            const saved = events.get(key);
            if (saved?.closed) continue;
            const event = { name: saved?.name || formatName(model.name), week: dateString(monday(start)), level: model.level,
                country: model.country || saved?.country, surface: model.surface || saved?.surface };
            for (const type of ['MAIN', 'QUAL', 'ALT']) {
                const list = model.players.filter(player => player.type === type && player.player_id);
                const known = row => row.key === key && row.type === type;
                const complete = model.sections?.includes(type) && list.every(player => /^[A-Z]{3}$/.test(player.country));
                const replacements = list.filter(player => player.name &&
                    includes(player.name, player.country, 'itf', player.player_id)).map(player => ({
                    ...rowFor(event, key, type, getDisplayNameForIdentity('itf', player.player_id, player.name),
                        player.pos_num, { source: 'itf', id: player.player_id, country: player.country }),
                    priority: Number(player.priority) || 9999,
                }));
                const names = new Set(replacements.map(row => row.player));
                rows = rows.filter(row => !known(row) || row.confirmed || !complete && !names.has(row.player));
                rows.push(...replacements);
            }
            events.set(key, event);
        }

        // The live schedule rosters cover Argentina. Published singles draws include every country.
        const liveDraws = profile && profile.country !== 'ARG' ? [] : [...(itf || []), ...(wtaRosters || [])];
        const drawEvents = new Map();
        for (const draw of liveDraws) {
            const id = wtaId(draw.key);
            if (id && excluded.has(id.split(':')[0])) continue;
            const key = wtaKeys.get(id) || draw.key;
            const start = dateNumber(draw.start_date);
            const week = events.get(key)?.week || dateString(monday(start) +
                (id && [0, 6].includes(new Date(start).getUTCDay()) ? 7 * DAY : 0));
            if (dateNumber(week) < first || /cancel/i.test(draw.name)) continue;
            if (!drawEvents.has(key)) drawEvents.set(key, []);
            drawEvents.get(key).push({ ...draw, week, source: id ? 'wta' : 'itf' });
        }
        if (profile || all) for (const [key, event] of events) {
            if (dateNumber(event.week) < first) continue;
            const source = wtaId(key) ? 'wta' : 'itf';
            const draws = drawEvents.get(key) || [];
            for (const type of ['MDS', 'QS']) {
                const published = window.WTARG_DATA.draws?.[`${key}|${type}`]?.players;
                const live = draws.some(draw => draw.type === type);
                if (!published?.length || (live && !all)) continue;
                const entrants = live ? published.filter(player => player.country !== 'ARG') : published;
                draws.push({ ...event, type, source, complete: true, full: true, players: entrants.map(player => ({
                    ...player, id: player[source + '_id'] || player.id,
                })) });
                drawEvents.set(key, draws);
            }
        }
        for (const [key, draws] of drawEvents) {
            const firstDraw = draws[0];
            const accepted = events.get(key);
            const event = { name: accepted?.name || formatName(firstDraw.name), week: firstDraw.week,
                country: firstDraw.country || accepted?.country, surface: firstDraw.surface || accepted?.surface,
                level: firstDraw.level || accepted?.level };
            const rosters = new Map();
            for (const [type, code] of [['MAIN', 'MDS'], ['QUAL', 'QS']]) {
                const pieces = draws.filter(draw => draw.type === code);
                const acceptedDraw = new Map();
                pieces.flatMap(draw => draw.players).forEach((player, index) => {
                    const name = drawName(firstDraw.source, player.id, player.name);
                    const country = player.country || 'ARG';
                    if (isProfileName(name) && includes(name, country, firstDraw.source, player.id)) {
                        const row = rowFor(event, key, type, name, index + 1,
                            { source: firstDraw.source, id: player.id, country });
                        acceptedDraw.set(row.player, { ...row, confirmed: true });
                    }
                });
                rosters.set(type, { players: acceptedDraw, complete: pieces.length > 0 && pieces.every(draw => draw.complete),
                    full: pieces.some(draw => draw.full) });
            }
            const main = rosters.get('MAIN'), qual = rosters.get('QUAL');
            rows = rows.filter(row => {
                if (row.key !== key || row.week !== event.week) return true;
                const international = all && players.get(row.player)?.country !== 'ARG';
                const mainComplete = international ? main.full : main.complete;
                const qualComplete = international ? qual.full : qual.complete;
                if (row.type === 'MAIN') return !mainComplete || main.players.has(row.player);
                if (row.type === 'QUAL') return !qualComplete || qual.players.has(row.player) || main.players.has(row.player);
                return !main.players.has(row.player) && !qual.players.has(row.player) && !(mainComplete && qualComplete);
            });
            rows.push(...main.players.values(), ...qual.players.values());
            events.set(key, event);
        }

        for (const [edition, fallback] of manualQualifyingLists) {
            const model = wta?.models?.find(item => wtaId('https://www.wtatennis.com' + item.player_list_path) === edition);
            const list = entryListForModel(fallback, model, 'qualifying');
            const sameDraw = row => ['QUAL', 'ALT'].includes(row.type) && wtaId(row.key) === edition;
            const confirmed = rows.filter(row => row.confirmed && sameDraw(row));
            rows = rows.filter(row => !sameDraw(row));
            if (dateNumber(list.week) < first) continue;

            events.set(list.key, list);
            rows.push(...confirmed.map(row => ({ ...row, key: list.key, week: list.week })));
            const published = [...drawEvents].flatMap(([key, draws]) => wtaId(key) === edition
                ? draws.filter(draw => draw.type === 'QS' && draw.complete) : []);
            const complete = published.length > 0;
            if (complete && (!all || published.some(draw => draw.full))) continue;
            const confirmedNames = new Set(confirmed.map(row => row.player));
            for (const [type, roster] of [['QUAL', list.qualifying], ['ALT', list.alternates || []]]) {
                roster.forEach(([name, country, , , id], index) => {
                    if ((complete && country === 'ARG') || !includes(name, country, 'wta', id)) return;
                    const row = rowFor(list, list.key, type, getDisplayNameForIdentity('wta', id, name), index + 1,
                        { source: 'wta', id, country });
                    if (!confirmedNames.has(row.player)) rows.push(row);
                });
            }
        }

        for (const tournament of window.WTARG_DATA.manualTournaments?.schedule || []) {
            for (const week of tournament.weeks) {
                if (dateNumber(week) < first) continue;
                const key = `manual:${tournament.id}:${week}`;
                const event = { ...tournament, week };
                events.set(key, event);
                tournament.players.forEach((player, index) => {
                    const entry = typeof player === 'string' ? {name: player, country: 'ARG'} : player;
                    const {country, wta_id: id} = entry;
                    if (!includes(entry.name, country, 'wta', id)) return;
                    const name = getDisplayNameForIdentity('wta', id, entry.name);
                    rows.push(rowFor(event, key, 'MAIN', name, index + 1, {source: 'wta', id, country}));
                });
            }
        }

        const weeks = scheduleWeeks(base, events.values(), today, first);
        const cells = new Map();
        const seen = new Set();
        rows.sort((a, b) => Number(!a.key.startsWith('https:')) -
            Number(!b.key.startsWith('https:')) || a.priority - b.priority ||
            order[a.type] - order[b.type] || a.position - b.position ||
            (events.get(a.key)?.name || '').localeCompare(events.get(b.key)?.name || ''));
        for (const row of rows) {
            const event = events.get(row.key);
            if (!event || !weeks.includes(row.week)) continue;
            const cell = `${row.player}|${row.week}`;
            const id = JSON.stringify([cell, row.type, event.name]);
            if (seen.has(id)) continue;
            seen.add(id);
            if (!cells.has(cell)) cells.set(cell, []);
            cells.get(cell).push({ ...event, type: row.type });
        }
        return { weeks, players, cells };
    }

    function scheduleBadge(event) {
        const label = document.createElement('span');
        const wta = /^WTA\s|^Finals$/i.test(event.level);
        const split = /^(WTA\s+(?:\d+|Finals)|W\d+|Grand Slam)\s+(.+)$/i.exec(event.name);
        const suffix = event.type === 'QUAL' ? ' (Q)' : event.type === 'ALT' ? ' (A)' : '';
        label.className = 'calendar-tournament ' + surfaceClass(event.surface) +
            (wta ? ' cal-tournament-bold cal-tournament-wta' : event.level === 'Grand Slam' ? ' cal-tournament-bold' : '');
        const heading = document.createElement('span');
        if (typeof event.country === 'string' && /^[a-z]{2,3}$/i.test(event.country)) {
            heading.innerHTML = countryFlag(event.country, false);
        }
        if (split) {
            label.classList.add('schedule-tournament-split');
            heading.className = 'schedule-tournament-heading';
            heading.append(split[1]);
            const name = document.createElement('span');
            name.className = 'schedule-tournament-name';
            name.textContent = ' ' + split[2];
            label.append(heading, name);
            if (suffix) {
                const status = document.createElement('span');
                status.className = 'schedule-tournament-status';
                status.textContent = suffix;
                label.append(status);
            }
        } else {
            label.append(...heading.childNodes, event.name + suffix);
        }
        return label;
    }
    window.scheduleTournamentBadge = scheduleBadge;

    function weekHeading(week) {
        const th = document.createElement('th');
        th.className = 'col-week';
        th.scope = 'col';
        th.textContent = dateFormat.format(dateNumber(week));
        return th;
    }

    function scheduleDrop(result) {
        const label = document.createElement('div');
        label.className = 'profile-schedule-drop';
        const amount = document.createElement('strong');
        amount.textContent = '-' + result.points;
        const tournament = document.createElement('span');
        tournament.translate = false;
        const edition = `${result.matchType}:${result.tournamentId}:${result.date.slice(0, 4)}`;
        tournament.innerHTML = profileFlag(result.country || historyHosts.get(edition));
        tournament.append(_rtgsTournamentName(result));
        label.append(amount, ' ', tournament, ' ', result.roundCode || result.roundDisplay);
        return label;
    }

    function weekCell(entries, drops = []) {
        const cell = document.createElement('td');
        cell.className = 'col-week';
        cell.append(...entries.map(scheduleBadge), ...drops.map(scheduleDrop));
        if (!cell.hasChildNodes()) cell.textContent = '—';
        return cell;
    }

    function resultWeek(result) {
        // Match last year's tournament week to this season's Monday, before ranking publication delays.
        let played = result.date;
        if (result.isGS && !result.bestMainRound) played = _rtgsShiftDays(played, -7);
        if (result.isUnitedCup) {
            // Match history alone may start in December and has no tournament end date.
            if (!result.archiveEvent) return result.dropDate;
            return _rtgsUnitedCupDropDate(result.archiveEvent);
        }
        return _rtgsShiftDays(played, 52 * 7);
    }

    function renderProfileSchedule({ weeks, cells }, profile, today) {
        const table = document.getElementById('profile-schedule');
        const key = profile && nameKey(profile.name);
        // The schedule always shows live expirations, even when viewing a future Grand Slam cutoff.
        const selection = profile && profilePointsSelection;
        const countable = selection
            ? _rtgsComputeBreakdown(selection.key, today, undefined, undefined, selection.matches).countable
            : [];
        table.tHead.rows[0].replaceChildren(...weeks.map(weekHeading));
        table.tBodies[0].rows[0].replaceChildren(...weeks.map(week => {
            const drops = countable.filter(result => result.points > 0 && resultWeek(result) === week);
            return weekCell(cells?.get(`${key}|${week}`) || [], drops);
        }));
        table.hidden = false;
    }

    let currentPage = 0, scheduleRows = [], allRankings;
    const scope = document.getElementById('schedule-scope');
    window.schedulePage = () => currentPage;
    window.setSchedulePage = function (page) {
        const changedScope = Boolean(page) !== Boolean(currentPage);
        currentPage = page;
        if (changedScope) {
            scope.innerHTML = page
                ? '<img class="btn-flag-icon" src="assets/argentina.png" alt="Argentine Players">'
                : 'All Players';
            lastPayload = '';
        }
        if (lastPayload && page) renderSchedulePage();
        else void window.refreshSchedule();
    };

    scope.addEventListener('click', () => {
        window.setSchedulePage(currentPage ? 0 : 1);
        syncUrlStateForTab('upcoming');
    });

    function renderSchedule({ weeks, players, cells }) {
        const head = document.querySelector('#schedule-table thead tr');
        const fixed = head.querySelector('[data-wtarg-static]');
        head.replaceChildren(fixed, ...weeks.map(weekHeading));
        scheduleRows = [...players].map(([key, player]) => ({
            player, matches: weeks.map(week => cells.get(`${key}|${week}`) || []),
        })).filter(({player, matches}) => player.ranked || matches.some(entries => entries.length));
        scheduleRows.sort(({player: a}, {player: b}) => Number(b.ranked) - Number(a.ranked) ||
            (a.ranked && b.ranked ? a.rank - b.rank : a.name.localeCompare(b.name)));
        renderSchedulePage();
    }

    function renderSchedulePage() {
        const body = document.getElementById('tb');
        const total = currentPage ? scheduleRows.length : 0;
        const pageCount = Math.ceil(total / PAGE_SIZE);
        if (currentPage > 0) currentPage = Math.min(currentPage, Math.max(1, pageCount));
        const start = (currentPage - 1) * PAGE_SIZE;
        const visible = currentPage ? scheduleRows.slice(start, start + PAGE_SIZE) : scheduleRows;
        const selected = normalizeSearchText(document.getElementById('s')?.value);
        const rows = [];
        for (const {player, matches} of visible) {
            const row = document.createElement('tr');
            row.dataset.name = player.name.toLowerCase();
            row.classList.toggle('hidden', !normalizeSearchText(row.dataset.name).includes(selected));
            const name = row.insertCell();
            name.className = 'sticky-col col-name';
            if (player.country && player.country !== '-') {
                name.innerHTML = countryFlag(player.country, false);
            }
            const desktop = document.createElement('span');
            desktop.className = 'desktop-only';
            desktop.textContent = player.name;
            const mobile = document.createElement('span');
            mobile.className = 'mobile-only';
            player.name.split(/\s+/).forEach((part, index) => {
                if (index) mobile.append(document.createElement('br'));
                mobile.append(part);
            });
            name.append(desktop, mobile);
            linkPlayerNode(name, player.name, player);
            row.append(...matches.map(entries => weekCell(entries)));
            rows.push(row);
        }
        body.replaceChildren(...rows);
        for (const pager of document.querySelectorAll('.schedule-pagination')) {
            renderPagination(pager, total, currentPage, PAGE_SIZE, page => {
                window.setSchedulePage(page);
                syncUrlStateForTab('upcoming');
                document.getElementById('calendar-page').scrollIntoView({block: 'start'});
            });
        }
    }

    let active = null, lastCheck = 0, lastPayload = '', selectedProfile = null;
    let savedWta = null, savedItf = null, savedItfEntries = null, savedWtaRosters = null, savedRankings = null;

    function updateSchedule(base, profile) {
        const today = madridDate.format(new Date());
        const all = !profile && currentPage > 0;
        const rankingKey = all ? [savedRankings?.date, allRankings?.length]
            : savedRankings?.rows.filter(player => player.country === 'ARG');
        const payload = JSON.stringify([today, profile?.key, profile?.name, savedWta?.saved_at, savedItf, savedItfEntries?.saved_at,
            savedItfEntries?.models.length, savedWtaRosters, rankingKey]);
        if (payload === lastPayload) return;
        const schedule = scheduleData(base, savedWta, savedItf, dateNumber(today),
            { itfEntries: savedItfEntries, wtaRosters: savedWtaRosters, rankings: all ? allRankings : savedRankings,
                profile, all });
        if (profile) renderProfileSchedule(schedule, profile, today);
        else renderSchedule(schedule);
        lastPayload = payload;
    }

    window.setProfileSchedule = function (player, {empty = false} = {}) {
        selectedProfile = player;
        document.getElementById('profile-schedule').hidden = true;
        lastPayload = '';
        if (player) void window.refreshSchedule();
        else if (empty) {
            const base = window.WTARG_DATA.schedule || {};
            const today = dateNumber(madridDate.format(new Date()));
            const weeks = scheduleWeeks(base, Object.values(base.events || {}), today, firstScheduleWeek(today));
            renderProfileSchedule({weeks}, null);
        }
    };

    window.refreshSchedule = async function () {
        const base = window.WTARG_DATA?.schedule;
        const tab = _currentTabName;
        const profile = tab === 'player' ? selectedProfile : null;
        if (!base?.rows || (!profile && tab !== 'upcoming')) return;
        const all = !profile && currentPage > 0;
        if (all) {
            allRankings = await currentRankingPlayers(savedRankings).catch(() => []);
            if (_currentTabName !== tab || !currentPage) return;
        }
        // The bundled entries are available before the live feeds finish.
        updateSchedule(base, profile);
        if (document.visibilityState === 'hidden') return;
        if (!active || Date.now() - lastCheck >= 120000) {
            lastCheck = Date.now();
            active = Promise.all([window.readSharedWtaSnapshot?.('entries'), window.readLiveItfSchedule?.(),
                window.readSharedWtaSnapshot?.('itfEntries'), window.readLiveScheduleRosters?.('wta'),
                window.readSharedWtaSnapshot?.('rankings')]);
        }
        const attempt = active;
        const [wta, itf, itfEntries, wtaRosters, rankings] = await attempt;
        if (attempt !== active || _currentTabName !== tab || (profile && profile !== selectedProfile) ||
            (!profile && all !== Boolean(currentPage))) return;
        if (Array.isArray(wta?.models) && Date.parse(wta.saved_at) <= Date.now()) savedWta = wta;
        if (itf) savedItf = itf;
        if (itfEntries?.schema_version === 1 && Array.isArray(itfEntries.models)) savedItfEntries = itfEntries;
        if (wtaRosters) savedWtaRosters = wtaRosters;
        if (Array.isArray(rankings?.rows)) savedRankings = rankings;
        if (all && rankings) {
            allRankings = await currentRankingPlayers(savedRankings).catch(() => allRankings);
            if (_currentTabName !== tab || !currentPage || attempt !== active) return;
        }
        updateSchedule(base, profile);
    };
    setInterval(() => { void window.refreshSchedule(); }, 120000);
})();
