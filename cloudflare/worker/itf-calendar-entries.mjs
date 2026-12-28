import { addDays, entryPlayerNames, freshSpecialRankings, monday, specialRanks, validDate } from "./entry-utils.mjs";
import { ITF_LIVE_CALENDAR as CALENDAR, reserveItf } from "./itf-draw-source.mjs";
import {
    appendItfBrowserAttempts, auditItfFetch, htmlSample, itfBrowserScript, itfRequestRecord, recordItfResponse,
} from "./itf-request-audit.mjs";
import { strengthNameKey } from "./tournament-strength.mjs";
import {
    calendarAlerts, countryFlagAlerts, entryDuplicateAlert, itfBlockEmail, itfUpdateEmail, previousItfSeedAlerts,
} from "./update-email.mjs";
import { payloadBytes, requireWtargStorage, storageCharge } from "./wtarg-storage.mjs";
import { activePlayerAlias, projectSeeds, readRankingWeek, readSeedingWeek, wtaIdsForItfPlayers } from "./wta-ranking-weeks.mjs";
import { rankingEntrySpecialRankings } from "./wtarg-ranking-assets.mjs";

const DAY = 86400000;
const HOUR = 3600000;
const PAGE_SIZE = 125;
const CALENDAR_HOURS = [7, 9, 11, 19];
export const ITF_LIVE_ENTRIES = "wtarg:itf_entries_live";
const ITF_API = "https://www.world.tennis/tennis/api/TournamentApi/";
const madrid = new Intl.DateTimeFormat("en-CA", { timeZone: "Europe/Madrid",
    year: "numeric", month: "2-digit", day: "2-digit", hour: "2-digit", hourCycle: "h23" });
const iso = now => new Date(now).toISOString();
const validKey = key => /^w-itf-[a-z]{3}-\d{4}-\d{1,6}$/.test(key);
const text = (value, limit = 100) => String(value ?? "").trim().slice(0, limit);

export const itfCalendarEnabled = env => env.WTARG_ITF_CALENDAR_ENABLED === "true";
export const itfEntriesEnabled = env => env.WTARG_ITF_ENTRIES_ENABLED === "true";

function madridSlot(now, hours) {
    const time = stamp => {
        const parts = Object.fromEntries(madrid.formatToParts(stamp).map(({ type, value }) => [type, value]));
        return { date: `${parts.year}-${parts.month}-${parts.day}`, hour: Number(parts.hour) };
    };
    const current = time(now);
    const hour = hours ? hours.findLast(hour => hour <= current.hour) : current.hour;
    if (hour === undefined || current.hour >= hour + 1) return null;
    const id = hours ? `${current.date}T${String(hour).padStart(2, "0")}` : `${current.date}-manual`;
    return { day: current.date, id, hour };
}

export function normalizeItfCalendarPage(page, job) {
    if (!Array.isArray(page?.items) || !Number.isInteger(page.totalItems) || page.totalItems < 1 || page.totalItems > 2500 ||
        job.total != null && page.totalItems !== job.total || !page.items.length || page.items.length > PAGE_SIZE ||
        job.offset + page.items.length > page.totalItems) throw new Error("Incomplete ITF calendar page.");
    const events = page.items.map(item => {
        const key = text(item.tournamentKey, 40).toLowerCase();
        const startDate = text(item.startDate, 10), endDate = text(item.endDate, 10);
        const name = text(item.tournamentName);
        const level = /\bW(?:100|75|60|50|35|25|15)\b/i.exec(`${item.category || ""} ${name}`)?.[0].toUpperCase();
        if (!validKey(key) || !validDate(startDate) || !validDate(endDate) || startDate > endDate || !name || !level) {
            throw new Error("Unrecognized ITF calendar event.");
        }
        const status = [item.status, item.tournamentStatus, item.statusDesc, item.tournamentStatusDesc,
            item.tourStatusCode, item.tourStatusDesc, name].join(" ");
        return { key: `itf:${key}`, name, level, startDate, endDate,
            surface: text(item.surfaceDesc || item.surface, 30), country: text(item.hostNationCode || item.countryCode, 3).toUpperCase(),
            ...(item.category ? { category: text(item.category) } : {}),
            ...(item.hostNation ? { hostNation: text(item.hostNation) } : {}),
            ...(typeof item.tournamentLink === "string" && item.tournamentLink.startsWith("/en/tournament/")
                ? { tournamentLink: item.tournamentLink } : {}),
            ...(item.indoorOrOutDoor === "Indoor" ? { indoor: true } : {}),
            ...(/\bCN\b|cancel|postponed/i.test(status) ? { cancelled: true } : {}),
            ...(/multi[- ]week/i.test(`${item.category || ""} ${name}`) ? { multiweek: true } : {}),
        };
    });
    const combined = new Map(job.items.map(event => [event.key, event]));
    for (const event of events) {
        const previous = combined.get(event.key);
        if (previous && JSON.stringify(previous) !== JSON.stringify(event)) throw new Error("Conflicting ITF calendar editions.");
        combined.set(event.key, event);
    }
    if (combined.size === job.items.length) throw new Error("ITF calendar repeated an entire page.");
    return { ...job, total: page.totalItems, offset: job.offset + events.length, items: [...combined.values()] };
}

