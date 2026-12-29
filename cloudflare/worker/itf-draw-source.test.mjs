import assert from "node:assert/strict";
import { readFile } from "node:fs/promises";
import test from "node:test";
import { Miniflare } from "miniflare";
import { ITF_DRAW_INDEX, readItfDrawSource, scheduledItfDrawSource } from "./itf-draw-source.mjs";
import { pruneSharedData } from "./shared-store.mjs";
import { getWtargCollectorRoute } from "./wtarg-collector.mjs";
import { recentSourceAlerts, sendPendingUpdateEmail } from "./update-email.mjs";
import worker from "./worker-source.mjs";

const now = Date.parse("2026-11-12T12:15:00Z");
const payload = { koGroups: [{ rounds: [{ matches: [{ teams: [{ players: [{ nationality: "ARG" }] }, {}] }] }] }] };
const timestamp = time => new Date(time).toISOString();
const mailBindings = { WTARG_GMAIL_SENDER: "sender@example.test", WTARG_ALERT_RECIPIENT: "alerts@example.test",
    WTARG_GMAIL_CLIENT_ID: "client", WTARG_GMAIL_CLIENT_SECRET: "secret", WTARG_GMAIL_REFRESH_TOKEN: "refresh" };
function runAt(env, time, fetcher) {
    let current = time;
    return scheduledItfDrawSource(env, { now: time, clock: () => current, fetcher,
        wait: async delay => { current += delay; } });
}

async function readAttempts(db) {
    const [{ results }, checkpoint] = await Promise.all([
        db.prepare("SELECT scope,payload_json FROM wta_snapshots WHERE kind='wtarg:itf_drawsheet_attempts' ORDER BY scope").all(),
        db.prepare("SELECT json_extract(job_json,'$.attempts') AS attempts FROM wta_refresh_state " +
            "WHERE kind='itf_drawsheet_source'").first("attempts"),
    ]);
    const madrid = new Intl.DateTimeFormat("en-CA", { timeZone: "Europe/Madrid",
        year: "numeric", month: "2-digit", day: "2-digit" });
    const archived = results.flatMap(row => JSON.parse(row.payload_json).map(entry => ({ day: row.scope.slice(0, 10), ...entry })));
    return [...archived, ...(JSON.parse(checkpoint) || []).map(entry => ({ day: madrid.format(new Date(entry.timestamp)), ...entry }))];
}

async function setup(t) {
    const mf = new Miniflare({ script: "export default {fetch() {return new Response('local')}}", modules: true,
        compatibilityDate: "2026-07-30", d1Databases: { TEST_DB: "itf-draw-source" } });
    t.after(() => mf.dispose());
    const db = await mf.getD1Database("TEST_DB");
    for (const name of ["shared-schema.sql", "../schema.sql"]) {
        const sql = await readFile(new URL(name, import.meta.url), "utf8");
        for (const statement of sql.replace(/^--.*$/gm, "").split(";").filter(part => part.trim())) {
            await db.prepare(statement).run();
        }
    }
    async function add(id, start, end, country = "arg") {
        await db.prepare(`INSERT INTO wtarg_tournaments(tournament_key,source,name,start_date,end_date,updated_at)
            VALUES(?,'itf','W15 Example',?,?,?)`).bind(id, start, end, new Date(now).toISOString()).run();
        await db.prepare(`INSERT INTO wtarg_tournament_sources(source,source_event_key,tournament_key,event_id)
            VALUES('itf',?,?,?)`).bind(`w-itf-${country}-2026-${id}`, id, id).run();
    }
    await add("100", "2026-11-09", "2026-11-15");
    await add("200", "2026-11-16", "2026-11-22", "fra");
    return { ENTRY_LISTS_DB: db, WTARG_ITF_DRAW_SOURCE_ENABLED: "true", add };
}

