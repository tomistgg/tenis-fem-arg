import assert from "node:assert/strict";
import { createHash } from "node:crypto";
import { readFile } from "node:fs/promises";
import test from "node:test";
import { build } from "esbuild";
import { Miniflare } from "miniflare";
import { normalizeItfAcceptance, scheduledItfCalendarEntries } from "./itf-calendar-entries.mjs";
import { scheduledItfDrawSource } from "./itf-draw-source.mjs";
import { scheduledBjkcSource } from "./bjkc-source.mjs";
import { scheduledItfProfiles } from "./itf-profile-source.mjs";
import { refreshItfOrderOfPlay, refreshOrderOfPlay } from "./order-of-play-source.mjs";
import { pruneSharedData } from "./shared-store.mjs";
import { recentSourceAlerts, sendPendingUpdateEmail } from "./update-email.mjs";
import { wtaIdsForItfPlayers } from "./wta-ranking-weeks.mjs";
import worker from "./worker-source.mjs";

const event = { tournamentName: "W35 Nuevo", tournamentKey: "W-ITF-ARG-2026-004", category: "W35",
    hostNationCode: "ARG", surfaceDesc: "Clay", startDate: "2026-11-09T00:00:00", endDate: "2026-11-15T00:00:00" };
const tournament = { tournamentGroup: { id: 10, name: "Example" }, year: 2026, city: "Example", level: "WTA 125",
    countryCode: "ARG", startDate: "2026-11-09", endDate: "2026-11-15" };
const calendar = (items = [event], totalItems = items.length) => Response.json({ items, totalItems });
const blocked = () => new Response("<html>Unavailable</html>", { headers: { "Content-Type": "text/html" } });
const player = (id, name, country) => ({ playerId: id, givenName: "Ana", familyName: name, nationalityCode: country, worldRating: "12.30" });
const entry = (pos, p, information = "") => ({ positionDisplay: pos, players: [p], information });
const acceptance = (withdrawn = "04 Nov 2026", country = "ITA") => Response.json([{ playerTypeDesc: "Women's", entryClassifications: [
    { entryClassificationCode: "MDA", entries: [entry("1", player(800, "Dos", "ARG")),
        { positionDisplay: "2", players: null, isExemption: true }] },
    { entryClassificationCode: "W", entries: [entry("1", player(801, "Uno", country), `Withdrawal ${withdrawn}`)] },
] }]);

test("ITF qualifying and alternate MDO positions come from the provider row order", () => {
    const data = [{ playerTypeDesc: "Women's", entryClassifications: ["Q", "A"].map((code, index) => ({
        entryClassificationCode: code,
        entries: [
            entry("1", { ...player(800 + index * 3, "Uno", "ARG"), atpWtaRank: 827 }),
            entry("MDO", { ...player(801 + index * 3, "Dos", "ARG"), atpWtaRank: 1406 }),
            entry("3", { ...player(802 + index * 3, "Tres", "ARG"), atpWtaRank: 508 }),
        ],
    })) }];
    const accepted = normalizeItfAcceptance(data, { key: "w-itf-arg-2026-004", startDate: "2026-11-09" }, null, "2026-11-08");
    assert.deepEqual(accepted.players.map(row => [row.type, row.pos, row.pos_num, row.rank]), [
        ["QUAL", "1", 1, "827"], ["QUAL", "MDO", 2, "1406"], ["QUAL", "3", 3, "508"],
        ["ALT", "1", 1, "827"], ["ALT", "MDO", 2, "1406"], ["ALT", "3", 3, "508"],
    ]);
});

async function setup(t, script, options = {}) {
    const mf = new Miniflare({ modules: true, script: script || "export default {fetch() {return new Response('local')}}",
        compatibilityDate: "2026-07-30", d1Databases: { ENTRY_LISTS_DB: "native-catalogues" },
        bindings: { WTARG_WTA_DRAW_SOURCE_ENABLED: "true" }, ...options });
    t.after(() => mf.dispose());
    const db = await mf.getD1Database("ENTRY_LISTS_DB");
    for (const name of ["shared-schema.sql", "../schema.sql"]) {
        const sql = await readFile(new URL(name, import.meta.url), "utf8");
        for (const statement of sql.replace(/^--.*$/gm, "").split(";").filter(part => part.trim())) {
            await db.prepare(statement).run();
        }
    }
    return { mf, db, env: { ENTRY_LISTS_DB: db, WTARG_ITF_CALENDAR_ENABLED: "true",
        WTARG_ITF_ENTRIES_ENABLED: "true", WTARG_ITF_DRAW_SOURCE_ENABLED: "true" } };
}

async function read(path, env) {
    const response = await worker.fetch(new Request(`https://relay.example/wtarg/v1/${path}`), env);
    assert.equal(response.status, 200);
    return (await response.json()).snapshot;
}

test("WTA Order of Play keeps early qualifying days and mixed court order across the main draw start", async t => {
    const { db, env } = await setup(t);
    env.WTARG_WTA_DRAW_SOURCE_ENABLED = "true";
    const now = Date.parse("2027-01-02T00:19:00Z");
    const key = "https://www.wtatennis.com/tournaments/800/brisbane/2027/player-list";
    const edition = { key, name: "Brisbane", country: "AUS", start_date: "2027-01-03", end_date: "2027-01-10",
        saved_at: new Date(now).toISOString(), draws: { QS: {} } };
    await db.prepare("INSERT INTO wta_snapshots VALUES('wtarg:wta_bracket','800:2027',?,?,NULL)")
        .bind(JSON.stringify(edition), edition.saved_at).run();
    const day = (ISODate, matches) => ({ ISODate, Court: { CourtName: "Show Court 1", Matches: { Match: matches } } });
    const match = { MatchId: "RS009", AssociationCode: "WTA", RoundId: 10, NotBefore: "Starting at 10:00 AM",
        MatchupDisplayLine: "Ana Ejemplo (ARG) vs Otra Jugadora (PER)" };
    const days = [
        day("2026-12-20", [match]),
        day("2027-01-01", [{ ...match, RoundId: 11 }]),
        day("2027-01-02", [match, { AssociationCode: "ATP", MatchId: "QS023" }, match]),
    ];
    const fetcher = async url => {
        assert.equal(url, "https://api.wtatennis.com/tennis/tournaments/800/2027/oop");
        return Response.json({ tournament: { tournamentGroup: { id: 800 }, year: 2027 },
            orderOfPlay: [JSON.stringify({ OOP: { Schedule: { WtaEventCode: 800, Day: days } } })] });
    };
    assert.deepEqual(await refreshOrderOfPlay(env, { now, fetcher }), { checked: 1, failed: 0, changed: true });
    const saved = (await read("order-of-play", env))[key];
    assert.equal(saved.timeZone, "Australia/Brisbane");
    assert.equal(saved.start, "2027-01-01");
    assert.deepEqual(saved.days.map(d => d.date), ["2027-01-01", "2027-01-02"]);
    const matches = saved.days[1].courts[0].matches;
    assert.deepEqual(matches.map(m => m.event), ["WSQ", "MSQ", "WSQ"]);
    assert.equal(matches[0].round, "QR2");
    assert.equal(matches[1].teams, undefined);
    days.splice(0, days.length, day("2027-01-03", [{ ...match, MatchId: "LS001", RoundId: 5 }]));
    await refreshOrderOfPlay(env, { now: now + 86400000, fetcher });
    assert.deepEqual((await read("order-of-play", env))[key].days.map(d => d.date),
        ["2027-01-01", "2027-01-02", "2027-01-03"]);
});

test("Order of Play rotates through ITF editions before draws publish and preserves saved schedules", async t => {
    const { db, env } = await setup(t);
    env.WTARG_WTA_DRAW_SOURCE_ENABLED = "true";
    const now = Date.parse("2026-11-09T14:00:00Z");
    const stamp = new Date(now).toISOString();
    const itfKey = "w-itf-fra-2026-004", japanKey = "w-itf-jpn-2026-005";
    const wtaKey = "https://www.wtatennis.com/tournaments/10/example/2026/player-list";
    const edition = { name: "Example", country: "ARG", start_date: "2026-11-09", end_date: "2026-11-15" };
    const save = (kind, scope, record) => db.prepare(
        "INSERT INTO wta_snapshots(kind,scope,payload_json,fetched_at,expires_at) VALUES (?,?,?,?,?)",
    ).bind(kind, scope, JSON.stringify(record), stamp, now + 86400000).run();
    await save("wtarg:itf_event_id", itfKey, { id: "1100200000" });
    await save("wtarg:itf_event_id", japanKey, { id: "1100200001" });
    await save("wtarg:itf_calendar_live", "global", { items: [
        { key: "itf:" + itfKey, name: "W35 France", startDate: edition.start_date, endDate: edition.end_date,
            tournamentLink: "/en/tournament/w35-example/fra/2026/w-itf-fra-2026-004/" },
        { key: "itf:" + japanKey, name: "W35 Japan", startDate: edition.start_date, endDate: edition.end_date,
            tournamentLink: "/en/tournament/w35-example/jpn/2026/w-itf-jpn-2026-005/" },
    ] });
    await save("wtarg:wta_bracket", "10:2026", { ...edition, key: wtaKey, saved_at: stamp, draws: { MDS: {} } });
    await save("rankings_public", "global", { date: "2026-11-09", rows: [
        { id: "123", name: "Ana Ejemplo", country: "ARG", rank: 120 },
        { id: "456", name: "Bea Exemple", country: "FRA", rank: 240 },
    ] });
    const wtaMatch = { MatchId: "LS001", RoundId: 5, NotBefore: "Not before 1:15 PM",
        MatchupDisplayLine: "Ana Ejemplo (ARG) vs Otra Jugadora (PER) OR Last Qualifier (FRA)",
        Players: [
            { plyrTeam: 1, Seed: 1, Player: { id: 123, FirstName: "Ana", SurName: "Ejemplo", Country: "ARG" } },
            { plyrTeam: 2, Player: { id: 234, FirstName: "Otra", SurName: "Jugadora", Country: "PER" } },
        ] };
    const wtaData = [{ OOP: { Schedule: { WtaEventCode: 10, Day: {
        ISODate: "2026-11-09", Court: { CourtName: "Centre", Matches: { Match: [
            wtaMatch, { ...wtaMatch, MatchId: "LD001", RoundId: 3, MatchupDisplayLine: "", NotBefore: "Followed By" },
        ] } },
    } } } }];
    const itfMatch = { matchDescription: "WSQ", schedule: "Starting at 12:00", roundGroupDesc: "2nd Round",
        teams: [{ entryStatus: "WC", players: [{ playerId: 800456, givenName: "Bea", familyName: "Exemple", nationality: "FRA" }] },
            { players: [null] }] };
    let failed = false, wrongEdition = false, rankingPages = 0, closed = 0, wtaPageRequests = 0;
    const visited = [];
    env.ITF_BROWSER = {
        async script(code, options) {
            const key = /www\.world\.tennis\/en\/tournament\/w35-example\/[a-z]{3}\/2026\/(w-itf-[^/]+)\//.exec(code)?.[1];
            assert.ok(key);
            visited.push(key);
            assert.equal(options.library, "playwright");
            if (failed) return new Response(null, { status: 403 });
            return Response.json({ success: true, result: {
                days: [{ date: "2026-11-09", id: 190, courts: [{ courtName: "Quadra 2", matches: [itfMatch] }] }],
                attempts: [{ timestamp: new Date(now).toISOString(), source: "worker", transport: "browser",
                    method: "GET", host: "www.world.tennis", path: "/tennis/api/TournamentApi/GetOrderOfPlay",
                    operation: "GetOrderOfPlay", parameters: { orderOfPlayDayId: "190" }, http_status: 200,
                    outcome: "incomplete", contentType: "application/json" }],
            } }, { headers: { "cf-browser-session-id": "session", "cf-browser-target-id": "target" } });
        },
        async closeSession(id) {
            assert.equal(id, "session");
            closed++;
        },
    };
    const fetcher = async input => {
        if (failed) return new Response(null, { status: 403 });
        const url = new URL(input);
        if (url.hostname === "www.wtatennis.com") {
            wtaPageRequests++;
            return new Response(`<script>console.log( 'tennisTournamentOop:', ${JSON.stringify(wtaData)} );\n</script>`,
                { headers: { "Content-Type": "text/html" } });
        }
        if (url.href === "https://api.wtatennis.com/tennis/tournaments/10/2026/oop") {
            return Response.json({ tournament: { tournamentGroup: { id: 10 }, year: wrongEdition ? 2025 : 2026 },
                orderOfPlay: [JSON.stringify(wtaData[0])] });
        }
        if (url.hostname === "api.wtatennis.com") {
            const page = Number(url.searchParams.get("page"));
            rankingPages++;
            assert.equal(url.searchParams.get("metric"), "DOUBLES");
            return Response.json(Array.from({ length: page < 6 ? 100 : 0 }, (_, index) => {
                const ranking = 100 * page + index + 1;
                return { player: { id: ranking, fullName: ranking === 123 ? "Ana Ejemplo" : "Ranked Player",
                    countryCode: "ARG" }, ranking, rankedAt: "2026-11-09T00:00:00Z" };
            }));
        }
        assert.fail("Unexpected direct schedule request: " + url);
    };
    const refresh = time => refreshOrderOfPlay(env, { now: time, fetcher });
    let itfCalendarScans = 0;
    const itfDb = {
        prepare(sql) {
            if (sql.includes("WITH calendar AS")) itfCalendarScans++;
            return db.prepare(sql);
        },
        batch: statements => db.batch(statements),
    };
    const refreshItf = time => refreshItfOrderOfPlay({ ...env, ENTRY_LISTS_DB: itfDb }, { now: time, clock: () => time, fetcher });
    assert.deepEqual(await refresh(now), { checked: 1, failed: 0, changed: true });
    await refreshItf(now);
    await refreshItf(now + 2 * 60000);
    await refreshItf(now + 4 * 60000);
    await refreshItf(now + 6 * 60000);
    assert.equal(itfCalendarScans, 3, "an idle cron tick uses the saved recheck time");
    assert.deepEqual(visited, [itfKey, japanKey]);
    const snapshot = await read("order-of-play", env);
    const itfSchedule = await read(`order-of-play/${itfKey}`, env);
    const itfCourt = itfSchedule.days[0].courts[0];
    assert.equal((await read(`order-of-play/${japanKey}`, env)).days.length, 1);
    t.mock.method(Date, "now", () => now);
    const catalogue = await read("itf-draws", env);
    assert.deepEqual(catalogue.tournaments.map(({ key, types, has_order_of_play }) => [key, types, has_order_of_play]),
        [[itfKey, [], true], [japanKey, [], true]]);
    assert.deepEqual(await read("itf-draws?rankings=1", env), { tournaments: [] });
    assert.equal(itfCourt.name, "Court 2");
    assert.deepEqual(itfCourt.matches[0], { event: "WSQ", round: "QR2", timing: "", time: "12:00",
        teams: [[{ name: "Bea Exemple", flag: "fr", tag: "WC", rank: 240 }], [{ name: "TBA" }]] });
    const wtaCourt = snapshot[wtaKey].days[0].courts[0];
    assert.equal(wtaCourt.name, "Centre Court");
    assert.deepEqual(wtaCourt.matches[0], { event: "WS", round: "R32", timing: "before", time: "13:15",
        teams: [[{ name: "Ana Ejemplo", flag: "ar", tag: "1", rank: 120 }],
            [{ name: "Otra Jugadora", flag: "pe" }, { name: "Last Qualifier", flag: "fr", alternative: true }]] });
    assert.equal(wtaCourt.matches[1].teams[0][0].rank, 123);
    assert.equal(wtaPageRequests, 0);
    wrongEdition = true;
    assert.deepEqual(await refresh(now + 60000), { checked: 1, failed: 0, changed: false });
    assert.equal(wtaPageRequests, 1);
    assert.equal(rankingPages, 7);
    assert.equal(closed, 2);
    failed = true;
    assert.deepEqual(await refresh(now + 120000), { checked: 0, failed: 1, changed: false });
    await refreshItf(now + 118 * 60000);
    await refreshItf(now + 2 * 3600000);
    assert.deepEqual(visited, [itfKey, japanKey, itfKey]);
    assert.deepEqual(await read(`order-of-play/${itfKey}`, env), itfSchedule);
    assert.deepEqual(await read("order-of-play", env), snapshot);
});

