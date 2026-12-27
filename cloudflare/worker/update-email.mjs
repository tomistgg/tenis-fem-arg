import calendarNames from "../calendar-names.json" with { type: "json" };
import flags from "./order-of-play-flags.json" with { type: "json" };
import { addDays, entryPlayerNames } from "./entry-utils.mjs";
import { payloadBytes, storageCharge, wtargStorage } from "./wtarg-storage.mjs";

const ALERT_DAY = 86400000;
const MINUTE = 60000;
const PENDING = "wtarg:update_email_pending";
const SENT = "wtarg:update_email_sent";
const DELIVERY = "wtarg:update_email_delivery";
const alertStamp = now => new Date(now).toISOString();
const emailAddress = /^[^<>\s@,;]+@[^<>\s@,;]+\.[^<>\s@,;]+$/;
class GmailAlertError extends Error {}

function fromEnv(env) {
    const { WTARG_GMAIL_SENDER: from, WTARG_ALERT_RECIPIENT: to, WTARG_GMAIL_CLIENT_ID: client_id,
        WTARG_GMAIL_CLIENT_SECRET: client_secret, WTARG_GMAIL_REFRESH_TOKEN: refresh_token } = env;
    return emailAddress.test(from || "") && emailAddress.test(to || "") && client_id && client_secret && refresh_token
        ? { from, to, client_id, client_secret, refresh_token } : null;
}

// The caller adds this statement to the same D1 batch as the verified source update.
export function sourceEmail(env, id, subject, events, ready, guard, bindings, details = "") {
    if ((!events.length && !details) || !fromEnv(env)) return null;
    const body = [events.map(event => event.text).join("\n"), details].filter(Boolean).join("\n\n") + "\n";
    const payload = JSON.stringify({ subject, body, events });
    const statement = env.ENTRY_LISTS_DB.prepare(`INSERT INTO wta_snapshots(kind,scope,payload_json,fetched_at)
        SELECT ?,?,?,? WHERE ${guard} AND NOT EXISTS(SELECT 1 FROM wta_snapshots WHERE kind=? AND scope=?)
        ON CONFLICT(kind,scope) DO UPDATE SET payload_json=excluded.payload_json,fetched_at=excluded.fetched_at`)
        .bind(PENDING, id, payload, alertStamp(ready), ...bindings, SENT, id);
    return { statement, bytes: payloadBytes(payload) };
}

// The site also serves these historical flags locally. GLP is already in the shared map.
const localFlags = new Set(["AHO", "CIS", "SCG", "URS", "YUG"]);

export async function countryFlagAlerts(env, players, previous, source) {
    if (!fromEnv(env)) return [];
    const missing = new Map();
    const add = ({ country, name }) => {
        const code = country?.trim().toUpperCase();
        if (!code || code === "-" || flags[code] || localFlags.has(code)) return;
        if (!missing.has(code)) missing.set(code, new Set());
        missing.get(code).add(name?.trim() || "");
    };
    for (const player of players) add(player);
    if (!missing.size) return [];
    const forget = ({ country, name }) => missing.get(country?.trim().toUpperCase())?.delete(name?.trim() || "");
    for (const player of previous) forget(player);
    if (![...missing.values()].some(names => names.size)) return [];
    // A player can appear in several tournaments and in the weekly rankings.
    const { results } = await env.ENTRY_LISTS_DB.prepare(`SELECT e.value AS event FROM wta_snapshots s,
        json_each(s.payload_json,'$.events') e WHERE s.kind IN (?,?) AND json_extract(e.value,'$.action')='missing-flag'`)
        .bind(PENDING, SENT).all().catch(() => ({ results: [] }));
    for (const row of results) {
        const { key, players } = JSON.parse(row.event);
        for (const name of players) forget({ country: key, name });
    }
    return [...missing].filter(([, names]) => names.size).map(([key, names]) => {
        const players = [...names].sort();
        return { action: "missing-flag", key, players,
            text: `Player country without a flag in ${source}. ${key}: ${players.join("; ")}.` };
    });
}

// Recover alerts queued before the entry snapshot carried its own history.
export async function previousItfSeedAlerts(db, key) {
    const { results } = await db.prepare(`SELECT DISTINCT json_extract(p.value,'$.player_id') AS player_id
        FROM wta_snapshots s, json_each(s.payload_json,'$.events') e, json_each(e.value,'$.players') p
        WHERE s.kind IN (?,?) AND s.scope GLOB 'itf-*-entries'
            AND json_extract(e.value,'$.action')='itf-seed' AND json_extract(e.value,'$.key')=?`)
        .bind(PENDING, SENT, key).all();
    return results.map(row => row.player_id);
}

