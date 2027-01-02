import assert from "node:assert/strict";
import { createHash } from "node:crypto";
import { readFile } from "node:fs/promises";
import { gzipSync } from "node:zlib";
import test from "node:test";
import { Miniflare } from "miniflare";
import { DEFAULT_COLLECTOR_WRITE_BUDGET, scheduledCollectorAlerts, wtargCollectorResponse } from "./wtarg-collector.mjs";
import { wtargDataResponse } from "./wtarg-store.mjs";
import { RANKING_SOURCE_FILES } from "./wtarg-ranking-assets.mjs";
import { sendPendingUpdateEmail, sourceEmail } from "./update-email.mjs";

const token = "local-fixture-collector-token-32-characters";
const now = Date.parse("2026-11-14T12:00:00Z");
const hash = value => createHash("sha256").update(value).digest("hex");
const json = value => JSON.stringify(value);
const oldId = hash("approved baseline"), nextId = hash("new collected data");
const JOB = "wtarg:collector:global";
const mailBindings = { WTARG_GMAIL_SENDER: "sender@example.test", WTARG_ALERT_RECIPIENT: "alerts@example.test",
    WTARG_GMAIL_CLIENT_ID: "client", WTARG_GMAIL_CLIENT_SECRET: "secret", WTARG_GMAIL_REFRESH_TOKEN: "refresh" };
const playerOperation = key => ({ table: "wtarg_players", key: { player_key: key }, before: null,
    after: { player_key: key, display_name: key, name_key: key, presentation_name: "", country: "ARG", dob: null,
        profile_json: "{}", updated_at: "2026-11-14T12:00:00Z" } });

function storageProbe(db, size) {
    return { prepare(sql) {
        const statement = db.prepare(sql);
        if (!sql.includes("storage_probe")) return statement;
        return { async run() {
            const result = await statement.run();
            return { ...result, meta: { ...result.meta, size_after: size } };
        } };
    }, batch(statements) { return db.batch(statements); } };
}

test("the private draw identity feed pages ITF sheets and returns both WTA doubles players", async t => {
    const f = await setup(t);
    const add = (kind, scope, payload, expiry = now + 60000) => f.db.prepare(
        "INSERT INTO wta_snapshots(kind,scope,payload_json,fetched_at,expires_at) VALUES(?,?,?,?,?)",
    ).bind(kind, scope, json(payload), new Date(now).toISOString(), expiry).run();
    const player = { playerId: 800100002, givenName: "Élise", familyName: "de Beaufort", nationality: "FRA" };
    const match = { teams: [{ players: [player] }] };
    const sheet = { koGroups: [{ rounds: [{ matches: [match, match] }] }] };
    for (let id = 10; id < 19; id++) await add("wtarg:itf_drawsheet", `${id}_M_0`, sheet);
    await add("wtarg:itf_drawsheet", "19_M_0", sheet, now - 1);
    const members = [{ id: "123456", name: "MARTIN, Sophie" }, { id: "123457", name: "Anne Jones" }];
    await add("wtarg:wta_bracket", "1072:2026", { draws: { MDD: { players: [{ members }] } } });
    await f.db.prepare("INSERT INTO wtarg_players(player_key,display_name,name_key,updated_at) VALUES (?,?,?,?)")
        .bind("wta:123456", "Sophie Martin", "sophie martin", new Date(now).toISOString()).run();
    await f.db.prepare("INSERT INTO wtarg_player_ids(source,source_id,player_key,is_primary) VALUES (?,?,?,0)")
        .bind("wta", "123456", "wta:123456").run();
    assert.equal((await f.call("draw-identities/itf", undefined, now, { headers: { Authorization: "" } })).status, 401);
    const itf = await f.call("draw-identities/itf");
    assert.equal(itf.data.draws.length, 8);
    assert.deepEqual(itf.data.draws[0].players, [{ id: "800100002", name: "Élise de Beaufort", country: "FRA" }]);
    assert.deepEqual(itf.data.unregisteredIds, ["800100002"]);
    const rest = await f.call(`draw-identities/itf/${itf.data.next}`);
    assert.deepEqual(rest.data.draws.map(draw => draw.event), ["18_M_0"]);
    assert.equal(rest.data.next, null);
    const wta = await f.call("draw-identities/wta");
    assert.deepEqual(wta.data.draws[0].players.map(p => p.id), ["123456", "123457"]);
    assert.deepEqual(wta.data.unregisteredIds, ["123457"]);
});

test("the private ITF draw feed dates only played singles results for both participants", async t => {
    const f = await setup(t);
    const result = (id, status, playStatusCode = "PC") => ({
        resultStatusCode: status, playStatusCode,
        teams: [id, id + 1].map((playerId, side) => ({
            players: [{ playerId }], scores: [{ score: side ? 3 : 6 }], isWinner: side === 0,
        })),
    });
    const matches = [result(800100001), result(800100003, "WO"), result(800100005, "BYE"),
        result(800100007, null, "TP"), { ...result(800100009), MatchTypeCode: "D" },
        result(800100011, "RET")];
    await f.db.prepare("INSERT INTO wta_snapshots(kind,scope,payload_json,fetched_at,expires_at) VALUES(?,?,?,?,?)")
        .bind("wtarg:itf_drawsheet", "100_Q_0", json({ koGroups: [{ rounds: [{ matches }] }] }),
            new Date(now).toISOString(), now + 60000).run();
    const { data } = await f.call("draw-identities/itf");
    assert.deepEqual(data.draws[0].playedIds, ["800100001", "800100002", "800100011", "800100012"]);
    assert.equal(data.draws[0].resultsSavedAt, new Date(now).toISOString());
});

test("the default daily reserve can cover insertion and retirement of one measured ranking week", () => {
    const weeklyPlayers = 1556;
    const operations = weeklyPlayers * 2;
    const batches = Math.ceil(operations / 8);
    const reservedWithRollback = operations * 10 + batches * 8;
    assert.ok(reservedWithRollback < DEFAULT_COLLECTOR_WRITE_BUDGET);
    assert.ok(DEFAULT_COLLECTOR_WRITE_BUDGET <= 80000);
});

async function setup(t) {
    const mf = new Miniflare({ script: "export default { fetch() { return new Response('isolated'); } };", modules: true,
        compatibilityDate: "2026-07-30", d1Databases: { ENTRY_LISTS_DB: "wtarg-collector-test" },
        outboundService() { throw new Error("No provider requests are allowed."); } });
    t.after(() => mf.dispose());
    const db = await mf.getD1Database("ENTRY_LISTS_DB");
    for (const path of [new URL("shared-schema.sql", import.meta.url), new URL("../schema.sql", import.meta.url)]) {
        for (const sql of (await readFile(path, "utf8")).replace(/^--.*$/gm, "").split(";").filter(value => value.trim())) await db.prepare(sql).run();
    }
    const save = (kind, scope, payload) => db.prepare("INSERT INTO wta_snapshots(kind,scope,payload_json,fetched_at,expires_at) VALUES(?,?,?,?,NULL) " +
        "ON CONFLICT(kind,scope) DO UPDATE SET payload_json=excluded.payload_json").bind(kind, scope, json(payload), new Date(now).toISOString()).run();
    const raw = Buffer.from("{}"), gzip = gzipSync(raw), part = { sha256: hash(gzip), bytes: gzip.length };
    const sourceFiles = JSON.parse(await readFile(new URL("fixtures/wtarg-source-files.json", import.meta.url), "utf8"));
    const files = sourceFiles.map(name => ({ name, rawSha256: hash(raw), rawBytes: raw.length,
        gzipSha256: hash(gzip), gzipBytes: gzip.length, parts: [part] }));
    const source = { schemaVersion: 1, sourceVersion: hash(json(files.map(file => ({ name: file.name, bytes: file.rawBytes, sha256: file.rawSha256 })))),
        sourceRevision: "a".repeat(40), files, totalRawBytes: raw.length * files.length, totalGzipBytes: gzip.length * files.length };
    await save("wtarg:source_manifest", source.sourceVersion, source);
    await save("wtarg:source_current", "global", { schemaVersion: 1, sourceVersion: source.sourceVersion });
    await save("wtarg:source_blob", part.sha256, { sha256: part.sha256, bytes: part.bytes, base64: gzip.toString("base64") });
    const texts = { bootstrap: '{"schemaVersion":1,"data":{"old":true}}', identities: "[]", history: "[]", "rankings-latest": '{"p":[],"d":{}}' };
    const manifest = (id = nextId, input = texts) => ({ schemaVersion: 1, releaseId: id, applicationVersion: hash("app"),
        sourceVersion: source.sourceVersion, sourceFrozenAt: new Date(now).toISOString(), preparedAt: new Date(now).toISOString(),
        resources: Object.fromEntries(Object.entries(input).map(([name, text]) => [name, { storage: "d1", sha256: hash(text),
            bytes: Buffer.byteLength(text), parts: [{ sha256: hash(text), bytes: Buffer.byteLength(text),
                storedBytes: Buffer.byteLength(json({ text })) }] }])) });
    const base = manifest(oldId);
    await save("wtarg:read_manifest", oldId, base);
    await save("wtarg:read_accepted", oldId, { schemaVersion: 1, releaseId: oldId, manifestSha256: hash(json(base)) });
    await save("wtarg:read_current", "global", { schemaVersion: 1, releaseId: oldId });
    const env = { ENTRY_LISTS_DB: db, WTARG_COLLECTION_ENABLED: "true", WTARG_COLLECTOR_TOKEN: token };
    const call = async (operation, body, time = now, options = {}) => {
        const pathname = operation.startsWith("/") ? operation : "/wtarg/internal/v1/" + operation;
        const method = options.method || (body === undefined ? "GET" : "POST");
        const headers = { Authorization: "Bearer " + token, ...(body === undefined ? {} : { "Content-Type": "application/json" }), ...options.headers };
        const response = await wtargCollectorResponse(new Request("https://example.workers.dev" + pathname,
            { method, headers, ...(body === undefined ? {} : { body: typeof body === "string" ? body : json(body) }) }), env, {}, time);
        return { status: response.status, data: await response.json(), headers: response.headers };
    };
    const cleanup = async (time = now, websiteOnly = false) => {
        for (let pass = 0; pass < 100; pass++) {
            const response = await call("gc", { limit: 20, websiteOnly }, time);
            assert.equal(response.status, 200, json(response.data));
            if (!response.data.continuation) return response.data;
        }
        assert.fail("Fixture cleanup did not complete its bounded sweep.");
    };
    const claim = async (time = now) => {
        const response = await call("claim", {}, time);
        assert.equal(response.status, 200, json(response.data));
        if (response.data.jobId) await cleanup(time);
        return response.data;
    };
    const preflight = async (lease, operations = [], release = manifest(), newSource = source, time = now) => {
        const batches = Array.from({ length: Math.ceil(operations.length / 8) }, (_, index) => operations.slice(index * 8, index * 8 + 8));
        const response = await call("preflight", { ...lease, manifest: release, sourceManifest: newSource,
            deltaBudget: { operations: operations.length, batches: batches.length,
                bytes: batches.reduce((sum, batch) => sum + Buffer.byteLength(json(batch)), 0) } }, time);
        assert.equal(response.status, 200, json(response.data));
        return response;
    };
    const stage = async (lease, batchHashes = [], input = texts, newSource = source, time = now) => {
        const release = { ...manifest(nextId, input), sourceVersion: newSource.sourceVersion };
        const plan = await db.prepare("SELECT payload_json FROM wta_snapshots WHERE kind='wtarg:collector_preflight' AND scope=?").bind(lease.jobId).first();
        if (!plan) await preflight(lease, [], release, newSource, time);
        const response = await call("stage", { ...lease, manifest: release, sourceManifest: newSource,
            expectedBatches: batchHashes.length, deltaHashes: batchHashes }, time);
        assert.equal(response.status, 200, json(response.data));
        return release;
    };
    const upload = async (lease, input = texts, time = now) => {
        for (const [resource, text] of Object.entries(input)) {
            const response = await call("part", { ...lease, resource, index: 0, text }, time);
            assert.equal(response.status, 200, json(response.data));
        }
    };
    return { mf, db, env, save, call, claim, cleanup, preflight, stage, upload, source, texts, manifest, raw, gzip, part };
}

