// The original schedule, ranking and cup tables arrive as HTML fragments before live updates.
function linkSavedPlayerNames() {
    for (const cell of document.querySelectorAll('#schedule-table td.col-name')) {
        const name = cell.querySelector('.desktop-only')?.textContent || cell.textContent;
        linkPlayerNode(cell, name, {country: 'ARG'});
    }
    for (const cell of document.querySelectorAll('#rankings-body .ranking-player')) {
        const row = cell.parentElement;
        linkPlayerNode(cell, cell.textContent.trim(), {source: 'wta', country: row.dataset.country,
            dob: row.cells[3]?.textContent.trim()});
    }
    for (const cell of document.querySelectorAll('.bjkc-series-table tbody td:first-child, .bjkc-series-table tbody td:last-child')) {
        const names = cell.textContent.split('/').map(name => name.trim());
        const separator = cell.querySelector('.doubles-slash');
        const lineBreak = cell.querySelector('.doubles-br');
        const identity = cell.cellIndex === 0 ? {country: 'ARG'} : {};
        cell.innerHTML = names.map(name => playerLink(name, identity)).join(
            separator && lineBreak ? separator.outerHTML + lineBreak.outerHTML : ' / ');
    }
}

linkSavedPlayerNames();

// Use the bundled flag if the external flag host is unavailable.
document.getElementById('view-player')?.addEventListener('error', event => {
    const image = event.target;
    if (image.tagName !== 'IMG') return;
    if (image.alt === 'ARG' && !image.src.endsWith('/assets/argentina.png')) {
        image.src = 'assets/argentina.png';
    } else if (image.closest('#profile-name, .profile-player-dropdown')) {
        image.remove();
    } else {
        image.replaceWith(image.alt + ' ');
    }
}, true);

function profileIdentity(params) {
    const key = params.get('id') || '';
    const name = params.get('name') || '';
    const country = params.get('country') || '';
    const dob = params.get('dob') || '';
    let [source, sourceId] = key.split(':');
    let saved = playerDirectory.resolve(name, {key, source, id: sourceId, country, dob});
    // Older team roster links mislabeled WTA IDs as ITF. Require a unique name and country match.
    if (!saved && source === 'itf' && name && country) {
        const candidate = playerDirectory.resolve(name, {country, dob});
        if (candidate?.country === country && candidate.wta_id === sourceId) {
            saved = candidate;
            source = 'wta';
        }
    }
    const id = saved?.player_key || key;
    const wtaId = saved?.wta_id || (source === 'wta' ? sourceId : '');
    const itfId = saved?.itf_id || (source === 'itf' ? sourceId : '');
    const archiveKey = id || roadToGSArchiveSelection(name, country);
    const archive = _rtgsArchivePlayers.get(archiveKey) || _rtgsArchive?.players.find(player =>
        player.wtaIds.includes(wtaId) || player.itfIds.includes(itfId));
    const display = saved?.presentation_name || saved?.display_name || archive?.name || name;
    if (!display) return null;
    return {
        key: id || archive?.key, canonicalKey: saved?.player_key, name: display,
        country: saved?.country || archive?.country || country,
        dob: saved?.dob || dob, archive,
        wtaId: wtaId || archive?.wtaIds[0], itfId: itfId || archive?.itfIds[0],
        aliases: [saved?.wta_name, saved?.itf_name, ...(saved?.aliases || []), ...(archive?.aliases || [])],
    };
}

function profileMatchesPlayer(player, name, identity) {
    const {source, id} = identity;
    // The points archive can link provider IDs that have separate directory entries.
    if (id && player.archive?.[source + 'Ids']?.includes(String(id))) return true;
    const saved = playerDirectory.resolve(name, identity);
    if (saved && player.canonicalKey) return saved.player_key === player.canonicalKey;
    if (id && player[source + 'Id']) return String(id) === player[source + 'Id'];
    if (player.dob && identity.dob && player.dob !== identity.dob) return false;
    if (!identity.dob && player.country && identity.country && player.country !== identity.country) return false;
    return [player.name, ...player.aliases].some(alias => alias && playerDirectory.fold(alias) === playerDirectory.fold(name));
}