const mailBindings = {
    WTARG_COLLECTOR_TOKEN: "collector-fixture-token-with-thirty-two-characters",
    WTARG_GMAIL_SENDER: "sender@example.test", WTARG_ALERT_RECIPIENT: "alerts@example.test",
    WTARG_GMAIL_CLIENT_ID: "client", WTARG_GMAIL_CLIENT_SECRET: "client-secret", WTARG_GMAIL_REFRESH_TOKEN: "refresh",
};

test("only a complete calendar becomes visible and a blocked page preserves accepted dates", async t => {
    const { env, db } = await setup(t);
    Object.assign(env, mailBindings);
    const advance = (when, fetcher) => scheduledItfCalendarEntries(env, { now: Date.parse(when), fetcher });
    const older = { ...event, tournamentKey: "W-ITF-ARG-2026-003", tournamentName: "W35 Earlier" };
    await advance("2026-11-08T06:00:00Z", async url => {
        assert.equal(url.searchParams.get("skip"), "0");
        return calendar([older, older], 3);
    });
    assert.equal(await read("itf-calendar", env), null);
    await advance("2026-11-08T06:01:00Z", async url => {
        assert.equal(url.searchParams.get("skip"), "2");
        return calendar([event], 3);
    });
    const accepted = await read("itf-calendar", env);
    assert.equal(accepted.items.length, 2);
    assert.deepEqual(accepted.changes, []);
    await advance("2026-11-08T18:00:00Z", async () => blocked());
    assert.deepEqual(await read("itf-calendar", env), accepted);
    const added = { ...event, tournamentKey: "W-ITF-TUN-2027-009", tournamentName: "W15 Monastir",
        category: "W15", startDate: "2027-03-01", endDate: "2027-03-07" };
    const updated = [{ ...older, surfaceDesc: "Hard" }, added];
    await advance("2026-11-08T18:15:00Z", async () => calendar(updated));
    assert.deepEqual((await read("itf-calendar", env)).changes[0].changes[0].fields, ["surface"]);
    const alerts = async token => worker.fetch(new Request("https://relay.example/wtarg/internal/v1/update-email",
        { headers: { Authorization: `Bearer ${token}` } }), env);
    assert.equal((await alerts("invalid")).status, 401);
    const pending = await (await alerts(env.WTARG_COLLECTOR_TOKEN)).json();
    assert.deepEqual(pending.events.map(row => row.action), ["itf-request-blocked", "changed", "cancelled", "added"]);
    assert.equal(pending.events[0].operation, "calendar");
    const messages = [];
    const deliver = now => sendPendingUpdateEmail(env, { now: Date.parse(now), fetcher: async (url, options) => {
        if (url.endsWith("/token")) return Response.json({ access_token: "access" });
        const message = Buffer.from(JSON.parse(options.body).raw, "base64url").toString();
        messages.push(Buffer.from(message.split("\r\n\r\n")[1], "base64").toString());
        return Response.json({ id: "gmail-accepted" });
    } });
    assert.equal(await deliver("2026-11-08T18:16:00Z"), true);
    assert.match(messages[0], /ITF calendar request returned HTTP 200.*HTML instead of JSON.*cause is unknown/);
    assert.equal(await deliver("2026-11-08T18:17:00Z"), true);
    assert.match(messages[1], /W15 Monastir \(2027-03-01\) — added/);
    assert.deepEqual(await (await alerts(env.WTARG_COLLECTOR_TOKEN)).json(), pending);
    await advance("2026-11-09T06:00:00Z", async () => calendar(updated));
    assert.equal(await deliver("2026-11-09T06:01:00Z"), undefined);
    assert.equal(messages.length, 2);
});

test("ITF calendar emails flag newly long names after removing categories, notes and sequence numbers", async t => {
    const { db, env } = await setup(t);
    Object.assign(env, mailBindings);
    const advance = (when, items) => scheduledItfCalendarEntries(env, {
        now: Date.parse(when), fetcher: async () => calendar(items),
    });
    const items = ["W35 Old Long Tournament Name", "W35 Saint-Palais-sur-Mer", "W35 San Juan del Mar 2",
        "W35 Le Lamentin (Martinique - Carribean Islands)", "W35 Pilar (moved from San Salvador de Jujuy)"]
        .map((tournamentName, i) => ({ ...event, tournamentName, tournamentKey: `W-ITF-ARG-2026-00${i + 1}` }));
    await advance("2026-11-08T06:00:00Z", [items[0]]);
    assert.deepEqual((await recentSourceAlerts(db)).events, []);
    await advance("2026-11-08T08:00:00Z", items);
    const queued = await db.prepare("SELECT payload_json FROM wta_snapshots WHERE kind='wtarg:update_email_pending'").all();
    assert.equal(queued.results.length, 1);
    const { body, events } = JSON.parse(queued.results[0].payload_json);
    assert.match(body, /San Juan del Mar 2 .*added\nTournament name over 15 characters. San Juan del Mar has 16/);
    assert.deepEqual(events.filter(row => row.action === "long-tournament-name").map(row => row.key),
        ["itf:w-itf-arg-2026-003"]);
    items[2].tournamentName = "W35 San Juan del Mar 3";
    await advance("2026-11-08T10:00:00Z", items);
    const names = (await recentSourceAlerts(db)).events.filter(row => row.action === "long-tournament-name");
    assert.equal(names.length, 1);
});

test("Cloudflare sends one complete collector report with the original subject and body", async t => {
    const bundle = await build({ stdin: { resolveDir: import.meta.dirname, contents: `
        import worker from './worker-source.mjs';
        import { sendPendingUpdateEmail } from './update-email.mjs';
        export default {
            async fetch(request, env, ctx) {
                if (new URL(request.url).pathname === '/delivery-test') {
                    return Response.json(Boolean(await sendPendingUpdateEmail(env)));
                }
                return worker.fetch(request, env, ctx);
            },
        };
    ` }, bundle: true, format: "esm", write: false });
    const authorized = mailBindings.WTARG_COLLECTOR_TOKEN;
    const messages = [];
    const { mf, db } = await setup(t, bundle.outputFiles[0].text, {
        bindings: mailBindings,
        async outboundService(request) {
            if (request.url === "https://oauth2.googleapis.com/token") {
                assert.equal(request.headers.get("content-type"), "application/x-www-form-urlencoded");
                assert.equal(new URLSearchParams(await request.text()).get("grant_type"), "refresh_token");
                return Response.json({ access_token: "access" });
            }
            assert.equal(request.url, "https://gmail.googleapis.com/gmail/v1/users/me/messages/send");
            assert.equal(request.headers.get("authorization"), "Bearer access");
            messages.push((await request.json()).raw);
            if (messages.length === 1) {
                return Response.json({ error: { details: [{ reason: "SERVICE_DISABLED" }] } }, { status: 403 });
            }
            return Response.json({ id: "gmail-accepted" });
        },
    });
    const report = { id: "github-1234-1", subject: "WTARG Cloudflare Data Update - owner/tennis - Run #5",
        body: "# Website Update Alerts\n\n## Argentine Withdrawals\n- Ana Mu?oz\n\n### Write budget\n- 607 writes.\n" };
    const submit = (body = report, token = authorized) => mf.dispatchFetch("https://fixture.example/wtarg/internal/v1/update-email", {
        method: "POST", headers: { "Content-Type": "application/json", Authorization: `Bearer ${token}` },
        body: JSON.stringify(body),
    });
    assert.equal((await submit(report, "invalid")).status, 401);
    const queued = await submit();
    assert.equal(queued.status, 202);
    assert.deepEqual(await queued.json(), { state: "queued" });
    assert.equal((await submit()).status, 202);
    assert.equal((await submit({ ...report, body: "Different report" })).status, 409);
    assert.deepEqual(messages, []);

    const deliver = async () => (await mf.dispatchFetch("https://fixture.example/delivery-test")).json();
    assert.equal(await deliver(), false);
    const error = await db.prepare("SELECT error FROM wta_refresh_state WHERE kind='wtarg:update_email_delivery'").first("error");
    assert.equal(error, "Gmail delivery could not proceed because the Gmail API is disabled.");
    assert.equal(await deliver(), false);
    await db.prepare("UPDATE wta_refresh_state SET next_refresh_at=0 WHERE kind='wtarg:update_email_delivery'").run();
    const attempts = await Promise.all([deliver(), deliver()]);
    assert.equal(attempts.filter(Boolean).length, 1);
    assert.equal(messages.length, 2);
    assert.equal(messages[0], messages[1]);
    const [headers, body] = Buffer.from(messages[1], "base64url").toString().split("\r\n\r\n");
    assert.ok(headers.split("\r\n").includes(`Subject: ${report.subject}`));
    assert.ok(headers.split("\r\n").includes("To: alerts@example.test"));
    assert.deepEqual(Buffer.from(body, "base64"), Buffer.from(report.body));
    const sent = await submit();
    assert.equal(sent.status, 200);
    assert.deepEqual(await sent.json(), { state: "sent" });
    assert.equal(await deliver(), false);
    assert.equal(messages.length, 2);
});

