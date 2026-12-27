const PAGE_SIZE = 8;
const KINDS = { itf: "wtarg:itf_drawsheet", wta: "wtarg:wta_bracket" };
const text = value => String(value ?? "").trim();

function itfPlayers(sheet) {
    return [...(sheet.koGroups || []), ...(sheet.rrGroups || [])].flatMap(group =>
        (group.rounds || []).flatMap(round => (round.matches || []).flatMap(match =>
            (match.teams || []).flatMap(team => (team.players || []).filter(Boolean).map(player => ({
                id: player.playerId, name: [text(player.givenName), text(player.familyName)].filter(Boolean).join(" "),
                country: player.nationality,
            }))))));
}

function playedSingles(sheet) {
    const played = new Set();
    for (const group of [...(sheet.koGroups || []), ...(sheet.rrGroups || [])]) {
        for (const round of group.rounds || []) {
            for (const match of round.matches || []) {
                const teams = match.teams || [];
                const status = match.resultStatusCode;
                if (match.MatchTypeCode && match.MatchTypeCode !== "S" || ["BYE", "WO", "DEF"].includes(status) ||
                    match.playStatusCode !== "PC" && status !== "RET" || teams.length !== 2 ||
                    teams.filter(team => team.isWinner === true).length !== 1) continue;
                const ids = teams.map(team => text(team.players?.[0]?.playerId));
                if (ids[0] === ids[1] || !ids.every(id => /^800\d{1,12}$/.test(id)) ||
                    !teams.some(team => team.scores?.some(set => set?.score > 0))) continue;
                for (const id of ids) played.add(id);
            }
        }
    }
    return [...played];
}

export function drawPlayers(source, scope, document) {
    const rosters = source === "itf" ? [[scope.split("_")[1] === "M" ? "MDS" : "QS", itfPlayers(document)]] :
        Object.entries(document.draws || {}).map(([type, draw]) => [type, draw.players.flatMap(player =>
            player.members?.length ? player.members : [{ ...player, id: player.wta_id }])]);
    return rosters.map(([type, roster]) => {
        const players = new Map();
        for (const player of roster) {
            const entry = { id: text(player.id), name: text(player.name).slice(0, 160),
                country: text(player.country).slice(0, 3) };
            if (entry.id || entry.name) players.set(JSON.stringify(entry), entry);
        }
        return { event: scope, type, players: [...players.values()] };
    });
}

export async function unregisteredDrawIds(db, source, draws) {
    const ids = [...new Set(draws.flatMap(draw => draw.players.map(player => player.id)))].filter(id =>
        /^[1-9][0-9]{0,14}$/.test(id) && (source !== "itf" || id.startsWith("800")));
    if (!ids.length) return [];
    const { results } = await db.prepare(`SELECT candidate.value AS id
        FROM json_each(?) candidate WHERE NOT EXISTS (SELECT 1 FROM wtarg_player_ids saved
            WHERE saved.source=? AND saved.source_id=candidate.value)`)
        .bind(JSON.stringify(ids), source).all();
    return results.map(row => row.id);
}

export async function drawIdentityPage(db, { source, key }, now) {
    const { results } = await db.prepare(`SELECT scope, payload_json, fetched_at FROM wta_snapshots
        WHERE kind=? AND scope>? AND expires_at>? ORDER BY scope LIMIT ?`)
        .bind(KINDS[source], key, now, PAGE_SIZE + 1).all();
    const draws = results.slice(0, PAGE_SIZE).flatMap(({ scope, payload_json, fetched_at }) => {
        const document = JSON.parse(payload_json);
        const rosters = drawPlayers(source, scope, document);
        if (source === "itf") {
            // The ITF sheet has no match date. Record when these results were available.
            rosters[0].playedIds = playedSingles(document);
            rosters[0].resultsSavedAt = fetched_at;
        }
        return rosters;
    });
    const page = { draws, next: results.length > PAGE_SIZE ? results[PAGE_SIZE - 1].scope : null };
    try {
        page.unregisteredIds = await unregisteredDrawIds(db, source, draws);
    } catch (error) {
        console.warn("The draw-ID shadow comparison could not read the accepted player index.", error.name);
    }
    return page;
}
