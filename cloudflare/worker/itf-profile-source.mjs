import { fetchItfData } from "./itf-calendar-entries.mjs";
import { reserveItf } from "./itf-draw-source.mjs";
import { LIVE_HISTORY } from "./wtarg-live-history.mjs";

const KIND = "wtarg:itf_profile";
const DAY = 86400000;
const madrid = new Intl.DateTimeFormat("en-CA", { timeZone: "Europe/Madrid",
    year: "numeric", month: "2-digit", day: "2-digit", hour: "2-digit", hourCycle: "h23" });
const iso = now => new Date(now).toISOString();
const isId = value => /^800\d{1,12}$/.test(value);

async function findPlayer(db, now) {
    return db.prepare(`WITH candidates(id,name) AS (
        SELECT i.source_id, coalesce(nullif(p.presentation_name,''),p.display_name)
        FROM wtarg_player_ids i JOIN wtarg_players p ON p.player_key=i.player_key
        WHERE i.source='itf' AND i.is_primary=1 AND p.country='ARG' AND EXISTS (
            SELECT 1 FROM wtarg_match_participants s INDEXED BY wtarg_matches_by_participant
            JOIN wtarg_matches m ON m.source=s.source AND m.source_match_key=s.source_match_key
            WHERE s.player_key=p.player_key AND m.discipline='S' AND m.played_on>='2014-01-01')
        UNION
        SELECT json_extract(m.value,'$._winnerId'),json_extract(m.value,'$._winnerName')
        FROM wta_snapshots h,json_each(h.payload_json,'$.rows') m
        WHERE h.kind=? AND h.scope>=? AND json_extract(m.value,'$.MATCH_TYPE')='ITF'
        AND json_extract(m.value,'$._winnerCountry')='ARG'
        UNION
        SELECT json_extract(m.value,'$._loserId'),json_extract(m.value,'$._loserName')
        FROM wta_snapshots h,json_each(h.payload_json,'$.rows') m
        WHERE h.kind=? AND h.scope>=? AND json_extract(m.value,'$.MATCH_TYPE')='ITF'
        AND json_extract(m.value,'$._loserCountry')='ARG'
    )
    SELECT c.id,c.name,json_extract(n.payload_json,'$.failures') AS failures
    FROM candidates c
    LEFT JOIN wtarg_source_state s ON s.source='itf_player_details' AND s.scope=c.id
    LEFT JOIN wta_snapshots n ON n.kind=? AND n.scope=c.id
    WHERE c.id GLOB '800[0-9]*' AND c.id NOT GLOB '*[^0-9]*'
    AND (s.payload_json IS NULL OR (json_extract(s.payload_json,'$.profile.fetchStatus')='unavailable'
        AND coalesce(json_extract(s.payload_json,'$.profile.retryAfter'),'')<=?))
    AND (n.payload_json IS NULL OR json_extract(n.payload_json,'$.retryAt')<=?)
    ORDER BY n.fetched_at,c.id LIMIT 1`).bind(LIVE_HISTORY, iso(now - 45 * DAY).slice(0, 10),
        LIVE_HISTORY, iso(now - 45 * DAY).slice(0, 10), KIND, iso(now), iso(now)).first();
}

export async function scheduledItfProfiles(env, { now = Date.now(), fetcher = fetch } = {}) {
    const db = env.ENTRY_LISTS_DB;
    if (!db || env.WTARG_ITF_PROFILES_ENABLED !== "true" || !madrid.format(now).endsWith("02")) return;
    if (await db.prepare("SELECT 1 FROM wta_snapshots WHERE kind='wtarg:admin_lock' AND scope='global'").first()) return;
    if (await db.prepare("SELECT 1 FROM wta_snapshots WHERE kind=? AND scope='paused' AND expires_at>?")
        .bind(KIND, now).first()) return;
    const player = await findPlayer(db, now);
    if (!player || !isId(player.id)) return;
    const reservation = await reserveItf(db, now);
    if (!reservation) return;
    const url = new URL("https://www.world.tennis/tennis/api/PlayerApi/GetHeadToHeadPlayerDetails");
    url.search = new URLSearchParams({ circuitCode: "WT", playerId: player.id });
    let profile;
    try {
        const data = await fetchItfData(db, fetcher, now, url);
        if (!data || Array.isArray(data) || String(data.playerId || "") !== player.id) throw new Error("Invalid ITF profile identity.");
        const year = Number(data.birthYear);
        profile = { birthYear: Number.isInteger(year) && year >= 1900 && year < Number(iso(now).slice(0, 4)) ? year : null,
            name: String(data.FullName || player.name).trim().slice(0, 100),
            playHand: String(data.playHand || "").trim().slice(0, 30), backHandStyle: String(data.backHandStyle || "").trim().slice(0, 30) };
    } catch (error) {
        const failures = (player.failures || 0) + 1;
        profile = { failures, retryAt: iso(now + Math.min(7, 2 ** Math.min(failures - 1, 3)) * DAY), error: error.message };
        if (error.blocked) await db.prepare(`INSERT INTO wta_snapshots(kind,scope,payload_json,fetched_at,expires_at) VALUES(?,'paused','{}',?,?)
            ON CONFLICT(kind,scope) DO UPDATE SET fetched_at=excluded.fetched_at,expires_at=excluded.expires_at`)
            .bind(KIND, iso(now), now + 60 * 60000).run();
    }
    await db.prepare(`INSERT INTO wta_snapshots(kind,scope,payload_json,fetched_at) VALUES(?,?,?,?)
        ON CONFLICT(kind,scope) DO UPDATE SET payload_json=excluded.payload_json,fetched_at=excluded.fetched_at
        WHERE wta_snapshots.fetched_at<excluded.fetched_at`)
        .bind(KIND, player.id, JSON.stringify(profile), iso(now)).run();
    return reservation.not_before;
}

export async function itfProfileResponse(env, headers) {
    const db = env.ENTRY_LISTS_DB;
    if (!db) return Response.json({ snapshot: null }, { headers });
    const { results } = await db.prepare(`SELECT scope AS id,json_extract(payload_json,'$.profile.birthYear') AS year,
        coalesce(json_extract(payload_json,'$.profile.displayName'),json_extract(payload_json,'$.profile.fullName')) AS name
        FROM wtarg_source_state WHERE source='itf_player_details'
        AND CAST(json_extract(payload_json,'$.profile.birthYear') AS INTEGER) BETWEEN 1900 AND 2100
        UNION ALL
        SELECT scope,json_extract(payload_json,'$.birthYear'),json_extract(payload_json,'$.name')
        FROM wta_snapshots WHERE kind=? AND json_type(payload_json,'$.birthYear')='integer' LIMIT 1000`)
        .bind(KIND).all();
    const profiles = Object.fromEntries(results.filter(row => isId(row.id)).map(row => [row.id, { year: Number(row.year), name: row.name }]));
    return Response.json({ snapshot: { schema_version: 1, profiles } }, { headers });
}
