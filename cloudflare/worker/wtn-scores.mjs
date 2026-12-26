import { addDays } from "./entry-utils.mjs";
import { calculateWtnTournamentScore } from "./tournament-strength.mjs";
import { sourceEmail, drawLabels } from "./update-email.mjs";
import { payloadBytes, requireWtargStorage, storageCharge } from "./wtarg-storage.mjs";

const KIND = "wtarg:wtn_tournament_score";
const RETRY = 6 * 60 * 60 * 1000;
const DATE = new Intl.DateTimeFormat("en-CA", {
    timeZone: "Europe/Madrid", year: "numeric", month: "2-digit", day: "2-digit",
});

async function dueRoster(db, today, now) {
    return db.prepare(`WITH rosters AS (
        SELECT t.tournament_key,t.source,t.name,t.start_date,t.end_date,t.category,t.surface,
            d.draw_code,d.roster_hash,d.payload_json,d.week_number,
            t.tournament_key || CASE WHEN d.draw_code='QS' THEN ':QS' ELSE '' END AS score_scope
        FROM wtarg_tournaments t INDEXED BY wtarg_tournaments_by_start
        CROSS JOIN wtarg_draws d ON d.tournament_key=t.tournament_key
        WHERE t.start_date BETWEEN ? AND ? AND t.source IN ('itf','wta')
        AND (d.draw_code='MDS' OR (d.draw_code='QS' AND t.source='wta'))
        AND d.week_number=0 AND d.roster_hash IS NOT NULL
        AND d.version=(SELECT max(v.version) FROM wtarg_draws v WHERE v.tournament_key=t.tournament_key
            AND v.draw_code=d.draw_code AND v.week_number=d.week_number)
    ) SELECT r.*,
        (SELECT s.source_event_key FROM wtarg_tournament_sources s WHERE s.tournament_key=r.tournament_key
         AND (instr(s.source_event_key,'https://www.wtatennis.com/tournaments/')=1
         AND substr(s.source_event_key,-12)='/player-list' OR substr(s.source_event_key,1,6)='w-itf-')
         ORDER BY s.source_event_key LIMIT 1) AS source_key,
        score.payload_json AS previous
        FROM rosters r
        LEFT JOIN wta_refresh_state lease ON lease.kind=? AND lease.scope=r.score_scope
        LEFT JOIN wta_snapshots score ON score.kind=? AND score.scope=r.score_scope
        WHERE coalesce(lease.next_refresh_at,0)<=?
        AND NOT EXISTS(SELECT 1 FROM wta_snapshots WHERE kind='wtarg:delta_journal')
        AND NOT EXISTS(SELECT 1 FROM wtarg_tournament_metrics m WHERE m.tournament_key=r.tournament_key
            AND m.draw_code=r.draw_code AND m.week_number=r.week_number AND m.metric='wtn_gm'
            AND m.frozen=1 AND m.roster_hash=r.roster_hash)
        AND NOT (coalesce(json_extract(score.payload_json,'$.status'),'')='complete'
            AND json_extract(score.payload_json,'$.rosterHash')=r.roster_hash)
        ORDER BY lease.next_refresh_at,r.start_date,r.score_scope LIMIT 1`)
        .bind(addDays(today, -21), today, KIND, KIND, now).first();
}