test("the Worker fetches eligible singles once per slot and saves the shared response", async t => {
    const env = await setup(t), urls = [];
    const fetcher = async url => { urls.push(url); return Response.json(payload); };
    await runAt(env, now - 60000, fetcher);
    await runAt(env, now, fetcher);
    await runAt(env, now + 1000, fetcher);
    await pruneSharedData(env.ENTRY_LISTS_DB, now + 60000);
    await runAt(env, now + 60000, fetcher);
    await runAt(env, now + 120000, fetcher);
    assert.deepEqual(urls.map(url => [url.hostname, url.searchParams.get("tournamentId"),
        url.searchParams.get("eventClassificationCode"), url.searchParams.get("matchTypeCode")]),
    [["www.world.tennis", "100", "Q", "S"], ["www.world.tennis", "100", "M", "S"]]);
    const result = await readItfDrawSource(env.ENTRY_LISTS_DB, env, "100_Q_0", now + 120000);
    assert.deepEqual(result, { enabled: true, retry: false, fetched_at: new Date(now).toISOString(), data: payload });
    const route = getWtargCollectorRoute("/wtarg/internal/v1/itf-drawsheet/100_Q_0");
    assert.equal(route.public, false);
    assert.equal(route.method, "GET");
    assert.equal(getWtargCollectorRoute("/wtarg/internal/v1/itf-drawsheet/100_D_0"), null);
    const daily = await env.ENTRY_LISTS_DB.prepare("SELECT payload_json FROM wta_snapshots " +
        "WHERE kind='wtarg:itf_drawsheet_daily' AND scope='2026-11-12'").first();
    assert.deepEqual(JSON.parse(daily.payload_json), { slots_started: 1, draws_queued: 2 });
    assert.deepEqual(await readAttempts(env.ENTRY_LISTS_DB), ["Q", "M"].map((draw, index) => ({
        day: "2026-11-12", timestamp: timestamp(now + index * 13000), event_id: "100", draw, week: 0,
        source: "worker", transport: "http", method: "GET", host: "www.world.tennis",
        operation: "GetDrawsheet", path: "/tennis/api/TournamentApi/GetDrawsheet",
        parameters: { eventClassificationCode: draw, matchTypeCode: "S", tourType: "N", tournamentId: "100", weekNumber: "0" },
        outcome: "valid_draws", http_status: 200, counts: { requests: 1, valid_draws: 1, draws_saved: 1, draws_checked: 1 },
    })));
});

test("the draw queue includes tournaments regardless of acceptance-list nationality or format", async t => {
    const env = await setup(t), db = env.ENTRY_LISTS_DB, fetched = [];
    for (const [id, summary, country] of [
        ["100", { entryCount: 150, hasArgOrUnknown: 0 }],
        ["101", null, "FRA"],
        ["102", { entryCount: 0, hasArgOrUnknown: 0 }],
        ["103", { entryCount: 150, hasArgOrUnknown: 1 }],
        ["104", null, ""],
    ]) {
        if (id !== "100") await env.add(id, "2026-11-09", "2026-11-15");
        await db.prepare("INSERT INTO wtarg_entry_lists(list_key,version,tournament_key,source,is_complete,payload_json) " +
            "VALUES (?,1,?,'itf',1,?)").bind(id, id, summary ? JSON.stringify({ entrySummary: summary }) : "{}").run();
        if (!summary) {
            await db.prepare("INSERT INTO wtarg_entries(list_key,list_version,row_key,list_type,name,country) " +
                "VALUES (?,1,'row:0','MAIN','Player',?)").bind(id, country).run();
        }
    }
    for (let minute = 0; minute <= 8; minute++) {
        await runAt(env, now + minute * 60000, async url => {
            fetched.push(url.searchParams.get("tournamentId"));
            return Response.json(payload);
        });
    }
    assert.deepEqual(fetched, ["100", "100", "101", "101", "102", "102", "103", "103", "104", "104"]);
});

test("ITF checks finished draw scores outside the Argentine archive and ignores repeated or unfinished scores", async t => {
    const env = await setup(t);
    Object.assign(env, mailBindings);
    const match = (status, resultStatusCode, a, b) => ({
        playStatusCode: status, resultStatusCode, teams: [
            { isWinner: true, players: [{ givenName: "Ana", familyName: "Dos", nationality: "ITA" }], scores: [{ score: a }] },
            { isWinner: false, players: [{ givenName: "Bea", familyName: "Uno", nationality: "FRA" }], scores: [{ score: b }] },
        ],
    });
    const matches = [match("PC", "", 4, 2), match("PC", "RET", 4, 1), match("PC", "WO", 0, 0),
        match("PC", "DEF", 3, 0), match("IP", "", 4, 2), match("PC", "", 7, 6)];
    const fetcher = async url => Response.json({
        koGroups: [{ rounds: [{ matches: url.searchParams.get("eventClassificationCode") === "Q" ? matches : [matches[5]] }] }],
    });
    await runAt(env, now, fetcher);
    await runAt(env, now + 60000, fetcher);
    matches[4].teams[0].scores[0].score = 5;
    await runAt(env, now + 3600000, fetcher);
    const alerts = (await recentSourceAlerts(env.ENTRY_LISTS_DB)).events.filter(row => row.action === "invalid-draw-score");
    assert.deepEqual(alerts.map(row => [row.type, row.winner_name, row.score]), [["QS", "A. Dos", "42"]]);
});