function calendarChanges(previous, current, day) {
    const changes = (previous?.changes || []).filter(group => group.date >= addDays(day, -2) && group.date <= day);
    const records = [];
    if (!previous) return { changes, records };
    const before = new Map(previous.items.map(event => [event.key, event]));
    const after = new Map(current.items.map(event => [event.key, event]));
    for (const [key, event] of before) {
        const newer = after.get(key);
        if (event.cancelled || event.endDate < day) continue;
        if (newer?.cancelled || !newer && event.startDate >= current.from && event.endDate <= current.to) {
            records.push({ key, action: "cancelled", before: event });
        } else if (newer) {
            const fields = ["startDate", "endDate", "name", "country", "surface", "level"]
                .filter(name => newer[name] !== event[name]);
            if (fields.length) records.push({ key, action: "changed", fields, before: event, after: newer });
        }
    }
    for (const [key, event] of after) {
        if (event.cancelled || event.endDate < day || event.startDate < previous.from || event.endDate > previous.to) continue;
        if (!before.has(key) || before.get(key).cancelled) records.push({ key, action: "added", after: event });
    }
    if (records.length) {
        const existing = changes.find(group => group.date === day);
        if (existing) existing.changes.push(...records);
        else changes.push({ date: day, changes: records });
    }
    return { changes, records };
}

async function entryAlerts(db, previous, current, earlyDates, now) {
    const { key, name, startDate, players, withdrawals } = current;
    const label = `${name} (${startDate})`;
    const events = [];
    if (!previous) {
        const count = players.filter(player => player.player_id).length;
        events.push({ action: "entry", key, text: `Entry list published for ${label}. ${count} players listed.` });
    }
    const listed = new Set(players.map(player => player.player_id));
    const prior = previous?.players || [];
    const previouslyListed = new Set(prior.map(player => player.player_id));
    const known = new Set((previous?.withdrawals || []).filter(row => !previouslyListed.has(row.player_id))
        .map(row => `${row.player_id}:${row.date}`));
    const departures = new Map();
    for (const row of withdrawals) {
        if (row.country !== "ARG" || listed.has(row.player_id) || known.has(`${row.player_id}:${row.date}`)) continue;
        departures.set(row.player_id, row);
    }
    // Compare the entire roster, including alternates, even before the public withdrawal cutoff.
    const activeSections = new Set(players.filter(row => row.player_id).map(row => row.type));
    const complete = prior.every(row => !row.player_id ||
        (current.sections.includes(row.type) && activeSections.has(row.type)));
    for (const row of prior) {
        const id = row.player_id;
        if (row.country !== "ARG" || !id || listed.has(id) || departures.has(id)) continue;
        const date = earlyDates.get(id);
        if (date || complete) departures.set(id, { ...row, date });
    }
    const names = await entryPlayerNames(db, "itf", [...departures.keys()]);
    const observed_at = iso(now);
    for (const [player_id, row] of departures) {
        const player = names.get(player_id) || row.name;
        if (row.date) {
            events.push({ action: "withdrawal", key, player_id, player, observed_at, date: row.date,
                text: `${player} withdrew from ${label} on ${row.date}.` });
        } else {
            events.push({ action: "itf-removal", key, player_id, player, observed_at,
                text: `${player} is no longer on the entry list for ${label}.` });
        }
    }
    return events;
}

function acceptanceFingerprint(players) {
    return JSON.stringify(players.map(player => [player.player_id || player.name, player.type, player.pos_num]).sort());
}

function seedAlert(previous, current, main, limit, week, ids) {
    const alerted = new Set(current.seed_alerted);
    const candidates = main.filter(player => player.player_id && player.pos_num <= limit &&
        !player.seed_rank && !alerted.has(player.player_id));
    if (!candidates.length || previous && acceptanceFingerprint(previous.players) === acceptanceFingerprint(current.players)) {
        return null;
    }
    const ranking = rankingIndex(week);
    if (!ranking.byId.size) return null;
    // A missing ITF-to-WTA link can still have an unambiguous match in the seeding week.
    const names = entryNameIds(current.players);
    const missing = candidates.filter(player => ids.has(player.player_id) || !rankByName(player, names, ranking.byName));
    if (!missing.length) return null;
    const details = missing.map(player =>
        `${player.name} (main pos ${player.pos_num}, entry rank ${entryRank(player)})`).join(", ");
    return {
        action: "itf-seed", key: current.key,
        players: missing.map(({ player_id, pos_num }) => ({ player_id, pos_num })),
        text: `Missing WTA rankings for ${current.name} (${current.startDate}), top ${limit} seeds. ${details}.`,
    };
}

