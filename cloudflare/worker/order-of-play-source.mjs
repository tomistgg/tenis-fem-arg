import { addDays } from "./entry-utils.mjs";
import { ITF_LIVE_CALENDAR, ITF_REQUEST_GAP, reserveItf } from "./itf-draw-source.mjs";
import { attemptStatements } from "./itf-request-audit.mjs";
import { itfScheduleBrowser } from "./order-of-play-browser.mjs";
import { readOrderOfPlay, saveOrderOfPlay } from "./order-of-play-store.mjs";
import { readWtaBrackets, wtaDrawSourceEnabled } from "./wta-draw-source.mjs";
import { madridRankingWeek, readRankingWeek } from "./wta-ranking-weeks.mjs";
import { readItfIndex } from "./wtarg-live-draws.mjs";
import { projectItfDay, projectWtaApiDays, projectWtaDays, schedulePlayers } from "./order-of-play-provider.mjs";
import flags from "./order-of-play-flags.json" with { type: "json" };

export const ORDER_OF_PLAY_CRON = "19 */2 * * *";
const ITF = "https://www.world.tennis";
const ITF_KEY = /^w-itf-[a-z]{3}-\d{4}-\d{1,6}$/;
const ITF_PATH = /^\/en\/tournament\/[\w-]+\/[a-z]{3}\/\d{4}\/(w-itf-[\w-]+)\/?$/;
const WTA_KEY = /^https:\/\/www\.wtatennis\.com\/tournaments\/(\d{1,10})\/[\w-]+\/(\d{4})\/player-list$/;
const TIME_ZONES = { BRA: "America/Sao_Paulo", FRA: "Europe/Paris", PER: "America/Lima", SGP: "Asia/Singapore" };
const DOUBLES_CACHE = "wtarg:order_of_play_doubles_ranks";
const sleep = delay => new Promise(resolve => setTimeout(resolve, delay));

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

async function fromItf(db, browser, attempts, clock, tournament, today) {
    for (let attempt = 0; attempt < 4; attempt++) {
        const now = clock();
        if (await reserveItf(db, now)) {
            const tomorrow = addDays(today, 1);
            const result = await browser.read({ key: tournament.key, url: tournament.source, today, tomorrow });
            for (const request of result?.attempts || []) {
                const { path, parameters, status, contentType } = request;
                const outcome = status === 403 || status === 429 ? `http_${status}` : status >= 400 ? "other_http_errors"
                    : status >= 300 ? "redirects" : contentType.includes("html") ? "html_blocks" : "http_success";
                attempts.push({ timestamp: new Date(now).toISOString(), source: "worker", transport: "browser",
                    purpose: "order_of_play", method: "GET", host: "www.world.tennis", path, parameters,
                    operation: path.split("/").at(-1), http_status: status, outcome });
            }
            if (!Array.isArray(result?.days)) throw new Error("Official ITF page did not return valid schedule data.");
            return result.days.filter(({ date }) => date >= today && date <= tomorrow && date <= tournament.end)
                .map(({ date, id, courts }) => projectItfDay(date, tournament.event_id, id, courts));
        }
        if (attempt < 3) await sleep(ITF_REQUEST_GAP);
    }
    throw new Error("ITF schedule pacing did not grant a browser session.");
}

async function fromWta(fetcher, tournament, id, year, today) {
    const tomorrow = addDays(today, 1);
    try {
        const url = `https://api.wtatennis.com/tennis/tournaments/${id}/${year}/oop`;
        const json = await readUpstream(fetcher, url, "application/json", 3000000);
        return projectWtaApiDays(JSON.parse(json), tournament, id, year, today, tomorrow);
    } catch (apiError) {
        try {
            const url = tournament.key.replace(/player-list$/, "order-of-play");
            const html = await readUpstream(fetcher, url, "text/html", 3000000);
            return projectWtaDays(html, tournament, id, today, tomorrow);
        } catch (pageError) {
            throw new Error(`WTA schedule API: ${apiError.message} WTA schedule page: ${pageError.message}`);
        }
    }
}