test("public draws include tournaments with no ARG singles players and rankings retain recent results", async t => {
    const env = await setup(t);
    Object.assign(env, mailBindings);
    let time = Date.parse("2026-11-16T12:15:00Z");
    t.mock.method(Date, "now", () => time);
    const db = env.ENTRY_LISTS_DB;
    await db.prepare("INSERT INTO wtarg_players(player_key,display_name,name_key,updated_at) VALUES('ana','Ana Dos','ana dos',?)")
        .bind(timestamp(time)).run();
    await db.prepare("INSERT INTO wtarg_player_ids(source,source_id,player_key,is_primary) " +
        "VALUES ('itf','800','ana',1),('wta','20','ana',1)").run();
    await db.prepare("INSERT INTO wta_snapshots VALUES ('wtarg:wta_ranking_week','2026-11-16',?,?,NULL)")
        .bind(JSON.stringify({ date: "2026-11-16", rows: [{ id: "20", rank: 235 }] }), timestamp(time)).run();
    const played = { matchId: 900, MatchTypeCode: "S", playStatusCode: "PC", teams: [
        { isWinner: false, players: [{ playerId: 800, nationality: "ARG", givenName: "Ana", familyName: "Dos" }],
            scores: [{ score: 6, losingScore: 4 }] },
        { isWinner: true, players: [{ playerId: 800001, nationality: "ITA", givenName: "Bea", familyName: "Uno" }],
            scores: [{ score: 7 }] },
    ] };
    const fetcher = async url => {
        const match = structuredClone(played);
        if (url.searchParams.get("eventClassificationCode") === "M") match.matchId++;
        if (url.searchParams.get("tournamentId") === "200") match.teams[0].players[0].nationality = "ITA";
        return Response.json({ koGroups: [{ rounds: [{ roundDesc: "Final", matches: [match] }] }] });
    };
    const menu = async () => (await (await worker.fetch(new Request("https://relay.example/wtarg/v1/itf-draws"), env)).json())
        .snapshot.tournaments;
    assert.deepEqual(await menu(), []);
    await runAt(env, time, fetcher);
    time += 60000;
    await runAt(env, time, fetcher);
    assert.deepEqual(await menu(), [{ key: "w-itf-arg-2026-100", name: "W15 Example", country: "ARG",
        start_date: "2026-11-09", end_date: "2026-11-15", types: ["MDS", "QS"] }]);
    const indexRows = () => db.prepare("SELECT scope, fetched_at FROM wta_snapshots WHERE kind = ? AND scope LIKE '100_%' ORDER BY scope")
        .bind(ITF_DRAW_INDEX).all();
    const original = (await indexRows()).results;
    for (const step of [1, 1, 27, 1]) {
        time += step * 60000;
        await runAt(env, time, fetcher);
    }
    assert.deepEqual((await indexRows()).results, original);
    const alerts = (await recentSourceAlerts(db)).events;
    assert.deepEqual(alerts.map(row => row.action), ["draw", "match", "draw", "match"]);
    assert.deepEqual(alerts.filter(row => row.action === "match").map(row => row.key),
        ["itf|100:2026:900", "itf|100:2026:901"]);
    const schedule = await worker.fetch(new Request("https://relay.example/wtarg/v1/itf-schedule",
        { headers: { Origin: "https://wtarg.com" } }), env);
    assert.equal(schedule.headers.get("Access-Control-Allow-Origin"), "https://wtarg.com");
    const { rosters } = (await schedule.json()).snapshot;
    assert.ok(rosters.some(draw => draw.key === "w-itf-arg-2026-100" && draw.type === "MDS" &&
        draw.complete && draw.finished && draw.players[0]?.id === "800"));
    assert.ok(rosters.some(draw => draw.key === "w-itf-fra-2026-200" && draw.complete && !draw.players.length));
    assert.ok((await menu()).some(event => event.key === "w-itf-fra-2026-200" && event.types.includes("MDS")));

    const tournament = { tournamentGroup: { id: 21, name: "Example" }, year: 2026, level: "WTA 125",
        startDate: "2026-11-09", endDate: "2026-11-15" };
    const wtaMatch = { MatchID: "LS001", MatchState: "F", DrawLevelType: "M", DrawMatchType: "S", RoundID: "F",
        LastUpdated: "2026-11-15T18:00:00Z", Winner: "2", PlayerIDA: "20", PlayerIDB: "21",
        PlayerNameFirstA: "Ana", PlayerNameLastA: "Dos", PlayerNameFirstB: "Bea", PlayerNameLastB: "Uno",
        ScoreSet1A: 7, ScoreSet1B: 6, ScoreTbSet1: 4 };
    await db.prepare("INSERT INTO wta_snapshots VALUES('wta_singles_archive','21:2026',?,?,NULL)")
        .bind(JSON.stringify({ tournament, matches: [wtaMatch] }), "2026-11-15T18:00:00Z").run();

    const call = (path, method = "GET") => worker.fetch(new Request(`https://relay.example/wtarg/v1/draw-results/${path}`,
        { method, headers: { Origin: "https://wtarg.com" } }), env);
    const itf = await call("itf/w-itf-arg-2026-100/MDS");
    assert.equal(itf.headers.get("Access-Control-Allow-Origin"), "https://wtarg.com");
    const bracket = (await itf.json()).snapshot;
    assert.deepEqual(bracket?.matches, [{ round: 1, slot: 0, winner: "800001", loser: "800", score: "76(4)" }]);
    assert.deepEqual(bracket.draw.players.map(player => [player.pos, player.name]), [[1, "DOS, Ana"], [2, "UNO, Bea"]]);
    const frenchDraw = (await (await call("itf/w-itf-fra-2026-200/MDS")).json()).snapshot;
    assert.deepEqual(frenchDraw.draw.players.map(player => player.country), ["ITA", "ITA"]);
    assert.deepEqual(frenchDraw.matches, bracket.matches);
    const wta = await call("wta/21/2026");
    assert.deepEqual((await wta.json()).snapshot?.matches, [{ node: 1, winner: "Dos, Ana", loser: "Uno, Bea", score: "76(4)" }]);
    assert.equal((await call("itf/w-itf-arg-2026-100/MDS", "POST")).status, 405);
    assert.equal((await call("itf/w-itf-arg-2026-100/MDD")).status, 404);
    time += 86400000;
    assert.deepEqual((await menu()).map(event => event.key), ["w-itf-fra-2026-200"]);
    const coverageResponse = await worker.fetch(new Request("https://relay.example/wtarg/v1/itf-schedule?coverage=1"), env);
    const coverage = await coverageResponse.json();
    assert.equal(coverage.coverage_since, "2026-11-03");
    assert.ok(coverage.snapshot.rosters.some(draw => draw.key === "w-itf-arg-2026-100" && draw.finished === true));
    const currentSchedule = await worker.fetch(new Request("https://relay.example/wtarg/v1/itf-schedule"), env);
    assert.ok((await currentSchedule.json()).snapshot.rosters.every(draw => draw.key !== "w-itf-arg-2026-100"));
    assert.equal((await (await call("itf/w-itf-arg-2026-100/MDS")).json()).snapshot, null);
    assert.deepEqual((await (await call("itf/w-itf-arg-2026-100/MDS?rankings=1")).json()).snapshot, bracket);
    const rankingMenu = await worker.fetch(new Request("https://relay.example/wtarg/v1/itf-draws?rankings=1"), env);
    assert.deepEqual((await rankingMenu.json()).snapshot.tournaments.map(event => event.key),
        ["w-itf-arg-2026-100", "w-itf-fra-2026-200"]);
    assert.equal((await (await call("wta/21/2026")).json()).snapshot, null);
    await pruneSharedData(db, time + 15 * 86400000);
    const historyUrl = "https://relay.example/wtarg/v1/match-history";
    const history = await (await worker.fetch(new Request(historyUrl), env)).json();
    assert.deepEqual(history.rows.map(row => [row._matchId, row.ROUND, row.DATE, row.SCORE]), [
        ["901", "Final", "2026-11-16", "7-6(4)"], ["900", "QR1", "2026-11-16", "7-6(4)"],
    ]);
    assert.ok(history.rows.every(row => row._eventEndDate === "2026-11-15" && row._mainDrawSize === undefined &&
        row.TOURNAMENT_COUNTRY === "ARG" && row._loserRank === 235 && row._winnerRank === ""));
    assert.equal(history.next, null);
    assert.equal((await worker.fetch(new Request(historyUrl + "?since=2026-11-31"), env)).status, 400);
    assert.equal((await worker.fetch(new Request(historyUrl, { method: "POST" }), env)).status, 405);
});

