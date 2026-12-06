import { payloadBytes, requireWtargStorage, storageCharge } from "./wtarg-storage.mjs";

const KIND = "wtarg:itf_drawsheet";
const FAILED = "wtarg:itf_drawsheet_failed";
const JOB = "itf_drawsheet_source";
const DAILY = "wtarg:itf_drawsheet_daily";
const SLOT = 30 * 60 * 1000;
const DAY = 24 * 60 * 60 * 1000;
const DELAY = 13000;
const BACKOFF = 60000;
const MAX_DRAW_BYTES = 500000;
const dateInMadrid = new Intl.DateTimeFormat("en-CA", { timeZone: "Europe/Madrid",
    year: "numeric", month: "2-digit", day: "2-digit" });
const iso = now => new Date(now).toISOString();
const drawKey = ({ id, code, week }) => `${id}_${code}_${week}`;

export const itfDrawSourceEnabled = env => env.WTARG_ITF_DRAW_SOURCE_ENABLED === "true";

async function recordDay(db, now, counts) {
    try {
        await db.prepare(`INSERT INTO wta_snapshots(kind,scope,payload_json,fetched_at,expires_at) VALUES(?,?,?,?,?)
            ON CONFLICT(kind,scope) DO UPDATE SET fetched_at=max(fetched_at,excluded.fetched_at),payload_json=(
                SELECT json_group_object(key,total) FROM (
                    SELECT key,sum(value) AS total FROM (
                        SELECT key,value FROM json_each(wta_snapshots.payload_json)
                        UNION ALL SELECT key,value FROM json_each(excluded.payload_json)
                    ) GROUP BY key
                )
            )`).bind(DAILY, dateInMadrid.format(new Date(now)), JSON.stringify(counts), iso(now), now + 35 * DAY).run();
    } catch {
        console.warn("ITF drawsheet daily counters could not be saved.");
    }
}

function parseDrawsheet(body) {
    const data = JSON.parse(body);
    if (!Array.isArray(data?.koGroups)) throw new Error("Missing ITF draw groups");
    if (!data.koGroups.length) return null;
    const rounds = data.koGroups.flatMap(group => {
        if (!Array.isArray(group?.rounds) || !group.rounds.length) throw new Error("Invalid ITF rounds");
        return group.rounds;
    });
    for (const round of rounds) {
        if (!Array.isArray(round?.matches) || !round.matches.every(match => match && typeof match === "object" &&
            Array.isArray(match.teams) && match.teams.every(team => team && typeof team === "object"))) {
            throw new Error("Invalid ITF matches");
        }
    }
    if (!rounds.some(round => round.matches.some(match => match.teams.some(team => team.players?.length)))) return null;
    return data;
}

async function fetchDrawsheet(job, fetcher) {
    const url = new URL("https://www.world.tennis/tennis/api/TournamentApi/GetDrawsheet");
    url.search = new URLSearchParams({ eventClassificationCode: job.code, matchTypeCode: "S", tourType: "N",
        tournamentId: job.id, weekNumber: String(job.week) });
    const response = await fetcher(url, { headers: { Accept: "application/json" }, redirect: "manual",
        signal: AbortSignal.timeout(15000), cache: "no-store" });
    if (response.status >= 300 && response.status < 400) return { outcome: "redirects" };
    if ([403, 429].includes(response.status)) return { blocked: true, outcome: `http_${response.status}` };
    if (!response.ok) return { outcome: "other_http_errors" };
    if (!response.body) return { outcome: "invalid_payloads" };
    const reader = response.body.getReader(), chunks = [];
    let length = 0;
    while (true) {
        const { done, value } = await reader.read();
        if (done) break;
        length += value.length;
        if (length > MAX_DRAW_BYTES) { await reader.cancel(); return { outcome: "invalid_payloads" }; }
        chunks.push(value);
    }
    const raw = new Uint8Array(length);
    let offset = 0;
    for (const chunk of chunks) { raw.set(chunk, offset); offset += chunk.length; }
    try {
        const text = new TextDecoder("utf-8", { fatal: true }).decode(raw).trim();
        if (text.startsWith("<")) return { blocked: true, outcome: "html_blocks" };
        const data = parseDrawsheet(text);
        return data ? { data, outcome: "valid_draws" } : { outcome: "unpublished_draws" };
    } catch {
        return { outcome: "invalid_payloads" };
    }
}