async function findTargets(env, now) {
    const db = env.ENTRY_LISTS_DB, { day } = localWindow(now, "Europe/Madrid");
    const start = addDays(day, -1), end = addDays(day, 1);
    const [itf, wta] = await Promise.all([
        readItfIndex(db, env, start, end, now, true),
        wtaDrawSourceEnabled(env) ? readWtaBrackets(db, null, start, end) : [],
    ]);
    const itfTargets = new Map((itf?.rosters || []).filter(event => event.players?.length &&
        ITF_KEY.test(event.key) && /^\d{1,15}$/.test(event.event_id)).map(event => [event.key, event]));
    if (itfTargets.size) {
        const { results } = await db.prepare(`WITH keys AS (SELECT value AS key FROM json_each(?))
            SELECT s.source_event_key AS key, json_extract(t.payload_json,'$.catalog_records[0].tournamentLink') AS path
            FROM keys JOIN wtarg_tournament_sources s ON s.source='itf' AND s.source_event_key=keys.key
            JOIN wtarg_tournaments t USING(tournament_key)
            UNION ALL
            SELECT keys.key, json_extract(item.value,'$.tournamentLink')
            FROM wta_snapshots c, json_each(c.payload_json,'$.items') item
            JOIN keys ON json_extract(item.value,'$.key')='itf:' || keys.key
            WHERE c.kind=? AND c.scope='global'`).bind(JSON.stringify([...itfTargets.keys()]), ITF_LIVE_CALENDAR).all();
        for (const { key, path } of results) {
            if (ITF_PATH.exec(path)?.[1] === key) itfTargets.get(key).path = path;
        }
    }
    return new Map([...wta.filter(event => WTA_KEY.test(event.key)).map(event => [event.key, event]), ...itfTargets]);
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

export async function refreshOrderOfPlay(env, { now = Date.now(), fetcher = fetch, clock = Date.now } = {}) {
    const db = env.ENTRY_LISTS_DB;
    const { snapshot, version } = await readOrderOfPlay(db);
    const saved = snapshot || {};
    const { day } = localWindow(now, "Europe/Madrid");
    const snapshotNext = Object.fromEntries(Object.entries(saved).filter(([, event]) => event.end >= addDays(day, -14)));
    const attempts = [], browser = itfScheduleBrowser(env.ITF_BROWSER);
    const targets = await findTargets(env, now);
    const week = madridRankingWeek(now);
    let singles, doubles, checked = 0, failed = 0;
    try {
        for (const [key, event] of targets) {
            const timeZone = TIME_ZONES[event.country] || "UTC";
            const { day: today, open } = localWindow(now, timeZone);
            if (!open || today < event.start_date || today > event.end_date) continue;
            try {
                const wta = WTA_KEY.exec(key);
                const next = { key, name: event.name, flag: flags[event.country] || "", timeZone,
                    start: event.start_date, end: event.end_date, event_id: event.event_id };
                let days;
                if (wta) {
                    next.source = `https://wtafiles.wtatennis.com/pdf/draws/${wta[2]}/${wta[1]}/OP.pdf`;
                    days = await fromWta(fetcher, next, wta[1], wta[2], today);
                } else {
                    const path = event.path || saved[key]?.source?.slice(ITF.length).replace(/order-of-play\/$/, "");
                    if (ITF_PATH.exec(path)?.[1] !== key) throw new Error("Official ITF schedule link unavailable.");
                    next.source = ITF + path.replace(/\/$/, "") + "/order-of-play/";
                    days = await fromItf(db, browser, attempts, clock, next, today);
                }
                const playable = days.filter(date => date.courts.length);
                if (playable.length) {
                    singles ||= await readRankingWeek(env, week) || await readRankingWeek(env, addDays(week, -7));
                    if (playable.some(date => date.courts.some(court => court.matches.some(match => match.event === "WD")))) {
                        doubles ||= await readDoubles(db, fetcher, week, now).catch(() => {
                            console.warn("Order of Play could not retrieve a complete WTA doubles ranking.");
                            return [];
                        });
                    }
                    await schedulePlayers(db, playable, singles?.rows || [], doubles || []);
                    const merged = new Map((saved[key]?.days || []).map(date => [date.date, date]));
                    for (const date of playable) merged.set(date.date, date);
                    const { name, flag, source, start, end } = next;
                    snapshotNext[key] = { name, flag, timeZone, source, start, end,
                        days: [...merged.values()].filter(date => start <= date.date && date.date <= end)
                            .sort((a, b) => a.date.localeCompare(b.date)) };
                }
                checked++;
            } catch (error) {
                failed++;
                console.warn("Order of Play refresh failed for an edition.", key, error.message);
            }
        }
    } finally {
        await browser.close().catch(() => console.warn("Order of Play could not close its ITF browser session."));
    }
    if (attempts.length) {
        await db.batch(attemptStatements(db, attempts))
            .catch(() => console.warn("Order of Play requests could not be saved to the ITF audit."));
    }
    const { changed } = Object.keys(snapshotNext).length
        ? await saveOrderOfPlay(db, env, { snapshot: snapshotNext, version }, now)
        : { changed: false };
    return { checked, failed, changed };
}