function profileMatchKey(type, event, name, date, round, opponent) {
    // The points archive uses WTA IDs for Slams and the United Cup. Historical results
    // use ITF IDs for those events and sometimes zero-pad the other WTA IDs.
    const tournament = type === 'GS' || name === 'United Cup' ? name : String(event).replace(/^0+/, '');
    const key = playerDirectory.resolve(opponent.name, opponent)?.player_key;
    const other = (key && roadToGSArchiveSelection(key)) || key || playerDirectory.fold(opponent.name);
    return [tournament, date.slice(0, 4), round, other].join('|');
}

function profileMatches(player, history) {
    const matches = [];
    const recorded = new Map();
    const events = new Map();
    for (const row of history) {
        if (isDoublesHistoryRow(row) || !row.DATE || !row._winnerName || !row._loserName) continue;
        const type = getRowMatchType(row);
        const eventKey = [type, row.TOURNAMENT_ID, row.DATE.slice(0, 4)].join(':');
        if (row.SURFACE && row.TOURNAMENT_COUNTRY && !events.has(eventKey)) events.set(eventKey, row);
        const participant = side => ({
            name: row[side + 'Name'], country: row[side + 'Country'], id: row[side + 'Id'],
            source: historyPlayerSource(row, side),
        });
        const winner = participant('_winner');
        const loser = participant('_loser');
        const won = profileMatchesPlayer(player, winner.name, winner);
        if (!won && !profileMatchesPlayer(player, loser.name, loser)) continue;
        const opponent = won ? loser : winner;
        const round = displayRound(row.ROUND, row.TOURNAMENT_ID, row.DATE, row.TOURNAMENT, row.CATEGORY, type, row.DRAW);
        const match = {...row, _profileWon: won};
        matches.push(match);
        recorded.set(profileMatchKey(type, row.TOURNAMENT_ID, row.TOURNAMENT, row.DATE, round, opponent), match);
    }

    // Keep the dated history result when both feeds cover a match.
    for (const [index, draw, date, round, winner, loser, walkover, details] of player.archive?.matches || []) {
        const event = _rtgsArchive.events[index];
        const won = _rtgsArchive.players[winner] === player.archive;
        const opponent = _rtgsArchive.players[won ? loser : winner];
        const label = displayRound(round, event.id, date, event.name, event.category, event.type, draw);
        const saved = recorded.get(profileMatchKey(event.type, event.id, event.name, date, label, opponent));
        const tournament = events.get([event.type, event.id, date.slice(0, 4)].join(':'));
        const [playedOn, score, winnerEntry, winnerSeed, loserEntry, loserSeed, winnerRank, loserRank] = details || [];
        const victor = _rtgsArchive.players[winner];
        const defeated = _rtgsArchive.players[loser];
        const source = event.type === 'ITF' ? 'itfIds' : 'wtaIds';
        const match = {
            DATE: playedOn || date, TOURNAMENT: event.name, TOURNAMENT_ID: event.id, ROUND: round,
            MATCH_TYPE: event.type, CATEGORY: event.category, DRAW: draw,
            SURFACE: tournament?.SURFACE || event.surface,
            TOURNAMENT_COUNTRY: event.country || tournament?.TOURNAMENT_COUNTRY || event.key?.match(/^itf:w-itf-([a-z]{3})-/i)?.[1],
            _tournamentWeek: !playedOn && event.type === 'ITF' && date === event.end ? event.start : '',
            _winnerName: victor.name, _winnerCountry: victor.country, _winnerId: victor[source]?.[0],
            _winnerEntry: winnerEntry, _winnerSeed: winnerSeed, _winnerRank: winnerRank ?? event.ranks?.[winner],
            _loserName: defeated.name, _loserCountry: defeated.country, _loserId: defeated[source]?.[0],
            _loserEntry: loserEntry, _loserSeed: loserSeed, _loserRank: loserRank ?? event.ranks?.[loser],
            _resultStatusDesc: walkover ? 'Walkover' : '', SCORE: walkover ? 'W/O' : score || '—', _profileWon: won,
        };
        if (!saved) {
            matches.push(match);
            continue;
        }
        if (saved._profileWon !== won) continue;
        for (const field of ['SURFACE', 'TOURNAMENT_COUNTRY', 'SCORE', '_winnerRank', '_loserRank',
            '_winnerEntry', '_loserEntry', '_winnerSeed', '_loserSeed']) {
            if (!saved[field] || saved[field] === '-') saved[field] = match[field] || saved[field];
        }
    }
    return matches;
}

