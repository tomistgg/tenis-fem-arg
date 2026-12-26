import assert from "node:assert/strict";
import test from "node:test";
import { readFile } from "node:fs/promises";
import { Miniflare } from "miniflare";
import { createEntryJob } from "./entry-collector.mjs";
import { entryListResponse, pruneExpiredEntryData, saveEntrySnapshot, scheduledEntryRefresh } from "./entry-store.mjs";
import { recentSourceAlerts } from "./update-email.mjs";

const origin = "https://tomistgg.github.io";
const request = (path, options = {}) => new Request("https://example.workers.dev" + path,
    { headers: { Origin: origin }, ...options });
const fixtureNow = Date.parse("2026-12-16T12:00:00Z");
const fixture = createEntryJob(fixtureNow);
const tournament = { tournamentGroup: { id: 900001, name: "EXAMPLE" }, year: Number(fixture.window_start.slice(0, 4)),
    level: "WTA 125", city: "Example", startDate: fixture.window_start };
const html = qualifyingOnly => `<html><body>
    ${qualifyingOnly ? "" : '<section class="tournament-player-list__tab" data-ui-tab="Singles"><article class="tournament-player-card" data-player-name="Main Player"><a href="/players/1/main-player">Main Player</a><span class="tournament-player-card__country-text">ARG</span></article></section>'}
    <section class="tournament-player-list__tab" data-ui-tab="Doubles"><article class="tournament-player-card" data-player-name="Doubles Only"><a href="/players/999/doubles-only">Doubles Only</a></article></section>
    <section class="tournament-player-list__tab" data-ui-tab="Qualifying"><article class="tournament-player-card" data-player-name="Qualifier"><a href="/players/2/qualifier">Qualifier</a><span class="tournament-player-card__country-text">ARG</span></article></section>
    </body></html>`;