const mainCodes = new Set(["MDA", "DA", "CA", "JR", "JA", "JE", "SE", "WC"]);
const months = "Jan Feb Mar Apr May Jun Jul Aug Sep Oct Nov Dec".split(" ");
const wtaRank = /^[1-9]\d*$/;
const acceptanceRank = /^(?:[1-9]\d*|[A-Z]+ \([1-9]\d*\))$/;
const entryCountry = country => ({ GRC: "GRE", PRT: "POR" })[country] || country;

function missingEntryRankingWeek(model) {
    if (model.entry_rank_date || !validDate(model.startDate) || !Array.isArray(model.players) ||
        !model.players.some(player => player.player_id) || model.players.some(player => acceptanceRank.test(player.rank))) return "";
    return addDays(monday(model.startDate), -21);
}

function entryNameKey({ name, country }) {
    const code = entryCountry(country);
    return typeof name === "string" && name && /^[A-Z]{3}$/.test(code) ? code + ":" + strengthNameKey(name) : "";
}

async function itfEntryRankingIds(db, players) {
    const requested = [...new Map(players.filter(player => player.player_id).map(player => [
        player.player_id, { id: player.player_id, country: entryCountry(player.country),
            name: strengthNameKey(player.name).toLowerCase() },
    ])).values()];
    const { results } = await db.prepare(`WITH requested AS (
        SELECT json_extract(value,'$.id') AS id, json_extract(value,'$.country') AS country,
            json_extract(value,'$.name') AS name FROM json_each(?)
    ), identities AS (
        SELECT r.id, coalesce(i.player_key, (SELECT CASE count(DISTINCT a.player_key)
            WHEN 0 THEN NULL WHEN 1 THEN min(a.player_key) ELSE '' END
            FROM wtarg_player_aliases a JOIN wtarg_players p USING (player_key)
            WHERE a.normalized_alias=r.name AND length(r.country)=3
                AND (p.country='' OR CASE p.country WHEN 'GRC' THEN 'GRE' WHEN 'PRT' THEN 'POR' ELSE p.country END=r.country)
                AND ${activePlayerAlias}
        )) AS player_key
        FROM requested r LEFT JOIN wtarg_player_ids i ON i.source='itf' AND i.source_id=r.id
    )
    SELECT i.id, w.source_id AS wta_id,
        CASE WHEN json_type(p.profile_json,'$.additional_wta_ids')='array'
            THEN json_extract(p.profile_json,'$.additional_wta_ids') ELSE '[]' END AS additional_wta_ids
    FROM identities i LEFT JOIN wtarg_players p ON p.player_key=i.player_key
    LEFT JOIN wtarg_player_ids w INDEXED BY wtarg_player_primary_id
        ON w.player_key=i.player_key AND w.source='wta' AND w.is_primary=1
    WHERE w.source_id IS NOT NULL OR i.player_key=''`).bind(JSON.stringify(requested)).all();
    return new Map(results.map(({ id, wta_id, additional_wta_ids }) =>
        [id, wta_id ? [wta_id, ...JSON.parse(additional_wta_ids)] : []]));
}

function rankingIndex({ date, rows }) {
    const byId = new Map(), byName = new Map();
    for (const row of rows) {
        if (!Number.isSafeInteger(row.rank) || row.rank <= 0) continue;
        byId.set(String(row.id), row.rank);
        const key = entryNameKey(row);
        if (key) byName.set(key, byName.has(key) ? null : row.rank);
    }
    return { date, byId, byName };
}

function entryRank(player) {
    if (!player.wta_entry_rank) return player.rank;
    return player.entry ? `${player.entry} (${player.wta_entry_rank})` : String(player.wta_entry_rank);
}

function entryNameIds(players) {
    const names = new Map();
    for (const player of players) {
        const key = entryNameKey(player);
        if (player.player_id && key) names.set(key, names.has(key) ? null : player.player_id);
    }
    return names;
}

function rankByName(player, names, byName) {
    const key = entryNameKey(player);
    return names.get(key) === player.player_id ? byName.get(key) : null;
}

function applyDeadlineRanks(model, ranking, ids) {
    const names = entryNameIds(model.players);
    model.entry_rank_date = ranking.date;
    for (const player of model.players) {
        if (!player.player_id) continue;
        const linked = ids.get(player.player_id);
        player.wta_entry_rank = (linked ? linked.map(id => ranking.byId.get(id)).find(rank => rank !== undefined) :
            rankByName(player, names, ranking.byName)) ?? undefined;
    }
}

function directEntryRank(player, type) {
    if (player?.type !== type || player.entry || !player.player_id) return null;
    const rank = entryRank(player);
    return wtaRank.test(rank) ? Number(rank) : null;
}