function profileSearchPlayers(rankings, historyRows) {
    const players = new Map();
    const bySource = new Map();
    function add(name, identity, aliases = []) {
        if (!name) return;
        const {key, source, id, country, dob} = identity;
        const sourceKey = key || (id && source ? source + ':' + id : '');
        if (bySource.has(sourceKey)) return bySource.get(sourceKey);
        const href = playerHref(name, identity);
        if (!href) return;
        if (!players.has(href)) {
            players.set(href, {id: href, name, country, text: name, dob, key: sourceKey, rank: 0,
                search: playerDirectory.fold([name, ...aliases, sourceKey].join(' '))});
        }
        const entry = players.get(href);
        if (sourceKey) bySource.set(sourceKey, entry);
        return entry;
    }

    for (const player of Array.isArray(playerMapping) ? playerMapping : []) {
        const name = player.presentation_name || player.display_name || player.wta_name || player.itf_name || player.bjkc_name;
        const entry = add(name, {key: player.player_key, country: player.country, dob: player.dob},
            [player.display_name, player.wta_name, player.itf_name, player.bjkc_name, ...(player.aliases || [])]);
        for (const source of ['wta', 'itf', 'bjkc']) {
            for (const id of [player[source + '_id'], ...(player['additional_' + source + '_ids'] || [])]) {
                if (id) bySource.set(source + ':' + id, entry);
            }
        }
    }
    for (const player of _rtgsArchive?.players || []) {
        const ids = [...player.wtaIds.map(id => 'wta:' + id), ...player.itfIds.map(id => 'itf:' + id)];
        const entry = ids.map(id => bySource.get(id)).find(Boolean) || add(player.name, player, player.aliases);
        for (const id of ids) {
            if (!bySource.has(id)) bySource.set(id, entry);
        }
    }
    for (const row of rankings || []) {
        const entry = add(row.n, {source: 'wta', id: row.id, country: row.c, dob: row.d});
        if (entry && row.r > 0) {
            entry.rank = Number(row.r);
            entry.country = row.c || entry.country;
        }
    }
    function addEntries(key, list) {
        const source = entryPlayerSource(key);
        for (const player of list) {
            add(player.name, {source, id: player.player_id, country: player.country});
        }
    }
    for (const [key, list] of Object.entries(tournamentData || {})) addEntries(key, list);
    for (const [key, list] of manualEntryLists) addEntries(key, list.players);
    for (const [key, draw] of Object.entries(drawsData || {})) {
        for (const player of draw.players || []) {
            for (const member of drawPlayerMembers(player)) {
                if (!member.name) continue;
                const identity = drawPlayerIdentity(member, key);
                add(identity.name, identity);
            }
        }
    }
    for (const row of historyRows || []) {
        if (isDoublesHistoryRow(row)) continue;
        for (const side of ['_winner', '_loser']) {
            const id = row[side + 'Id'];
            add(row[side + 'Name'], {source: historyPlayerSource(row, side),
                id: id === 'Unknown' ? '' : id, country: row[side + 'Country']});
        }
    }
    const labels = new Map();
    const label = player => player.name + '|' + (player.country || '');
    for (const player of players.values()) {
        const key = label(player);
        labels.set(key, (labels.get(key) || 0) + 1);
    }
    for (const player of players.values()) {
        if (player.country) player.search += ' ' + playerDirectory.fold(player.country);
        if (labels.get(label(player)) > 1) player.text += ' · ' + (player.dob || player.key);
    }
    const group = player => player.rank ? Number(player.country !== 'ARG') : 2;
    return [...players.values()].sort((a, b) =>
        group(a) - group(b) || a.rank - b.rank || a.text.localeCompare(b.text));
}

function profileFlag(country) {
    const code = country?.toUpperCase();
    return _iocToIso2[code] || _localFlags.has(code) ? countryFlag(code, false) : '';
}

const argentineHistory = {
    id: location.protocol === 'file:' ? 'app.html?id=all#player' : 'player/?id=all',
    name: 'All Argentine Players',
    country: 'ARG',
};

function profileLabel(label) {
    return window.WTARG_I18N?.translate(label) || label;
}