// Keep alert history with the edition, even if a later refresh has no duplicates.
export async function entryDuplicateAlert(env, source, previous, current, duplicates) {
    const alerted = new Set(previous?.duplicate_alerted);
    if (alerted.size) current.duplicate_alerted = [...alerted];
    const fresh = [...duplicates].filter(([id]) => !alerted.has(id));
    if (!fresh.length || !fromEnv(env)) return;
    const key = source === "itf" ? current.key : "https://www.wtatennis.com" + current.player_list_path;
    const label = source === "itf" ? `${current.name} (${current.startDate})` : `${current.label} (week of ${current.week})`;
    const db = env.ENTRY_LISTS_DB;
    // The native collector recorded earlier alerts by display name.
    const [legacy, names] = await Promise.all([
        db.prepare("SELECT json_extract(payload_json,'$.duplicatePlayersAlerted') AS names " +
            "FROM wtarg_source_state WHERE source='wtarg:legacy_cache_entry:entry_lists_cache.json' AND scope=?")
            .bind(key).first().catch(() => null),
        entryPlayerNames(db, source, fresh.map(([id]) => id)),
    ]);
    const normalize = name => name.trim().replace(/\s+/g, " ").toLowerCase();
    const known = new Set(JSON.parse(legacy?.names || "[]").map(normalize));
    const details = [];
    for (const [id, { name, kept, removed }] of fresh) {
        alerted.add(id);
        const display = names.get(id) || name;
        if (!known.has(normalize(display)) && !known.has(normalize(name))) {
            details.push(`${display} (${kept} / ${removed})`);
        }
    }
    current.duplicate_alerted = [...alerted];
    if (details.length) return { action: "entry-duplicate", key,
        text: `Duplicate players removed from ${label}. ${details.join(", ")}.` };
}

export async function pointsEmail(env, jobId, { cutoff, body }, now, guard, bindings) {
    const rankingId = `wta-${cutoff}-ranking`;
    const pending = cutoff && await env.ENTRY_LISTS_DB.prepare(
        "SELECT payload_json FROM wta_snapshots WHERE kind=? AND scope=? AND fetched_at>?"
    ).bind(PENDING, rankingId, alertStamp(now)).first("payload_json");
    const events = pending ? JSON.parse(pending).events : [];
    const subject = pending ? "WTARG WTA singles rankings and Points Breakdown" : "WTARG Points Breakdown";
    return sourceEmail(env, pending ? rankingId : `points-${jobId}`, subject, events, now, guard, bindings, body.trim());
}

export async function wtnEmail(env, jobId, body, now, guard, bindings) {
    // Draw-only runs can carry the same outstanding players as the last full collection.
    const previous = await env.ENTRY_LISTS_DB.prepare(`SELECT json_extract(payload_json,'$.body') AS body
        FROM wta_snapshots WHERE kind IN (?,?) AND scope GLOB 'wtn-*' AND fetched_at>=?
        ORDER BY fetched_at DESC LIMIT 1`).bind(PENDING, SENT, alertStamp(now - ALERT_DAY)).first("body");
    if (previous === body.trim() + "\n") return { confirmed: true };
    return sourceEmail(env, `wtn-${jobId}`, "WTARG singles WTN", [], now, guard, bindings, body.trim());
}

