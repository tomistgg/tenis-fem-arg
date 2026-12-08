import assert from "node:assert/strict";
import { readFile } from "node:fs/promises";
import test from "node:test";
import { Miniflare } from "miniflare";
import { changedHistory, LIVE_HISTORY, liveHistoryResponse } from "./wtarg-live-history.mjs";

const baseTime = "2026-11-10T12:00:00.000Z";
const nextTime = "2027-03-20T12:00:00.000Z";
const scope = "2026-11-02:itf:1:M0";
const result = { MATCH_TYPE: "ITF", TOURNAMENT_ID: "1", DATE: "2026-11-10", SCORE: "6-0", _matchId: "50" };

async function database(t) {
    const worker = new Miniflare({ modules: true, script: "export default {}", compatibilityDate: "2026-07-30",
        d1Databases: { TEST_DB: "live-history" } });
    t.after(() => worker.dispose());
    const db = await worker.getD1Database("TEST_DB");
    const sql = await readFile(new URL("shared-schema.sql", import.meta.url), "utf8");
    for (const statement of sql.replace(/^--.*$/gm, "").split(";").filter(part => part.trim())) {
        await db.prepare(statement).run();
    }
    return db;
}

const store = (db, key, time, rows) => db.prepare(`INSERT INTO wta_snapshots(kind,scope,fetched_at,payload_json)
    VALUES(?,?,?,?) ON CONFLICT(kind,scope) DO UPDATE SET fetched_at=excluded.fetched_at,payload_json=excluded.payload_json`)
    .bind(LIVE_HISTORY, key, time, JSON.stringify(rows)).run();

test("archive updates return old editions changed after the cursor and read an indexed range", async t => {
    const db = await database(t);
    for (let id = 1; id <= 17; id++) await store(db, `2026-11-02:itf:${id}:M0`, baseTime, [result]);
    const now = Date.parse(nextTime) + 60000;
    const request = async (since, params = {}) => {
        const url = new URL("https://test.local/wtarg/v1/match-history");
        url.search = new URLSearchParams({ updatedSince: since, ...params });
        return (await liveHistoryResponse(new Request(url), db, {}, undefined, now)).json();
    };
    const first = await request("1900-01-01T00:00:00.000Z");
    assert.equal(first.events.length, 16);
    // Update an old edition between pages. It belongs to the later update window.
    await store(db, scope, new Date(now).toISOString(), [{ ...result, SCORE: "6-1" }]);
    const last = await request("1900-01-01T00:00:00.000Z", { after: first.next, through: first.through });
    assert.equal(last.events.length, 1);
    assert.equal(last.next, null);
    const next = await liveHistoryResponse(new Request(`https://test.local/wtarg/v1/match-history?updatedSince=${first.through}`),
        db, {}, undefined, now + 60000);
    assert.deepEqual((await next.json()).events, [{ scope, rows: [{ ...result, SCORE: "6-1" }] }]);

    const query = await db.prepare(`SELECT scope,payload_json FROM wta_snapshots INDEXED BY wta_snapshots_history_updates
        WHERE kind='wtarg:live_history'
        AND fetched_at>=? AND fetched_at<? AND (fetched_at,scope)>(?,?) ORDER BY fetched_at,scope LIMIT 17`)
        .bind(first.through, new Date(now + 60000).toISOString(), first.through, "").all();
    assert.ok(query.meta.rows_read <= 2, `read ${query.meta.rows_read} rows for one change`);
});

test("repeated reads of a drawsheet write no history and a changed result preserves its original date", async t => {
    const db = await database(t);
    const saved = [{ ...result, _rankingWeek: "2026-11-09", _winnerRank: 100, _loserRank: "" }];
    await store(db, scope, baseTime, saved);
    const [later] = await changedHistory(db, [{ scope, rows: [{ ...result, DATE: "2026-11-11", SCORE: "6-2" }] }]);
    assert.deepEqual(later.payload, [{ ...saved[0], SCORE: "6-2" }]);
    assert.deepEqual(await changedHistory(db, [{ scope, rows: [{ ...result, DATE: "2026-11-11" }] }]), []);
});
