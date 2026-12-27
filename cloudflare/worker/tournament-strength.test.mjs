import assert from "node:assert/strict";
import { readFile } from "node:fs/promises";
import test from "node:test";
import { Miniflare } from "miniflare";
import { calculateTournamentStrength, calculateWtnTournamentScore } from "./tournament-strength.mjs";
import { scheduledRankingStrength } from "./tournament-strength-store.mjs";
import { scheduledWtnScores } from "./wtn-scores.mjs";
import { recentSourceAlerts } from "./update-email.mjs";
import { wtargDataResponse } from "./wtarg-store.mjs";

const week = "2026-11-02";
const names = Array.from({ length: 22 }, (_, index) => `Player ${index + 1}`);
const edition = { name: "Example", level: "WTA 125", startDate: week };
const match = (draw, a, b) => ({ DrawMatchType: "S", DrawLevelType: draw, MatchState: "F",
    PlayerNameLastA: a, PlayerNameLastB: b });

test("a main draw needs the verified names, including a late replacement", () => {
    const roster = [...names.slice(0, -1), "Late replacement"];
    const matches = names.filter((_, position) => position % 2 === 0)
        .map((name, index) => match("M", name, names[index * 2 + 1]));
    const args = { edition, draw: "MD", today: "2026-11-04", officialRoster: roster, entries: null,
        rankingWeeks: { [week]: roster.map((name, index) => ({ name, rank: index + 1 })) } };
    assert.equal(calculateTournamentStrength({ ...args, matches: matches.slice(0, -1) }).status, "pending");
    const final = { ...match("M", names[0], names[1]), RoundID: "F" };
    assert.equal(calculateTournamentStrength({ ...args, matches: [...matches, final] }).status, "pending");
    matches[matches.length - 1] = match("M", names.at(-2), roster.at(-1));
    assert.equal(calculateTournamentStrength({ ...args, matches }).status, "pending", "the final must be recorded");
    const complete = calculateTournamentStrength({ ...args, matches: [...matches, final] });
    assert.equal(complete.status, "complete");
    assert.equal(complete.playerCount, 22);
    assert.equal(complete.wtn_gm, null, "missing edition entries cannot become a published WTN score");
});

test("qualifying uses the prior ranking and retains the current missing-WTN rule", () => {
    const args = { edition, draw: "Q", matches: [match("Q", "Ana Pérez", "Bea Dos")],
        officialRoster: ["Ana Pérez", "Bea Dos"], entries: [{ type: "QUAL", name: "Ana Perez", wtn: 10 }],
        rankingWeeks: { "2026-10-26": [{ name: "Ana Perez", rank: 100 }], [week]: [{ name: "Ana Perez", rank: 10 }] } };
    assert.equal(calculateTournamentStrength({ ...args, today: week }).status, "pending");
    const score = calculateTournamentStrength({ ...args, today: "2026-11-03" });
    assert.equal(score.rankingWeek, "2026-10-26");
    assert.deepEqual(score.rankings, [100, 2000]);
    assert.equal(score.wtnPlayerCount, 1);
    assert.equal(score.wtn_hm, 10);
    assert.equal(score.wtn_gm, 17.3);
});