export async function scheduledWtnScores(env, { now = Date.now() } = {}) {
    const db = env.ENTRY_LISTS_DB;
    if (!db || env.WTARG_WTN_SCORES_ENABLED !== "true") return false;
    const today = DATE.format(now);
    const job = await dueRoster(db, today, now);
    if (!job) return false;
    const accepted = await db.prepare(`INSERT INTO wta_refresh_state(kind,scope,next_refresh_at)
        SELECT ?,?,? WHERE NOT EXISTS(SELECT 1 FROM wta_snapshots WHERE kind='wtarg:admin_lock' AND scope='global')
        ON CONFLICT(kind,scope) DO UPDATE SET next_refresh_at=excluded.next_refresh_at
        WHERE wta_refresh_state.next_refresh_at<=? RETURNING scope`)
        .bind(KIND, job.score_scope, now + RETRY, now).first();
    if (!accepted || !job.source_key) return false;

    const draw = JSON.parse(job.payload_json).draw;
    const players = draw?.players;
    const size = Number(draw?.draw_size);
    const qualifying = job.draw_code === "QS";
    if (!Array.isArray(players) || !players.length || !Array.isArray(draw.byes || []) ||
        !Number.isSafeInteger(size) || size < (qualifying ? 2 : 8) || size > 128) return false;
    const slots = [...players.map(player => Number(player.pos)), ...(draw.byes || []).map(Number)];
    if (new Set(slots).size !== size || slots.length !== size ||
        slots.some(pos => !Number.isInteger(pos) || pos < 1 || pos > size)) return false;

    const { results } = await db.prepare(`SELECT e.row_key,e.status,e.name,e.source_player_id,coalesce(
        CASE WHEN e.status='observed' AND e.observed_on<=? THEN e.value END,
        (SELECT p.value FROM wtarg_player_wtn p WHERE p.player_key=e.player_key AND p.source='itf'
            AND p.observed_on BETWEEN ? AND ? AND p.value IS NOT NULL
            ORDER BY p.observed_on DESC,p.source_player_id LIMIT 1),
        (SELECT p.value FROM wtarg_player_wtn p WHERE ?='itf' AND p.source='itf'
            AND p.source_player_id=e.source_player_id AND p.observed_on BETWEEN ? AND ?)) AS value
        FROM wtarg_draw_wtn e WHERE e.tournament_key=? AND e.draw_code=? AND e.week_number=? AND e.roster_hash=?
        LIMIT 129`).bind(today, addDays(today, -5), today, job.source, addDays(today, -5), today,
        job.tournament_key, job.draw_code, job.week_number, job.roster_hash).all();
    if (results.length !== players.length || results.some(row => row.status === "qualifier")) return false;
    const bySlot = new Map(results.map(row => [row.row_key, row.value]));
    if (players.some(player => !bySlot.has(`slot:${player.pos}`))) return false;
    const score = calculateWtnTournamentScore(players.map(player => bySlot.get(`slot:${player.pos}`)), 0);
    if (!score?.wtn_gm) return false;
    const previous = job.previous ? JSON.parse(job.previous) : null;
    if (previous?.rosterHash === job.roster_hash && previous.wtnPlayerCount > score.wtnPlayerCount) return false;
    const key = qualifying ? job.source_key + "#qualifying" : job.source_key;
    const payload = JSON.stringify({ key, name: job.name, level: job.category, surface: job.surface,
        startDate: job.start_date, year: job.start_date.slice(0, 4), draw: qualifying ? "Q" : "MD", gm: score.wtn_gm,
        playerCount: score.playerCount, wtnPlayerCount: score.wtnPlayerCount, status: score.status,
        drawSize: size, rosterHash: job.roster_hash });
    if (payload === job.previous) return false;
    const storage = await requireWtargStorage(db, env,
        storageCharge(Math.max(0, payloadBytes(payload) - payloadBytes(job.previous || ""))));
    const save = db.prepare(`INSERT INTO wta_snapshots(kind,scope,payload_json,fetched_at)
        SELECT ?,?,?,? WHERE NOT EXISTS(SELECT 1 FROM wta_snapshots WHERE kind='wtarg:admin_lock' AND scope='global')
        ON CONFLICT(kind,scope) DO UPDATE SET payload_json=excluded.payload_json,fetched_at=excluded.fetched_at
        WHERE wta_snapshots.payload_json IS NOT excluded.payload_json`)
        .bind(KIND, job.score_scope, payload, new Date(now).toISOString());
    const statements = [save];
    if (score.status === "pending" && (!job.end_date || job.end_date >= today)) {
        const missing = results.filter(row => row.value === null).map(row => ({
            name: row.name, itf_id: row.source_player_id?.startsWith("800") ? row.source_player_id : "",
        }));
        const event = { action: "missing-singles-wtn", key: job.source_key, type: job.draw_code,
            rosterHash: job.roster_hash, players: missing,
            text: `Missing singles WTN in ${job.name} (${drawLabels[job.draw_code]}). ${missing.map(p => p.name).join("; ")}.` };
        // A later score can improve coverage for the same roster. Keep the original alert and its receipt.
        const guard = `EXISTS(SELECT 1 FROM wta_snapshots WHERE kind=? AND scope=? AND payload_json=?)
            AND NOT EXISTS(SELECT 1 FROM wta_snapshots WHERE kind='wtarg:delta_journal')
            AND NOT EXISTS(SELECT 1 FROM wta_snapshots WHERE kind IN ('wtarg:update_email_pending','wtarg:update_email_sent')
                AND scope GLOB 'draw-wtn-*' AND json_extract(payload_json,'$.events[0].key')=?
                AND json_extract(payload_json,'$.events[0].type')=? AND json_extract(payload_json,'$.events[0].rosterHash')=?)`;
        const email = sourceEmail(env, "draw-wtn-" + crypto.randomUUID(), "WTARG singles WTN", [event], now, guard,
            [KIND, job.score_scope, payload, job.source_key, job.draw_code, job.roster_hash]);
        if (email && storageCharge(email.bytes) <= storage.limitBytes - storage.projectedBytes) {
            statements.push(email.statement);
        }
    }
    const [result] = statements.length > 1 ? await db.batch(statements) : [await save.run()];
    return result.meta.changes === 1;
}

