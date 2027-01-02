import { acceptedWtargManifest, validWtargManifest, validateWtargResourceBackings } from "./wtarg-store.mjs";
import { applyDelta, rollbackDelta, deltaJournal, deltaSummary } from "./wtarg-delta.mjs";
import { payloadBytes, storageCharge, wtargStorage, requireWtargStorage } from "./wtarg-storage.mjs";
import { itfDrawSourceEnabled, readItfDrawSource } from "./itf-draw-source.mjs";
import { readCollectedItfProfiles } from "./itf-profile-source.mjs";
import { ITF_LIVE_ENTRIES, itfEntriesEnabled } from "./itf-calendar-entries.mjs";
import { saveNativeItfAudit } from "./itf-request-audit.mjs";
import { readOrderOfPlay, saveOrderOfPlay } from "./order-of-play-store.mjs";
import { rankingStrengthEnabled } from "./tournament-strength-store.mjs";
import { drawIdentityPage } from "./draw-identities.mjs";
import { createSharedIO } from "./shared-io.mjs";
import { pointsEmail, queueUpdateEmail, recentSourceAlerts, sourceEmail, wtnEmail } from "./update-email.mjs";
import { RANKING_SOURCE_FILES, rankingSourceBlob, validRankingAssetRef, validateRankingAssets,
    validateRankingWeekIndex } from "./wtarg-ranking-assets.mjs";

const JOB = "wtarg:collector:global";
const CONTROL = "wtarg:collector";
const WTA_DIRECTORY = "wtarg:wta_directory";
const NO_ADMIN = "NOT EXISTS (SELECT 1 FROM wta_snapshots WHERE kind='wtarg:admin_lock' AND scope='global')";
const INTERVAL = 2 * 60 * 60 * 1000;
const LEASE = 180000;
const REPORT_GRACE = 10 * 60000;
const BODY_LIMIT = 1400000;
const PART_LIMIT = 1000000;
export const DEFAULT_COLLECTOR_WRITE_BUDGET = 80000;
const HASH = /^[a-f0-9]{64}$/;
const JOB_ID = /^[a-f0-9-]{36}$/;
const encoder = new TextEncoder();
const object = value => value !== null && typeof value === "object" && !Array.isArray(value);
const iso = now => new Date(now).toISOString();
const bytes = value => encoder.encode(value).length;
const hash = async value => Array.from(new Uint8Array(await crypto.subtle.digest("SHA-256",
    typeof value === "string" ? encoder.encode(value) : value)), v => v.toString(16).padStart(2, "0")).join("");
const timestamp = value => typeof value === "string" && /T.*(?:Z|[+-]\d\d:\d\d)$/.test(value) && Number.isFinite(Date.parse(value));
const day = value => typeof value === "string" && /^\d{4}-\d{2}-\d{2}$/.test(value) &&
    Number.isFinite(Date.parse(value)) && new Date(value).toISOString().slice(0, 10) === value;
const historyTimestamp = value => timestamp(value) && day(value.slice(0, 10)) &&
    /^(?!0000)\d{4}-\d{2}-\d{2}T(?:[01]\d|2[0-3]):/.test(value);
// Python checkpoints retain microseconds that Date.parse truncates.
const historyInstant = value => BigInt(Date.parse(value)) * 1000n +
    BigInt((value.match(/\.(\d+)/)?.[1] || "").padEnd(6, "0").slice(3, 6));
const safeMessage = value => typeof value === "string" ? value.replace(/[\x00-\x1f]/g, " ").slice(0, 240) : "";

const FILES = new Set(["player_aliases_wta_itf.json", "wta_rankings_83_99.csv", "wta_rankings_00_09.csv",
    "wta_rankings_10_19.csv", "wta_rankings_20_29.csv", "wta_ranking_refresh_status.json",
    "wta_matches_arg.csv", "itf_matches_arg.csv", "gs_matches_arg.csv", "bjkc_matches_arg.csv", "og_matches_arg.csv",
    "united_cup_matches_arg.csv", "manually_added_matches.csv", "calendar_snapshot.json", "wta_full_calendar_cache.json",
    "itf_calendar_cache.json", "wta_pre_2016.json", "wta_missing_tournaments.json", "current_gs.json", "olympic_games.json",
    "manual_calendar_entries.json", "tournament_snapshot.json", "calendar_change_history.json", "entry_lists_cache.json",
    "entry_withdrawals.json", "itf_acceptance_state.json", "itf_event_filters_cache.json", "draws_store_cache.json",
    "draws_snapshot.json", "itf_drawsheets_cache.json", "itf_wtn_cache.json", "itf_wtn_entry_lists_seen.json",
    "wtn_singles_draw_history.json", "main_draw_wtn_gm.json", "tstrength_cache.json", "tournament_draw_sizes.json",
    "itf_player_details.json", "points_distribution.json",
    "points_distribution_history.json", "captains.csv", "national_team_order.csv", "cache_state.json",
    "draw_fetch_errors.json", "itf_blocked_responses.json", "main_draw_wtn_errors.json"]);
const VERSION_2_FILES = new Set([...FILES, "itf_rankings_cache.json"]);
const SOURCE_INVENTORIES = new Map([
    [1, new Set([...VERSION_2_FILES, "ao27_md_race.json", "ao27_q_race.json"])],
    [2, VERSION_2_FILES],
    [3, FILES],
]);
const PROTECTED = new Set(["manually_added_matches.csv", "united_cup_matches_arg.csv", "current_gs.json",
    "olympic_games.json", "manual_calendar_entries.json",
    "ao27_md_race.json", "ao27_q_race.json", "points_distribution.json", "points_distribution_history.json", "captains.csv",
    "national_team_order.csv"]);

function fail(message, status = 400) { const error = new Error(message); error.status = status; throw error; }
function json(value) {
    const text = JSON.stringify(value);
    if (bytes(text) > 1900000) fail("Collector payload exceeds its storage limit.");
    return text;
}
const snapshot = (db, kind, scope = "global") => db.prepare("SELECT payload_json FROM wta_snapshots WHERE kind=? AND scope=?")
    .bind(kind, scope).first();
const parsed = row => row ? JSON.parse(row.payload_json) : null;
const jobRow = db => db.prepare("SELECT * FROM wtarg_jobs WHERE job_key=?").bind(JOB).first();
const gateRow = db => db.prepare("SELECT * FROM wtarg_source_state WHERE source=? AND scope='global'").bind(CONTROL).first();
const fence = "EXISTS (SELECT 1 FROM wtarg_jobs WHERE job_key='wtarg:collector:global' AND lease_token=? " +
    "AND lease_until>? AND job_expires_at>? AND json_extract(payload_json,'$.jobId')=?) AND " + NO_ADMIN;
const fenceValues = (body, now) => [body.leaseToken, now, now, body.jobId];

async function journalState(db, jobId) {
    const entries = jobId ? await deltaJournal(db, jobId) : [];
    return { entries, batches: entries.length, remaining: entries.length };
}

function put(db, kind, scope, value, body, now, expiry = null) {
    return db.prepare("INSERT INTO wta_snapshots(kind,scope,payload_json,fetched_at,expires_at) SELECT ?,?,?,?,? WHERE " +
        fence + " ON CONFLICT(kind,scope) DO UPDATE SET payload_json=excluded.payload_json, fetched_at=excluded.fetched_at, " +
        "expires_at=excluded.expires_at WHERE " + fence).bind(kind, scope, json(value), iso(now), expiry,
        ...fenceValues(body, now), ...fenceValues(body, now));
}

async function immutablePut(db, kind, scope, value, body, now) {
    const existing = await snapshot(db, kind, scope);
    const text = json(value);
    if (existing) {
        if (existing.payload_json !== text) fail("Immutable collector content already has different bytes.", 409);
        return false;
    }
    await db.prepare("INSERT INTO wta_snapshots(kind,scope,payload_json,fetched_at,expires_at) SELECT ?,?,?,?,NULL WHERE " +
        fence + " ON CONFLICT(kind,scope) DO NOTHING").bind(kind, scope, text, iso(now), ...fenceValues(body, now)).run();
    const saved = await snapshot(db, kind, scope);
    if (!saved || saved.payload_json !== text) fail("The collector lease changed while saving content.", 409);
    return true;
}

export function getWtargCollectorRoute(pathname) {
    if (pathname === "/wtarg/v1/status") return { operation: "status", method: "GET", public: true };
    if (pathname === "/wtarg/internal/v1/write-budget") return { operation: "write-budget", method: "GET", public: false };
    if (pathname === "/wtarg/internal/v1/itf-request-audit") return { operation: "itf-request-audit", method: "POST", public: false };
    if (pathname === "/wtarg/internal/v1/itf-player-details") return { operation: "itf-player-details", method: "GET", public: false };
    if (pathname === "/wtarg/internal/v1/wta-directory") return { operation: "wta-directory", method: "POST", public: false };
    if (pathname === "/wtarg/internal/v1/update-email") return { operation: "update-email", method: "GET, POST", public: false };
    if (pathname === "/wtarg/internal/v1/archive-draws") return { operation: "archive-draws", method: "GET", public: false };
    if (pathname === "/wtarg/internal/v1/order-of-play") return { operation: "order-of-play", method: "GET, POST", public: false };
    if (pathname === "/wtarg/internal/v1/tournament-source-baselines") {
        return { operation: "tournament-source-baselines", method: "POST", public: false };
    }
    const draw = /^\/wtarg\/internal\/v1\/itf-drawsheet\/(\d{1,15}_[MQ]_[012])$/.exec(pathname);
    if (draw) return { operation: "itf-drawsheet", key: draw[1], method: "GET", public: false };
    const identities = /^\/wtarg\/internal\/v1\/draw-identities\/(itf|wta)(?:\/([0-9_:MQ]{1,24}))?$/.exec(pathname);
    if (identities) return { operation: "draw-identities", source: identities[1], key: identities[2] || "",
        method: "GET", public: false };
    const match = /^\/wtarg\/internal\/v1\/(claim|heartbeat|preflight|storage|stage|part|delta|rollback|commit|finish|pace|wtn|wtn-page|gc|source(?:\/blobs\/([a-f0-9]{64}))?)$/.exec(pathname);
    if (!match) return null;
    return { operation: match[1].startsWith("source") ? "source" : match[1], blob: match[2] || null, public: false,
        method: match[1] === "storage" ? "GET" : match[1].startsWith("source") ? "GET, POST" : "POST" };
}

async function readBody(request) {
    if (!request.headers.get("Content-Type")?.toLowerCase().startsWith("application/json")) fail("Expected a JSON collector request.", 415);
    if (Number(request.headers.get("Content-Length")) > BODY_LIMIT) fail("Collector request is too large.", 413);
    const reader = request.body?.getReader();
    if (!reader) fail("A collector JSON body is required.");
    const chunks = []; let size = 0;
    while (true) {
        const { done, value } = await reader.read(); if (done) break;
        size += value.byteLength;
        if (size > BODY_LIMIT) { await reader.cancel(); fail("Collector request is too large.", 413); }
        chunks.push(value);
    }
    const raw = new Uint8Array(size); let offset = 0;
    for (const chunk of chunks) { raw.set(chunk, offset); offset += chunk.byteLength; }
    try { const body = JSON.parse(new TextDecoder("utf-8", { fatal: true }).decode(raw));
        if (!object(body)) fail("Expected a collector object."); return body;
    } catch { fail("Invalid collector JSON."); }
}