test("the scheduled job saves verified Slam draws and publishes them without a site release", async t => {
    const worker = new Miniflare({ modules: true, script: "export default {}", compatibilityDate: "2026-07-30",
        d1Databases: { ENTRY_LISTS_DB: "ranking-strength" } });
    t.after(() => worker.dispose());
    const db = await worker.getD1Database("ENTRY_LISTS_DB");
    for (const name of ["shared-schema.sql", "../schema.sql"]) {
        const sql = await readFile(new URL(name, import.meta.url), "utf8");
        for (const statement of sql.replace(/^--.*$/gm, "").split(";").filter(part => part.trim())) {
            await db.prepare(statement).run();
        }
    }
    const players = Array.from({ length: 128 }, (_, index) => ({ id: String(index + 1), name: `Player ${index + 1}`, rank: index + 1 }));
    const draw = code => Array.from({ length: 64 }, (_, index) => ({
        ...match(code, players[index * 2].name, players[index * 2 + 1].name),
        MatchID: `${code}${index}`, PlayerIDA: players[index * 2].id, PlayerIDB: players[index * 2 + 1].id,
        RoundID: code === "M" && index === 63 ? "F" : "1",
    }));
    const matches = [...draw("M"), ...draw("Q")];
    const event = { tournamentGroup: { id: 901, name: "Australian Open" }, year: 2026, level: "Grand Slam",
        startDate: week, endDate: "2026-11-15", countryCode: "AUS", singlesDrawSize: 128 };
    const time = "2026-11-16T08:07:00.000Z";
    const put = (kind, scope, data) => db.prepare("INSERT INTO wta_snapshots(kind,scope,payload_json,fetched_at) VALUES (?,?,?,?)")
        .bind(kind, scope, JSON.stringify(data), time).run();
    await put("calendar_source", "global", { items: [event] });
    await put("wta_singles_archive", "901:2026", { tournament: event, matches });
    for (const date of [week, "2026-10-26"]) await put("wtarg:wta_ranking_week", date, { date, rows: players });
    const env = { ENTRY_LISTS_DB: db, WTARG_RANKING_STRENGTH_ENABLED: "true" };
    const options = { now: Date.parse(time), ioFactory: () => { throw new Error("The saved matches should suffice."); } };
    assert.equal(await scheduledRankingStrength(env, options), true);
    assert.equal(await scheduledRankingStrength(env, options), true);
    assert.equal(await scheduledRankingStrength(env, options), false);

    const response = await wtargDataResponse(new Request("https://local.test/wtarg/v1/ranking-strength/2026"), env);
    const { snapshot } = await response.json();
    assert.deepEqual(snapshot.rows.map(({ draw, playerCount, rankingWeek }) => [draw, playerCount, rankingWeek]),
        [["MD", 128, week], ["Q", 128, "2026-10-26"]]);
    assert.deepEqual(snapshot.rows.map(score => score.rankings), [players.map(player => player.rank),
        players.map(player => player.rank)]);
});

test("WTN coverage excludes empty slots and separates recorded values from estimates", () => {
    assert.deepEqual(calculateWtnTournamentScore([10, null], 0), {
        wtn_gm: 17.3205, playerCount: 2, wtnPlayerCount: 1, unfilledPositions: 0, status: "pending",
    });
    assert.equal(calculateWtnTournamentScore([10, 12], 1).wtn_gm, null);
    assert.equal(calculateWtnTournamentScore([10, 12], 0).status, "complete");
    assert.equal(calculateWtnTournamentScore([10, 41], 0), null);
});

