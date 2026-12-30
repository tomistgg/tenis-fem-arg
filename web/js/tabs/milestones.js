(function () {
    'use strict';

    const DAY = 86400000;
    const order = new Map(['QR1', 'QR2', 'QR3', 'QR4', '1st Round', '2nd Round', '3rd Round', '4th Round',
        '5th Round', 'Quarter-finals', 'Semi-finals', 'Final'].map((round, index) => [round, index + 1]));
    const labels = {'Final': 'F', 'Semi-finals': 'SF', 'Quarter-finals': 'QF', '4th Round': '4th',
        '3rd Round': '3rd', '2nd Round': '2nd', '1st Round': '1st'};
    const twoWeekNames = /Australian Open|Roland Garros|Wimbledon|US Open|Indian Wells|Miami|Madrid|Internazionali|Rome/i;
    const date = value => /^\d{4}-\d{2}-\d{2}$/.test(value) && Number.isFinite(Date.parse(value));
    const nameKey = value => String(value || '').normalize('NFD').replace(/\p{M}/gu, '').replace(/\s+/g, ' ').trim().toUpperCase();
    const addDays = (value, days) => new Date(Date.parse(value) + days * DAY).toISOString().slice(0, 10);
    const first = (previous, value) => previous && previous < value ? previous : value;

    function denseThree(rows) {
        const sorted = rows.sort((a, b) => a.date.localeCompare(b.date) || a.name.localeCompare(b.name));
        const cutoff = sorted[2]?.date;
        let lastDate, position = 0;
        return sorted.filter(row => !cutoff || row.date <= cutoff).map(row => {
            if (row.date !== lastDate) { lastDate = row.date; position++; }
            return { ...row, position };
        });
    }

    function eventPoints(event, schedules, wta, itf) {
        const category = event.type === 'GS' || event.type === 'OG' ? event.type :
            ['WTA 125', '125K', '125K Series'].includes(event.category) ? 'WTA 125' : event.category;
        const tour = event.type === 'ITF' || /^W\d+$/.test(category) ? 'itf' : category === 'WTA 125' ? 'wta125' : 'wta';
        const period = (schedules.periods || []).find(item => item.from <= event.week && event.week <= item.to);
        const rows = schedules.profiles?.[period?.[tour]] || [];
        const hosted = /\+H/i.test(event.name) ? category + '+H' : category;
        let inferred = category === 'GS' ? 128 : ['Premier Mandatory', 'WTA 1000'].includes(category) ? 64 : 32;
        if (event.rounds.has('1st Round')) {
            if (event.rounds.has('4th Round') || event.rounds.has('5th Round')) inferred = 128;
            else if (event.rounds.has('3rd Round')) inferred = 64;
        }
        const saved = tour === 'itf' ? itf.get(`${event.name}|${event.week}`) : wta.get(event.id.replace(/^0+/, '') || '0');
        const size = saved || event.size || inferred;
        const exact = rows.filter(row => row.category === hosted);
        const candidates = exact.length ? exact : rows.filter(row => row.category === category);
        const table = candidates.sort((a, b) => Math.abs((a.draw || 32) - size) - Math.abs((b.draw || 32) - size) ||
            (b.draw || 32) - (a.draw || 32))[0];
        return { table, size: size >= 96 ? 128 : size > 32 ? 64 : 32 };
    }

    function collectMilestones(history, basis, inputs) {
        const results = new Map(), events = new Map();
        const remember = name => {
            const key = nameKey(name);
            if (!key) return null;
            const player = results.get(key) || { name, rows: [] };
            results.set(key, player);
            return player;
        };
        const knownArg = new Set();
        for (const [name, ranked, lastRankedWeek, dob] of basis.rankingFacts) {
            const player = remember(name);
            if (!player) continue;
            if (ranked) player.ranked = first(player.ranked, ranked);
            if (lastRankedWeek > (player.lastRankedWeek || '')) player.lastRankedWeek = lastRankedWeek;
            if (dob) player.dob = dob;
            knownArg.add(nameKey(name));
        }
        for (const row of inputs.ranks || []) {
            const name = getDisplayNameForIdentity('wta', row.id, row.name);
            const player = remember(name);
            if (!player) continue;
            knownArg.add(nameKey(name));
            if (date(row.first)) player.ranked = first(player.ranked, row.first);
            if (date(row.last) && row.last > (player.lastRankedWeek || '')) player.lastRankedWeek = row.last;
            if (date(row.dob)) player.dob = row.dob;
        }
        for (const row of history) {
            const day = row.DATE, type = String(row.MATCH_TYPE || '').trim();
            if (!date(day) || type === 'Fed/BJK Cup' || /\//.test(row._winnerName || '') || /\//.test(row._loserName || '')) continue;
            const week = _rtgs_monday(_rtgsMatchDate(row)), qualified = String(row.DRAW).toUpperCase() === 'Q';
            const name = String(row.TOURNAMENT || '').trim(), id = String(row.TOURNAMENT_ID || '').trim();
            const key = JSON.stringify(id ? [type, id, day.slice(0, 4), name] : [type, name, week]);
            const event = events.get(key) || { id, name, type, category: row.CATEGORY, first: day, rounds: new Set(), players: new Map() };
            events.set(key, event);
            event.first = first(event.first, day);
            event.size = Math.max(event.size || 0, Number(row._mainDrawSize) || 0);
            const round = row.ROUND === 'Quarter Finals' ? 'Quarter-finals' : row.ROUND;
            if (qualified) event.qual = first(event.qual, week);
            else { event.main = first(event.main, week); event.rounds.add(round); }
            for (const [side, result] of [['_winner', 'W'], ['_loser', 'L']]) {
                const rawName = row[side + 'Name'], source = historyIdentitySource(row), sourceId = row[side + 'Id'];
                const person = getDisplayNameForIdentity(source, sourceId, rawName);
                const playerKey = nameKey(person), country = row[side + 'Country'];
                if (!rawName || !playerKey || country !== 'ARG' && !knownArg.has(playerKey)) continue;
                const player = remember(person);
                const profile = source === 'itf' && inputs.profiles?.[sourceId];
                if (Number.isInteger(profile?.year)) player.dob = String(profile.year);
                if (result === 'W') {
                    player.proWin = first(player.proWin, day);
                    if (!qualified) player.mainDrawWin = first(player.mainDrawWin, day);
                }
                const participation = event.players.get(playerKey) || {};
                const phase = qualified ? 'qual' : 'main';
                const previous = participation[phase];
                if ((order.get(round) || 0) > (order.get(previous?.round) || 0) ||
                    order.has(round) && round === previous?.round && result === 'L') participation[phase] = { round, result, day };
                event.players.set(playerKey, participation);
            }
        }

        const freeze = new Set();
        const isTwoWeek = event => (event.type === 'GS' || ['GS', 'WTA 1000', 'Premier Mandatory'].includes(event.category)) && twoWeekNames.test(event.name);
        for (const event of events.values()) {
            event.week = event.main || (event.type === 'GS' && event.qual ? addDays(event.qual, 7) : event.qual);
            if (event.week && isTwoWeek(event)) { freeze.add(event.week); freeze.add(addDays(event.week, 7)); }
        }
        const wta = new Map((window.WTARG_DATA.wtaDrawSizes || []).filter(row => row.mainDrawSize > 0)
            .map(row => [String(row.tournamentId).replace(/^0+/, '') || '0', row.mainDrawSize]));
        const itf = new Map((window.WTARG_DATA.itfDrawSizes || []).filter(row => row.mainDrawSize > 0)
            .map(row => [`${row.tournamentName}|${row.date}`, row.mainDrawSize]));
        for (const event of events.values()) {
            if (!event.week) continue;
            const { table, size } = eventPoints(event, basis.schedules, wta, itf);
            const exception = (basis.schedules.exceptions || []).some(rule => rule.from <= event.week && event.week <= rule.to &&
                Number(rule.points || 0) === 0 && event.name.toLowerCase().includes(String(rule.tournament || '').toLowerCase()));
            const effective = addDays(event.week, ['W15', 'W35'].includes(event.category) ? 7 : 0);
            const twoWeek = isTwoWeek(event), frozen = freeze.has(effective), earlier = addDays(effective, -7);
            const dropDate = addDays(!twoWeek && frozen && freeze.has(earlier) ? earlier : effective, twoWeek || frozen ? 378 : 371);
            for (const [key, { main, qual }] of event.players) {
                const player = results.get(key);
                const mainKey = main && !(qual && main.round === '1st Round' && main.result === 'L') ?
                    _rtgs_mdKey(main.round, main.result, size) : '';
                const qualKey = qual && (main && qual.result === 'L' ? qual.round :
                    _rtgs_qKey(qual.round, qual.result, Boolean(main), table || {QR1: 0}));
                const points = table && !exception ? (Number(table[mainKey]) || 0) + (Number(table[qualKey]) || 0) : 0;
                const round = [main && (main.round === 'Final' && main.result === 'W' ? 'W' : labels[main.round] || main.round),
                    qual?.round].filter(Boolean).join(' + ');
                player.rows.push({ date: event.week, tournament: event.name, category: event.category, round, points, dropDate });
                if (points > 0) player.point = first(player.point, event.first);
                if (qual?.result === 'W' && (main || qual.round === (['QR3', 'QR2', 'QR1'].find(key => table?.[key] != null) || 'QR1'))) {
                    player.qualified = first(player.qualified, qual.day);
                }
            }
        }
        return results;
    }

    function careerPoints({ name, rows, lastRankedWeek = '' }, today) {
        const sum = rows => rows.reduce((total, row) => total + row.points, 0);
        rows.sort((a, b) => b.date.localeCompare(a.date) || b.tournament.localeCompare(a.tournament));
        const liveRows = rows.filter(row => row.dropDate > today);
        const expiredRows = rows.filter(row => row.dropDate <= today && row.points > 0).map(row => ({ ...row, dropDate: '-' }));
        return { name, lastRankedWeek, totalEverPoints: sum(rows), livePoints: sum(liveRows), liveRows, expiredRows };
    }

    function historicalFirsts(results, today) {
        const historical = [];
        for (let year = 2000; year < Number(today.slice(0, 4)) - 13; year++) {
            const cohort = [...results.values()].filter(player => String(player.dob || '').startsWith(String(year)));
            const row = { year };
            for (const field of ['ranked', 'point', 'mainDrawWin', 'proWin', 'qualified']) {
                row[field] = denseThree(cohort.filter(player => player[field]).map(player => ({ date: player[field], name: player.name })));
            }
            historical.push(row);
        }
        return historical;
    }

    window.getProfileCareer = async function (player, history) {
        const milestones = window.WTARG_DATA.milestones;
        const keys = [player.name, ...player.aliases].map(nameKey).filter(Boolean);
        const saved = milestones?.active?.find(item => keys.includes(nameKey(item.name)));
        if (!history || !milestones?.liveInputs) return saved;

        const weeks = await window.readSharedWtaSnapshot('argRankingWeeks');
        if (saved && !recentHistoryRows.length && !weeks?.players?.length) return saved;
        // The saved career summaries cover active players. Older profiles use the same event scoring.
        const today = madridToday.format(new Date());
        const results = collectMilestones(history, milestones.liveInputs, { ranks: weeks?.players });
        const result = keys.map(key => results.get(key)).find(Boolean);
        return careerPoints(result || { name: player.name, rows: [] }, today);
    };

    let version = '', pending = null, lastRead = 0;
    function viewingFirsts() {
        return _currentTabName === 'player' && !document.getElementById('profile-firsts').hidden;
    }

    window.refreshMilestones = async function refreshMilestones() {
        const basis = window.WTARG_DATA.milestones?.liveInputs;
        if (!basis || !viewingFirsts() || document.visibilityState === 'hidden') return;
        if (!pending || Date.now() - lastRead >= 120000) {
            lastRead = Date.now();
            pending = Promise.all([loadMatchHistory(), ...['rankings', 'argRankingWeeks', 'itfProfiles']
                .map(resource => window.readSharedWtaSnapshot?.(resource))]).catch(() => null);
        }
        const snapshot = await pending;
        if (!snapshot || !viewingFirsts()) return;
        const [history, rankings, rankingWeeks, details] = snapshot;
        const today = madridToday.format(new Date());
        const ranks = [...(rankingWeeks?.players || []), ...(rankings?.rows || []).filter(row => row.country === 'ARG')
            .map(row => ({ ...row, first: rankings.date, last: rankings.date }))];
        const next = JSON.stringify([today, recentHistoryRows, ranks, details?.profiles]);
        if (next === version) return;
        const results = collectMilestones(history, basis, { ranks, profiles: details?.profiles });
        window.WTARG_DATA.milestones.historical = historicalFirsts(results, today);
        _milestonesRenderHistorical();
        version = next;
    };
})();