test("the ITF schedule counts verified entrants across groups and identifies the draw week", async t => {
    const env = await setup(t);
    const db = env.ENTRY_LISTS_DB;
    await db.prepare("UPDATE wtarg_tournaments SET payload_json=? WHERE tournament_key='100'")
        .bind(JSON.stringify({ catalog_records: [{ category: "ITF Womens Multi-Week Circuit" }] })).run();
    t.mock.method(Date, "now", () => now);
    const team = id => ({ players: [{ playerId: id, nationality: "ITA", givenName: "Player", familyName: String(id) }] });
    const group = (...matches) => ({ rounds: [{ matches }] });
    const fetcher = async url => {
        const qualifying = url.searchParams.get("eventClassificationCode") === "Q";
        const firstWeek = url.searchParams.get("weekNumber") === "1";
        return Response.json({ koGroups: [
            group({ teams: [team(801), {}], resultStatusCode: qualifying ? "BYE" : "" },
                { teams: [team(802), team(803)] }),
            group({ teams: [team(firstWeek ? 804 : 801), team(805)] }),
        ] });
    };
    for (const minute of [0, 1, 2, 3]) await runAt(env, now + minute * 60000, fetcher);
    const response = await worker.fetch(new Request("https://relay.example/wtarg/v1/itf-schedule"), env);
    const { rosters } = (await response.json()).snapshot;
    const sizes = rosters.map(({ type, week_number, draw_size, entrant_count }) =>
        [type, week_number, draw_size, entrant_count]);
    assert.deepEqual(sizes, [
        ["MDS", 1, 4, undefined], ["MDS", 2, 4, undefined],
        ["QS", 1, 4, 5], ["QS", 2, 4, undefined],
    ]);
});

