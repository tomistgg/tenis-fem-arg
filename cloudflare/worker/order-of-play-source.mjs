import { addDays } from "./entry-utils.mjs";
import { ITF_EVENT_ID, ITF_LIVE_CALENDAR, itfDrawSourceEnabled, reserveItf } from "./itf-draw-source.mjs";
import { appendItfBrowserAttempts, attemptStatements } from "./itf-request-audit.mjs";
import { itfScheduleBrowser } from "./order-of-play-browser.mjs";
import { readItfOrderOfPlay, readOrderOfPlay, saveItfOrderOfPlay, saveOrderOfPlay } from "./order-of-play-store.mjs";
import { readWtaBrackets, WTA_DRAW_LOOKAHEAD_DAYS, wtaDrawSourceEnabled } from "./wta-draw-source.mjs";
import { madridRankingWeek, readRankingWeek } from "./wta-ranking-weeks.mjs";
import { projectItfDay, projectWtaApiDays, projectWtaDays, schedulePlayers } from "./order-of-play-provider.mjs";
import { deferTournamentScan, tournamentScanDeferred } from "./tournament-scan.mjs";
import flags from "./order-of-play-flags.json" with { type: "json" };

export const ORDER_OF_PLAY_CRON = "19 */2 * * *";
const ITF = "https://www.world.tennis";
const ITF_KEY = /^w-itf-[a-z]{3}-\d{4}-\d{1,6}$/;
const ITF_PATH = /^\/en\/tournament\/[\w-]+\/[a-z]{3}\/\d{4}\/(w-itf-[\w-]+)\/?$/;
const WTA_KEY = /^https:\/\/www\.wtatennis\.com\/tournaments\/(\d{1,10})\/[\w-]+\/(\d{4})\/player-list$/;
const TIME_ZONES = { BRA: "America/Sao_Paulo", FRA: "Europe/Paris", PER: "America/Lima", SGP: "Asia/Singapore" };
const WTA_TIME_ZONES = { AUS: "Australia/Sydney", NZL: "Pacific/Auckland" };
const DOUBLES_CACHE = "wtarg:order_of_play_doubles_ranks";
const ITF_CHECK = "wtarg:order_of_play_itf_check";
const ITF_SCAN = "wtarg:order_of_play_itf_scan";
const ITF_REFRESH_INTERVAL = 2 * 60 * 60 * 1000;
const ITF_IDLE_RECHECK = 10 * 60000;

async function readUpstream(fetcher, url, type, maximum) {
    const response = await fetcher(url, { headers: { Accept: type }, redirect: "follow", signal: AbortSignal.timeout(20000) });
    if (!response.ok || !response.headers.get("content-type")?.includes(type)) {
        await response.body?.cancel();
        throw new Error(`Unexpected schedule response (HTTP ${response.status}).`);
    }
    const reader = response.body.getReader(), decoder = new TextDecoder();
    let size = 0, text = "";
    try {
        while (true) {
            const { value, done } = await reader.read();
            if (done) return text + decoder.decode();
            size += value.byteLength;
            if (size > maximum) throw new Error("Schedule response exceeded its size limit.");
            text += decoder.decode(value, { stream: true });
        }
    } finally {
        await reader.cancel();
    }
}

function localWindow(now, timeZone) {
    const format = new Intl.DateTimeFormat("en-CA", { timeZone, year: "numeric", month: "2-digit",
        day: "2-digit", hour: "2-digit", hourCycle: "h23" });
    const parts = Object.fromEntries(format.formatToParts(now).map(({ type, value }) => [type, value]));
    return { day: `${parts.year}-${parts.month}-${parts.day}`, open: Number(parts.hour) >= 7 };
}

async function fromItf(browser, attempts, tournament, from, through) {
    const result = await browser.read({ key: tournament.key, url: tournament.source, today: from, tomorrow: through });
    appendItfBrowserAttempts(attempts, result, "order_of_play");
    if (!Array.isArray(result?.days)) throw new Error("Official ITF page did not return valid schedule data.");
    return result.days.filter(({ date }) => date >= from && date <= through && date >= tournament.start && date <= tournament.end)
        .map(({ date, id, courts }) => projectItfDay(date, tournament.event_id, id, courts));
}