async function authorized(request, env) {
    if (request.headers.has("Origin")) fail("Collector credentials are not accepted from a browser origin.", 403);
    if (typeof env.WTARG_COLLECTOR_TOKEN !== "string" || env.WTARG_COLLECTOR_TOKEN.length < 32) fail("Collector access is not configured.", 503);
    const bearer = request.headers.get("Authorization") || "";
    if (!bearer.startsWith("Bearer ") || await hash(bearer.slice(7)) !== await hash(env.WTARG_COLLECTOR_TOKEN)) {
        fail("Collector authentication failed.", 401);
    }
}

async function currentSource(db) {
    const pointer = parsed(await snapshot(db, "wtarg:source_current"));
    if (!pointer || !HASH.test(pointer.sourceVersion)) return null;
    const manifest = parsed(await snapshot(db, "wtarg:source_manifest", pointer.checkpointId || pointer.sourceVersion));
    try { return manifest && manifest.sourceVersion === pointer.sourceVersion ? await validateSource(manifest) : null; }
    catch { return null; }
}

async function statusState(db, env, now) {
    const [row, gate, current, source, maintenance] = await Promise.all([jobRow(db), gateRow(db),
        snapshot(db, "wtarg:read_current"), currentSource(db), snapshot(db, "wtarg:admin_lock")]);
    const state = parsed(row) || {};
    const enabled = env.WTARG_COLLECTION_ENABLED === "true" && typeof env.WTARG_COLLECTOR_TOKEN === "string" &&
        env.WTARG_COLLECTOR_TOKEN.length >= 32 && !!source && !maintenance;
    const active = row?.status === "running" && row.lease_until > now && row.job_expires_at > now;
    let phase = state.phase || "idle";
    if (row?.status === "running" && !active) phase = "failed";
    if (phase === "repairing") phase = "publishing";
    return { enabled, maintenance: !!maintenance, jobId: state.jobId || null, state: phase,
        progress: maintenance ? "Saved data is available while migration maintenance finishes." : safeMessage(state.progress),
        nextRefreshAt: state.nextRefreshAt || 0, nextCollectionAt: gate?.not_before || 0,
        currentReleaseId: parsed(current)?.releaseId || null, lastSuccessAt: row?.last_success_at || null,
        serverNow: now, error: phase === "failed" && row?.status === "running"
            ? "The collector stopped before finishing. Its previous saved data is still available." : row?.error || null };
}

export async function scheduledCollectorAlerts(env, now = Date.now()) {
    const db = env.ENTRY_LISTS_DB;
    if (!db || env.WTARG_COLLECTION_ENABLED !== "true" || !env.WTARG_COLLECTOR_TOKEN) return;
    const row = await db.prepare(`SELECT status,payload_json,lease_until,job_expires_at,error
        FROM wtarg_jobs WHERE job_key=? AND ${NO_ADMIN}`).bind(JOB).first();
    const state = parsed(row);
    if (!JOB_ID.test(state?.jobId || "")) return;
    const deadline = Math.min(row.lease_until, row.job_expires_at);
    const id = "collector-" + state.jobId;
    let message;
    if (row.status === "running") {
        if (deadline > now) return;
        message = `The collector stopped responding. Its lease expired at ${iso(deadline)}.`;
    } else if (state.finishedAt && (row.status === "failed" || state.phase === "partial")) {
        // Give the detailed collector report time to reach the same email queue.
        if (now < state.finishedAt + REPORT_GRACE) return;
        message = row.status === "failed" ? row.error || "The collector could not finish." :
            "The collector published with warnings. Some sources may be out of date.";
    } else return;
    const guard = `${NO_ADMIN} AND EXISTS(SELECT 1 FROM wtarg_jobs WHERE job_key=? AND payload_json=?
        AND lease_until=? AND status=?) AND NOT EXISTS(SELECT 1 FROM wta_snapshots WHERE kind IN
        ('wtarg:update_email_pending','wtarg:update_email_sent') AND (scope=? OR
        (scope GLOB 'github-*' AND json_extract(payload_json,'$.collectorJobId')=?)))`;
    const email = sourceEmail(env, id, "WTARG collector alert", [], now, guard,
        [JOB, row.payload_json, row.lease_until, row.status, id, state.jobId],
        message);
    if (email && storageCharge(email.bytes) <= (await wtargStorage(db, env)).availableBytes) {
        await email.statement.run();
    }
}

async function initialize(db) {
    await db.batch([
        db.prepare("INSERT OR IGNORE INTO wtarg_jobs(job_key,source,kind,scope,payload_json) SELECT ?,?,?,?,? WHERE " + NO_ADMIN)
            .bind(JOB, "wtarg", "collector_cycle", "global", "{}"),
        db.prepare("INSERT OR IGNORE INTO wtarg_source_state(source,scope) SELECT ?,'global' WHERE " + NO_ADMIN).bind(CONTROL),
    ]);
}

async function activeJob(db, body, now, allowRepair = false) {
    if (!JOB_ID.test(body.jobId || "") || !JOB_ID.test(body.leaseToken || "")) fail("Invalid collector job identity.");
    const row = await jobRow(db), state = parsed(row);
    if (!row || state?.jobId !== body.jobId || row.lease_token !== body.leaseToken || row.lease_until <= now ||
        row.job_expires_at <= now || row.status !== "running") fail("Collector lease expired or changed.", 409);
    if (!allowRepair && state.phase === "repairing") fail("The previous normalized update must be restored before collecting.", 409);
    const source = await currentSource(db);
    if (source?.sourceVersion !== state.baseSourceVersion) fail("The saved collector source changed.", 409);
    return { row, state, source };
}

async function tournamentSourceBaselines(db, body, now) {
    await activeJob(db, body, now);
    const { keys, tournamentKeys } = body;
    if (tournamentKeys !== undefined) {
        if (keys !== undefined || !Array.isArray(tournamentKeys) || tournamentKeys.length < 1 ||
            tournamentKeys.length > 32 || tournamentKeys.some(key => typeof key !== "string" || !key)) {
            fail("Invalid tournament keys.");
        }
        const { results: tournaments } = await db.prepare(
            "SELECT * FROM wtarg_tournaments WHERE tournament_key IN (SELECT value FROM json_each(?))",
        ).bind(json(tournamentKeys)).all();
        const result = { tournaments };
        if (payloadBytes(result) > BODY_LIMIT) fail("Tournament baselines exceed the bounded response size.", 413);
        return result;
    }
    if (!Array.isArray(keys) || keys.length < 1 || keys.length > 32 || keys.some(key =>
        !Array.isArray(key) || key.length !== 2 || key.some(value => typeof value !== "string" || !value))) {
        fail("Invalid tournament source keys.");
    }
    const filter = "FROM wtarg_tournament_sources WHERE (source,source_event_key) IN " +
        "(SELECT json_extract(value,'$[0]'),json_extract(value,'$[1]') FROM json_each(?))";
    const [{ results: rows }, { results: tournaments }] = await db.batch([
        db.prepare("SELECT * " + filter).bind(json(keys)),
        db.prepare("SELECT * FROM wtarg_tournaments WHERE tournament_key IN (SELECT tournament_key " + filter + ")")
            .bind(json(keys)),
    ]);
    const result = { rows, tournaments };
    if (payloadBytes(result) > BODY_LIMIT) fail("Tournament source baselines exceed the bounded response size.", 413);
    return result;
}

function paidPublication(env, now, websiteOnly) {
    return websiteOnly && env.WTARG_PAID_PUBLICATION_DATE === iso(now).slice(0, 10) &&
        Number(env.WTARG_DAILY_WRITE_BUDGET || DEFAULT_COLLECTOR_WRITE_BUDGET) === DEFAULT_COLLECTOR_WRITE_BUDGET;
}

function collectorWriteBudget(env, now, websiteOnly = false) {
    const limit = Number(env.WTARG_DAILY_WRITE_BUDGET || DEFAULT_COLLECTOR_WRITE_BUDGET);
    if (!Number.isInteger(limit) || limit < 1000 || limit > DEFAULT_COLLECTOR_WRITE_BUDGET) {
        fail("Collector write budget is not configured safely.", 503);
    }
    if (paidPublication(env, now, websiteOnly)) return Number.MAX_SAFE_INTEGER;
    if (limit === DEFAULT_COLLECTOR_WRITE_BUDGET && writeBudgetScope(now) === "write-budget:2026-12-14") {
        return 83000;
    }
    if (limit === DEFAULT_COLLECTOR_WRITE_BUDGET && websiteOnly && writeBudgetScope(now) === "write-budget:2026-12-15") {
        return 80640;
    }
    if (limit === DEFAULT_COLLECTOR_WRITE_BUDGET && websiteOnly && writeBudgetScope(now) === "write-budget:2027-01-01") {
        return 86000;
    }
    return limit;
}

// Track paid publication writes separately so a completed release leaves the scheduled reserve available.
const writeBudgetScope = (now, paid = false) => "write-budget:" + iso(now).slice(0, 10) + (paid ? ":publication" : "");

async function writeBudgetStatus(db, env, now) {
    const limit = collectorWriteBudget(env, now);
    const scope = writeBudgetScope(now);
    const row = await db.prepare("SELECT payload_json FROM wtarg_source_state WHERE source=? AND scope=?")
        .bind(CONTROL, scope).first();
    const reserved = row ? parsed(row)?.reserved : 0;
    if (!Number.isSafeInteger(reserved) || reserved < 0) fail("Collector write reserve could not be verified.", 503);
    return { utcDate: iso(now).slice(0, 10), limit, reserved, remaining: Math.max(0, limit - reserved) };
}

function deltaWriteReservation(operations, batches) {
    return operations * 10 + batches * 8;
}

async function reserveWrites(db, body, count, env, now, { required = count, websiteOnly = false } = {}) {
    const limit = collectorWriteBudget(env, now, websiteOnly);
    const scope = writeBudgetScope(now, paidPublication(env, now, websiteOnly));
    await db.prepare("INSERT OR IGNORE INTO wtarg_source_state(source,scope,payload_json) SELECT ?,?,? WHERE " + fence)
        .bind(CONTROL, scope, '{"reserved":0}', ...fenceValues(body, now)).run();
    const reserved = await db.prepare("UPDATE wtarg_source_state SET payload_json=json_set(payload_json,'$.reserved'," +
        "COALESCE(json_extract(payload_json,'$.reserved'),0)+?) WHERE source=? AND scope=? AND " +
        "COALESCE(json_extract(payload_json,'$.reserved'),0)+?<=? AND " + fence + " RETURNING payload_json")
        .bind(count, CONTROL, scope, required, limit, ...fenceValues(body, now)).first();
    if (!reserved) fail("The collector's daily write reserve is exhausted; saved data was kept.", 429);
}