test("a filled ITF roster keeps polling until the late final is recorded", async t => {
    const env = await setup(t);
    env.WTARG_ITF_CALENDAR_ENABLED = "true";
    const db = env.ENTRY_LISTS_DB;
    const start = Date.parse("2026-11-16T12:15:00Z");
    const mainCalls = [];
    const player = (id, nationality) => ({ playerId: id, nationality, givenName: "Player", familyName: String(id) });
    const match = (id, first, second, played = true) => ({ matchId: id, MatchTypeCode: "S",
        playStatusCode: played ? "PC" : "",
        teams: [{ players: [first], isWinner: played, scores: played ? [{ score: 6 }] : [] },
            { players: [second], isWinner: false, scores: played ? [{ score: 1 }] : [] }] });
    const arg = player(800, "ARG"), other = player(801, "ITA"), third = player(802, "FRA"), fourth = player(803, "USA");
    const fetcher = async url => {
        if (url.searchParams.get("tournamentId") !== "100") return Response.json({ koGroups: [] });
        if (url.searchParams.get("eventClassificationCode") === "Q") {
            return Response.json({ koGroups: [{ rounds: [{ roundDesc: "Final", matches: [match(1, arg, other)] }] }] });
        }
        mainCalls.push(url.toString());
        return Response.json({ koGroups: [{ rounds: [
            { roundDesc: "Semi-final", matches: [match(2, arg, other), match(3, third, fourth)] },
            { roundDesc: "Final", matches: [match(4, arg, third, mainCalls.length > 1)] },
        ] }] });
    };
    for (const minute of [0, 1, 2, 3, 30, 31, 32, 60, 61]) await runAt(env, start + minute * 60000, fetcher);
    const saved = await db.prepare("SELECT payload_json FROM wta_snapshots WHERE kind=? AND scope='100_M_0'")
        .bind(ITF_DRAW_INDEX).first("payload_json");
    assert.equal(JSON.parse(saved).finished, true);
    assert.equal(mainCalls.length, 2);
    const archive = await db.prepare("SELECT payload_json FROM wta_snapshots WHERE kind='wtarg:live_history' AND scope='2026-11-09:itf:100:M0'")
        .first("payload_json");
    assert.deepEqual(JSON.parse(archive).map(row => row._matchId), ["2", "4"]);
});