test("the Browser Run calendar survives cleanup and checks three Madrid morning slots", async t => {
    const { env } = await setup(t);
    env.WTARG_ITF_ENTRIES_ENABLED = "false";
    const april = { ...event, tournamentKey: "W-ITF-USA-2027-022", tournamentName: "W100 Charlotte, NC",
        hostNationCode: "USA", category: "W100", startDate: "2027-04-12", endDate: "2027-04-18" };
    const calls = [], attempts = [];
    let closed = 0;
    env.ITF_BROWSER = {
        async script(code, options) {
            assert.match(code, /www\.world\.tennis\/en\/tournament-calendar\/womens-world-tennis-tour-calendar\//);
            assert.equal(options.library, "playwright");
            const skip = Number(/skip=(\d+)/.exec(code)[1]);
            calls.push(skip);
            const data = skip ? { items: [april], totalItems: 2 } : { items: [event], totalItems: 2 };
            return Response.json({ result: { status: 200, contentType: "application/json", data } },
                { headers: { "cf-browser-session-id": "calendar" } });
        },
        async closeSession(id) {
            assert.equal(id, "calendar");
            closed++;
        },
    };
    const advance = (when, refreshCalendar = false) => scheduledItfCalendarEntries(env, {
        now: Date.parse(when), refreshCalendar, attempts,
        fetcher: () => assert.fail("Production ITF calendar uses the hosted browser"),
    });
    await advance("2026-11-08T06:00:00Z");
    assert.equal(await read("itf-calendar", env), null);
    await pruneSharedData(env.ENTRY_LISTS_DB, Date.parse("2026-11-08T06:00:30Z"));
    await advance("2026-11-08T06:01:00Z");
    assert.equal((await read("itf-calendar", env)).items.at(-1).key, "itf:w-itf-usa-2027-022");
    await pruneSharedData(env.ENTRY_LISTS_DB, Date.parse("2026-11-08T06:01:30Z"));
    await advance("2026-11-08T06:02:00Z");
    await advance("2026-11-08T07:00:00Z");
    await advance("2026-11-08T08:00:00Z");
    await advance("2026-11-08T08:01:00Z");
    await advance("2026-11-08T10:00:00Z");
    await advance("2026-11-08T10:01:00Z");
    await advance("2026-11-08T11:00:00Z", true);
    await advance("2026-11-08T11:01:00Z", true);
    assert.deepEqual(calls, [0, 1, 0, 1, 0, 1, 0, 1]);
    assert.equal(closed, calls.length);
    assert.equal(attempts.length, calls.length);
    assert.ok(attempts.every(record => record.transport === "browser" && record.outcome === "http_success"));
    assert.equal((await read("itf-calendar", env)).fetched_at, "2026-11-08T11:01:00.000Z");
});

test("ITF-to-WTA identity mapping reads only the requested players", async t => {
    const { db } = await setup(t);
    await db.prepare(`WITH RECURSIVE n(i) AS (VALUES(1) UNION ALL SELECT i+1 FROM n WHERE i<256)
        INSERT INTO wtarg_players(player_key,display_name,name_key,updated_at)
        SELECT i,'Player '||i,'player '||i,'2026-11-01' FROM n`).run();
    await db.prepare(`INSERT INTO wtarg_player_ids(source,source_id,player_key,is_primary)
        SELECT 'itf','800'||player_key,player_key,1 FROM wtarg_players
        UNION ALL SELECT 'wta',player_key,player_key,1 FROM wtarg_players WHERE player_key<>'3'
        UNION ALL SELECT 'wta','9001','1',0`).run();
    let rowsRead;
    const metered = { prepare: query => ({ bind: (...params) => ({
        async all() {
            const result = await db.prepare(query).bind(...params).all();
            rowsRead = result.meta.rows_read;
            return result;
        },
    }) }) };

    const mapped = await wtaIdsForItfPlayers(metered, ["8001", "8002", "8001", "8003", "8009000"]);
    assert.deepEqual(mapped, new Map([["8001", "1"], ["8002", "2"]]));
    assert.ok(rowsRead <= 12, `read ${rowsRead} rows for four distinct IDs`);
});

test("acceptance lists warm up once, then use Madrid slots and the Wednesday withdrawals boundary", async t => {
    const { env, db } = await setup(t);
    Object.assign(env, mailBindings);
    await db.prepare(`INSERT INTO wtarg_tournaments(tournament_key,source,name,start_date,end_date,category,updated_at)
        VALUES('test','itf','W35 Nuevo','2026-11-09','2026-11-15','W35','2026-11-01')`).run();
    await db.prepare("INSERT INTO wtarg_tournament_sources(source,source_event_key,tournament_key) VALUES('itf',?,'test')")
        .bind("w-itf-arg-2026-004").run();
    t.mock.method(Date, "now", () => Date.parse("2026-11-08T07:00:00Z"));
    const attempts = [];
    const advance = (when, fetcher) => scheduledItfCalendarEntries(env, { now: Date.parse(when), fetcher, attempts });
    await advance("2026-11-08T04:50:00Z", async () => acceptance("27 Oct 2026"));
    await advance("2026-11-08T04:59:00Z", () => assert.fail("Before the Madrid slot"));
    await advance("2026-11-08T05:00:00Z", async url => {
        assert.equal(url.pathname.split("/").at(-1), "GetAcceptanceList");
        return acceptance("27 Oct 2026");
    });
    const [{ deadline, withdrawals, players, fetched_at }] = (await read("itf-entries", env)).models;
    assert.equal(deadline, "2026-10-28");
    assert.equal(fetched_at, "2026-11-08T05:00:00.000Z");
    assert.deepEqual(withdrawals, []);
    assert.equal(players[0].player_id, "800");
    assert.equal(players[1].name, "(Special Exempt)");
    await advance("2026-11-08T05:10:00Z", () => assert.fail("This slot already finished"));
    await advance("2026-11-08T07:00:00Z", async () => acceptance("04 Nov 2026", "ARG"));
    assert.equal((await read("itf-entries", env)).models[0].withdrawals[0].date, "2026-11-04");
    const prior = await read("itf-entries", env);
    let browserCalls = 0;
    env.ITF_BROWSER = { async script(code) {
        browserCalls++;
        assert.match(code, /GetAcceptanceList\?tournamentKey=w-itf-arg-2026-004/);
            return Response.json({ result: { status: 200, contentType: "application/json", data: await acceptance("04 Nov 2026", "ARG").json() } });
    } };
    await advance("2026-11-08T09:00:00Z", async () => blocked());
    assert.deepEqual(await read("itf-entries", env), prior);
    await advance("2026-11-08T09:00:30Z", () => assert.fail("Wait for the shared cooldown"));
    assert.equal(browserCalls, 0);
    await advance("2026-11-08T09:01:00Z", () => assert.fail("Use Browser Run for the single retry"));
    assert.equal(browserCalls, 1);
    assert.equal(attempts.at(-1).operation, "GetAcceptanceList");
    assert.equal(attempts.at(-1).transport, "browser");
    assert.equal((await read("itf-entries", env)).models[0].fetched_at, "2026-11-08T09:01:00.000Z");
    const { results } = await db.prepare("SELECT payload_json FROM wta_snapshots WHERE kind='wtarg:update_email_pending' ORDER BY fetched_at").all();
    assert.deepEqual(results.map(row => JSON.parse(row.payload_json).events[0].action), ["entry", "withdrawal"]);
    await advance("2026-11-09T05:00:00Z", async () => new Response(null, { status: 429 }));
    await advance("2026-11-09T05:01:00Z", () => assert.fail("An HTTP 429 gets no browser retry"));
    assert.equal(browserCalls, 1);
    const blocks = (await recentSourceAlerts(db)).events.filter(event => event.action === "itf-request-blocked");
    assert.deepEqual(blocks.map(event => [event.operation, event.status]), [["entry list", 429]]);
    assert.match(blocks[0].text, /w-itf-arg-2026-004/);
});

test("ITF withdrawals before the cutoff alert once by player ID and stay out of public history", async t => {
    const { env, db } = await setup(t);
    Object.assign(env, mailBindings);
    const advance = (when, fetcher) => scheduledItfCalendarEntries(env, { now: Date.parse(when), fetcher });
    const items = ["W15 Blumenau", "W35 Le Lamentin"].map((tournamentName, i) => ({
        ...event, tournamentName, tournamentKey: `W-ITF-ARG-2027-00${i + 1}`,
        startDate: "2027-01-11", endDate: "2027-01-17",
    }));
    await db.prepare(`INSERT INTO wtarg_players(player_key,display_name,name_key,updated_at)
        VALUES('a','Daphne Márquez','daphne marquez','2026-12-25')`).run();
    await db.prepare("INSERT INTO wtarg_player_ids(source,source_id,player_key) VALUES('itf','800631187','a')").run();
    const roster = (initial, dated, partial = false) => Response.json([{ playerTypeDesc: "Women's", entryClassifications: [
        { entryClassificationCode: "MDA", entries: [entry("1", player(800, "Dos", "FRA")),
            ...(initial ? [] : [entry("2", player(802, "Tres", "ARG"))])] },
        { entryClassificationCode: "A", entries: [entry("1", player(803, "Cuatro", "FRA")),
            ...(initial ? [entry("2", player(800631187, "Uno", "ARG")), entry("3", player(802, "Tres", "ARG"))] : [])] },
        ...(partial ? [] : [{ entryClassificationCode: "Q", entries: [entry("1", player(804, "Cinco", "ITA"))] }]),
        { entryClassificationCode: "W", entries: dated ? [entry("1", player(800631187, "Uno", "ARG"), "W 26 Dec 2026")] : [] },
    ] }]);
    await advance("2026-12-25T18:00:00Z", async () => calendar(items));
    for (const hour of ["05", "07", "09"]) {
        await advance(`2026-12-26T${hour}:00:00Z`, async () => roster(hour === "05", true, hour === "07"));
        await advance(`2026-12-26T${hour}:01:00Z`, async () => roster(hour === "05", false));
    }
    const alerts = (await recentSourceAlerts(db)).events;
    assert.deepEqual(alerts.map(row => row.action), ["entry", "entry", "withdrawal", "itf-removal"]);
    assert.match(alerts[2].text, /Daphne Márquez withdrew from W15 Blumenau .* on 2026-12-26/);
    assert.match(alerts[3].text, /Daphne Márquez is no longer on the entry list for W35 Le Lamentin/);
    assert.equal(alerts[3].player_id, "800631187");
    const { results } = await db.prepare("SELECT payload_json FROM wta_snapshots WHERE kind='wtarg:itf_entries_live'").all();
    for (const row of results) assert.deepEqual(JSON.parse(row.payload_json).withdrawals, []);
});

test("entry lists collected in the same three-minute window share one queued email", async t => {
    const { env, db } = await setup(t);
    Object.assign(env, mailBindings);
    const items = [event, { ...event, tournamentKey: "W-ITF-ARG-2026-005", tournamentName: "W35 Other" }];
    const advance = (when, fetcher) => scheduledItfCalendarEntries(env, { now: Date.parse(when), fetcher });
    await advance("2026-11-07T18:00:00Z", async () => calendar(items));
    await advance("2026-11-08T05:00:00Z", async () => acceptance());
    await advance("2026-11-08T05:01:00Z", async () => acceptance());
    const { results } = await db.prepare("SELECT fetched_at,payload_json FROM wta_snapshots WHERE kind='wtarg:update_email_pending'").all();
    assert.equal(results.length, 1);
    assert.equal(results[0].fetched_at, "2026-11-08T05:03:00.000Z");
    const { events, body } = JSON.parse(results[0].payload_json);
    assert.deepEqual(events.map(row => row.key), ["w-itf-arg-2026-004", "w-itf-arg-2026-005"]);
    assert.match(body, /W35 Nuevo/);
    assert.match(body, /W35 Other/);
});

test("ITF lists report new players with unknown flags once across tournaments and refreshes", async t => {
    const { env, db } = await setup(t);
    Object.assign(env, mailBindings);
    const advance = (when, fetcher) => scheduledItfCalendarEntries(env, { now: Date.parse(when), fetcher });
    const items = [event, { ...event, tournamentKey: "W-ITF-ARG-2026-005", tournamentName: "W35 Other" }];
    const roster = () => Response.json([{ playerTypeDesc: "Women's", entryClassifications: [
        { entryClassificationCode: "MDA", entries: ["ZZZ", "GRC", "AHO", "GLP", "-", "ARG"].map((code, i) =>
            entry(String(i + 1), player(800 + i, "Dos", code))) },
    ] }]);
    await advance("2026-11-07T18:00:00Z", async () => calendar(items));
    for (const time of ["05:00", "05:01", "07:00", "07:01"]) {
        await advance(`2026-11-08T${time}:00Z`, roster);
    }
    const flags = (await recentSourceAlerts(db)).events.filter(event => event.action === "missing-flag");
    assert.deepEqual(flags.map(({ key, players }) => [key, players]), [["ZZZ", ["Ana Dos"]]]);
});

test("ITF duplicate alerts share the entry email and follow the player across refreshes", async t => {
    const { env, db } = await setup(t);
    Object.assign(env, mailBindings);
    const advance = (when, fetcher) => scheduledItfCalendarEntries(env, { now: Date.parse(when), fetcher });
    const santiago = { ...event, tournamentName: "W35 Santiago", tournamentKey: "W-ITF-CHI-2027-001",
        startDate: "2027-01-11", endDate: "2027-01-17" };
    const gonzalez = { ...player(801, "Gonzalez", "CHI"), givenName: "Antonia" };
    const landa = { ...player(802, "Landa", "ARG"), givenName: "Agostina" };
    const roster = alternates => Response.json([{ playerTypeDesc: "Women's",
        entryClassifications: [
            { entryClassificationCode: "A", entries: alternates.map((p, i) => entry(String(i + 1), p)) },
            { entryClassificationCode: "Q", entries: [entry("1", gonzalez), entry("2", landa)] },
            { entryClassificationCode: "MDA", entries: [{ isExemption: true }, { isExemption: true }] },
        ] }]);
    await advance("2026-12-25T18:00:00Z", async () => calendar([santiago]));
    await advance("2026-12-26T05:00:00Z", async () => roster([gonzalez, landa, landa, player(803, "Otro", "USA")]));
    const { results } = await db.prepare("SELECT payload_json FROM wta_snapshots WHERE kind='wtarg:update_email_pending'").all();
    assert.equal(results.length, 1);
    const { events, body } = JSON.parse(results[0].payload_json);
    assert.deepEqual(events.map(row => row.action), ["entry", "entry-duplicate"]);
    assert.equal(body, "Entry list published for W35 Santiago (2027-01-11). 3 players listed.\n" +
        "Duplicate players removed from W35 Santiago (2027-01-11). Antonia Gonzalez (QUAL / ALT), Agostina Landa (QUAL / ALT).\n");
    const saved = await db.prepare("SELECT payload_json FROM wta_snapshots WHERE kind='wtarg:itf_entries_live'").first();
    assert.deepEqual(JSON.parse(saved.payload_json).players.map(row => row.type), ["MAIN", "MAIN", "QUAL", "QUAL", "ALT"]);
    await advance("2026-12-26T07:00:00Z", async () => roster([player(803, "Otro", "USA")]));
    await advance("2026-12-26T09:00:00Z", async () => roster([{ ...gonzalez, givenName: "Antonia María" }, landa]));
    assert.deepEqual((await recentSourceAlerts(db)).events, events);
});

test("ITF keeps prior collector alerts and reports a new duplicate in a retained section", async t => {
    const { env, db } = await setup(t);
    Object.assign(env, mailBindings);
    const key = event.tournamentKey.toLowerCase();
    await db.prepare("INSERT INTO wtarg_source_state(source,scope,payload_json) VALUES(?,?,?)")
        .bind("wtarg:legacy_cache_entry:entry_lists_cache.json", key, JSON.stringify({
            duplicatePlayersAlerted: ["ANA UNO"],
        })).run();
    const advance = (when, fetcher) => scheduledItfCalendarEntries(env, { now: Date.parse(when), fetcher });
    const section = (code, ...players) => Response.json([{ playerTypeDesc: "Women's", entryClassifications: [
        { entryClassificationCode: code, entries: players.map((p, i) => entry(String(i + 1), p)) },
    ] }]);
    const uno = player(801, "Uno", "FRA"), dos = player(802, "Dos", "FRA");
    await advance("2026-11-07T18:00:00Z", async () => calendar());
    await advance("2026-11-08T05:00:00Z", async () => section("A", uno, dos));
    await advance("2026-11-08T07:00:00Z", async () => section("Q", uno, dos));
    const alerts = (await recentSourceAlerts(db)).events;
    assert.deepEqual(alerts.map(row => row.action), ["entry", "entry-duplicate"]);
    assert.match(alerts[1].text, /Ana Dos \(QUAL \/ ALT\)/);
    assert.doesNotMatch(alerts[1].text, /Ana Uno/);
});

test("ITF seed gaps alert once per player and edition, including after a change of position", async t => {
    const { env, db } = await setup(t);
    Object.assign(env, mailBindings);
    const advance = (when, fetcher) => scheduledItfCalendarEntries(env, { now: Date.parse(when), fetcher });
    const save = (week, rows) => db.prepare("INSERT INTO wta_snapshots VALUES(?,?,?,?,NULL)")
        .bind("wtarg:wta_ranking_week", week, JSON.stringify({ date: week, rows }), week).run();
    await save("2026-11-02", [{ id: "123", name: "Ana Dos", country: "ARG", rank: 87 }]);
    await save("2026-10-19", [{ id: "456", name: "Ana Cuatro", country: "ITA", rank: 120 }]);
    const roster = (size, rank = 0, position = "5", first = 8) => Response.json([{ playerTypeDesc: "Women's", entryClassifications: [
        { entryClassificationCode: "MDA", entries: [
            entry("1", { ...player(800, "Dos", "ARG"), atpWtaRank: rank }),
            { positionDisplay: "2", players: null, isExemption: true },
            entry(position, player(801, "Cuatro", "ITA")),
            ...Array.from({ length: size - 3 }, (_, i) => entry(String(i + first), player(802 + i, "Otro", "USA"))),
        ] },
        { entryClassificationCode: "Q", entries: [entry("1", player(999, "Qual", "USA"))] },
    ] }]);
    const other = { ...event, tournamentKey: "W-ITF-ARG-2026-005", tournamentName: "W50 Other" };
    await advance("2026-11-07T18:00:00Z", async () => calendar([event, other]));
    await advance("2026-11-08T05:00:00Z", async () => roster(24));
    await advance("2026-11-08T05:01:00Z", async () => roster(25));
    await advance("2026-11-08T07:00:00Z", async () => roster(24, 125));
    const { results } = await db.prepare("SELECT payload_json FROM wta_snapshots WHERE kind='wtarg:update_email_pending'").all();
    assert.equal(results.length, 1);
    const { events, body } = JSON.parse(results[0].payload_json);
    assert.deepEqual(events.map(row => row.action), ["entry", "itf-seed", "entry", "itf-seed"]);
    assert.deepEqual(events[1].players, [{ player_id: "801", pos_num: 5 }, { player_id: "802", pos_num: 8 }]);
    assert.match(body, /Entry list published for W35 Nuevo .*\nMissing WTA rankings for W35 Nuevo .*top 8 seeds/);
    assert.match(body, /Ana Cuatro \(main pos 5, entry rank 120\)/);
    assert.match(body, /W50 Other .*top 16 seeds/);
    assert.equal(events[3].players.at(-1).pos_num, 16);
    assert.doesNotMatch(body, /Ana Dos|Special Exempt|Ana Qual|main pos 17/);

    // Both editions were originally saved before the Worker stored the alerted IDs.
    await db.prepare(`UPDATE wta_snapshots SET payload_json=json_remove(payload_json,'$.seed_alerted')
        WHERE kind='wtarg:itf_entries_live'`).run();
    await advance("2026-11-08T09:00:00Z", async () => roster(24, 125, "4"));
    await advance("2026-11-08T09:01:00Z", async () => roster(25, 125, "4"));
    assert.deepEqual((await recentSourceAlerts(db)).events, events);

    await advance("2026-11-09T05:00:00Z", async () => roster(24, 125, "4", 7));
    const fresh = (await recentSourceAlerts(db)).events.slice(events.length);
    assert.deepEqual(fresh.map(row => row.action), ["itf-seed"]);
    assert.deepEqual(fresh[0].players, [{ player_id: "803", pos_num: 8 }]);
    assert.doesNotMatch(fresh[0].text, /Ana Cuatro|main pos 7/);
});

test("ITF seed history survives a withdrawal, missing ranking week and expired sent receipt", async t => {
    const { env, db } = await setup(t);
    Object.assign(env, mailBindings);
    const advance = (when, fetcher) => scheduledItfCalendarEntries(env, { now: Date.parse(when), fetcher });
    const saveRanking = () => db.prepare("INSERT INTO wta_snapshots VALUES(?,?,?,?,NULL)")
        .bind("wtarg:wta_ranking_week", "2026-11-02", JSON.stringify({ date: "2026-11-02",
            rows: [{ id: "123", name: "Ana Dos", country: "ARG", rank: 87 }] }), "2026-11-02").run();
    const roster = (...players) => Response.json([{ playerTypeDesc: "Women's", entryClassifications: [
        { entryClassificationCode: "MDA", entries: players.map((p, i) => entry(String(i + 1), p)) },
    ] }]);
    const missing = player(801, "Uno", "FRA"), ranked = player(800, "Dos", "ARG");
    await saveRanking();
    await advance("2026-11-07T18:00:00Z", async () => calendar());
    await advance("2026-11-08T05:00:00Z", async () => roster(missing, ranked));
    assert.equal((await recentSourceAlerts(db)).events.at(-1).action, "itf-seed");
    await db.prepare(`UPDATE wta_snapshots SET kind='wtarg:update_email_sent',expires_at=?
        WHERE kind='wtarg:update_email_pending'`).bind(Date.parse("2026-11-08T06:00:00Z")).run();
    await db.prepare(`UPDATE wta_snapshots SET payload_json=json_remove(payload_json,'$.seed_alerted')
        WHERE kind='wtarg:itf_entries_live'`).run();
    await db.prepare("DELETE FROM wta_snapshots WHERE kind='wtarg:wta_ranking_week'").run();
    await advance("2026-11-08T07:00:00Z", async () => roster(ranked));
    await pruneSharedData(db, Date.parse("2026-11-08T08:00:00Z"));
    assert.deepEqual((await recentSourceAlerts(db)).events, []);
    await saveRanking();
    await advance("2026-11-08T09:00:00Z", async () => roster(ranked, { ...missing, givenName: "Anna" }));
    assert.deepEqual((await recentSourceAlerts(db)).events, []);
});

test("ITF rosters without reported WTA ranks use the exact deadline week before and after collection", async t => {
    const { env, db } = await setup(t);
    const key = "w-itf-arg-2026-004", startDate = "2026-11-09", endDate = "2026-11-15";
    const stamp = "2026-11-08T04:30:00Z", deadlineWeek = "2026-10-19";
    const model = { key, name: "W35 Nuevo", level: "W35", startDate, endDate };
    const roster = (rank = 0) => [{ playerTypeDesc: "Women's", entryClassifications: [
        { entryClassificationCode: "MDA", entries: [entry("1", { ...player(800, "Dos", "ARG"), atpWtaRank: rank })] },
        { entryClassificationCode: "WC", entries: [entry("2", player(801, "Isabel Lopez", "POR"))] },
        { entryClassificationCode: "Q", entries: [entry("1", player(802, "Tres", "ARG"))] },
        { entryClassificationCode: "A", entries: [entry("1", player(803, "Sin Ranking", "ARG"))] },
    ] }];
    const save = (kind, scope, value, expires = null) => db.prepare(
        "INSERT INTO wta_snapshots VALUES(?,?,?,?,?)").bind(kind, scope, JSON.stringify(value), stamp, expires).run();
    await save("wtarg:itf_calendar_live", "global", { items: [model] });
    await save("wtarg:itf_entries_live", key, normalizeItfAcceptance(roster(), model, null, "2026-11-08"), Date.parse(endDate));
    const rows = [
        { id: "122", name: "Alicia Dos", country: "ARG", rank: 120 },
        { id: "456", name: "Ana López", country: "PRT", rank: 240 },
        { id: "789", name: "Ana Tres", country: "ARG", rank: 390 },
        { id: "790", name: "Bea Otra", country: "ARG", rank: 400 },
        { id: "791", name: "Ana Sin Ranking", country: "FRA", rank: 410 },
    ];
    await save("wtarg:wta_ranking_week", deadlineWeek, { date: deadlineWeek, rows });
    await save("wtarg:wta_ranking_week", "2026-11-02", { date: "2026-11-02", rows: [{ ...rows[0], id: "123", rank: 87 }] });
    await db.prepare("INSERT INTO wtarg_players(player_key,display_name,name_key,country,updated_at,profile_json) VALUES" +
        "('p','Ana Dos','ana dos','ARG',?,?),('a','Ana Lopez','ana lopez','PRT',?,'{}')," +
        "('q','Ana Tres','ana tres','ARG',?,'{}'),('b','Bea Otra','bea otra','ARG',?,'{}')," +
        "('itf:800000801','Ana Isabel Lopez','ana isabel lopez','POR',?,'{}')," +
        "('wta:445','Isabel Lopez','isabel lopez','PRT',?,'{}')")
        .bind(stamp, '{"additional_wta_ids":["122"]}', stamp, stamp, stamp, stamp, stamp).run();
    await db.prepare("INSERT INTO wtarg_player_ids(source,source_id,player_key,is_primary) VALUES" +
        "('itf','800','p',1),('wta','123','p',1),('wta','122','p',0),('wta','456','a',1)," +
        "('wta','445','a',0),('wta','789','q',1),('wta','790','b',1)").run();
    await db.prepare("INSERT INTO wtarg_player_aliases(player_key,alias,normalized_alias) VALUES" +
        "('a','Ana Isabel López','ana isabel lopez'),('q','Ana Tres','ana tres'),('b','Ana Tres','ana tres')").run();
    await db.prepare("INSERT INTO wtarg_player_aliases(player_key,alias,normalized_alias) VALUES" +
        "('itf:800000801','Ana Isabel Lopez','ana isabel lopez')," +
        "('wta:445','Ana Isabel Lopez','ana isabel lopez')").run();
    t.mock.method(Date, "now", () => Date.parse("2026-11-08T07:01:00Z"));
    const get = async () => (await read("itf-entries", env)).models[0];
    const labels = ({ players }) => players.map(({ pos, rank, wtn }) => [pos, rank, wtn]);
    const expected = [["1", "120", "12.30"], ["2", "WC (240)", "12.30"], ["1", "WTN 12.30", "12.30"],
        ["1", "WTN 12.30", "12.30"]];
    const legacy = await get();
    assert.equal(legacy.entry_rank_date, deadlineWeek);
    assert.deepEqual(labels(legacy), expected);

    const advance = (when, rank) => scheduledItfCalendarEntries(env, {
        now: Date.parse(when), fetcher: async () => Response.json(roster(rank)),
    });
    await advance("2026-11-08T05:00:00Z", 0);
    const saved = await get();
    assert.deepEqual(labels(saved), expected);
    assert.equal(saved.players[0].seed_rank, 87);
    const raw = await db.prepare("SELECT payload_json FROM wta_snapshots WHERE kind='wtarg:itf_entries_live'")
        .first("payload_json");
    assert.equal(JSON.parse(raw).entry_rank_date, deadlineWeek);

    await advance("2026-11-08T07:00:00Z", 125);
    const official = await get();
    assert.equal(official.entry_rank_date, undefined);
    assert.deepEqual(labels(official).map(([, rank]) => rank), ["125", "WC (-)", "WTN 12.30", "WTN 12.30"]);
});

test("ITF entry ranks use the singles SR window only when it fits the acceptance order", async t => {
    const { env, db } = await setup(t);
    const stamp = "2026-12-28T09:09:53Z";
    t.mock.method(Date, "now", () => Date.parse(stamp));
    const key = "w-itf-tun-2027-002";
    const rows = [
        ["800565070", "Renata Jamrichova", "332467", null],
        ["800354216", "Martha Matoula", "1", 221],
        ["800509472", "Federica Urgesi", "2", 225],
        ["800639361", "Wakana Sonobe", "331857", null],
        ["800352735", "Berfu Cengiz", "3", 236],
        ["800000004", "Another Player", "4", 814],
        ["800000005", "Next Player", "5", 521],
        ["800000006", "Wild Card", "6", null, "WC"],
        ["800000007", "Last Player", "7", 540],
        ["800000008", "Another Direct Entry", "8", 580],
        ["800347793", "Jana Bojovic", "324834", 892],
        ["800000009", "Next Direct Entry", "9", 589],
        ["800000010", "Qualifying Entrant", "10", 483],
        ["800361278", "Emilie Lindh Gallagher", "327144", null],
    ];
    const players = rows.map(([player_id, name, id, rank, code = ""], index) => ({
        player_id, name, type: index < 12 ? "MAIN" : "QUAL", pos_num: index + 1, entry: code, rank: code ? "WC (-)" : "-",
        wta_entry_rank: rank, seed: id === "1" ? 1 : "", seed_rank: rank ?? "",
    }));
    for (const [itf, name, wta] of rows) {
        await db.prepare("INSERT INTO wtarg_players(player_key,display_name,name_key,updated_at) VALUES (?,?,?,?)")
            .bind(wta, name, name.toLowerCase(), stamp).run();
        await db.prepare("INSERT INTO wtarg_player_ids(source,source_id,player_key,is_primary) VALUES " +
            "('itf',?,?,1),('wta',?,?,1)").bind(itf, wta, wta, wta).run();
    }
    const model = { key, name: "W50 Monastir", startDate: "2027-01-11", entry_rank_date: "2026-12-21", players };
    const save = (kind, scope, value) => db.prepare("INSERT OR REPLACE INTO wta_snapshots VALUES(?,?,?,?,?)")
        .bind(kind, scope, JSON.stringify(value), stamp, Date.parse("2027-01-17")).run();
    await save("wtarg:itf_entries_live", key, model);
    await save("wtarg:read_current", "global", { releaseId: "test" });
    await save("wtarg:read_accepted", "test", {});
    const hash = value => createHash("sha256").update(value).digest("hex");
    const window = rank => ({ rank, from: "2026-11-16", until: "2027-11-15" });
    const evidence = { verifiedThrough: "2026-12-21", possibleFreezes: {
        324834: [{ rank: 585, from: "2026-08-10", until: "2027-08-23" }],
    }, players: {
        327144: [{ rank: 486, from: "2024-09-02", until: "2027-03-01" }],
        332467: [window(218)], 331857: [{ ...window(226), from: "2026-05-11", until: "2028-11-06" }],
        4: [window(520)], 6: [window(530)],
    } };
    const get = async () => {
        const body = JSON.stringify(evidence);
        const manifest = JSON.stringify({ points: { "entry-special-rankings.json": {
            bytes: Buffer.byteLength(body), sha256: hash(body),
        } } });
        await save("wtarg:read_manifest", "test", { rankingAssets: {
            schemaVersion: 1, origin: "https://1234abcd.wtarg-ranking-files.pages.dev", bundleId: hash(manifest),
        } });
        env.WTARG_RANKING_ASSET_FETCHER = { fetch: request =>
            new Response(request.url.endsWith("/manifest.json") ? manifest : body) };
        return (await read("itf-entries", env)).models[0].players;
    };
    const result = await get();
    assert.deepEqual(result.map(p => p.rank), [
        "218 (SR)", "221", "225", "226 (SR)", "236", "520 (SR)", "521", "WC (-)", "540",
        "580", "585 (SR)", "589", "483", "486 (SR)",
    ]);
    assert.deepEqual(result.filter(p => p.special_ranking).map(p => [p.special_ranking, p.current_rank]),
        [["inferred", null], ["inferred", null], ["inferred", 814], ["inferred", 892], ["inferred", null]]);
    assert.deepEqual(result.map(p => [p.seed, p.seed_rank]), players.map(p => [p.seed, p.seed_rank]));
    assert.deepEqual(JSON.parse(await db.prepare("SELECT payload_json FROM wta_snapshots WHERE kind='wtarg:itf_entries_live'")
        .first("payload_json")), model);

    evidence.players[332467] = [window(222)];
    evidence.players[331857] = [window(226), window(227)];
    evidence.players[4] = [{ ...window(520), until: "2027-01-04" }];
    const ordinary = ["-", "221", "225", "-", "236", "814", "521", "WC (-)", "540", "580", "892", "589", "483", "-"];
    players[12].wta_entry_rank = 486;
    await save("wtarg:itf_entries_live", key, model);
    assert.deepEqual((await get()).slice(-2).map(p => p.rank), ["486", "486 (SR)"]);
    players[12].wta_entry_rank = 483;
    await save("wtarg:itf_entries_live", key, model);
    evidence.possibleFreezes[324834][0].until = "2027-01-04";
    evidence.players[327144][0].until = "2027-01-04";
    assert.deepEqual((await get()).map(p => p.rank), ordinary);
    evidence.players[332467] = [window(218)];
    evidence.verifiedThrough = "2026-12-01";
    assert.deepEqual((await get()).map(p => p.rank), ordinary);
});

test("repeat ITF entry list requests use the edge cache without reading D1", async t => {
    const previous = globalThis.caches;
    const entries = new Map();
    globalThis.caches = { default: {
        async match(key) { return entries.get(key.url)?.clone(); },
        async put(key, response) { entries.set(key.url, response.clone()); },
    } };
    t.after(() => {
        if (previous === undefined) delete globalThis.caches;
        else globalThis.caches = previous;
    });
    const { env } = await setup(t);
    const url = "https://relay.example/wtarg/v1/itf-entries";
    const pending = [];
    const first = await worker.fetch(new Request(url), env, { waitUntil: task => pending.push(task) });
    await Promise.all(pending);
    const cached = entries.get(url);
    assert.equal(cached.headers.get("Cache-Control"), "public, max-age=300");
    const noReads = { prepare() { assert.fail("A cache hit must not query D1"); } };
    const repeat = await worker.fetch(new Request(url + "?retry=1"), { ...env, ENTRY_LISTS_DB: noReads });
    assert.deepEqual(await repeat.json(), await first.json());
    const disabled = await worker.fetch(new Request(url), { ...env, ENTRY_LISTS_DB: noReads,
        WTARG_ITF_ENTRIES_ENABLED: "false" });
    assert.deepEqual(await disabled.json(), { snapshot: null });
});

test("an ITF tournament can reach the draw picker before the native collector knows its ID", async t => {
    const { env } = await setup(t);
    const now = Date.parse("2026-11-08T06:15:00Z");
    t.mock.method(Date, "now", () => now);
    await scheduledItfCalendarEntries(env, { now: now - 15 * 60000, fetcher: async () => calendar() });
    const match = { matchId: 1, matchTypeCode: "S", teams: [
        { players: [{ ...player(800, "Dos", "ARG"), nationality: "ARG" }] },
        { players: [{ ...player(801, "Uno", "ITA"), nationality: "ITA" }] },
    ] };
    const calls = [];
    const fetcher = async url => {
        const path = url.pathname.split("/").at(-1);
        calls.push(path);
        return path === "GetEventFilters" ? Response.json({ tournamentId: 700, circuitCode: "WT", filters: [
            { valueCode: "S", subFilter: [{ valueCode: "M" }] },
        ] }) : Response.json({ koGroups: [{ rounds: [{ roundDesc: "Final", matches: [match] }] }] });
    };
    let current = now;
    await scheduledItfDrawSource(env, { now, clock: () => current, fetcher, wait: async delay => { current += delay; } });
    assert.deepEqual(calls, ["GetEventFilters", "GetDrawsheet"]);
    const audit = await env.ENTRY_LISTS_DB.prepare(
        "SELECT payload_json FROM wta_snapshots WHERE kind='wtarg:itf_drawsheet_attempts'").first("payload_json");
    assert.deepEqual(JSON.parse(audit).map(record => [record.operation, record.outcome]),
        [["GetEventFilters", "http_success"], ["GetDrawsheet", "valid_draws"]]);
    assert.equal((await read("itf-draws", env)).tournaments[0].key, "w-itf-arg-2026-004");
    assert.equal((await read("draw-results/itf/w-itf-arg-2026-004/MDS", env)).draw.players.length, 2);
});

const team = (id, name, score, winning = false) => `<tr class="match-table__row ${winning ? "is-winner" : ""}">
    <th><a class="match-table__player" data-player-id="${id}"><span class="match-table__player-fullname">${name}</span>
    <span class="match-table__player-flag"><img alt="ARG"></span></a></th>
    <td class="match-table__score-cell js-score-set-1a">${score}</td></tr>`;
const draw = (type, participants) => `<div class="tournament-draw__tab" data-event-type="${type}">
    <div class="js-round-container" data-round-index="0"><h2 class="tournament-draw__round-title">Final</h2>
    <div class="js-match-status js-match-0010-2026-${type}001" data-status="F" data-winner-id="1"><table>${participants}</table></div>
    </div></div>`;

test("the official WTA draw page supplies new qualifying and main brackets without a site release", async t => {
    const source = `<div data-widget="tournament-draw/draw-controller" data-event-id="10" data-event-year="2026">
        ${draw("LS", team(1, "A. Dos", 6, true) + team(2, "B. Uno", 4))}
        ${draw("RS", team(3, "C. Tres", 4) + team(4, "D. Cuatro", 6, true))}</div>`;
    const now = Date.parse("2026-11-08T12:00:00Z");
    const bundle = await build({ bundle: true, format: "esm", platform: "browser", write: false,
        stdin: { resolveDir: import.meta.dirname, contents: `
            import { scheduledWtaDrawSource } from './wta-draw-source.mjs';
            import worker from './worker-source.mjs';
            export default { async fetch(request, env) {
                Date.now = () => ${now};
                if (request.method === 'POST') {
                    await scheduledWtaDrawSource(env, {fetcher: async (url, options) => {
                        const drawRequest = new Request(url, options);
                        if (!drawRequest.url.endsWith('/10/example/2026/draws/')) throw new Error('Wrong official draw URL');
                        if (drawRequest.redirect !== 'manual') throw new Error('The draw request must handle redirects as responses');
                        return new Response(request.body, {headers: {'Content-Type':'text/html'}});
                    }});
                    return new Response(null, {status:204});
                }
                return worker.fetch(request, env);
            } };
        ` } });
    const { mf, db } = await setup(t, bundle.outputFiles[0].text, { bindings: { ...mailBindings, WTARG_WTA_DRAW_SOURCE_ENABLED: "true" } });
    const saveCalendar = (items, time) => db.prepare(`INSERT INTO wta_snapshots(kind,scope,payload_json,fetched_at)
        VALUES('wtarg:calendar_previous','global',?,?) ON CONFLICT(kind,scope) DO UPDATE
        SET payload_json=excluded.payload_json,fetched_at=excluded.fetched_at`)
        .bind(JSON.stringify({ items }), new Date(time).toISOString()).run();
    await saveCalendar([], now - 3600000);
    const refresh = () => mf.dispatchFetch("https://relay.example/", { method: "POST", body: source });
    assert.equal((await refresh()).status, 204);
    assert.equal((await db.prepare("SELECT count(*) AS count FROM wta_snapshots WHERE kind='wtarg:wta_bracket'")
        .first()).count, 0);

    // A replacement calendar can introduce a tournament during the same polling slot.
    await saveCalendar([tournament], now);
    await db.prepare("INSERT INTO wtarg_players(player_key,display_name,name_key,updated_at) VALUES('a','A. Dos','a',?)")
        .bind(new Date(now).toISOString()).run();
    await db.prepare("INSERT INTO wtarg_player_ids(source,source_id,player_key,is_primary) VALUES('wta','1','a',1)").run();
    const post = await refresh();
    assert.equal(post.status, 204, await post.text());
    const menu = await (await mf.dispatchFetch("https://relay.example/wtarg/v1/wta-draws")).json();
    assert.deepEqual(menu.snapshot.tournaments[0].types, ["MDS", "QS"]);
    assert.deepEqual(menu.snapshot.tournaments[0].first_seen_at,
        { MDS: new Date(now).toISOString(), QS: new Date(now).toISOString() });
    const alerts = (await recentSourceAlerts(db)).events;
    assert.deepEqual(alerts.map(event => [event.action, event.type]), [["draw", "MDS"], ["draw", "QS"]]);
    const result = await (await mf.dispatchFetch("https://relay.example/wtarg/v1/draw-results/wta/10/2026/QS")).json();
    assert.equal(result.snapshot.draw.matches[0].score, "64");
    assert.equal(result.snapshot.draw.matches[0].winner_pos, 2);
    assert.equal(result.snapshot.start_date, tournament.startDate);
    const roster = await (await mf.dispatchFetch("https://relay.example/wtarg/v1/wta-schedule")).json();
    assert.deepEqual(roster.snapshot.rosters.map(draw => [draw.type, draw.players.length, draw.complete]),
        [["MDS", 2, true], ["QS", 2, true]]);
    const bracket = await db.prepare("SELECT payload_json FROM wta_snapshots WHERE kind='wtarg:wta_bracket' AND scope='10:2026'")
        .first("payload_json");
    const withByes = JSON.parse(bracket);
    withByes.draws.MDS.draw_size = 4;
    withByes.draws.MDS.byes = [3, 4];
    await db.prepare("UPDATE wta_snapshots SET payload_json=? WHERE kind='wtarg:wta_bracket' AND scope='10:2026'")
        .bind(JSON.stringify(withByes)).run();
    // Use a separate hostname so this read bypasses the cached roster from the first request.
    const resized = await (await mf.dispatchFetch("https://fixture.example/wtarg/v1/wta-schedule")).json();
    assert.equal(resized.snapshot.rosters.find(draw => draw.type === 'MDS').draw_size, 2);
});

test("the WTA catalogue includes a 24-player qualifying draw four days before the new season", async t => {
    const now = Date.parse("2026-12-31T12:00:00Z");
    const event = { ...tournament, year: 2027, startDate: "2027-01-04", endDate: "2027-01-10" };
    const matches = Array.from({ length: 12 }, (_, slot) => ({
        EventID: "0010", EventYear: 2027, DrawLevelType: "Q", DrawMatchType: "S", RoundID: 11,
        MatchID: `RS0${16 + slot}`, MatchState: "U", PlayerIDA: String(2 * slot + 1), PlayerIDB: String(2 * slot + 2),
        PlayerNameFirstA: "Ana", PlayerNameLastA: `A${slot}`, PlayerNameFirstB: "Bea", PlayerNameLastB: `B${slot}`,
        PlayerCountryA: "ARG", PlayerCountryB: "ITA",
    })).reverse();
    const bundle = await build({ bundle: true, format: "esm", platform: "browser", write: false,
        stdin: { resolveDir: import.meta.dirname, contents: `
            import { scheduledWtaDrawSource } from './wta-draw-source.mjs';
            import worker from './worker-source.mjs';
            export default { async fetch(request, env) {
                Date.now = () => ${now};
                if (request.method !== 'POST') return worker.fetch(request, env);
                const data = await request.json();
                await scheduledWtaDrawSource(env, { fetcher: async url => {
                    if (String(url).endsWith('/10/example/2027/draws/')) {
                        return new Response('<html></html>', { headers: { 'Content-Type': 'text/html' } });
                    }
                    if (String(url).endsWith('/10/2027/matches')) return Response.json(data);
                    throw new Error('Unexpected draw request');
                } });
                return new Response(null, {status:204});
            } };` } });
    const { mf, db } = await setup(t, bundle.outputFiles[0].text);
    const later = { ...event, tournamentGroup: { id: 11, name: "Later" }, startDate: "2027-01-05" };
    await db.prepare("INSERT INTO wta_snapshots VALUES('calendar_source','global',?,?,NULL)")
        .bind(JSON.stringify({ items: [event, later] }), new Date(now).toISOString()).run();
    const poll = async rows => {
        const response = await mf.dispatchFetch("https://relay.example/", {
            method: "POST", body: JSON.stringify({ tournament: event, matches: rows }),
        });
        assert.equal(response.status, 204, await response.text());
    };
    await poll(matches.slice(1));
    assert.equal(await db.prepare("SELECT json_extract(payload_json,'$.saved_at') AS saved FROM wta_snapshots " +
        "WHERE kind='wtarg:wta_bracket' AND scope='10:2027'").first("saved"), null);
    await db.prepare("UPDATE wta_snapshots SET fetched_at=? WHERE kind='wtarg:wta_bracket'")
        .bind(new Date(now - 1800000).toISOString()).run();
    await poll(matches);
    await poll(matches);
    const menu = await (await mf.dispatchFetch("https://relay.example/wtarg/v1/wta-draws")).json();
    assert.deepEqual(menu.snapshot.tournaments.map(row => [row.start_date, row.types]), [["2027-01-04", ["QS"]]]);
    const response = await mf.dispatchFetch("https://relay.example/wtarg/v1/draw-results/wta/10/2027/QS");
    const { draw } = (await response.json()).snapshot;
    assert.equal(draw.draw_size, 24);
    assert.equal(draw.num_rounds, 2);
    assert.equal(draw.complete, false);
    assert.deepEqual(draw.players.map(player => Number(player.wta_id)), Array.from({ length: 24 }, (_, i) => i + 1));
    assert.equal(await db.prepare("SELECT count(*) AS count FROM wta_snapshots WHERE kind='wtarg:wta_bracket'")
        .first("count"), 1);
});

test("United Cup resolves WTA standings against the roster when the live feed has no results", async () => {
    const { unitedCupDraw } = await import("./united-cup.mjs");
    const event = { start_date: "2027-01-01", end_date: "2027-01-10" };
    const result = (group, home, away, winner, scores, status = "closed") => {
        const competitors = [{ name: home, id: "sr:1", qualifier: "home" }, { name: away, id: "sr:2", qualifier: "away" }];
        const parent = { type: "parent", id: group, start_time: "2027-01-01T04:00:00Z",
            sport_event_context: { groups: [{ group_name: group }] } };
        const match = { type: "child", parent_id: group, competitors, sport_event_context: { season: { year: "2027" } } };
        const period_scores = scores.map(([home_score, away_score]) => ({ type: "set", home_score, away_score }));
        return [{ sport_event: parent }, { sport_event: match, sport_event_status: {
            status, match_status: "ended", winner_id: competitors[winner].id, period_scores,
        } }];
    };
    const rows = [
        ...result("A", "Vekic, Donna", "Putintseva, Yulia", 1, [[5, 7], [3, 6]]),
        ...result("E", "Chwalińska, Maja", "Bencic, Belinda", 0, [[7, 5], [6, 1]]),
        ...result("A", "Prizmic, Dino", "Shevchenko, Alexander", 0, [[4, 6], [6, 3], [6, 4]]),
        ...result("F", "Sierra, Solana", "Mertens, Elise", 0, [[6, 4]], "live"),
    ];
    const standings = { tournament: { tournamentGroup: { id: 2084 }, year: 2027, startDate: event.start_date },
        standingInfo: [JSON.stringify({ STANDINGS: rows })] };
    const fetcher = async url => url.endsWith("/2084/2027/standings") ? Response.json(standings) :
        new Response(null, { status: 404 });
    const now = Date.parse("2027-01-01T14:00:00Z");
    const draw = await unitedCupDraw(fetcher, event, null, now);
    assert.deepEqual(draw.extra, [
        ["Group A", "317683", "318516", "7-5 6-3", false, event.start_date],
        ["Group E", "325639", "319001", "7-5 6-1", false, event.start_date],
    ]);
    assert.equal(draw.players.find(p => p.wta_id === "325639").name, "Maja Chwalinska");
    standings.standingInfo = ["invalid"];
    assert.deepEqual(await unitedCupDraw(fetcher, event, draw, now), draw);
});

test("United Cup publishes women's singles by group and retains results when the feed goes quiet", async t => {
    const bundle = await build({ bundle: true, format: "esm", platform: "browser", write: false,
        stdin: { resolveDir: import.meta.dirname, contents: `
            import { scheduledWtaDrawSource } from './wta-draw-source.mjs';
            import { getLiveDrawRoute, liveDrawResponse } from './wtarg-live-draws.mjs';
            export default { async fetch(request, env) {
                const url = new URL(request.url);
                if (url.pathname !== '/') return liveDrawResponse(request, env, {}, getLiveDrawRoute(url.pathname));
                const { now, schedule, matches } = await request.json();
                await scheduledWtaDrawSource(env, { now, fetcher: async url => {
                    if (url.endsWith('UnitedCupLiveScores')) return Response.json({LiveMatchesTournamentsOrdered: [
                        {Eventyear:new Date(now).getUTCFullYear(), EventId:9900, EventType:'UC', LiveTeamTieDetails:[{Matches:matches}]}
                    ]});
                    if (url.endsWith('schedule?day=1')) return new Response(schedule, {headers:{'Content-Type':'text/html'}});
                    if (url.includes('unitedcup.com/en/scores/schedule?day=')) return new Response(null, {status:404});
                    throw new Error('Unexpected bracket request');
                } });
                return new Response(null, {status:204});
            } };
        ` } });
    const { mf, db } = await setup(t, bundle.outputFiles[0].text, {
        bindings: { ...mailBindings, WTARG_WTA_DRAW_SOURCE_ENABLED: "true" },
    });
    const date = new Date().toISOString().slice(0, 10);
    let now = Date.parse(date + "T01:00:00Z");
    const cup = { ...tournament, tournamentGroup: { id: 2084, name: "UNITED CUP" }, year: Number(date.slice(0, 4)),
        city: "PERTH + SYDNEY", countryCode: "AUS", level: "WTA 500", startDate: date, endDate: date };
    await db.prepare("INSERT INTO wta_snapshots VALUES('calendar_source','global',?,?,NULL)")
        .bind(JSON.stringify({ items: [cup] }), new Date(now).toISOString()).run();
    const row = (id, name, country) => `<div class="player-info"><div class="country"><img src="/flags/${country}.svg"></div>
        <div class="names"><a href="/en/players/${id}"><span>${name}</span></a></div></div>`;
    const women = row("318516", "Donna Vekic", "cro") + row("317683", "Yulia Putintseva", "kaz");
    const schedule = `<div class="atp_uc-scheduled" data-matchdate="${date}"><div class="match-group">
        <div class="match-group-header"><div class="status"><span>Perth - Group A</span></div></div>
        <div class="match-item"><div class="match-info"><a href="/singles/p0hw/s0h2">H2H</a></div>${women}</div>
        <div class="match-item"><div class="match-info"><a href="/singles/318516/317683">H2H</a></div>${women}</div>
        <div class="match-item">${women}</div></div></div>`;
    const refresh = async (schedule, matches = []) => {
        const response = await mf.dispatchFetch("https://relay.example/", {
            method: "POST", body: JSON.stringify({ now, schedule, matches }),
        });
        assert.equal(response.status, 204, await response.text());
        now += 1800000;
        const result = await mf.dispatchFetch(`https://relay.example/wtarg/v1/draw-results/wta/2084/${cup.year}/MDS`);
        return (await result.json()).snapshot.draw;
    };
    assert.deepEqual((await refresh(schedule)).extra, [["Group A", "318516", "317683", "", false, date]]);
    const side = (id, country, name, scores) => ({ IsWTAPlayer: true,
        Player: { PlayerId: id, PlayerCountry: country, PlayerLastName: name },
        SetScores: scores.map(SetScore => ({ SetScore })) });
    const match = { RoundName: "Round Robin", PlayerTeam: side("318516", "CRO", "Vekic", [6, 2]),
        OpponentTeam: side("317683", "KAZ", "Putintseva", [7, 4]) };
    match.PlayerTeam.SetScores[0].TieBreakScore = 3;
    const active = await refresh(schedule, [{ ...match, MatchStatus: "P" }]);
    assert.deepEqual(active.extra[0].slice(1, 5), ["318516", "317683", "6-7(3) 2-4", true]);
    const history = () => db.prepare("SELECT payload_json,fetched_at FROM wta_snapshots WHERE kind=? AND scope=?")
        .bind("wtarg:live_history", date + ":wta:2084").first();
    assert.equal(await history(), null);
    const finished = await refresh(schedule, [{ ...match, MatchStatus: "F", WinningPlayerId: "317683", ExtendedMessage: "Retired" }]);
    assert.deepEqual(finished.extra[0].slice(1, 5), ["317683", "318516", "7-6(3) 4-2 RET", false]);
    const saved = await history();
    const rows = JSON.parse(saved.payload_json);
    assert.equal(rows.length, 1);
    assert.deepEqual([rows[0]._winnerId, rows[0]._loserId, rows[0].ROUND, rows[0].DATE, rows[0].SCORE],
        ["317683", "318516", "Round Robin", date, "7-6(3) 4-2 ret."]);
    assert.deepEqual(await refresh("Unavailable"), finished);
    assert.deepEqual(await history(), saved);
    const quarters = schedule.replace("Perth - Group A", "Perth").replace(
        '<div class="match-info"><a href="/singles/318516', '<div class="match-info"><span class="round">QF</span><a href="/singles/318516');
    await refresh(quarters, [{ ...match, MatchStatus: "F", WinningPlayerId: "317683", RoundName: "Quarter-finals" }]);
    const both = JSON.parse((await history()).payload_json);
    assert.deepEqual(both.map(row => row.ROUND).sort(), ["Quarter-finals", "Round Robin"]);
    assert.equal(new Set(both.map(row => row._matchId)).size, 2);
    assert.deepEqual((await recentSourceAlerts(db)).events, []);
});

test("WTA draw failures require a retry, preserve a good draw and reset after recovery", async t => {
    const bundle = await build({ bundle: true, format: "esm", platform: "browser", write: false,
        stdin: { resolveDir: import.meta.dirname, contents: `
            import { scheduledWtaDrawSource } from './wta-draw-source.mjs';
            export default { async fetch(request, env) {
                const now = Number(request.headers.get("time"));
                const status = Number(request.headers.get("status"));
                await scheduledWtaDrawSource(env, { now, fetcher: async () => new Response(request.body, {
                    status, headers: { "Content-Type": "text/html" },
                }) });
                return new Response(null, {status:204});
            } };
        ` } });
    const { mf, db } = await setup(t, bundle.outputFiles[0].text, {
        bindings: { ...mailBindings, WTARG_WTA_DRAW_SOURCE_ENABLED: "true" },
    });
    const source = `<div data-widget="tournament-draw/draw-controller" data-event-id="10" data-event-year="2026">
        ${draw("LS", team(1, "A. Dos", 4, true) + team(2, "B. Uno", 2))}
        ${draw("RS", team(3, "C. Tres", 4) + team(4, "D. Cuatro", 6, true))}</div>`;
    let time = Date.parse("2026-11-08T12:00:00Z");
    await db.prepare("INSERT INTO wta_snapshots VALUES('calendar_source','global',?,?,NULL)")
        .bind(JSON.stringify({ items: [tournament] }), new Date(time).toISOString()).run();
    const refresh = async (status, body = "") => {
        const response = await mf.dispatchFetch("https://relay.example/", {
            method: "POST", headers: { time: String(time), status: String(status) }, body,
        });
        assert.equal(response.status, 204, await response.text());
        time += 1800000;
    };
    const events = async action => (await recentSourceAlerts(db)).events.filter(event => event.action === action);
    await refresh(503);
    await refresh(503);
    assert.deepEqual(await events("wta-draw-failure"), []);
    time = Date.parse("2026-11-09T12:00:00Z");
    await refresh(200, source.replaceAll('data-status="F"', 'data-status="P"'));
    const saved = async () => JSON.parse(await db.prepare("SELECT payload_json FROM wta_snapshots " +
        "WHERE kind='wtarg:wta_bracket'").first("payload_json"));
    const previous = await saved();
    await refresh(503);
    assert.deepEqual(await events("wta-draw-failure"), []);
    await refresh(200, "<html>Unavailable</html>");
    await refresh(503);
    const failures = await events("wta-draw-failure");
    assert.deepEqual(failures.map(event => event.type), ["MDS", "QS"]);
    assert.equal(failures[0].last_failure_at, new Date(time - 1800000).toISOString());
    assert.deepEqual((await saved()).draws, previous.draws);
    assert.equal((await saved()).saved_at, previous.saved_at);
    await refresh(200, source.replaceAll('data-status="F"', 'data-status="P"'));
    assert.equal((await saved()).refresh_failures, undefined);
    await refresh(503);
    await refresh(200, source);
    assert.equal((await events("wta-draw-failure")).length, 2);
    assert.deepEqual((await events("invalid-draw-score")).map(row => [row.type, row.score]), [["MDS", "42"]]);
});

test("the live WTA singles bracket uses archived scores only for the two players in each match", async t => {
    t.mock.method(Date, "now", () => Date.parse("2026-11-09T18:00:00Z"));
    const savedAt = "2026-11-08T12:00:00Z", archiveAt = "2026-11-09T17:00:00Z";
    const players = ["A. Dos", "B. Uno", "C. Tres", "D. Cuatro"].map((name, index) => ({
        pos: index + 1, name, wta_id: String(20 + index),
    }));
    const bracket = { start_date: tournament.startDate, end_date: tournament.endDate, saved_at: savedAt,
        draws: { MDS: { players, byes: [], draw_size: 4, num_rounds: 2, complete: false,
            matches: [{ round: 1, match_num: 0, winner_pos: 1, winner_name: players[0].name, score: "60 00" }] } } };
    const match = (id, a, b, winner = "2") => ({ MatchID: id, MatchState: "F", DrawLevelType: "M", DrawMatchType: "S",
        RoundID: id === "LS001" ? "F" : "S", LastUpdated: archiveAt, Winner: winner,
        PlayerIDA: String(a), PlayerIDB: String(b), PlayerNameLastA: "Full A", PlayerNameLastB: "Full B",
        ScoreSet1A: 6, ScoreSet1B: winner === "4" ? 0 : 4,
        ...(winner === "4" ? { ScoreSet2A: 0, ScoreSet2B: 0 } : {}) });
    const matches = [match("LS001", 20, 23), match("LS002", 20, 21, "4"), match("LS003", 22, 23)];
    const db = { prepare() { return { bind(key) {
        if (key === "wtarg:wta_bracket") return { all: async () => ({ results: [{ payload_json: JSON.stringify(bracket) }] }) };
        assert.equal(key, "10:2026");
        return { first: async () => ({ fetched_at: archiveAt, payload_json: JSON.stringify({ tournament, matches }) }) };
    } }; } };
    const request = () => read("draw-results/wta/10/2026/MDS", { ENTRY_LISTS_DB: db, WTARG_WTA_DRAW_SOURCE_ENABLED: "true" });
    const snapshot = await request();
    assert.equal(snapshot.fetched_at, archiveAt);
    assert.deepEqual(snapshot.draw.matches.map(({ winner_pos, score }) => [winner_pos, score]), [[1, "60 00 RET"], [3, "64"]]);
    assert.equal(snapshot.draw.complete, false);

    matches[0].PlayerIDB = "22";
    const complete = await request();
    assert.deepEqual(complete.draw.matches.at(-1), { round: 2, match_num: 0, winner_pos: 1, winner_name: "A. Dos", score: "64" });
    assert.equal(complete.draw.complete, true);
});

test("the WTN roster request can use an ended WTA singles draw with every opening position", async t => {
    t.mock.method(Date, "now", () => Date.parse("2026-11-18T18:00:00Z"));
    const match = (id, level, round, a, b) => ({ MatchID: id, MatchState: "F", DrawLevelType: level,
        DrawMatchType: "S", RoundID: round, PlayerIDA: a, PlayerIDB: b,
        PlayerNameFirstA: "Ana", PlayerNameFirstB: "Bea", PlayerNameLastA: `Player ${a}`,
        PlayerNameLastB: `Player ${b}`, PlayerCountryA: "ARG", PlayerCountryB: "ITA" });
    const matches = [match("LS001", "M", "F", 20, 23), match("LS002", "M", "1", 20, 21),
        match("LS003", "M", "1", 22, 23), match("RS002", "Q", "1", 30, 31), match("RS003", "Q", "1", 32, 33)];
    const archive = { tournament: { ...tournament, singlesDrawSize: 4 }, matches };
    const db = { prepare() { return { bind(key) {
        if (key === "wtarg:wta_bracket") return { all: async () => ({ results: [] }) };
        assert.equal(key, "10:2026");
        return { first: async () => ({ fetched_at: "2026-11-16T10:00:00Z", payload_json: JSON.stringify(archive) }) };
    } }; } };
    const env = { ENTRY_LISTS_DB: db, WTARG_WTA_DRAW_SOURCE_ENABLED: "true" };
    const path = "draw-results/wta/10/2026/";
    assert.equal(await read(path + "MDS", env), null);
    assert.equal(await read(path + "MDD?roster=1", env), null);
    const main = await read(path + "MDS?roster=1", env);
    const qualifying = await read(path + "QS?roster=1", env);
    assert.equal(main.start_date, tournament.startDate);
    assert.deepEqual(main.draw.players.map(player => [player.pos, player.wta_id]), [[1, "20"], [2, "21"], [3, "22"], [4, "23"]]);
    assert.deepEqual(qualifying.draw.players.map(player => player.wta_id), ["30", "31", "32", "33"]);
    matches[4].PlayerIDB = 31;
    assert.equal(await read(path + "QS?roster=1", env), null);
    matches.splice(2, 1);
    assert.equal(await read(path + "MDS?roster=1", env), null);
});

test("the BJK Cup job waits for April or November and publishes verified ties once per Madrid day", async t => {
    const { env, db } = await setup(t);
    Object.assign(env, mailBindings, { WTARG_BJKC_SOURCE_ENABLED: "true" });
    const id = "b8f2f667-14a0-4a0c-acfb-26056799af35", match = "0709266e-00e4-46ff-81b7-8168495a307b";
    const previous = "0709266e-00e4-46ff-81b7-8168495a307c";
    const key = "W-FC-2026-ARG-JPN";
    await db.prepare(`INSERT INTO wtarg_tournaments(tournament_key,source,name,updated_at)
        VALUES(?,'bjkc','Qualifiers','2026-11-21')`).bind(key).run();
    await db.prepare(`INSERT INTO wtarg_matches(source,source_match_key,tournament_key,played_on,payload_json,updated_at)
        VALUES('bjkc',?,?,'2026-11-21',?,'2026-11-21')`)
        .bind(previous, key, JSON.stringify({ tournamentId: key, matchId: previous })).run();
    const side = (id, name, country, score) => ({ id, sideSets: [{ setNumber: 1, setScore: score }],
        sidePlayer: [{ player: { _admin_name: name, person: { lastName: name, country: { ISOcode: country } } } }] });
    const singles = { id: match, winnerSideId: "arg", dateStartLocal: "2026-11-21", actualStartDate: "2026-11-21T02:00:00Z",
        sides: [side("arg", "Ana", "ARG", 6), side("jpn", "Bea", "JPN", 4)] };
    const doubles = { ...singles, id: "0709266e-00e4-46ff-81b7-8168495a307d",
        sides: singles.sides.map(team => ({ ...team, sidePlayer: [...team.sidePlayer, ...team.sidePlayer] })) };
    const matches = [singles, { ...singles, id: previous }, doubles, { ...singles, winnerSideId: null }];
    const fetcher = async url => url.pathname.includes("wcotDrawsModeled") ? Response.json({ data: [{ events: [
        { name: "Qualifiers", draws: [{ content: JSON.stringify([{ ties: [{ id, homeNation: { nationISO: "ARG" },
            awayNation: { nationISO: "JPN", nation: "Japan" } }] }]) }] },
    ] }] }) : Response.json({ data: { tie: { id, _name: key, endDate: "2026-11-22T23:59:59Z", matches } } });
    const run = (time, fetch) => scheduledBjkcSource(env, { now: Date.parse(time), fetcher: fetch });
    await run("2026-09-06T00:00:00Z", () => assert.fail("Outside the two collection months"));
    await run("2026-11-22T12:00:00Z", fetcher);
    assert.equal(await read("bjkc-results", env), null);
    assert.deepEqual((await recentSourceAlerts(db)).events, []);
    await run("2026-11-22T12:01:00Z", fetcher);
    const published = await read("bjkc-results", env);
    assert.equal(published.ties[0].matches[0].date, "2026-11-21");
    assert.equal(published.ties[0].matches[0].score, "6-4");
    assert.equal(published.ties[0].matches.length, 3);
    const first = (await recentSourceAlerts(db)).events;
    assert.deepEqual(first, [{ action: "bjkc-result", key, year: "2026", match_id: match,
        text: "Argentina vs Japan (2026-11-21) — Ana def. Bea 6-4" }]);
    await run("2026-11-22T20:00:00Z", () => assert.fail("Already completed this Madrid day"));
    await run("2026-11-23T12:00:00Z", async () => blocked());
    assert.deepEqual(await read("bjkc-results", env), published);
    assert.deepEqual((await recentSourceAlerts(db)).events, first);
    singles.sides[1].sideSets[0].setScore = 3;
    await run("2026-11-24T12:00:00Z", fetcher);
    await run("2026-11-24T12:01:00Z", fetcher);
    assert.equal((await read("bjkc-results", env)).ties[0].matches[0].score, "6-3");
    assert.deepEqual((await recentSourceAlerts(db)).events, first);
    matches.push({ ...singles, winnerSideId: "jpn", id: "0709266e-00e4-46ff-81b7-8168495a307e",
        sides: [side("arg", "Ana", "ARG", 4), side("jpn", "Bea", "JPN", 6)] });
    await run("2026-11-25T12:00:00Z", fetcher);
    await run("2026-11-25T12:01:00Z", fetcher);
    const { events } = await recentSourceAlerts(db);
    assert.equal(events.length, 2);
    assert.match(events[1].text, /Bea def. Ana 6-4/);
});

test("the ITF profile pilot reads singles in its Madrid slots and keeps failed attempts out of the import", async t => {
    const { db, env } = await setup(t);
    Object.assign(env, mailBindings);
    env.WTARG_ITF_PROFILES_ENABLED = "true";
    env.WTARG_COLLECTOR_TOKEN = "test-profile-collector-secret-32-characters";
    await db.prepare("INSERT INTO wtarg_tournaments(tournament_key,source,name,updated_at) VALUES('t','itf','W15 Test','2026-11-20')").run();
    for (const [index, discipline] of [[1, "D"], [2, "S"], [3, "S"], [4, "S"]]) {
        const key = String(index);
        await db.prepare("INSERT INTO wtarg_players(player_key,display_name,name_key,country,updated_at) VALUES(?,?,?,'ARG','2026-11-20')")
            .bind(key, `Player ${index}`, `PLAYER ${index}`).run();
        await db.prepare("INSERT INTO wtarg_player_ids(source,source_id,player_key,is_primary) VALUES('itf',?,?,1)")
            .bind(`80000000${index}`, key).run();
        await db.prepare(`INSERT INTO wtarg_matches(source,source_match_key,tournament_key,played_on,discipline,updated_at)
            VALUES('itf',?,'t','2026-11-20',?,'2026-11-20')`).bind(key, discipline).run();
        await db.prepare(`INSERT INTO wtarg_match_participants(source,source_match_key,side,position,player_key,name,country)
            VALUES('itf',?,0,1,?,?,'ARG')`).bind(key, key, `Player ${index}`).run();
    }
    const attempts = [];
    const run = (time, fetcher) => scheduledItfProfiles(env, { now: Date.parse(time), fetcher, attempts });
    await run("2026-11-21T00:59:00Z", () => assert.fail("Before the Madrid slot"));
    await run("2026-11-21T01:00:00Z", async url => {
        assert.equal(url.searchParams.get("playerId"), "800000002");
        return Response.json({ playerId: 800000002, FullName: "Player Two", birthYear: 2005,
            playHand: "R", backHandStyle: "2H" });
    });
    await run("2026-11-21T01:01:00Z", () => assert.fail("Between the Madrid pilot slots"));
    await run("2026-11-21T01:30:00Z", async url => {
        assert.equal(url.searchParams.get("playerId"), "800000003");
        return new Response("<title>World Tennis private-value</title><body>private-value</body>", {
            headers: { "Content-Type": "text/html; charset=utf-8", "CF-Ray": "0123456789abcdef-MAD",
                "Set-Cookie": "private-value" },
        });
    });
    await run("2026-11-21T01:31:00Z", () => assert.fail("After the Madrid pilot slots"));
    const { events: blocks } = await recentSourceAlerts(db);
    assert.equal(blocks.length, 1);
    assert.equal(blocks[0].operation, "player profile");
    assert.equal(blocks[0].status, 200);
    assert.equal(blocks[0].reason, "unexpected_html");
    assert.equal(blocks[0].observed_at, attempts.at(-1).timestamp);
    assert.equal(attempts.at(-1).content_type, "text/html");
    assert.equal(attempts.at(-1).html_page, "tennis_site");
    assert.match(blocks[0].text, /800000003.*HTTP 200.*cause is unknown.*GetHeadToHeadPlayerDetails/);
    assert.match(blocks[0].text, /Cloudflare Ray ID 0123456789abcdef-MAD/);
    assert.doesNotMatch(JSON.stringify({ attempts, blocks }), /private-value/);
    await db.prepare("INSERT INTO wtarg_source_state(source,scope,payload_json) VALUES('itf_player_details',?,?)")
        .bind("800000004", JSON.stringify({ profile: { displayName: "Saved Four", birthYear: "2001",
            playHand: "L", backHandStyle: "2H" } })).run();
    const sessions = [];
    let result = { status: 200, contentType: "text/html", challenge: "challenge", ray: "fedcba9876543210-LAX",
        sample: "<html>private-value</html>" };
    const browser = {
        async script(code, options) {
            assert.equal(options.library, "playwright");
            assert.match(code, /https:\/\/www\.world\.tennis\/en\/players\//);
            assert.match(code, /\/PlayerApi\/GetHeadToHeadPlayerDetails\?circuitCode=WT&playerId=800000004/);
            return Response.json({ result }, { headers: { "cf-browser-session-id": "profile" } });
        },
        async closeSession(id) { sessions.push(id); },
    };
    env.ITF_BROWSER = browser;
    await run("2026-11-22T01:00:00Z", () => assert.fail("Use the hosted browser for the saved profile"));
    const verification = (await recentSourceAlerts(db)).events.at(-1);
    assert.equal(verification.reason, "browser_challenge");
    assert.equal(verification.profile_check, "comparison");
    assert.match(verification.text, /browser challenge.*saved profile.*via browser.*fedcba9876543210-LAX/);
    assert.doesNotMatch(JSON.stringify([attempts.at(-1), verification]), /private-value/);
    await run("2026-11-22T01:30:00Z", () => assert.fail("Respect the profile cooldown"));
    assert.deepEqual(sessions, ["profile"]);
    // The failed lookup takes priority over a comparison when both are due again.
    delete env.ITF_BROWSER;
    await run("2026-11-23T01:00:00Z", async url => {
        assert.equal(url.searchParams.get("playerId"), "800000003");
        return Response.json({ playerId: 800000003, FullName: "Player Three" });
    });
    env.ITF_BROWSER = browser;
    result = { status: 200, contentType: "application/json", data: { playerId: 800000004, FullName: "Player Four",
        birthYear: 2001, playHand: "L", backHandStyle: "2H" } };
    await run("2026-11-23T01:30:00Z", () => assert.fail("Use the hosted browser for the saved profile"));
    assert.deepEqual(sessions, ["profile", "profile"]);
    assert.equal(attempts.at(-1).transport, "browser");
    assert.equal(attempts.at(-1).outcome, "http_success");
    assert.deepEqual(attempts.at(-1).parameters, { circuitCode: "WT", playerId: "800000004" });
    assert.equal((await recentSourceAlerts(db)).events.length, 2);
    const comparison = await db.prepare("SELECT payload_json FROM wta_snapshots WHERE kind=? AND scope=?")
        .bind("wtarg:itf_profile", "800000004").first("payload_json");
    assert.deepEqual(JSON.parse(comparison), { comparison: { birthYear: true, playHand: true, backHandStyle: true } });
    assert.deepEqual((await read("itf-profiles", env)).profiles,
        { "800000002": { year: 2005, name: "Player Two", playHand: "R", backHandStyle: "2H" },
            "800000004": { year: 2001, name: "Saved Four", playHand: "L", backHandStyle: "2H" } });
    const url = "https://relay.example/wtarg/internal/v1/itf-player-details";
    assert.equal((await worker.fetch(new Request(url), env)).status, 401);
    const headers = { Authorization: `Bearer ${env.WTARG_COLLECTOR_TOKEN}` };
    const response = await worker.fetch(new Request(url, { headers }), env);
    assert.equal(response.status, 200);
    assert.deepEqual(await response.json(), { profiles: [{ playerId: "800000002", displayName: "Player Two",
        birthYear: 2005, playHand: "R", backHandStyle: "2H" }] });
});