async function claim(db, env, body, now) {
    if (!(await statusState(db, env, now)).enabled) fail("An approved source checkpoint and enabled collector are required.", 409);
    if ([body.websiteOnly, body.itfOnly].some(value => value !== undefined && typeof value !== "boolean") ||
        body.websiteOnly && body.itfOnly) fail("Invalid collection purpose.");
    await initialize(db);
    const [row, gate, source, current, sourcePointer] = await Promise.all([jobRow(db), gateRow(db), currentSource(db),
        snapshot(db, "wtarg:read_current"), snapshot(db, "wtarg:source_current")]);
    const old = parsed(row) || {};
    if (row.lease_until > now) return { jobId: null, nextCollectionAt: gate.not_before, sourceManifest: null };
    const pending = await journalState(db, old.jobId);
    const repairing = pending.remaining > 0;
    const startsFullCollection = !repairing && !body.websiteOnly && !body.itfOnly;
    if (startsFullCollection && gate.not_before > now) {
        return { jobId: null, nextCollectionAt: gate.not_before, sourceManifest: null };
    }
    const itfEntriesManaged = itfEntriesEnabled(env) && Boolean(await db.prepare(
        `SELECT last_success_at FROM wta_refresh_state WHERE kind=? AND scope='global'
         AND (json_extract(job_json,'$.queue') IS NULL OR json_extract(job_json,'$.slot') NOT LIKE '%-manual')`
    ).bind(ITF_LIVE_ENTRIES).first("last_success_at"));
    const jobId = repairing ? old.jobId : row.status === "queued" && old.jobId ? old.jobId : crypto.randomUUID();
    const token = crypto.randomUUID();
    const next = repairing ? { ...old, phase: "repairing", progress: "Restoring an interrupted normalized update." }
        : { jobId, phase: "collecting", progress: body.websiteOnly ? "Starting the website publication." : "Starting the scheduled collector.",
            ...(body.websiteOnly ? { websiteOnly: true } : {}),
            ...(body.itfOnly ? { itfOnly: true } : {}),
            baseSourceVersion: source.sourceVersion,
            baseCheckpointId: parsed(sourcePointer)?.checkpointId || source.sourceVersion,
            baseReleaseId: parsed(current)?.releaseId || null };
    const sourceGuard = startsFullCollection
        ? "EXISTS (SELECT 1 FROM wtarg_source_state WHERE source='wtarg:collector' AND scope='global' AND not_before<=?)" : "1";
    const statements = [db.prepare("UPDATE wtarg_jobs SET status='running',lease_token=?,lease_until=?,job_expires_at=?," +
        "attempt_count=attempt_count+1,payload_json=?,error=NULL WHERE job_key=? AND payload_json=? AND lease_until<=? AND " + sourceGuard + " AND " + NO_ADMIN)
        .bind(token, now + LEASE, now + INTERVAL, json(next), JOB, row.payload_json, now, ...(startsFullCollection ? [now] : []))];
    if (startsFullCollection) statements.push(db.prepare("UPDATE wtarg_source_state SET not_before=?,last_checked_at=? WHERE source=? AND scope='global' " +
        "AND EXISTS(SELECT 1 FROM wtarg_jobs WHERE job_key=? AND lease_token=?) AND " + NO_ADMIN).bind(now + INTERVAL, iso(now), CONTROL, JOB, token));
    await db.batch(statements);
    const claimed = await jobRow(db);
    if (claimed.lease_token !== token) return { jobId: null, nextCollectionAt: (await gateRow(db)).not_before, sourceManifest: null };
    return { jobId, leaseToken: token, leaseUntil: now + LEASE, baseSourceVersion: next.baseSourceVersion,
        baseReleaseId: next.baseReleaseId, sourceManifest: source, repairing,
        paidPublication: !repairing && paidPublication(env, now, body.websiteOnly),
        staticHistorySupported: true,
        pointsEmailSupported: true,
        identityEmailSupported: true,
        ...(!body.websiteOnly && !repairing ? { wtaDirectorySupported: true,
            wtaDirectoryCache: parsed(await snapshot(db, WTA_DIRECTORY)) || {} } : {}),
        wtnEmailSupported: true,
        entryDuplicateEmailSupported: true,
        itfEntrySummariesSupported: true,
        itfDrawSourceEnabled: itfDrawSourceEnabled(env),
        itfEntriesManaged,
        wtaHistoryManaged: env.WTARG_WTA_HISTORY_MANAGED === "true",
        bjkcSourceEnabled: env.WTARG_BJKC_SOURCE_ENABLED === "true",
        wtaDrawSourceEnabled: env.WTARG_WTA_DRAW_SOURCE_ENABLED === "true",
        wtnScoresManaged: env.WTARG_WTN_SCORES_MANAGED === "true" && env.WTARG_WTN_SCORES_ENABLED === "true",
        rankingStrengthEnabled: rankingStrengthEnabled(env) && env.WTARG_RANKING_STRENGTH_MANAGED === "true",
        nextCollectionAt: startsFullCollection ? now + INTERVAL : gate.not_before };
}

function validTournamentHistory(history) {
    if (!object(history) || Object.keys(history).length !== 2 || !object(history.keys) || !object(history.regions)) return false;
    const keys = Object.entries(history.keys), regions = Object.entries(history.regions);
    return keys.length <= 1000 && regions.length <= 1000 && keys.every(([identity, stable]) => {
        const match = /^(wta:[0-9]+:[0-9]{4}):([0-9]{4}-[0-9]{2}-[0-9]{2})$/.exec(identity);
        return match && match[0] === identity && day(match[2]) && !match[2].startsWith("0000-") &&
            typeof stable === "string" && stable.length <= 250 && stable.startsWith(match[1] + ":") &&
            stable.length > match[1].length + 1 && !/[^a-z0-9-]/.test(stable.slice(match[1].length + 1));
    }) && regions.every(([checksum, region]) => checksum.length === 64 && HASH.test(checksum) &&
        typeof region === "string" && !/[\x00-\x1f\x7f]/.test(region) && new TextEncoder().encode(region).byteLength <= 128);
}

async function validateSource(manifest) {
    const inventoryVersion = manifest?.inventoryVersion === undefined ? 1 : manifest.inventoryVersion;
    const files = SOURCE_INVENTORIES.get(inventoryVersion);
    if (!object(manifest) || manifest.schemaVersion !== 1 || !HASH.test(manifest.sourceVersion) ||
        !files || !/^[a-f0-9]{40}$/.test(manifest.sourceRevision || "") ||
        !Array.isArray(manifest.files) || manifest.files.length !== files.size ||
        manifest.normalizedAt !== undefined && !timestamp(manifest.normalizedAt) ||
        manifest.capturedAt !== undefined && !timestamp(manifest.capturedAt) ||
        manifest.matchHistorySince !== undefined && (!historyTimestamp(manifest.matchHistorySince) ||
            !historyTimestamp(manifest.capturedAt) || historyInstant(manifest.matchHistorySince) > historyInstant(manifest.capturedAt)) ||
        manifest.gitIdentityHash !== undefined && !HASH.test(manifest.gitIdentityHash) ||
        manifest.tournamentHistory !== undefined && !validTournamentHistory(manifest.tournamentHistory) ||
        manifest.rankingAssets !== undefined && !validRankingAssetRef(manifest.rankingAssets) ||
        manifest.calendarPositions !== undefined && (!object(manifest.calendarPositions) ||
            Object.keys(manifest.calendarPositions).length > 10000 || Object.entries(manifest.calendarPositions).some(
                ([key, index]) => !/^(?:wta:[0-9]{1,15}:[0-9]{4}|w-itf-[a-z]{3}-[0-9]{4}-[0-9]{3})(?::[0-9]{1,4})?$/.test(key) ||
                    !Number.isSafeInteger(index) || index < 0 || index >= 10000)) ||
        manifest.stableEntryLists !== undefined && (!Array.isArray(manifest.stableEntryLists) ||
            manifest.stableEntryLists.length > 10000 || new Set(manifest.stableEntryLists).size !== manifest.stableEntryLists.length ||
            manifest.stableEntryLists.some(key => typeof key !== "string" || !/^[^\x00-\x1f]{1,300}$/u.test(key))) ||
        manifest.summarizedItfEntryLists !== undefined && (!Array.isArray(manifest.summarizedItfEntryLists) ||
            manifest.summarizedItfEntryLists.length > 10000 ||
            new Set(manifest.summarizedItfEntryLists).size !== manifest.summarizedItfEntryLists.length ||
            manifest.summarizedItfEntryLists.some(key => typeof key !== "string" ||
                !/^w-itf-[a-z]{3}-[0-9]{4}-[0-9]{1,6}$/i.test(key))) ||
        manifest.identityPatchRevision !== undefined && (!/^[a-f0-9]{40}$/.test(manifest.identityPatchRevision) ||
            manifest.identityPatchRevision !== manifest.sourceRevision) ||
        manifest.canonicalKeyOverrides !== undefined && (!object(manifest.canonicalKeyOverrides) ||
            Object.keys(manifest.canonicalKeyOverrides).length > 10000 || Object.entries(manifest.canonicalKeyOverrides)
                .some(([key, value]) => !key.length || key.length > 200 || /[\x00-\x1f]/.test(key) ||
                    typeof value !== "string" || !value.length || value.length > 200 || /[\x00-\x1f]/.test(value))) ||
        manifest.rankingCheckpointWeeks !== undefined && (!object(manifest.rankingCheckpointWeeks) ||
            Object.keys(manifest.rankingCheckpointWeeks).length > 10000 ||
            Object.entries(manifest.rankingCheckpointWeeks).some(([key, value]) => !day(key) || !HASH.test(value)))) {
        fail("Invalid collector source manifest.");
    }
    const overrides = new Map(Object.entries(manifest.canonicalKeyOverrides || {})), complete = new Set();
    for (const start of overrides.keys()) {
        let current = start; const visited = new Set();
        while (overrides.has(current) && !complete.has(current)) {
            if (visited.has(current)) fail("Canonical key override metadata contains a cycle.");
            visited.add(current); current = overrides.get(current);
        }
        for (const key of visited) complete.add(key);
    }
    const seen = new Set(); let raw = 0, compressed = 0;
    for (const file of manifest.files) {
        if (!object(file) || !files.has(file.name) || seen.has(file.name) || !HASH.test(file.rawSha256) || !HASH.test(file.gzipSha256) ||
            file.storage !== undefined && !["d1", "ranking-assets"].includes(file.storage) ||
            file.storage === "ranking-assets" && !RANKING_SOURCE_FILES.has(file.name) ||
            !Number.isInteger(file.rawBytes) || file.rawBytes < 1 || file.rawBytes > 128 * 1024 * 1024 ||
            !Number.isInteger(file.gzipBytes) || file.gzipBytes < 20 || file.gzipBytes > 96 * 1024 * 1024 ||
            !Array.isArray(file.parts) || !file.parts.length || file.parts.length > 1024 ||
            file.parts.some(part => !object(part) || !HASH.test(part.sha256) || !Number.isInteger(part.bytes) || part.bytes < 1 || part.bytes > 196608) ||
            file.parts.reduce((sum, part) => sum + part.bytes, 0) !== file.gzipBytes) fail("Invalid source file descriptor.");
        seen.add(file.name); raw += file.rawBytes; compressed += file.gzipBytes;
    }
    const external = manifest.files.filter(file => file.storage === "ranking-assets");
    if (external.length && (external.length !== RANKING_SOURCE_FILES.size || !validRankingAssetRef(manifest.rankingAssets)) ||
        !external.length && manifest.rankingAssets !== undefined) fail("Ranking recovery files need a complete immutable asset reference.");
    const fingerprints = [...manifest.files].sort((a, b) => a.name < b.name ? -1 : a.name > b.name ? 1 : 0)
        .map(file => ({ name: file.name, bytes: file.rawBytes, sha256: file.rawSha256 }));
    if (raw !== manifest.totalRawBytes || compressed !== manifest.totalGzipBytes || raw > 256 * 1024 * 1024 ||
        compressed > 96 * 1024 * 1024 || await hash(JSON.stringify(fingerprints)) !== manifest.sourceVersion) fail("Source manifest totals or identity do not match.");
    return manifest;
}