test("a blocked response waits before its one retry and keeps the last good drawsheet", async t => {
    const env = await setup(t);
    Object.assign(env, mailBindings);
    const fetcher = async () => Response.json(payload);
    await runAt(env, now, fetcher);
    await runAt(env, now + 60000, fetcher);
    const confirmedAt = now + 60 * 60000;
    await runAt(env, confirmedAt, fetcher);
    const slot = confirmedAt + 60 * 60000;
    let attempts = 0;
    const blocked = async () => { attempts++; return new Response("<html>blocked</html>"); };
    await runAt(env, slot, blocked);
    await runAt(env, slot + 13000, blocked);
    assert.equal(attempts, 1);
    assert.deepEqual((await recentSourceAlerts(env.ENTRY_LISTS_DB)).events, []);
    assert.equal((await readItfDrawSource(env.ENTRY_LISTS_DB, env, "100_Q_0", slot + 13000)).retry, false);
    await runAt(env, slot + 60000, blocked);
    assert.equal(attempts, 2);
    const kept = await readItfDrawSource(env.ENTRY_LISTS_DB, env, "100_Q_0", slot + 60000);
    assert.equal(kept.retry, true);
    assert.deepEqual(kept.data, payload);
    assert.equal(kept.fetched_at, new Date(now).toISOString());
    const [alert] = (await recentSourceAlerts(env.ENTRY_LISTS_DB)).events;
    assert.equal(alert.action, "itf-draw-failure");
    assert.equal(alert.key, "w-itf-arg-2026-100");
    assert.equal(alert.type, "QS");
    assert.equal(alert.observed_at, timestamp(slot + 60000));
    assert.equal(alert.first_attempt.timestamp, timestamp(slot));
    assert.equal(alert.status, 200);
    assert.equal(alert.reason, "unexpected_html");
    assert.equal(alert.last_success_at, timestamp(confirmedAt));
    assert.match(alert.text, /Qualifying draw failed after one retry.*Both attempts returned HTTP 200.*HTML/);
    assert.match(alert.text, /cause is unknown.*Last successful check.*14:15 Madrid time/);
    const blocks = (await readAttempts(env.ENTRY_LISTS_DB)).filter(entry => entry.outcome === "html_blocks");
    assert.deepEqual(blocks.map(entry => [entry.timestamp, entry.http_status, entry.counts.retries ?? 0,
        entry.counts.blocked_after_retry ?? 0]),
    [[timestamp(slot), 200, 0, 0], [timestamp(slot + 60000), 200, 1, 1]]);
    for (const minute of [2, 3]) await runAt(env, slot + minute * 60000, blocked);
    const sent = [];
    const deliver = minute => sendPendingUpdateEmail(env, { now: slot + minute * 60000,
        fetcher: async (url, options) => {
            if (url.endsWith("/token")) return Response.json({ access_token: "mock" });
            const message = Buffer.from(JSON.parse(options.body).raw, "base64url").toString();
            sent.push(Buffer.from(message.split("\r\n\r\n")[1], "base64").toString());
            return Response.json({ id: "accepted" });
        } });
    await deliver(4);
    assert.equal(sent.length, 1);
    assert.match(sent[0], /Qualifying draw failed.*\n.*Main draw failed/);
    for (const minute of [30, 31, 32, 33]) await runAt(env, slot + minute * 60000, blocked);
    await deliver(35);
    assert.equal(sent.length, 1);
    const { events } = await recentSourceAlerts(env.ENTRY_LISTS_DB);
    assert.deepEqual(events.map(event => event.type), ["QS", "MDS"]);
    assert.equal(events[0].last_failure_at, timestamp(slot + 31 * 60000));
});