function loadProfileDirectory() {
    return Promise.all([
        loadMatchHistory().catch(() => null),
        window.readSharedWtaSnapshot('rankings').then(currentRankingPlayers).catch(() => []),
        loadRoadToGSArchive(),
    ]);
}

function searchProfilePlayers(players, {term, page = 1}) {
    const query = playerDirectory.fold(term);
    const terms = query ? query.split(' ') : [];
    const exact = [];
    const partial = [];
    for (const player of players) {
        if (!terms.every(term => player.search.includes(term))) continue;
        if (terms.every(term => (' ' + player.search + ' ').includes(' ' + term + ' '))) exact.push(player);
        else partial.push(player);
    }
    const results = exact.concat(partial);
    const label = profileLabel(argentineHistory.name);
    const group = playerDirectory.fold([argentineHistory.name, label, 'Argentina ARG'].join(' '));
    if (terms.every(term => group.includes(term))) results.unshift({...argentineHistory, text: label});
    const end = page * 50;
    return {results: results.slice(end - 50, end), pagination: {more: end < results.length}};
}

function initProfileSearch(directory) {
    const select = $('#profile-player-select');
    select.off('.profile');
    let players;
    select.select2({
        width: 'auto',
        dropdownParent: $('.profile-header'),
        dropdownCssClass: 'profile-player-dropdown',
        templateResult: item => {
            if (!item.name) return item.text;
            const result = $('<span class="profile-player-result" translate="no"></span>');
            if (item.id === argentineHistory.id) result.addClass('profile-argentine-history');
            result.append($('<span class="profile-result-flag"></span>').html(profileFlag(item.country)));
            return result.append(document.createTextNode(item.text));
        },
        templateSelection: item => {
            const label = item.name || item.text;
            return !item.id || item.id === argentineHistory.id ? profileLabel(label) : label;
        },
        // Search the local directory without creating thousands of option elements.
        ajax: {
            transport(params, success, failure) {
                players ||= (directory || loadProfileDirectory()).then(([historyRows, rankings]) =>
                    profileSearchPlayers(rankings, historyRows));
                let cancelled = false;
                players.then(list => {
                    if (!cancelled) success(searchProfilePlayers(list, params.data));
                }, failure);
                return {abort() { cancelled = true; }};
            },
        },
    });
    select.on('select2:open.profile', () => {
        const input = document.querySelector('.profile-player-dropdown .select2-search__field');
        input.placeholder = profileLabel('Search players');
        input.setAttribute('aria-label', input.placeholder);
        requestAnimationFrame(() => input.focus({preventScroll: true}));
    });
    select.on('select2:selecting.profile', event => {
        // Leave the heading intact when the browser restores this page from its Back cache.
        event.preventDefault();
        select.select2('close');
        const id = event.params.args.data.id;
        const target = new URL(id, document.baseURI);
        const current = new URLSearchParams(location.search);
        if (id !== argentineHistory.id && current.get('view') !== 'firsts') {
            for (const key of ['view', 'cutoff']) {
                if (current.has(key)) target.searchParams.set(key, current.get(key));
            }
        }
        if (select.val()) location.assign(target);
        else location.replace(target);
    });
    $(window).off('wtarg-language-change.profile').on('wtarg-language-change.profile', () => {
        if (select.val() && select.val() !== argentineHistory.id) return;
        select.trigger('change.select2');
        document.title = profileLabel(select[0].selectedOptions[0].text) + ' | WTARG';
    });
}

function renderProfileHeading(name, country, href) {
    const header = document.getElementById('profile-name');
    header.querySelector('.profile-flag').innerHTML = profileFlag(country);
    const select = document.getElementById('profile-player-select');
    select.replaceChildren(new Option(name, href, true, true));
    $(select).trigger('change.select2');
    document.title = (!href || href === argentineHistory.id ? profileLabel(name) : name) + ' | WTARG';
}