test("tournament baselines read only the requested aliases or exact tournament keys under the active lease", async t => {
    const f = await setup(t), lease = await f.claim();
    const tournament = "wta:808:2025:wta-finals-riyadh";
    const unaliased = "wta:001:2025:another-edition";
    await f.db.prepare("INSERT INTO wtarg_tournaments(tournament_key,source,name,updated_at) " +
        "VALUES(?,'wta','WTA Finals Riyadh',?),(?,'wta','Another edition',?)")
        .bind(tournament, new Date(now).toISOString(), unaliased, new Date(now).toISOString()).run();
    await f.db.prepare("INSERT INTO wtarg_tournament_sources(source,source_event_key,tournament_key,payload_json) " +
        "VALUES('wta','wta:808:2025',?,'{\"records\":[]}'),('wta','other-alias',?,'{}')").bind(tournament, tournament).run();
    const operation = "tournament-source-baselines";
    const body = { ...lease, keys: [["wta", "wta:808:2025"], ["itf", "other-alias"]] };
    assert.equal((await f.call(operation, body, now, { headers: { Authorization: "" } })).status, 401);
    assert.equal((await f.call(operation, body, now + 180001)).status, 409);
    assert.equal((await f.call(operation, { ...body, keys: Array(33).fill(body.keys[0]) })).status, 400);
    const result = await f.call(operation, body);
    assert.equal(result.status, 200);
    assert.deepEqual(result.data.rows, [{ source: "wta", source_event_key: "wta:808:2025", tournament_key: tournament,
        event_id: null, source_url: null, payload_json: '{"records":[]}', updated_at: null }]);
    assert.deepEqual(result.data.tournaments.map(row => row.tournament_key), [tournament]);
    const exact = { ...lease, tournamentKeys: [unaliased, "missing"] };
    assert.equal((await f.call(operation, exact, now + 180001)).status, 409);
    assert.equal((await f.call(operation, { ...exact, tournamentKeys: Array(33).fill(unaliased) })).status, 400);
    const byKey = await f.call(operation, exact);
    assert.equal(byKey.status, 200);
    assert.deepEqual(byKey.data.tournaments.map(row => row.tournament_key), [unaliased]);
    const [before] = byKey.data.tournaments;
    const operations = [{ table: "wtarg_tournaments", key: { tournament_key: unaliased }, before,
        after: { ...before, name: "Updated edition" } }];
    await f.preflight(lease, operations);
    assert.equal((await f.call("delta", { ...lease, batchId: 0, operations })).status, 200);
    assert.equal((await f.call("finish", { ...lease, state: "failed" })).data.needsRollback, true);
    assert.equal((await f.call("rollback", lease)).data.complete, true);
    assert.deepEqual(await f.db.prepare("SELECT * FROM wtarg_tournaments WHERE tournament_key=?").bind(unaliased).first(), before);
});

test("the archive export is authenticated and excludes live draws and doubles", async t => {
    const { call, save, db } = await setup(t);
    const time = Date.parse("2026-11-17T06:00:00Z");
    const event = { start_date: "2026-11-09", end_date: "2026-11-15" };
    await save("wtarg:wta_bracket", "100:2026", { ...event, draws: { MDS: {}, QS: {}, MDD: {} } });
    await save("wtarg:wta_bracket", "101:2026", { ...event, end_date: "2026-11-16", draws: { MDS: {} } });
    await save("wtarg:wta_bracket", "2084:2026", { ...event, name: "United Cup", draws: {} });
    await save("wtarg:itf_draw_index", "20_M_0", { ...event, type: "MDS" });
    await save("wtarg:itf_draw_index", "20_Q_0", { ...event, type: "QS" });
    await save("wtarg:itf_draw_index", "21_M_0", { ...event, type: "MDS" });
    await db.prepare("UPDATE wta_snapshots SET expires_at=? WHERE kind IN ('wtarg:itf_draw_index','wtarg:wta_bracket')")
        .bind(time + 1).run();
    await db.prepare("UPDATE wta_snapshots SET expires_at=? WHERE scope='21_M_0'").bind(time - 1).run();
    const denied = await call("archive-draws", undefined, time, { headers: { Authorization: "" } });
    assert.ok([401, 403].includes(denied.status));
    const { status, data } = await call("archive-draws", undefined, time);
    assert.equal(status, 200);
    assert.deepEqual([data.from, data.through], ["2026-11-09", "2026-11-15"]);
    assert.deepEqual(data.wta.map(row => row.scope), ["100:2026"]);
    assert.deepEqual(Object.keys(data.wta[0].event.draws), ["MDS", "QS"]);
    assert.deepEqual(data.itf.map(row => row.scope), ["20_M_0", "20_Q_0"]);
});

test("a collector cannot discard the accepted ITF entry summary metadata", async t => {
    const f = await setup(t);
    await f.save("wtarg:source_manifest", f.source.sourceVersion, {
        ...f.source, summarizedItfEntryLists: ["w-itf-fra-2027-001"],
    });
    const lease = await f.claim();
    assert.equal(lease.itfEntrySummariesSupported, true);
    const body = { ...lease, manifest: f.manifest(), sourceManifest: f.source,
        deltaBudget: { operations: 0, batches: 0, bytes: 0 } };
    const missing = await f.call("preflight", body);
    assert.equal(missing.status, 409);
    assert.equal(missing.data.error, "ITF entry summaries must remain in the accepted checkpoint.");
    const invalid = await f.call("preflight", {
        ...body, sourceManifest: { ...f.source, summarizedItfEntryLists: ["wta"] },
    });
    assert.equal(invalid.status, 400);
    await f.preflight(lease, [], body.manifest, { ...f.source, summarizedItfEntryLists: [] });
});

async function rankingAssetsFixture(f, includeHistory = false) {
    const raw = Buffer.from("week_date,id,rank,points,player,country,dob\r\n2026-11-09,1,001,,Player,ARG,\r\n");
    const packed = gzipSync(raw), part = { sha256: hash(packed), bytes: packed.length };
    const description = { rawSha256: hash(raw), rawBytes: raw.length, gzipSha256: hash(packed), gzipBytes: packed.length, parts: [part] };
    for (const file of f.source.files) if (RANKING_SOURCE_FILES.has(file.name)) Object.assign(file, description);
    f.source.totalRawBytes = f.source.files.reduce((sum, file) => sum + file.rawBytes, 0);
    f.source.totalGzipBytes = f.source.files.reduce((sum, file) => sum + file.gzipBytes, 0);
    f.source.sourceVersion = hash(json(f.source.files.map(file => ({ name: file.name, bytes: file.rawBytes, sha256: file.rawSha256 }))));
    await f.save("wtarg:source_manifest", f.source.sourceVersion, f.source);
    await f.save("wtarg:source_current", "global", { schemaVersion: 1, sourceVersion: f.source.sourceVersion });
    await f.save("wtarg:source_blob", part.sha256, { ...part, base64: packed.toString("base64") });
    const old = f.manifest(oldId);
    await f.save("wtarg:read_manifest", oldId, old);
    await f.save("wtarg:read_accepted", oldId, { schemaVersion: 1, releaseId: oldId, manifestSha256: hash(json(old)) });
    const texts = { "rankings-latest": '{"p":["Player"],"d":{"2026-11-09":[[1,null]]}}' };
    if (includeHistory) texts.history = f.texts.history;
    const resources = Object.fromEntries(Object.entries(texts).map(([name, text]) => [name, {
        sha256: hash(text), bytes: Buffer.byteLength(text), parts: [{ sha256: hash(text), bytes: Buffer.byteLength(text) }],
    }]));
    const week = { week_date: "2026-11-09", sha256: hash("lossless weekly archive"), bytes: 100, rows: 1,
        source_file: "wta_rankings_20_29.csv" };
    week.path = `history/${week.week_date}-${week.sha256}.json`;
    const bundle = { schemaVersion: 1, sources: Object.fromEntries([...RANKING_SOURCE_FILES].map(name => [name, description])),
        resources, weeks: [week] };
    const reference = { schemaVersion: 1, bundleId: hash(json(bundle)), origin: "https://1234abcd.wtarg-ranking-files.pages.dev" };
    const source = structuredClone(f.source);
    source.files.forEach(file => { if (RANKING_SOURCE_FILES.has(file.name)) file.storage = "ranking-assets"; });
    source.rankingAssets = reference;
    source.rankingCheckpointWeeks = { [week.week_date]: week.sha256 };
    const manifest = f.manifest();
    manifest.rankingAssets = reference;
    for (const [name, resource] of Object.entries(resources)) manifest.resources[name] = {
        ...resource, storage: "asset", assetStore: "rankings", assetReleaseId: reference.bundleId,
    };
    await f.db.prepare("INSERT INTO wtarg_ranking_weeks(series,week_date,status,row_count,content_hash,archive_path) VALUES(?,?,?,?,?,?)")
        .bind("wta_singles", week.week_date, "archived", week.rows, week.sha256,
            `ranking-assets:wta_singles:${week.week_date}:${week.sha256}`).run();
    const state = { missing: false, corrupt: false, requests: [] };
    f.env.WTARG_RANKING_ASSET_FETCHER = { async fetch(request) {
        state.requests.push(request);
        if (state.missing) return new Response("missing", { status: 404 });
        const pathname = new URL(request.url).pathname;
        if (pathname === "/manifest.json") return state.corrupt ? Response.json({}) : Response.json(bundle);
        if (pathname === `/source/${part.sha256}.bin`) return new Response(packed);
        const resource = /^\/public\/(rankings-latest|history)\/0\.json$/.exec(pathname)?.[1];
        if (resource && Object.hasOwn(texts, resource)) return Response.json({ text: texts[resource] });
        return new Response("missing", { status: 404 });
    } };
    return { source, manifest, texts, bundle, reference, packed, part, state };
}

test("public status is read-only and visitors cannot queue collection", async t => {
    const f = await setup(t);
    const before = await f.db.prepare("SELECT count(*) AS count FROM wtarg_jobs").first();
    const state = await f.call("/wtarg/v1/status");
    assert.equal(state.data.enabled, true); assert.equal(state.data.state, "idle");
    assert.equal((await f.db.prepare("SELECT count(*) AS count FROM wtarg_jobs").first()).count, before.count);
    f.env.WTARG_COLLECTION_ENABLED = "false";
    assert.equal((await f.call("/wtarg/v1/status")).data.enabled, false);
    f.env.WTARG_COLLECTION_ENABLED = "true";
    const retired = await f.call("/wtarg/v1/refresh", undefined, now, { method: "POST", headers: { Origin: "https://wtarg.com" } });
    assert.equal(retired.status, 404);
    assert.equal((await f.db.prepare("SELECT count(*) AS count FROM wtarg_jobs").first()).count, before.count);
    await f.db.prepare("DELETE FROM wta_snapshots WHERE kind='wtarg:source_current'").run();
    assert.equal((await f.call("/wtarg/v1/status")).data.enabled, false);
});

test("private routes authenticate before reading bodies and reject browser credentials", async t => {
    const f = await setup(t);
    assert.equal((await f.call("claim", {}, now, { headers: { Authorization: "Bearer wrong" } })).status, 401);
    assert.equal((await f.call("claim", {}, now, { headers: { Origin: "https://wtarg.com" } })).status, 403);
    const privateRead = await f.call("source");
    assert.equal(privateRead.status, 200); assert.equal(privateRead.headers.has("Access-Control-Allow-Origin"), false);
    assert.equal(privateRead.data.manifest.sourceVersion, f.source.sourceVersion);
    assert.equal((await f.call("claim", "not json")).status, 400);
    assert.equal((await f.call("claim", {}, now, { headers: { "Content-Type": "text/plain" } })).status, 415);
});

test("the private ITF audit accepts native batches without a lease and stores retries once", async t => {
    const f = await setup(t);
    Object.assign(f.env, mailBindings);
    const record = { timestamp: new Date(now).toISOString(), source: "github", transport: "http", method: "GET",
        host: "www.world.tennis", path: "/tennis/api/TournamentApi/GetCalendar", operation: "GetCalendar",
        parameters: { page: "1" }, http_status: 429, outcome: "http_429", retry_after: "120", reason: "rate_limited" };
    const body = { runId: "123", attempt: 1, batch: 0, records: [record] };
    assert.equal((await f.call("itf-request-audit", body, now, { headers: { Authorization: "Bearer wrong" } })).status, 401);
    assert.equal((await f.call("itf-request-audit", { ...body, records: [
        { ...record, parameters: { token: "secret" } },
    ] })).status, 400);
    for (const time of [now, now + 1000]) {
        const response = await f.call("itf-request-audit", body, time);
        assert.equal(response.status, 200);
        assert.equal(response.data.count, 1);
    }
    assert.equal((await f.call("itf-request-audit", { ...body, records: [
        { ...record, retry_after: "60" },
    ] })).status, 409);
    const { results } = await f.db.prepare("SELECT scope,payload_json FROM wta_snapshots WHERE kind=?")
        .bind("wtarg:itf_native_request_attempts").all();
    assert.deepEqual(results, [{ scope: "123:1:0", payload_json: json([record]) }]);
    const alerts = await f.call("update-email");
    assert.deepEqual(alerts.data.events.map(event => [event.action, event.operation, event.status]),
        [["itf-request-blocked", "calendar", 429]]);
    assert.equal(alerts.data.events[0].reason, "rate_limited");
    assert.match(alerts.data.events[0].text, /HTTP 429.*rate limit.*GitHub collector.*Retry-After 120/);
});

test("Order of Play accepts only authenticated changes and serves the saved catalogue", async t => {
    const f = await setup(t);
    const snapshot = JSON.parse(await readFile(new URL("../../web/order-of-play.json", import.meta.url), "utf8"));
    const body = { snapshot, version: null };
    assert.equal((await f.call("order-of-play", body, now, { headers: { Authorization: "Bearer wrong" } })).status, 401);
    assert.deepEqual((await f.call("order-of-play", body)).data, { changed: true });
    assert.deepEqual((await f.call("order-of-play", body, now + 1000)).data, { changed: false });
    const read = await wtargDataResponse(new Request("https://example.test/wtarg/v1/order-of-play"), f.env);
    assert.deepEqual(await read.json(), { snapshot, version: new Date(now).toISOString() });
    const key = Object.keys(snapshot)[0];
    snapshot[key].name += " updated";
    assert.equal((await f.call("order-of-play", body, now + 1000)).status, 409);
    assert.equal((await f.call("order-of-play", { ...body, version: new Date(now).toISOString() }, now + 1000)).status, 200);
});