async function fromWta(fetcher, tournament, id, year, from, through) {
    try {
        const url = `https://api.wtatennis.com/tennis/tournaments/${id}/${year}/oop`;
        const json = await readUpstream(fetcher, url, "application/json", 3000000);
        return projectWtaApiDays(JSON.parse(json), tournament, id, year, from, through);
    } catch (apiError) {
        try {
            const url = tournament.key.replace(/player-list$/, "order-of-play");
            const html = await readUpstream(fetcher, url, "text/html", 3000000);
            return projectWtaDays(html, tournament, id, from, through);
        } catch (pageError) {
            throw new Error(`WTA schedule API: ${apiError.message} WTA schedule page: ${pageError.message}`);
        }
    }
}

async function findItfTarget(db, now) {
    const { day } = localWindow(now, "UTC");
    const start = addDays(day, -1), end = addDays(day, 1);
    const { results } = await db.prepare(`WITH calendar AS (
            SELECT substr(json_extract(item.value,'$.key'),5) AS key,json_extract(item.value,'$.name') AS name,
                json_extract(item.value,'$.startDate') AS start_date,json_extract(item.value,'$.endDate') AS end_date,
                json_extract(item.value,'$.tournamentLink') AS path,coalesce(json_extract(item.value,'$.cancelled'),0) AS cancelled
            FROM wta_snapshots c CROSS JOIN json_each(c.payload_json,'$.items') item
            WHERE c.kind=? AND c.scope='global' AND json_extract(item.value,'$.startDate')<=?
                AND json_extract(item.value,'$.endDate')>=?), events AS (
            SELECT s.source_event_key AS key,s.event_id,t.name,t.start_date,t.end_date,
                coalesce(nullif(json_extract(t.payload_json,'$.catalog_records[0].tournamentLink'),''),calendar.path) AS path
            FROM wtarg_tournaments t INDEXED BY wtarg_tournaments_by_start
            CROSS JOIN wtarg_tournament_sources s INDEXED BY wtarg_tournament_source_lookup USING(tournament_key)
            LEFT JOIN calendar ON calendar.key=s.source_event_key
            WHERE s.source='itf' AND t.source='itf' AND s.event_id IS NOT NULL AND instr(lower(t.name),'cancel')=0
                AND NOT coalesce(calendar.cancelled,0) AND t.start_date BETWEEN ? AND ? AND t.end_date>=?
            UNION ALL
            SELECT calendar.key,json_extract(provider.payload_json,'$.id'),calendar.name,calendar.start_date,calendar.end_date,calendar.path
            FROM calendar JOIN wta_snapshots provider ON provider.kind=? AND provider.scope=calendar.key
            WHERE provider.expires_at>? AND NOT calendar.cancelled)
        SELECT events.*,checked.fetched_at AS checked_at FROM events
        LEFT JOIN wta_snapshots checked ON checked.kind=? AND checked.scope=events.key
        ORDER BY checked.fetched_at,events.key`)
        .bind(ITF_LIVE_CALENDAR, end, start, addDays(start, -21), end, start, ITF_EVENT_ID, now, ITF_CHECK).all();
    // Keep known editions on their existing schedule and recheck for newly discovered IDs within ten minutes.
    let retryAt = now + ITF_IDLE_RECHECK;
    for (const { key, path, event_id, name, start_date, end_date, checked_at } of results) {
        if (!ITF_KEY.test(key) || ITF_PATH.exec(path)?.[1] !== key || !/^\d{1,15}$/.test(event_id)) continue;
        const country = key.slice(6, 9).toUpperCase(), timeZone = TIME_ZONES[country];
        const from = timeZone ? localWindow(now, timeZone).day : start;
        const through = timeZone ? addDays(from, 1) : end;
        if (end_date < from || start_date > through) continue;
        const dueAt = Date.parse(checked_at) + ITF_REFRESH_INTERVAL;
        if (dueAt > now) {
            retryAt = Math.min(retryAt, dueAt);
            continue;
        }
        return { target: { key, from, through, event: { key, name, flag: flags[country] || "",
            timeZone: timeZone || "UTC", start: start_date, end: end_date, event_id,
            source: ITF + path.replace(/\/$/, "") + "/order-of-play/" } } };
    }
    return { retryAt };
}