function calendarLabel(event) {
    let name = event.name;
    if (!name) {
        const level = event.level.replace(/\s/g, "").toLowerCase();
        const city = (event.city || event.group || "").trim().toLowerCase()
            .replace(/(^|[\s'-])\p{L}/gu, part => part.toUpperCase());
        const edition = /#\s*(\S+)/.exec(event.group)?.[1];
        name = ["finals", "wtafinals"].includes(level) ? "WTA Finals" :
            `${event.level} ${city}${edition ? " " + edition : ""}`;
        name = calendarNames.names[name] || name;
        for (const [from, to] of Object.entries(calendarNames.cities)) name = name.replaceAll(from, to);
    }
    return name.replace(/\s+-\s+(?:Carribean|Caribbean) Islands(?=\))/gi, "")
        .replace(/\s*\(\s*moved\s+from\b[^)]*\)/gi, "").trim();
}

function categoryFreeName(event, name) {
    let compact = name.replace(/\s+\d+\s*$/, "");
    for (const [from, to] of Object.entries(calendarNames.compactNames)) compact = compact.replaceAll(from, to);
    // Both calendars accept spaced and unspaced categories, such as WTA 125 and WTA125.
    const category = event.level.replace(/\s+/g, "").toLowerCase();
    const prefix = /^(?:wta\s*\d+|w\s*\d+|grand\s*slam|wta\s*finals|finals)(?:\s+|$)/i.exec(compact);
    if (prefix && prefix[0].replace(/\s+/g, "").toLowerCase() === category) {
        compact = compact.slice(prefix[0].length);
    }
    return compact.trim();
}

function longNameAlert(events, key, startDate, name, previous) {
    if (name === previous) return;
    const count = [...name].length;
    if (count > calendarNames.nameLimit) {
        events.push({ action: "long-tournament-name", key, startDate, name_without_category: name,
            text: `Tournament name over ${calendarNames.nameLimit} characters. ${name} has ${count} characters without the category.` });
    }
}

export function calendarAlerts(records) {
    const labels = { name: "name", city: "city", startDate: "start date", endDate: "end date", level: "category",
        surface: "surface", country: "country" };
    const events = [];
    for (const { action, before, after, fields = [] } of records) {
        const { key, name, city, level, startDate } = after || before;
        const changes = fields.map(field => ({ field, before: before[field], after: after[field] }));
        const details = changes.map(change => `${labels[change.field]} from ${change.before || "unknown"} to ${change.after || "unknown"}`);
        const suffix = details.length ? `, ${details.join(", ")}` : "";
        events.push({ key, action, startDate, changes, text: `${name || level + " " + city} (${startDate}) — ${action}${suffix}` });
        if (!after) continue;
        const display = calendarLabel(after);
        const previous = before && calendarLabel(before);
        // The collector describes a WTA city change as a change to the full display name.
        if (before && !fields.includes("name") && display !== previous) {
            changes.push({ field: "name", before: previous, after: display });
        }
        longNameAlert(events, key, startDate, categoryFreeName(after, display),
            before && categoryFreeName(before, previous));
        // The Calendar creates a separate qualifying week for each Grand Slam.
        if (level === "Grand Slam") {
            longNameAlert(events, key + "|qualifying", addDays(startDate, -7),
                categoryFreeName(after, display + " Qualifying"),
                before?.level === "Grand Slam" ? categoryFreeName(before, previous + " Qualifying") : "");
        }
    }
    return events;
}

export const drawLabels = { MDS: "Main draw", QS: "Qualifying draw", MDD: "Doubles draw" };

export function drawAlert(key, name, startDate, type) {
    return { action: "draw", key, type, text: `${name} (${startDate}) — ${drawLabels[type]} published` };
}

// Match the collector's check for a completed match with no complete set.
function invalidScore(score) {
    const sets = score.trim().toUpperCase().split(/\s+/);
    if (sets.some(set => ["RET", "DEF", "W/O", "WO", "W.O."].includes(set))) return false;
    return !sets.some(set => {
        const separated = /^\[?(\d+)[-:/](\d+)\]?(?:\(\d+\))?$/.exec(set);
        if (separated) return Math.max(Number(separated[1]), Number(separated[2])) >= 6;
        const digits = /^(\d+)(?:\(\d+\))?$/.exec(set)?.[1];
        if (!digits) return false;
        const split = digits.length === 3 ? 2 : Math.floor(digits.length / 2);
        return Math.max(Number(digits.slice(0, split)), Number(digits.slice(split))) >= 6;
    });
}

export function drawScoreAlerts(key, name, type, matches, previous = []) {
    const signature = match => JSON.stringify([match.round, match.match_num, match.winner_name, match.score]);
    const known = new Set(previous.map(signature));
    return matches.filter(match => match.winner_name && match.score?.trim() && invalidScore(match.score) &&
        !known.has(signature(match))).map(({ round, match_num, winner_name, score }) => ({
        action: "invalid-draw-score", key, type, round, match_num, winner_name, score,
        text: `Invalid score in ${name} (${drawLabels[type]}), R${round}M${match_num}. ${winner_name} won ${score}.`,
    }));
}

const madridTime = new Intl.DateTimeFormat("en-GB", {
    timeZone: "Europe/Madrid", day: "numeric", month: "short", hour: "2-digit", minute: "2-digit", hourCycle: "h23",
});

function drawFailureDescription(attempt) {
    const errors = {
        redirects: "ITF redirected the request.",
        invalid_json: "The response was not valid JSON.",
        invalid_draw_structure: "The JSON lacked the expected draw groups, rounds or matches.",
        empty_body: "The response was empty.",
        oversized_body: "The response exceeded the drawsheet size limit.",
        timeouts: "The request timed out.",
        network_errors: "The network request failed.",
    };
    const status = attempt.http_status && `HTTP ${attempt.http_status}.`;
    const explanation = itfReasons[attempt.reason] || errors[attempt.reason] || errors[attempt.outcome];
    return [status, explanation, itfPages[attempt.html_page],
        attempt.retry_after && `Retry-After ${attempt.retry_after}.`].filter(Boolean).join(" ");
}

export async function itfDrawFailureEmail(env, job, result, now, guard, bindings, getChecks) {
    if (!fromEnv(env)) return null;
    const { key, name, start_date } = job.event;
    const scope = `itf-draw-failure-${key}`;
    const db = env.ENTRY_LISTS_DB;
    // Both draws and subsequent polling slots share the tournament's delivery receipt.
    const existing = await db.prepare("SELECT kind,payload_json,fetched_at FROM wta_snapshots WHERE kind IN (?,?) AND scope=?")
        .bind(PENDING, SENT, scope).first();
    if (existing?.kind === SENT) return null;
    const events = existing ? JSON.parse(existing.payload_json).events : [];
    const type = job.code === "M" ? "MDS" : "QS";
    if (events.some(event => event.type === type && event.week_number === job.week)) return null;
    const draw = drawLabels[type];
    const week = job.week ? `, week ${job.week}` : "";
    const checks = await getChecks().catch(() => null);
    const lastGood = type === "MDS" ? checks?.main : checks?.qualifying;
    const first = job.firstFailure;
    const final = drawFailureDescription(result);
    const initial = first && drawFailureDescription(first);
    const details = !initial ? final : initial === final ? `Both attempts returned ${final}`
        : `First attempt. ${initial} Retry. ${final}`;
    const history = !checks ? "Previous draw checks were unavailable."
        : lastGood ? `Last successful check on ${madridTime.format(new Date(lastGood))} Madrid time.`
        : type === "MDS" && checks.qualifying ? "Qualifying data was saved. No main draw was saved yet."
        : "No earlier successful check for this draw was recorded.";
    const retry = job.retried ? " after one retry" : "";
    events.push({
        action: "itf-draw-failure", key, tournament_id: job.id, type, week_number: job.week,
        observed_at: alertStamp(now), blocked: Boolean(result.blocked),
        status: result.http_status, reason: result.reason || result.outcome, last_success_at: lastGood,
        qualifying_at: checks?.qualifying, first_attempt: first, retry_after: result.retry_after,
        cf_ray: result.cf_ray, content_type: result.content_type, html_page: result.html_page,
        text: `Could not refresh ${name} (${start_date}). ${draw}${week} failed${retry}. ${details} ${history}`,
    });
    const ready = existing ? Date.parse(existing.fetched_at) : now + 3 * MINUTE;
    return sourceEmail(env, scope, "WTARG ITF draw refresh failed", events, ready, guard, bindings);
}

const itfReasons = {
    rate_limited: "The response indicated a rate limit.",
    browser_challenge: "The response contained a browser challenge.",
    access_denied: "The response stated that access was denied.",
    forbidden: "The server refused access.",
    unexpected_html: "The response contained HTML instead of JSON. The cause is unknown.",
    draw_not_published: "ITF returned HTML stating that the draw was still awaiting publication.",
};
const itfPages = {
    maintenance: "The page title mentioned maintenance.",
    not_found: "The page title indicated a missing page.",
    server_error: "The page title indicated a server error.",
    tennis_site: "The page title mentioned ITF or World Tennis.",
};

export async function itfBlockEmail(env, operation, request, target, now) {
    if (!fromEnv(env)) return;
    const { http_status: status, source, transport, retry_after, cf_ray, content_type, html_page, profile_check } = request;
    const reason = request.reason || (status === 429 ? "rate_limited" : status === 403 ? "forbidden" : "unexpected_html");
    const key = `itf-block-${operation.replaceAll(" ", "-")}-`;
    const detail = target ? ` (${target})` : "";
    const client = source === "worker" ? "Cloudflare Worker" : "GitHub collector";
    const text = [
        `ITF ${operation} request${detail} returned HTTP ${status}. ${itfReasons[reason]}`,
        profile_check === "comparison" && "This check compares a saved profile with ITF data.",
        itfPages[html_page],
        `${client} called ${request.operation} via ${transport} at ${request.timestamp}.`,
        retry_after && `Retry-After ${retry_after}.`,
        cf_ray && `Cloudflare Ray ID ${cf_ray}.`,
    ].filter(Boolean).join(" ");
    const event = { action: "itf-request-blocked", operation, status, observed_at: request.timestamp,
        endpoint: request.operation, source, transport, reason, retry_after, cf_ray, content_type, html_page,
        profile_check, text };
    // A blocked list can affect many tournaments in a single pass.
    const guard = "NOT EXISTS(SELECT 1 FROM wta_snapshots WHERE kind IN (?,?) AND scope GLOB ? AND fetched_at>=?)";
    const subject = reason === "unexpected_html" ? "WTARG ITF unexpected response" : "WTARG ITF request blocked";
    const email = sourceEmail(env, key + now, subject, [event], now, guard,
        [PENDING, SENT, key + "*", alertStamp(now - 60 * MINUTE)]);
    try {
        const storage = await wtargStorage(env.ENTRY_LISTS_DB, env);
        if (storageCharge(email.bytes) <= storage.availableBytes) await email.statement.run();
    } catch {
        console.warn("The blocked ITF request alert could not be queued.");
    }
}

export function matchAlerts(rows, now) {
    // Archive recovery also imports past seasons. Only alert on recent results.
    const cutoff = alertStamp(now - 7 * ALERT_DAY).slice(0, 10);
    return rows.filter(row => row.DATE >= cutoff).map(row => {
        const key = `${row.MATCH_TYPE.toLowerCase()}|${row.TOURNAMENT_ID}:${row.DATE.slice(0, 4)}:${row._matchId}`;
        const text = `${row.TOURNAMENT} (${row.DATE}) — ${row.ROUND}: ${row._winnerName} def. ${row._loserName} ${row.SCORE}`;
        return { action: "match", key, text };
    });
}

export async function itfUpdateEmail(env, { kind, key, token, now, events, calendar }) {
    if (!events?.length || !fromEnv(env)) return null;
    const db = env.ENTRY_LISTS_DB;
    // The entry collector handles one tournament per minute. Finish the batch before delivery can start.
    const ready = calendar ? now : (Math.floor(now / (3 * MINUTE)) + 1) * 3 * MINUTE;
    const id = `itf-${ready}-${calendar ? "calendar" : "entries"}`;
    if (!calendar) {
        const batch = await db.prepare("SELECT payload_json FROM wta_snapshots WHERE kind=? AND scope=?")
            .bind(PENDING, id).first("payload_json");
        if (batch) events = [...JSON.parse(batch).events, ...events];
    }
    const subject = calendar ? "WTARG ITF calendar update" : "WTARG ITF entry list update";
    const guard = `EXISTS(SELECT 1 FROM wta_snapshots WHERE kind=? AND scope=? AND fetched_at=?)
        AND EXISTS(SELECT 1 FROM wta_refresh_state WHERE kind=? AND scope='global' AND lease_token=?)`;
    return sourceEmail(env, id, subject, events, ready, guard, [kind, key, alertStamp(now), kind, token]);
}

export async function recentSourceAlerts(db) {
    const { results } = await db.prepare(`SELECT json_extract(payload_json,'$.events') AS events
        FROM wta_snapshots WHERE kind IN (?,?) AND (scope GLOB 'itf-*' OR scope GLOB 'wta-*' OR scope GLOB 'bjkc-*')
        ORDER BY fetched_at,scope`)
        .bind(PENDING, SENT).all();
    const events = results.flatMap(row => JSON.parse(row.events));
    const wtaFailures = events.filter(event => event.action === "wta-draw-failure");
    if (wtaFailures.length) {
        const { results: rows } = await db.prepare(`SELECT json_extract(payload_json,'$.key') AS key,
            json_extract(payload_json,'$.refresh_failures') AS failures FROM wta_snapshots
            WHERE kind='wtarg:wta_bracket' AND json_type(payload_json,'$.refresh_failures')='object'`).all();
        const latest = new Map(rows.map(row => [row.key, JSON.parse(row.failures)]));
        for (const event of wtaFailures) {
            const failure = latest.get(event.key)?.[event.type];
            if (failure?.alerted === event.observed_at) event.last_failure_at = failure.last;
        }
    }
    const failures = events.filter(event => event.action === "itf-draw-failure");
    if (failures.length) {
        // A persistent failure can outlast the first email. Only extend its coverage for the same
        // draw and failure category, using the latest failed refresh rather than the email date.
        const { results: markers } = await db.prepare(`SELECT failed.scope,failed.fetched_at,failed.payload_json
            FROM wta_snapshots failed LEFT JOIN wta_snapshots good ON good.kind='wtarg:itf_drawsheet'
            AND good.scope=failed.scope WHERE failed.kind='wtarg:itf_drawsheet_failed'
            AND (good.fetched_at IS NULL OR good.fetched_at<failed.fetched_at)`).all();
        const latest = new Map(markers.map(row => [row.scope, row]));
        for (const event of failures) {
            const code = event.type === "MDS" ? "M" : "Q";
            const row = latest.get(`${event.tournament_id}_${code}_${event.week_number}`);
            if (!row || row.fetched_at <= event.observed_at) continue;
            const marker = JSON.parse(row.payload_json);
            if (marker.key === event.key && marker.blocked === event.blocked) event.last_failure_at = row.fetched_at;
        }
    }
    return { events };
}

export async function queueUpdateEmail(db, env, { id, subject, body, collectorJobId }, now) {
    if (typeof id !== "string" || !/^github-\d{1,20}-\d{1,8}$/.test(id) || typeof subject !== "string" ||
        !/^WTARG Cloudflare Data Update - [A-Za-z0-9_.-]+\/[A-Za-z0-9_.-]+ - Run #\d{1,12}$/.test(subject) ||
        typeof body !== "string" || !body.trim() ||
        (collectorJobId !== undefined && (typeof collectorJobId !== "string" || !/^[a-f0-9-]{36}$/.test(collectorJobId)))) {
        throw Object.assign(new Error("Invalid website update email."), { status: 400 });
    }
    const stored = JSON.stringify({ subject, body, collectorJobId });
    const read = () => db.prepare("SELECT kind,payload_json FROM wta_snapshots WHERE kind IN (?,?) AND scope=? LIMIT 1")
        .bind(PENDING, SENT, id).first();
    let existing = await read();
    if (!existing) {
        if (!fromEnv(env)) throw Object.assign(new Error("Website update email is unavailable."), { status: 503 });
        const storage = await wtargStorage(db, env);
        if (storage.databaseBytes + storageCharge(payloadBytes(stored)) > storage.limitBytes) {
            throw Object.assign(new Error("Website update email storage is full."), { status: 507 });
        }
        await db.prepare(`INSERT OR IGNORE INTO wta_snapshots(kind,scope,payload_json,fetched_at)
            SELECT ?,?,?,? WHERE NOT EXISTS(SELECT 1 FROM wta_snapshots WHERE kind IN (?,?) AND scope=?)`)
            .bind(PENDING, id, stored, alertStamp(now), PENDING, SENT, id).run();
        existing = await read();
    }
    const saved = JSON.parse(existing.payload_json);
    if (saved.subject !== subject || saved.body !== body) {
        throw Object.assign(new Error("This update email ID already has a different report."), { status: 409 });
    }
    return { state: existing.kind === SENT ? "sent" : "queued" };
}

function base64(value) {
    const bytes = new TextEncoder().encode(value);
    let binary = "";
    for (let offset = 0; offset < bytes.length; offset += 8192) {
        binary += String.fromCharCode(...bytes.subarray(offset, offset + 8192));
    }
    return btoa(binary);
}

async function gmailJson(fetcher, operation, url, options) {
    let response;
    try {
        response = await fetcher(url, { ...options, method: "POST", redirect: "manual", signal: AbortSignal.timeout(10000) });
    } catch (error) {
        const reason = error.name === "TimeoutError" || error.name === "AbortError" ? "timed out" : "could not reach Google";
        throw new GmailAlertError(`Gmail ${operation} ${reason}.`);
    }
    if (!response.ok) {
        if (operation === "delivery" && response.status === 403) {
            const body = await response.json().catch(() => null);
            const reasons = [...(body?.error?.details || []), ...(body?.error?.errors || [])];
            if (reasons.some(({ reason }) => reason === "SERVICE_DISABLED" || reason === "accessNotConfigured")) {
                throw new GmailAlertError("Gmail delivery could not proceed because the Gmail API is disabled.");
            }
        }
        throw new GmailAlertError(`Gmail ${operation} returned HTTP ${response.status}.`);
    }
    try {
        return await response.json();
    } catch {
        throw new GmailAlertError(`Gmail ${operation} returned invalid JSON.`);
    }
}

async function gmailSend(config, report, reference, fetcher) {
    const { from, to, ...credentials } = config;
    const { access_token } = await gmailJson(fetcher, "authorization", "https://oauth2.googleapis.com/token", {
        headers: { "Content-Type": "application/x-www-form-urlencoded" },
        body: new URLSearchParams({ ...credentials, grant_type: "refresh_token" }).toString(),
    });
    if (typeof access_token !== "string" || !access_token) throw new GmailAlertError("Gmail authorization did not return an access token.");
    const body = base64(report.body).match(/.{1,76}/g).join("\r\n");
    const mail = [`From: WTARG <${from}>`, `To: ${to}`, `Subject: ${report.subject}`,
        `Message-ID: <update-${reference}@wtarg.com>`,
        "MIME-Version: 1.0", "Content-Type: text/plain; charset=UTF-8", "Content-Transfer-Encoding: base64", "", body];
    const { id } = await gmailJson(fetcher, "delivery", "https://gmail.googleapis.com/gmail/v1/users/me/messages/send", {
        headers: { Authorization: `Bearer ${access_token}`, "Content-Type": "application/json" },
        body: JSON.stringify({ raw: base64(mail.join("\r\n")).replaceAll("+", "-").replaceAll("/", "_").replace(/=+$/, "") }),
    });
    if (typeof id !== "string" || !id) throw new GmailAlertError("Gmail delivery did not return a message ID.");
    return id;
}

export async function sendPendingUpdateEmail(env, { now = Date.now(), fetcher = (url, options) => fetch(url, options) } = {}) {
    const db = env.ENTRY_LISTS_DB;
    const config = fromEnv(env);
    if (!db || !config) return;
    const token = crypto.randomUUID();
    const lease = await db.prepare(`INSERT INTO wta_refresh_state(kind,scope,lease_until,lease_token)
        SELECT ?,'global',?,? WHERE EXISTS(SELECT 1 FROM wta_snapshots WHERE kind=? AND fetched_at<=?)
        ON CONFLICT(kind,scope) DO UPDATE SET lease_until=excluded.lease_until,lease_token=excluded.lease_token
        WHERE lease_until<=? AND next_refresh_at<=? RETURNING lease_token`)
        .bind(DELIVERY, now + 90_000, token, PENDING, alertStamp(now), now, now).first();
    if (!lease) return;
    const finish = (retry, error, success) => db.prepare(`UPDATE wta_refresh_state SET lease_token=NULL,lease_until=0,
        next_refresh_at=?,error=?,last_success_at=coalesce(?,last_success_at) WHERE kind=? AND scope='global' AND lease_token=?`)
        .bind(retry, error, success, DELIVERY, token);
    let accepted = false;
    try {
        const row = await db.prepare(`SELECT scope,payload_json FROM wta_snapshots WHERE kind=? AND fetched_at<=?
            ORDER BY fetched_at,scope LIMIT 1`).bind(PENDING, alertStamp(now)).first();
        if (!row) {
            await finish(0, null, null).run();
            return;
        }
        const gmailId = await gmailSend(config, JSON.parse(row.payload_json), row.scope, fetcher);
        accepted = true;
        await db.batch([
            db.prepare(`UPDATE wta_snapshots SET kind=?,payload_json=json_set(payload_json,'$.gmailId',?),expires_at=?
                WHERE kind=? AND scope=?`).bind(SENT, gmailId, now + 7 * ALERT_DAY, PENDING, row.scope),
            finish(0, null, alertStamp(now)),
        ]);
        return true;
    } catch (error) {
        // A retry keeps the original message ID if Gmail's response was lost.
        const reason = accepted ? "Gmail accepted the alert, but D1 could not save its receipt."
            : error instanceof GmailAlertError ? error.message : "The saved website update email could not be sent.";
        await finish(now + 5 * MINUTE, reason, null).run();
        console.warn(reason);
    }
}