test("scheduled claims adopt a legacy queue and enforce a two-hour provider-start interval", async t => {
    const f = await setup(t);
    const jobId = crypto.randomUUID();
    await f.db.prepare("INSERT INTO wtarg_jobs(job_key,source,kind,scope,status,payload_json) VALUES(?,?,?,?,?,?)")
        .bind(JOB, "wtarg", "collector_cycle", "global", "queued", json({ jobId, phase: "queued" })).run();
    const lease = await f.claim(); assert.equal(lease.jobId, jobId); assert.equal(lease.repairing, false);
    assert.equal((await f.claim(now + 1000)).jobId, null);
    const heartbeat = await f.call("heartbeat", { ...lease, state: "collecting", progress: "Checking scheduled events" }, now + 30000);
    assert.equal(heartbeat.data.leaseUntil, now + 210000);
    assert.equal((await f.call("finish", { ...lease, state: "failed" }, now + 130000)).status, 200);
    assert.equal((await f.claim(now + 2 * 60 * 60 * 1000 - 1)).jobId, null);
    assert.notEqual((await f.claim(now + 2 * 60 * 60 * 1000)).jobId, lease.jobId);
});

test("the Worker alerts once for an expired heartbeat and stays silent when the next full cycle is late", async t => {
    const f = await setup(t);
    Object.assign(f.env, mailBindings);
    const lease = await f.claim();
    const check = async time => {
        await scheduledCollectorAlerts(f.env, time);
        const { results } = await f.db.prepare("SELECT payload_json FROM wta_snapshots WHERE kind='wtarg:update_email_pending' " +
            "ORDER BY fetched_at").all();
        return results.map(row => JSON.parse(row.payload_json).body);
    };
    const heartbeat = await f.call("heartbeat", { ...lease, state: "collecting", progress: "Checking draws" }, now + 60000);
    assert.equal(heartbeat.status, 200, json(heartbeat.data));
    assert.equal(heartbeat.data.leaseUntil, lease.leaseUntil + 60000);
    assert.deepEqual(await check(lease.leaseUntil), []);
    assert.match((await check(heartbeat.data.leaseUntil))[0], /stopped responding/);
    assert.equal((await check(heartbeat.data.leaseUntil + 60000)).length, 1);
    const drawJob = (await f.call("claim", { itfOnly: true }, now + 300000)).data;
    assert.equal((await f.call("finish", { ...drawJob, state: "unchanged" }, now + 310000)).status, 200);
    assert.equal((await check(lease.nextCollectionAt + 3600000)).length, 1);
    assert.equal((await check(lease.nextCollectionAt + 6 * 3600000)).length, 1);
});

test("a detailed report covers a failed collector and a missing report triggers a Cloudflare alert", async t => {
    const f = await setup(t);
    Object.assign(f.env, mailBindings);
    const lease = await f.claim();
    await f.call("finish", { ...lease, state: "failed" });
    const report = { id: "github-123-1", subject: "WTARG Cloudflare Data Update - owner/repo - Run #123",
        body: "A request failed.", collectorJobId: lease.jobId };
    assert.equal((await f.call("update-email", report)).status, 202);
    await scheduledCollectorAlerts(f.env, now + 600000);
    const alerts = () => f.db.prepare("SELECT scope FROM wta_snapshots WHERE kind='wtarg:update_email_pending'").all();
    assert.deepEqual((await alerts()).results, [{ scope: report.id }]);
    const later = lease.nextCollectionAt;
    const next = await f.claim(later);
    await f.call("finish", { ...next, state: "partial" }, later);
    await scheduledCollectorAlerts(f.env, later + 599999);
    assert.equal((await alerts()).results.length, 1);
    await scheduledCollectorAlerts(f.env, later + 600000);
    assert.equal((await alerts()).results.length, 2);
});

test("Tournament Strength shadow scores keep the native collector active", async t => {
    const f = await setup(t);
    f.env.WTARG_RANKING_STRENGTH_ENABLED = "true";
    const first = await f.claim();
    assert.equal(first.rankingStrengthEnabled, false);
    assert.equal((await f.call("finish", { ...first, state: "failed" }, now + 1000)).status, 200);
    f.env.WTARG_RANKING_STRENGTH_MANAGED = "true";
    const second = await f.call("claim", { websiteOnly: true }, now + 2000);
    assert.equal(second.status, 200);
    assert.equal(second.data.rankingStrengthEnabled, true);
});

test("GitHub hands off ITF entries after the Worker's first accepted queue finishes", async t => {
    const f = await setup(t);
    f.env.WTARG_ITF_ENTRIES_ENABLED = "true";
    const first = await f.call("claim", { itfOnly: true });
    assert.equal(first.status, 200);
    assert.equal(first.data.itfEntriesManaged, false);
    await f.call("finish", { ...first.data, state: "failed" }, now + 1000);

    await f.db.prepare(`INSERT INTO wta_refresh_state(kind,scope,last_success_at,job_json)
        VALUES('wtarg:itf_entries_live','global',?,?)`)
        .bind(new Date(now).toISOString(), json({ slot: "2026-11-08-manual", queue: [{}] })).run();
    const warmup = await f.call("claim", { itfOnly: true }, now + 2000);
    assert.equal(warmup.status, 200);
    assert.equal(warmup.data.itfEntriesManaged, false);
    await f.call("finish", { ...warmup.data, state: "failed" }, now + 3000);

    await f.db.prepare(`UPDATE wta_refresh_state SET job_json=json_set(job_json,'$.queue',NULL)
        WHERE kind='wtarg:itf_entries_live'`).run();
    const ready = await f.call("claim", { itfOnly: true }, now + 4000);
    assert.equal(ready.status, 200);
    assert.equal(ready.data.itfEntriesManaged, true);
});

test("a website-only publication keeps the provider schedule and cannot reserve a provider call", async t => {
    const f = await setup(t), earlier = await f.claim();
    assert.equal((await f.call("claim", { websiteOnly: true }, now + 500)).data.jobId, null);
    await f.call("finish", { ...earlier, state: "failed" }, now + 1000);
    const time = now + 2000;
    const result = await f.call("claim", { websiteOnly: true }, time);
    assert.equal(result.status, 200);
    const lease = result.data;
    assert.ok(lease.jobId);
    assert.equal(lease.nextCollectionAt, earlier.nextCollectionAt);
    assert.equal((await f.call("pace", { ...lease, provider: "itf", kind: "api" }, time)).status, 409);
    await f.cleanup(time);
    const release = await f.stage(lease, [], f.texts, f.source, time);
    await f.upload(lease, f.texts, time);
    assert.equal((await f.call("commit", { ...lease, outcome: "success" }, time)).status, 200);
    assert.equal((await f.call("/wtarg/v1/status", undefined, time)).data.currentReleaseId, release.releaseId);
    assert.equal((await f.call("claim", {}, time + 1)).data.jobId, null);
});

test("an ITF-only collector shares the publication lease and pacing without delaying the full cycle", async t => {
    const f = await setup(t), earlier = await f.claim();
    assert.equal((await f.call("claim", { itfOnly: true }, now + 500)).data.jobId, null);
    await f.call("finish", { ...earlier, state: "failed" }, now + 1000);
    const time = now + 30 * 60 * 1000;
    assert.equal((await f.call("claim", { itfOnly: true, websiteOnly: true }, time)).status, 400);
    const result = await f.call("claim", { itfOnly: true }, time);
    assert.equal(result.status, 200);
    const lease = result.data;
    assert.ok(lease.jobId);
    assert.equal(lease.nextCollectionAt, earlier.nextCollectionAt);
    assert.equal((await f.call("pace", { ...lease, provider: "itf", kind: "api" }, time)).data.granted, true);
    const saved = (await f.call("source", undefined, time)).data.manifest;
    assert.equal((await f.call("finish", { ...lease, state: "unchanged" }, time + 1000)).status, 200);
    assert.deepEqual((await f.call("source", undefined, time + 1000)).data.manifest, saved);
    assert.equal((await f.claim(earlier.nextCollectionAt - 1)).jobId, null);
    assert.ok((await f.claim(earlier.nextCollectionAt)).jobId);
});

test("provider pacing is durable across request classes and stale workers cannot reserve calls", async t => {
    const f = await setup(t), lease = await f.claim();
    assert.equal((await f.call("pace", { ...lease, provider: "itf", kind: "profile" })).data.granted, true);
    const api = await f.call("pace", { ...lease, provider: "itf", kind: "api" }, now + 1000);
    assert.deepEqual(api.data, { granted: false, waitMs: 12000 });
    assert.equal((await f.call("pace", { ...lease, provider: "itf", kind: "api" }, now + 13000)).data.granted, true);
    const blocked = await f.call("pace", { ...lease, provider: "itf", kind: "api", backoffMs: 60000 }, now + 14000);
    assert.equal(blocked.data.granted, false); assert.equal(blocked.data.waitMs, 60000);
    assert.equal((await f.call("pace", { ...lease, provider: "itf", kind: "profile" }, now + 30000)).data.waitMs, 44000);
    assert.equal((await f.call("pace", { ...lease, provider: "itf", kind: "api" }, now + 180001)).status, 409);
    assert.equal((await f.call("pace", { ...lease, provider: "other", kind: "api" })).status, 400);
});

test("verified release publication atomically changes source and public pointers and supports safe retry", async t => {
    const f = await setup(t), lease = await f.claim();
    await f.stage(lease);
    assert.equal((await f.call("commit", lease)).status, 409);
    const oldPointer = await f.db.prepare("SELECT payload_json FROM wta_snapshots WHERE kind='wtarg:read_current' AND scope='global'").first();
    assert.equal(JSON.parse(oldPointer.payload_json).releaseId, oldId);
    await f.upload(lease);
    const committed = await f.call("commit", lease);
    assert.equal(committed.status, 200, json(committed.data)); assert.equal(committed.data.committed, true);
    assert.equal((await f.call("commit", lease)).data.alreadyCommitted, true);
    const sourcePointer = JSON.parse((await f.db.prepare("SELECT payload_json FROM wta_snapshots WHERE kind='wtarg:source_current' AND scope='global'").first()).payload_json);
    assert.equal(sourcePointer.checkpointId, nextId);
    const response = await wtargDataResponse(new Request("https://example.workers.dev/wtarg/v1/manifest"), f.env);
    assert.equal((await response.json()).releaseId, nextId);
    assert.equal((await f.call("/wtarg/v1/status")).data.state, "complete");
    assert.equal((await f.call("part", { ...lease, resource: "bootstrap", index: 0, text: "corrupt" })).status, 409);
});

test("the accepted release emails only the manual review when a WTA and ITF pair is linked", async t => {
    const f = await setup(t), lease = await f.claim();
    Object.assign(f.env, mailBindings);
    const player = playerOperation("Ana Dos");
    const id = (source, source_id, player_key) => {
        const key = { source, source_id };
        return { table: "wtarg_player_ids", key, before: null, after: { ...key, player_key, is_primary: 1,
            source_name: player_key, profile_json: "{}", updated_at: null } };
    };
    const known = playerOperation("Bea Uno");
    const itf = id("itf", "800001", player.key.player_key);
    await f.db.prepare("INSERT INTO wtarg_players(player_key,display_name,name_key,updated_at) VALUES (?,?,?,?)")
        .bind(player.key.player_key, player.after.display_name, player.after.name_key, player.after.updated_at).run();
    await f.db.prepare("INSERT INTO wtarg_player_ids(source,source_id,player_key,is_primary) VALUES ('wta','1',?,1)")
        .bind(player.key.player_key).run();
    const operations = [known, itf, id("wta", "2", known.key.player_key)];
    await f.preflight(lease, operations);
    const delta = await f.call("delta", { ...lease, batchId: 0, operations });
    assert.equal(delta.status, 200, json(delta.data));
    await f.stage(lease, [delta.data.operationsHash]);
    const commit = { ...lease, identityEmail: "Review a possible match for Bea Uno." };
    const emails = () => f.db.prepare("SELECT payload_json FROM wta_snapshots WHERE kind='wtarg:update_email_pending'").all();
    assert.equal((await f.call("commit", commit)).status, 409);
    assert.deepEqual((await emails()).results, []);
    await f.upload(lease);
    assert.equal((await f.call("commit", commit)).data.identityQueued, true);
    assert.equal((await f.call("commit", commit)).data.identityQueued, true);
    const { results } = await emails();
    assert.equal(results.length, 1);
    const email = JSON.parse(results[0].payload_json);
    assert.deepEqual(email.events, []);
    assert.equal(email.body, "Review a possible match for Bea Uno.\n");
});