async function readDoubles(db, fetcher, week, now) {
    const saved = await db.prepare("SELECT payload_json FROM wta_snapshots WHERE kind=? AND scope=?")
        .bind(DOUBLES_CACHE, week).first("payload_json");
    if (saved) return JSON.parse(saved);
    const ids = new Set(), rows = [];
    for (let page = 0; page < 25; page++) {
        const url = new URL("https://api.wtatennis.com/tennis/players/ranked");
        url.search = new URLSearchParams({ metric: "DOUBLES", type: "rankDoubles", sort: "asc", at: week,
            page: String(page), pageSize: "100" });
        const part = JSON.parse(await readUpstream(fetcher, url, "application/json", 120000));
        if (!Array.isArray(part) || part.length > 100) throw new Error("Invalid WTA doubles rankings page.");
        for (const { player, ranking, rankedAt } of part) {
            if (rankedAt?.slice(0, 10) !== week || !player?.id || ids.has(player.id) ||
                !Number.isSafeInteger(ranking) || ranking < 1) throw new Error("Invalid WTA doubles ranking.");
            ids.add(player.id);
            rows.push({ id: player.id, name: player.fullName, country: player.countryCode, rank: ranking });
        }
        if (part.length === 100) continue;
        if (rows.length < 500 || rows[0].rank !== 1) throw new Error("Incomplete WTA doubles rankings.");
        await db.prepare("INSERT OR IGNORE INTO wta_snapshots(kind,scope,payload_json,fetched_at,expires_at) VALUES(?,?,?,?,?)")
            .bind(DOUBLES_CACHE, week, JSON.stringify(rows), new Date(now).toISOString(), now + 14 * 86400000).run();
        return rows;
    }
    throw new Error("WTA doubles rankings exceeded the page limit.");
}

function enrichSchedule(env, now, fetcher) {
    const week = madridRankingWeek(now), db = env.ENTRY_LISTS_DB;
    let singles, doubles;
    return async days => {
        singles ||= await readRankingWeek(env, week) || await readRankingWeek(env, addDays(week, -7));
        if (days.some(date => date.courts.some(court => court.matches.some(match => match.event === "WD")))) {
            doubles ||= await readDoubles(db, fetcher, week, now).catch(() => {
                console.warn("Order of Play could not retrieve a complete WTA doubles ranking.");
                return [];
            });
        }
        await schedulePlayers(db, days, singles?.rows || [], doubles || []);
    };
}

function mergeSchedule(event, saved, playable) {
    const { name, flag, source, start, end, timeZone } = event;
    const merged = new Map((saved?.days || []).map(date => [date.date, date]));
    for (const date of playable) merged.set(date.date, date);
    return { name, flag, timeZone, source, start, end, days: [...merged.values()]
        .filter(date => start <= date.date && date.date <= end).sort((a, b) => a.date.localeCompare(b.date)) };
}

