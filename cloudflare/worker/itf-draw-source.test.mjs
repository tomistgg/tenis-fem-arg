import assert from "node:assert/strict";
import { readFile } from "node:fs/promises";
import test from "node:test";
import { Miniflare } from "miniflare";
import { readItfDrawSource, scheduledItfDrawSource } from "./itf-draw-source.mjs";
import { pruneSharedData } from "./shared-store.mjs";
import { getWtargCollectorRoute } from "./wtarg-collector.mjs";

const now = Date.parse("2026-11-12T12:15:00Z");
const payload = { koGroups: [{ rounds: [{ matches: [{ teams: [{ players: [{ nationality: "ARG" }] }, {}] }] }] }] };

async function setup(t) {
    const mf = new Miniflare({ script: "export default {fetch() {return new Response('local')}}", modules: true,
        compatibilityDate: "2026-07-30", d1Databases: { TEST_DB: "itf-draw-source" } });
    t.after(() => mf.dispose());
    const db = await mf.getD1Database("TEST_DB");
    for (const name of ["shared-schema.sql", "wtarg-schema.sql"]) {
        const sql = await readFile(new URL(name, import.meta.url), "utf8");
        for (const statement of sql.replace(/^--.*$/gm, "").split(";").filter(part => part.trim())) {
            await db.prepare(statement).run();
        }
    }
    async function add(id, start, end) {
        await db.prepare(`INSERT INTO wtarg_tournaments(tournament_key,source,name,start_date,end_date,updated_at)
            VALUES(?,'itf','W15 Example',?,?,?)`).bind(id, start, end, new Date(now).toISOString()).run();
        await db.prepare(`INSERT INTO wtarg_tournament_sources(source,source_event_key,tournament_key,event_id)
            VALUES('itf',?,?,?)`).bind(`w-itf-arg-2026-${id}`, id, id).run();
    }
    await add("100", "2026-11-09", "2026-11-15");
    await add("200", "2026-11-16", "2026-11-22");
    return { ENTRY_LISTS_DB: db, WTARG_ITF_DRAW_SOURCE_ENABLED: "true", add };
}

test("the Worker fetches eligible singles once per slot and saves the shared response", async t => {
    const env = await setup(t), urls = [];
    const fetcher = async url => { urls.push(url); return Response.json(payload); };
    await scheduledItfDrawSource(env, { now: now - 60000, fetcher });
    await scheduledItfDrawSource(env, { now, fetcher });
    await scheduledItfDrawSource(env, { now: now + 1000, fetcher });
    await pruneSharedData(env.ENTRY_LISTS_DB, now + 60000);
    await scheduledItfDrawSource(env, { now: now + 60000, fetcher });
    await scheduledItfDrawSource(env, { now: now + 120000, fetcher });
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
    assert.deepEqual(JSON.parse(daily.payload_json), {
        slots_started: 1, draws_queued: 2, requests: 2, valid_draws: 2, draws_saved: 2, draws_checked: 2,
    });
});

test("a blocked response waits before its one retry and keeps the last good drawsheet", async t => {
    const env = await setup(t);
    const fetcher = async () => Response.json(payload);
    await scheduledItfDrawSource(env, { now, fetcher });
    await scheduledItfDrawSource(env, { now: now + 60000, fetcher });
    const slot = now + 30 * 60000;
    let attempts = 0;
    const blocked = async () => { attempts++; return new Response("<html>blocked</html>"); };
    await scheduledItfDrawSource(env, { now: slot, fetcher: blocked });
    await scheduledItfDrawSource(env, { now: slot + 13000, fetcher: blocked });
    assert.equal(attempts, 1);
    assert.equal((await readItfDrawSource(env.ENTRY_LISTS_DB, env, "100_Q_0", slot + 13000)).retry, false);
    await scheduledItfDrawSource(env, { now: slot + 60000, fetcher: blocked });
    assert.equal(attempts, 2);
    const kept = await readItfDrawSource(env.ENTRY_LISTS_DB, env, "100_Q_0", slot + 60000);
    assert.equal(kept.retry, true);
    assert.deepEqual(kept.data, payload);
    assert.equal(kept.fetched_at, new Date(now).toISOString());
});

test("redirects and network errors allow native fallback without following redirects", async t => {
    const env = await setup(t);
    await scheduledItfDrawSource(env, { now, fetcher: async (_url, options) => {
        assert.equal(options.redirect, "manual");
        return Response.redirect("https://example.net/drawsheet");
    } });
    const nextMinute = now + 60000;
    await scheduledItfDrawSource(env, { now: nextMinute, fetcher: async () => {
        throw new TypeError("Network connection failed");
    } });
    for (const code of ["M", "Q"]) {
        const result = await readItfDrawSource(env.ENTRY_LISTS_DB, env, `100_${code}_0`, nextMinute);
        assert.equal(result.retry, true);
    }
    const daily = await env.ENTRY_LISTS_DB.prepare("SELECT payload_json FROM wta_snapshots " +
        "WHERE kind='wtarg:itf_drawsheet_daily' AND scope='2026-11-12'").first();
    assert.deepEqual(JSON.parse(daily.payload_json), {
        slots_started: 1, draws_queued: 2, requests: 2, redirects: 1, network_errors: 1,
        fallback_eligible: 2, draws_checked: 2,
    });
});

test("busy slots use a second request only after the shared 13-second delay", async t => {
    const env = await setup(t);
    for (let id = 300; id < 317; id++) await env.add(String(id), "2026-11-09", "2026-11-15");
    const timestamps = [];
    let current = now;
    await scheduledItfDrawSource(env, { now, clock: () => current, wait: async delay => { current += delay; },
        fetcher: async () => { timestamps.push(current); return Response.json(payload); } });
    assert.deepEqual(timestamps, [now, now + 13000]);
});

test("daily data uses Madrid dates and distinguishes HTTP blocks, recovered retries and unpublished draws", async t => {
    const env = await setup(t);
    const evening = Date.parse("2026-11-12T22:45:00Z");
    await scheduledItfDrawSource(env, { now: evening, fetcher: async () => new Response(null, { status: 429 }) });
    const localMidnight = Date.parse("2026-11-12T23:00:00Z");
    await scheduledItfDrawSource(env, { now: localMidnight, fetcher: async () => Response.json(payload) });
    await scheduledItfDrawSource(env, { now: localMidnight + 60000,
        fetcher: async () => Response.json({ koGroups: [] }) });
    const { results } = await env.ENTRY_LISTS_DB.prepare("SELECT scope,payload_json FROM wta_snapshots " +
        "WHERE kind='wtarg:itf_drawsheet_daily' ORDER BY scope").all();
    assert.deepEqual(results.map(row => [row.scope, JSON.parse(row.payload_json)]), [
        ["2026-11-12", { slots_started: 1, draws_queued: 2, requests: 1, http_429: 1 }],
        ["2026-11-13", { requests: 2, retries: 1, valid_draws: 1, draws_saved: 1, recovered_after_block: 1,
            draws_checked: 2, unpublished_draws: 1 }],
    ]);
});
