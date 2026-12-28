import { payloadBytes, requireWtargStorage, storageCharge } from "./wtarg-storage.mjs";
import { itfBlockEmail } from "./update-email.mjs";

const JOB = "itf_drawsheet_source";
const HOUR = 60 * 60 * 1000;
export const ITF_ATTEMPTS = "wtarg:itf_drawsheet_attempts";
export const ITF_LOG_RETENTION = 35 * 24 * HOUR;
const madrid = new Intl.DateTimeFormat("en-CA", { timeZone: "Europe/Madrid",
    year: "numeric", month: "2-digit", day: "2-digit" });
const queryFields = new Set(["circuitcode", "datefrom", "dateto", "days", "eventclassificationcode", "matchtypecode",
    "orderofplaydayid", "page", "playerid", "skip", "take", "tournamentid", "tournamentkey", "tourtype", "weeknumber"]);
const nativeFields = new Set(["timestamp", "source", "transport", "method", "host", "path", "operation", "parameters",
    "http_status", "outcome", "retry_after", "reason", "purpose"]);
const nativeOutcomes = new Set(["http_success", "http_403", "http_429", "html_blocks", "redirects", "incomplete", "cache_hits",
    "timeouts", "network_errors", "other_http_errors"]);
const blockReasons = new Set(["rate_limited", "browser_challenge", "access_denied", "forbidden", "unexpected_html"]);
const wtaScheduleAsset = /^\/pdf\/(?:draws\/\d{4}\/\d{1,10}\/OP|rankings\/Doubles_Numeric)\.pdf$/;
const retryAfterValue = /^(?:[0-9]{1,8}|[A-Za-z0-9,: ]{12,48} GMT)$/;
export const attemptHour = stamp => `${madrid.format(new Date(stamp))}:${stamp.slice(0, 13)}`;

export function attemptStatements(db, attempts, token) {
    const hours = new Map();
    for (const attempt of attempts) {
        const hour = attemptHour(attempt.timestamp);
        if (!hours.has(hour)) hours.set(hour, []);
        hours.get(hour).push(attempt);
    }
    return [...hours].map(([hour, entries]) => {
        const timestamp = entries.at(-1).timestamp;
        const expires = (Math.floor(Date.parse(timestamp) / HOUR) + 1) * HOUR + ITF_LOG_RETENTION;
        const guard = token ? "WHERE EXISTS(SELECT 1 FROM wta_refresh_state WHERE kind=? AND scope='global' AND lease_token=?)"
            : "WHERE 1";
        return db.prepare(`INSERT INTO wta_snapshots(kind,scope,payload_json,fetched_at,expires_at)
            SELECT ?,?,?,?,? ${guard}
            ON CONFLICT(kind,scope) DO UPDATE SET fetched_at=max(fetched_at,excluded.fetched_at),payload_json=(
                SELECT json_group_array(json(value)) FROM (
                    SELECT value FROM json_each(wta_snapshots.payload_json)
                    UNION ALL SELECT value FROM json_each(excluded.payload_json)
                )
            )`).bind(ITF_ATTEMPTS, hour, JSON.stringify(entries), timestamp, expires, ...(token ? [JOB, token] : []));
    });
}

