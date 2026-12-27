import { payloadBytes, requireWtargStorage, storageCharge, wtargStorage } from "./wtarg-storage.mjs";
import { itfDrawRoster } from "./itf-draw-roster.mjs";
import { attemptHour, attemptStatements, auditItfFetch, itfBlockReason, ITF_ATTEMPTS, ITF_LOG_RETENTION } from "./itf-request-audit.mjs";
import { changedHistory, itfHistoryEvents } from "./wtarg-live-history.mjs";
import { drawAlert, drawScoreAlerts, itfDrawFailureEmail, matchAlerts, sourceEmail } from "./update-email.mjs";

const KIND = "wtarg:itf_drawsheet";
const FAILED = "wtarg:itf_drawsheet_failed";
export const ITF_DRAW_INDEX = "wtarg:itf_draw_index";
export const ITF_LIVE_CALENDAR = "wtarg:itf_calendar_live";
export const ITF_EVENT_ID = "wtarg:itf_event_id";
export const ITF_RANKING_LOOKBACK_DAYS = 14;
const JOB = "itf_drawsheet_source";
const DAILY = "wtarg:itf_drawsheet_daily";
const SLOT = 30 * 60 * 1000;
const HOUR = 60 * 60 * 1000;
const DAY = 24 * 60 * 60 * 1000;
const DRAW_RETENTION = (ITF_RANKING_LOOKBACK_DAYS + 2) * DAY;
export const ITF_REQUEST_GAP = 13000;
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
            )`).bind(DAILY, dateInMadrid.format(new Date(now)), JSON.stringify(counts), iso(now), now + ITF_LOG_RETENTION).run();
    } catch {
        console.warn("ITF drawsheet daily counters could not be saved.");
    }
}

async function lastDrawChecks(db, now, scopes) {
    // Failure alerts need older confirmations, including the other draw from the same week.
    const stamp = iso(now), cutoff = iso(now - (scopes ? 3 : 1) * HOUR);
    const filter = scopes ? "good.scope IN (?,?)" : "(good.fetched_at>? OR confirmed.checked_at IS NOT NULL)";
    // An unchanged response confirms the cached payload without rewriting it.
    const { results } = await db.prepare(`WITH attempts AS (
            SELECT a.value FROM wta_snapshots s CROSS JOIN json_each(s.payload_json) a
                WHERE s.kind=? AND s.scope BETWEEN ? AND ?
            UNION ALL
            SELECT a.value FROM wta_refresh_state s CROSS JOIN json_each(s.job_json,'$.attempts') a
                WHERE s.kind=? AND s.scope='global'
        ), confirmed AS (
            SELECT json_extract(value,'$.event_id') || '_' || json_extract(value,'$.draw') || '_' ||
                json_extract(value,'$.week') AS key, max(json_extract(value,'$.timestamp')) AS checked_at
            FROM attempts WHERE json_extract(value,'$.timestamp')>? AND json_extract(value,'$.timestamp')<=?
                AND json_extract(value,'$.outcome')='valid_draws'
                AND (json_extract(value,'$.counts.draws_saved')=1 OR json_extract(value,'$.counts.draws_unchanged')=1)
            GROUP BY key
        )
        SELECT good.scope, max(good.fetched_at,coalesce(confirmed.checked_at,'')) AS checked_at
        FROM wta_snapshots good LEFT JOIN confirmed ON good.scope=confirmed.key
        WHERE good.kind=? AND good.expires_at>? AND ${filter}`)
        .bind(ITF_ATTEMPTS, attemptHour(cutoff), attemptHour(stamp), JOB, cutoff, stamp, KIND, now, ...(scopes || [cutoff])).all();
    return new Map(results.map(row => [row.scope, row.checked_at]));
}

async function drawCacheExpiry(db, now) {
    const confirmed = await lastDrawChecks(db, now);
    return new Map([...confirmed].map(([key, stamp]) => [key, Date.parse(stamp) + HOUR]));
}

async function drawFailureContext(db, job, now, attempts) {
    const scopes = ["M", "Q"].map(code => drawKey({ ...job, code }));
    const checks = await lastDrawChecks(db, now, scopes);
    // The current tick can have confirmed the other draw before the queue checkpoint was written.
    for (const attempt of attempts) {
        if (attempt.event_id !== job.id || attempt.week !== job.week || attempt.outcome !== "valid_draws") continue;
        const key = drawKey({ ...job, code: attempt.draw });
        if (attempt.timestamp > (checks.get(key) || "")) checks.set(key, attempt.timestamp);
    }
    return { main: checks.get(scopes[0]), qualifying: checks.get(scopes[1]) };
}

function drawsDueThisSlot(queue, cachedUntil, slotEnd) {
    return queue.flatMap(job => {
        const fetchAfter = cachedUntil.get(drawKey(job)) || 0;
        return fetchAfter < slotEnd ? [{ ...job, fetchAfter }] : [];
    });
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
    const httpStatus = response.status;
    if (httpStatus >= 300 && httpStatus < 400) return { outcome: "redirects", httpStatus };
    if ([403, 429].includes(httpStatus)) return { blocked: true, outcome: `http_${httpStatus}`, httpStatus };
    if (!response.ok) return { outcome: "other_http_errors", httpStatus };
    if (!response.body) return { outcome: "invalid_payloads", httpStatus, reason: "empty_body" };
    const reader = response.body.getReader(), chunks = [];
    let length = 0;
    while (true) {
        const { done, value } = await reader.read();
        if (done) break;
        length += value.length;
        if (length > MAX_DRAW_BYTES) {
            await reader.cancel();
            return { outcome: "invalid_payloads", httpStatus, reason: "oversized_body" };
        }
        chunks.push(value);
    }
    const raw = new Uint8Array(length);
    let offset = 0;
    for (const chunk of chunks) { raw.set(chunk, offset); offset += chunk.length; }
    try {
        const text = new TextDecoder("utf-8", { fatal: true }).decode(raw).trim();
        if (!text) return { outcome: "invalid_payloads", httpStatus, reason: "empty_body" };
        if (text.startsWith("<")) return { blocked: true, outcome: "html_blocks", httpStatus,
            reason: itfBlockReason(httpStatus, response.headers, text.slice(0, 8192), "GetDrawsheet") };
        const data = parseDrawsheet(text);
        return { data, outcome: data ? "valid_draws" : "unpublished_draws", httpStatus };
    } catch (error) {
        return { outcome: "invalid_payloads", httpStatus,
            reason: error instanceof SyntaxError ? "invalid_json" : "invalid_draw_structure" };
    }
}

async function buildQueue(db, now, includeLiveCalendar) {
    const localDate = dateInMadrid.format(new Date(now));
    const date = Date.parse(localDate + "T00:00:00Z");
    const weekday = (new Date(date).getUTCDay() + 6) % 7;
    const from = iso(date - (weekday <= 1 ? 7 : 0) * DAY).slice(0, 10);
    const next = iso(date + 2 * DAY).slice(0, 10);
    const { results } = await db.prepare(`SELECT t.name, t.start_date, t.end_date, t.category, t.surface,
        json_extract(t.payload_json,'$.catalog_records[0].indoorOrOutDoor')='Indoor' AS indoor,
        s.source_event_key, s.event_id,
        EXISTS(SELECT 1 FROM json_each(t.payload_json,'$.catalog_records')
            WHERE instr(lower(json_extract(value,'$.category')),'multi-week')>0) AS multi_week
        FROM wtarg_tournaments t INDEXED BY wtarg_tournaments_by_start
        CROSS JOIN wtarg_tournament_sources s INDEXED BY wtarg_tournament_source_lookup ON s.tournament_key=t.tournament_key
        WHERE t.source='itf' AND s.source='itf' AND s.source_event_key GLOB 'w-itf-*'
        AND s.event_id IS NOT NULL AND t.start_date<=? AND COALESCE(t.end_date,t.start_date)>=?
        AND t.start_date>=? AND instr(lower(t.name),'cancel')=0
        ORDER BY t.start_date, s.event_id`).bind(next, from, iso(date - 21 * DAY).slice(0, 10)).all();
    const queue = new Map();
    for (const event of results) {
        if (!/^\d{1,15}$/.test(event.event_id)) continue;
        const weeks = event.multi_week ? [1, 2] : [0];
        for (const week of weeks) for (const code of ["Q", "M"]) {
            const job = { id: event.event_id, code, week, event: { key: event.source_event_key, name: event.name,
                start_date: event.start_date, end_date: event.end_date, category: event.category, surface: event.surface,
                indoor: Boolean(event.indoor) } };
            queue.set(drawKey(job), job);
        }
    }
    const { results: finished } = await db.prepare(`SELECT scope FROM wta_snapshots WHERE kind=? AND expires_at>?
        AND json_extract(payload_json,'$.finished')=1`).bind(ITF_DRAW_INDEX, now).all();
    const complete = new Set(finished.map(row => row.scope));
    for (const key of complete) queue.delete(key);
    if (includeLiveCalendar) {
        const { results: events } = await db.prepare(`SELECT t.value AS event,d.payload_json AS provider
            FROM wta_snapshots c, json_each(c.payload_json,'$.items') t
            LEFT JOIN wta_snapshots d ON d.kind=? AND d.scope=substr(json_extract(t.value,'$.key'),5)
            WHERE c.kind=? AND c.scope='global' AND coalesce(json_extract(t.value,'$.cancelled'),0)=0
            AND json_extract(t.value,'$.startDate')<=? AND json_extract(t.value,'$.endDate')>=?
            AND NOT EXISTS(SELECT 1 FROM wtarg_tournament_sources s WHERE s.source='itf'
                AND s.source_event_key=substr(json_extract(t.value,'$.key'),5) AND s.event_id IS NOT NULL)
            ORDER BY json_extract(t.value,'$.endDate')<?, json_extract(t.value,'$.startDate')`)
            .bind(ITF_EVENT_ID, ITF_LIVE_CALENDAR, next, from, localDate).all();
        for (const row of events) {
            const event = JSON.parse(row.event);
            const key = event.key.slice(4);
            if (!/^w-itf-[a-z]{3}-\d{4}-\d{1,6}$/.test(key)) continue;
            const info = { key, name: event.name, start_date: event.startDate, end_date: event.endDate,
                category: event.level, surface: event.surface, indoor: Boolean(event.indoor) };
            const provider = row.provider ? JSON.parse(row.provider) : null;
            if (!provider?.codes?.length) queue.set(key, { resolve: true, event: info, multiweek: Boolean(event.multiweek) });
            else for (const job of discoveredDraws(provider, info)) {
                if (!complete.has(drawKey(job))) queue.set(drawKey(job), job);
            }
        }
    }
    return [...queue.values()];
}

function discoveredDraws(provider, event) {
    if (!/^\d{1,15}$/.test(provider.id)) return [];
    return (provider.multiweek ? [1, 2] : [0]).flatMap(week =>
        provider.codes.map(code => ({ id: provider.id, code, week, event })));
}

async function resolveDrawEvent(db, queue, fetcher, now, slotEnd, attempts) {
    const job = queue.shift();
    const url = new URL("https://www.world.tennis/tennis/api/TournamentApi/GetEventFilters");
    url.searchParams.set("tournamentKey", job.event.key);
    const response = await auditItfFetch(attempts, fetcher, () => now)(url,
        { headers: { Accept: "application/json" }, redirect: "error", signal: AbortSignal.timeout(15000) });
    const content = response.headers.get("content-type") || "";
    if ([403, 429].includes(response.status) || content.includes("text/html")) {
        await response.body?.cancel();
        await db.prepare("UPDATE wtarg_source_state SET backoff_until=max(backoff_until,?) " +
            "WHERE source='wtarg:pace' AND scope='itf'").bind(now + BACKOFF).run();
        return;
    }
    if (!response.ok || !content.includes("json")) return;
    const source = await response.text();
    if (source.length > 30000) return;
    const data = JSON.parse(source);
    const id = String(data.tournamentId || "");
    const codes = data.filters?.find(filter => filter.valueCode === "S")?.subFilter
        ?.map(filter => filter.valueCode).filter(code => code === "Q" || code === "M") || [];
    if (!/^\d{1,15}$/.test(id) || data.circuitCode !== "WT") return;
    const provider = { id, codes: [...new Set(codes)], multiweek: job.multiweek };
    await db.prepare(`INSERT INTO wta_snapshots(kind,scope,payload_json,fetched_at,expires_at) VALUES(?,?,?,?,?)
        ON CONFLICT(kind,scope) DO UPDATE SET payload_json=excluded.payload_json,fetched_at=excluded.fetched_at,expires_at=excluded.expires_at`)
        .bind(ITF_EVENT_ID, job.event.key, JSON.stringify(provider), iso(now), Date.parse(job.event.end_date) + 2 * DAY).run();
    if (!codes.length) return;
    const cachedUntil = await drawCacheExpiry(db, now);
    for (const attempt of attempts) {
        if (attempt.counts?.draws_unchanged) {
            cachedUntil.set(`${attempt.event_id}_${attempt.draw}_${attempt.week}`, Date.parse(attempt.timestamp) + HOUR);
        }
    }
    const queued = new Set(queue.map(drawKey));
    const draws = discoveredDraws(provider, job.event).filter(draw => !queued.has(drawKey(draw)));
    queue.push(...drawsDueThisSlot(draws, cachedUntil, slotEnd));
}

export async function reserveItf(db, now) {
    return db.prepare(`INSERT INTO wtarg_source_state(source,scope,not_before,last_checked_at)
        VALUES('wtarg:pace','itf',?,?) ON CONFLICT(source,scope) DO UPDATE
        SET not_before=excluded.not_before,last_checked_at=excluded.last_checked_at
        WHERE not_before<=? AND backoff_until<=? AND (last_checked_at IS NULL OR last_checked_at<=?)
        RETURNING not_before`).bind(now + ITF_REQUEST_GAP, iso(now), now, now, iso(now - ITF_REQUEST_GAP)).first();
}

export async function scheduledItfDrawSource(env, { now = Date.now(), fetcher = fetch, clock = Date.now,
    wait = delay => new Promise(resolve => setTimeout(resolve, delay)) } = {}) {
    const db = env.ENTRY_LISTS_DB;
    if (!db || !itfDrawSourceEnabled(env)) return;
    const slot = Math.floor((now - SLOT / 2) / SLOT) * SLOT + SLOT / 2;
    const slotEnd = slot + SLOT;
    const state = await db.prepare("SELECT job_json IS NOT NULL AS queued,json_extract(job_json,'$.resumeAt') AS resume_at," +
        "next_refresh_at,lease_until FROM wta_refresh_state " +
        "WHERE kind=? AND scope='global'").bind(JOB).first();
    if (!state && now - slot >= 60000) return;
    if (state?.lease_until > now || (!state?.queued && state?.next_refresh_at > now)) return;
    if (state?.resume_at > now && state.next_refresh_at === slotEnd && now < slotEnd - 120000) return;
    if (await db.prepare("SELECT 1 FROM wta_snapshots WHERE kind='wtarg:admin_lock' AND scope='global'").first()) return;
    if (state && await db.prepare("SELECT 1 FROM wtarg_source_state WHERE source='wtarg:pace' AND scope='itf' " +
        "AND (not_before>? OR backoff_until>? OR last_checked_at>?)").bind(now, now, iso(now - ITF_REQUEST_GAP)).first()) return;
    const token = crypto.randomUUID();
    const lease = await db.prepare(`INSERT INTO wta_refresh_state(kind,scope,lease_token,lease_until,job_expires_at)
        VALUES(?,'global',?,?,?) ON CONFLICT(kind,scope) DO UPDATE SET lease_token=excluded.lease_token,
        lease_until=excluded.lease_until,job_expires_at=excluded.job_expires_at
        WHERE lease_until<=? AND (job_json IS NOT NULL OR next_refresh_at<=?)
        RETURNING job_json,next_refresh_at`).bind(JOB, token, now + 90000, now + 2 * SLOT, now, now).first();
    if (!lease) return;
    let queue, attempts = [], completedAttempts = [], startedRequests = 0;
    const remainingTicks = Math.ceil((slotEnd - now) / 60000);
    try {
        const saved = lease.job_json && JSON.parse(lease.job_json);
        const priorQueue = Array.isArray(saved) ? saved : saved?.queue;
        if (lease.next_refresh_at === slotEnd) attempts = saved?.attempts || [];
        else completedAttempts = saved?.attempts || [];
        const rebuild = !priorQueue || lease.next_refresh_at < slot - SLOT;
        queue = rebuild ? await buildQueue(db, now, env.WTARG_ITF_CALENDAR_ENABLED === "true") : priorQueue;
        if (rebuild || lease.next_refresh_at !== slotEnd) {
            queue = drawsDueThisSlot(queue, await drawCacheExpiry(db, now), slotEnd);
        }
        if (rebuild) await recordDay(db, now, { slots_started: 1, draws_queued: queue.length });
        const steps = queue.length > remainingTicks ? 3 : 2;
        let lastRequestAt = now;
        for (let step = 0; step < steps && queue.length; step++) {
            if (step) await wait(Math.max(0, lastRequestAt + ITF_REQUEST_GAP - clock()));
            const started = Math.max(now, clock());
            if (started >= slotEnd) return;
            const ready = queue.findIndex(job => (job.fetchAfter || 0) <= started);
            if (ready < 0 || !await reserveItf(db, started)) return;
            if (ready > 0) queue.unshift(...queue.splice(ready, 1));
            startedRequests++;
            lastRequestAt = Math.max(started, clock());
            if (queue[0].resolve) await resolveDrawEvent(db, queue, fetcher, lastRequestAt, slotEnd, attempts);
            else if (await collectDrawsheet(db, env, queue, fetcher, lastRequestAt, attempts)) return;
        }
    } finally {
        if (queue) {
            if (!queue.length) {
                completedAttempts.push(...attempts);
                attempts = [];
            }
            const canSkipTick = startedRequests >= 2 && queue.length <= 2 * (remainingTicks - 2);
            const firstDue = Math.min(...queue.map(job => job.fetchAfter || 0));
            const resumeAt = Math.max(canSkipTick ? now + 90000 : 0, firstDue);
            const checkpoint = queue.length ? JSON.stringify({ queue, attempts, resumeAt }) : null;
            const save = db.prepare("UPDATE wta_refresh_state SET job_json=?,next_refresh_at=?,lease_token=NULL,lease_until=0,error=NULL " +
                "WHERE kind=? AND scope='global' AND lease_token=?").bind(checkpoint, slotEnd, JOB, token);
            if (completedAttempts.length) await db.batch([...attemptStatements(db, completedAttempts, token), save]);
            else await save.run();
        } else await db.prepare("UPDATE wta_refresh_state SET lease_token=NULL,lease_until=0 " +
            "WHERE kind=? AND scope='global' AND lease_token=?").bind(JOB, token).run();
    }
}

function drawIndexStatement(db, job, key, data, now, confirmedAt) {
    const event = job.event;
    const match = /^w-itf-([a-z]{3})-\d{4}-\d{1,6}$/.exec(event?.key || "");
    const rosters = data.koGroups.map(group => itfDrawRoster(group.rounds));
    const ends = Date.parse(event?.end_date + "T00:00:00Z");
    if (!match || !Number.isFinite(ends) || typeof event.name !== "string" || !rosters.some(Boolean)) return null;
    const filled = rosters.every(roster => roster && roster.players.length + roster.byes.length === roster.draw_size);
    const allPlayers = rosters.flatMap(roster => roster?.players || []);
    const complete = filled && allPlayers.every(player => /^[A-Z]{3}$/.test(player.country));
    const entrantCount = filled && new Set(allPlayers.map(player => player.itf_id)).size === allPlayers.length
        ? allPlayers.length : undefined;
    // A filled roster can still be waiting for results, including the final round.
    const finished = complete && data.koGroups.every(group => {
        const final = group.rounds.at(-1)?.matches;
        return final?.length && final.every(match => (match.playStatusCode === "PC" ||
            ["WO", "RET", "DEF"].includes(match.resultStatusCode)) &&
            match.teams.filter(team => String(team.isWinner).toLowerCase() === "true").length === 1);
    });
    const players = [...new Map(allPlayers
        .filter(player => player.country === "ARG").map(({ itf_id, name }) => [itf_id, { id: itf_id, name }])).values()];
    const saved = [KIND, key, confirmedAt];
    const fresh = "EXISTS (SELECT 1 FROM wta_snapshots WHERE kind = ? AND scope = ? AND fetched_at = ?)";
    const index = JSON.stringify({ key: event.key, name: event.name, start_date: event.start_date, end_date: event.end_date,
        country: match[1].toUpperCase(), type: job.code === "M" ? "MDS" : "QS", complete, finished, players,
        surface: event.surface || "", level: event.category || "", event_id: job.id, week_number: job.week,
        entrant_count: entrantCount,
        draw_size: Math.max(...rosters.map(roster => roster?.draw_size || 0)) });
    const statement = db.prepare(`INSERT INTO wta_snapshots(kind,scope,payload_json,fetched_at,expires_at) SELECT ?,?,?,?,? WHERE ${fresh}
        ON CONFLICT(kind,scope) DO UPDATE SET payload_json=excluded.payload_json,
        fetched_at=excluded.fetched_at,expires_at=excluded.expires_at
        WHERE (wta_snapshots.payload_json<>excluded.payload_json OR wta_snapshots.expires_at<>excluded.expires_at)
        AND (? OR coalesce(json_extract(wta_snapshots.payload_json, '$.complete'), 0)=0)`)
        .bind(ITF_DRAW_INDEX, key, index, iso(now), ends + DRAW_RETENTION, ...saved, Number(complete));
    const alert = players.length ? drawAlert(event.key, event.name, event.start_date, job.code === "M" ? "MDS" : "QS") : null;
    return { statement, charge: storageCharge(payloadBytes(index)), alert };
}

async function saveDrawFailure(db, env, job, attempt, now, attempts) {
    const key = drawKey(job), stamp = iso(now);
    const details = JSON.stringify({ key: job.event?.key, blocked: Boolean(attempt.blocked) });
    const failure = db.prepare(`INSERT INTO wta_snapshots(kind,scope,payload_json,fetched_at,expires_at) VALUES(?,?,?,?,?)
        ON CONFLICT(kind,scope) DO UPDATE SET payload_json=excluded.payload_json,
        fetched_at=excluded.fetched_at,expires_at=excluded.expires_at`)
        .bind(FAILED, key, details, stamp, now + 2 * SLOT);
    const day = dateInMadrid.format(new Date(now));
    const event = job.event;
    // The queue also probes upcoming draws and previous weeks for late finals.
    if (!event?.key || day < event.start_date || day > event.end_date ||
        (job.week === 2 && day < iso(Date.parse(event.start_date) + 7 * DAY).slice(0, 10))) {
        await failure.run();
        return;
    }
    const guard = "EXISTS(SELECT 1 FROM wta_snapshots WHERE kind=? AND scope=? AND fetched_at=?)";
    try {
        const email = await itfDrawFailureEmail(env, job, attempt, now, guard, [FAILED, key, stamp],
            () => drawFailureContext(db, job, now, attempts));
        if (email && storageCharge(email.bytes) <= (await wtargStorage(db, env)).availableBytes) {
            await db.batch([failure, email.statement]);
            return;
        }
    } catch {
        // An unavailable email queue must not prevent the collector from retrying this draw.
        console.warn("The ITF draw failure email could not be queued.");
    }
    await failure.run();
}

function completedMatches(data) {
    const matches = [];
    for (const group of data.koGroups) {
        for (const [index, round] of group.rounds.entries()) {
            for (const [match_num, match] of round.matches.entries()) {
                if (match.playStatusCode !== "PC" || match.teams.length !== 2 ||
                    (match.MatchTypeCode && match.MatchTypeCode !== "S") ||
                    ["BYE", "WO", "RET", "DEF"].includes(match.resultStatusCode)) continue;
                const winners = match.teams.filter(team => String(team.isWinner).toLowerCase() === "true");
                if (winners.length !== 1) continue;
                const [winner] = winners;
                const loser = match.teams.find(team => team !== winner);
                const player = winner.players?.[0];
                if (!player || !Array.isArray(winner.scores)) continue;
                const score = winner.scores.map((set, i) => {
                    const other = loser.scores?.[i];
                    const a = set?.score, b = other?.score;
                    if (!Number.isInteger(a) || !Number.isInteger(b)) return "";
                    if (a >= 10 || b >= 10) return `${a}-${b}`;
                    return `${a}${b}` + (other.losingScore > 0 ? `(${other.losingScore})` : "");
                }).join(" ").trim();
                const initial = typeof player.givenName === "string" && player.givenName ? player.givenName[0] + "." : "";
                const winner_name = `${initial} ${player.familyName || ""}`.trim();
                matches.push({ round: index + 1, match_num, winner_name, score });
            }
        }
    }
    return matches;
}

async function itfScoreAlerts(db, job, data) {
    const { key, name } = job.event;
    const type = job.code === "M" ? "MDS" : "QS";
    const invalid = drawScoreAlerts(key, name, type, completedMatches(data));
    if (!invalid.length) return [];
    // Only read the old drawsheet if there is a score to compare.
    const saved = await db.prepare("SELECT payload_json FROM wta_snapshots WHERE kind=? AND scope=?")
        .bind(KIND, drawKey(job)).first("payload_json");
    const fresh = saved ? drawScoreAlerts(key, name, type, invalid, completedMatches(JSON.parse(saved))) : invalid;
    return fresh.map(event => ({ ...event, week_number: job.week }));
}

async function collectDrawsheet(db, env, queue, fetcher, now, attempts) {
    const job = queue[0], key = drawKey(job);
    const request = [];
    let result;
    try { result = await fetchDrawsheet(job, auditItfFetch(request, fetcher, () => now)); }
    catch (error) {
        result = { outcome: error?.name === "TimeoutError" ? "timeouts" : "network_errors" };
    }
    const counts = { requests: 1, [result.outcome]: 1 };
    if (job.retried) counts.retries = 1;
    const attempt = { ...request[0], timestamp: iso(now), event_id: job.id, draw: job.code, week: job.week,
        outcome: result.outcome, http_status: result.httpStatus ?? request[0]?.http_status ?? null,
        ...(result.reason && { reason: result.reason }), counts };
    try {
        if (result.blocked) {
            await db.prepare("UPDATE wtarg_source_state SET backoff_until=max(backoff_until,?) " +
                "WHERE source='wtarg:pace' AND scope='itf'").bind(now + BACKOFF).run();
            if (!job.retried) {
                job.retried = true;
                job.firstFailure = attempt;
                return true;
            }
        }
        if (result.data) {
            const payload = JSON.stringify(result.data);
            const stamp = iso(now);
            const unchanged = await db.prepare(`SELECT good.fetched_at FROM wta_snapshots good
                WHERE good.kind=? AND good.scope=? AND good.payload_json=? AND good.expires_at>?
                AND NOT EXISTS(SELECT 1 FROM wta_snapshots failed WHERE failed.kind=? AND failed.scope=good.scope
                    AND failed.fetched_at>good.fetched_at AND failed.expires_at>?)`)
                .bind(KIND, key, payload, now + DRAW_RETENTION - DAY, FAILED, now).first("fetched_at");
            const confirmedAt = unchanged || stamp;
            const index = drawIndexStatement(db, job, key, result.data, now, confirmedAt);
            const statements = [];
            if (!unchanged) statements.push(db.prepare(`INSERT INTO wta_snapshots(kind,scope,payload_json,fetched_at,expires_at) VALUES(?,?,?,?,?)
                ON CONFLICT(kind,scope) DO UPDATE SET payload_json=excluded.payload_json,
                fetched_at=excluded.fetched_at,expires_at=excluded.expires_at WHERE fetched_at<=excluded.fetched_at`)
                .bind(KIND, key, payload, stamp, now + DRAW_RETENTION));
            const alerts = [];
            if (!unchanged && job.event?.key) {
                alerts.push(...await itfScoreAlerts(db, job, result.data));
            }
            if (index?.alert) {
                const seen = await db.prepare("SELECT 1 FROM wta_snapshots WHERE kind=? AND scope=? " +
                    "AND (json_array_length(payload_json,'$.players')>0 OR json_extract(payload_json,'$.complete')=1)")
                    .bind(ITF_DRAW_INDEX, key).first();
                if (!seen) alerts.push(index.alert);
            }
            if (index) statements.push(index.statement);
            const [history] = await changedHistory(db, itfHistoryEvents(job, result.data, now));
            const growth = (unchanged ? 0 : storageCharge(payloadBytes(payload))) + (index?.charge || 0);
            const storage = growth || history ? await requireWtargStorage(db, env, growth) : null;
            if (history && storage.projectedBytes + history.charge <= storage.limitBytes) {
                alerts.push(...matchAlerts(history.added, now));
                statements.push(db.prepare(`INSERT INTO wta_snapshots(kind,scope,payload_json,fetched_at)
                    SELECT ?,?,?,? WHERE EXISTS (
                        SELECT 1 FROM wta_snapshots WHERE kind=? AND scope=? AND fetched_at=?)
                    ON CONFLICT(kind,scope) DO UPDATE SET payload_json=excluded.payload_json,fetched_at=excluded.fetched_at
                    WHERE wta_snapshots.fetched_at<=excluded.fetched_at AND wta_snapshots.payload_json<>excluded.payload_json`)
                    .bind(history.kind, history.scope, history.serialized, stamp, KIND, key, confirmedAt));
            }
            const email = sourceEmail(env, `itf-${now}-draw-${key}`, "WTARG ITF draws and results", alerts, now,
                "EXISTS(SELECT 1 FROM wta_snapshots WHERE kind=? AND scope=? AND fetched_at=?)", [KIND, key, confirmedAt]);
            if (email && storage.projectedBytes + (history?.charge || 0) + storageCharge(email.bytes) <= storage.limitBytes) {
                statements.push(email.statement);
            }
            if (statements.length) {
                const [saved] = statements.length > 1 ? await db.batch(statements) : [await statements[0].run()];
                if (!unchanged && saved.meta?.changes) counts.draws_saved = 1;
            }
            if (unchanged) counts.draws_unchanged = 1;
            if (job.retried) counts.recovered_after_block = 1;
        } else if (result.outcome !== "unpublished_draws") {
            await saveDrawFailure(db, env, job, { ...attempt, blocked: Boolean(result.blocked) }, now, attempts);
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
        attempts.push(attempt);
    }
}

export async function readItfDrawSource(db, env, key, now, { checkFallback = true } = {}) {
    if (!itfDrawSourceEnabled(env)) return { enabled: false };
    const { results } = await db.prepare("SELECT kind, payload_json, fetched_at " +
        "FROM wta_snapshots WHERE kind IN (?,?) AND scope=? AND expires_at>?")
        .bind(KIND, FAILED, key, now).all();
    const good = results.find(row => row.kind === KIND);
    const failed = results.find(row => row.kind === FAILED);
    let retry = checkFallback && Boolean(failed && (!good || failed.fetched_at > good.fetched_at));
    if (retry && good) retry = !(await drawCacheExpiry(db, now)).has(key);
    return { enabled: true, retry,
        fetched_at: good?.fetched_at ?? null, data: good ? JSON.parse(good.payload_json) : null };
}