async function validateReleasePlan(db, env, body, source, state) {
    if (!validWtargManifest(body.manifest, body.manifest?.releaseId) ||
        Object.values(body.manifest.resources).reduce((total, resource) => total + resource.parts.length, 0) > 2048) {
        fail("Invalid or oversized public release.");
    }
    if (!["bootstrap", "identities", "history", "rankings-latest"].every(name => body.manifest.resources[name])) {
        fail("The public release is missing an existing website section.");
    }
    const sourceManifest = await validateSource(body.sourceManifest);
    if (body.manifest.sourceVersion !== sourceManifest.sourceVersion) fail("Public release and source checkpoint differ.");
    if (source.summarizedItfEntryLists !== undefined && sourceManifest.summarizedItfEntryLists === undefined) {
        fail("ITF entry summaries must remain in the accepted checkpoint.", 409);
    }
    if (source.calendarPositions !== undefined && json(source.calendarPositions) !== json(sourceManifest.calendarPositions)) {
        fail("Calendar positions must remain in the accepted checkpoint.", 409);
    }
    if ((sourceManifest.inventoryVersion ?? 1) < (source.inventoryVersion ?? 1)) {
        fail("Retired source files cannot be reintroduced by a collector update.", 409);
    }
    if (sourceManifest.identityPatchRevision && env.WTARG_AUTHORED_REVISION !== sourceManifest.identityPatchRevision) {
        fail("A reviewed identity correction requires approval of its exact Git revision.", 409);
    }
    const oldFiles = new Map(source.files.map(file => [file.name, file.rawSha256]));
    const nextFiles = new Map(sourceManifest.files.map(file => [file.name, file.rawSha256]));
    const changedAuthored = [...PROTECTED].some(name => oldFiles.get(name) !== nextFiles.get(name));
    if (changedAuthored && env.WTARG_AUTHORED_REVISION !== sourceManifest.sourceRevision) {
        fail("Authored configuration changed; approve its Git revision before publishing collector data.", 409);
    }
    const base = state.baseReleaseId && await acceptedWtargManifest(db, state.baseReleaseId);
    try { await validateRankingAssets(env, body.manifest, sourceManifest); }
    catch { fail("Ranking assets could not be verified against the release plan.", 409); }
    try { validateWtargResourceBackings(db, body.manifest, base); }
    catch { fail("Resource references must match the accepted base release.", 409); }
    return sourceManifest;
}

function deltaBudget(value) {
    if (!object(value) || Object.keys(value).some(key => !["operations", "batches", "bytes"].includes(key)) ||
        ![value.operations, value.batches, value.bytes].every(Number.isSafeInteger) ||
        value.operations < 0 || value.operations > 80000 || value.batches < 0 || value.batches > 10000 ||
        value.bytes < 0 || value.bytes > 24 * 1024 * 1024 ||
        (value.batches === 0 ? value.operations !== 0 || value.bytes !== 0 :
            value.operations < value.batches || value.operations > value.batches * 8 || value.bytes < value.operations)) {
        fail("Invalid normalized storage budget.");
    }
    return value;
}

async function updatePlan(db, body) {
    const plan = parsed(await snapshot(db, "wtarg:collector_preflight", body.jobId));
    if (!plan) fail("Approve the bounded storage plan before saving collector data.", 409);
    return plan;
}

async function storageProjection(db, manifest, sourceManifest, budget) {
    const blobs = [...new Map(sourceManifest.files.filter(file => file.storage !== "ranking-assets")
        .flatMap(file => file.parts).map(part => [part.sha256, part])).values()];
    const saved = await db.prepare("SELECT scope FROM wta_snapshots WHERE kind='wtarg:source_blob' AND scope IN " +
        "(SELECT json_extract(value,'$.sha256') FROM json_each(?))").bind(json(blobs)).all();
    const known = new Set(saved.results.map(row => row.scope));
    let sourceBytes = 0, sourceRows = 0;
    for (const part of blobs) if (!known.has(part.sha256)) {
        sourceBytes += payloadBytes({ sha256: part.sha256, bytes: part.bytes, base64: "" }) + 4 * Math.ceil(part.bytes / 3);
        sourceRows++;
    }
    const parts = [];
    for (const [name, resource] of Object.entries(manifest.resources)) if (resource.storage === "d1" && !resource.d1ReleaseId) {
        resource.parts.forEach((part, index) => {
            if (part.storedBytes !== undefined && part.storedBytes < part.bytes + 11) fail("Invalid stored resource size.");
            parts.push({ scope: `${manifest.releaseId}:${name}:${index}`, ...part });
        });
    }
    const receipts = parts.length ? await db.prepare("SELECT r.scope,length(CAST(p.payload_json AS BLOB)) AS stored_bytes," +
        "length(CAST(r.payload_json AS BLOB)) AS meta_bytes FROM wta_snapshots r LEFT JOIN wta_snapshots p " +
        "ON p.kind='wtarg:read_part' AND p.scope=r.scope WHERE r.kind='wtarg:read_part_meta' AND r.scope IN " +
        "(SELECT json_extract(value,'$.scope') FROM json_each(?))").bind(json(parts)).all() : { results: [] };
    const knownParts = new Map(receipts.results.map(row => [row.scope, row]));
    let publicBytes = 0, publicRows = 0, publicUploads = 0;
    for (const part of parts) {
        const receipt = knownParts.get(part.scope);
        if (!receipt?.stored_bytes || !receipt?.meta_bytes) publicUploads++;
        if (!receipt?.stored_bytes) {
            publicBytes += part.storedBytes ?? 6 * part.bytes + 11;
            publicRows++;
        }
        if (!receipt?.meta_bytes) { publicBytes += payloadBytes(part); publicRows++; }
    }
    const normalizedGrowthBytes = Math.ceil(budget.bytes * 1.5) + budget.operations * 8192;
    const metadataGrowthBytes = storageCharge((payloadBytes(manifest) + payloadBytes(sourceManifest) + payloadBytes(budget)) * 3, 12);
    const sourceGrowthBytes = storageCharge(sourceBytes, sourceRows);
    const publicGrowthBytes = storageCharge(publicBytes, publicRows);
    const writeReservation = { normalizedBatches: deltaWriteReservation(budget.operations, budget.batches),
        sourceUploads: sourceRows * 2, publicUploads: publicUploads * 4, releaseMetadata: 20 };
    const reservedWrites = Object.values(writeReservation).reduce((total, cost) => total + cost, 0);
    return { sourceGrowthBytes, publicGrowthBytes, normalizedGrowthBytes, metadataGrowthBytes, reservedWrites, writeReservation,
        projectedGrowthBytes: sourceGrowthBytes + publicGrowthBytes + normalizedGrowthBytes + metadataGrowthBytes };
}

async function preflight(db, env, body, now) {
    const { state, source } = await activeJob(db, body, now);
    const sourceManifest = await validateReleasePlan(db, env, body, source, state);
    const budget = deltaBudget(body.deltaBudget);
    const core = { manifest: body.manifest, sourceManifest, deltaBudget: budget };
    const old = parsed(await snapshot(db, "wtarg:collector_preflight", body.jobId));
    if (old) {
        if (json({ manifest: old.manifest, sourceManifest: old.sourceManifest, deltaBudget: old.deltaBudget }) !== json(core)) {
            fail("The approved collector storage plan cannot be replaced.", 409);
        }
        return { approved: true, unchanged: true, ...old.projection };
    }
    const cleanup = parsed(await snapshot(db, "wtarg:collector_gc"));
    if (!cleanup?.complete || cleanup.jobId !== body.jobId || cleanup.leaseHash !== await hash(body.leaseToken) ||
        cleanup.readReleaseId !== state.baseReleaseId || cleanup.checkpointId !== state.baseCheckpointId) {
        fail("Complete a guarded cleanup sweep before preparing collector data.", 409);
    }
    if ((await deltaSummary(db, body.jobId)).batches) fail("Recover pending normalized changes before preparing another plan.", 409);
    const projection = await storageProjection(db, body.manifest, sourceManifest, budget);
    let capacity;
    try {
        capacity = await requireWtargStorage(db, env, projection.projectedGrowthBytes);
        await reserveWrites(db, body, 4, env, now, { required: projection.reservedWrites, websiteOnly: state.websiteOnly });
    } catch (error) {
        if (error.status === 429 || error.status === 507) error.writeReservation = projection.writeReservation;
        throw error;
    }
    await immutablePut(db, "wtarg:collector_preflight", body.jobId, { ...core, projection: { ...projection, ...capacity } }, body, now);
    return { approved: true, ...projection, ...capacity };
}

async function stage(db, env, body, now) {
    const { source, state } = await activeJob(db, body, now);
    if (!Number.isInteger(body.expectedBatches) || body.expectedBatches < 0 || body.expectedBatches > 10000 ||
        !Array.isArray(body.deltaHashes) || body.deltaHashes.length !== body.expectedBatches ||
        body.deltaHashes.some(value => !HASH.test(value))) fail("Invalid normalized batch count.");
    const sourceManifest = await validateReleasePlan(db, env, body, source, state);
    const plan = await updatePlan(db, body);
    if (json(body.manifest) !== json(plan.manifest) || json(sourceManifest) !== json(plan.sourceManifest) ||
        body.expectedBatches !== plan.deltaBudget.batches) fail("The staged data differs from its approved storage plan.", 409);
    const value = { manifest: body.manifest, sourceManifest,
        expectedBatches: body.expectedBatches, deltaHashes: body.deltaHashes };
    const existing = await snapshot(db, "wtarg:collector_stage", body.jobId);
    if (existing) {
        if (existing.payload_json !== json(value)) fail("The staged collector data cannot be replaced.", 409);
        return { staged: true, unchanged: true };
    }
    const journal = await journalState(db, body.jobId);
    const totals = await deltaSummary(db, body.jobId);
    if (journal.entries.length !== body.expectedBatches || journal.entries.some((entry, index) => entry.operationsHash !== body.deltaHashes[index]) ||
        totals.operations !== plan.deltaBudget.operations || totals.operationBytes > plan.deltaBudget.bytes) {
        fail("The staged normalized plan differs from its applied journal.", 409);
    }
    await requireWtargStorage(db, env, storageCharge(payloadBytes(value), 2));
    await reserveWrites(db, body, 4, env, now, { websiteOnly: state.websiteOnly });
    await immutablePut(db, "wtarg:collector_stage", body.jobId, value, body, now);
    return { staged: true };
}