async function buildQueue(db, now) {
    const localDate = dateInMadrid.format(new Date(now));
    const date = Date.parse(localDate + "T00:00:00Z");
    const weekday = (new Date(date).getUTCDay() + 6) % 7;
    const from = iso(date - (weekday <= 1 ? 7 : 0) * DAY).slice(0, 10);
    const next = iso(date + 2 * DAY).slice(0, 10);
    const { results } = await db.prepare(`SELECT t.tournament_key, t.start_date, s.event_id,
        EXISTS(SELECT 1 FROM json_each(t.payload_json,'$.catalog_records')
            WHERE instr(lower(json_extract(value,'$.category')),'multi-week')>0) AS multi_week,
        EXISTS(SELECT 1 FROM wtarg_draws d WHERE d.tournament_key=t.tournament_key AND d.draw_code='MDS' AND d.is_complete=1)
            AS main_complete,
        EXISTS(SELECT 1 FROM wtarg_draws d WHERE d.tournament_key=t.tournament_key AND d.draw_code='QS' AND d.is_complete=1)
            AS qual_complete
        FROM wtarg_tournaments t INDEXED BY wtarg_tournaments_by_start
        CROSS JOIN wtarg_tournament_sources s INDEXED BY wtarg_tournament_source_lookup ON s.tournament_key=t.tournament_key
        WHERE t.source='itf' AND s.source='itf' AND s.source_event_key GLOB 'w-itf-*'
        AND s.event_id IS NOT NULL AND t.start_date<=? AND COALESCE(t.end_date,t.start_date)>=?
        AND t.start_date>=? AND instr(lower(t.name),'cancel')=0
        AND NOT EXISTS(SELECT 1 FROM wtarg_entry_lists l WHERE l.tournament_key=t.tournament_key
            AND l.source='itf' AND l.is_complete=1 AND l.discipline='S' AND l.is_open=1
            AND EXISTS(SELECT 1 FROM wtarg_entries e WHERE e.list_key=l.list_key AND e.list_version=l.version)
            AND NOT EXISTS(SELECT 1 FROM wtarg_entries e WHERE e.list_key=l.list_key AND e.list_version=l.version
                AND upper(e.country) IN ('ARG','')))
        ORDER BY t.start_date, s.event_id LIMIT 160`).bind(next, from, iso(date - 21 * DAY).slice(0, 10)).all();
    const queue = new Map();
    for (const event of results) {
        if (!/^\d{1,15}$/.test(event.event_id) || event.main_complete) continue;
        const weeks = event.multi_week ? [1, 2] : [0];
        for (const week of weeks) for (const code of (event.qual_complete ? ["M"] : ["Q", "M"])) {
            const job = { id: event.event_id, code, week };
            queue.set(drawKey(job), job);
        }
    }
    return [...queue.values()];
}

async function reserveItf(db, now) {
    return db.prepare(`INSERT INTO wtarg_source_state(source,scope,not_before,last_checked_at)
        VALUES('wtarg:pace','itf',?,?) ON CONFLICT(source,scope) DO UPDATE
        SET not_before=excluded.not_before,last_checked_at=excluded.last_checked_at
        WHERE not_before<=? AND backoff_until<=? AND (last_checked_at IS NULL OR last_checked_at<=?)
        RETURNING not_before`).bind(now + DELAY, iso(now), now, now, iso(now - DELAY)).first();
}