test("D1 persists authoritative snapshots, coordinates visitors, and keeps the previous good update", async t => {
    let requests = 0, empty = false, qualifyingOnly = false, rankingCount = 2, failPage = null;
    let mainId = 1, qualifierId = 2, mainCountry = "ARG";
    let calendar = [tournament], failedList = null;
    let holdCalendar, enteredCalendar;
    const worker = await readFile(new URL("worker.mjs", import.meta.url), "utf8");
    const options = {
        script: `Date.now = () => ${fixtureNow};\n${worker}`, modules: true, compatibilityDate: "2026-07-30",
        d1Databases: { ENTRY_LISTS_DB: "entry-test" },
        async outboundService(request) {
            requests++;
            const url = new URL(request.url);
            assert.equal(request.headers.get("Origin"), "https://www.wtatennis.com");
            if (url.pathname === "/tennis/tournaments/") {
                enteredCalendar?.();
                if (holdCalendar) await holdCalendar;
                return Response.json({ pageInfo: { page: 0, numEntries: empty ? 0 : calendar.length }, content: empty ? [] : calendar });
            }
            if (url.pathname.startsWith(`/tournaments/${failedList}/`)) return new Response("Unavailable", { status: 503 });
            if (url.hostname === "www.wtatennis.com") return new Response(html(qualifyingOnly)
                .replace("ARG", mainCountry)
                .replace('/players/1/main-player', '/players/' + mainId + '/main-player')
                .replace('/players/2/qualifier', '/players/' + qualifierId + '/qualifier'));
            assert.equal(url.pathname, "/tennis/players/ranked");
            assert.equal(url.searchParams.get("metric"), "SINGLES");
            const page = Number(url.searchParams.get("page"));
            if (page === failPage) return new Response("provider private error", { status: 503 });
            const content = Array.from({ length: Math.max(0, Math.min(100, rankingCount - page * 100)) }, (_, index) => {
                const id = page * 100 + index + 1;
                return { ranking: id, player: { id, fullName: id === 1 ? "Main Player" : id === 2 ? "Qualifier" : "Player " + id,
                    countryCode: "ARG" } };
            });
            return Response.json({ pageInfo: { page, numEntries: rankingCount }, content });
        },
    };
    const mf = new Miniflare(options);
    t.after(() => mf.dispose());
    const db = await mf.getD1Database("ENTRY_LISTS_DB");
    const dispatch = async request => mf.dispatchFetch(request.url, { method: request.method,
        headers: Object.fromEntries(request.headers), body: request.body ? await request.text() : undefined });
    const schema = await readFile(new URL("schema.sql", import.meta.url), "utf8");
    for (const sql of schema.split(";").filter(part => part.trim())) await db.prepare(sql).run();
    // Schema setup is idempotent and must preserve previously saved lists.
    for (const sql of schema.split(";").filter(part => part.trim())) await db.prepare(sql).run();
    const get = () => dispatch(request("/entry-lists"));
    const advance = () => dispatch(request("/entry-lists/refresh", { method: "POST", headers: { Origin: origin } }));
    const finish = async () => {
        for (let step = 0; step < 100; step++) {
            const before = requests;
            const response = await advance();
            const state = await response.json();
            assert.ok(requests - before <= 4, "each invocation must fit the bounded collection budget");
            if (response.status !== 202) return { response, state };
        }
        throw new Error("Refresh did not complete");
    };

    await t.test("initial read and request restrictions never accept browser-supplied player data", async () => {
        const initial = await (await get()).json();
        assert.equal(initial.snapshot, null);
        assert.equal(requests, 0);
        assert.equal((await dispatch(request("/entry-lists/refresh"))).status, 405);
        assert.equal((await dispatch(request("/entry-lists/refresh", { method: "POST", headers: { Origin: "https://other.example" } }))).status, 403);
        assert.equal((await dispatch(request("/entry-lists/refresh", { method: "POST", headers: { Origin: origin },
            body: JSON.stringify({ models: [{ name: "Forged player" }] }) }))).status, 400);
        assert.equal((await dispatch(new Request("https://example.workers.dev/entry-lists/refresh", { method: "POST" }))).status, 403);
        assert.equal((await (await get()).json()).snapshot, null);
    });

    let firstSnapshot;
    await t.test("successful refresh survives reload and other visitors reuse the shared cooldown", async () => {
        const result = await finish();
        assert.equal(result.response.status, 200, JSON.stringify(result.state));
        firstSnapshot = result.state.snapshot;
        assert.equal(firstSnapshot.models[0].main[0].name, "Main Player");
        assert.equal(firstSnapshot.models[0].qualifying[0].id, "2");
        assert.deepEqual(firstSnapshot.models[0].changes, []);
        assert.equal(JSON.stringify(firstSnapshot).includes("Doubles Only"), false);
        assert.ok(result.state.next_refresh_at >= Date.parse(firstSnapshot.saved_at) + 120000);
        const before = requests;
        assert.deepEqual((await (await get()).json()).snapshot, firstSnapshot);
        const otherBrowser = await finish();
        assert.deepEqual(otherBrowser.state.snapshot, firstSnapshot);
        assert.equal(requests, before, "cooldown must apply to every browser");
    });

    assert.ok(firstSnapshot, "Initial refresh must succeed before the remaining integration scenarios run.");

    await t.test("simultaneous visitors share one leased collection step", async () => {
        await db.prepare("UPDATE entry_list_state SET next_refresh_at = 0 WHERE id = 1").run();
        let release;
        holdCalendar = new Promise(resolve => { release = resolve; });
        const entered = new Promise(resolve => { enteredCalendar = resolve; });
        const first = advance();
        await entered;
        const before = requests;
        const second = await advance();
        assert.equal(second.status, 202);
        assert.equal((await second.json()).refreshing, true);
        assert.equal(requests, before, "the second visitor must not launch another WTA collection");
        holdCalendar = null;
        enteredCalendar = null;
        release();
        await first;
        assert.equal((await finish()).response.status, 200);
    });

    await t.test("entry changes are saved with the snapshot and remain after reload and unchanged refreshes", async () => {
        mainId = 3;
        qualifierId = 5;
        mainCountry = "ZZZ";
        await db.prepare("UPDATE entry_list_state SET next_refresh_at = 0 WHERE id = 1").run();
        const result = await finish();
        assert.equal(result.response.status, 200);
        const changes = result.state.snapshot.models[0].changes;
        assert.deepEqual(changes.map(({ player_id, draw, action }) => [player_id, draw, action]), [
            ["1", "main", "removed"], ["3", "main", "added"],
            ["2", "qualifying", "removed"], ["5", "qualifying", "added"],
        ]);
        assert.deepEqual((await (await get()).json()).snapshot.models[0].changes, changes);
        await db.prepare("UPDATE entry_list_state SET next_refresh_at = 0 WHERE id = 1").run();
        assert.deepEqual((await finish()).state.snapshot.models[0].changes, changes);
    });

    await t.test("imported history is served only for the matching active edition without entering snapshot baselines", async () => {
        const saved = (await (await get()).json()).snapshot;
        const current = saved.models[0];
        const date = current.dates.main;
        const legacy = { id: "legacy:imported", at: date + "T00:00:00.000Z", date, draw: "main", action: "added",
            player_id: null, name: "Imported Player", source: "legacy" };
        await db.prepare("INSERT INTO entry_legacy_history (tournament_id, week, rows_json) VALUES (?, ?, ?)")
            .bind(current.id, current.week, JSON.stringify([legacy])).run();
        const loaded = (await (await dispatch(request("/entry-lists?history=1"))).json()).snapshot;
        assert.equal(loaded.models[0].changes.at(-1).id, legacy.id);
        assert.equal((await (await get()).json()).snapshot.models[0].changes.some(change => change.player_id === null), false,
            "cached clients must keep receiving numeric player IDs only");
        const posted = await dispatch(request("/entry-lists/refresh?history=1", { method: "POST", headers: { Origin: origin } }));
        assert.equal((await posted.json()).snapshot.models[0].changes.at(-1).id, legacy.id);
        const raw = await db.prepare("SELECT snapshot FROM entry_list_state WHERE id = 1").first();
        assert.equal(JSON.parse(raw.snapshot).models[0].changes.some(change => change.player_id === null), false);
        assert.deepEqual(loaded.models[0].change_baselines, current.change_baselines);
        await db.prepare("DELETE FROM entry_legacy_history").run();
    });

    await t.test("successful publication deletes imported history for absent and older editions", async () => {
        const previous = (await (await get()).json()).snapshot;
        const current = previous.models[0];
        for (const [id, week] of [[current.id, current.week], [current.id, "2025-01-06"], ["ABSENT", current.week]]) {
            await db.prepare("INSERT INTO entry_legacy_history (tournament_id, week, rows_json) VALUES (?, ?, '[]')")
                .bind(id, week).run();
        }
        await db.prepare("UPDATE entry_list_state SET next_refresh_at = 0 WHERE id = 1").run();
        const restored = (await finish()).state.snapshot;
        assert.deepEqual(restored.models[0].changes, previous.models[0].changes);
        assert.deepEqual(restored.models[0].change_baselines, previous.models[0].change_baselines);
        const kept = await db.prepare("SELECT tournament_id, week FROM entry_legacy_history").all();
        assert.deepEqual(kept.results, [{ tournament_id: current.id, week: current.week }]);
    });

    await t.test("a failed player page retains its edition and history while other lists publish", async () => {
        const before = (await (await get()).json()).snapshot.models[0];
        const other = { ...tournament, tournamentGroup: { id: 900002, name: "OTHER" }, city: "Other" };
        calendar = [tournament, other];
        failedList = tournament.tournamentGroup.id;
        await db.prepare("UPDATE entry_list_state SET next_refresh_at = 0 WHERE id = 1").run();
        const { response, state } = await finish();
        assert.equal(response.status, 200);
        assert.equal(state.error, null);
        const [retained, updated] = state.snapshot.models;
        assert.deepEqual(retained, { ...before, retained: true, complete: {}, verified: {} });
        assert.equal(updated.wta_id, "900002");
        assert.equal(updated.qualifying[0].id, String(qualifierId));
        assert.deepEqual((await (await get()).json()).snapshot, state.snapshot);

        calendar = [tournament];
        await db.prepare("UPDATE entry_list_state SET next_refresh_at = 0 WHERE id = 1").run();
        const failed = await finish();
        assert.equal(failed.response.status, 502);
        assert.deepEqual(failed.state.snapshot, state.snapshot);
        failedList = null;
        await db.prepare("UPDATE entry_list_state SET next_refresh_at = 0 WHERE id = 1").run();
        const recovered = (await finish()).state.snapshot.models[0];
        assert.equal(recovered.retained, undefined);
        assert.deepEqual(recovered.changes, before.changes);
    });

    await t.test("partial failures never publish incomplete lists and retry backoff is shared", async () => {
        await db.prepare("UPDATE entry_list_state SET next_refresh_at = 0 WHERE id = 1").run();
        await db.prepare("DELETE FROM entry_ranking_cache").run();
        const previous = (await (await get()).json()).snapshot;
        rankingCount = 350;
        failPage = 2;
        const partial = await advance();
        assert.equal(partial.status, 202);
        assert.deepEqual((await partial.json()).snapshot, previous);
        const failed = await advance();
        assert.equal(failed.status, 502);
        const state = await failed.json();
        assert.deepEqual(state.snapshot, previous);
        assert.match(state.error, /last saved lists/);
        assert.doesNotMatch(state.error, /provider private/);
        const before = requests;
        await advance();
        assert.equal(requests, before);
        failPage = null;
        rankingCount = 2;
    });

    await t.test("a qualifying-only update saves the retained main draw explicitly", async () => {
        qualifyingOnly = true;
        await db.prepare("UPDATE entry_list_state SET next_refresh_at = 0 WHERE id = 1").run();
        const result = await finish();
        assert.equal(result.response.status, 200);
        assert.equal(result.state.snapshot.models[0].main[0].id, String(mainId));
        assert.equal(result.state.snapshot.models[0].main_retained, true);
        assert.equal(result.state.snapshot.models[0].qualifying[0].id, String(qualifierId));
    });

    await t.test("expired job state is discarded and a verified empty calendar can be saved", async () => {
        empty = true;
        await db.prepare("UPDATE entry_list_state SET next_refresh_at = 0, job = ?, job_expires_at = 1, " +
            "lease_token = 'abandoned', lease_until = 1 WHERE id = 1").bind(JSON.stringify({ stage: "invalid" })).run();
        const result = await finish();
        assert.equal(result.response.status, 200);
        assert.deepEqual(result.state.snapshot.models, []);
        assert.equal(Object.hasOwn(result.state.snapshot, "hidden_models"), false);
        assert.equal((await db.prepare("SELECT count(*) AS count FROM entry_legacy_history").first()).count, 0);
        empty = false;
        qualifyingOnly = false;
        await db.prepare("UPDATE entry_list_state SET next_refresh_at = 0 WHERE id = 1").run();
        const restored = (await finish()).state.snapshot;
        assert.deepEqual(restored.models[0].changes, [], "a returning tournament establishes a new baseline after deletion");
        assert.equal(Object.hasOwn(restored, "hidden_models"), false);
    });

    await t.test("shared entry lists use the registry name even when the player is unranked", async () => {
        const identities = await readFile(new URL("../schema.sql", import.meta.url), "utf8");
        for (const sql of identities.replace(/^--.*$/gm, "").split(";").filter(part => part.trim())) {
            await db.prepare(sql).run();
        }
        await db.prepare(`INSERT INTO wtarg_players (player_key, display_name, presentation_name, name_key, updated_at)
            VALUES ('wta:317510', 'Yafan Wang (WTA 317510)', 'Yafan Wang', 'yafan wang', '2026-12-19')`).run();
        await db.prepare(`INSERT INTO wtarg_player_ids (source, source_id, player_key)
            VALUES ('wta', '317510', 'wta:317510')`).run();
        mainId = 317510;
        await db.prepare("UPDATE entry_list_state SET next_refresh_at = 0 WHERE id = 1").run();

        assert.equal((await finish()).response.status, 200);
        const model = (await (await get()).json()).snapshot.models[0];
        assert.equal(model.main[0].name, "Yafan Wang");
        assert.equal(model.main[0].rank, null);
        assert.equal(model.qualifying[0].name, "Qualifier");
        assert.equal(model.changes.find(change => change.player_id === "317510").name, "Yafan Wang");
    });

    await t.test("scheduled refresh waits thirty minutes between entry-list collections", async () => {
        const now = fixtureNow;
        const clock = t.mock.method(Date, "now", () => now);
        let outbound = 0;
        const fetchMock = t.mock.method(globalThis, "fetch", async () => {
            outbound++;
            return Response.json({ pageInfo: { page: 0, numEntries: 0 }, content: [] });
        });
        await scheduledEntryRefresh({ ENTRY_LISTS_DB: db });
        assert.equal(outbound, 0);
        const old = (await (await get()).json()).snapshot;
        for (const minutes of [17, 29]) {
            old.fetched_at = old.saved_at = new Date(now - minutes * 60000).toISOString();
            await db.prepare("UPDATE entry_list_state SET snapshot = ?, next_refresh_at = 0 WHERE id = 1")
                .bind(JSON.stringify(old)).run();
            await scheduledEntryRefresh({ ENTRY_LISTS_DB: db });
            assert.equal(outbound, 0, `${minutes}-minute snapshots must not launch an automatic refresh`);
            assert.deepEqual((await (await get()).json()).snapshot, old);
        }
        old.fetched_at = old.saved_at = new Date(now - 30 * 60000).toISOString();
        await db.prepare("UPDATE entry_list_state SET snapshot = ?, next_refresh_at = 0 WHERE id = 1").bind(JSON.stringify(old)).run();
        await scheduledEntryRefresh({ ENTRY_LISTS_DB: db });
        assert.equal(outbound, 1);
        assert.ok(Date.parse((await (await get()).json()).snapshot.saved_at) > Date.parse(old.saved_at));
        fetchMock.mock.restore();
        clock.mock.restore();
    });

    await t.test("only a saved WTA entry change queues a withdrawal email", async () => {
        const bindings = { WTARG_GMAIL_SENDER: "sender@example.test", WTARG_ALERT_RECIPIENT: "alerts@example.test",
            WTARG_GMAIL_CLIENT_ID: "client", WTARG_GMAIL_CLIENT_SECRET: "secret", WTARG_GMAIL_REFRESH_TOKEN: "refresh" };
        await mf.setOptions({ ...options, bindings });
        const db = await mf.getD1Database("ENTRY_LISTS_DB");
        const shared = await readFile(new URL("shared-schema.sql", import.meta.url), "utf8");
        for (const sql of shared.split(";").filter(part => part.trim())) await db.prepare(sql).run();
        await db.prepare("UPDATE entry_list_state SET snapshot = ?, next_refresh_at = 0 WHERE id = 1")
            .bind(JSON.stringify(firstSnapshot)).run();
        mainId = 3;
        qualifierId = 5;
        assert.equal((await finish()).response.status, 200);
        await db.prepare("UPDATE entry_list_state SET next_refresh_at = 0 WHERE id = 1").run();
        assert.equal((await finish()).response.status, 200);
        const alerts = (await recentSourceAlerts(db)).events;
        assert.deepEqual(alerts.filter(event => event.action === "wta-withdrawal").map(event => event.player),
            ["Main Player", "Qualifier"]);
        assert.deepEqual(alerts.filter(event => event.action === "missing-flag").map(event => event.key), ["ZZZ"]);

        qualifierId = mainId;
        for (const repeat of [false, true]) {
            await db.prepare("UPDATE entry_list_state SET next_refresh_at = 0 WHERE id = 1").run();
            const { state } = await finish();
            assert.deepEqual(state.snapshot.models[0].qualifying, []);
            const duplicates = (await recentSourceAlerts(db)).events.filter(event => event.action === "entry-duplicate");
            assert.equal(duplicates.length, 1, repeat ? "An unchanged list must not alert again" : "First duplicate");
            assert.match(duplicates[0].text, /Main Player \(MAIN \/ QUAL\)/);
        }
    });
});