test("the verified release queues one email with the matching ranking and points audit", async t => {
    const f = await setup(t), lease = await f.claim();
    Object.assign(f.env, { WTARG_GMAIL_SENDER: "sender@example.test", WTARG_ALERT_RECIPIENT: "alerts@example.test",
        WTARG_GMAIL_CLIENT_ID: "client", WTARG_GMAIL_CLIENT_SECRET: "secret", WTARG_GMAIL_REFRESH_TOKEN: "refresh" });
    const week = "2026-11-09";
    const ranking = { action: "ranking", key: week, status: "confirmed_changed", text: "WTA rankings changed." };
    const pending = sourceEmail(f.env, `wta-${week}-ranking`, "WTARG WTA singles rankings", [ranking],
        now + 7200000, "1", []);
    await pending.statement.run();
    const commit = { ...lease, pointsEmail: { cutoff: week, body: "Points Breakdown\nOne discrepancy." },
        wtnEmail: "ITF profile has no valid singles WTN.",
        identityEmail: "Review a possible match for Ana Dos, ITF 800123",
        entryDuplicateEmail: "Duplicate players removed from W35 Santiago. Agostina Landa (QUAL / ALT)." };
    await f.stage(lease);
    assert.equal((await f.call("commit", commit)).status, 409);
    const messages = [];
    const deliver = time => sendPendingUpdateEmail(f.env, { now: time, fetcher: async (url, options) => {
        if (url.endsWith("/token")) return Response.json({ access_token: "access" });
        const message = Buffer.from(JSON.parse(options.body).raw, "base64url").toString();
        messages.push(Buffer.from(message.split("\r\n\r\n")[1], "base64").toString());
        return Response.json({ id: "gmail-accepted" });
    } });
    assert.equal(await deliver(now), undefined);
    await f.upload(lease);
    for (const retry of [false, true]) {
        const { data } = await f.call("commit", commit);
        assert.equal(data.pointsQueued, true);
        assert.equal(data.identityQueued, true);
        assert.equal(data.wtnQueued, true);
        assert.equal(data.entryDuplicatesQueued, true);
        assert.equal(!!data.alreadyCommitted, retry);
    }
    assert.equal(await deliver(now), true);
    assert.equal(await deliver(now), true);
    assert.equal(await deliver(now), true);
    assert.equal(await deliver(now), true);
    assert.equal(await deliver(now + 7200000), undefined);
    assert.deepEqual(messages, ["Duplicate players removed from W35 Santiago. Agostina Landa (QUAL / ALT).\n",
        "Review a possible match for Ana Dos, ITF 800123\n",
        "WTA rankings changed.\n\nPoints Breakdown\nOne discrepancy.\n",
        "ITF profile has no valid singles WTN.\n"]);
    assert.deepEqual((await f.call("update-email")).data.events, [ranking]);
});

test("the private WTA directory uses the collector lease and provider pace and returns only identity fields", async t => {
    const f = await setup(t), lease = await f.claim();
    assert.equal(lease.wtaDirectorySupported, true);
    const request = { ...lease, name: "behera", page: 0 };
    const upstream = t.mock.method(globalThis, "fetch", async url => {
        assert.equal(url.href, "https://api.wtatennis.com/tennis/players?name=behera&page=0&pageSize=100");
        return Response.json({ pageInfo: { page: 0, numEntries: 1, numPages: 1 },
            content: [{ id: 335401, fullName: "Disha Behera", countryCode: "IND", metadata: { extra: true } }] });
    });
    assert.equal((await f.call("wta-directory", { ...request, leaseToken: crypto.randomUUID() })).status, 409);
    assert.equal((await f.call("wta-directory", { ...request, page: -1 })).status, 400);
    assert.deepEqual((await f.call("wta-directory", request)).data, {
        granted: true, pageInfo: { page: 0, numPages: 1 },
        content: [{ id: 335401, fullName: "Disha Behera", countryCode: "IND" }],
    });
    assert.deepEqual((await f.call("wta-directory", request)).data, { granted: false, waitMs: 1000 });
    assert.equal(upstream.mock.callCount(), 1);
    upstream.mock.mockImplementation(async () => new Response("private response", { status: 401 }));
    assert.deepEqual((await f.call("wta-directory", request, now + 1000)).data, { granted: true, providerStatus: 401 });
    assert.deepEqual((await f.call("wta-directory", request, now + 2000)).data, { granted: false, waitMs: 59000 });
    assert.equal(upstream.mock.callCount(), 2);
});

test("directory results survive unchanged draws and require a successful review notification", async t => {
    const f = await setup(t);
    const cache = { "800565717": { checked: "2026-11-14", name: "Disha Behera", country: "IND",
        matches: { "335401": "Disha Behera" } } };
    const claim = async () => (await f.call("claim", { itfOnly: true })).data;
    const lease = await claim();
    assert.deepEqual(lease.wtaDirectoryCache, {});
    const body = { ...lease, state: "unchanged", wtaDirectory: cache, identityEmail: "Review WTA 335401" };
    assert.equal((await f.call("finish", { ...body, wtaDirectory: { bad: {} } })).status, 400);
    assert.equal((await f.call("finish", body)).data.identityQueued, undefined);
    const next = await claim();
    assert.deepEqual(next.wtaDirectoryCache, {});
    Object.assign(f.env, mailBindings);
    const saved = await f.call("finish", { ...body, ...next });
    assert.equal(saved.data.identityQueued, true);
    const repeat = await claim();
    assert.deepEqual(repeat.wtaDirectoryCache, cache);
    assert.equal((await f.call("finish", { ...body, wtaDirectory: {} })).status, 409);
    await f.call("finish", { ...repeat, state: "failed", wtaDirectory: {} });
    const retry = await claim();
    assert.deepEqual(retry.wtaDirectoryCache, cache);
    const empty = { ...cache, "800855977": { firstPlayed: "2026-11-14", name: "Prarthana Khedkar",
        country: "IND", matches: {} } };
    const invalid = { ...empty, "800855977": { ...empty["800855977"], firstPlayed: "2026-11-15" } };
    assert.equal((await f.call("finish", { ...retry, state: "unchanged", wtaDirectory: invalid })).status, 400);
    const noAlert = await f.call("finish", { ...retry, state: "unchanged", wtaDirectory: empty });
    assert.equal(noAlert.data.identityQueued, undefined);
    assert.deepEqual((await claim()).wtaDirectoryCache, empty);
});

test("unchanged draw checks can report missing aliases but failed jobs cannot queue identity emails", async t => {
    const f = await setup(t);
    Object.assign(f.env, { WTARG_GMAIL_SENDER: "sender@example.test", WTARG_ALERT_RECIPIENT: "alerts@example.test",
        WTARG_GMAIL_CLIENT_ID: "client", WTARG_GMAIL_CLIENT_SECRET: "secret", WTARG_GMAIL_REFRESH_TOKEN: "refresh" });
    const failed = await f.claim();
    await f.call("finish", { ...failed, state: "failed", identityEmail: "Discarded player", wtnEmail: "Failed run" });
    const lease = (await f.call("claim", { itfOnly: true }, now + 1000)).data;
    assert.equal(lease.wtnEmailSupported, true);
    const body = { ...lease, state: "unchanged", identityEmail: "Missing alias for Ana Dos", wtnEmail: "WTN unavailable" };
    const receipt = (await f.call("finish", body, now + 1000)).data;
    assert.equal(receipt.identityQueued, true);
    assert.equal(receipt.wtnQueued, true);
    const next = (await f.call("claim", { itfOnly: true }, now + 2000)).data;
    const repeat = { ...next, state: "unchanged", wtnEmail: body.wtnEmail };
    assert.equal((await f.call("finish", repeat, now + 2000)).data.wtnQueued, true);
    const { results } = await f.db.prepare("SELECT payload_json FROM wta_snapshots WHERE kind='wtarg:update_email_pending' ORDER BY scope").all();
    assert.equal(results.length, 2);
    assert.equal(JSON.parse(results[1].payload_json).subject, "WTARG singles WTN");
    assert.equal(JSON.parse(results[1].payload_json).body, "WTN unavailable\n");
    const email = JSON.parse(results[0].payload_json);
    assert.equal(email.subject, "WTARG player identities");
    assert.equal(email.body, "Missing alias for Ana Dos\n");
});

test("part uploads reserve both snapshot rows and exact retries never rewrite content or receipts", async t => {
    const f = await setup(t), lease = await f.claim();
    await f.stage(lease);
    const budget = async () => JSON.parse((await f.db.prepare("SELECT payload_json FROM wtarg_source_state WHERE source='wtarg:collector' " +
        "AND scope='write-budget:2026-11-14'").first()).payload_json).reserved;
    const before = await budget();
    const part = { ...lease, resource: "bootstrap", index: 0, text: f.texts.bootstrap };
    assert.equal((await f.call("part", part)).status, 200);
    assert.equal(await budget(), before + 4);
    const rows = () => f.db.prepare("SELECT kind,payload_json,fetched_at FROM wta_snapshots WHERE kind IN('wtarg:read_part','wtarg:read_part_meta') " +
        "AND scope=? ORDER BY kind").bind(`${nextId}:bootstrap:0`).all();
    const accepted = (await rows()).results;
    const retry = await f.call("part", part, now + 1000);
    assert.equal(retry.status, 200); assert.equal(retry.data.unchanged, true);
    assert.equal(await budget(), before + 4);
    assert.deepEqual((await rows()).results, accepted);
    await f.db.prepare("UPDATE wta_snapshots SET payload_json=? WHERE kind='wtarg:read_part_meta' AND scope=?")
        .bind(json({ sha256: hash("wrong"), bytes: Buffer.byteLength(part.text) }), `${nextId}:bootstrap:0`).run();
    assert.equal((await f.call("part", part, now + 2000)).status, 409);
    assert.equal(await budget(), before + 4);
});

test("accepted native degraded data publishes with a visible warning state", async t => {
    const f = await setup(t), lease = await f.claim();
    await f.stage(lease); await f.upload(lease);
    assert.equal((await f.call("commit", { ...lease, outcome: "partial" })).status, 400);
    const committed = await f.call("commit", { ...lease, outcome: "degraded" });
    assert.equal(committed.status, 200); assert.equal(committed.data.outcome, "degraded");
    const state = (await f.call("/wtarg/v1/status")).data;
    assert.equal(state.state, "partial"); assert.equal(state.currentReleaseId, nextId);
    assert.match(state.progress, /warnings/); assert.ok(state.lastSuccessAt);
});

test("new releases reuse only matching accepted immutable archive backing", async t => {
    const f = await setup(t);
    const baseline = f.manifest(oldId);
    baseline.resources.history.storage = "asset";
    await f.save("wtarg:read_manifest", oldId, baseline);
    await f.save("wtarg:read_accepted", oldId, { schemaVersion: 1, releaseId: oldId, manifestSha256: hash(json(baseline)) });
    const lease = await f.claim(), next = f.manifest();
    next.resources.history = { ...baseline.resources.history, assetReleaseId: oldId };
    await f.preflight(lease, [], next);
    const staged = await f.call("stage", { ...lease, manifest: next, sourceManifest: f.source, expectedBatches: 0, deltaHashes: [] });
    assert.equal(staged.status, 200, json(staged.data));
    const { history, ...dynamic } = f.texts;
    await f.upload(lease, dynamic);
    assert.equal((await f.call("commit", lease)).status, 200);
    f.env.WTARG_ASSETS = { async fetch(request) {
        assert.equal(new URL(request.url).pathname, `/wtarg-assets/${oldId}/history/0.json`);
        return Response.json({ text: history });
    } };
    const response = await wtargDataResponse(new Request(`https://example.workers.dev/wtarg/v1/releases/${nextId}/resources/history/parts/0`), f.env);
    assert.equal(response.status, 200); assert.deepEqual(await response.json(), { text: history });
    await f.call("gc", { limit: 50 }, now + 2 * 86400000);
    assert.ok(await f.db.prepare("SELECT payload_json FROM wta_snapshots WHERE kind='wtarg:read_accepted' AND scope=?").bind(oldId).first());
});

test("altered source manifests, checksums, authored files and static backing references are rejected", async t => {
    const f = await setup(t), lease = await f.claim();
    const bad = structuredClone(f.source); bad.files.pop();
    let response = await f.call("stage", { ...lease, manifest: f.manifest(), sourceManifest: bad, expectedBatches: 0, deltaHashes: [] });
    assert.equal(response.status, 400);
    for (const name of ["ao27_q_race.json", "united_cup_matches_arg.csv"]) {
        const changed = structuredClone(f.source);
        changed.files.find(file => file.name === name).rawSha256 = hash("changed");
        resealSource(changed);
        response = await f.call("stage", { ...lease, manifest: { ...f.manifest(), sourceVersion: changed.sourceVersion },
            sourceManifest: changed, expectedBatches: 0, deltaHashes: [] });
        assert.equal(response.status, 409); assert.match(response.data.error, /Authored/);
    }
    await f.stage(lease);
    assert.equal((await f.call("part", { ...lease, resource: "bootstrap", index: 0, text: "corrupt" })).status, 400);
    assert.equal((await f.call("source/blobs/" + f.part.sha256, { ...lease, sha256: f.part.sha256, bytes: 1, base64: "AA==" })).status, 400);
    const assetManifest = f.manifest(); assetManifest.resources.history = { ...assetManifest.resources.history, storage: "asset", assetReleaseId: hash("unknown") };
    response = await f.call("stage", { ...lease, manifest: assetManifest, sourceManifest: f.source, expectedBatches: 0, deltaHashes: [] });
    assert.equal(response.status, 409);
});