test("a main draw failure reports both responses and the existing qualifying draw", async t => {
    const env = await setup(t);
    Object.assign(env, mailBindings);
    await runAt(env, now, async url => url.searchParams.get("eventClassificationCode") === "Q"
        ? Response.json(payload)
        : new Response("<html>challenge</html>", { headers: { "Content-Type": "text/html", "cf-mitigated": "challenge" } }));
    await runAt(env, now + 120000, async () => new Response(null, { status: 429, headers: { "Retry-After": "120" } }));
    const [alert] = (await recentSourceAlerts(env.ENTRY_LISTS_DB)).events;
    assert.equal(alert.type, "MDS");
    assert.equal(alert.first_attempt.reason, "browser_challenge");
    assert.equal(alert.reason, "rate_limited");
    assert.equal(alert.qualifying_at, timestamp(now));
    assert.equal(alert.last_success_at, undefined);
    assert.match(alert.text, /HTTP 200.*browser challenge.*HTTP 429.*rate limit.*Retry-After 120/);
    assert.match(alert.text, /Qualifying data was saved. No main draw was saved yet/);
});

test("only explicit publication messages identify an unpublished draw in HTML", async t => {
    const env = await setup(t);
    Object.assign(env, mailBindings);
    const fetcher = async () => new Response("<html>The draw has not yet been published.</html>",
        { headers: { "Content-Type": "text/html" } });
    await runAt(env, now, fetcher);
    await runAt(env, now + 60000, fetcher);
    const [alert] = (await recentSourceAlerts(env.ENTRY_LISTS_DB)).events;
    assert.equal(alert.reason, "draw_not_published");
    assert.match(alert.text, /HTML stating that the draw was still awaiting publication/);
    assert.doesNotMatch(alert.text, /cause is unknown/);
});

test("draw alerts exclude early probes and unpublished lists, and distinguish terminal errors", async t => {
    const env = await setup(t), db = env.ENTRY_LISTS_DB;
    Object.assign(env, mailBindings);
    await env.add("300", "2026-11-14", "2026-11-20");
    await runAt(env, now, async () => Response.json({ koGroups: [] }));
    await runAt(env, now + 120000, async () => new Response(null, { status: 503 }));
    assert.deepEqual((await recentSourceAlerts(db)).events, []);
    assert.equal((await readItfDrawSource(db, env, "300_Q_0", now + 150000)).retry, true);

    await runAt(env, now + 30 * 60000, async url => url.searchParams.get("eventClassificationCode") === "Q"
        ? Response.json({ koGroups: [] }) : new Response(null, { status: 503 }));
    const [alert] = (await recentSourceAlerts(db)).events;
    assert.equal(alert.blocked, false);
    assert.match(alert.text, /Main draw failed.*HTTP 503/);
});

test("redirects and network errors allow native fallback without following redirects", async t => {
    const env = await setup(t);
    Object.assign(env, mailBindings, { WTARG_STORAGE_LIMIT_BYTES: "1000000" });
    await runAt(env, now, async (url, options) => {
        assert.equal(options.redirect, "manual");
        if (url.searchParams.get("eventClassificationCode") === "M") throw new TypeError("Network connection failed");
        return Response.redirect("https://example.net/drawsheet");
    });
    const nextMinute = now + 60000;
    for (const code of ["M", "Q"]) {
        const result = await readItfDrawSource(env.ENTRY_LISTS_DB, env, `100_${code}_0`, nextMinute);
        assert.equal(result.retry, true);
    }
    assert.deepEqual((await readAttempts(env.ENTRY_LISTS_DB)).map(entry =>
        [entry.outcome, entry.http_status, entry.counts.fallback_eligible]),
    [["redirects", 302, 1], ["network_errors", null, 1]]);
    assert.deepEqual((await recentSourceAlerts(env.ENTRY_LISTS_DB)).events, []);
});

test("unchanged draws keep their payload timestamp, and a later identical success clears fallback", async t => {
    const env = await setup(t), db = env.ENTRY_LISTS_DB;
    const read = (key, time) => readItfDrawSource(db, env, `100_${key}_0`, time);
    await runAt(env, now, async () => Response.json(payload));
    const next = now + 60 * 60000;
    await runAt(env, next, async url => url.searchParams.get("eventClassificationCode") === "Q"
        ? Response.redirect("https://example.net/drawsheet") : Response.json(payload));
    assert.equal((await read("Q", next)).retry, true);
    assert.equal((await read("M", next + 13000)).fetched_at, timestamp(now + 13000));
    const unchanged = (await readAttempts(db)).at(-1);
    assert.equal(unchanged.counts.draws_unchanged, 1);
    assert.equal(unchanged.counts.draws_saved, undefined);
    const recovered = next + 30 * 60000;
    await runAt(env, recovered, async () => Response.json(payload));
    assert.deepEqual(await read("Q", recovered), { enabled: true, retry: false, fetched_at: timestamp(recovered), data: payload });
});

