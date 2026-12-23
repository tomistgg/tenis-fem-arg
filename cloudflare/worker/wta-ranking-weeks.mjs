import { addDays, monday } from "./entry-utils.mjs";
import { rankingArchiveWeek } from "./wtarg-ranking-assets.mjs";

export const RANKING_WEEK = "wtarg:wta_ranking_week";
const madridDate = new Intl.DateTimeFormat("en-CA", { timeZone: "Europe/Madrid",
    year: "numeric", month: "2-digit", day: "2-digit" });
export const madridRankingWeek = now => monday(madridDate.format(new Date(now)));
const playerId = value => /^[1-9]\d{0,14}$/.test(value);

// Published merges retain historical player rows after moving their provider IDs.
export const activePlayerAlias = `((a.player_key NOT GLOB 'itf:*' AND a.player_key NOT GLOB 'wta:*')
    OR EXISTS (SELECT 1 FROM wtarg_player_ids id WHERE id.player_key=a.player_key AND id.is_primary=1
        AND (a.player_key NOT GLOB 'itf:*' OR id.source='itf')))`;

export async function readPublishedRankingWeek(db, week) {
    const row = await db.prepare(`SELECT payload_json FROM wta_snapshots WHERE kind='rankings_public' AND scope='global'
        AND json_extract(payload_json,'$.date')=? UNION ALL
        SELECT payload_json FROM wta_snapshots WHERE kind=? AND scope=? LIMIT 1`).bind(week, RANKING_WEEK, week).first();
    const snapshot = row && JSON.parse(row.payload_json);
    return snapshot?.date === week && Array.isArray(snapshot.rows) && snapshot.rows.length ? snapshot : null;
}

export async function readRankingWeek(env, week) {
    const published = await readPublishedRankingWeek(env.ENTRY_LISTS_DB, week);
    if (published) return published;
    const rows = await rankingArchiveWeek(env, week).catch(() => null);
    return rows?.length ? { date: week, rows } : null;
}

export async function readSeedingWeek(env, eventWeek, today) {
    const current = monday(today);
    const seeding = addDays(eventWeek, -7);
    const week = seeding < current ? seeding : current;
    return await readRankingWeek(env, week) || (week === current ? readRankingWeek(env, addDays(week, -7)) : null);
}

export function projectSeeds(players, limit) {
    const candidates = players.filter(player => Number.isSafeInteger(player.seed_rank));
    candidates.sort((a, b) => a.seed_rank - b.seed_rank || a.name.localeCompare(b.name));
    for (const [index, player] of candidates.slice(0, limit).entries()) player.seed = index + 1;
}

export async function wtaIdsForItfPlayers(db, ids) {
    const requested = [...new Set(ids.filter(playerId))];
    if (!requested.length) return new Map();
    // Keep the requested IDs as the outer loop so both identity joins use point lookups.
    const { results } = await db.prepare(`SELECT requested.source_id AS itf, wta.source_id AS wta
        FROM json_each(?) ids
        CROSS JOIN wtarg_player_ids requested ON requested.source='itf' AND requested.source_id=ids.value
        CROSS JOIN wtarg_player_ids wta INDEXED BY wtarg_player_primary_id
            ON wta.player_key=requested.player_key AND wta.source='wta' AND wta.is_primary=1`)
        .bind(JSON.stringify(requested)).all();
    return new Map(results.map(row => [row.itf, row.wta]));
}