test("match-history start rejects invalid, naive and later-than-capture instants before staging", async t => {
    const f = await setup(t), lease = await f.claim();
    const capturedAt = "2026-11-14T12:00:00Z";
    for (const matchHistorySince of [null, 123, {}, "invalid", "2026-11-14", "2026-11-14T11:00:00",
        "2026-02-30T11:00:00Z", "2026-11-13T24:00:00Z", "0000-11-14T11:00:00Z",
        "2026-11-14T12:00:01Z", "2026-11-14T12:00:00.000001Z",
        "2026-11-14T13:00:01+01:00", "2026-11-14T11:00:01-01:00"]) {
        const source = { ...f.source, capturedAt, matchHistorySince };
        const response = await f.call("preflight", { ...lease, manifest: f.manifest(), sourceManifest: source,
            deltaBudget: { operations: 0, batches: 0, bytes: 0 } });
        assert.equal(response.status, 400, json({ matchHistorySince, response: response.data }));
        assert.match(response.data.error, /source manifest/);
    }
    assert.equal(await f.db.prepare("SELECT 1 FROM wta_snapshots WHERE kind='wtarg:collector_preflight'").first(), null);
    assert.equal((await f.call("source")).data.manifest.matchHistorySince, undefined);
});

test("match-history start compares aware offsets as instants and survives accepted checkpoint storage", async t => {
    const f = await setup(t), lease = await f.claim();
    const source = { ...f.source, capturedAt: "2026-11-14T12:00:00.123456Z", matchHistorySince: "2026-11-14T13:00:00.123456+01:00" };
    await f.stage(lease, [], f.texts, source);
    await f.upload(lease);
    assert.equal((await f.call("commit", lease)).status, 200);
    const accepted = (await f.call("source")).data.manifest;
    assert.equal(accepted.matchHistorySince, source.matchHistorySince);
    assert.equal(accepted.capturedAt, source.capturedAt);
});

test("match-history start requires capture metadata while legacy checkpoints remain compatible", async t => {
    const f = await setup(t), lease = await f.claim();
    const source = { ...f.source, matchHistorySince: "2026-11-13T12:00:00Z" };
    const body = { ...lease, manifest: f.manifest(), sourceManifest: source,
        deltaBudget: { operations: 0, batches: 0, bytes: 0 } };
    assert.equal((await f.call("preflight", body)).status, 400);
    for (const capturedAt of [null, 123, "2026-11-14T12:00:00", "2026-02-30T12:00:00Z"]) {
        const response = await f.call("preflight", { ...body, sourceManifest: { ...source, capturedAt } });
        assert.equal(response.status, 400, json({ capturedAt, response: response.data }));
    }
    await f.preflight(lease);
    assert.equal(f.source.matchHistorySince, undefined);
    assert.equal(f.source.capturedAt, undefined);
});

function resealSource(source) {
    source.totalRawBytes = source.files.reduce((sum, file) => sum + file.rawBytes, 0);
    source.totalGzipBytes = source.files.reduce((sum, file) => sum + file.gzipBytes, 0);
    source.sourceVersion = hash(json([...source.files].sort((a, b) => a.name < b.name ? -1 : a.name > b.name ? 1 : 0)
        .map(file => ({ name: file.name, bytes: file.rawBytes, sha256: file.rawSha256 }))));
    return source;
}

function retireAo(source) {
    return resealSource({ ...structuredClone(source), inventoryVersion: 2, sourceRevision: "b".repeat(40),
        files: source.files.filter(file => !["ao27_md_race.json", "ao27_q_race.json"].includes(file.name)) });
}

test("AO retirement requires its reviewed revision and preserves legacy checkpoint recovery through cleanup", async t => {
    const f = await setup(t), retired = [];
    f.source.inventoryVersion = 1;
    for (const file of f.source.files.filter(file => /^ao27_/.test(file.name))) {
        const raw = Buffer.from(json({ original: file.name })), packed = gzipSync(raw);
        const part = { sha256: hash(packed), bytes: packed.length };
        Object.assign(file, { rawSha256: hash(raw), rawBytes: raw.length, gzipSha256: hash(packed),
            gzipBytes: packed.length, parts: [part] });
        await f.save("wtarg:source_blob", part.sha256, { ...part, base64: packed.toString("base64") });
        retired.push({ file: file.name, part, raw });
    }
    resealSource(f.source);
    await f.save("wtarg:source_manifest", f.source.sourceVersion, f.source);
    await f.save("wtarg:source_current", "global", { schemaVersion: 1, sourceVersion: f.source.sourceVersion });
    const old = f.manifest(oldId);
    await f.save("wtarg:read_manifest", oldId, old);
    await f.save("wtarg:read_accepted", oldId, { schemaVersion: 1, releaseId: oldId, manifestSha256: hash(json(old)) });
    const lease = await f.claim(), active = retireAo(f.source);
    const release = { ...f.manifest(), sourceVersion: active.sourceVersion };
    const body = { ...lease, manifest: release, sourceManifest: active,
        deltaBudget: { operations: 0, batches: 0, bytes: 0 } };
    let response = await f.call("preflight", body);
    assert.equal(response.status, 409); assert.match(response.data.error, /Authored/);
    f.env.WTARG_AUTHORED_REVISION = "c".repeat(40);
    assert.equal((await f.call("preflight", body)).status, 409);
    f.env.WTARG_AUTHORED_REVISION = active.sourceRevision;
    await f.preflight(lease, [], release, active);
    await f.stage(lease, [], f.texts, active);
    await f.upload(lease);
    assert.equal((await f.call("commit", lease)).status, 200);
    const current = (await f.call("source")).data.manifest;
    assert.equal(current.inventoryVersion, 2); assert.equal(current.files.length, 46);
    assert.ok(!current.files.some(file => /^ao27_/.test(file.name)));
    await f.cleanup(now + 1000);
    const previous = JSON.parse((await f.db.prepare("SELECT payload_json FROM wta_snapshots " +
        "WHERE kind='wtarg:source_previous' AND scope='global'").first()).payload_json);
    const prior = JSON.parse((await f.db.prepare("SELECT payload_json FROM wta_snapshots " +
        "WHERE kind='wtarg:source_manifest' AND scope=?").bind(previous.checkpointId).first()).payload_json);
    assert.equal(prior.files.length, 48);
    for (const record of retired) {
        assert.ok(prior.files.some(file => file.name === record.file));
        response = await f.call("source/blobs/" + record.part.sha256);
        assert.equal(response.status, 200);
        assert.equal(response.data.base64, gzipSync(record.raw).toString("base64"));
    }
    await f.save("wtarg:source_current", "global", previous);
    await f.save("wtarg:read_current", "global", { schemaVersion: 1, releaseId: oldId });
    assert.equal((await f.call("source")).data.manifest.files.length, 48);
});

test("new collector updates cannot resurrect the retired inventory after an approved transition", async t => {
    const f = await setup(t), lease = await f.claim(), active = retireAo(f.source);
    f.env.WTARG_AUTHORED_REVISION = active.sourceRevision;
    await f.stage(lease, [], f.texts, active); await f.upload(lease);
    assert.equal((await f.call("commit", lease)).status, 200);
    const next = await f.claim(now + 2 * 60 * 60 * 1000);
    f.env.WTARG_AUTHORED_REVISION = f.source.sourceRevision;
    const response = await f.call("preflight", { ...next, manifest: { ...f.manifest(hash("resurrection")),
        sourceVersion: f.source.sourceVersion }, sourceManifest: f.source,
        deltaBudget: { operations: 0, batches: 0, bytes: 0 } }, now + 2 * 60 * 60 * 1000);
    assert.equal(response.status, 409); assert.match(response.data.error, /reintroduced/);
});

test("version 3 retires the ITF ranking file from a version 2 checkpoint", async t => {
    const f = await setup(t), version2 = retireAo(f.source);
    await f.save("wtarg:source_manifest", version2.sourceVersion, version2);
    await f.save("wtarg:source_current", "global", { schemaVersion: 1, sourceVersion: version2.sourceVersion });
    const lease = await f.claim();
    const active = resealSource({ ...version2, inventoryVersion: 3,
        files: version2.files.filter(file => file.name !== "itf_rankings_cache.json") });
    const release = { ...f.manifest(), sourceVersion: active.sourceVersion };
    await f.preflight(lease, [], release, active);
    await f.stage(lease, [], f.texts, active);
    await f.upload(lease);
    assert.equal((await f.call("commit", lease)).status, 200);
    assert.deepEqual((await f.call("source")).data.manifest, active);
});

for (const invalid of ["missing-version", "legacy-version", "legacy-files", "missing-active", "unknown-file", "string-version"]) {
    test(`checkpoint inventories reject ${invalid} during retirement`, async t => {
        const f = await setup(t), lease = await f.claim();
        const source = invalid === "legacy-files" ? structuredClone(f.source) : retireAo(f.source);
        source.inventoryVersion = 2;
        if (invalid === "missing-version") delete source.inventoryVersion;
        if (invalid === "legacy-version") source.inventoryVersion = 1;
        if (invalid === "missing-active") source.files.pop();
        if (invalid === "unknown-file") source.files[0] = { ...source.files[0], name: "unreviewed.json" };
        if (invalid === "string-version") source.inventoryVersion = "2";
        resealSource(source);
        f.env.WTARG_AUTHORED_REVISION = source.sourceRevision;
        const response = await f.call("preflight", { ...lease, manifest: { ...f.manifest(), sourceVersion: source.sourceVersion },
            sourceManifest: source, deltaBudget: { operations: 0, batches: 0, bytes: 0 } });
        assert.equal(response.status, 400, json(response.data));
    });
}

test("explicit identity corrections require approval of their exact reviewed Git revision", async t => {
    const f = await setup(t), lease = await f.claim();
    const source = { ...f.source, gitIdentityHash: hash("reviewed registry"), identityPatchRevision: f.source.sourceRevision };
    const body = { ...lease, manifest: f.manifest(), sourceManifest: source, expectedBatches: 0, deltaHashes: [] };
    assert.equal((await f.call("stage", body)).status, 409);
    f.env.WTARG_AUTHORED_REVISION = source.sourceRevision;
    await f.preflight(lease, [], body.manifest, source);
    assert.equal((await f.call("stage", body)).status, 200);
    await f.upload(lease);
    assert.equal((await f.call("commit", lease)).status, 200);
    assert.equal((await f.call("source")).data.manifest.identityPatchRevision, source.sourceRevision);
});

test("canonical-key compatibility metadata is bounded and rejects cycles", async t => {
    const f = await setup(t), lease = await f.claim();
    const body = { ...lease, manifest: f.manifest(), sourceManifest: { ...f.source,
        canonicalKeyOverrides: { "itf:800123456": "wta:123", "wta:123": "itf:800123456" } }, expectedBatches: 0, deltaHashes: [] };
    assert.equal((await f.call("stage", body)).status, 400);
    body.sourceManifest.canonicalKeyOverrides = { "itf:800123456": "wta:123" };
    await f.preflight(lease, [], body.manifest, body.sourceManifest);
    assert.equal((await f.call("stage", body)).status, 200);
});

test("tournament history survives a saved checkpoint and rejects cross-edition mappings", async t => {
    const f = await setup(t), lease = await f.claim();
    const identity = "wta:1176:2026:2026-11-09";
    const history = { keys: { [identity]: "wta:1176:2026:angola-ladies-open-luanda-ang" }, regions: { [hash("metric")]: "ANG" } };
    const source = { ...f.source, tournamentHistory: history };
    const body = { ...lease, manifest: f.manifest(), sourceManifest: source, expectedBatches: 0, deltaHashes: [] };
    source.tournamentHistory = { ...history, keys: { [identity]: "wta:1075:2026:wuhan" } };
    assert.equal((await f.call("stage", body)).status, 400);
    source.tournamentHistory = { ...history, regions: { [hash("metric")]: "é".repeat(65) } };
    assert.equal((await f.call("stage", body)).status, 400);
    source.tournamentHistory = history;
    await f.preflight(lease, [], body.manifest, source);
    assert.equal((await f.call("stage", body)).status, 200);
    await f.upload(lease);
    assert.equal((await f.call("commit", lease)).status, 200);
    assert.deepEqual((await f.call("source")).data.manifest.tournamentHistory, history);
});

test("failed normalized changes remain unpublished and must be undone before a new provider job", async t => {
    const f = await setup(t), lease = await f.claim();
    const after = { player_key: "fixture:1", display_name: "Fixture Player", name_key: "fixture player", presentation_name: "",
        country: "ARG", dob: null, profile_json: "{}", updated_at: "2026-11-14T12:00:00Z" };
    const operations = [{ table: "wtarg_players", key: { player_key: after.player_key }, before: null, after }];
    await f.preflight(lease, operations);
    const delta = await f.call("delta", { ...lease, batchId: 0, operations });
    assert.equal(delta.status, 200, json(delta.data)); assert.match(delta.data.operationsHash, /^[a-f0-9]{64}$/);
    assert.equal((await f.call("finish", { ...lease, state: "partial" })).data.needsRollback, true);
    assert.equal((await f.call("pace", { ...lease, provider: "itf", kind: "api" })).status, 409);
    const recovered = await f.call("rollback", lease);
    assert.equal(recovered.data.complete, true);
    assert.equal((await f.db.prepare("SELECT count(*) AS count FROM wtarg_players").first()).count, 0);
    assert.equal((await f.claim(now + 1000)).jobId, null);
    assert.equal((await f.call("/wtarg/v1/status")).data.currentReleaseId, oldId);
});