function renderProfileDetails(player, ranking, highs, details) {
    renderProfileHeading(player.name, player.country, playerHref(player.name, player));
    const facts = document.getElementById('profile-details');
    const bio = document.createElement('dl');
    const stats = document.createElement('dl');
    bio.className = 'profile-bio';
    stats.className = 'profile-stats';
    function fact(group, label, value) {
        if (!value || value === 'Unknown' || value === '-') return;
        const item = document.createElement('div');
        const term = document.createElement('dt');
        const description = document.createElement('dd');
        term.textContent = label;
        description.textContent = value;
        item.append(term, description);
        group.append(item);
    }
    const birth = player.dob || ranking?.d?.slice(0, 10);
    if (/^\d{4}-\d{2}-\d{2}$/.test(birth)) {
        const today = madridToday.format(new Date());
        const age = Number(today.slice(0, 4)) - Number(birth.slice(0, 4)) - Number(today.slice(5) < birth.slice(5));
        fact(bio, 'Date of Birth', birth);
        if (age > 0) fact(bio, 'Age', age);
    } else {
        fact(bio, 'Birth Year', details?.year);
    }
    const hand = {'R': 'Right-Handed', 'L': 'Left-Handed', 'Right Handed': 'Right-Handed', 'Left Handed': 'Left-Handed'};
    const backhand = {'2H': 'Two-Handed', '1H': 'One-Handed', 'Double Handed Backhand': 'Two-Handed',
        'Single Handed Backhand': 'One-Handed', 'Double Handed Both Sides': 'Two-Handed on both sides'};
    fact(bio, 'Plays', hand[details?.playHand] || details?.playHand);
    fact(bio, 'Backhand', backhand[details?.backHandStyle] || details?.backHandStyle);
    if (ranking?.r) {
        fact(stats, 'WTA Rank', '#' + ranking.r);
        fact(stats, 'WTA Points', ranking.pts);
    }
    const high = Math.min(ranking?.r || Infinity, ...[player.name, ...player.aliases].filter(Boolean).map(name =>
        highs?.[name.toLowerCase() + '|' + (birth || player.country)] ?? Infinity));
    if (Number.isFinite(high)) fact(stats, 'Career High', '#' + high);
    facts.replaceChildren();
    if (stats.childElementCount) facts.append(stats);
    if (bio.childElementCount) facts.append(bio);
}

function renderProfileHistory(selectedPlayer, matches, country = '') {
    document.querySelector('#profile-history .profile-status').textContent = '';
    document.getElementById('profile-history-results').hidden = false;
    const code = country.trim().toUpperCase();
    const summary = document.querySelector('#profile-history .history-summary-container');
    summary.classList.toggle('show-coverage', /^[A-Z]{3}$/.test(code) && code !== 'ARG');
    for (const controls of document.querySelectorAll('#history-filter-panel .filter-group, #history-filter-panel .filter-actions')) {
        controls.inert = !selectedPlayer;
    }
    profileHistoryPlayer = selectedPlayer;
    currentPlayerData = matches;
    clearHistoryFilters();
}

let profilePointsSelection = null;

async function refreshProfileCupResults(previous, recent) {
    const selection = profilePointsSelection;
    const player = selection?.player;
    if (!player?.wtaId) return;
    const ids = player.archive?.wtaIds || [player.wtaId];
    const results = rows => rows.filter(row => row.TOURNAMENT_ID === '2084' &&
        (ids.includes(row._winnerId) || ids.includes(row._loserId)));
    if (JSON.stringify(results(previous)) === JSON.stringify(results(recent))) return;
    const historyRows = await loadMatchHistory();
    if (_currentTabName !== 'player' || selection !== profilePointsSelection) return;
    player.archive ||= _rtgsArchivePlayers.get(player.key);
    currentPlayerData = profileMatches(player, historyRows);
    applyHistoryFilters();
    await renderRoadToGS(true);
}

function renderProfilePoints(player, matches, params) {
    const key = player.archive?.key || player.name.toUpperCase();
    const selection = {key, player};
    if (!player.archive) {
        selection.matches = matches.map(row => ({
            ...row, _winnerKey: row._profileWon ? key : '', _loserKey: row._profileWon ? '' : key,
        }));
    }
    profilePointsSelection = selection;
    window.setProfileSchedule(player);
    setSelectValueFromSlug(document.getElementById('roadtogs-cutoff-select'), params.get('cutoff') || 'live');
    document.querySelector('#profile-points .profile-status').textContent = '';
    document.getElementById('profile-points-results').hidden = false;
    return renderRoadToGS();
}