function validNativeRecord(record, now) {
    if (!record || Object.keys(record).some(key => !nativeFields.has(key)) || record.source !== "github" ||
        !["http", "browser"].includes(record.transport) || !/^[A-Z]{3,12}$/.test(record.method) ||
        (!/^(?:[a-z\d-]+\.)*(?:itftennis\.com|world\.tennis)$/.test(record.host) &&
            !(record.purpose === "order_of_play" && record.host === "wtafiles.wtatennis.com" &&
                wtaScheduleAsset.test(record.path))) ||
        (record.purpose !== undefined && record.purpose !== "order_of_play") ||
        (record.reason !== undefined && !blockReasons.has(record.reason)) ||
        typeof record.path !== "string" || !record.path.startsWith("/") || record.path.length > 512 ||
        /[?#\u0000-\u001f]/.test(record.path) || typeof record.operation !== "string" || record.operation.length > 120 ||
        !nativeOutcomes.has(record.outcome) || (record.outcome === "cache_hits" && record.transport !== "browser") ||
        !record.parameters || Array.isArray(record.parameters) ||
        typeof record.parameters !== "object" || Object.entries(record.parameters).some(([key, value]) =>
            !queryFields.has(key.toLowerCase()) || typeof value !== "string" || !/^[A-Za-z0-9._:-]{1,120}$/.test(value)) ||
        (record.http_status !== null && (!Number.isInteger(record.http_status) || record.http_status < 100 ||
            record.http_status > 599)) || (record.retry_after !== undefined && !retryAfterValue.test(record.retry_after))) {
        return false;
    }
    const time = Date.parse(record.timestamp);
    return Number.isFinite(time) && time >= now - ITF_LOG_RETENTION && time <= now + 300000 &&
        new Date(time).toISOString() === record.timestamp;
}

export async function saveNativeItfAudit(db, env, body, now) {
    const { runId, attempt, batch, records } = body;
    if (typeof runId !== "string" || !/^[1-9]\d{0,19}$/.test(runId) || !Number.isInteger(attempt) || attempt < 1 ||
        attempt > 999 || !Number.isInteger(batch) || batch < 0 || batch >= 256 || !Array.isArray(records) ||
        !records.length || records.length > 128 || records.some(record => !validNativeRecord(record, now))) {
        throw Object.assign(new Error("Invalid ITF request audit batch."), { status: 400 });
    }
    const kind = "wtarg:itf_native_request_attempts", scope = `${runId}:${attempt}:${batch}`;
    const payload = JSON.stringify(records);
    const existing = () => db.prepare("SELECT payload_json FROM wta_snapshots WHERE kind=? AND scope=?")
        .bind(kind, scope).first("payload_json");
    let saved = await existing();
    if (saved === null) {
        await requireWtargStorage(db, env, storageCharge(payloadBytes(payload)));
        const inserted = await db.prepare(`INSERT INTO wta_snapshots(kind,scope,payload_json,fetched_at,expires_at)
            VALUES(?,?,?,?,?) ON CONFLICT(kind,scope) DO NOTHING RETURNING payload_json`)
            .bind(kind, scope, payload, new Date(now).toISOString(), now + ITF_LOG_RETENTION).first("payload_json");
        saved = inserted ?? await existing();
    }
    if (saved !== payload) throw Object.assign(new Error("The ITF audit batch differs from its stored copy."), { status: 409 });
    const operations = new Map([["GetCalendar", "calendar"], ["GetAcceptanceList", "entry list"],
        ["GetHeadToHeadPlayerDetails", "player profile"]]);
    for (const [endpoint, operation] of operations) {
        const blocked = records.find(record => record.operation === endpoint &&
            ["http_403", "http_429", "html_blocks"].includes(record.outcome));
        if (blocked) {
            const { tournamentKey, playerId } = blocked.parameters;
            await itfBlockEmail(env, operation, blocked, tournamentKey || playerId, now);
        }
    }
    return { count: records.length };
}

export function itfBlockReason(status, headers, html = "", operation) {
    if (status === 429 || /too many requests|rate limit exceeded|you are being rate limited/i.test(html)) {
        return "rate_limited";
    }
    if (headers.get("cf-mitigated")?.toLowerCase() === "challenge" || /\/cdn-cgi\/challenge-platform\//i.test(html)) {
        return "browser_challenge";
    }
    if (/access denied|request (?:was )?blocked/i.test(html)) return "access_denied";
    if (status === 403) return "forbidden";
    if (operation === "GetDrawsheet" &&
        /\bdraw(?:sheet)? (?:has not (?:yet )?been published|(?:is )?not yet (?:published|available))\b/i.test(html)) {
        return "draw_not_published";
    }
    return "unexpected_html";
}

// Keep only known page categories. Titles and body text can contain private values.
function htmlPageType(sample) {
    const title = /<title\b[^>]*>([^<]{1,200})<\/title>/i.exec(sample)?.[1];
    if (!title) return;
    if (/\bmaintenance\b/i.test(title)) return "maintenance";
    if (/\b(?:page not found|404)\b/i.test(title)) return "not_found";
    if (/\b(?:service unavailable|server error|bad gateway)\b/i.test(title)) return "server_error";
    if (/\b(?:world tennis|international tennis federation|itf)\b/i.test(title)) return "tennis_site";
}

export async function htmlSample(response) {
    const reader = response.body?.getReader();
    if (!reader) return "";
    const decoder = new TextDecoder();
    let sample = "", remaining = 8192;
    try {
        while (remaining > 0) {
            const { done, value } = await reader.read();
            if (done) break;
            sample += decoder.decode(value.subarray(0, remaining), { stream: true });
            remaining -= value.length;
        }
        return sample + decoder.decode();
    } finally {
        void reader.cancel().catch(() => {});
    }
}

export function itfRequestRecord(target, timestamp, transport, method = "GET", fields = queryFields) {
    return { timestamp, source: "worker", transport, method, host: target.hostname, path: target.pathname,
        operation: target.pathname.split("/").filter(Boolean).at(-1), http_status: null,
        parameters: Object.fromEntries([...target.searchParams].filter(([key, value]) =>
            fields.has(key.toLowerCase()) && /^[A-Za-z0-9._:-]{1,120}$/.test(value))) };
}

// Browser Run evaluates this function in its own runtime. Keep only the approved request fields there.
const observeItfBrowser = String.raw`async (page, run, makeRecord, fields) => {
    const attempts = [], pending = new Map();
    const responseFor = (record, response) => {
        if (!record) return;
        const headers = response.headers || {};
        record.http_status = response.status;
        record.contentType = response.mimeType;
        record.challenge = headers["cf-mitigated"];
        record.ray = headers["cf-ray"];
        record.retryAfter = headers["retry-after"];
        if (response.fromDiskCache || response.fromPrefetchCache || response.serviceWorkerResponseSource === "cache-storage" ||
            response.serviceWorkerResponseSource === "http-cache") record.cached = true;
    };
    let session;
    try {
        session = await page.context().newCDPSession(page);
        session.on("Network.requestWillBeSent", ({ requestId, request, wallTime, type, redirectResponse }) => {
            if (redirectResponse) responseFor(pending.get(requestId), redirectResponse);
            pending.delete(requestId);
            const target = new URL(request.url);
            if (!/^https?:$/.test(target.protocol) || !/(^|\.)(?:world\.tennis|itftennis\.com)$/.test(target.hostname)) return;
            const record = makeRecord(target, new Date(wallTime * 1000).toISOString(), "browser", request.method, fields);
            record.resource_type = type;
            record.path = record.path.slice(0, 512);
            if (!record.path.startsWith("/tennis/api/")) record.operation = type === "Document" ? "Page" : "Other";
            record.outcome = "incomplete";
            attempts.push(record);
            pending.set(requestId, record);
        });
        session.on("Network.requestServedFromCache", ({ requestId }) => {
            const record = pending.get(requestId);
            if (record) record.cached = true;
        });
        session.on("Network.responseReceived", ({ requestId, response }) => responseFor(pending.get(requestId), response));
        session.on("Network.loadingFailed", ({ requestId, errorText }) => {
            const record = pending.get(requestId);
            if (record) record.outcome = errorText.includes("TIMED_OUT") ? "timeouts" : "network_errors";
            pending.delete(requestId);
        });
        session.on("Network.loadingFinished", ({ requestId }) => pending.delete(requestId));
        await session.send("Network.enable");
    } catch {
        // A missing DevTools session must not prevent the scheduled collection.
        if (session) await session.detach().catch(() => {});
        return { ...await run(), auditUnavailable: true };
    }
    try {
        return { ...await run(), attempts };
    } catch {
        return { attempts };
    } finally {
        await session.detach().catch(() => {});
    }
}`;

export function itfBrowserScript(task, ...args) {
    const call = `(${task})(context, ${args.map(value => JSON.stringify(value)).join(", ")})`;
    return `async context => (${observeItfBrowser})(context.page, () => ${call}, ${itfRequestRecord}, ` +
        `new Set(${JSON.stringify([...queryFields])}))`;
}

export function appendItfBrowserAttempts(attempts, result, purpose) {
    if (result?.auditUnavailable) console.warn("The ITF browser could not observe the network.");
    for (const { contentType, challenge, ray, retryAfter, cached, ...record } of result?.attempts || []) {
        if (purpose) record.purpose = purpose;
        if (cached) record.outcome = "cache_hits";
        else if (record.http_status !== null && record.outcome === "incomplete") {
            recordItfResponse(record, record.http_status, new Headers({ "content-type": contentType || "",
                "cf-mitigated": challenge || "", "cf-ray": ray || "", "retry-after": retryAfter || "" }));
        }
        attempts.push(record);
    }
}

const mediaType = headers => (headers.get("content-type") || "").split(";")[0].trim().toLowerCase();

export function recordItfResponse(record, status, headers, sample = "") {
    record.http_status = status;
    const contentType = mediaType(headers);
    const html = contentType === "text/html";
    const unexpectedHtml = html && (record.transport !== "browser" || record.path.startsWith("/tennis/api/"));
    record.outcome = [403, 429].includes(status) ? `http_${status}` : status >= 300 && status < 400 ? "redirects" :
        status < 200 || status >= 300 ? "other_http_errors" : unexpectedHtml || headers.get("cf-mitigated") === "challenge"
            ? "html_blocks" : "http_success";
    if (record.outcome === "html_blocks" || [403, 429].includes(status) || html && status >= 500) {
        if (/^[a-z0-9.+-]+\/[a-z0-9.+-]+$/.test(contentType) && contentType.length <= 80) {
            record.content_type = contentType;
        }
        const ray = headers.get("cf-ray") || "";
        if (/^[a-f0-9]{16,32}(?:-[a-z]{3})?$/i.test(ray)) record.cf_ray = ray;
        const reason = itfBlockReason(status, headers, sample, record.operation);
        if (reason !== "unexpected_html" || record.outcome === "html_blocks") record.reason = reason;
        if (reason === "unexpected_html") {
            const page = htmlPageType(sample);
            if (page) record.html_page = page;
        }
    }
    const retryAfter = headers.get("retry-after") || "";
    if (retryAfterValue.test(retryAfter)) record.retry_after = retryAfter;
}

export function auditItfFetch(attempts, fetcher = fetch, clock = Date.now) {
    return async (url, options) => {
        const record = itfRequestRecord(new URL(url), new Date(clock()).toISOString(), "http", options?.method);
        try {
            const response = await fetcher(url, { ...options, redirect: "manual" });
            const status = response.status;
            const sample = mediaType(response.headers) === "text/html" && (response.ok || status === 403 || status >= 500)
                ? await htmlSample(response.clone()).catch(() => "") : "";
            recordItfResponse(record, status, response.headers, sample);
            if (record.outcome === "redirects" && options?.redirect === "error") {
                await response.body?.cancel();
                throw new TypeError("ITF redirected the request.");
            }
            return response;
        } catch (error) {
            record.outcome ||= error?.name === "TimeoutError" ? "timeouts" : "network_errors";
            throw error;
        } finally {
            attempts.push(record);
        }
    };
}