test("expired collectors are fenced and the next claimant first repairs their pending index writes", async t => {
    const f = await setup(t), lease = await f.claim();
    const after = { player_key: "fixture:2", display_name: "Fixture Two", name_key: "fixture two", presentation_name: "",
        country: "ARG", dob: null, profile_json: "{}", updated_at: "2026-11-14T12:00:00Z" };
    const operations = [{ table: "wtarg_players", key: { player_key: after.player_key }, before: null, after }];
    await f.preflight(lease, operations);
    assert.equal((await f.call("delta", { ...lease, batchId: 0, operations })).status, 200);
    const recovery = await f.claim(now + 180001);
    assert.equal(recovery.repairing, true); assert.equal(recovery.jobId, lease.jobId); assert.notEqual(recovery.leaseToken, lease.leaseToken);
    assert.equal((await f.call("heartbeat", lease, now + 180001)).status, 409);
    assert.equal((await f.call("pace", { ...recovery, provider: "itf", kind: "api" }, now + 180001)).status, 409);
    assert.equal((await f.call("rollback", recovery, now + 180001)).data.complete, true);
});

test("independent profile checkpoints concern singles only and survive a failed main cycle", async t => {
    const f = await setup(t), lease = await f.claim();
    const observation = { source: "profile", wtn: 11.2, retrieved_at: "2026-11-14",
        profile_url: "https://www.itftennis.com/en/players/fixture/800123456/arg/wt/s/overview/" };
    assert.equal((await f.call("wtn", { ...lease, observations: [{ playerId: "800123456", observation }] })).data.saved, 1);
    assert.equal((await f.call("wtn", { ...lease, observations: [{ playerId: "800123456", observation: { ...observation, discipline: "D" } }] })).status, 400);
    assert.equal((await f.call("wtn", { ...lease, observations: [{ playerId: "800123456", observation: { ...observation, source: "entry_list" } }] })).status, 400);
    assert.equal((await f.call("wtn", { ...lease, observations: [{ playerId: "800123456", observation: { ...observation, retrieved_at: "2026-11-15" } }] })).status, 400);
    await f.call("finish", { ...lease, state: "failed" });
    const restored = await f.call("source"); assert.equal(restored.data.wtnObservations["800123456"].wtn, 11.2);
    assert.equal(restored.data.manifest.sourceVersion, f.source.sourceVersion);
});

test("preflight leaves the saved release intact when the full update exceeds today's remaining reserve", async t => {
    const f = await setup(t);
    const nearMidnight = Date.parse("2026-11-14T23:59:59Z");
    const lease = await f.claim(nearMidnight);
    const reserved = 59902;
    await f.db.prepare("INSERT INTO wtarg_source_state(source,scope,payload_json) VALUES('wtarg:collector',?,?) " +
        "ON CONFLICT(source,scope) DO UPDATE SET payload_json=excluded.payload_json")
        .bind("write-budget:2026-11-14", json({ reserved })).run();
    const budget = await f.call("write-budget", undefined, nearMidnight);
    assert.equal(budget.status, 200);
    assert.deepEqual(budget.data, { utcDate: "2026-11-14", limit: DEFAULT_COLLECTOR_WRITE_BUDGET,
        reserved, remaining: DEFAULT_COLLECTOR_WRITE_BUDGET - reserved });
    assert.equal((await f.call("write-budget", undefined, nearMidnight, { headers: { Authorization: "" } })).status, 401);
    const body = { ...lease, manifest: f.manifest(), sourceManifest: f.source,
        deltaBudget: { operations: 5687, batches: 711, bytes: 1000000 } };
    const refused = await f.call("preflight", body, nearMidnight);
    assert.equal(refused.status, 429);
    assert.match(refused.data.error, /daily write reserve/);
    assert.equal(await f.db.prepare("SELECT 1 FROM wta_snapshots WHERE kind='wtarg:collector_preflight' AND scope=?")
        .bind(lease.jobId).first(), null);
    assert.equal((await f.call("/wtarg/v1/status", undefined, nearMidnight)).data.currentReleaseId, oldId);
    assert.deepEqual((await f.call("write-budget", undefined, nearMidnight + 1000)).data,
        { utcDate: "2026-11-15", limit: DEFAULT_COLLECTOR_WRITE_BUDGET, reserved: 0, remaining: DEFAULT_COLLECTOR_WRITE_BUDGET });
    assert.equal(await f.db.prepare("SELECT 1 FROM wtarg_source_state WHERE source='wtarg:collector' AND scope=?")
        .bind("write-budget:2026-11-15").first(), null);
    const accepted = await f.call("preflight", body, nearMidnight + 1000);
    assert.equal(accepted.status, 200, json(accepted.data));
    assert.equal(accepted.data.reservedWrites, 62558 + 20 + 4 * Object.keys(f.texts).length);
    assert.deepEqual(refused.data.writeReservation, { normalizedBatches: 62558, sourceUploads: 0,
        publicUploads: 4 * Object.keys(f.texts).length, releaseMetadata: 20 });
    assert.deepEqual(accepted.data.writeReservation, refused.data.writeReservation);
});

test("the December 14 reserve allows the full plan and expires at midnight UTC", async t => {
    const f = await setup(t);
    const start = Date.parse("2026-12-14T00:00:00Z"), end = Date.parse("2026-12-15T00:00:00Z");
    assert.equal((await f.call("write-budget", undefined, start - 1)).data.limit, DEFAULT_COLLECTOR_WRITE_BUDGET);
    const lease = await f.claim(start);
    await f.db.prepare("UPDATE wtarg_source_state SET payload_json='{\"reserved\":39280}' " +
        "WHERE source='wtarg:collector' AND scope='write-budget:2026-12-14'").run();
    const budget = await f.call("write-budget", undefined, start);
    assert.deepEqual(budget.data, { utcDate: "2026-12-14", limit: 83000, reserved: 39280, remaining: 43720 });
    const approval = await f.call("preflight", { ...lease, manifest: f.manifest(), sourceManifest: f.source,
        deltaBudget: { operations: 3765, batches: 471, bytes: 1000000 } }, start);
    assert.equal(approval.status, 200, json(approval.data));
    assert(approval.data.reservedWrites > DEFAULT_COLLECTOR_WRITE_BUDGET - budget.data.reserved);
    assert.equal((await f.call("write-budget", undefined, end - 1)).data.limit, 83000);
    assert.equal((await f.call("write-budget", undefined, end)).data.limit, DEFAULT_COLLECTOR_WRITE_BUDGET);
    f.env.WTARG_DAILY_WRITE_BUDGET = "60000";
    assert.equal((await f.call("write-budget", undefined, start)).data.limit, 60000);
});

test("the December 15 reserve is only available to website publications that day", async t => {
    const f = await setup(t);
    const start = Date.parse("2026-12-15T00:00:00Z"), end = Date.parse("2026-12-16T00:00:00Z");
    const scheduled = await f.claim(start);
    const seedBudget = (day, reserved) => f.db.prepare(
        "INSERT INTO wtarg_source_state(source,scope,payload_json) VALUES('wtarg:collector',?,?) " +
        "ON CONFLICT(source,scope) DO UPDATE SET payload_json=excluded.payload_json",
    ).bind(`write-budget:${day}`, json({ reserved })).run();
    const plan = { manifest: f.manifest(), sourceManifest: f.source, deltaBudget: { operations: 0, batches: 0, bytes: 0 } };
    await seedBudget("2026-12-15", 80064);
    assert.equal((await f.call("preflight", { ...scheduled, ...plan, websiteOnly: true }, start)).status, 429);
    assert.equal((await f.call("gc", { limit: 20, websiteOnly: true }, start)).status, 429);
    await f.call("finish", { ...scheduled, state: "failed" }, start);

    await f.cleanup(start, true);
    const result = await f.call("claim", { websiteOnly: true }, start);
    assert.equal(result.status, 200);
    const lease = result.data;
    assert.ok(lease.jobId);
    await f.cleanup(start, true);
    assert.deepEqual((await f.call("write-budget", undefined, start)).data,
        { utcDate: "2026-12-15", limit: 80000, reserved: 80088, remaining: 0 });
    f.env.WTARG_DAILY_WRITE_BUDGET = "60000";
    assert.equal((await f.call("preflight", { ...lease, ...plan }, start)).status, 429);
    delete f.env.WTARG_DAILY_WRITE_BUDGET;
    const release = await f.stage(lease, [], f.texts, f.source, start);
    await f.upload(lease, f.texts, start);
    assert.equal((await f.call("commit", { ...lease, outcome: "success" }, start)).data.releaseId, release.releaseId);
    await f.cleanup(start, true);
    const tomorrow = (await f.call("claim", { websiteOnly: true }, end)).data;
    assert.ok(tomorrow.jobId);
    await f.cleanup(end);
    await seedBudget("2026-12-16", 80000);
    assert.equal((await f.call("preflight", { ...tomorrow, ...plan }, end)).status, 429);
});

test("the January 1 reserve covers only website publication above the existing daily balance", async t => {
    const f = await setup(t);
    const start = Date.parse("2027-01-01T00:00:00Z"), end = Date.parse("2027-01-02T00:00:00Z");
    const seedBudget = (day, reserved) => f.db.prepare(
        "INSERT INTO wtarg_source_state(source,scope,payload_json) VALUES('wtarg:collector',?,?) " +
        "ON CONFLICT(source,scope) DO UPDATE SET payload_json=excluded.payload_json",
    ).bind(`write-budget:${day}`, json({ reserved })).run();
    await seedBudget("2027-01-01", 81738);
    assert.equal((await f.call("gc", { limit: 50 }, start)).status, 429);
    f.env.WTARG_DAILY_WRITE_BUDGET = "60000";
    assert.equal((await f.call("gc", { limit: 50, websiteOnly: true }, start)).status, 429);
    f.env.WTARG_DAILY_WRITE_BUDGET = "80000";
    await f.cleanup(start, true);
    const lease = (await f.call("claim", { websiteOnly: true }, start)).data;
    assert.ok(lease.jobId);
    await f.cleanup(start, true);
    const release = await f.stage(lease, [], f.texts, f.source, start);
    await f.upload(lease, f.texts, start);
    assert.equal((await f.call("commit", { ...lease, outcome: "success" }, start)).data.releaseId, release.releaseId);
    await f.cleanup(start, true);
    await seedBudget("2027-01-01", 86000);
    assert.equal((await f.call("gc", { limit: 50, websiteOnly: true }, end - 1)).status, 429);
    await seedBudget("2027-01-02", 80000);
    assert.equal((await f.call("gc", { limit: 50, websiteOnly: true }, end)).status, 429);
});

test("a paid publication uses a separate reserve for the approved day only", async t => {
    const f = await setup(t);
    const start = Date.parse("2027-01-02T00:00:00Z");
    const end = Date.parse("2027-01-03T00:00:00Z");
    f.env.WTARG_PAID_PUBLICATION_DATE = "2027-01-02";
    const seedBudget = day => f.db.prepare(
        "INSERT INTO wtarg_source_state(source,scope,payload_json) VALUES('wtarg:collector',?,?)",
    ).bind(`write-budget:${day}`, json({ reserved: 80000 })).run();
    await seedBudget("2027-01-02");
    assert.equal((await f.call("gc", { limit: 50 }, start)).status, 429);
    await f.cleanup(start, true);
    const lease = (await f.call("claim", { websiteOnly: true }, start)).data;
    assert.equal(lease.paidPublication, true);
    await f.cleanup(start, true);
    const plan = { ...lease, manifest: f.manifest(), sourceManifest: f.source,
        deltaBudget: { operations: 6300, batches: 788, bytes: 1900000 } };
    const approved = await f.call("preflight", plan, start);
    assert.equal(approved.status, 200, json(approved.data));
    assert.equal((await f.call("write-budget", undefined, start)).data.reserved, 80000);
    await f.call("finish", { ...lease, state: "failed" }, start);
    await seedBudget("2027-01-03");
    assert.equal((await f.call("gc", { limit: 50, websiteOnly: true }, end)).status, 429);
});

test("write budget exhaustion keeps the old accepted version and does not prevent prepaid rollback", async t => {
    const f = await setup(t), lease = await f.claim();
    const after = { player_key: "fixture:budget", display_name: "Budget Fixture", name_key: "budget fixture", presentation_name: "",
        country: "ARG", dob: null, profile_json: "{}", updated_at: "2026-11-14T12:00:00Z" };
    const operations = [{ table: "wtarg_players", key: { player_key: after.player_key }, before: null, after }];
    await f.preflight(lease, operations);
    const batch = await f.call("delta", { ...lease, batchId: 0, operations });
    assert.equal(batch.status, 200);
    await f.stage(lease, [batch.data.operationsHash]);
    f.env.WTARG_DAILY_WRITE_BUDGET = "1000";
    await f.db.prepare("UPDATE wtarg_source_state SET payload_json='{\"reserved\":1000}' WHERE source='wtarg:collector' AND scope='write-budget:2026-11-14'").run();
    assert.equal((await f.call("part", { ...lease, resource: "bootstrap", index: 0, text: f.texts.bootstrap })).status, 429);
    assert.equal((await f.call("/wtarg/v1/status")).data.currentReleaseId, oldId);
    assert.equal((await f.call("finish", { ...lease, state: "partial" })).data.needsRollback, true);
    assert.equal((await f.call("rollback", lease)).data.complete, true);
    assert.equal((await f.db.prepare("SELECT count(*) AS count FROM wtarg_players").first()).count, 0);
});

