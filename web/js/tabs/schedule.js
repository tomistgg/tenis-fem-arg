(function () {
    'use strict';

    const DAY = 86400000;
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

    function scheduleData(base, wta, itf, today, { itfEntries, wtaRosters, rankings } = {}) {
        const currentWeek = monday(today);
        const qualifyingThisWeek = [...manualQualifyingLists.values()].some(list =>
            dateNumber(list.week) === currentWeek && today <= dateNumber(list.endDate));
        const first = currentWeek + (new Date(today).getUTCDay() === 1 || qualifyingThisWeek ? 0 : 7 * DAY);
        const events = new Map(Object.entries(base.events));
        const wtaKeys = new Map([...events.keys()].flatMap(key => wtaId(key) ? [[wtaId(key), key]] : []));
        const excluded = new Set(base.wtaExcludedIds);
        const players = new Map(base.players.map(player => [nameKey(player.key), player]));
        let rows = base.rows.map(row => ({ ...row, player: nameKey(row.player) }));

        if (rankings?.rows?.length >= 1000 && rankings.rows.some(player => Number(player.rank) === 1)) {
            for (const [key, player] of players) players.set(key, { ...player, ranked: false });
            for (const player of rankings.rows) {
                if (player.country !== 'ARG' || typeof player.name !== 'string' || !player.name.trim()) continue;
                const name = getDisplayNameForIdentity('wta', player.id, player.name);
                players.set(nameKey(name), { name, ranked: true });
            }
        }

        function rowFor(event, key, type, name, position) {
            const player = nameKey(name);
            if (!players.has(player)) players.set(player, { name, ranked: false });
            const previous = rows.find(row => row.key === key && row.type === type && row.player === player);
            return { key, week: event.week, type, player, position, priority: previous?.priority ?? 9999,
                confirmed: previous?.confirmed || false };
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
            for (const [type, field] of [['MAIN', 'main'], ['QUAL', 'qualifying']]) {
                const list = model[field];
                if (!Array.isArray(list) || !list.length ||
                    list.some(player => !/^\d+$/.test(player?.id) || typeof player.name !== 'string' || !player.name.trim())) continue;
                const known = row => row.key === key && row.type === type;
                const replacementsForType = list.flatMap((player, index) => {
                    if (String(player.country).toUpperCase() !== 'ARG') return [];
                    const name = getDisplayNameForIdentity('wta', player.id, player.name);
                    if (!name) return [];
                    const row = rowFor(event, key, type, name, index + 1);
                    if (type === 'MAIN' && main.size && !main.has(row.player) ||
                        type === 'QUAL' && qual.size && !qual.has(row.player) && !main.has(row.player)) return [];
                    return [row];
                });
                const names = new Set(replacementsForType.map(row => row.player));
                const complete = model.verified?.[field] === true && list.every(player => /^[a-z]{3}$/i.test(player.country));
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
                const replacements = list.filter(player => player.country === 'ARG' && player.name).map(player => ({
                    ...rowFor(event, key, type, getDisplayNameForIdentity('itf', player.player_id, player.name), player.pos_num),
                    priority: Number(player.priority) || 9999,
                }));
                const names = new Set(replacements.map(row => row.player));
                rows = rows.filter(row => !known(row) || row.confirmed || !complete && !names.has(row.player));
                rows.push(...replacements);
            }
            events.set(key, event);
        }

        const drawEvents = new Map();
        for (const draw of [...(itf || []), ...(wtaRosters || [])]) {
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
                    if (name) {
                        const row = rowFor(event, key, type, name, index + 1);
                        acceptedDraw.set(row.player, { ...row, confirmed: true });
                    }
                });
                rosters.set(type, { players: acceptedDraw, complete: pieces.length > 0 && pieces.every(draw => draw.complete) });
            }
            const main = rosters.get('MAIN'), qual = rosters.get('QUAL');
            rows = rows.filter(row => {
                if (row.key !== key || row.week !== event.week) return true;
                if (row.type === 'MAIN') return !main.complete || main.players.has(row.player);
                if (row.type === 'QUAL') return !qual.complete || qual.players.has(row.player) || main.players.has(row.player);
                return !main.players.has(row.player) && !qual.players.has(row.player) && !(main.complete && qual.complete);
            });
            rows.push(...main.players.values(), ...qual.players.values());
            events.set(key, event);
        }

        for (const [edition, fallback] of manualQualifyingLists) {
            const model = wta?.models?.find(item => wtaId('https://www.wtatennis.com' + item.player_list_path) === edition);
            const list = qualifyingListForModel(fallback, model);
            const sameDraw = row => ['QUAL', 'ALT'].includes(row.type) && wtaId(row.key) === edition;
            const confirmed = rows.filter(row => row.confirmed && sameDraw(row));
            rows = rows.filter(row => !sameDraw(row));
            if (dateNumber(list.week) < first) continue;

            events.set(list.key, list);
            rows.push(...confirmed.map(row => ({ ...row, key: list.key, week: list.week })));
            const complete = wtaRosters?.some(draw => draw.type === 'QS' && draw.complete && wtaId(draw.key) === edition);
            if (complete) continue;
            const confirmedNames = new Set(confirmed.map(row => row.player));
            for (const [type, roster] of [['QUAL', list.qualifying], ['ALT', list.alternates || []]]) {
                roster.forEach(([name, country], index) => {
                    if (country === 'ARG' && !confirmedNames.has(nameKey(name))) {
                        rows.push(rowFor(list, list.key, type, getDisplayName(name.toUpperCase()), index + 1));
                    }
                });
            }
        }

        for (const tournament of window.WTARG_DATA.manualTournaments?.schedule || []) {
            for (const week of tournament.weeks) {
                if (dateNumber(week) < first) continue;
                const key = `manual:${tournament.id}:${week}`;
                const event = { ...tournament, week };
                events.set(key, event);
                tournament.players.forEach((name, index) => {
                    rows.push(rowFor(event, key, 'MAIN', name, index + 1));
                });
            }
        }

        const candidates = [...base.weeks, ...[...events.values()].map(event => event.week)].map(dateNumber);
        const start = candidates.includes(first) ? first : monday(today) + 7 * DAY;
        const weeks = Array.from({ length: 4 }, (_, index) => dateString(start + index * 7 * DAY));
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

    function renderSchedule({ weeks, players, cells }) {
        const head = document.querySelector('#schedule-table thead tr');
        const body = document.getElementById('tb');
        const fixed = head.querySelector('[data-wtarg-static]');
        head.replaceChildren(fixed, ...weeks.map(week => {
            const th = document.createElement('th');
            th.className = 'col-week';
            th.textContent = dateFormat.format(dateNumber(week));
            return th;
        }));
        const selected = normalizeSearchText(document.getElementById('s')?.value);
        const rows = [];
        const ordered = [...players].sort(([, a], [, b]) => Number(b.ranked) - Number(a.ranked) ||
            (a.ranked && b.ranked ? 0 : a.name.localeCompare(b.name)));
        for (const [key, player] of ordered) {
            const matches = weeks.map(week => cells.get(`${key}|${week}`) || []);
            if (!player.ranked && !matches.some(entries => entries.length)) continue;
            const row = document.createElement('tr');
            row.dataset.name = player.name.toLowerCase();
            row.classList.toggle('hidden', !normalizeSearchText(row.dataset.name).includes(selected));
            const name = row.insertCell();
            name.className = 'sticky-col col-name';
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
            for (const entries of matches) {
                const cell = row.insertCell();
                cell.className = 'col-week';
                cell.append(...(entries.length ? entries.map(scheduleBadge) : ['—']));
            }
            rows.push(row);
        }
        body.replaceChildren(...rows);
    }

    let active = null, lastCheck = 0, lastPayload = '';
    let savedWta = null, savedItf = null, savedItfEntries = null, savedWtaRosters = null, savedRankings = null;

    function updateSchedule(base) {
        const today = madridDate.format(new Date());
        const payload = JSON.stringify([today, savedWta?.saved_at, savedItf, savedItfEntries?.saved_at,
            savedItfEntries?.models.length, savedWtaRosters, savedRankings?.rows.filter(player => player.country === 'ARG')]);
        if (payload === lastPayload) return;
        renderSchedule(scheduleData(base, savedWta, savedItf, dateNumber(today),
            { itfEntries: savedItfEntries, wtaRosters: savedWtaRosters, rankings: savedRankings }));
        lastPayload = payload;
    }

    window.refreshSchedule = async function () {
        const base = window.WTARG_DATA?.schedule;
        if (!base?.rows || _currentTabName !== 'upcoming') return;
        const hasManualSchedule = manualQualifyingLists.size > 0 ||
            Boolean(window.WTARG_DATA.manualTournaments?.schedule?.length);
        // The bundled entries are available before the live feeds finish.
        if (hasManualSchedule && !lastPayload) updateSchedule(base);
        if (document.visibilityState === 'hidden') return;
        if (!active || Date.now() - lastCheck >= 120000) {
            lastCheck = Date.now();
            active = Promise.all([window.readSharedWtaSnapshot?.('entries'), window.readLiveItfSchedule?.(),
                window.readSharedWtaSnapshot?.('itfEntries'), window.readLiveScheduleRosters?.('wta'),
                window.readSharedWtaSnapshot?.('rankings')]);
        }
        const attempt = active;
        const [wta, itf, itfEntries, wtaRosters, rankings] = await attempt;
        if (attempt !== active || _currentTabName !== 'upcoming') return;
        if (Array.isArray(wta?.models) && Date.parse(wta.saved_at) <= Date.now()) savedWta = wta;
        if (itf) savedItf = itf;
        if (itfEntries?.schema_version === 1 && Array.isArray(itfEntries.models)) savedItfEntries = itfEntries;
        if (wtaRosters) savedWtaRosters = wtaRosters;
        if (Array.isArray(rankings?.rows)) savedRankings = rankings;
        if (hasManualSchedule || savedWta || savedItf?.length || savedItfEntries || savedWtaRosters?.length || savedRankings) {
            updateSchedule(base);
        }
    };
    setInterval(() => { void window.refreshSchedule(); }, 120000);
})();