function showProfilePanel(view) {
    document.querySelector('.profile-tabs').hidden = !view;
    for (const button of document.querySelectorAll('.profile-tabs button')) {
        const id = button.getAttribute('aria-controls');
        const active = id === 'profile-' + view;
        button.setAttribute('aria-pressed', String(active));
        document.getElementById(id).hidden = !active;
    }
    if (view === 'firsts') {
        _milestonesRenderHistorical();
        void window.refreshMilestones();
    }
}

async function showPlayerProfile(params) {
    const view = document.getElementById('view-player');
    const request = _urlStateRestoreSeq;
    const current = () => request === _urlStateRestoreSeq && _currentTabName === 'player';
    const back = view.querySelector('.profile-back');
    back.hidden = !document.referrer || new URL(document.referrer).origin !== location.origin;
    back.onclick = () => history.back();
    const empty = !params.get('id') && !params.get('name');
    window.setProfileSchedule(null, {empty});
    profileHistoryPlayer = '';
    profilePointsSelection = null;
    document.getElementById('profile-details').replaceChildren();
    const allPlayers = params.get('id') === 'all';
    const secondary = allPlayers ? 'firsts' : 'points';
    for (const button of view.querySelectorAll('.profile-tabs button')) {
        const panel = button.getAttribute('aria-controls').slice('profile-'.length);
        button.hidden = panel !== 'history' && panel !== secondary;
        button.disabled = empty && panel !== 'history';
        button.onclick = () => {
            showProfilePanel(panel);
            syncUrlStateForTab('player');
        };
    }
    if (allPlayers) {
        const metric = document.getElementById('milestones-historical-metric');
        metric.value = params.get('metric') || 'ranked';
        if (!metric.value) metric.value = 'ranked';
    }
    showProfilePanel(!empty && params.get('view') === secondary ? secondary : 'history');
    if (empty) {
        renderProfileHeading('Select Player', '', '');
        initProfileSearch();
        renderProfileHistory('', []);
        return;
    }
    for (const status of view.querySelectorAll('.profile-status')) status.textContent = 'Loading player results…';
    if (allPlayers) {
        renderProfileHeading(argentineHistory.name, argentineHistory.country, argentineHistory.id);
    } else {
        const player = profileIdentity(params);
        if (player) renderProfileDetails(player);
    }
    const directory = loadProfileDirectory();
    initProfileSearch(directory);
    const [[historyRows, rankings], metadata, itf] = await Promise.all([
        directory,
        allPlayers ? null : loadRankingMetadata().catch(() => null),
        allPlayers ? null : window.readSharedWtaSnapshot('itfProfiles'),
    ]);
    if (!current()) return;
    if (allPlayers) {
        if (historyRows) {
            renderProfileHistory('__ALL__', historyRows.filter(row => !isDoublesHistoryRow(row)));
            if (params.get('view') !== 'firsts' && params.size > 1) applyHistoryUrlFilters(params);
        } else {
            view.querySelector('#profile-history .profile-status').textContent = 'Match history is unavailable.';
        }
        return;
    }
    const resolved = profileIdentity(params);
    if (!resolved) {
        showProfilePanel('');
        renderProfileHeading('Player not found', '', '');
        return;
    }
    const ranking = rankings?.find(row => profileMatchesPlayer(resolved, row.n,
        {source: 'wta', id: row.id, country: row.c, dob: row.d}));
    if (ranking?.c) resolved.country = ranking.c;
    const details = {...window.WTARG_DATA.playerDetails?.[resolved.itfId], ...itf?.profiles?.[resolved.itfId]};
    renderProfileDetails(resolved, ranking, metadata?.highs, details);
    const matches = profileMatches(resolved, historyRows || []);
    if (historyRows || matches.length) {
        renderProfileHistory(resolved.name.toUpperCase(), matches, resolved.country);
        if (params.get('view') !== 'points' && params.size > 1) applyHistoryUrlFilters(params);
    } else {
        view.querySelector('#profile-history .profile-status').textContent = 'Match history is unavailable.';
    }
    await renderProfilePoints(resolved, matches, params);
    if (!current()) return;
    if (resolved.country === 'ARG' && !ranking?.r) {
        const career = await window.getProfileCareer(resolved, historyRows);
        if (current()) renderMilestonesCareer(career);
    }
}