test("publication atomically deletes retired history and rejects an expired writer", async t => {
    const mf = new Miniflare({ script: "export default { fetch() { return new Response('ok'); } }", modules: true,
        compatibilityDate: "2026-07-30", d1Databases: { ENTRY_LISTS_DB: "retention-test" } });
    t.after(() => mf.dispose());
    const db = await mf.getD1Database("ENTRY_LISTS_DB");
    const schema = await readFile(new URL("schema.sql", import.meta.url), "utf8");
    for (const sql of schema.split(";").filter(part => part.trim())) await db.prepare(sql).run();
    const previous = { saved_at: "2026-11-11T10:00:00.000Z", models: [{ id: "OLD", week: "2026-11-16", changes: [] }] };
    const current = { saved_at: "2026-11-18T10:00:00.000Z", models: [{ id: "NEW", week: "2026-11-23", changes: [] }] };
    await db.prepare("UPDATE entry_list_state SET snapshot = ?, lease_token = 'owner' WHERE id = 1")
        .bind(JSON.stringify(previous)).run();
    for (const model of [...previous.models, ...current.models]) {
        await db.prepare("INSERT INTO entry_legacy_history (tournament_id, week, rows_json) VALUES (?, ?, '[]')")
            .bind(model.id, model.week).run();
    }
    await db.prepare("CREATE TRIGGER reject_snapshot BEFORE UPDATE ON entry_list_state " +
        "WHEN NEW.snapshot != OLD.snapshot BEGIN SELECT RAISE(ABORT, 'snapshot unavailable'); END").run();
    await assert.rejects(saveEntrySnapshot(db, current, "owner"), /snapshot unavailable/);
    assert.equal((await db.prepare("SELECT count(*) AS count FROM entry_legacy_history").first()).count, 2);
    assert.deepEqual(JSON.parse((await db.prepare("SELECT snapshot FROM entry_list_state WHERE id = 1").first()).snapshot), previous);
    await db.prepare("DROP TRIGGER reject_snapshot").run();
    await saveEntrySnapshot(db, current, "stale-owner");
    assert.equal((await db.prepare("SELECT count(*) AS count FROM entry_legacy_history").first()).count, 2);
    assert.deepEqual(JSON.parse((await db.prepare("SELECT snapshot FROM entry_list_state WHERE id = 1").first()).snapshot), previous);
    await saveEntrySnapshot(db, current, "owner");
    const records = await db.prepare("SELECT tournament_id, week FROM entry_legacy_history").all();
    assert.deepEqual(records.results, [{ tournament_id: "NEW", week: "2026-11-23" }]);
    assert.deepEqual(JSON.parse((await db.prepare("SELECT snapshot FROM entry_list_state WHERE id = 1").first()).snapshot), current);
    const later = { saved_at: "2026-11-25T10:00:00.000Z", models: [] };
    await db.prepare("UPDATE entry_list_state SET lease_token = 'next-owner' WHERE id = 1").run();
    await saveEntrySnapshot(db, later, "next-owner");
    assert.equal((await db.prepare("SELECT count(*) AS count FROM entry_legacy_history").first()).count, 0);
    assert.equal((await db.prepare("SELECT count(*) AS count FROM sqlite_master WHERE name = 'entry_tournament_archive'").first()).count, 0);
});