async function applyItfSpecialRankings(env, models, today) {
    const candidates = [];
    for (const model of models) {
        if (!validDate(model.startDate) || !Array.isArray(model.players)) continue;
        const week = monday(model.startDate);
        for (const [index, player] of model.players.entries()) {
            if (!player.player_id || player.entry || acceptanceRank.test(player.rank)) continue;
            if (model.sections && !model.sections.includes(player.type)) continue;
            const next = model.players[index + 1];
            const below = directEntryRank(next, player.type);
            const above = directEntryRank(model.players[index - 1], player.type);
            if (!above && player.pos_num !== 1) continue;
            // A blank at the end of a section can still follow ranked direct acceptances.
            if (!below && (!above || next?.type === player.type || player.wta_entry_rank || player.rank !== "-")) continue;
            if (player.wta_entry_rank && player.wta_entry_rank <= below) continue;
            candidates.push({ player, week, above, below });
        }
    }
    if (!candidates.length) return;
    const evidence = freshSpecialRankings(await rankingEntrySpecialRankings(env).catch(() => null), today);
    if (!evidence) return;
    const ids = await itfEntryRankingIds(env.ENTRY_LISTS_DB, candidates.map(({ player }) => player)).catch(() => null);
    if (!ids) return;
    for (const { player, week, above, below } of candidates) {
        const linked = ids.get(player.player_id) || [];
        const ranks = specialRanks(evidence, linked, week);
        if (!ranks.length) {
            for (const id of linked) {
                const rank = evidence.preArchive?.[id];
                if (Number.isInteger(rank) && rank > 0 && rank <= 750 && !ranks.includes(rank)) ranks.push(rank);
            }
        }
        // A regular WTA rank takes precedence over an equal SR.
        if (ranks.length !== 1 || ranks[0] < (above ?? 0) || ranks[0] >= (below ?? Infinity)) continue;
        player.current_rank = player.wta_entry_rank ?? null;
        player.rank = `${ranks[0]} (SR)`;
        player.special_ranking = "inferred";
    }
}

function withdrawalDate(information) {
    const match = /\b(\d{1,2})\s+([A-Za-z]{3})\s+(\d{4})\b/.exec(information || "");
    if (!match) return "";
    const month = months.indexOf(match[2][0].toUpperCase() + match[2].slice(1).toLowerCase()) + 1;
    const value = `${match[3]}-${String(month).padStart(2, "0")}-${match[1].padStart(2, "0")}`;
    return validDate(value) ? value : "";
}

