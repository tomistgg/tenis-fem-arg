/* Player links are ordinary URLs so a profile can be shared or opened in another tab. */
const playerDirectory = (() => {
    const byId = new Map();
    const byName = new Map();
    const fold = value => normalizeSearchText(value).replace(/[^\p{L}\p{N}]+/gu, ' ').trim();

    function register(key, player) {
        if (!key) return;
        const previous = byId.get(key);
        byId.set(key, previous === undefined || previous === player ? player : null);
    }

    for (const player of Array.isArray(playerMapping) ? playerMapping : []) {
        if (!player?.player_key) continue;
        register(player.player_key, player);
        for (const source of ['wta', 'itf', 'bjkc']) {
            for (const id of [player[source + '_id'], ...(player['additional_' + source + '_ids'] || [])]) {
                if (id) register(source + ':' + id, player);
            }
        }
        for (const name of [player.display_name, player.presentation_name, player.wta_name,
            player.itf_name, player.bjkc_name, ...(player.aliases || [])]) {
            if (!name) continue;
            const key = fold(name);
            if (!byName.has(key)) byName.set(key, new Set());
            byName.get(key).add(player);
        }
    }

    function resolve(name, {key, source, id, country, dob} = {}) {
        if (key && byId.has(key)) return byId.get(key);
        if (id && byId.has(source + ':' + id)) return byId.get(source + ':' + id);
        const candidates = byName.get(fold(name));
        if (!candidates) return null;
        const matches = [...candidates].filter(player => {
            if (id && player[source + '_id'] && !player['additional_' + source + '_ids']?.includes(String(id))) return false;
            if (dob && player.dob) return player.dob.slice(0, 10) === dob.slice(0, 10);
            return !country || country === '-' || !player.country || player.country === country;
        });
        return matches.length === 1 ? matches[0] : null;
    }

    return {resolve, fold};
})();

function isProfileName(name) {
    return Boolean(name) && !/^(?:\(.*\)|-|bye|qualifier|q|tbd|tba|unknown|vacant|winner|loser|alternate|lucky loser)$/i.test(name);
}

function playerRoute(pathname) {
    const match = /(?:^|\/)player\/([a-z0-9-]+)-(\d+)\/?$/i.exec(pathname);
    return match ? {key: 'wta:' + match[2], name: match[1].replace(/-/g, ' ')} : null;
}

function playerHref(name, identity = {}) {
    name = String(name || '').trim();
    if (!isProfileName(name)) return '';
    const player = playerDirectory.resolve(name, identity);
    const {key, source, id, country, dob} = identity;
    const fallback = key || (id && source ? source + ':' + id : '');
    const local = location.protocol === 'file:';
    const wtaId = player?.wta_id || (player?.player_key || fallback).match(/^wta:(\d+)$/)?.[1];
    if (!local && /^\d+$/.test(wtaId)) {
        const display = player?.presentation_name || player?.display_name || name;
        const slug = playerDirectory.fold(display).replace(/ø/g, 'o').match(/[a-z0-9]+/g)?.join('-');
        if (slug) return 'player/' + slug + '-' + wtaId + '/';
    }

    const params = new URLSearchParams();
    if (player) {
        params.set('id', player.player_key);
    } else {
        if (fallback) params.set('id', fallback);
        params.set('name', name);
        if (country && country !== '-') params.set('country', country);
        if (dob) params.set('dob', dob);
    }
    return (local ? 'app.html?' : 'player/?') + params + (local ? '#player' : '');
}

function playerLink(name, identity, label = escapeHtml(name)) {
    const href = playerHref(name, identity);
    return href ? `<a class="player-link" translate="no" href="${escapeHtml(href)}">${label}</a>` : label;
}

function linkPlayerNode(node, name, identity) {
    const href = playerHref(name, identity);
    if (!href || node.querySelector('a')) return;
    const link = document.createElement('a');
    link.className = 'player-link';
    link.translate = false;
    link.href = href;
    link.append(...node.childNodes);
    node.append(link);
}

function setSelectedProfileLink(select, name, identity) {
    const container = select?.parentElement;
    if (!container) return;
    let link = container.querySelector('.selected-profile-link');
    const href = playerHref(name, identity);
    if (!href) {
        link?.remove();
        return;
    }
    if (!link) {
        link = document.createElement('a');
        link.className = 'selected-profile-link';
        link.textContent = 'View profile';
        container.append(link);
    }
    link.href = href;
}