export async function scheduledItfDrawSource(env, { now = Date.now(), fetcher = fetch, clock = Date.now,
    wait = delay => new Promise(resolve => setTimeout(resolve, delay)) } = {}) {
    const db = env.ENTRY_LISTS_DB;
    if (!db || !itfDrawSourceEnabled(env)) return;
    const slot = Math.floor((now - SLOT / 2) / SLOT) * SLOT + SLOT / 2;
    const state = await db.prepare("SELECT job_json,next_refresh_at,lease_until FROM wta_refresh_state " +
        "WHERE kind=? AND scope='global'").bind(JOB).first();
    if (!state && now - slot >= 60000) return;
    if (state?.lease_until > now || (!state?.job_json && state?.next_refresh_at > now)) return;
    if (await db.prepare("SELECT 1 FROM wta_snapshots WHERE kind='wtarg:admin_lock' AND scope='global'").first()) return;
    const token = crypto.randomUUID();
    const lease = await db.prepare(`INSERT INTO wta_refresh_state(kind,scope,lease_token,lease_until,job_expires_at)
        VALUES(?,'global',?,?,?) ON CONFLICT(kind,scope) DO UPDATE SET lease_token=excluded.lease_token,
        lease_until=excluded.lease_until,job_expires_at=excluded.job_expires_at
        WHERE lease_until<=? AND (job_json IS NOT NULL OR next_refresh_at<=?)
        RETURNING job_json,next_refresh_at`).bind(JOB, token, now + 90000, now + 2 * SLOT, now, now).first();
    if (!lease) return;
    let queue;
    try {
        if (lease.job_json && lease.next_refresh_at >= slot - SLOT) {
            queue = JSON.parse(lease.job_json);
        } else {
            queue = await buildQueue(db, now);
            await recordDay(db, now, { slots_started: 1, draws_queued: queue.length });
        }
        const remainingTicks = Math.ceil((slot + SLOT - now) / 60000);
        const steps = queue.length > remainingTicks ? 2 : 1;
        let started = now;
        for (let step = 0; step < steps && queue.length; step++) {
            if (step) {
                await wait(Math.max(0, started + DELAY - clock()));
                started = clock();
                if (started >= slot + SLOT) return;
            }
            if (!await reserveItf(db, started)) return;
            if (await collectDrawsheet(db, env, queue, fetcher, started)) return;
        }
    } finally {
        if (queue) await db.prepare("UPDATE wta_refresh_state SET job_json=?,next_refresh_at=?,lease_token=NULL,lease_until=0,error=NULL " +
            "WHERE kind=? AND scope='global' AND lease_token=?")
            .bind(queue.length ? JSON.stringify(queue) : null, slot + SLOT, JOB, token).run();
        else await db.prepare("UPDATE wta_refresh_state SET lease_token=NULL,lease_until=0 " +
            "WHERE kind=? AND scope='global' AND lease_token=?").bind(JOB, token).run();
    }
}

async function collectDrawsheet(db, env, queue, fetcher, now) {
    const job = queue[0], key = drawKey(job);
    let result;
    try { result = await fetchDrawsheet(job, fetcher); }
    catch (error) {
        result = { outcome: error?.name === "TimeoutError" ? "timeouts" : "network_errors" };
    }
    const counts = { requests: 1, [result.outcome]: 1 };
    if (job.retried) counts.retries = 1;
    try {
        if (result.blocked) {
            await db.prepare("UPDATE wtarg_source_state SET backoff_until=max(backoff_until,?) " +
                "WHERE source='wtarg:pace' AND scope='itf'").bind(now + BACKOFF).run();
            if (!job.retried) { job.retried = true; return true; }
        }
        if (result.data) {
            const payload = JSON.stringify(result.data);
            await requireWtargStorage(db, env, storageCharge(payloadBytes(payload)));
            const saved = await db.prepare(`INSERT INTO wta_snapshots(kind,scope,payload_json,fetched_at,expires_at) VALUES(?,?,?,?,?)
                ON CONFLICT(kind,scope) DO UPDATE SET payload_json=excluded.payload_json,
                fetched_at=excluded.fetched_at,expires_at=excluded.expires_at WHERE fetched_at<=excluded.fetched_at`)
                .bind(KIND, key, payload, iso(now), now + 14 * DAY).run();
            if (saved.meta?.changes) counts.draws_saved = 1;
            if (job.retried) counts.recovered_after_block = 1;
        } else if (result.outcome !== "unpublished_draws") {
            await db.prepare(`INSERT INTO wta_snapshots(kind,scope,payload_json,fetched_at,expires_at) VALUES(?,?,'{}',?,?)
                ON CONFLICT(kind,scope) DO UPDATE SET fetched_at=excluded.fetched_at,expires_at=excluded.expires_at`)
                .bind(FAILED, key, iso(now), now + 2 * SLOT).run();
            counts.fallback_eligible = 1;
            if (result.blocked) counts.blocked_after_retry = 1;
        }
        queue.shift();
        counts.draws_checked = 1;
        return Boolean(result.blocked);
    } catch (error) {
        counts.storage_errors = 1;
        throw error;
    } finally {
        await recordDay(db, now, counts);
    }
}

export async function readItfDrawSource(db, env, key, now) {
    if (!itfDrawSourceEnabled(env)) return { enabled: false };
    const { results } = await db.prepare("SELECT kind, payload_json, fetched_at " +
        "FROM wta_snapshots WHERE kind IN (?,?) AND scope=? AND expires_at>?")
        .bind(KIND, FAILED, key, now).all();
    const good = results.find(row => row.kind === KIND);
    const failed = results.find(row => row.kind === FAILED);
    return { enabled: true, retry: Boolean(failed && (!good || failed.fetched_at > good.fetched_at)),
        fetched_at: good?.fetched_at ?? null, data: good ? JSON.parse(good.payload_json) : null };
}
