/* Point scenarios share the same counted-result rules as Points Breakdown. */
(function (global) {
    'use strict';
    const cache = new Map();
    let cachedHistory = null, cachedRecent = null;
    const labels = {QR1: 'Qualifying round 1', QR2: 'Qualifying round 2', QR3: 'Qualifying round 3',
        R128: 'Round of 128', R64: 'Round of 64', R32: 'Round of 32', R16: 'Round of 16',
        QF: 'Quarterfinal', SF: 'Semifinal', F: 'Final', W: 'Title'};
    const rounds = ['QR1', 'QR2', 'QR3', 'R128', 'R64', 'R32', 'R16', 'QF', 'SF', 'F', 'W'];
    const day = (value) => String(value || '').slice(0, 10);
    const date = (value) => new Date(day(value) + 'T00:00:00Z');
    const addDays = (value, days) => {
        const result = date(value);
        result.setUTCDate(result.getUTCDate() + days);
        return result.toISOString().slice(0, 10);
    };
    function pointTable(event) {
        const data = global.WTARG_DATA || {};
        const rows = data.pointsDistribution || [];
        const sizes = [...(data.itfDrawSizes || []), ...(data.wtaDrawSizes || [])];
        const known = sizes.find(row => row.date === event.startDate &&
            ((row.tournamentId && String(row.tournamentId) === String(event.tournamentId || event.sourceId)) ||
            row.tournamentName === event.name));
        const level = event.level;
        const description = (event.liveSizes ? event.pointsDescription : known?.description) || event.pointsDescription ||
            (typeof _rtgs_categoryToDesc !== 'undefined' ? _rtgs_categoryToDesc[level] : null);
        const sizeMatch = String(description || '').match(/(\d+)M/);
        const standardSize = typeof _rtgs_categoryDrawSize !== 'undefined' ? _rtgs_categoryDrawSize[level] : null;
        const size = event.liveSizes?.main || known?.mainDrawSize || event.drawSize || Number(sizeMatch?.[1]) || standardSize || 32;
        const firstRound = size > 64 ? 'R128' : size > 32 ? 'R64' : 'R32';
        return {row: rows.find(row => row.Description === description), firstRound};
    }
    function routeFor(event, route) {
        return event.currentProgress?.route || route || event.assumedRoute || 'MAIN';
    }
    function finishes(event, route) {
        const {row, firstRound} = pointTable(event);
        if (!row) return [];
        const progress = event.currentProgress;
        const qualifying = routeFor(event, route) === 'QUAL';
        const bonus = qualifying ? Number(row[progress?.qualifyingRound || 'QLFR']) || 0 : 0;
        return rounds.filter(key => (qualifying || !key.startsWith('QR')) &&
            (key === firstRound || (qualifying && key === 'QR1') ||
                (row[key] !== null && row[key] !== undefined && row[key] !== '')))
            .map(key => ({value: key, label: labels[key],
                points: (qualifying && key === firstRound ? 0 : Number(row[key]) || 0) +
                    (key.startsWith('QR') ? 0 : bonus)}))
            .filter(option => !progress || (progress.completed ? option.value === progress.round
                : rounds.indexOf(option.value) >= rounds.indexOf(progress.round)));
    }
    function pointDate(event) {
        if (!event.endDate) return '';
        const end = date(event.endDate);
        const daysToMonday = end.getUTCDay() === 0 ? 1 : 8 - end.getUTCDay();
        return addDays(event.endDate, daysToMonday + (['W15', 'W35'].includes(event.level) ? 7 : 0));
    }
    function breakdown(playerKey, horizon) {
        const history = _rtgsHistoryRows();
        const recent = typeof recentHistoryRows !== 'undefined' ? recentHistoryRows : null;
        if (cachedHistory !== history || cachedRecent !== recent) {
            cachedHistory = history;
            cachedRecent = recent;
            cache.clear();
        }
        const key = playerKey + '|' + horizon;
        if (!cache.has(key)) cache.set(key, _rtgsComputeBreakdown(playerKey, horizon));
        return cache.get(key);
    }
    function sameEvent(result, event) {
        const name = (value) => String(value || '').normalize('NFD').replace(/[\u0300-\u036f]/g, '')
            .toUpperCase().replace(/[^A-Z0-9]/g, '');
        const distance = Math.abs(date(result.date) - date(event.startDate)) / 86400000;
        const tournamentId = event.tournamentId || (event.source === 'WTA' ? event.sourceId : '');
        if (tournamentId && result.tournamentId) {
            return distance <= 21 && String(result.tournamentId) === String(tournamentId);
        }
        return distance <= 7 && name(result.tournament) === name(event.name);
    }
    function resultFor(event, finish, route, points) {
        const numberedRounds = ['R128', 'R64', 'R32', 'R16'];
        const roundNumber = numberedRounds.indexOf(finish) - numberedRounds.indexOf(pointTable(event).firstRound);
        const roundLabel = ['1st', '2nd', '3rd', '4th'][roundNumber] || finish;
        return {date: event.startDate, tournament: event.name, _plannerId: event.id,
            displayName: event.displayName || event.name, matchType: event.source,
            tournamentId: event.tournamentId || event.sourceId || event.id, category: event.level,
            isGS: event.level === 'GS', bestMainRound: finish.startsWith('QR') ? '' : finish,
            roundDisplay: roundLabel + (routeFor(event, route) === 'QUAL' && !finish.startsWith('QR')
                ? ' + ' + (event.currentProgress?.qualifyingRound || 'QLFR') : ''),
            dropDate: addDays(pointDate(event), 364), points};
    }
    function scheduleScenario(playerName, selections, horizon) {
        const asOf = global.WTARG_DATA.planner?.asOf || new Date().toISOString().slice(0, 10);
        const lastPublication = selections.map(item => pointDate(item.event)).filter(Boolean).sort().pop() || asOf;
        horizon = day(horizon || lastPublication);
        const publicationCutoff = horizon;
        const warnings = [];
        const player = (global.WTARG_DATA.planner?.players || []).find(p => p.name === playerName);
        const playerKey = _rtgsArchive?.rankingAwards?.has(player?.id) ? player.id : playerName.toUpperCase();
        const recorded = breakdown(playerKey, horizon);
        let results = [...recorded.countable, ...recorded.nonCountable];
        const currentTotal = breakdown(playerKey, asOf).totalPoints;
        const officialPoints = Number.isFinite(player?.points) ? player.points : null;
        const reconciliationGap = officialPoints === null ? null : currentTotal - officialPoints;
        const events = new Map([...(global.WTARG_DATA.planner?.events || []), ...selections.map(item => item.event)]
            .map(event => [event.id, event]));
        for (const event of events.values()) {
            const progress = event.currentProgress || event.progress?.[player?.id];
            if (!progress || progress.played === false) continue;
            const effectiveDate = pointDate(event);
            if (!effectiveDate || effectiveDate > publicationCutoff || addDays(effectiveDate, 364) <= horizon) continue;
            const current = {...event, assumedRoute: progress.route, currentProgress: progress};
            const option = finishes(current, progress.route).find(option => option.value === progress.round);
            if (!option) continue;
            const existing = results.filter(result => sameEvent(result, event));
            if (existing.some(result => result.points >= option.points)) continue;
            results = results.filter(result => !existing.includes(result));
            results.push(resultFor(current, progress.round, progress.route, option.points));
        }
        const original = _rtgsSelectCountable(results);
        let gross = 0;
        const hypothetical = [];
        const acceptedEvents = [];
        const unique = new Set();
        for (const item of selections) {
            const {finish, route} = item;
            const event = {...item.event, currentProgress: item.event.currentProgress || item.event.progress?.[player?.id]};
            if (unique.has(event.id)) continue;
            unique.add(event.id);
            const option = finishes(event, route).find(option => option.value === finish);
            if (!option) { warnings.push('Point table unavailable for a selected result.'); continue; }
            const effectiveDate = pointDate(event);
            if (!effectiveDate || effectiveDate > publicationCutoff) {
                warnings.push('A selected result is not published by the target date.');
                continue;
            }
            if (addDays(effectiveDate, 364) <= horizon) {
                warnings.push('A selected result has expired by the target date.');
                continue;
            }
            gross += option.points;
            acceptedEvents.push(event);
            hypothetical.push({...resultFor(event, finish, route, option.points), _planner: true});
        }
        const retained = results.filter(result => !acceptedEvents.some(event => sameEvent(result, event)));
        hypothetical.sort((a, b) => a.date.localeCompare(b.date));
        const total = _rtgsSelectCountable([...retained, ...hypothetical]);
        const replaced = original.countable.filter(result => !total.countable.includes(result));
        const replacementsByEvent = {};
        const replacedBy = new Map();
        const prefix = [];
        let previous = original;
        for (const planned of hypothetical) {
            prefix.push(planned);
            const chosen = acceptedEvents.filter(event => prefix.some(item => item._plannerId === event.id));
            const ledger = results.filter(result => !chosen.some(event => sameEvent(result, event)));
            const step = _rtgsSelectCountable([...ledger, ...prefix]);
            const removed = previous.countable.filter(result => !step.countable.includes(result));
            for (const result of removed) replacedBy.set(result, planned);
            const plannedEvent = acceptedEvents.find(event => event.id === planned._plannerId);
            for (const result of results.filter(result => sameEvent(result, plannedEvent))) {
                replacedBy.set(result, planned);
            }
            replacementsByEvent[planned._plannerId] = removed.flatMap(result =>
                result._planner ? replacementsByEvent[result._plannerId] || [] : [result]);
            for (const result of removed) {
                if (result._planner) replacementsByEvent[result._plannerId] = [];
            }
            previous = step;
        }
        const assigned = new Set();
        for (const id of Object.keys(replacementsByEvent)) {
            replacementsByEvent[id] = replacementsByEvent[id].filter(result => {
                if (!replaced.includes(result) || assigned.has(result)) return false;
                assigned.add(result);
                return true;
            });
        }
        const nonCountable = [...new Set([...total.nonCountable, ...results.filter(result => !retained.includes(result))])];
        const projectedBreakdown = {
            countable: total.countable.map(result => ({...result})),
            nonCountable: nonCountable.map(result => {
                let replacement = replacedBy.get(result);
                while (replacement && replacedBy.has(replacement)) replacement = replacedBy.get(replacement);
                return {...result, replacedBy: replacement};
            }).sort((a, b) => b.points - a.points),
            totalPoints: total.totalPoints
        };
        return {gross, gain: total.totalPoints - original.totalPoints, total: total.totalPoints,
            baseline: original.totalPoints, currentTotal, officialPoints, reconciliationGap,
            breakdown: projectedBreakdown,
            replaced, replacementsByEvent, horizon, effectiveDate: lastPublication, warnings: [...new Set(warnings)]};
    }
    global.plannerPointFinishes = finishes;
    global.plannerPointDate = pointDate;
    global.plannerScheduleScenario = scheduleScenario;
    global.plannerPointScenario = function (playerName, event, finish, horizon, otherEvents = []) {
        return scheduleScenario(playerName, [...otherEvents, {event, finish, route: event.assumedRoute}], horizon);
    };
})(window);
