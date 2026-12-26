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
    const { results } = await db.prepare(`SELECT scope, payload_json FROM wta_snapshots
        WHERE kind=? AND scope>? AND expires_at>? ORDER BY scope LIMIT ?`)
        .bind(KINDS[source], key, now, PAGE_SIZE + 1).all();
    const draws = results.slice(0, PAGE_SIZE).flatMap(({ scope, payload_json }) =>
        drawPlayers(source, scope, JSON.parse(payload_json)));
    const page = { draws, next: results.length > PAGE_SIZE ? results[PAGE_SIZE - 1].scope : null };
    try {
        page.unregisteredIds = await unregisteredDrawIds(db, source, draws);
    } catch (error) {
        console.warn("The draw-ID shadow comparison could not read the accepted player index.", error.name);
    }
    return page;
}