export async function wtnScoreResponse(env, year, headers) {
    if (env.WTARG_WTN_SCORES_ENABLED !== "true") return Response.json({ snapshot: null }, { headers });
    const { results } = await env.ENTRY_LISTS_DB.prepare(`SELECT s.payload_json,
        CASE WHEN t.source='wta' THEN (SELECT nullif(trim(json_extract(d.payload_json,'$.meta.name')),'')
            FROM wtarg_draws d WHERE d.tournament_key=t.tournament_key AND d.week_number=0
            AND d.draw_code=CASE WHEN s.scope=t.tournament_key THEN 'MDS' ELSE 'QS' END
            AND json_extract(d.payload_json,'$.meta.name') IS NOT NULL ORDER BY d.version DESC LIMIT 1)
        END AS draw_name,
        (SELECT json_object('gm',m.value,'wtnPlayerCount',m.covered_count,'status',m.status)
            FROM wtarg_tournament_metrics m WHERE m.tournament_key=t.tournament_key AND m.week_number=0
            AND m.draw_code=CASE WHEN s.scope=t.tournament_key THEN 'MDS' ELSE 'QS' END
            AND m.metric='wtn_gm' AND m.frozen=1 AND m.roster_hash=json_extract(s.payload_json,'$.rosterHash')
            ORDER BY m.version DESC LIMIT 1) AS frozen_score FROM wtarg_tournaments t
        JOIN wta_snapshots s ON s.kind=? AND s.scope IN (t.tournament_key, t.tournament_key || ':QS')
        WHERE t.start_date>=? AND t.start_date<? ORDER BY t.start_date,s.scope LIMIT 1000`)
        .bind(KIND, `${year}-01-01`, `${Number(year) + 1}-01-01`).all();
    return Response.json({ snapshot: { rows: results.map(({ payload_json, draw_name, frozen_score }) => {
        const score = JSON.parse(payload_json);
        if (draw_name) score.name = draw_name;
        if (frozen_score) Object.assign(score, JSON.parse(frozen_score));
        return score;
    }) } }, { headers });
}