export function normalizeItfAcceptance(data, event, previous, day, earlyDates, duplicates) {
    const groups = Array.isArray(data) && data.filter(group => /^women['’]s$/i.test(group?.playerTypeDesc || ""));
    if (groups?.length !== 1 || !Array.isArray(groups[0].entryClassifications)) throw new Error("Unrecognized ITF acceptance list.");
    const old = new Map((previous?.players || []).filter(player => player.player_id).map(player => [player.player_id, player]));
    const deadline = addDays(monday(event.startDate), -12);
    const withdrawals = new Map((previous?.withdrawals || []).filter(row => row.date >= deadline).map(row => [row.player_id, row]));
    const players = [], sections = new Set();
    for (const group of groups[0].entryClassifications) {
        const code = group?.entryClassificationCode;
        const type = mainCodes.has(code) ? "MAIN" : code === "Q" ? "QUAL" : code === "A" ? "ALT" : "";
        if (!type && code !== "W") continue;
        if (!Array.isArray(group.entries) || group.entries.length > 2000) throw new Error("Incomplete ITF acceptance section.");
        if (type) sections.add(type);
        for (const [index, entry] of group.entries.entries()) {
            if (!entry || (entry.players != null && (!Array.isArray(entry.players) || entry.players.length > 1))) {
                throw new Error("Invalid ITF singles entry.");
            }
            const player = entry.players?.[0];
            const pos = text(entry.positionDisplay, 12) || "-";
            // ITF displays MDO in place of the position but keeps the row in order.
            const pos_num = pos === "MDO" ? index + 1 : Number(pos.replace(/\D/g, "")) || 999;
            const priority = text(entry.priority, 4);
            if (!player) {
                if (type && (entry.isAvailableSlot || entry.isExemption)) players.push({ pos, pos_num, priority, type,
                    name: entry.isAvailableSlot ? "(Available Slot)" : "(Special Exempt)", country: "-", rank: "-", wtn: "-", entry: "" });
                continue;
            }
            if (player.hiddenPlayer) continue;
            const player_id = text(player.playerId || player.playerID || player.id, 16);
            const name = text(`${player.givenName || ""} ${player.familyName || ""}`);
            const country = text(player.nationalityCode, 3).toUpperCase() || "-";
            if (!/^\d{1,15}$/.test(player_id) || !name) throw new Error("ITF entry is missing its player identity.");
            const wtn = text(player.worldRating, 12) || "-";
            const itfRank = text(player.itfWorldTennisRanking || player.itfBTRank, 12);
            const reportedRank = text(player.atpWtaRank, 12);
            const ranking = wtaRank.test(reportedRank) ? reportedRank : "";
            const rank = ranking || (itfRank ? `ITF ${itfRank}` : wtn === "-" ? "-" : `WTN ${wtn}`);
            if (code === "W") {
                const observed = withdrawalDate(entry.information);
                if (!observed || observed > day) continue;
                if (observed < deadline) {
                    earlyDates?.set(player_id, observed);
                    continue;
                }
                const saved = withdrawals.get(player_id);
                const former = saved?.date === observed ? saved : old.get(player_id);
                withdrawals.set(player_id, { player_id, name, country, date: observed, pos: former?.pos || "",
                    type: former?.type || "", rank: former?.rank && former.rank !== "-" ? former.rank : rank });
                continue;
            }
            const special = type === "MAIN" && code !== "DA" && code !== "MDA" ? code : "";
            players.push({ player_id, name, country, type, pos, pos_num, priority, wtn,
                rank: special ? `${special} (${ranking || "-"})` : rank, entry: special });
        }
    }
    if (!players.some(player => player.player_id)) throw new Error("ITF acceptance list is unpublished or empty.");
    for (const player of previous?.players || []) if (!sections.has(player.type)) players.push(player);
    players.sort((a, b) => ["MAIN", "QUAL", "ALT"].indexOf(a.type) - ["MAIN", "QUAL", "ALT"].indexOf(b.type) ||
        Number(Boolean(b.player_id)) - Number(Boolean(a.player_id)) || a.pos_num - b.pos_num);
    const seen = new Map();
    const unique = players.filter(player => {
        const { player_id, type } = player;
        if (!player_id) return true;
        const kept = seen.get(player_id);
        if (!kept) {
            seen.set(player_id, player);
            return true;
        }
        if (duplicates && !duplicates.has(player_id)) {
            duplicates.set(player_id, { name: kept.name, kept: kept.type, removed: type });
        }
        return false;
    });
    return { ...event, key: event.key.replace(/^itf:/, ""), deadline, sections: [...sections],
        players: unique, withdrawals: [...withdrawals.values()] };
}

function tournamentUrl(endpoint, query) {
    const url = new URL(endpoint, ITF_API);
    url.search = new URLSearchParams(query);
    return url;
}

export async function fetchItfData(db, fetcher, now, url) {
    const response = await fetcher(url, { headers: { Accept: "application/json" }, redirect: "error", signal: AbortSignal.timeout(15000) });
    const contentType = (response.headers.get("content-type") || "").toLowerCase();
    if (response.status === 403 || response.status === 429 || contentType.includes("text/html") ||
        response.headers.get("cf-mitigated") === "challenge") {
        await response.body?.cancel();
        await pauseItf(db, now);
        throw Object.assign(new Error("ITF did not return JSON (HTTP " + response.status + ")."),
            { blocked: true, retryInBrowser: response.ok });
    }
    if (!response.ok || !contentType.includes("json")) throw new Error("ITF did not return JSON.");
    const value = await response.text();
    if (value.length > 1500000) throw new Error("The ITF response exceeded its size limit.");
    return JSON.parse(value);
}

export async function pauseItf(db, now) {
    await db.prepare("UPDATE wtarg_source_state SET backoff_until=max(backoff_until,?) WHERE source='wtarg:pace' AND scope='itf'")
        .bind(now + 60000).run();
}

async function snapshot(db, kind, key = "global") {
    const value = await db.prepare("SELECT payload_json FROM wta_snapshots WHERE kind=? AND scope=?").bind(kind, key).first("payload_json");
    return value ? JSON.parse(value) : null;
}

function upsert(db, kind, key, payload, now, expires, token) {
    return db.prepare(`INSERT INTO wta_snapshots(kind,scope,payload_json,fetched_at,expires_at)
        SELECT ?,?,?,?,? WHERE EXISTS(SELECT 1 FROM wta_refresh_state WHERE kind=? AND scope='global' AND lease_token=?)
        ON CONFLICT(kind,scope) DO UPDATE SET payload_json=excluded.payload_json,fetched_at=excluded.fetched_at,expires_at=excluded.expires_at
        WHERE wta_snapshots.fetched_at<excluded.fetched_at`).bind(kind, key, JSON.stringify(payload), iso(now), expires, kind, token);
}

const ITF_BROWSER_SCRIPT = String.raw`async ({ page }, start, path) => {
    const landing = await page.goto(start, { waitUntil: "domcontentloaded", timeout: 12000 });
    const headers = landing.headers();
    if (!landing.ok() || headers["cf-mitigated"] === "challenge") {
        return { landing: true, status: landing.status(), contentType: headers["content-type"],
            challenge: headers["cf-mitigated"], ray: headers["cf-ray"], retryAfter: headers["retry-after"] };
    }
    return page.evaluate(async endpoint => {
        if (location.origin !== "https://www.world.tennis") return null;
        const response = await fetch(endpoint, { headers: { "Content-Type": "application/json" } });
        const contentType = (response.headers.get("content-type") || "").toLowerCase();
        const challenge = response.headers.get("cf-mitigated");
        const data = response.ok && challenge !== "challenge" && contentType.includes("json") ? await response.json() : null;
        const sample = contentType.includes("text/html") && response.status !== 429
            ? await (${htmlSample})(response).catch(() => "") : "";
        return { status: response.status, contentType, data, sample, challenge,
            ray: response.headers.get("cf-ray"), retryAfter: response.headers.get("retry-after") };
    }, path);
}`;

export async function browserItfData(browser, url, now, attempts) {
    const start = url.pathname.startsWith("/tennis/api/PlayerApi/") ? "https://www.world.tennis/en/players/"
        : "https://www.world.tennis/en/tournament-calendar/womens-world-tennis-tour-calendar/";
    const request = url.pathname + url.search;
    const code = itfBrowserScript(ITF_BROWSER_SCRIPT, start, request);
    const response = await browser.script(code, { library: "playwright", timeout: 18000, keepAlive: 10000 });
    const sessionId = response.headers.get("cf-browser-session-id");
    try {
        if (!response.ok) throw new Error(`ITF browser session returned HTTP ${response.status}.`);
        const result = (await response.json()).result;
        const first = attempts.length;
        appendItfBrowserAttempts(attempts, result);
        if (!result?.status) throw new Error("ITF browser did not reach the official site.");
        const { status, contentType, data, challenge, ray, retryAfter, sample } = result;
        const target = itfRequestRecord(result.landing ? new URL(start) : url, iso(now), "browser");
        const index = attempts.findLastIndex((record, i) => i >= first && record.host === target.host &&
            record.path === target.path && record.method === "GET" && record.http_status === status &&
            Object.entries(target.parameters).every(([key, value]) => record.parameters[key] === value));
        // Enrich the observed request with the sampled response used for alerts, without counting it twice.
        const attempt = index < 0 ? target : attempts.splice(index, 1)[0];
        const cached = attempt.outcome === "cache_hits";
        const headers = new Headers({ "content-type": contentType || "", "cf-mitigated": challenge || "",
            "cf-ray": ray || "", "retry-after": retryAfter || "" });
        recordItfResponse(attempt, status, headers, sample);
        if (attempt.outcome === "http_success" && !data) attempt.outcome = "incomplete";
        attempts.push(attempt);
        if (attempt.outcome !== "http_success") {
            throw Object.assign(new Error(`Official ITF ${attempt.operation} did not return JSON (HTTP ${status}).`),
                { blocked: status === 403 || status === 429 || attempt.outcome === "html_blocks", status });
        }
        if (cached) attempt.outcome = "cache_hits";
        return data;
    } finally {
        if (sessionId) await browser.closeSession(sessionId).catch(() => console.warn("ITF browser did not close."));
    }
}

async function advanceCalendar(db, fetcher, job, slot, now, env, attempts) {
    const year = Number(slot.day.slice(0, 4));
    const state = job || { from: addDays(`${year}-01-01`, -45), to: `${year + 1}-12-31`, offset: 0, items: [] };
    const parameters = { circuitCode: "WT", searchString: "", skip: state.offset, take: PAGE_SIZE,
        dateFrom: state.from, dateTo: state.to, isOrderAscending: "true", orderField: "startDate" };
    const url = tournamentUrl("GetCalendar", parameters);
    const page = env.ITF_BROWSER ? await browserItfData(env.ITF_BROWSER, url, now, attempts)
        : await fetchItfData(db, fetcher, now, url);
    const next = normalizeItfCalendarPage(page, state);
    if (next.offset !== next.total) return { job: next };
    const previous = await snapshot(db, CALENDAR);
    const { changes, records } = calendarChanges(previous, next, slot.day);
    return { key: "global", expires: null, events: calendarAlerts(records),
        data: { schema_version: 1, fetched_at: iso(now), from: next.from, to: next.to, items: next.items, changes } };
}

async function acceptanceQueue(db, slot) {
    const upcoming = (await snapshot(db, CALENDAR))?.items;
    const { results } = await db.prepare(`SELECT t.name,t.start_date AS startDate,t.end_date AS endDate,
        t.category AS level,t.surface,s.source_event_key AS key,
        t.country,
        EXISTS(SELECT 1 FROM wtarg_draws d WHERE d.tournament_key=t.tournament_key AND d.draw_code IN ('MDS','QS')
            AND d.status IN ('active','complete') AND d.roster_hash IS NOT NULL) AS closed
        FROM wtarg_tournaments t INDEXED BY wtarg_tournaments_by_start
        JOIN wtarg_tournament_sources s ON s.tournament_key=t.tournament_key AND s.source='itf'
        WHERE t.source='itf' AND t.start_date BETWEEN ? AND ? ORDER BY t.start_date,s.source_event_key LIMIT 128`)
        .bind(addDays(slot.day, -14), addDays(slot.day, 23)).all();
    const saved = new Map(results.map(event => [event.key, event]));
    const events = (upcoming || results).flatMap(event => {
        const key = event.key.replace(/^itf:/, "");
        return validKey(key) && validDate(event.startDate) && validDate(event.endDate) && !event.cancelled && !saved.get(key)?.closed &&
            slot.day <= event.endDate && addDays(monday(event.startDate), -17) <= slot.day ? [{ ...event, key }] : [];
    });
    const { results: draws } = await db.prepare("SELECT DISTINCT json_extract(payload_json,'$.key') AS key FROM wta_snapshots " +
        "WHERE kind='wtarg:itf_draw_index' AND expires_at>?").bind(Date.parse(slot.day)).all();
    const closed = new Set(draws.map(draw => draw.key));
    return events.filter(event => !closed.has(event.key)).slice(0, 52);
}

async function advanceEntries(db, fetcher, job, slot, now, env, attempts) {
    const queue = job || await acceptanceQueue(db, slot);
    if (!queue.length) return {};
    const [{ retryInBrowser, ...event }, ...remaining] = queue;
    const url = tournamentUrl("GetAcceptanceList", { tournamentKey: event.key, circuitCode: "WT" });
    try {
        const data = retryInBrowser && env.ITF_BROWSER
            ? await browserItfData(env.ITF_BROWSER, url, now, attempts)
            : await fetchItfData(db, fetcher, now, url);
        const previous = await snapshot(db, ITF_LIVE_ENTRIES, event.key);
        const earlyDates = new Map();
        const duplicates = new Map();
        const accepted = normalizeItfAcceptance(data, event, previous, slot.day, earlyDates, duplicates);
        accepted.seed_alerted = previous?.seed_alerted ?? await previousItfSeedAlerts(db, event.key);
        const entryWeek = missingEntryRankingWeek(accepted);
        const [week, deadline] = await Promise.all([
            readSeedingWeek(env, monday(event.startDate), slot.day).catch(() => null),
            entryWeek ? readRankingWeek(env, entryWeek).catch(() => null) : null,
        ]);
        if (deadline) {
            const ids = await itfEntryRankingIds(db, accepted.players).catch(() => null);
            if (ids) applyDeadlineRanks(accepted, rankingIndex(deadline), ids);
        }
        const events = await entryAlerts(db, previous, accepted, earlyDates, now);
        const duplicate = await entryDuplicateAlert(env, "itf", previous, accepted, duplicates);
        if (duplicate) events.push(duplicate);
        events.push(...await countryFlagAlerts(env, accepted.players, previous?.players || [], accepted.name));
        if (week) {
            const ids = await wtaIdsForItfPlayers(db, accepted.players.map(player => player.player_id)).catch(() => null);
            if (ids) {
                const ranks = new Map(week.rows.map(row => [row.id, row.rank]));
                for (const player of accepted.players) {
                    player.seed = "";
                    player.seed_rank = ranks.get(ids.get(player.player_id)) ?? "";
                }
                const main = accepted.players.filter(player => player.type === "MAIN");
                const limit = main.length <= 24 ? 8 : 16;
                projectSeeds(main, limit);
                const alert = seedAlert(previous, accepted, main, limit, week, ids);
                if (alert) events.push(alert);
            }
        }
        return { job: remaining.length ? remaining : null, key: event.key, data: accepted, events,
            expires: Date.parse(event.endDate) + 2 * DAY };
    } catch (error) {
        const reason = attempts.at(-1)?.reason;
        if (!retryInBrowser && env.ITF_BROWSER && error.retryInBrowser && (!reason || reason === "unexpected_html")) {
            return { job: [{ ...event, retryInBrowser: true }, ...remaining], error: error.message, retry: now + 60000 };
        }
        if (retryInBrowser && error.blocked) await pauseItf(db, now);
        if (error.blocked) await itfBlockEmail(env, "entry list", attempts.at(-1), event.key, now);
        return { job: remaining.length ? remaining : null, error: error.message };
    }
}

export async function scheduledItfCalendarEntries(env, {
    now = Date.now(), fetcher = fetch, attempts = [], refreshCalendar = false,
} = {}) {
    const db = env.ENTRY_LISTS_DB;
    if (!db) return;
    const calendarSlot = itfCalendarEnabled(env) && madridSlot(now, refreshCalendar ? null : CALENDAR_HOURS);
    const entriesEnabled = itfEntriesEnabled(env);
    if (!calendarSlot && !entriesEnabled) return;
    const kind = calendarSlot ? CALENDAR : ITF_LIVE_ENTRIES;
    const current = await db.prepare("SELECT * FROM wta_refresh_state WHERE kind=? AND scope='global'").bind(kind).first();
    const stored = current?.job_json ? JSON.parse(current.job_json) : null;
    const entriesSlot = entriesEnabled && madridSlot(now, [6, 8, 10]);
    // Warm up the feed once on activation. Later passes use the Madrid slots.
    const bootstrap = !current || stored?.slot?.endsWith("-manual") && stored.queue;
    const slot = calendarSlot || entriesSlot || (bootstrap && madridSlot(now, null));
    if (!slot) return;
    if (current?.lease_until > now || (stored?.slot === slot.id && !stored.queue) || current?.next_refresh_at > now) return;
    if (await db.prepare("SELECT 1 FROM wta_snapshots WHERE kind='wtarg:admin_lock' AND scope='global'").first()) return;
    const reservation = await reserveItf(db, now);
    if (!reservation) return;
    const token = crypto.randomUUID();
    const lease = await db.prepare(`INSERT INTO wta_refresh_state(kind,scope,lease_until,lease_token) VALUES (?,'global',?,?)
        ON CONFLICT(kind,scope) DO UPDATE SET lease_until=excluded.lease_until,lease_token=excluded.lease_token
        WHERE lease_until<=? RETURNING lease_token`).bind(kind, now + 45000, token, now).first();
    if (!lease) return;
    const job = stored?.slot === slot.id ? stored.queue : null;
    let result, email;
    try {
        const audited = auditItfFetch(attempts, fetcher);
        result = await (calendarSlot ? advanceCalendar : advanceEntries)(db, audited, job, slot, now, env, attempts);
        if (result.data) {
            email = await itfUpdateEmail(env, {
                kind, key: result.key, token, now, events: result.events, calendar: Boolean(calendarSlot),
            });
            // Save the IDs in the same guarded batch as the email, including across ranking outages.
            const seed = email && result.events.find(event => event.action === "itf-seed");
            if (seed) result.data.seed_alerted.push(...seed.players.map(player => player.player_id));
            await requireWtargStorage(db, env, storageCharge(payloadBytes(result.data) + (email?.bytes || 0), email ? 2 : 1));
        }
    } catch (error) {
        // Keep the accepted snapshot after interrupted or blocked calendar pagination.
        if (calendarSlot && error.blocked) await itfBlockEmail(env, "calendar", attempts.at(-1), "", now);
        const year = Number(slot.day.slice(0, 4));
        result = { job: job || (calendarSlot ? { from: `${year}-01-01`, to: `${year + 1}-12-31`, offset: 0, items: [] } : null),
            error: error.message, retry: now + 15 * 60000 };
    }
    // Keep the pagination checkpoint and the completed-slot marker through shared cleanup.
    const finish = db.prepare(`UPDATE wta_refresh_state SET job_json=?,job_expires_at=?,next_refresh_at=?,
        last_success_at=coalesce(?,last_success_at),
        lease_token=NULL,lease_until=0,error=? WHERE kind=? AND scope='global' AND lease_token=?`)
        .bind(JSON.stringify({ slot: slot.id, queue: result.job || null }), now + HOUR, result.retry || 0,
            result.data ? iso(now) : null, result.error || null, kind, token);
    const statements = [];
    if (result.data) {
        statements.push(upsert(db, kind, result.key, result.data, now, result.expires, token));
        if (email) statements.push(email.statement);
    }
    await db.batch([...statements, finish]);
    return reservation.not_before;
}

export async function itfCalendarEntriesResponse(request, env, headers) {
    const db = env.ENTRY_LISTS_DB;
    const calendar = new URL(request.url).pathname.endsWith("/itf-calendar");
    if (!db || !(calendar ? itfCalendarEnabled(env) : itfEntriesEnabled(env))) return Response.json({ snapshot: null }, { headers });
    if (calendar) return Response.json({ snapshot: await snapshot(db, CALENDAR) }, { headers });
    const { results } = await db.prepare("SELECT payload_json,fetched_at FROM wta_snapshots WHERE kind=? AND expires_at>? LIMIT 96")
        .bind(ITF_LIVE_ENTRIES, Date.now()).all();
    const saved_at = results.map(row => row.fetched_at).sort().at(-1);
    const models = results.map(row => ({ ...JSON.parse(row.payload_json), fetched_at: row.fetched_at }));
    // Older accepted rosters can already be closed to further ITF polling.
    const pending = models.map(model => [model, missingEntryRankingWeek(model)]).filter(([, week]) => week);
    const rankings = new Map(await Promise.all([...new Set(pending.map(([, week]) => week))].map(async week => {
        const snapshot = await readRankingWeek(env, week).catch(() => null);
        return [week, snapshot && rankingIndex(snapshot)];
    })));
    const ready = pending.filter(([, week]) => rankings.get(week));
    if (ready.length) {
        const ids = await itfEntryRankingIds(db, ready.flatMap(([model]) => model.players)).catch(() => null);
        if (ids) for (const [model, week] of ready) applyDeadlineRanks(model, rankings.get(week), ids);
    }
    await applyItfSpecialRankings(env, models, iso(Date.now()).slice(0, 10));
    for (const model of models) {
        for (const player of Array.isArray(model.players) ? model.players : []) {
            if (model.entry_rank_date && player.wta_entry_rank && !player.special_ranking) player.rank = entryRank(player);
            delete player.wta_entry_rank;
        }
    }
    return Response.json({ snapshot: { schema_version: 1,
        models, saved_at: saved_at || "" } }, { headers });
}