test("the Worker scores saved singles rosters without requesting profiles or overwriting frozen scores", async t => {
    const worker = new Miniflare({ modules: true, script: "export default {}", compatibilityDate: "2026-07-30",
        d1Databases: { ENTRY_LISTS_DB: "wtn-scores" } });
    t.after(() => worker.dispose());
    const db = await worker.getD1Database("ENTRY_LISTS_DB");
    for (const name of ["shared-schema.sql", "../schema.sql"]) {
        const sql = await readFile(new URL(name, import.meta.url), "utf8");
        for (const statement of sql.replace(/^--.*$/gm, "").split(";").filter(part => part.trim())) {
            await db.prepare(statement).run();
        }
    }
    const key = "itf:w-itf-arg-2026-001";
    const eventKey = "w-itf-arg-2026-001";
    const times = { now: Date.parse("2026-11-05T10:07:00.000Z") };
    await db.prepare(`INSERT INTO wtarg_tournaments(tournament_key,source,name,start_date,category,updated_at)
        VALUES (?,'itf','Test Event',?,'W35',?)`).bind(key, week, week).run();
    await db.prepare("INSERT INTO wtarg_tournament_sources(source,source_event_key,tournament_key) VALUES('itf',?,?)")
        .bind(eventKey, key).run();
    const draw = { draw_size: 8, players: Array.from({ length: 7 }, (_, index) => ({ pos: index + 1 })), byes: [8] };
    await db.prepare(`INSERT INTO wtarg_draws(tournament_key,draw_code,version,status,roster_hash,payload_json)
        VALUES (?,'MDS',1,'active','roster',?)`).bind(key, JSON.stringify({ draw })).run();
    for (const { pos } of draw.players) {
        await db.prepare(`INSERT INTO wtarg_draw_wtn(tournament_key,draw_code,roster_hash,row_key,source_player_id,name)
            VALUES (?,'MDS','roster',?,?,?)`).bind(key, `slot:${pos}`, String(pos), `Player ${pos}`).run();
    }
    const previousKey = "itf:w-itf-arg-2026-000";
    await db.prepare(`INSERT INTO wtarg_tournaments(tournament_key,source,name,start_date,category,updated_at)
        VALUES (?,'itf','Previous event','2026-10-26','W35',?)`).bind(previousKey, week).run();
    await db.prepare(`INSERT INTO wtarg_draw_wtn(tournament_key,draw_code,roster_hash,row_key,source_player_id,name)
        VALUES (?,'QS','prior','slot:1','3','Player 3')`).bind(previousKey).run();
    // A published next-week qualifying draw makes player 4 due while the current week is still open.
    const nextKey = "itf:w-itf-arg-2026-002";
    await db.prepare(`INSERT INTO wtarg_tournaments(tournament_key,source,name,start_date,category,updated_at)
        VALUES (?,'itf','Upcoming event','2026-11-09','W35',?)`).bind(nextKey, week).run();
    await db.prepare(`INSERT INTO wtarg_draw_wtn(tournament_key,draw_code,roster_hash,row_key,source_player_id,name)
        VALUES (?,'QS','next','slot:1','4','Player 4')`).bind(nextKey).run();
    await db.prepare(`INSERT INTO wtarg_player_wtn(source,source_player_id,value,observed_on)
        VALUES('itf','1',10,'2026-10-01'),('itf','3',14,'2026-10-01'),('itf','4',15.92,'2026-10-09')`).run();
    const entries = { players: [
        { player_id: "1", type: "MAIN", wtn: "19" },
        { player_id: "2", type: "QUAL", wtn: "13" },
        { player_id: "3", type: "QUAL", wtn: "12" },
        { player_id: "4", type: "MAIN", wtn: "-" },
    ] };
    await db.prepare(`INSERT INTO wta_snapshots(kind,scope,payload_json,fetched_at)
        VALUES('wtarg:itf_entries_live',?,?,?)`).bind(eventKey, JSON.stringify(entries), week).run();
    const env = { ENTRY_LISTS_DB: db, WTARG_WTN_SCORES_ENABLED: "true",
        WTARG_GMAIL_SENDER: "sender@example.test", WTARG_ALERT_RECIPIENT: "alerts@example.test",
        WTARG_GMAIL_CLIENT_ID: "client", WTARG_GMAIL_CLIENT_SECRET: "secret", WTARG_GMAIL_REFRESH_TOKEN: "refresh" };
    await db.prepare("INSERT INTO wta_snapshots(kind,scope,payload_json,fetched_at) VALUES('wtarg:delta_journal','job:0','{}',?)")
        .bind(week).run();
    assert.equal(await scheduledWtnScores(env, times), false);
    assert.deepEqual((await recentSourceAlerts(db)).events, []);
    await db.prepare("DELETE FROM wta_snapshots WHERE kind='wtarg:delta_journal'").run();
    assert.equal(await scheduledWtnScores(env, times), true);
    assert.equal(await scheduledWtnScores(env, times), false);
    const result = await wtargDataResponse(new Request("https://local.test/wtarg/v1/wtn-scores/2026"), env);
    const [{ gm, playerCount, wtnPlayerCount, drawSize }] = (await result.json()).snapshot.rows;
    assert.equal(gm, calculateWtnTournamentScore([10, 13, ...Array(5).fill(null)], 0).wtn_gm);
    assert.deepEqual([playerCount, wtnPlayerCount, drawSize], [7, 2, 8]);
    assert.deepEqual((await recentSourceAlerts(db)).events, []);
    assert.equal(await db.prepare("SELECT count(*) AS total FROM wta_snapshots WHERE kind='wtarg:update_email_pending'")
        .first("total"), 0);
    await db.prepare("DELETE FROM wtarg_player_wtn WHERE source='itf' AND source_player_id='1'").run();
    await db.prepare("DELETE FROM wta_snapshots WHERE kind='wtarg:itf_entries_live'").run();
    assert.equal(await scheduledWtnScores(env, { now: times.now + 12 * 3600000 }), false);
    const saved = await wtargDataResponse(new Request("https://local.test/wtarg/v1/wtn-scores/2026"), env);
    assert.equal((await saved.json()).snapshot.rows[0].gm, gm);
    await db.prepare(`UPDATE wtarg_draw_wtn SET value=15,observed_on=?,status='observed'
        WHERE tournament_key=? AND row_key IN ('slot:1','slot:2')`).bind(week, key).run();
    assert.equal(await scheduledWtnScores(env, { now: times.now + 18 * 3600000 }), true);
    assert.deepEqual((await recentSourceAlerts(db)).events, []);
    await db.prepare(`INSERT INTO wtarg_tournament_metrics(tournament_key,draw_code,metric,version,status,value,
        expected_count,covered_count,frozen,roster_hash,formula_version)
        VALUES (?,'MDS','wtn_gm',1,'complete',20,7,7,1,'roster','reviewed')`).bind(key).run();
    assert.equal(await scheduledWtnScores(env, { now: times.now + 24 * 3600000 }), false);

    const wtaKey = "wta:123:2026";
    const wtaSource = "https://www.wtatennis.com/tournaments/123/test/2026/player-list";
    await db.prepare(`INSERT INTO wtarg_tournaments(tournament_key,source,name,start_date,category,updated_at)
        VALUES (?,'wta','WTA Event',?,'WTA 125',?)`).bind(wtaKey, week, week).run();
    await db.prepare("INSERT INTO wtarg_tournament_sources(source,source_event_key,tournament_key) VALUES('wta',?,?)")
        .bind(wtaSource, wtaKey).run();
    for (const [tournament, code, size, wtn] of [[key, "QS", 8, 24], [wtaKey, "MDS", 8, 20], [wtaKey, "QS", 4, 12]]) {
        const roster = { draw_size: size, players: draw.players.slice(0, size - 1), byes: [size] };
        await db.prepare(`INSERT INTO wtarg_draws(tournament_key,draw_code,version,status,roster_hash,payload_json)
            VALUES (?,?,1,'active','roster',?)`).bind(tournament, code,
                JSON.stringify({ draw: roster, meta: { name: "WTA 125 Test" } })).run();
        for (const { pos } of roster.players) {
            await db.prepare(`INSERT INTO wtarg_draw_wtn(tournament_key,draw_code,roster_hash,row_key,
                name,value,observed_on,status) VALUES (?,?,'roster',?,?,?,?,'observed')`)
                .bind(tournament, code, `slot:${pos}`, `Player ${pos}`, wtn, week).run();
        }
    }
    assert.equal(await scheduledWtnScores(env, times), true);
    assert.equal(await scheduledWtnScores(env, times), true);
    assert.equal(await scheduledWtnScores(env, times), false);
    const response = await wtargDataResponse(new Request("https://local.test/wtarg/v1/wtn-scores/2026"), env);
    const { rows } = (await response.json()).snapshot;
    assert.deepEqual(rows.map(({ key, name, draw, gm }) => [key, name, draw, gm]), [
        [eventKey, "Test Event", "MD", 20],
        [wtaSource, "WTA 125 Test", "MD", 20],
        [wtaSource + "#qualifying", "WTA 125 Test", "Q", 12],
    ]);
    assert.equal(rows[0].status, "complete");
    assert.deepEqual((await recentSourceAlerts(db)).events, []);
    assert.equal(rows[0].wtnPlayerCount, 7);
});