async function savedStage(db, body) {
    const value = parsed(await snapshot(db, "wtarg:collector_stage", body.jobId));
    if (!value) fail("Stage the collector manifests first.", 409);
    return value;
}

async function uploadPart(db, env, body, now) {
    const { state } = await activeJob(db, body, now);
    const stage = await savedStage(db, body), resource = stage.manifest.resources[body.resource];
    if (resource?.storage !== "d1" || resource.d1ReleaseId || !Number.isInteger(body.index) ||
        !resource.parts[body.index] || typeof body.text !== "string") fail("Unknown D1 resource part.");
    const expected = resource.parts[body.index];
    if (bytes(body.text) > PART_LIMIT || bytes(body.text) !== expected.bytes || await hash(body.text) !== expected.sha256) fail("Resource part checksum or size is invalid.");
    const textBytes = payloadBytes({ text: body.text });
    if (expected.storedBytes !== undefined && expected.storedBytes !== textBytes) fail("Stored resource size differs from its approved plan.");
    const scope = `${stage.manifest.releaseId}:${body.resource}:${body.index}`;
    const existing = await snapshot(db, "wtarg:read_part", scope);
    if (existing && existing.payload_json !== json({ text: body.text })) fail("Immutable resource part already differs.", 409);
    const meta = await snapshot(db, "wtarg:read_part_meta", scope);
    if (meta && meta.payload_json !== json(expected)) fail("Immutable resource receipt already differs.", 409);
    if (existing && meta) return { saved: true, unchanged: true };
    await requireWtargStorage(db, env, storageCharge((existing ? 0 : textBytes) +
        (meta ? 0 : payloadBytes(expected)), Number(!existing) + Number(!meta)));
    await reserveWrites(db, body, 4, env, now, { websiteOnly: state.websiteOnly });
    const statements = [];
    if (!existing) statements.push(put(db, "wtarg:read_part", scope, { text: body.text }, body, now));
    if (!meta) statements.push(put(db, "wtarg:read_part_meta", scope, expected, body, now));
    await db.batch(statements);
    return { saved: true };
}

function decodeBase64(value) {
    if (typeof value !== "string" || value.length > 350000 || !/^[A-Za-z0-9+/]*={0,2}$/.test(value)) fail("Invalid compressed source blob.");
    let raw; try { raw = atob(value); } catch { fail("Invalid compressed source blob."); }
    if (btoa(raw) !== value) fail("Source blob must use canonical base64.");
    return Uint8Array.from(raw, character => character.charCodeAt(0));
}

async function uploadBlob(db, env, body, blobId, now) {
    const { state } = await activeJob(db, body, now);
    const value = decodeBase64(body.base64);
    if (body.sha256 !== blobId || body.bytes !== value.byteLength || value.byteLength > 262144 || await hash(value) !== blobId) fail("Source blob checksum or size is invalid.");
    const stage = await savedStage(db, body);
    if (!stage.sourceManifest.files.some(file => file.storage !== "ranking-assets" &&
        file.parts.some(part => part.sha256 === blobId && part.bytes === value.byteLength))) fail("Source blob is not a D1 part in the staged checkpoint.");
    const stored = { sha256: blobId, bytes: value.byteLength, base64: body.base64 };
    if (!await snapshot(db, "wtarg:source_blob", blobId)) {
        await requireWtargStorage(db, env, storageCharge(payloadBytes(stored)));
        await reserveWrites(db, body, 2, env, now, { websiteOnly: state.websiteOnly });
    }
    await immutablePut(db, "wtarg:source_blob", blobId, stored, body, now);
    return { saved: true };
}

async function pace(db, body, now) {
    const { state } = await activeJob(db, body, now);
    if (state.websiteOnly) fail("A website publication cannot request provider access.", 409);
    if (!["itf", "wta"].includes(body.provider) || !["api", "profile", "browser"].includes(body.kind)) fail("Unknown provider pacing class.");
    const interval = body.provider === "wta" ? 1000 : body.kind === "profile" ? 2000 : 13000;
    const source = "wtarg:pace", scope = body.provider;
    await db.prepare("INSERT OR IGNORE INTO wtarg_source_state(source,scope) SELECT ?,? WHERE " + fence)
        .bind(source, scope, ...fenceValues(body, now)).run();
    if (body.backoffMs !== undefined) {
        if (!Number.isInteger(body.backoffMs) || body.backoffMs < 1 || body.backoffMs > 300000) fail("Provider backoff is limited to five minutes.");
        await db.prepare("UPDATE wtarg_source_state SET backoff_until=max(backoff_until,?) WHERE source=? AND scope=? AND " + fence)
            .bind(now + body.backoffMs, source, scope, ...fenceValues(body, now)).run();
        const held = await db.prepare("SELECT not_before,backoff_until FROM wtarg_source_state WHERE source=? AND scope=?").bind(source, scope).first();
        return { granted: false, waitMs: Math.max(1, Math.max(held.not_before, held.backoff_until) - now) };
    }
    const previous = await db.prepare("SELECT not_before,backoff_until,last_checked_at FROM wtarg_source_state WHERE source=? AND scope=?").bind(source, scope).first();
    const available = Math.max(previous?.not_before || 0, previous?.backoff_until || 0,
        previous?.last_checked_at ? Date.parse(previous.last_checked_at) + interval : 0);
    if (available > now) return { granted: false, waitMs: available - now };
    const granted = await db.prepare("UPDATE wtarg_source_state SET not_before=?,last_checked_at=? WHERE source=? AND scope=? " +
        "AND last_checked_at IS ? AND not_before<=? AND backoff_until<=? AND " + fence + " RETURNING not_before")
        .bind(now + interval, iso(now), source, scope, previous?.last_checked_at || null, now, now, ...fenceValues(body, now)).first();
    if (granted) return { granted: true, waitMs: 0 };
    const row = await db.prepare("SELECT not_before,backoff_until FROM wtarg_source_state WHERE source=? AND scope=?").bind(source, scope).first();
    return { granted: false, waitMs: Math.max(1, (Math.max(row?.not_before || 0, row?.backoff_until || 0) - now)) };
}

async function directoryPage(db, body, now) {
    if (typeof body.name !== "string" || !Number.isInteger(body.page) || body.page < 0 || body.page >= 48) {
        fail("Invalid WTA directory search.");
    }
    const request = { ...body, provider: "wta", kind: "api", backoffMs: undefined };
    const grant = await pace(db, request, now);
    if (!grant.granted) return grant;
    try {
        const data = await createSharedIO(db).fetchJSON("/tennis/players",
            { name: body.name, page: body.page, pageSize: 100 }, { saveSource: false });
        return { granted: true, ...data };
    } catch (error) {
        if ([401, 403, 429].includes(error.wtaStatus)) await pace(db, { ...request, backoffMs: 60000 }, now);
        return { granted: true, providerStatus: error.wtaStatus || 0 };
    }
}

async function retiredDraws(db, now) {
    // The public catalogue retains yesterday's editions. Include the preceding seven
    // days of retirements while the original singles sheets are still available.
    const today = new Intl.DateTimeFormat("en-CA", { timeZone: "Europe/Madrid",
        year: "numeric", month: "2-digit", day: "2-digit" }).format(new Date(now));
    const date = days => new Date(Date.parse(today) - days * 86400000).toISOString().slice(0, 10);
    const from = date(8), through = date(2);
    const { results } = await db.prepare(`SELECT kind,scope,
        CASE WHEN kind='wtarg:wta_bracket' THEN json_remove(payload_json,'$.draws.MDD')
             ELSE payload_json END AS data
        FROM wta_snapshots WHERE kind IN ('wtarg:wta_bracket','wtarg:itf_draw_index') AND expires_at>?
        AND json_extract(payload_json,'$.end_date') BETWEEN ? AND ?
        AND (kind='wtarg:wta_bracket' OR json_extract(payload_json,'$.type') IN ('MDS','QS'))
        ORDER BY kind,scope`).bind(now, from, through).all();
    const wta = [], itf = [];
    for (const { kind, scope, data } of results) {
        const event = JSON.parse(data);
        if (kind === "wtarg:wta_bracket") {
            if (event.level === "Grand Slam" || event.level === "Finals") continue;
            if (scope.startsWith("2084:") && (!event.grouped || !event.complete)) continue;
            wta.push({ scope, event });
        } else {
            itf.push({ scope, event });
        }
    }
    return { from, through, wta, itf };
}

async function verifiedWtn(db, env, body, now) {
    await activeJob(db, body, now);
    if (!Array.isArray(body.observations) || body.observations.length > 12) fail("At most 12 singles observations are accepted.");
    let saved = 0;
    const parts = Object.fromEntries(new Intl.DateTimeFormat("en", { timeZone: "Europe/Madrid", year: "numeric", month: "2-digit", day: "2-digit" })
        .formatToParts(new Date(now)).map(part => [part.type, part.value]));
    const today = `${parts.year}-${parts.month}-${parts.day}`;
    for (const item of body.observations) {
        const observation = item?.observation;
        const allowed = new Set(["name", "country", "wtn", "source", "profile_url", "retrieved_at", "source_key",
            "observed_on", "no_wtn_checked_at", "last_profile_url"]);
        if (!/^800\d+$/.test(item?.playerId || "") || !object(observation) || Object.keys(observation).some(key => !allowed.has(key)) ||
            bytes(json(observation)) > 6000) fail("Only verified singles profile observations are accepted.");
        const value = Number(observation.wtn);
        const negative = day(observation.no_wtn_checked_at);
        const observed = observation.observed_on || (typeof observation.retrieved_at === "string" ? observation.retrieved_at.slice(0, 10) : "");
        const positive = observation.source === "profile" && typeof observation.wtn !== "boolean" && Number.isFinite(value) &&
            value > 0 && value <= 40 && day(observed) && (day(observation.retrieved_at) || timestamp(observation.retrieved_at));
        if (!positive && !negative) fail("WTN observation provenance is incomplete.");
        if (positive && observed > today || negative && observation.no_wtn_checked_at > today) fail("A verified profile observation cannot be dated in the future.");
        let url;
        try { url = new URL(negative ? observation.last_profile_url : observation.profile_url); } catch { fail("A verified singles profile link is required."); }
        if (url.protocol !== "https:" || !["www.itftennis.com", "www.world.tennis", "world.tennis"].includes(url.hostname) ||
            url.username || url.password || url.search || url.hash || url.href.length > 500 ||
            !new RegExp(`^/en/players/[a-z0-9-]+/${item.playerId}/[a-z]{2,3}/(?:wt/s/overview|jt/s)/?$`, "i").test(url.pathname)) {
            fail("The verified profile link is not an official singles player profile.");
        }
        const old = parsed(await snapshot(db, "wtarg:verified_wtn", item.playerId));
        const previous = old?.observation || {};
        const observationFields = ["wtn", "source", "source_key", "profile_url", "retrieved_at", "observed_on"];
        const priority = record => [String(record.observed_on || (record.source === "entry_list" ? "" : record.retrieved_at) || ""), record.source === "profile" ? "1" : "0"].join(":");
        let merged = { ...previous, ...(observation.name ? { name: observation.name } : {}), ...(observation.country ? { country: observation.country } : {}) };
        const hasPrior = Number(previous.wtn) > 0 && Number(previous.wtn) <= 40;
        if (!hasPrior || priority(observation) >= priority(previous)) {
            for (const field of observationFields) delete merged[field];
            for (const field of observationFields) if (Object.hasOwn(observation, field)) merged[field] = observation[field];
        }
        if (negative && observation.no_wtn_checked_at >= (previous.no_wtn_checked_at || "")) {
            merged.no_wtn_checked_at = observation.no_wtn_checked_at;
            merged.last_profile_url = observation.last_profile_url;
        } else if (positive && observed >= (previous.no_wtn_checked_at || "")) {
            delete merged.no_wtn_checked_at;
            merged.last_profile_url = observation.profile_url;
        }
        if (json(merged) === json(previous)) continue;
        const valueToSave = { playerId: item.playerId, observation: merged, verifiedAt: iso(now), jobId: body.jobId };
        await requireWtargStorage(db, env, storageCharge(payloadBytes(valueToSave)));
        await db.batch([put(db, "wtarg:verified_wtn", item.playerId, valueToSave, body, now)]); saved++;
    }
    return { saved };
}

