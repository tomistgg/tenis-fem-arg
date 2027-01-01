            const rankingMadridDay = new Intl.DateTimeFormat('en-CA', {
                timeZone: 'Europe/Madrid', year: 'numeric', month: '2-digit', day: '2-digit'
            });
            const rankingOrdinals = ['1st Round', '2nd Round', '3rd Round', '4th Round', '5th Round'];
            const rankingMandatory1000 = [..._rtgs_mandatory1000Names, ..._rtgs_optional1000Names];
            const rankingDelayed = ['W15', 'W35'];
            let rankingProjectionMetadata, rankingProjectionInputs;
            const rankingProjectionName = value => String(value || '').normalize('NFD').replace(/\p{M}/gu, '')
                .toLowerCase().replace(/[^\p{L}\p{N}]+/gu, ' ').trim();

            function rankingMainDrawWeek(start) {
                return _rtgs_monday(_rtgsShiftDays(start, 1));
            }

            function rankingQualifyingWeek(start) {
                return _rtgsShiftDays(rankingMainDrawWeek(start), -7);
            }

            function rankingTwoWeekEvents() {
                return (window.WTARG_DATA.planner?.events || [])
                    .filter(event => ['Grand Slam', 'GS', 'WTA 1000'].includes(event.level)
                        && Date.parse(event.endDate) - Date.parse(event.startDate) >= 7 * 86400000);
            }

            function rankingCalendarFreezes(events = rankingTwoWeekEvents()) {
                return new Set(events.map(event => _rtgsShiftDays(rankingMainDrawWeek(event.startDate), 7)));
            }

            function rankingPublicationMonday(end, category, midweeks) {
                let monday = _rtgsShiftDays(_rtgs_monday(end), rankingDelayed.includes(category) ? 14 : 7);
                while (midweeks.has(monday)) monday = _rtgsShiftDays(monday, 7);
                return monday;
            }

            function rankingProjectionDates(officialDate, today = rankingMadridDay.format(new Date())) {
                const week = _rtgs_monday(today);
                const events = rankingTwoWeekEvents();
                const midweeks = rankingCalendarFreezes(events);
                const nextMonday = _rtgsShiftDays(week, 7);
                // On Monday, keep projecting that day's update until the new ranking arrives.
                let live = officialDate < week ? week : _rtgsShiftDays(_rtgs_monday(officialDate), 7);
                while (midweeks.has(live)) live = _rtgsShiftDays(live, 7);
                const future = Array.from({length: 52}, (_, index) => _rtgsShiftDays(live, (index + 1) * 7))
                    .filter(date => !midweeks.has(date));
                const notices = events.filter(event => event.level !== 'WTA 1000' && rankingQualifyingWeek(event.startDate) === week)
                    .map(event => {
                        const name = event.name.replace(/^Grand Slam\s+/i, '');
                        const date = rankingPublicationMonday(event.endDate, event.level, midweeks);
                        return `Points earned from ${name} Qualifying are added when the Main Draw is over on the ranking of ${date}.`;
                    });
                if (events.some(event => rankingMainDrawWeek(event.startDate) <= week && week <= _rtgs_monday(event.endDate))) {
                    notices.push(`Next ranking update is ${live} because of a 2-week event that freezes the rankings.`);
                }
                return {today, week, live, future, notices, firstFreezeWeek: midweeks.has(nextMonday)};
            }

            function rankingEditionId(event) {
                if (event.type === 'ITF') return event.key;
                return `wta:${event.id}:${event.start.slice(0, 4)}`;
            }

            function rankingDrawEditionId(key) {
                const wta = /\/tournaments\/(\d+)\/[^/]+\/(\d{4})\/player-list$/.exec(key);
                return wta ? `wta:${wta[1]}:${wta[2]}` : `itf:${key}`;
            }

            function rankingUniqueIndex() {
                const index = new Map();
                return {
                    get: key => index.get(key),
                    add(key, value) {
                        if (key) index.set(key, !index.has(key) || index.get(key) === value ? value : null);
                    }
                };
            }

            function rankingDrawPlayer(lookup, raw) {
                const [last, given] = String(raw.name || '').split(/,\s*/, 2);
                const name = given ? `${given} ${last}` : last;
                const country = raw.country || '';
                const resolved = lookup.ids.get(String(raw.itf_id || raw.wta_id || raw.id || ''))
                    || lookup.names.get(`${country}:${rankingProjectionName(name)}`)
                    || lookup.names.get(rankingProjectionName(name));
                if (resolved) return resolved;
                const id = raw.wta_id || raw.itf_id;
                if (!id || !name || !country || name.includes('/')) return null;
                const source = raw.wta_id ? 'wta' : 'itf';
                const player = {key: `${source}:${id}`, country,
                    name: getDisplayNameForIdentity(source, id, name), wtaIds: raw.wta_id ? [id] : []};
                lookup.players.set(player.key, player);
                lookup.ids.add(String(id), player);
                for (const displayName of new Set([name, player.name])) {
                    lookup.liveNames.add(`${country}:${rankingProjectionName(displayName)}`, player);
                }
                return player;
            }

            function rankingDrawRows(event, type, draw, live, lookup, pending, today) {
                const qualifying = type === 'QS';
                const slots = Number(draw.draw_size);
                const rounds = Number(draw.num_rounds) || Math.ceil(Math.log2(slots));
                if (!Number.isInteger(rounds) || rounds < 1 || rounds > 8) return [];
                const players = draw.players.filter(player => Number.isInteger(player.pos) && player.pos > 0);
                const translateRound = number => qualifying ? 'QR' + number
                    : number === rounds ? 'Final' : number === rounds - 1 ? 'Semi-finals'
                    : number === rounds - 2 ? 'Quarter-finals' : rankingOrdinals[number - 1];
                const matches = draw.matches || [];
                const byes = new Set(draw.byes || []);
                const entries = new Map(players.map(raw => [raw, rankingDrawPlayer(lookup, raw)]));
                const nodes = new Map();
                for (const match of matches) nodes.set(`${match.round}:${match.match_num}`, match);
                const rows = [];
                for (const raw of players) {
                    const player = entries.get(raw);
                    if (!player) continue;
                    const entry = raw.entry === 'Q' ? 'Q' : raw.entry === 'LL' ? 'LL'
                        : !qualifying && event.type === 'WTA' ? (raw.entry ? 'DIRECT' : 'UNMARKED') : '';
                    const progress = {event, entry, qualifying, reached: 0, played: false, done: false,
                        rounds, translateRound};
                    for (let number = 1; number <= rounds; number++) {
                        progress.number = number;
                        if (number === 1 && byes.has(raw.pos % 2 ? raw.pos + 1 : raw.pos - 1)) continue;
                        const slot = Math.floor((raw.pos - 1) / 2 ** number);
                        const match = nodes.get(`${number}:${slot}`);
                        const candidate = live.find(row => (row.round === number && row.slot === slot)
                            || row.node === 2 ** (rounds - number) + slot);
                        const group = players.filter(row => Math.floor((row.pos - 1) / 2 ** number) === slot);
                        const find = value => group.filter(row => String(row.itf_id || row.wta_id || '') === value ||
                            isMatchWinner(row.name, value));
                        const liveWinner = candidate && find(candidate.winner);
                        const liveLoser = candidate && find(candidate.loser);
                        const winner = liveWinner?.length === 1 && liveLoser?.length === 1 ? liveWinner[0]
                            : match && getWinnerPlayer(match, group);
                        const score = winner === liveWinner?.[0] && liveLoser?.length === 1 ? candidate.score : match?.score;
                        if (!winner || !score) break;
                        const parsed = parseScore(score.toUpperCase());
                        if (!parsed.walkover && !parsed.retired && parsed.sets.filter(set =>
                            set.w >= 6 && set.w - set.l >= 2 || set.w === 7 && set.l === 6).length < 2) break;
                        if (winner !== raw && liveLoser?.length === 1 && liveLoser[0] !== raw) break;
                        const won = winner === raw;
                        const walkover = parsed.walkover;
                        rows.push({player: player.key, round: translateRound(number), qualifying, won, walkover, entry});
                        progress.reached = number;
                        progress.played ||= !walkover;
                        if (!won || number === rounds) {
                            progress.done = true;
                            progress.qualified = qualifying && won;
                            break;
                        }
                    }
                    const key = `${player.key}|${event.key}`;
                    if (!pending.has(key) || !qualifying) pending.set(key, {player, ...progress});
                }
                return rows.map(row => rankingMatchRow(event, row, today));
            }

            function rankingMatchRow(event, {player, qualifying, round, won, walkover = false, entry}, date) {
                return {MATCH_TYPE: event.type, TOURNAMENT: event.name, TOURNAMENT_ID: event.id, DATE: date,
                    CATEGORY: event.category, DRAW: qualifying ? 'Q' : 'M', ROUND: round, _archiveEvent: event,
                    _winnerKey: won ? player : '', _loserKey: won ? '' : player, _walkover: walkover, _entry: entry};
            }

            function rankingAddRecordedProgress(input, week, today) {
                for (const player of _rtgsArchive.players) {
                    for (const [index, draw, day, round, winner, , walkover] of player.matches) {
                        const event = _rtgsArchive.events[index];
                        if (event.id === '2084' || event.end < week || day > today) continue;
                        const qualifying = draw === 'Q';
                        const start = qualifying && event.type === 'GS' ? rankingQualifyingWeek(event.start) : event.start;
                        if (start > today) continue;
                        const key = `${player.key}|${event.key}`;
                        const rounds = qualifying ? (event.qual > 32 ? 3 : event.qual > 8 ? 2 : 1)
                            : Math.ceil(Math.log2(event.main || _rtgs_categoryDrawSize[event.category] || 32));
                        const sequence = qualifying ? Array.from({length: rounds}, (_, index) => 'QR' + (index + 1))
                            : [...rankingOrdinals.slice(0, rounds - 3), 'Quarter-finals', 'Semi-finals', 'Final'];
                        const number = sequence.indexOf(round.replace('Quarter Finals', 'Quarter-finals')) + 1;
                        const won = _rtgsArchive.players[winner] === player;
                        const previous = input.progress.get(key);
                        if (!previous || (!qualifying && previous.qualifying) ||
                            (qualifying === previous.qualifying && number >= previous.reached)) {
                            input.progress.set(key, {player, event, qualifying, reached: number,
                                played: !walkover || previous?.played, number: won ? number + 1 : number,
                                done: !number || !won || number === rounds || event.end < today,
                                qualified: qualifying && won && number === rounds, rounds,
                                translateRound: value => sequence[value - 1]});
                        }
                    }
                }
            }

            async function rankingLoadProjectionInputs(week, today) {
                const [itf, wta, calendarSnapshot] = await Promise.all([
                    window.readLiveDrawCatalogue('itf', {forRankings: true}), window.readLiveDrawCatalogue('wta'),
                    window.readSharedWtaSnapshot('calendar')
                ]);
                const events = new Map(_rtgsArchive.events.map(event => [rankingEditionId(event), event]));
                const published = new Map([...(itf || []), ...(wta || [])].map(event => [event.key, event]));
                const plannerEvents = new Map((window.WTARG_DATA.planner?.events || []).map(event =>
                    [event.source === 'ITF' ? `itf:${event.sourceId}` : event.id, event]));
                const tournaments = new Map();
                for (const [id, event] of [
                    ...Object.entries(window.WTARG_DATA.schedule?.events || {}).map(([key, event]) =>
                        [rankingDrawEditionId(key), event]),
                    ...plannerEvents,
                    ...[...published].map(([key, event]) => [rankingDrawEditionId(key), event])
                ]) {
                    const saved = tournaments.get(id);
                    tournaments.set(id, {country: event.country || saved?.country, surface: event.surface || saved?.surface});
                }
                const input = {events, tournaments, calendar: calendarSnapshot?.items || [], progress: new Map(),
                    drawProgress: new Map(), matches: new Map(),
                    players: new Map(_rtgsArchive.players.map(player => [player.key, player])),
                    ids: rankingUniqueIndex(), names: rankingUniqueIndex(), liveNames: rankingUniqueIndex()};
                for (const player of input.players.values()) {
                    for (const id of [...player.wtaIds, ...(player.itfIds || [])]) input.ids.add(String(id), player);
                    for (const name of [player.name, ...(player.aliases || [])]) {
                        const folded = rankingProjectionName(name);
                        input.names.add(folded, player);
                        input.names.add(`${player.country}:${folded}`, player);
                    }
                }
                const data = window.WTARG_DATA.draws || {};
                const keys = new Set([...Object.keys(data), ...[...published.values()].flatMap(event =>
                    event.types.map(type => `${event.key}|${type}`))]);
                const loads = [];
                for (const item of keys) {
                    const [key, type] = item.split('|');
                    if (!['MDS', 'QS'].includes(type)) continue;
                    const id = rankingDrawEditionId(key);
                    const info = published.get(key);
                    if (info?.grouped && !id.startsWith('wta:2084:')) continue;
                    const calendar = plannerEvents.get(id);
                    const existing = events.get(id);
                    const name = existing?.name || calendar?.displayName || calendar?.name || info?.name;
                    const level = existing?.category || calendar?.level || info?.level || /^W\d+\b/.exec(name || '')?.[0];
                    const category = level === 'Grand Slam' ? 'GS' : level;
                    const start = category === 'GS'
                        ? calendar?.startDate || existing?.start || info?.start_date
                        : info?.start_date || calendar?.startDate || existing?.start;
                    const end = category === 'GS'
                        ? calendar?.endDate || existing?.end || info?.end_date
                        : info?.end_date || calendar?.endDate || existing?.end;
                    if (!category || !name || !start || !end) continue;
                    // Published singles draws can be visible before their ranking week begins.
                    const eventWeek = id.startsWith('wta:2084:') ? _rtgs_monday(end) : rankingMainDrawWeek(start);
                    const drawWeek = category === 'GS' && type === 'QS' ? rankingQualifyingWeek(start) : eventWeek;
                    if (drawWeek > _rtgsShiftDays(week, 7) ||
                        end < (rankingDelayed.includes(category) ? _rtgsShiftDays(week, -7) : week)) continue;
                    const event = existing || events.get(id) || {key: id, name, category, start, end,
                        type: category === 'GS' ? 'GS' : id.startsWith('itf:') ? 'ITF' : 'WTA',
                        id: String(calendar?.tournamentId || calendar?.sourceId || id.split(':')[1]),
                        week: eventWeek,
                        liveCup: info?.grouped, main: calendar?.drawSize};
                    events.set(id, event);
                    loads.push({event, type, saved: data[item], key, info});
                }
                const snapshots = await Promise.all(loads.map(({key, type, info}) =>
                    window.readLiveDrawResults(key, type, Boolean(info && key.startsWith('http')), {forRankings: true})));
                for (const [index, {event, type, saved}] of loads.entries()) {
                    const snapshot = snapshots[index];
                    const draw = snapshot?.draw || saved;
                    if (!draw?.players?.length) continue;
                    const size = draw.draw_size - (draw.byes?.length || 0);
                    const field = type === 'QS' ? 'qual' : 'main';
                    if (size > 0 && !event[field]) event[field] = size;
                }
                for (const [index, {event, type, saved}] of loads.entries()) {
                    const snapshot = snapshots[index];
                    const draw = snapshot?.draw || saved;
                    if (!draw?.players?.length) continue;
                    if (event.id === '2084') {
                        rankingCupProgress(event, draw, input);
                        continue;
                    }
                    const rows = rankingDrawRows(event, type, draw, snapshot?.matches || [], input, input.drawProgress, today);
                    for (const row of rows) {
                        const player = row._winnerKey || row._loserKey;
                        const original = input.players.get(player);
                        if (original?.matches?.some(([index, draw, , round, winner]) => index === event.index
                            && draw === row.DRAW && round === row.ROUND
                            && (_rtgsArchive.players[winner] === original) === Boolean(row._winnerKey))) continue;
                        if (!input.matches.has(player)) input.matches.set(player, []);
                        input.matches.get(player).push(row);
                    }
                }
                rankingAddRecordedProgress(input, week, today);
                for (const [key, progress] of input.drawProgress) {
                    const recorded = input.progress.get(key);
                    if (!recorded || !progress.qualifying && recorded.qualifying ||
                        progress.qualifying === recorded.qualifying && progress.reached >= recorded.reached) {
                        input.progress.set(key, progress);
                    }
                }
                for (const [key, progress] of input.progress) {
                    if (!progress.qualified || progress.event.end < today) continue;
                    if (progress.event.type === 'GS' && progress.event.start > today) continue;
                    const size = progress.event.main || _rtgs_categoryDrawSize[progress.event.category] || 32;
                    input.progress.set(key, {...progress, entry: 'Q', qualifying: false, number: 1,
                        done: false, rounds: Math.ceil(Math.log2(size)), translateRound: () => '1st Round'});
                }
                return input;
            }

            function rankingResultDates(events, calendar = []) {
                const dates = new Map();
                const all = [...events];
                const midweeks = rankingCalendarFreezes();
                for (const event of all.filter(event => event.twoWeek
                    || (event.type === 'GS' || event.category === 'WTA 1000')
                    && Date.parse(event.end) - Date.parse(event.start) >= 7 * 86400000)) {
                    midweeks.add(_rtgsShiftDays(event.week, 7));
                }
                for (const event of all) {
                    const publish = rankingPublicationMonday(event.end, event.category, midweeks);
                    let drop = event.id === '2084' ? _rtgsUnitedCupDropDate(event) : _rtgsShiftDays(publish, 364);
                    if (event.category === 'Finals') {
                        const nextFinals = calendar.find(row => row.level === 'Finals'
                            && Number(row.year) === Number(event.start.slice(0, 4)) + 1);
                        const lastTourEnd = nextFinals && calendar
                            .filter(row => ['WTA 250', 'WTA 500', 'WTA 1000'].includes(row.level)
                                && row.year === nextFinals.year && row.endDate < nextFinals.startDate)
                            .map(row => row.endDate).sort().at(-1);
                        if (lastTourEnd) drop = _rtgsShiftDays(_rtgs_monday(lastTourEnd), 7);
                    }
                    while (midweeks.has(drop)) drop = _rtgsShiftDays(drop, 7);
                    dates.set(event.key, {publish, drop});
                }
                return dates;
            }

            function rankingCupProgress(event, draw, input) {
                // Completed results already belong to the shared points ledger. Only scheduled
                // singles remain here, and a group loss does not eliminate a player.
                const rounds = ['Round Robin', 'Quarter-finals', 'Semi-finals', 'Final'];
                const upcoming = new Map();
                for (const [label, first, second, score, live] of draw.extra || []) {
                    if (score && !live) continue;
                    const round = label.startsWith('Group ') ? 'Round Robin' :
                        {Quarterfinals: 'Quarter-finals', Semifinals: 'Semi-finals', Final: 'Final'}[label];
                    if (!round) continue;
                    for (const id of [first, second]) {
                        if (!upcoming.has(id)) upcoming.set(id, []);
                        upcoming.get(id).push(round);
                    }
                }
                for (const raw of draw.players) {
                    const pending = upcoming.get(raw.pos);
                    if (!pending) continue;
                    const player = rankingDrawPlayer(input, raw);
                    if (!player) continue;
                    const number = rounds.indexOf(pending[0]) + 1;
                    const cupRounds = [...pending, ...rounds.slice(number)];
                    input.progress.set(`${player.key}|${event.key}`, {player, event, number, cupRounds,
                        translateRound: () => pending[0], done: false});
                }
            }

            function rankingPointsScenario(player, progress, final, today) {
                const {event, qualifying, translateRound, number, entry} = progress;
                if (progress.cupRounds) {
                    const rounds = final ? progress.cupRounds : progress.cupRounds.slice(0, 1);
                    return rounds.map(round => rankingMatchRow(event, {player: player.key, round, won: true}, today));
                }
                const rows = [];
                const win = (round, qualifying) => rows.push(rankingMatchRow(event,
                    {player: player.key, round, qualifying, won: true, entry: qualifying ? entry
                        : progress.qualifying ? 'Q' : entry}, today));
                if (final && qualifying) win('QR' + progress.rounds, true);
                if (final) win('Final', false);
                else win(translateRound(number), qualifying);
                return rows;
            }

            function rankingTieData(ledger) {
                const results = [...ledger.countable, ...ledger.nonCountable]
                    .filter(row => row.points > 0 || row.commitmentZero || row.playedMainMatch || row.playedQualMatches);
                const majors = results.filter(row => row.isGS || row.wtaFinals ||
                    row.category === 'WTA 1000' && rankingMandatory1000.some(name => row.tournament.includes(name)));
                const tour = results.filter(row => ['GS', 'WTA'].includes(row.matchType));
                const total = rows => rows.reduce((sum, result) => sum + result.points, 0);
                return [total(majors), total(tour), -results.length, ...results.map(row => row.points).sort((a, b) => b - a)];
            }

            function rankingCompareTies(a, b) {
                for (let index = 0; index < Math.max(a.length, b.length); index++) {
                    const difference = (b[index] || 0) - (a[index] || 0);
                    if (difference) return difference;
                }
                return 0;
            }

            function rankingBuildProjection(official, officialDate, target, days, input, metadata, live) {
                const dates = rankingResultDates(input.events.values(), input.calendar);
                const officialPlayers = new Map();
                for (const row of official) {
                    const folded = rankingProjectionName(row.n);
                    const player = input.ids.get(row.id) || input.names.get(`${row.c}:${folded}`)
                        || input.liveNames?.get(`${row.c}:${folded}`) || input.names.get(folded);
                    if (!player || officialPlayers.has(player.key)) {
                        officialPlayers.set(`rank:${row.r}:${row.n}`, row);
                    } else {
                        officialPlayers.set(player.key, row);
                    }
                }
                const progressByPlayer = new Map();
                for (const progress of input.progress.values()) {
                    if (!progressByPlayer.has(progress.player.key)) progressByPlayer.set(progress.player.key, []);
                    progressByPlayer.get(progress.player.key).push(progress);
                }
                const output = [];
                for (const key of new Set([...officialPlayers.keys(), ...input.players.keys()])) {
                    const row = officialPlayers.get(key);
                    const officialPts = row?.pts || 0;
                    const player = input.players.get(key);
                    const events = progressByPlayer.get(key) || [];
                    const matches = input.matches.get(key) || [];
                    const adjustments = metadata.adjustments[key] || player?.wtaIds
                        .map(id => metadata.adjustments[`wta:${id}`]).find(Boolean);
                    const recorded = (at, asOf, matches) =>
                        _rtgsComputeBreakdown(key, at, undefined, {asOf, matches, dates, adjustments});
                    const baseline = recorded(officialDate, officialDate, []);
                    const ledger = recorded(target, days.today, matches);
                    const eligible = result => result.totalPoints >= 10
                        || [...result.countable, ...result.nonCountable].filter(row => row.points > 0).length >= 3;
                    const carried = target < _rtgsShiftDays(officialDate, 364) ? officialPts - baseline.totalPoints : 0;
                    const pts = Math.max(0, ledger.totalPoints + carried);
                    if (!pts || !row && (!eligible(ledger) || eligible(baseline)) ||
                        row && !eligible(ledger) && carried <= 0) continue;
                    const dropping = baseline.countable.filter(result => result.dropDate <= target)
                        .reduce((sum, result) => sum + result.points, 0);
                    const expired = -Math.min(officialPts, dropping) || 0;
                    const gain = live ? pts - officialPts : null;
                    const name = player?.name || row.n;
                    const country = row?.c || player?.country || '';
                    const high = metadata.highs;
                    const birth = (row?.d || '').slice(0, 10);
                    const historyNames = [row?.n, player?.name, ...(player?.aliases || [])].filter(Boolean);
                    const chr = Math.min(row?.r || Infinity, ...historyNames.flatMap(name =>
                        [birth, country].filter(Boolean).map(suffix => high[`${name.toLowerCase()}|${suffix}`] ?? Infinity)));
                    const remaining = live ? events.filter(({done, number, event}) =>
                        !done && number && event.end >= days.today) : [];
                    const inWeek = event => event.week <= days.week && event.week < target;
                    const current = remaining.filter(({event}) => inWeek(event));
                    const played = events.some(({played, event}) => played && inWeek(event) && event.end >= officialDate);
                    const hasResult = player?.matches?.some(([index, , day, , , , walkover]) =>
                        !walkover && day >= officialDate && day <= days.today
                        && inWeek(_rtgsArchive.events[index]));
                    const showGain = current.length > 0 || played || hasResult || (!remaining.length && gain !== 0);
                    const slamQualifier = events.some(({qualifying, event}) =>
                        qualifying && event.type === 'GS' && rankingQualifyingWeek(event.start) === days.week);
                    const active = !slamQualifier ? current.filter(({event}) =>
                        dates.get(event.key)?.publish <= target
                        && (!rankingDelayed.includes(event.category) || days.firstFreezeWeek)) : [];
                    const totals = active
                        .map(progress => [false, true].map(final => {
                            const extra = rankingPointsScenario(player, progress, final, days.today);
                            return Math.max(pts, recorded(target, days.today, matches.concat(extra)).totalPoints + carried);
                        }));
                    output.push({n: name, c: country, key: player?.key, id: row?.id, dob: birth,
                        pts, gain: showGain ? gain : null, chr: Number.isFinite(chr) ? chr : null,
                        playing: remaining.map(({event, number, rounds, translateRound}) => {
                            const {country, surface} = input.tournaments.get(rankingEditionId(event)) || {};
                            const nextRound = translateRound(number);
                            const round = rankingOrdinals.includes(nextRound) ? `R${2 ** (rounds - number + 1)}`
                                : abbrevRound(nextRound);
                            return {name: event.name, surface, level: event.category === 'GS' ? 'Grand Slam' : event.category,
                                round, country: country || /^itf:w-itf-([a-z]{3})-/.exec(event.key)?.[1]?.toUpperCase()};
                        }),
                        next: live && totals.length ? Math.max(...totals.map(([next]) => next)) : null,
                        max: live && totals.length ? Math.max(...totals.map(([, max]) => max)) : null,
                        expired, official: row?.r || Infinity,
                        ties: rankingTieData(ledger), carried});
                }
                const tiebreak = (a, b) => rankingCompareTies(a.ties, b.ties)
                    || (a.carried || b.carried ? a.official === b.official ? 0 : a.official - b.official : 0);
                output.sort((a, b) => b.pts - a.pts || tiebreak(a, b) || a.n.localeCompare(b.n));
                output.forEach((row, index) => {
                    const previous = output[index - 1];
                    row.r = previous && row.pts === previous.pts && !tiebreak(previous, row) ? previous.r : index + 1;
                });
                return {rows: output};
            }

            function loadRankingMetadata() {
                rankingProjectionMetadata ||= fetch('data/wta-ranking-highs.json').then(response => {
                    if (!response.ok) throw new Error('The saved ranking history index is unavailable.');
                    return response.json();
                }).catch(error => {
                    rankingProjectionMetadata = null;
                    throw error;
                });
                return rankingProjectionMetadata;
            }

            async function projectRankings(official, officialDate, target, days, mode) {
                await loadRoadToGSArchive();
                if (!_rtgsArchive) throw new Error('The saved singles archive is unavailable.');
                const inputKey = days.today + '|' + Math.floor(Date.now() / 120000);
                if (rankingProjectionInputs?.key !== inputKey) {
                    rankingProjectionInputs = {key: inputKey, promise: rankingLoadProjectionInputs(days.week, days.today)};
                }
                const [input, metadata] = await Promise.all([rankingProjectionInputs.promise, loadRankingMetadata()]);
                return rankingBuildProjection(official, officialDate, target, days, input, metadata, mode === 'live');
            }