test("the Monday collection is available to the importer without widening the public entry-list window", async () => {
    const snapshot = { window_start: "2026-11-23", window_end: "2026-12-28",
        models: [{ week: "2026-11-23" }, { week: "2026-11-30" }] };
    const env = { ENTRY_LISTS_DB: { prepare: () => ({ first: async () => ({ snapshot: JSON.stringify(snapshot) }) }) } };
    const normal = await (await entryListResponse(request("/entry-lists"), env, {})).json();
    const imported = await (await entryListResponse(request("/entry-lists?current=1"), env, {})).json();
    assert.equal(normal.snapshot.window_start, "2026-11-30");
    assert.deepEqual(normal.snapshot.models, [snapshot.models[1]]);
    assert.deepEqual(imported.snapshot, snapshot);
});

test("scheduled cleanup removes expired data despite WTA failure and preserves active history", async t => {
    const mf = new Miniflare({ script: "export default { fetch() { return new Response('ok'); } }", modules: true,
        compatibilityDate: "2026-07-30", d1Databases: { ENTRY_LISTS_DB: "rollover-test" } });
    t.after(() => mf.dispose());
    const db = await mf.getD1Database("ENTRY_LISTS_DB");
    const schema = await readFile(new URL("schema.sql", import.meta.url), "utf8");
    for (const sql of schema.split(";").filter(part => part.trim())) await db.prepare(sql).run();
    const now = Date.parse("2026-11-23T23:00:00Z");
    const expired = { id: "EXPIRED", week: "2026-11-23", main: [{ name: "Expired player" }], qualifying: [], changes: [{ name: "Expired change" }] };
    const active = { id: "ACTIVE", week: "2026-11-30", main: [{ name: "Active player" }], qualifying: [], changes: [{ name: "Active change" }] };
    const original = { fetched_at: "2026-11-22T22:50:00.000Z", saved_at: "2026-11-22T22:55:00.000Z",
        window_start: "2026-11-23", window_end: "2026-12-21", models: [expired, active],
        hidden_models: [{ id: "HIDDEN", week: "2026-12-07", changes: [{ name: "Hidden change" }] }] };
    const oldJob = JSON.stringify({ window_start: original.window_start, stage: "entries", models: [expired] });
    const writeOriginal = () => db.prepare("UPDATE entry_list_state SET snapshot = ?, job = ?, job_expires_at = ?, " +
        "next_refresh_at = 0, lease_until = 0, lease_token = NULL, error = NULL WHERE id = 1")
        .bind(JSON.stringify(original), oldJob, now + 600000).run();
    await writeOriginal();
    for (const model of [expired, active, ...original.hidden_models]) {
        await db.prepare("INSERT INTO entry_legacy_history (tournament_id, week, rows_json) VALUES (?, ?, '[]')")
            .bind(model.id, model.week).run();
    }
    await db.prepare("INSERT INTO entry_ranking_cache VALUES ('2026-10-01', '[]', ?), ('2026-10-08', '[]', ?)")
        .bind(now - 1, now + 10000).run();
    const clock = t.mock.method(Date, "now", () => now);
    const fetchMock = t.mock.method(globalThis, "fetch", async () => new Response("WTA unavailable", { status: 503 }));
    await scheduledEntryRefresh({ ENTRY_LISTS_DB: db });
    fetchMock.mock.restore();
    clock.mock.restore();
    const row = await db.prepare("SELECT * FROM entry_list_state WHERE id = 1").first();
    const saved = JSON.parse(row.snapshot);
    assert.deepEqual(saved.models, [active]);
    assert.equal(Object.hasOwn(saved, "hidden_models"), false);
    assert.equal(saved.window_start, "2026-11-30");
    assert.equal(saved.window_end, "2026-12-28");
    assert.equal(saved.fetched_at, original.fetched_at);
    assert.equal(saved.saved_at, original.saved_at);
    assert.equal(row.job, null);
    assert.match(row.error, /last saved lists/);
    assert.doesNotMatch(row.snapshot, /Expired|Hidden/);
    assert.deepEqual((await db.prepare("SELECT tournament_id FROM entry_legacy_history").all()).results, [{ tournament_id: "ACTIVE" }]);
    assert.deepEqual((await db.prepare("SELECT ranking_date FROM entry_ranking_cache").all()).results, [{ ranking_date: "2026-10-08" }]);

    await writeOriginal();
    await db.prepare("UPDATE entry_list_state SET lease_until = ?, lease_token = 'current-owner' WHERE id = 1").bind(now + 90000).run();
    const leased = await pruneExpiredEntryData(db, now);
    assert.equal(leased.snapshot, JSON.stringify(original), "cleanup must not disturb a running collection");
    await db.prepare("UPDATE entry_list_state SET lease_until = 0, lease_token = NULL WHERE id = 1").run();
    const newer = { ...saved, models: [active, { ...active, id: "NEWLY_SAVED" }] };
    const concurrentDB = {
        prepare: sql => db.prepare(sql),
        async batch(statements) {
            await db.prepare("UPDATE entry_list_state SET snapshot = ?, job = NULL WHERE id = 1").bind(JSON.stringify(newer)).run();
            return db.batch(statements);
        },
    };
    const concurrent = await pruneExpiredEntryData(concurrentDB, now);
    assert.deepEqual(JSON.parse(concurrent.snapshot), newer, "a stale cleanup must not overwrite a newer completed snapshot");

    await db.prepare("UPDATE entry_list_state SET snapshot = NULL, job = NULL, lease_until = 0 WHERE id = 1").run();
    await pruneExpiredEntryData(db, now);
    assert.equal((await db.prepare("SELECT count(*) AS count FROM entry_legacy_history").first()).count, 0,
        "without displayed tournaments no imported history may remain");
});