test("the hourly cache shares unchanged draws with GitHub and refreshes each draw when due", async t => {
    const env = await setup(t), db = env.ENTRY_LISTS_DB, fetched = [];
    const minute = 60000;
    const fetcher = async url => {
        fetched.push(url.searchParams.get("eventClassificationCode"));
        return Response.json(payload);
    };
    await runAt(env, now, fetcher);
    await db.prepare("UPDATE wta_snapshots SET fetched_at=? WHERE kind='wtarg:itf_drawsheet' AND scope='100_M_0'")
        .bind(timestamp(now + 10 * minute)).run();
    await runAt(env, now + 30 * minute, fetcher);
    assert.deepEqual(fetched, ["Q", "M"]);

    const hourly = now + 60 * minute;
    await runAt(env, hourly, fetcher);
    assert.deepEqual(fetched, ["Q", "M", "Q"]);
    await db.prepare("INSERT INTO wta_snapshots VALUES('wtarg:itf_drawsheet_failed','100_Q_0','{}',?,?)")
        .bind(timestamp(hourly + 30000), hourly + 61 * minute).run();
    const read = time => readItfDrawSource(db, env, "100_Q_0", time);
    assert.deepEqual(await read(hourly + minute), { enabled: true, retry: false, fetched_at: timestamp(now), data: payload });

    await runAt(env, hourly + 10 * minute, fetcher);
    await runAt(env, hourly + 30 * minute, fetcher);
    assert.deepEqual(fetched, ["Q", "M", "Q", "M"]);
    assert.equal((await read(hourly + 30 * minute)).retry, false);
    assert.equal((await read(hourly + 60 * minute)).retry, true);
});

test("busy slots share one checkpoint across paced requests and defer archiving until the slot ends", async t => {
    const env = await setup(t);
    for (let id = 300; id < 317; id++) await env.add(String(id), "2026-11-09", "2026-11-15");
    const timestamps = [now, now + 13000, now + 26000];
    await runAt(env, now, async () => Response.json(payload));
    assert.deepEqual((await readAttempts(env.ENTRY_LISTS_DB)).map(entry => entry.timestamp), timestamps.map(timestamp));
    const count = () => env.ENTRY_LISTS_DB.prepare(
        "SELECT count(*) AS total FROM wta_snapshots WHERE kind='wtarg:itf_drawsheet_attempts'").first("total");
    assert.equal(await count(), 0);
    await runAt(env, now + 60000, async () => assert.fail("the next minute should reuse the prior group"));
    await runAt(env, now + 30 * 60000, async () => Response.json(payload));
    assert.equal(await count(), 1);
    assert.equal((await readAttempts(env.ENTRY_LISTS_DB)).length, 6);
});

test("daily data uses Madrid dates and distinguishes HTTP blocks, recovered retries and unpublished draws", async t => {
    const env = await setup(t);
    Object.assign(env, mailBindings);
    const evening = Date.parse("2026-11-12T22:45:00Z");
    await runAt(env, evening, async () => new Response(null, { status: 429 }));
    const localMidnight = Date.parse("2026-11-12T23:00:00Z");
    await runAt(env, localMidnight, async url => url.searchParams.get("eventClassificationCode") === "Q"
        ? Response.json(payload) : Response.json({ koGroups: [] }));
    const log = await readAttempts(env.ENTRY_LISTS_DB);
    assert.deepEqual(log.map(entry => [entry.day, entry.timestamp, entry.outcome, entry.http_status]), [
        ["2026-11-12", timestamp(evening), "http_429", 429],
        ["2026-11-13", timestamp(localMidnight), "valid_draws", 200],
        ["2026-11-13", timestamp(localMidnight + 13000), "unpublished_draws", 200],
    ]);
    assert.equal(log[0].counts.retries, undefined);
    assert.equal(log[1].counts.recovered_after_block, 1);
    assert.equal(log[1].counts.retries, 1);
    assert.deepEqual((await recentSourceAlerts(env.ENTRY_LISTS_DB)).events, []);
    await pruneSharedData(env.ENTRY_LISTS_DB, localMidnight + 35 * 86400000);
    assert.deepEqual((await readAttempts(env.ENTRY_LISTS_DB)).map(entry => entry.timestamp),
        [timestamp(localMidnight), timestamp(localMidnight + 13000)]);
});