async function heartbeat(db, body, now) {
    const { row, state } = await activeJob(db, body, now, true);
    if (body.state !== undefined && !["collecting", "publishing"].includes(body.state)) fail("Unknown collector progress state.");
    const progress = safeMessage(body.progress) || state.progress || "";
    const renewed = await db.prepare("UPDATE wtarg_jobs SET lease_until=?,payload_json=json_set(payload_json,'$.phase'," +
        "CASE WHEN json_extract(payload_json,'$.phase')='repairing' THEN 'repairing' ELSE ? END,'$.progress',?) " +
        "WHERE job_key=? AND " + fence + " RETURNING lease_until")
        .bind(Math.min(now + LEASE, row.job_expires_at), body.state || state.phase, progress, JOB, ...fenceValues(body, now)).first();
    if (!renewed) fail("Collector lease expired or changed.", 409);
    return { leaseUntil: renewed.lease_until };
}

function validDirectory(cache, now) {
    const name = value => typeof value === "string" && value.trim() && value.length <= 160;
    const today = new Intl.DateTimeFormat("en-CA", { timeZone: "Europe/Madrid",
        year: "numeric", month: "2-digit", day: "2-digit" }).format(new Date(now));
    const past = value => day(value) && value <= today;
    return object(cache) && payloadBytes(cache) <= 500000 && Object.entries(cache).every(([id, entry]) =>
        /^800\d{1,12}$/.test(id) && object(entry) &&
        (entry.firstPlayed === undefined || past(entry.firstPlayed)) &&
        (entry.checked === undefined ? past(entry.firstPlayed) && object(entry.matches) && !Object.keys(entry.matches).length
            : past(entry.checked)) &&
        name(entry.name) && typeof entry.country === "string" && /^(?:[A-Z]{3})?$/.test(entry.country) &&
        object(entry.matches) && Object.entries(entry.matches).every(([wta, fullName]) =>
            /^[1-9]\d{0,14}$/.test(wta) && name(fullName)));
}

async function publicationEmails(env, body, now, state, available) {
    const db = env.ENTRY_LISTS_DB;
    const bindings = fenceValues(body, now);
    const statements = [], receipt = {};
    const emails = [];
    if (body.pointsEmail !== undefined) {
        const report = body.pointsEmail;
        if (!object(report) || typeof report.body !== "string" || !report.body.trim() ||
            (report.cutoff !== null && !day(report.cutoff))) fail("Invalid Points Breakdown email.");
        emails.push(["pointsQueued", await pointsEmail(env, body.jobId, report, now, fence, bindings)]);
    }
    if (body.identityEmail !== undefined) {
        const review = body.identityEmail;
        if (typeof review !== "string" || !review.trim()) {
            fail("Invalid player identity email.");
        }
        emails.push(["identityQueued", sourceEmail(env, `identities-${body.jobId}`, "WTARG player identities",
            [], now, fence, bindings, review.trim())]);
    }
    if (body.wtnEmail !== undefined) {
        if (typeof body.wtnEmail !== "string" || !body.wtnEmail.trim()) fail("Invalid singles WTN email.");
        const email = await wtnEmail(env, body.jobId, body.wtnEmail, now, fence, bindings);
        if (email?.confirmed) receipt.wtnQueued = true;
        else emails.push(["wtnQueued", email]);
    }
    if (body.entryDuplicateEmail !== undefined) {
        const report = body.entryDuplicateEmail;
        if (typeof report !== "string" || !report.trim()) fail("Invalid duplicate entry player email.");
        emails.push(["entryDuplicatesQueued", sourceEmail(env, `entry-duplicates-${body.jobId}`,
            "WTARG entry list update", [], now, fence, bindings, report.trim())]);
    }
    if (body.wtaDirectory !== undefined) {
        if (state.websiteOnly || !validDirectory(body.wtaDirectory, now)) fail("Invalid WTA directory review cache.");
        // Save the search results in the same fenced batch as the review notification.
        emails.push(["directorySaved", { bytes: payloadBytes(body.wtaDirectory),
            statement: put(db, WTA_DIRECTORY, "global", body.wtaDirectory, body, now) }]);
    }
    for (const [flag, email] of emails) {
        if (flag === "directorySaved" && body.identityEmail && !receipt.identityQueued) continue;
        if (!email || storageCharge(email.bytes) > available) continue;
        try { await reserveWrites(db, body, 1, env, now, { websiteOnly: state.websiteOnly }); }
        catch (error) {
            if (error.status !== 429) throw error;
            break;
        }
        available -= storageCharge(email.bytes);
        statements.push(email.statement);
        receipt[flag] = true;
    }
    return { statements, receipt };
}

async function finish(db, env, body, now) {
    const { state } = await activeJob(db, body, now, true);
    if (body.state === "unchanged" && state.itfOnly) {
        if ((await journalState(db, body.jobId)).remaining) fail("Unpublished changes require rollback.", 409);
        const next = { ...state, phase: "complete", progress: "Saved data is current." };
        const emails = body.identityEmail === undefined && body.entryDuplicateEmail === undefined &&
            body.wtnEmail === undefined && body.wtaDirectory === undefined ? { statements: [], receipt: {} } :
            await publicationEmails(env, { jobId: body.jobId, leaseToken: body.leaseToken,
                wtaDirectory: body.wtaDirectory,
                identityEmail: body.identityEmail, entryDuplicateEmail: body.entryDuplicateEmail, wtnEmail: body.wtnEmail },
                now, state, (await wtargStorage(db, env)).availableBytes);
        const close = db.prepare("UPDATE wtarg_jobs SET status='complete',payload_json=?,error=NULL," +
            "lease_token=NULL,lease_until=0 WHERE job_key=? AND " + fence + " RETURNING status")
            .bind(json(next), JOB, ...fenceValues(body, now));
        const results = await db.batch([...emails.statements, close]);
        if (!results.at(-1).results.length) fail("Collector lease expired or changed.", 409);
        return { needsRollback: false, ...emails.receipt };
    }
    if (!["failed", "partial"].includes(body.state)) fail("Only a failed or partial collector is finished without publication.");
    const journal = await journalState(db, body.jobId);
    const needsRollback = journal.remaining > 0;
    const next = { ...state, phase: needsRollback ? "repairing" : body.state,
        progress: needsRollback ? "Restoring the previous saved data." : "Saved data was kept after an incomplete update.",
        failedState: body.state, finishedAt: now };
    const error = body.state === "partial" ? "The collector returned incomplete data. The previous saved version was kept."
        : "The collector could not finish. The previous saved version was kept.";
    const statements = [db.prepare("UPDATE wtarg_jobs SET status=?,payload_json=?,error=?,lease_token=?,lease_until=? WHERE job_key=? AND " + fence)
        .bind(needsRollback ? "running" : "failed", json(next), error, needsRollback ? body.leaseToken : null,
            needsRollback ? Math.min(now + LEASE, now + INTERVAL) : 0, JOB, ...fenceValues(body, now))];
    if (body.details !== undefined) {
        if (payloadBytes(body.details) > 65536) fail("Collector diagnostics exceed their emergency reserve.");
        statements.unshift(put(db, "wtarg:collector_diagnostic", body.jobId,
            { state: body.state, details: body.details }, body, now));
    }
    await db.batch(statements);
    return { needsRollback };
}

async function rollback(db, body, now) {
    const { state } = await activeJob(db, body, now, true);
    if (state.phase !== "repairing") fail("This collector is not restoring an interrupted update.", 409);
    const result = await rollbackDelta(db, body, now);
    const journal = await journalState(db, body.jobId);
    if (!journal.remaining) {
        const next = { ...state, phase: state.failedState || "failed", progress: "The previous saved data was restored." };
        await db.prepare("UPDATE wtarg_jobs SET status='failed',lease_token=NULL,lease_until=0,payload_json=? WHERE job_key=? AND " + fence)
            .bind(json(next), JOB, ...fenceValues(body, now)).run();
    }
    return { ...result, remaining: journal.remaining, complete: journal.remaining === 0 };
}