test("a negative profile check retains newer positive evidence and its original observation date", async t => {
    const f = await setup(t), lease = await f.claim();
    const profile = "https://www.itftennis.com/en/players/fixture/800123456/arg/wt/s/overview/";
    const fresh = { source: "profile", wtn: 11.2, observed_on: "2026-11-13", retrieved_at: "2026-11-13", profile_url: profile };
    const negative = { source: "entry_list", wtn: 14.6, observed_on: "2026-11-09", retrieved_at: "2026-11-09",
        no_wtn_checked_at: "2026-11-14", last_profile_url: profile };
    assert.equal((await f.call("wtn", { ...lease, observations: [{ playerId: "800123456", observation: fresh }] })).status, 200);
    assert.equal((await f.call("wtn", { ...lease, observations: [{ playerId: "800123456", observation: negative }] })).status, 200);
    const saved = (await f.call("source")).data.wtnObservations["800123456"];
    assert.equal(saved.wtn, 11.2); assert.equal(saved.observed_on, "2026-11-13");
    assert.equal(saved.retrieved_at, "2026-11-13"); assert.equal(saved.no_wtn_checked_at, "2026-11-14");
});

test("private singles checkpoint pages are bounded and do not lose later identities", async t => {
    const f = await setup(t), lease = await f.claim();
    for (let index = 0; index < 51; index++) await f.save("wtarg:verified_wtn", String(800123000 + index), {
        observation: { name: "Profile " + index, source: "profile", wtn: 12.1, retrieved_at: "2026-11-14" },
    });
    const first = (await f.call("source")).data;
    assert.equal(Object.keys(first.wtnObservations).length, 50); assert.match(first.nextWtnCursor, /^800/);
    const second = (await f.call("wtn-page", { ...lease, cursor: first.nextWtnCursor })).data;
    assert.equal(Object.keys(second.wtnObservations).length, 1); assert.equal(second.nextWtnCursor, null);
    assert.equal((await f.call("wtn-page", { ...lease, cursor: "../private" })).status, 400);
});

test("bounded cleanup preserves accepted source/read data, independent WTN, recovery journals and other applications", async t => {
    const f = await setup(t), lease = await f.claim();
    await f.stage(lease); await f.upload(lease);
    await f.call("finish", { ...lease, state: "failed" });
    await f.save("wtarg:source_blob", hash("unreferenced"), { bytes: 1, base64: "AA==", sha256: hash("unreferenced") });
    await f.save("wtarg:verified_wtn", "800123456", { observation: { wtn: 11.2, source: "profile", retrieved_at: "2026-11-14" } });
    await f.save("wtarg:delta_journal", "interrupted-job:000000", { schemaVersion: 1, operations: [] });
    await f.save("calendar", "global", { otherApplication: true });
    for (let index = 0; index < 3; index++) {
        const result = await f.call("gc", { limit: 20 }, now + 2 * 86400000);
        assert.equal(result.status, 200, json(result.data)); assert.ok(result.data.deleted <= 20);
    }
    assert.equal((await f.db.prepare("SELECT count(*) AS count FROM wta_snapshots WHERE kind='wtarg:source_blob' AND scope=?").bind(f.part.sha256).first()).count, 1);
    assert.equal((await f.db.prepare("SELECT count(*) AS count FROM wta_snapshots WHERE kind='wtarg:source_blob' AND scope=?").bind(hash("unreferenced")).first()).count, 0);
    for (const kind of ["wtarg:verified_wtn", "wtarg:delta_journal", "calendar"]) {
        assert.equal((await f.db.prepare("SELECT count(*) AS count FROM wta_snapshots WHERE kind=?").bind(kind).first()).count, 1);
    }
    assert.equal((await f.call("source")).data.manifest.sourceVersion, f.source.sourceVersion);
    assert.equal((await f.call("/wtarg/v1/status")).data.currentReleaseId, oldId);
    assert.equal((await f.call("gc", { limit: 51 })).status, 400);
});

test("a complete guarded cleanup and immutable storage plan are required before normalized changes", async t => {
    const f = await setup(t), lease = (await f.call("claim", {})).data;
    const operations = [playerOperation("fixture:preflight")];
    const request = { ...lease, manifest: f.manifest(), sourceManifest: f.source,
        deltaBudget: { operations: 1, batches: 1, bytes: Buffer.byteLength(json(operations)) } };
    assert.equal((await f.call("preflight", request)).status, 409);
    assert.equal((await f.call("delta", { ...lease, batchId: 0, operations })).status, 409);
    assert.equal((await f.db.prepare("SELECT count(*) AS count FROM wtarg_players").first()).count, 0);
    await f.cleanup();
    const approved = await f.call("preflight", request);
    assert.equal(approved.status, 200, json(approved.data));
    const snapshotRows = () => f.db.prepare("SELECT kind,scope,payload_json,fetched_at FROM wta_snapshots ORDER BY kind,scope").all();
    const beforeRetry = (await snapshotRows()).results;
    const retry = await f.call("preflight", request, now + 1000);
    assert.equal(retry.status, 200); assert.equal(retry.data.unchanged, true);
    assert.deepEqual((await snapshotRows()).results, beforeRetry);
    const altered = { ...request, manifest: { ...request.manifest, preparedAt: new Date(now + 1000).toISOString() } };
    assert.equal((await f.call("preflight", altered)).status, 409);
    assert.equal((await f.call("delta", { ...lease, batchId: 0, operations })).status, 200);
});

test("near-cap and unknown database sizes stop before publication or normalized mutation", async t => {
    const f = await setup(t), lease = await f.claim();
    const operations = [playerOperation("fixture:capacity")];
    const request = { ...lease, manifest: f.manifest(), sourceManifest: f.source,
        deltaBudget: { operations: 1, batches: 1, bytes: Buffer.byteLength(json(operations)) } };
    f.env.ENTRY_LISTS_DB = storageProbe(f.db, 390000000);
    const blocked = await f.call("preflight", request);
    assert.equal(blocked.status, 507, json(blocked.data));
    assert.match(blocked.data.error, /storage|reserve/);
    f.env.ENTRY_LISTS_DB = storageProbe(f.db, undefined);
    assert.equal((await f.call("storage")).status, 503);
    assert.equal((await f.call("preflight", request)).status, 503);
    assert.equal((await f.db.prepare("SELECT count(*) AS count FROM wtarg_players").first()).count, 0);
    assert.equal((await f.db.prepare("SELECT count(*) AS count FROM wta_snapshots WHERE kind='wtarg:collector_preflight'").first()).count, 0);
    f.env.ENTRY_LISTS_DB = f.db;
    assert.equal((await f.call("/wtarg/v1/status")).data.currentReleaseId, oldId);
    const storage = await f.call("storage");
    assert.equal(storage.status, 200); assert.ok(storage.data.databaseBytes > 0);
    assert.equal(storage.data.limitBytes, 400000000);
    assert.equal(storage.data.recoveryReserveBytes, 32 * 1024 * 1024);
});

test("capacity is rechecked after preflight while saved data and retry receipts remain intact", async t => {
    const f = await setup(t), lease = await f.claim();
    await f.stage(lease);
    const part = { ...lease, resource: "bootstrap", index: 0, text: f.texts.bootstrap };
    f.env.ENTRY_LISTS_DB = storageProbe(f.db, 390000000);
    assert.equal((await f.call("part", part)).status, 507);
    assert.equal((await f.db.prepare("SELECT count(*) AS count FROM wta_snapshots WHERE kind='wtarg:read_part' AND scope=?")
        .bind(`${nextId}:bootstrap:0`).first()).count, 0);
    f.env.ENTRY_LISTS_DB = f.db;
    assert.equal((await f.call("part", part)).status, 200);
    f.env.ENTRY_LISTS_DB = storageProbe(f.db, undefined);
    const retry = await f.call("part", part, now + 1000);
    assert.equal(retry.status, 200); assert.equal(retry.data.unchanged, true);
});

test("unchanged D1 resources reuse initial accepted parts without requiring collector receipts", async t => {
    const f = await setup(t);
    for (const [resource, text] of Object.entries(f.texts)) await f.save("wtarg:read_part", `${oldId}:${resource}:0`, { text });
    const lease = await f.claim(), release = f.manifest();
    for (const resource of Object.values(release.resources)) resource.d1ReleaseId = oldId;
    await f.preflight(lease, [], release);
    assert.equal((await f.call("stage", { ...lease, manifest: release, sourceManifest: f.source,
        expectedBatches: 0, deltaHashes: [] })).status, 200);
    assert.equal((await f.call("part", { ...lease, resource: "history", index: 0, text: f.texts.history })).status, 400);
    const committed = await f.call("commit", lease);
    assert.equal(committed.status, 200, json(committed.data));
    assert.equal((await f.db.prepare("SELECT count(*) AS count FROM wta_snapshots WHERE kind='wtarg:read_part' AND scope>=? AND scope<?")
        .bind(`${nextId}:`, `${nextId};`).first()).count, 0);
    const response = await wtargDataResponse(new Request(`https://example.workers.dev/wtarg/v1/releases/${nextId}/resources/bootstrap/parts/0`), f.env);
    assert.equal(response.status, 200); assert.deepEqual(await response.json(), { text: f.texts.bootstrap });
});

test("expired unpublished stages are reclaimed before another provider cycle while accepted data survives", async t => {
    const f = await setup(t), lease = await f.claim();
    await f.stage(lease); await f.upload(lease);
    await f.cleanup(now + 180001);
    assert.equal((await f.db.prepare("SELECT count(*) AS count FROM wta_snapshots WHERE kind='wtarg:read_part' AND scope>=? AND scope<?")
        .bind(`${nextId}:`, `${nextId};`).first()).count, 0);
    assert.equal((await f.db.prepare("SELECT count(*) AS count FROM wta_snapshots WHERE kind='wtarg:source_blob' AND scope=?")
        .bind(f.part.sha256).first()).count, 1);
    assert.equal((await f.call("/wtarg/v1/status", undefined, now + 180001)).data.currentReleaseId, oldId);
});

test("cleanup retains interrupted undo evidence until rollback finishes", async t => {
    const f = await setup(t), lease = await f.claim();
    const operations = [playerOperation("fixture:undo-storage")];
    await f.preflight(lease, operations);
    const delta = await f.call("delta", { ...lease, batchId: 0, operations });
    assert.equal(delta.status, 200);
    await f.stage(lease, [delta.data.operationsHash]); await f.upload(lease);
    await f.cleanup(now + 180001);
    assert.equal((await f.db.prepare("SELECT count(*) AS count FROM wta_snapshots WHERE kind='wtarg:delta_journal'").first()).count, 1);
    assert.equal((await f.db.prepare("SELECT count(*) AS count FROM wtarg_players").first()).count, 1);
    const repair = await f.claim(now + 180001);
    assert.equal(repair.repairing, true);
    assert.equal((await f.call("rollback", repair, now + 180001)).data.complete, true);
    await f.cleanup(now + 180001);
    assert.equal((await f.db.prepare("SELECT count(*) AS count FROM wtarg_players").first()).count, 0);
    assert.equal((await f.db.prepare("SELECT count(*) AS count FROM wta_snapshots WHERE kind='wtarg:read_part' AND scope>=? AND scope<?")
        .bind(`${nextId}:`, `${nextId};`).first()).count, 0);
});

test("cleanup cannot delete candidates when the accepted pointer changes before its transaction", async t => {
    const f = await setup(t);
    const orphan = hash("racing orphan");
    await f.save("wtarg:source_blob", orphan, { sha256: orphan, bytes: 1, base64: "AA==" });
    let raced = false;
    f.env.ENTRY_LISTS_DB = { prepare(sql) { return f.db.prepare(sql); }, async batch(statements) {
        if (!raced) {
            raced = true;
            await f.save("wtarg:read_current", "global", { schemaVersion: 1, releaseId: hash("concurrent accepted release") });
        }
        return f.db.batch(statements);
    } };
    const result = await f.call("gc", { limit: 20 });
    assert.equal(result.status, 200, json(result.data)); assert.equal(raced, true);
    assert.equal(result.data.deleted, 0);
    assert.ok(await f.db.prepare("SELECT payload_json FROM wta_snapshots WHERE kind='wtarg:source_blob' AND scope=?").bind(orphan).first());
});

test("administrative maintenance preserves public reads and refuses collector mutations", async t => {
    const f = await setup(t);
    await f.save("wtarg:verified_wtn", "800123456", { observation: { wtn: 12, observed_on: "2026-11-13" } });
    await f.save("wtarg:admin_lock", "global", { schemaVersion: 1, planId: hash("cutover"), phase: "maintenance" });
    const before = (await f.db.prepare("SELECT kind,scope,payload_json FROM wta_snapshots ORDER BY kind,scope").all()).results;
    const status = await f.call("/wtarg/v1/status");
    assert.equal(status.status, 200); assert.equal(status.data.enabled, false); assert.equal(status.data.maintenance, true);
    assert.equal((await f.call("source")).status, 200);
    const publicData = await wtargDataResponse(new Request("https://example.workers.dev/wtarg/v1/manifest"), f.env);
    assert.equal(publicData.status, 200);
    for (const operation of ["claim", "gc", "heartbeat", "preflight", "delta", "rollback", "commit", "wtn"]) {
        const response = await f.call(operation, {});
        assert.equal(response.status, 409, operation); assert.match(response.data.error, /maintenance/);
    }
    assert.deepEqual((await f.db.prepare("SELECT kind,scope,payload_json FROM wta_snapshots ORDER BY kind,scope").all()).results, before);
});