export async function refreshItfOrderOfPlay(env, { now = Date.now(), clock = Date.now, fetcher = fetch } = {}) {
    const db = env.ENTRY_LISTS_DB;
    if (!db || !env.ITF_BROWSER || !itfDrawSourceEnabled(env)) return;
    if (await db.prepare("SELECT 1 FROM wta_snapshots WHERE kind='wtarg:admin_lock' AND scope='global'").first()) return;
    const calendarAt = await db.prepare("SELECT fetched_at FROM wta_snapshots WHERE kind=? AND scope='global'")
        .bind(ITF_LIVE_CALENDAR).first("fetched_at");
    const scanScope = calendarAt || "global";
    if (await tournamentScanDeferred(db, ITF_SCAN, scanScope, now)) return;
    const { target, retryAt } = await findItfTarget(db, now);
    if (!target) {
        await deferTournamentScan(db, ITF_SCAN, scanScope, now, retryAt);
        return;
    }
    const started = clock();
    const reservation = await reserveItf(db, started);
    if (!reservation) return;
    const { key, event, from, through } = target;
    const stamp = new Date(started).toISOString();
    await db.prepare(`INSERT INTO wta_snapshots(kind,scope,payload_json,fetched_at,expires_at) VALUES(?,?,'{}',?,?)
        ON CONFLICT(kind,scope) DO UPDATE SET fetched_at=excluded.fetched_at,expires_at=excluded.expires_at`)
        .bind(ITF_CHECK, key, stamp, started + 86400000).run();
    const browser = itfScheduleBrowser(env.ITF_BROWSER), attempts = [];
    try {
        const days = await fromItf(browser, attempts, event, from, through);
        const playable = days.filter(date => date.courts.length);
        if (playable.length) {
            const { snapshot, version } = await readItfOrderOfPlay(db, key);
            await enrichSchedule(env, now, fetcher)(playable);
            await saveItfOrderOfPlay(db, env, key, { snapshot: mergeSchedule(event, snapshot, playable), version }, started);
        }
    } catch (error) {
        console.warn("Order of Play refresh failed for an edition.", key, error.message);
    } finally {
        await browser.close().catch(() => console.warn("Order of Play could not close its ITF browser session."));
        if (attempts.length) {
            await db.batch(attemptStatements(db, attempts))
                .catch(() => console.warn("Order of Play requests could not be saved to the ITF audit."));
        }
        if (attempts.some(({ operation, outcome }) => ["GetOrderOfPlay", "GetOrderOfPlayDays"].includes(operation) &&
            ["http_403", "http_429", "html_blocks"].includes(outcome))) {
            await db.prepare("UPDATE wtarg_source_state SET backoff_until=max(backoff_until,?) " +
                "WHERE source='wtarg:pace' AND scope='itf'").bind(started + 60000).run();
        }
    }
    return reservation.not_before;
}

export async function refreshOrderOfPlay(env, { now = Date.now(), fetcher = fetch } = {}) {
    const db = env.ENTRY_LISTS_DB;
    const { snapshot, version } = await readOrderOfPlay(db);
    const saved = snapshot || {};
    const { day } = localWindow(now, "Europe/Madrid");
    const snapshotNext = Object.fromEntries(Object.entries(saved).filter(([, event]) => event.end >= addDays(day, -14)));
    const targets = wtaDrawSourceEnabled(env)
        ? await readWtaBrackets(db, null, addDays(day, -1), addDays(day, WTA_DRAW_LOOKAHEAD_DAYS + 1)) : [];
    const enrich = enrichSchedule(env, now, fetcher);
    let checked = 0, failed = 0;
    for (const event of targets) {
        if (event.grouped) continue;
        const wta = WTA_KEY.exec(event.key);
        const timeZone = wta?.[1] === "800" ? "Australia/Brisbane"
            : WTA_TIME_ZONES[event.country] || TIME_ZONES[event.country] || "UTC";
        const { day: today, open } = localWindow(now, timeZone);
        // The calendar starts with the main draw. A published qualifying draw can start several days earlier.
        const earliest = event.draws?.QS ? addDays(event.start_date, -WTA_DRAW_LOOKAHEAD_DAYS) : event.start_date;
        if (!wta || !open || today < earliest || today > event.end_date) continue;
        try {
            const next = { key: event.key, name: event.name, flag: flags[event.country] || "", timeZone,
                start: earliest, end: event.end_date,
                source: `https://wtafiles.wtatennis.com/pdf/draws/${wta[2]}/${wta[1]}/OP.pdf` };
            const from = today <= event.start_date ? earliest : today;
            const days = await fromWta(fetcher, next, wta[1], wta[2], from, addDays(today, 1));
            const playable = days.filter(date => date.courts.length);
            if (playable.length) {
                await enrich(playable);
                // Retain published qualifying days when the main draw begins.
                next.start = [event.start_date, saved[event.key]?.start, ...playable.map(date => date.date)]
                    .filter(Boolean).sort()[0];
                snapshotNext[event.key] = mergeSchedule(next, saved[event.key], playable);
            }
            checked++;
        } catch (error) {
            failed++;
            console.warn("Order of Play refresh failed for an edition.", event.key, error.message);
        }
    }
    const { changed } = Object.keys(snapshotNext).length
        ? await saveOrderOfPlay(db, env, { snapshot: snapshotNext, version }, now)
        : { changed: false };
    return { checked, failed, changed };
}