async function commit(db, env, body, now) {
    const outcome = body.outcome || "success";
    if (!["success", "degraded"].includes(outcome)) fail("Only a validated success or degraded transaction can be published.");
    const receipt = parsed(await snapshot(db, "wtarg:collector_receipt", body.jobId || ""));
    if (receipt && receipt.leaseHash === await hash(body.leaseToken || "")) return { committed: true,
        releaseId: receipt.releaseId, sourceVersion: receipt.sourceVersion, outcome: receipt.outcome || "success",
        pointsQueued: !!receipt.pointsQueued, identityQueued: !!receipt.identityQueued, wtnQueued: !!receipt.wtnQueued,
        entryDuplicatesQueued: !!receipt.entryDuplicatesQueued, alreadyCommitted: true };
    const { state } = await activeJob(db, body, now);
    const staged = await savedStage(db, body), manifest = staged.manifest;
    try { await validateRankingWeekIndex(db, await validateRankingAssets(env, manifest, staged.sourceManifest)); }
    catch { fail("Ranking assets are unavailable; the saved release was retained.", 409); }
    const journal = await journalState(db, body.jobId);
    if (journal.batches !== staged.expectedBatches || journal.entries.some((entry, index) => entry.operationsHash !== staged.deltaHashes[index])) {
        fail("Normalized update batches are incomplete or differ from the staged plan.", 409);
    }
    const requiredParts = [];
    for (const [name, resource] of Object.entries(manifest.resources)) if (resource.storage === "d1" && !resource.d1ReleaseId) {
        resource.parts.forEach((part, index) => requiredParts.push({ scope: `${manifest.releaseId}:${name}:${index}`, ...part }));
    }
    const requiredBlobs = [...new Map(staged.sourceManifest.files.filter(file => file.storage !== "ranking-assets")
        .flatMap(file => file.parts).map(part => [part.sha256, part])).values()];
    for (const [kind, required] of [["wtarg:read_part_meta", requiredParts], ["wtarg:source_blob", requiredBlobs.map(part => ({ scope: part.sha256, ...part }))]]) {
        const saved = await db.prepare("SELECT s.scope,json_extract(s.payload_json,'$.bytes') AS bytes," +
            "json_extract(s.payload_json,'$.sha256') AS sha256 FROM wta_snapshots s JOIN json_each(?) r " +
            "ON s.scope=json_extract(r.value,'$.scope') WHERE s.kind=?").bind(json(required), kind).all();
        const byScope = new Map(saved.results.map(row => [row.scope, row]));
        if (required.some(part => byScope.get(part.scope)?.bytes !== part.bytes || byScope.get(part.scope)?.sha256 !== part.sha256)) {
            fail("Staged public data or compressed source checkpoint is incomplete.", 409);
        }
    }
    const existing = await snapshot(db, "wtarg:read_manifest", manifest.releaseId);
    if (existing && existing.payload_json !== json(manifest)) fail("An accepted release cannot be replaced.", 409);
    const sourceExisting = await snapshot(db, "wtarg:source_manifest", manifest.releaseId);
    if (sourceExisting && sourceExisting.payload_json !== json(staged.sourceManifest)) fail("An accepted source checkpoint cannot be replaced.", 409);
    const capacity = await requireWtargStorage(db, env, storageCharge(payloadBytes(manifest) + payloadBytes(staged.sourceManifest), 10));
    await reserveWrites(db, body, 12, env, now, { websiteOnly: state.websiteOnly });
    const emails = await publicationEmails(env, body, now, state, capacity.limitBytes - capacity.projectedBytes);
    const current = { schemaVersion: 1, releaseId: manifest.releaseId };
    const next = { ...state, phase: outcome === "degraded" ? "partial" : "complete", finishedAt: now,
        progress: outcome === "degraded" ? "Saved data was updated with warnings; some sources may be older." : "Saved data was updated.",
        previousReleaseId: state.baseReleaseId };
    const guardScope = body.jobId;
    const guard = db.prepare("INSERT INTO wta_snapshots(kind,scope,payload_json,fetched_at,expires_at) VALUES" +
        "('wtarg:publish_guard',?,CASE WHEN " + fence + " AND EXISTS (SELECT 1 FROM wta_snapshots " +
        "WHERE kind='wtarg:source_current' AND scope='global' AND json_extract(payload_json,'$.sourceVersion')=? " +
        "AND COALESCE(json_extract(payload_json,'$.checkpointId'),json_extract(payload_json,'$.sourceVersion'))=?) " +
        "THEN '{}' ELSE '[' END,?,NULL)").bind(guardScope, ...fenceValues(body, now), state.baseSourceVersion,
            state.baseCheckpointId || state.baseSourceVersion, iso(now));
    await db.batch([
        guard,
        put(db, "wtarg:read_manifest", manifest.releaseId, manifest, body, now),
        put(db, "wtarg:read_accepted", manifest.releaseId, { schemaVersion: 1, releaseId: manifest.releaseId,
            manifestSha256: await hash(json(manifest)) }, body, now),
        put(db, "wtarg:source_manifest", manifest.releaseId, staged.sourceManifest, body, now),
        put(db, "wtarg:source_current", "global", { schemaVersion: 1, sourceVersion: staged.sourceManifest.sourceVersion,
            checkpointId: manifest.releaseId }, body, now),
        put(db, "wtarg:read_current", "global", current, body, now),
        put(db, "wtarg:collector_receipt", body.jobId, { leaseHash: await hash(body.leaseToken), releaseId: manifest.releaseId,
            sourceVersion: staged.sourceManifest.sourceVersion, outcome, ...emails.receipt }, body, now),
        ...emails.statements,
        ...(state.baseReleaseId ? [put(db, "wtarg:read_previous", "global", { schemaVersion: 1, releaseId: state.baseReleaseId }, body, now)] : []),
        put(db, "wtarg:source_previous", "global", { schemaVersion: 1, sourceVersion: state.baseSourceVersion,
            checkpointId: state.baseCheckpointId || state.baseSourceVersion }, body, now),
        db.prepare("DELETE FROM wta_snapshots WHERE kind='wtarg:delta_journal' AND scope>=? AND scope<? AND " + fence)
            .bind(body.jobId + ":", body.jobId + ";", ...fenceValues(body, now)),
        db.prepare("DELETE FROM wta_snapshots WHERE kind='wtarg:delta_totals' AND scope=? AND " + fence)
            .bind(body.jobId, ...fenceValues(body, now)),
        db.prepare("DELETE FROM wta_snapshots WHERE kind='wtarg:publish_guard' AND scope=?").bind(guardScope),
        db.prepare("UPDATE wtarg_source_state SET last_success_at=? WHERE source=? AND scope='global' AND " + fence)
            .bind(iso(now), CONTROL, ...fenceValues(body, now)),
        db.prepare("UPDATE wtarg_jobs SET status='complete',lease_token=NULL,lease_until=0,last_success_at=?,error=NULL,payload_json=? WHERE job_key=? AND " + fence)
            .bind(iso(now), json(next), JOB, ...fenceValues(body, now)),
    ]);
    return { committed: true, releaseId: manifest.releaseId, sourceVersion: staged.sourceManifest.sourceVersion,
        outcome, ...emails.receipt };
}

async function privateSource(db, env, route, request) {
    if (request.method !== "GET") fail("Use POST with a source blob identifier to upload compressed content.", 405);
    if (route.blob) {
        const source = await currentSource(db);
        if (source) {
            const external = await rankingSourceBlob(env, source, route.blob);
            if (external) return external;
        }
        const blob = parsed(await snapshot(db, "wtarg:source_blob", route.blob));
        if (!blob) fail("Source blob is not available.", 404);
        return blob;
    }
    return { manifest: await currentSource(db), ...await wtnPage(db, "") };
}

async function wtnPage(db, cursor) {
    if (cursor !== "" && !/^800\d+$/.test(cursor || "")) fail("Invalid singles WTN page cursor.");
    const observations = await db.prepare("SELECT scope,payload_json FROM wta_snapshots WHERE kind='wtarg:verified_wtn' AND scope>? ORDER BY scope LIMIT 51")
        .bind(cursor).all();
    const records = observations.results.slice(0, 50);
    const wtnObservations = Object.fromEntries(records.map(row => [row.scope, JSON.parse(row.payload_json).observation]));
    return { wtnObservations, nextWtnCursor: observations.results.length > 50 ? records.at(-1).scope : null };
}