test("claim cannot obtain a lease when maintenance starts after its initial check", async t => {
    const f = await setup(t), claims = new WeakSet(); let raced = false;
    f.env.ENTRY_LISTS_DB = { prepare(sql) {
        const statement = f.db.prepare(sql);
        if (!sql.includes("SET status='running',lease_token=")) return statement;
        return { bind(...values) { const bound = statement.bind(...values); claims.add(bound); return bound; } };
    }, async batch(statements) {
        if (!raced && statements.some(statement => claims.has(statement))) {
            raced = true;
            await f.save("wtarg:admin_lock", "global", { schemaVersion: 1, planId: hash("cutover"), phase: "maintenance" });
        }
        return f.db.batch(statements);
    } };
    const response = await f.call("claim", {});
    assert.equal(response.status, 200, json(response.data)); assert.equal(response.data.jobId, null); assert.ok(raced);
    const job = await f.db.prepare("SELECT status,lease_token FROM wtarg_jobs WHERE job_key=?").bind(JOB).first();
    assert.equal(job.status, "queued"); assert.equal(job.lease_token, null);
});

test("cleanup cannot remove staged recovery data when maintenance starts before its transaction", async t => {
    const f = await setup(t), orphan = hash("cutover recovery part"); let raced = false;
    await f.save("wtarg:source_blob", orphan, { sha256: orphan, bytes: 1, base64: "AA==" });
    f.env.ENTRY_LISTS_DB = { prepare(sql) { return f.db.prepare(sql); }, async batch(statements) {
        if (!raced) {
            raced = true;
            await f.save("wtarg:admin_lock", "global", { schemaVersion: 1, planId: hash("cutover"), phase: "maintenance" });
        }
        return f.db.batch(statements);
    } };
    const response = await f.call("gc", { limit: 20 });
    assert.equal(response.status, 200, json(response.data)); assert.equal(response.data.deleted, 0); assert.ok(raced);
    assert.ok(await f.db.prepare("SELECT payload_json FROM wta_snapshots WHERE kind='wtarg:source_blob' AND scope=?").bind(orphan).first());
});

test("repeated failed stages do not accumulate uploads and fifty-row cleanup stays within the Free query boundary", async t => {
    const f = await setup(t);
    for (let cycle = 0; cycle < 3; cycle++) {
        const time = now + cycle * 2 * 60 * 60 * 1000;
        const lease = await f.claim(time);
        await f.stage(lease, [], f.texts, f.source, time);
        await f.upload(lease, f.texts, time);
        assert.equal((await f.call("finish", { ...lease, state: "failed" }, time + 1000)).status, 200);
        await f.cleanup(time + 1000);
        assert.equal((await f.db.prepare("SELECT count(*) AS count FROM wta_snapshots WHERE kind IN " +
            "('wtarg:collector_stage','wtarg:collector_preflight','wtarg:read_part','wtarg:read_part_meta')").first()).count, 0);
    }
    for (let index = 0; index < 50; index++) await f.save("wtarg:source_blob", hash(`unaccepted-${index}`),
        { bytes: 1, base64: "AA==", sha256: hash(`unaccepted-${index}`) });
    await f.db.prepare("WITH RECURSIVE scopes(n) AS (SELECT 1 UNION ALL SELECT n+1 FROM scopes WHERE n<2000) " +
        "INSERT INTO wta_snapshots(kind,scope,payload_json,fetched_at) " +
        "SELECT 'calendar', 'unrelated-' || n, '{}', ? FROM scopes").bind(new Date(now).toISOString()).run();
    let queries = 0;
    let rowsRead;
    f.env.ENTRY_LISTS_DB = {
        prepare(sql) { queries++; return f.db.prepare(sql); },
        async batch(statements) {
            const results = await f.db.batch(statements);
            rowsRead = results[2].meta.rows_read;
            return results;
        },
    };
    const cleanup = await f.call("gc", { limit: 50 }, now + 5 * 60 * 60 * 1000);
    assert.equal(cleanup.status, 200, json(cleanup.data)); assert.equal(cleanup.data.deleted, 50);
    assert.ok(queries <= 50, `cleanup prepared ${queries} queries`);
    assert.ok(rowsRead <= 300, `cleanup delete read ${rowsRead} rows for 50 candidates`);
    assert.equal((await f.db.prepare("SELECT count(*) AS count FROM wta_snapshots WHERE kind='calendar'").first()).count, 2000);
    assert.ok(await f.db.prepare("SELECT payload_json FROM wta_snapshots WHERE kind='wtarg:source_blob' AND scope=?").bind(f.part.sha256).first());
});

test("eight distinct normalized tables and reverse recovery remain within the Free query boundary", async t => {
    const f = await setup(t), lease = await f.claim();
    const supplied = [
        ["wtarg_players", { player_key: "fixture:query", display_name: "Query Player", name_key: "query player", updated_at: "2026-11-14" }],
        ["wtarg_player_ids", { source: "itf", source_id: "800123456", player_key: "fixture:query" }],
        ["wtarg_player_aliases", { player_key: "fixture:query", alias: "Query Alias", normalized_alias: "query alias" }],
        ["wtarg_ranking_weeks", { series: "itf_singles", week_date: "2026-11-09", status: "imported" }],
        ["wtarg_rankings", { series: "itf_singles", week_date: "2026-11-09", row_key: "fixture", player_key: "fixture:query", rank: 1 }],
        ["wtarg_tournaments", { tournament_key: "fixture:event", source: "itf", name: "Query Tournament", updated_at: "2026-11-14" }],
        ["wtarg_tournament_sources", { source: "itf", source_event_key: "fixture:event", tournament_key: "fixture:event" }],
        ["wtarg_matches", { source: "itf", source_match_key: "fixture:match", tournament_key: "fixture:event", updated_at: "2026-11-14" }],
    ];
    const operations = [];
    for (const [table, values] of supplied) {
        const schema = (await f.db.prepare(`PRAGMA table_info("${table}")`).all()).results;
        const after = Object.fromEntries(schema.map(column => [column.name, Object.hasOwn(values, column.name) ? values[column.name] :
            column.dflt_value === null ? null : column.dflt_value.startsWith("'") ? column.dflt_value.slice(1, -1) : Number(column.dflt_value)]));
        operations.push({ table, key: Object.fromEntries(schema.filter(column => column.pk).map(column => [column.name, after[column.name]])),
            before: null, after });
    }
    await f.preflight(lease, operations);
    let queries = 0;
    f.env.ENTRY_LISTS_DB = { prepare(sql) { queries++; return f.db.prepare(sql); }, batch(statements) { return f.db.batch(statements); } };
    const delta = await f.call("delta", { ...lease, batchId: 0, operations });
    assert.equal(delta.status, 200, json(delta.data)); assert.ok(queries <= 50, `delta prepared ${queries} queries`);
    await f.call("finish", { ...lease, state: "failed" });
    queries = 0;
    const recovery = await f.call("rollback", lease);
    assert.equal(recovery.status, 200, json(recovery.data)); assert.equal(recovery.data.complete, true);
    assert.ok(queries <= 50, `rollback prepared ${queries} queries`);
});

test("external ranking and history files publish without D1 copies and remain available through pinned readers", async t => {
    const f = await setup(t), assets = await rankingAssetsFixture(f, true), lease = await f.claim();
    const prepared = await f.preflight(lease, [], assets.manifest, assets.source);
    assert.equal(prepared.data.sourceGrowthBytes, 0);
    assert.equal((await f.call("stage", { ...lease, manifest: assets.manifest, sourceManifest: assets.source,
        expectedBatches: 0, deltaHashes: [] })).status, 200);
    await f.upload(lease, Object.fromEntries(Object.entries(f.texts).filter(([name]) => !Object.hasOwn(assets.texts, name))));
    assert.equal((await f.call("part", { ...lease, resource: "rankings-latest", index: 0,
        text: assets.texts["rankings-latest"] })).status, 400);
    const commit = await f.call("commit", lease);
    assert.equal(commit.status, 200, json(commit.data));
    await f.cleanup();
    for (const [name, text] of Object.entries(assets.texts)) {
        assert.equal(await f.db.prepare("SELECT 1 FROM wta_snapshots WHERE kind='wtarg:read_part' AND scope=?")
            .bind(`${nextId}:${name}:0`).first(), null);
        const response = await wtargDataResponse(new Request(`https://example.workers.dev/wtarg/v1/releases/${nextId}/resources/${name}/parts/0`), f.env);
        assert.equal(response.status, 200);
        assert.deepEqual(await response.json(), { text });
    }
    const source = await f.call("source/blobs/" + assets.part.sha256);
    assert.equal(source.status, 200); assert.equal(source.data.base64, assets.packed.toString("base64"));
    for (const request of assets.state.requests) assert.equal(request.headers.has("Authorization"), false);
    assets.state.missing = true;
    assert.equal((await f.call("source/blobs/" + assets.part.sha256)).status, 503);
});

test("unverified ranking assets cannot stage or commit a new accepted release", async t => {
    const f = await setup(t), assets = await rankingAssetsFixture(f), lease = await f.claim();
    const body = { ...lease, manifest: assets.manifest, sourceManifest: assets.source,
        deltaBudget: { operations: 0, batches: 0, bytes: 0 } };
    assets.state.missing = true;
    assert.equal((await f.call("preflight", body)).status, 409);
    assets.state.missing = false; assets.state.corrupt = true;
    assert.equal((await f.call("preflight", body)).status, 409);
    assets.state.corrupt = false;
    await f.preflight(lease, [], assets.manifest, assets.source);
    assert.equal((await f.call("stage", { ...lease, manifest: assets.manifest, sourceManifest: assets.source,
        expectedBatches: 0, deltaHashes: [] })).status, 200);
    await f.upload(lease, Object.fromEntries(Object.entries(f.texts).filter(([name]) => name !== "rankings-latest")));
    assets.state.missing = true;
    assert.equal((await f.call("commit", lease)).status, 409);
    assert.equal((await f.call("/wtarg/v1/status")).data.currentReleaseId, oldId);
    assets.state.missing = false;
    await f.db.prepare("UPDATE wtarg_ranking_weeks SET content_hash=? WHERE series='wta_singles'").bind(hash("wrong metadata")).run();
    assert.equal((await f.call("commit", lease)).status, 409);
    assert.equal((await f.call("/wtarg/v1/status")).data.currentReleaseId, oldId);
});

test("old D1 ranking recovery chunks are reclaimed only after both accepted generations use external files", async t => {
    const f = await setup(t), assets = await rankingAssetsFixture(f);
    const nonRankings = Object.fromEntries(Object.entries(f.texts).filter(([name]) => name !== "rankings-latest"));
    for (let generation = 0; generation < 2; generation++) {
        const time = now + generation * 2 * 60 * 60 * 1000;
        const lease = await f.claim(time);
        const manifest = { ...assets.manifest, releaseId: generation ? hash("second external release") : nextId };
        await f.preflight(lease, [], manifest, assets.source, time);
        assert.equal((await f.call("stage", { ...lease, manifest, sourceManifest: assets.source,
            expectedBatches: 0, deltaHashes: [] }, time)).status, 200);
        await f.upload(lease, nonRankings, time);
        const commit = await f.call("commit", lease, time);
        assert.equal(commit.status, 200, json(commit.data));
        await f.cleanup(time);
        const count = (await f.db.prepare("SELECT count(*) AS count FROM wta_snapshots WHERE kind='wtarg:source_blob' AND scope=?")
            .bind(assets.part.sha256).first()).count;
        assert.equal(count, generation === 0 ? 1 : 0);
    }
    assert.ok(await f.db.prepare("SELECT payload_json FROM wta_snapshots WHERE kind='wtarg:source_blob' AND scope=?")
        .bind(f.part.sha256).first());
    const value = await f.call("source/blobs/" + assets.part.sha256);
    assert.equal(value.status, 200); assert.equal(value.data.base64, assets.packed.toString("base64"));
});

test("the collector refuses per-player global WTA SQL rows while metadata remains independently mutable", async t => {
    const f = await setup(t), lease = await f.claim();
    await f.db.prepare("INSERT INTO wtarg_ranking_weeks(series,week_date,status) VALUES('wta_singles','2026-11-09','imported')").run();
    const schema = (await f.db.prepare("PRAGMA table_info(wtarg_rankings)").all()).results;
    const values = { series: "wta_singles", week_date: "2026-11-09", row_key: "1", name: "Player", rank: 1 };
    const after = Object.fromEntries(schema.map(column => [column.name, Object.hasOwn(values, column.name) ? values[column.name] :
        column.dflt_value === null ? null : column.dflt_value.startsWith("'") ? column.dflt_value.slice(1, -1) : Number(column.dflt_value)]));
    const operations = [{ table: "wtarg_rankings", key: { series: "wta_singles", week_date: "2026-11-09", row_key: "1" }, before: null, after }];
    await f.preflight(lease, operations);
    const result = await f.call("delta", { ...lease, batchId: 0, operations });
    assert.equal(result.status, 409); assert.match(result.data.error, /immutable files/);
    assert.equal((await f.db.prepare("SELECT count(*) AS count FROM wtarg_rankings WHERE series='wta_singles'").first()).count, 0);
});