test("unchanged cleanup writes no state while expired records and abandoned work still clear", async t => {
    const mf = new Miniflare({ script: "export default { fetch() { return new Response('ok'); } }", modules: true,
        compatibilityDate: "2026-07-30", d1Databases: { ENTRY_LISTS_DB: "idle-cleanup-test" } });
    t.after(() => mf.dispose());
    const db = await mf.getD1Database("ENTRY_LISTS_DB");
    const schema = await readFile(new URL("schema.sql", import.meta.url), "utf8");
    for (const sql of schema.split(";").filter(part => part.trim())) await db.prepare(sql).run();
    const now = Date.parse("2026-11-17T11:00:00Z"), window = createEntryJob(now);
    const snapshot = { fetched_at: new Date(now).toISOString(), saved_at: new Date(now).toISOString(),
        window_start: window.window_start, window_end: window.window_end,
        models: [{ id: "ACTIVE", week: window.window_start, main: [], qualifying: [], changes: [] }] };
    await db.prepare("UPDATE entry_list_state SET snapshot = ? WHERE id = 1").bind(JSON.stringify(snapshot)).run();
    const before = await db.prepare("SELECT * FROM entry_list_state WHERE id = 1").first();
    let writes = 0;
    const measuredDB = {
        prepare: sql => db.prepare(sql),
        async batch(statements) {
            const results = await db.batch(statements);
            writes += results.reduce((sum, result) => sum + result.meta.rows_written, 0);
            return results;
        },
    };
    await db.prepare("CREATE TRIGGER reject_idle_update BEFORE UPDATE ON entry_list_state " +
        "BEGIN SELECT RAISE(ABORT, 'unchanged state must not be written'); END").run();
    assert.deepEqual(await pruneExpiredEntryData(measuredDB, now), before);
    assert.equal(writes, 0, "an idle tick must not consume any row writes");

    for (const [id, week] of [["ACTIVE", window.window_start], ["ABSENT", window.window_start], ["OLD", "2026-11-16"]]) {
        await db.prepare("INSERT INTO entry_legacy_history VALUES (?, ?, '[]')").bind(id, week).run();
    }
    await db.prepare("INSERT INTO entry_ranking_cache VALUES ('expired', '[]', ?), ('current', '[]', ?)")
        .bind(now, now + 1000).run();
    assert.deepEqual(await pruneExpiredEntryData(measuredDB, now), before,
        "expired records must be removed without rewriting unchanged display or job state");
    assert.ok(writes > 0);
    assert.deepEqual((await db.prepare("SELECT tournament_id FROM entry_legacy_history").all()).results,
        [{ tournament_id: "ACTIVE" }]);
    assert.deepEqual((await db.prepare("SELECT ranking_date FROM entry_ranking_cache").all()).results,
        [{ ranking_date: "current" }]);
    writes = 0;
    await pruneExpiredEntryData(measuredDB, now);
    assert.equal(writes, 0, "subsequent idle ticks must stay write-free");
    await db.prepare("DROP TRIGGER reject_idle_update").run();

    await db.prepare("UPDATE entry_list_state SET lease_token = 'abandoned', lease_until = ? WHERE id = 1")
        .bind(now - 1).run();
    const released = await pruneExpiredEntryData(measuredDB, now);
    assert.equal(released.lease_token, null);
    assert.equal(released.lease_until, 0);
    const job = JSON.stringify({ window_start: window.window_start, window_end: window.window_end, stage: "entries" });
    await db.prepare("UPDATE entry_list_state SET job = ?, job_expires_at = ? WHERE id = 1")
        .bind(job, now - 1).run();
    const expired = await pruneExpiredEntryData(measuredDB, now);
    assert.equal(expired.job, null);
    assert.equal(expired.job_expires_at, 0);
    assert.equal(expired.snapshot, before.snapshot);
    await db.prepare("UPDATE entry_list_state SET job = ?, job_expires_at = ? WHERE id = 1")
        .bind(job, now + 1000).run();
    writes = 0;
    const active = await pruneExpiredEntryData(measuredDB, now);
    assert.equal(active.job, job);
    assert.equal(active.job_expires_at, now + 1000);
    assert.equal(writes, 0, "a retained unleased job must not be rewritten either");
});