async function garbageCollect(db, env, body, now) {
    const limit = body.limit === undefined ? 20 : body.limit;
    if (!Number.isInteger(limit) || limit < 1 || limit > 50) fail("Collector cleanup is limited to 50 rows per request.");
    const [row, currentRead, previousRead, currentCheckpoint, previousCheckpoint] = await Promise.all([
        jobRow(db), snapshot(db, "wtarg:read_current"), snapshot(db, "wtarg:read_previous"),
        snapshot(db, "wtarg:source_current"), snapshot(db, "wtarg:source_previous"),
    ]);
    const state = parsed(row) || {};
    const currentReadId = parsed(currentRead)?.releaseId;
    const currentSourcePointer = parsed(currentCheckpoint);
    if (!HASH.test(currentReadId || "") || !HASH.test(currentSourcePointer?.sourceVersion || "")) {
        fail("An approved source and public baseline are required before cleanup.", 409);
    }
    const [stageRow, planRow] = state.jobId ? await Promise.all([
        snapshot(db, "wtarg:collector_stage", state.jobId), snapshot(db, "wtarg:collector_preflight", state.jobId),
    ]) : [null, null];
    const pending = state.jobId ? await deltaSummary(db, state.jobId) : { batches: 0 };
    const live = row?.status === "running" && row.lease_until > now && row.job_expires_at > now;
    const keepStage = !!state.jobId && (live || pending.batches > 0);
    const staged = keepStage ? [parsed(stageRow), parsed(planRow)].filter(Boolean) : [];
    const readIds = new Set([currentReadId, parsed(previousRead)?.releaseId].filter(Boolean));
    const manifests = new Map();
    for (const id of readIds) {
        const manifest = await acceptedWtargManifest(db, id);
        if (!manifest) fail("Accepted public data could not be verified before cleanup.", 409);
        manifests.set(id, manifest);
    }
    for (const stage of staged) {
        if (!validWtargManifest(stage.manifest, stage.manifest?.releaseId)) fail("Invalid staged cleanup inventory.", 409);
        manifests.set(stage.manifest.releaseId, stage.manifest);
    }
    const metadataIds = new Set();
    const partScopes = new Set();
    for (const manifest of manifests.values()) {
        metadataIds.add(manifest.releaseId);
        for (const [name, resource] of Object.entries(manifest.resources)) {
            const owner = resource.storage === "asset" ? resource.assetReleaseId || manifest.releaseId :
                resource.d1ReleaseId || manifest.releaseId;
            metadataIds.add(owner);
            if (resource.storage === "d1") resource.parts.forEach((_part, index) => partScopes.add(`${owner}:${name}:${index}`));
        }
    }
    const sourceIds = new Set();
    const sourceManifests = [];
    for (const pointer of [currentSourcePointer, parsed(previousCheckpoint)].filter(Boolean)) {
        const id = pointer.checkpointId || pointer.sourceVersion;
        if (!HASH.test(id || "")) fail("Invalid accepted source pointer before cleanup.", 409);
        const manifest = parsed(await snapshot(db, "wtarg:source_manifest", id));
        if (!manifest || manifest.sourceVersion !== pointer.sourceVersion) fail("Accepted source inventory is missing.", 409);
        await validateSource(manifest);
        sourceIds.add(id); sourceManifests.push(manifest);
    }
    for (const stage of staged) {
        sourceManifests.push(await validateSource(stage.sourceManifest));
        sourceIds.add(stage.manifest.releaseId);
    }
    const keepBlobs = new Set(sourceManifests.flatMap(manifest => manifest.files.filter(file => file.storage !== "ranking-assets")
        .flatMap(file => file.parts.map(part => part.sha256))));
    const kinds = ["wtarg:read_part", "wtarg:read_part_meta", "wtarg:read_manifest", "wtarg:read_accepted",
        "wtarg:source_manifest", "wtarg:source_blob", "wtarg:collector_stage", "wtarg:collector_preflight",
        "wtarg:collector_diagnostic", "wtarg:collector_receipt"];
    const cursor = parsed(await snapshot(db, "wtarg:collector_gc")) || { kind: "", scope: "" };
    const rows = await db.prepare("SELECT s.kind,s.scope,s.fetched_at,EXISTS(SELECT 1 FROM wta_snapshots a " +
        "WHERE a.kind='wtarg:read_accepted' AND a.scope=substr(s.scope,1,64)) AS accepted FROM wta_snapshots s WHERE s.kind IN (" +
        kinds.map(() => "?").join(",") + ") AND (s.kind>? OR (s.kind=? AND s.scope>?)) ORDER BY s.kind,s.scope LIMIT 1000")
        .bind(...kinds, cursor.kind, cursor.kind, cursor.scope).all();
    const deletions = [];
    let last = null;
    for (const candidate of rows.results) {
        last = { kind: candidate.kind, scope: candidate.scope };
        const age = now - Date.parse(candidate.fetched_at);
        if (!Number.isFinite(age)) fail("Invalid cleanup row age; saved data was kept.", 409);
        let remove = false;
        if (candidate.kind === "wtarg:read_part" || candidate.kind === "wtarg:read_part_meta") {
            remove = !partScopes.has(candidate.scope) && (!candidate.accepted || age > 3600000);
        } else if (candidate.kind === "wtarg:read_manifest" || candidate.kind === "wtarg:read_accepted") {
            remove = !metadataIds.has(candidate.scope) && (!candidate.accepted || age > 3600000);
        } else if (candidate.kind === "wtarg:source_manifest") remove = !sourceIds.has(candidate.scope);
        else if (candidate.kind === "wtarg:source_blob") remove = !keepBlobs.has(candidate.scope);
        else if (candidate.kind === "wtarg:collector_stage" || candidate.kind === "wtarg:collector_preflight") {
            remove = !keepStage || candidate.scope !== state.jobId;
        } else remove = age > 7 * 86400000;
        if (remove) deletions.push(candidate);
        if (deletions.length >= limit) break;
    }
    const nextCursor = last && (deletions.length >= limit || rows.results.length === 1000) ? last : { kind: "", scope: "" };
    const continuation = nextCursor.kind !== "";
    const checkpointId = currentSourcePointer.checkpointId || currentSourcePointer.sourceVersion;
    const marker = { ...nextCursor, complete: !continuation, jobId: state.jobId || null,
        leaseHash: await hash(row?.lease_token || ""), readReleaseId: currentReadId, checkpointId };
    const pointerGuards = [
        ["wtarg:read_current", "global", currentRead], ["wtarg:read_previous", "global", previousRead],
        ["wtarg:source_current", "global", currentCheckpoint], ["wtarg:source_previous", "global", previousCheckpoint],
        ["wtarg:collector_stage", state.jobId || "", stageRow], ["wtarg:collector_preflight", state.jobId || "", planRow],
    ];
    const unchanged = NO_ADMIN + " AND (SELECT payload_json FROM wtarg_jobs WHERE job_key='wtarg:collector:global') IS ? " +
        "AND (SELECT lease_token FROM wtarg_jobs WHERE job_key='wtarg:collector:global') IS ? " +
        "AND (SELECT lease_until FROM wtarg_jobs WHERE job_key='wtarg:collector:global') IS ? " +
        pointerGuards.map(() => "AND (SELECT payload_json FROM wta_snapshots WHERE kind=? AND scope=?) IS ?").join(" ");
    const values = [row?.payload_json || null, row?.lease_token || null, row?.lease_until ?? null,
        ...pointerGuards.flatMap(([kind, scope, saved]) => [kind, scope, saved?.payload_json || null])];
    const websiteOnly = body.websiteOnly === true && (!live || state.websiteOnly === true);
    const budgetLimit = collectorWriteBudget(env, now, websiteOnly);
    const budgetScope = writeBudgetScope(now, paidPublication(env, now, websiteOnly));
    const oldBudget = await db.prepare("SELECT payload_json FROM wtarg_source_state WHERE source=? AND scope=?")
        .bind(CONTROL, budgetScope).first();
    const reserved = parsed(oldBudget)?.reserved || 0;
    const charge = deletions.length * 2 + 12;
    if (!Number.isSafeInteger(reserved) || reserved < 0 || reserved + charge > budgetLimit) {
        fail("The collector cleanup write reserve is exhausted; collection remains stopped.", 429);
    }
    const guard = db.prepare("INSERT INTO wta_snapshots(kind,scope,payload_json,fetched_at,expires_at) VALUES(" +
        "'wtarg:collector_gc_guard','global',CASE WHEN " + unchanged + " AND (SELECT payload_json FROM wtarg_source_state " +
        "WHERE source=? AND scope=?) IS ? THEN '{}' ELSE '[' END,?,NULL)")
        .bind(...values, CONTROL, budgetScope, oldBudget?.payload_json || null, iso(now));
    try {
        const results = await db.batch([
            guard,
            db.prepare("INSERT INTO wtarg_source_state(source,scope,payload_json) VALUES(?,?,?) " +
                "ON CONFLICT(source,scope) DO UPDATE SET payload_json=excluded.payload_json")
                .bind(CONTROL, budgetScope, json({ reserved: reserved + charge })),
            db.prepare("DELETE FROM wta_snapshots WHERE (kind,scope,fetched_at) IN (" +
                "SELECT json_extract(value,'$.kind'),json_extract(value,'$.scope'),json_extract(value,'$.fetched_at') " +
                "FROM json_each(?))").bind(json(deletions)),
            db.prepare("INSERT INTO wta_snapshots(kind,scope,payload_json,fetched_at,expires_at) " +
                "VALUES('wtarg:collector_gc','global',?,?,NULL) ON CONFLICT(kind,scope) DO UPDATE SET " +
                "payload_json=excluded.payload_json,fetched_at=excluded.fetched_at").bind(json(marker), iso(now)),
            db.prepare("DELETE FROM wta_snapshots WHERE kind='wtarg:collector_gc_guard' AND scope='global'"),
        ]);
        return { scanned: rows.results.length, deleted: results[2].meta?.changes || 0, continuation, complete: !continuation };
    } catch {
        // A heartbeat, pointer change or another cleanup wins safely; repeat without advancing its cursor.
        return { scanned: rows.results.length, deleted: 0, continuation: true, complete: false };
    }
}

export async function wtargCollectorResponse(request, env, headers = {}, now = Date.now()) {
    const route = getWtargCollectorRoute(new URL(request.url).pathname);
    const responseHeaders = { ...headers, "Cache-Control": "no-store", "X-Content-Type-Options": "nosniff" };
    if (route && !route.public) for (const key of Object.keys(responseHeaders)) if (key.toLowerCase().startsWith("access-control-")) delete responseHeaders[key];
    const reply = (value, status = 200) => Response.json(value, { status, headers: responseHeaders });
    try {
        if (!route) fail("Unknown WTARG collector route.", 404);
        if (!route.public) await authorized(request, env);
        if (!route.method.split(", ").includes(request.method)) fail("Method not allowed.", 405);
        if (!env.ENTRY_LISTS_DB) fail("WTARG collection storage is unavailable.", 503);
        const db = env.ENTRY_LISTS_DB;
        if (route.operation === "status") return reply(await statusState(db, env, now));
        if (route.operation === "update-email") {
            if (request.method === "GET") return reply(await recentSourceAlerts(db));
            const result = await queueUpdateEmail(db, env, await readBody(request), now);
            return reply(result, result.state === "queued" ? 202 : 200);
        }
        if (request.method === "POST" && await snapshot(db, "wtarg:admin_lock")) {
            fail("WTARG migration maintenance is active. Saved data remains available.", 409);
        }
        if (route.operation === "storage") return reply(await wtargStorage(db, env));
        if (route.operation === "write-budget") return reply(await writeBudgetStatus(db, env, now));
        if (route.operation === "archive-draws") return reply(await retiredDraws(db, now));
        if (route.operation === "itf-drawsheet") return reply(await readItfDrawSource(db, env, route.key, now));
        if (route.operation === "draw-identities") return reply(await drawIdentityPage(db, route, now));
        if (route.operation === "itf-player-details") return reply(await readCollectedItfProfiles(db));
        if (route.operation === "order-of-play" && request.method === "GET") return reply(await readOrderOfPlay(db));
        if (route.operation === "source" && request.method === "GET") return reply(await privateSource(db, env, route, request));
        const body = await readBody(request);
        if (route.operation === "tournament-source-baselines") return reply(await tournamentSourceBaselines(db, body, now));
        if (route.operation === "itf-request-audit") return reply(await saveNativeItfAudit(db, env, body, now));
        if (route.operation === "order-of-play") return reply(await saveOrderOfPlay(db, env, body, now));
        if (route.operation === "claim") return reply(await claim(db, env, body, now));
        if (route.operation === "heartbeat") return reply(await heartbeat(db, body, now));
        if (route.operation === "preflight") return reply(await preflight(db, env, body, now));
        if (route.operation === "stage") return reply(await stage(db, env, body, now));
        if (route.operation === "part") return reply(await uploadPart(db, env, body, now));
        if (route.operation === "source" && route.blob) return reply(await uploadBlob(db, env, body, route.blob, now));
        if (route.operation === "delta") {
            const { state } = await activeJob(db, body, now);
            if (!Number.isInteger(body.batchId) || body.batchId < 0 || body.batchId >= 10000) fail("Unknown normalized batch.");
            const plan = await updatePlan(db, body);
            if (!Array.isArray(body.operations) || body.operations.length < 1 || body.operations.length > 8 ||
                body.batchId >= plan.deltaBudget.batches) fail("The normalized batch exceeds its approved storage plan.", 409);
            const stage = parsed(await snapshot(db, "wtarg:collector_stage", body.jobId));
            if (stage && body.batchId >= stage.expectedBatches) fail("The normalized plan was already sealed.", 409);
            const journal = await deltaSummary(db, body.jobId);
            if (body.batchId >= journal.batches) {
                const operationBytes = payloadBytes(body.operations);
                if (journal.operations + body.operations.length > plan.deltaBudget.operations ||
                    journal.operationBytes + operationBytes > plan.deltaBudget.bytes) {
                    fail("Normalized changes exceed the approved operation or byte allowance.", 409);
                }
                await requireWtargStorage(db, env, Math.ceil(operationBytes * 1.5) + body.operations.length * 8192);
                await reserveWrites(db, body, deltaWriteReservation(body.operations.length, 1), env, now,
                    { websiteOnly: state.websiteOnly });
            }
            return reply({ ...await applyDelta(db, body, now, plan.deltaBudget), operationsHash: await hash(JSON.stringify(body.operations)) });
        }
        if (route.operation === "rollback") return reply(await rollback(db, body, now));
        if (route.operation === "commit") return reply(await commit(db, env, body, now));
        if (route.operation === "finish") return reply(await finish(db, env, body, now));
        if (route.operation === "pace") return reply(await pace(db, body, now));
        if (route.operation === "wta-directory") return reply(await directoryPage(db, body, now));
        if (route.operation === "wtn") return reply(await verifiedWtn(db, env, body, now));
        if (route.operation === "wtn-page") { await activeJob(db, body, now, true); return reply(await wtnPage(db, body.cursor || "")); }
        if (route.operation === "gc") return reply(await garbageCollect(db, env, body, now));
        fail("Unknown collector operation.", 404);
    } catch (error) {
        const message = error.status ? error.message : "WTARG collector storage is unavailable. The previous saved version was kept.";
        if (route?.public) {
            let state = {}; try { state = await statusState(env.ENTRY_LISTS_DB, env, now); } catch {}
            return reply({ ...state, error: message }, error.status || 503);
        }
        return reply({ error: message, ...(error.writeReservation && { writeReservation: error.writeReservation }) },
            error.status || 503);
    }
}
