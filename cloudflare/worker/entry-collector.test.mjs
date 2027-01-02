import assert from "node:assert/strict";
import test from "node:test";
import { deflateSync } from "node:zlib";
import { build } from "esbuild";
import { Miniflare } from "miniflare";
import { createEntryJob } from "./entry-collector.mjs";
import { monday, rankingDates, slug } from "./entry-utils.mjs";
import singlesSnapshot from "../../web/ao27-singles.json" with { type: "json" };
import qualifyingSnapshot from "../../web/ao27-qualifying.json" with { type: "json" };

const tournament = { tournamentGroup: { id: 1, name: "EXAMPLE" }, year: 2026, level: "WTA 125",
    startDate: "2026-11-09", endDate: "2026-11-15", city: "EXAMPLE" };
const person = (id, name, country = "ARG") => `<article class="tournament-player-card" data-player-name="${name}">
    <a href="/players/${id}/example"><span>${name}</span></a>
    <span class="tournament-player-card__country-text">${country}</span></article>`;
const html = `<div class="tournament-player-list__tab" data-ui-tab="Singles">${person(1, "Main Player")}</div>
    <div class="tournament-player-list__tab" data-ui-tab="Doubles">${person(99, "Doubles Only")}</div>
    <div class="tournament-player-list__tab" data-ui-tab="Qualifying">${person(2, "Qualifier")}</div>`;
const page = (content, index = 0, total = content.length) => ({ pageInfo: { page: index, numEntries: total }, content });
const ranking = (id, rank = id, name = "Player " + id) => ({ player: { id, fullName: name, countryCode: "ARG" }, ranking: rank });
const compact = (id, rank = Number(id)) => ({ id: String(id), name: "Cached " + id, country: "FRA", rank });
let runtime;

test.before(async () => {
    const output = await build({ bundle: true, format: "esm", platform: "browser", write: false,
        stdin: { resolveDir: import.meta.dirname, contents: `
            import {parseWorkerEntryList, advanceEntryJob} from './entry-collector.mjs';
            export default {async fetch(request) {
                const input = await request.json(), calls = [], saved = {};
                try {
                    if (input.action === 'parse') return Response.json(await parseWorkerEntryList(input.html, input.tournament));
                    const result = await advanceEntryJob(input.job, {
                        async fetchJSON(path, params) {
                            calls.push({path, params});
                            const pages = path.endsWith('/ranked') ? input.rankPages : input.calendarPages;
                            if (!pages?.[params.page]) throw new Error('Unexpected fixture request');
                            return pages[params.page];
                        },
                        async fetchHTML(path) { calls.push({path}); return input.html; },
                        fetchEntryPdf: input.pdf && (async path => {
                            calls.push({path});
                            const data = path.endsWith('Womens-Singles.pdf') ? input.singles : input.pdf;
                            return Uint8Array.from(atob(data), value => value.charCodeAt(0));
                        }),
                        async loadRankings(date) { return input.cache?.[date] || null; },
                        async loadSpecialRankings() { return input.specialRankings || null; },
                        async saveRankings(date, rows) { saved[date] = rows; },
                    }, input.previousModels);
                    return Response.json({...result, calls, saved});
                } catch (error) { return Response.json({error: error.message, calls, saved}, {status: 422}); }
            }};
        ` } });
    runtime = new Miniflare({ modules: true, script: output.outputFiles[0].text, compatibilityDate: "2026-07-30" });
});
test.after(async () => { await runtime?.dispose(); });

async function run(input) {
    const response = await runtime.dispatchFetch("https://collector.test/", { method: "POST", body: JSON.stringify(input) });
    return { status: response.status, ...await response.json() };
}

test("source deadlines and tournament slugs match the official entry-list paths", () => {
    assert.equal(rankingDates("2026-11-09", "2026-11-05").main, "2026-10-12");
    assert.equal(rankingDates("2026-11-07", "2026-11-05").main, "2026-10-12");
    assert.equal(rankingDates("2026-12-28", "2026-11-05").main, "2026-11-02");
    assert.equal(slug("La Bisbal D'Empordá #2"), "la-bisbal-d-emporda-2");
});

test("native Worker parser isolates Singles and Qualifying, preserves accents and reads matching event metadata", async () => {
    const structured = `<script type="application/ld+json">{bad JSON}</script>
        <script type="application/ld+json">${JSON.stringify({ "@type": "SportsEvent", "@id": "/tournaments/99/other", name: "Other event" })}</script>
        <script type="application/ld+json">${JSON.stringify({ "@type": "SportsEvent", "@id": "/tournaments/1/example/2026/player-list", name: "Player page" })}</script>
        <script type="application/ld+json">${JSON.stringify({ "@type": "SportsEvent", "@id": "/tournaments/1/example/2026", name: "Actual Event", startDate: "2026-11-07T12:00:00Z" })}</script>`;
    const result = await run({ action: "parse", tournament, html: structured + html.replace("Main Player", "Léolia Jeanjean") +
        `<div class="tournament-player-list__tab" data-ui-tab="Singles">${person(1, "Léolia Jeanjean")}</div>` });
    assert.equal(result.status, 200);
    assert.deepEqual(result.main, [{ id: "1", name: "Léolia Jeanjean", country: "ARG" }]);
    assert.deepEqual(result.qualifying, [{ id: "2", name: "Qualifier", country: "ARG" }]);
    assert.deepEqual(result.complete, { main: true, qualifying: true });
    assert.equal(result.name, "Actual Event");
    assert.equal(result.start, "2026-11-07");
});

test("native parser handles link fallbacks and rejects unrecognized pages without rejecting unpublished lists", async () => {
    const result = await run({ action: "parse", tournament, html: `<div class="tournament-player-list__tab" data-ui-tab="Singles">
        <a href="/players/3/renata-zarazua"><span>Renata Zarazúa</span></a>
        <a href="/players/4/alina-charaeva" aria-label="Alina Charaeva"></a></div>` });
    assert.equal(result.status, 200);
    assert.equal(result.main[0].name, "Renata Zarazúa");
    assert.equal(result.main[1].name, "Alina Charaeva");
    const empty = await run({ action: "parse", tournament, html: '<div class="tournament-player-list__tab" data-ui-tab="Qualifying"></div>' });
    assert.equal(empty.status, 200);
    assert.deepEqual(empty.main, []);
    assert.deepEqual(empty.qualifying, []);
    const unknown = await run({ action: "parse", tournament, html: '<div class="tournament-player-list__tab" data-ui-tab="Doubles"></div>' });
    assert.equal(unknown.status, 422);
    assert.match(unknown.error, /unrecognized/);
});

test("the qualifying list requires a gap greater than ten and an eligible SR window", async () => {
    const parsed = await run({ action: "parse", tournament, html: `<div class="tournament-player-list__tab" data-ui-tab="Singles">
        ${person(8, "Official SR").replace("</article>", '<span class="tournament-player-card__entry">Special Ranking</span></article>')}</div>` });
    const original = createEntryJob(Date.parse("2026-12-19T12:00:00Z"));
    const qualifying = [{ id: "1", rank: 150 }, { id: "2", rank: 177 }, { id: "3", rank: 190 },
        { id: "4", rank: 200 }, { id: "5", rank: 211 }, { id: "6", rank: 230 },
        { id: "7", rank: 900, entry_type: "other" }];
    const job = { ...original, stage: "rankings", models: [{ id: "example", label: "Example", week: "2027-01-04",
        qualifying, main: parsed.main, complete: { main: true, qualifying: true } }] };
    const window = rank => [{ rank, from: "2026-10-19", until: "2027-10-18" }];
    const specialRankings = { verifiedThrough: "2026-12-14", players: { 3: window(106), 4: window(130), 5: window(150),
        6: [{ rank: 160, from: "2025-11-17", until: "2026-11-16" }], 8: window(88) } };

    const result = await run({ job, specialRankings });
    assert.equal(result.done, true);
    const list = result.models[0].qualifying;
    assert.deepEqual(list.map(player => player.rank), ["SR", 150, "SR", 177, 200, 230, 900]);
    assert.equal(list[0].current_rank, 190);
    assert.equal(list[0].special_ranking, "inferred");
    assert.equal(list[0].entry_rank, 106);
    assert.equal(list[2].entry_rank, 150);
    assert.equal(result.models[0].main[0].special_ranking, "official");
    assert.equal(result.models[0].main[0].rank, "SR");
    assert.equal(result.models[0].main[0].entry_rank, 88);
    assert.equal(result.models[0].main[0].entry_rank_inferred, true);

    const stale = await run({ job, specialRankings: { ...specialRankings, verifiedThrough: "2026-11-30" } });
    assert.deepEqual(stale.models[0].qualifying.map(player => player.rank), qualifying.map(player => player.rank));
    assert.equal(stale.models[0].main[0].rank, "SR");
    assert.equal(stale.models[0].main[0].entry_rank, undefined);
});

test("a better deadline rank beats an inferred SR even when the ordinary rank has a gap", async () => {
    const qualifying = [{ id: "1", rank: 123 }, { id: "329408", rank: 134 }, { id: "2", rank: 153 }];
    const model = { id: "example", label: "Example", week: "2027-01-04", main: [], qualifying,
        complete: { qualifying: true } };
    const job = { ...createEntryJob(Date.parse("2026-12-28T12:00:00Z")), stage: "rankings", models: [model] };
    const specialRankings = { verifiedThrough: "2026-12-21", players: {
        329408: [{ rank: 136, from: "2026-03-30", until: "2027-03-29" }],
    } };
    const result = await run({ job, specialRankings });
    assert.deepEqual(result.models[0].qualifying, qualifying);
});

test("a missing player or an expired, unbounded or unconfirmed SR cannot reorder the WTA list", async () => {
    const qualifying = [
        { id: "1", rank: 83 }, { id: "2", rank: 170 }, { id: "3", rank: 190 },
        { id: "4", rank: 205 }, { id: "5", rank: 210 }, { id: "6", rank: 447, entry_type: "other" },
        { id: "7", rank: null },
    ];
    const model = { id: "example", label: "Example", week: "2027-01-11", main: [], qualifying,
        complete: { qualifying: true } };
    const job = { ...createEntryJob(Date.parse("2026-12-26T12:00:00Z")), stage: "rankings", models: [model] };
    const active = { rank: 120, from: "2026-07-13", until: "2027-01-11" };
    const evidence = { from: "2023-12-21", verifiedThrough: "2026-12-21", players: {
        3: [active], 4: [{ ...active, until: "2027-01-04" }], 7: [{ ...active, until: null }],
    }, possibleFreezes: { 2: [active] } };
    const ranks = async specialRankings => {
        const { models } = await run({ job, specialRankings });
        return models[0].qualifying.map(player => player.rank);
    };
    assert.deepEqual(await ranks(evidence), [83, "SR", 170, 205, 210, 447, null]);
    assert.equal((await run({ job, specialRankings: evidence })).models[0].qualifying[1].entry_rank, 120);
    for (const change of [{ players: undefined }, { verifiedThrough: "2026-11-30" }]) {
        assert.deepEqual(await ranks({ ...evidence, ...change }), qualifying.map(player => player.rank));
    }
});

test("the Australian Open uses the two official PDFs without fetching the WTA page or replacing PDF ranks", async () => {
    const ao = { ...tournament, tournamentGroup: { id: 901, name: "AUSTRALIAN OPEN" }, year: 2027,
        startDate: "2027-01-17", level: "Grand Slam", city: "MELBOURNE" };
    const result = await run({ job: createEntryJob(Date.parse("2027-01-02T12:00:00Z")), calendarPages: [page([ao])],
        html: "<html>Broken WTA page</html>" });
    assert.equal(result.done, true);
    assert.deepEqual(result.calls.map(call => call.path), ["/api/tennis/tournaments/"]);
    const [model] = result.models;
    assert.match(model.sources.main, /Womens-Singles\.pdf$/);
    assert.match(model.sources.qualifying, /Womens-Qualifying\.pdf$/);
    assert.deepEqual(model.complete, { main: true, qualifying: true, alternates: true });
    assert.deepEqual([model.main.length, model.qualifying.length, model.alternates.length], [111, 128, 4]);
    assert.deepEqual(model.main.filter(player => player.special_ranking === "official").map(player => player.entry_rank),
        [38, 38, 71, 82, 89]);
    assert.equal(model.qualifying.filter(player => player.rank === "SR").length, 8);
    assert.deepEqual(model.main.slice(102, 104).map(player => player.id), ["324261", "328139"]);
    assert.equal(model.qualifying[0].name, "Solana Sierra");
    assert.equal(model.qualifying[0].rank, 105);
    assert.equal(model.qualifying.at(-1).name, "Renee Alame");
    assert.deepEqual(model.qualifying.slice(117, 120).map(player => [player.id, player.rank]),
        [["316009", 230], ["320759", 231], ["320013", 300]]);
    assert.equal(model.qualifying[116].id, "323677");
    assert.deepEqual(model.alternates.map(player => player.rank), [232, 233, 234, 236]);
    const active = new Set([...model.main, ...model.qualifying, ...model.alternates].map(player => player.id));
    assert.equal(active.size, 243);
    assert.deepEqual(model.mainWithdrawals.map(player => player.player_id), ["320319", "330799"]);
    assert.deepEqual(model.withdrawals.map(player => player.player_id), ["324361", "330147", "325826"]);
    assert.ok([...model.mainWithdrawals, ...model.withdrawals].every(player => !active.has(player.player_id)));
});

function entryPdf(rows, date, main = false) {
    const text = (x, y, value) => "BT /F1 9 Tf 1 0 0 1 " + x + " " + y + " Tm [(" + value + ")] TJ ET";
    const title = main ? "Women's Singles Main Draw Entry List" : "Women's Qualifying Entry List";
    const cells = [text(85, 800, title), text(36, 760, "As of " + date)];
    for (const [index, [name, country, rank, withdrawn]] of rows.entries()) {
        const x = index < 65 ? 0 : main ? 270 : 285, y = 730 - index % 65 * 10;
        const label = rank.replace(" (SR)", "").replace(" (WC)", "");
        cells.push(text(x + 39, y, rank.endsWith("(SR)") ? "*" + label : label),
            text(x + 85, y, rank.endsWith("(WC)") ? "WC - " + name : name));
        if (country) cells.push(text(x + (main ? 235 : 251), y, country));
        if (withdrawn) cells.push((x + 85) + " " + (y + 1.5) + " 75 0.75 re f*");
    }
    const stream = deflateSync(cells.join("\n"));
    return Buffer.concat([
        Buffer.from("%PDF-1.7\n1 0 obj\n<</Count 1/Contents 2 0 R/Font<</F1 3 0 R>>>>\nendobj\n" +
            "2 0 obj\n<</Filter/FlateDecode/Length " + stream.length + ">>stream\n"),
        stream, Buffer.from("\nendstream\nendobj\n%%EOF"),
    ]).toString("base64");
}

test("both PDFs drive withdrawals and promotions, and a partial PDF keeps the last complete field", async () => {
    const ao = { ...tournament, tournamentGroup: { id: 901, name: "AUSTRALIAN OPEN" }, year: 2027,
        startDate: "2027-01-17", level: "Grand Slam", city: "MELBOURNE" };
    const input = { job: createEntryJob(Date.parse("2027-01-03T12:00:00Z")), calendarPages: [page([ao])] };
    const main = singlesSnapshot.main.map(row => row.slice(0, 3));
    const rows = qualifyingSnapshot.qualifying.map(row => row.slice(0, 3));
    main[0].push(true);
    main.splice(104, 0, [...rows[0]]);
    rows[0].push(true);
    rows.splice(119, 0, ["Xinyu Gao", "CHN", "232"]);
    const date = "Sunday 3 January 2027";
    const singles = entryPdf(main, date, true);
    const pdf = entryPdf(rows, date);
    const result = await run({ ...input, singles, pdf });
    assert.equal(result.done, true);
    const [model] = result.models;
    assert.deepEqual(result.calls.slice(1).map(call => call.path), [model.sources.main, model.sources.qualifying]);
    assert.equal(model.mainAsOf, "2027-01-03");
    assert.equal(model.qualifyingAsOf, "2027-01-03");
    assert.equal(model.main[103].id, "329081");
    assert.equal(model.mainWithdrawals.at(-1).player_id, "324166");
    assert.equal(model.mainWithdrawals.at(-1).pos, 1);
    assert.equal(model.qualifying.length, 128);
    assert.equal(model.qualifying[0].id, "335303");
    assert.equal(model.qualifying[118].id, "322925");
    assert.equal(model.alternates.length, 3);
    assert.ok(!model.withdrawals.some(row => row.player_id === "329081"));
    assert.equal(model.withdrawals[0].date, "2026-12-28");
    for (const partial of [{ pdf: entryPdf(rows.slice(1, -1), date) },
        { singles: entryPdf(main.slice(0, 100), date, true) },
        { singles: entryPdf(main, "Saturday 2 January 2027", true) }]) {
        const failed = await run({ ...input, singles, pdf, ...partial, previousModels: [model] });
        assert.equal(failed.job.models[0].retained, true);
        assert.deepEqual(failed.job.models[0].main, model.main);
        assert.deepEqual(failed.job.models[0].qualifying, model.qualifying);
    }
});

test("the Australian Open confirms Begu's SR eligibility for the same opening ranking date", async () => {
    const adelaide = { ...tournament, tournamentGroup: { id: 2014, name: "ADELAIDE" }, year: 2027,
        startDate: "2027-01-11", level: "WTA 500", city: "ADELAIDE" };
    const ao = { ...adelaide, tournamentGroup: { id: 901, name: "AUSTRALIAN OPEN" },
        startDate: "2027-01-17", level: "Grand Slam", city: "MELBOURNE" };
    const finals = { ...tournament, tournamentGroup: { id: 808, name: "FINALS" }, level: "Finals" };
    const roster = `<div class="tournament-player-list__tab" data-ui-tab="Qualifying">
        ${person(313169, "Irina-Camelia Begu-Crivoi", "ROU").replace("</article>",
            '<span class="tournament-player-card__entry">Qualifier</span></article>')}
        ${person(326160, "Xiyu Wang", "CHN")}</div>`;
    const { job } = await run({ job: createEntryJob(Date.parse("2026-12-26T12:00:00Z")),
        calendarPages: [page([finals, adelaide, ao])], html: roster });
    const cache = { "2026-11-16": [compact(313169, 447), compact(326160, 83)],
        "2026-12-21": [compact(313169, 455), compact(326160, 82)] };
    const { models } = await run({ job, cache, specialRankings: { verifiedThrough: "2026-12-21", players: {} } });
    const [begu, wang] = models[0].qualifying;
    assert.equal(wang.rank, 83);
    assert.deepEqual([begu.rank, begu.special_ranking, begu.current_rank, begu.seed_rank],
        ["SR", "inferred", 447, 455]);
    assert.equal(begu.entry_rank, 82);
    assert.equal(models[1].main.find(player => player.id === "313169").entry_rank, 82);

    const differentDate = { ...models[0], dates: { ...models[0].dates, qualifying: "2026-12-07" },
        qualifying: [wang, { id: "313169", rank: 447 }] };
    const other = await run({ job: { ...job, stage: "rankings", ranking_dates: [], models: [differentDate, models[1]] } });
    assert.equal(other.models[0].qualifying[1].rank, 447);
});

test("Wang's published Hobart entry rank identifies her SR despite a missing WTA rank", async () => {
    const wang = { id: "317510", rank: null };
    const model = { id: "hobart", label: "Hobart", wta_id: "1050", year: 2027, week: "2027-01-11",
        main: [{ id: "1", rank: 71 }, wang, { id: "2", rank: null }], qualifying: [wang] };
    const otherEvent = { ...model, id: "other-event", wta_id: "1049" };
    const otherYear = { ...model, id: "other-year", year: 2028 };
    const { models } = await run({ job: { ...createEntryJob(Date.parse("2026-12-19T12:00:00Z")),
        stage: "rankings", models: [model, otherEvent, otherYear] } });

    const hobart = models.find(row => row.id === model.id);
    assert.deepEqual(hobart.main.map(player => player.rank), [71, "SR", null]);
    assert.deepEqual(hobart.main[1], { ...wang, rank: "SR", current_rank: null, special_ranking: "inferred", entry_rank: 71 });
    assert.equal(hobart.qualifying[0].rank, null);
    assert.ok(models.filter(row => row.id !== model.id).every(row => row.main[1].rank === null));
});

test("native parser decodes player-name attributes and text references consistently", async () => {
    const result = await run({ action: "parse", tournament, html: `<div class="tournament-player-list__tab" data-ui-tab="Singles">
        ${person(5, "Ana &amp; Mar&#237;a")}
        <a href="/players/6/ana-maria">Ana &amp; Mar&#237;a</a></div>` });
    assert.equal(result.status, 200);
    assert.equal(result.main[0].name, "Ana & María");
    assert.equal(result.main[1].name, "Ana & María");
});

test("impossible calendar and page dates fail instead of silently moving an event into another week", async () => {
    const structured = `<script type="application/ld+json">${JSON.stringify({ "@type": "SportsEvent",
        "@id": "/tournaments/1/example/2026", startDate: "2026-02-30" })}</script>`;
    const parsed = await run({ action: "parse", tournament, html: structured + html });
    assert.equal(parsed.status, 422);
    assert.match(parsed.error, /invalid tournament date/);
    const calendar = await run({ job: createEntryJob(Date.parse("2026-02-26T12:00:00Z")), html,
        calendarPages: [page([{ ...tournament, startDate: "2026-02-30" }])] });
    assert.equal(calendar.status, 422);
    assert.match(calendar.error, /invalid tournament date/);
    assert.equal(calendar.calls.length, 1, "invalid dates are rejected before fetching entry lists or rankings");
    const leapDay = await run({ action: "parse", tournament: { ...tournament, startDate: "2024-02-29" }, html });
    assert.equal(leapDay.status, 200);
    assert.equal(leapDay.start, "2024-02-29");
});

test("the Monday collection also covers the current week without shortening the future window", async () => {
    const job = createEntryJob(Date.parse("2026-11-08T23:15:00Z"));
    assert.equal(job.today, "2026-11-09");
    assert.equal(job.window_start, "2026-11-09");
    assert.equal(job.window_end, "2026-12-14");
    const result = await run({ job, html: '<div class="tournament-player-list__tab" data-ui-tab="Singles"></div>',
        calendarPages: [page([{ ...tournament, startDate: "2026-11-15" },
            { ...tournament, tournamentGroup: { id: 2, name: "CURRENT WEEK" }, startDate: "2026-11-09" },
            { ...tournament, tournamentGroup: { id: 3, name: "CANCELLED", metadata: { cancelledSeasons: "2026" } }, startDate: "2026-11-16" },
            { ...tournament, tournamentGroup: { id: 4, name: "ITF" }, level: "ITF W75", startDate: "2026-11-16" },
            { ...tournament, tournamentGroup: { id: 2084, name: "UNITED CUP" }, level: "WTA 500", startDate: "2026-11-16" }])] });
    assert.equal(result.status, 200);
    const current = await run({ job: result.job, html: '<div class="tournament-player-list__tab" data-ui-tab="Singles"></div>' });
    assert.equal(current.job.models.length, 2);
    const completed = await run({ job: current.job });
    assert.equal(completed.done, true);
    assert.deepEqual(completed.calls, [], "a resumed job skips the United Cup team event without requesting its page");
    assert.deepEqual(completed.models.map(model => model.week), ["2026-11-09", "2026-11-16"]);
    assert.equal(completed.models[1].dates.main, "2026-10-19");
    assert.equal(createEntryJob(Date.parse("2026-11-10T12:00:00Z")).window_start, "2026-11-16");
});

test("an unavailable Monday player list still allows upcoming lists to publish", async () => {
    const job = createEntryJob(Date.parse("2026-11-09T08:00:00Z"));
    const nextTournament = { ...tournament, tournamentGroup: { id: 2, name: "NEXT" }, startDate: "2026-11-16" };
    const unavailable = await run({ job, html: "<html></html>", calendarPages: [page([tournament, nextTournament])] });
    assert.equal(unavailable.status, 200);
    assert.equal(unavailable.job.entry_index, 1);
    const next = await run({ job: unavailable.job, html: '<div class="tournament-player-list__tab" data-ui-tab="Singles"></div>' });
    const completed = await run({ job: next.job });
    assert.deepEqual(completed.models.map(model => model.wta_id), ["2"]);
});

test("full collection reuses cached deadline dates and saves only complete rankings", async () => {
    const job = createEntryJob(Date.parse("2026-11-05T12:00:00Z"));
    const first = await run({ job, html, calendarPages: [page([tournament])] });
    assert.equal(first.status, 200);
    assert.equal(first.done, false);
    assert.equal(first.calls.filter(call => call.path.startsWith('/site/')).length, 1);
    const result = await run({ job: first.job,
        cache: { "2026-10-12": [compact(1, 10)] }, rankPages: [[ranking(2, 30, "Qualifier Official")]] });
    assert.equal(result.status, 200);
    assert.equal(result.done, true);
    assert.ok(result.calls.length <= 4);
    assert.deepEqual(result.models[0].main, [compact(1, 10)]);
    assert.deepEqual(result.models[0].qualifying, [{ id: "2", name: "Qualifier Official", country: "ARG", rank: 30 }]);
    const ranked = result.calls.filter(call => call.path.endsWith("/ranked"));
    assert.equal(ranked.length, 1);
    assert.equal(ranked[0].params.at, "2026-10-19");
    assert.equal(ranked[0].params.metric, "SINGLES");
    assert.deepEqual(Object.keys(result.saved), ["2026-10-19"]);
});

test("the season opening uses one post-Finals ranking through the Australian Open in both draws", async () => {
    for (const [season, today, finalsEnd, australianOpen, afterOpen, frozen] of [
        [2027, "2026-12-21", "2026-11-15", "2027-01-17", "2027-01-18", "2026-11-16"],
        [2028, "2027-12-27", "2027-11-14", "2028-01-23", "2028-01-24", "2027-11-15"],
    ]) {
        const event = (id, name, startDate, level = "WTA 125", year = season, endDate = startDate) =>
            ({ tournamentGroup: { id, name }, year, level, city: name, startDate, endDate });
        const cal = [
            event(808, "FINALS", finalsEnd.slice(0, 4) + "-11-08", "Finals", season - 1, finalsEnd),
            event(2096, "CANBERRA", `${season}-01-04`),
            event(1049, "AUCKLAND", `${season}-01-04`, "WTA 250"),
            event(800, "BRISBANE", `${season}-01-03`, "WTA 500"),
            event(901, "AUSTRALIAN OPEN", australianOpen, "Grand Slam"),
            event(14, "LATER", afterOpen),
        ];
        let job = createEntryJob(Date.parse(today + "T12:00:00Z"));
        const previousModels = [
            { id: "WTA_125_CANBERRA", week: monday(cal[1].startDate), main: [compact(1, 200)] },
            { id: "WTA_250_AUCKLAND", week: monday(today), main: [compact(8, 201)] },
        ];
        const cache = { [monday(today)]: [compact(1, 30)] };
        const rankPages = [page([ranking(1, 10), ranking(2, 20)])];
        const rankingCalls = [];
        for (let step = 0; step < cal.length && job.stage !== "complete"; step++) {
            const result = await run({ job, calendarPages: [page(cal)], cache, previousModels, rankPages,
                html: step < 2 ? html.replace('data-ui-tab="Singles"', 'data-ui-tab="Other"') : html });
            assert.equal(result.status, 200, result.error);
            job = result.job;
            rankingCalls.push(...result.calls.filter(call => call.path.endsWith("/ranked")));
        }
        assert.equal(job.stage, "complete");
        const opening = job.models.filter(model => model.wta_id !== "14");
        assert.deepEqual(opening.map(model => model.wta_id).sort(),
            season === 2027 ? ["1049", "2096", "800", "901"] : ["1049", "2096", "800"]);
        for (const model of opening) {
            assert.equal(model.entry_rank_date, frozen);
            assert.equal(model.dates.main, frozen);
            assert.equal(model.dates.qualifying, frozen);
            if (model.wta_id === "901") {
                assert.equal(model.main[0].rank, 1);
                assert.equal(model.qualifying[0].rank, 105);
                continue;
            }
            assert.equal(model.qualifying[0].rank, 20);
            if (model.wta_id === "1049") assert.deepEqual(model.main, []);
            else {
                assert.equal(model.main[0].rank, 10);
                assert.equal(model.main[0].seed_rank, 30);
            }
        }
        const retained = opening.find(model => model.wta_id === "2096");
        assert.equal(retained.main_retained, true);
        assert.equal(retained.dates.mainAvailable, rankingDates(cal[1].startDate, today).mainAvailable);
        const later = job.models.find(model => model.wta_id === "14");
        assert.deepEqual(later.dates, rankingDates(afterOpen, today));
        assert.deepEqual(rankingCalls.map(call => [call.params.metric, call.params.at]), [["SINGLES", frozen]]);
    }
});

function rankingJob() {
    return { ...createEntryJob(Date.parse("2026-11-05T12:00:00Z")), stage: "rankings", ranking_dates: ["2026-10-12"],
        models: [{ id: "EXAMPLE", label: "Example", name: "Example", week: "2026-11-09", dates: { main: "2026-10-12" },
            main: [{ id: "1", name: "Main Player", country: "ARG" }, { id: "9999", name: "Unranked", country: "URU" }], qualifying: [] }] };
}

test("large ranking collections resume from JSON across invocations without exceeding four upstream requests", async () => {
    const pages = Array.from({ length: 6 }, (_, p) => Array.from({ length: p === 5 ? 1 : 100 }, (_, i) => ranking(p * 100 + i + 1)));
    const first = await run({ job: rankingJob(), rankPages: pages });
    assert.equal(first.status, 200);
    assert.equal(first.done, false);
    assert.equal(first.calls.length, 4);
    assert.equal(first.job.ranking_page, 4);
    assert.equal(first.job.ranking_rows.length, 400);
    assert.deepEqual(first.saved, {});
    const second = await run({ job: JSON.parse(JSON.stringify(first.job)), rankPages: pages });
    assert.equal(second.status, 200);
    assert.equal(second.done, true);
    assert.equal(second.calls.length, 2);
    assert.equal(second.saved["2026-10-12"].length, 501);
    assert.equal(second.models[0].main[0].rank, 1);
    assert.equal(second.models[0].main[1].rank, null);
    assert.equal(second.job.ranking_rows.length, 0);
});

test("repeated or truncated ranking pages never become a completed cached date", async () => {
    const hundred = Array.from({ length: 100 }, (_, i) => ranking(i + 1));
    const repeated = await run({ job: rankingJob(), rankPages: [hundred, hundred] });
    assert.equal(repeated.status, 422);
    assert.match(repeated.error, /repeated/);
    assert.deepEqual(repeated.saved, {});
    const truncated = await run({ job: rankingJob(), rankPages: [page(hundred, 0, 250),
        page(Array.from({ length: 50 }, (_, i) => ranking(i + 101)), 1, 250)] });
    assert.equal(truncated.status, 422);
    assert.match(truncated.error, /incomplete/);
    assert.deepEqual(truncated.saved, {});
});

test("cached rankings are validated and the existing country correction is preserved", async () => {
    const good = await run({ job: rankingJob(), cache: { "2026-10-12": [{ ...compact(1), name: "Catherine Harrison", country: "AUS" }] } });
    assert.equal(good.status, 200);
    assert.equal(good.models[0].main[0].country, "USA");
    const bad = await run({ job: rankingJob(), cache: { "2026-10-12": [compact(1), compact(1)] } });
    assert.equal(bad.status, 422);
    assert.match(bad.error, /cached rankings/);
});

test("projected seeds use the latest accepted week without starting a competing Monday ranking fetch", async () => {
    const job = rankingJob();
    job.ranking_dates = ["2026-11-02"];
    job.models[0].dates.main = "2026-11-02";
    const pending = await run({ job, cache: { "2026-10-26": [compact(1, 23)] } });
    assert.equal(pending.status, 200);
    assert.deepEqual(pending.calls, []);
    assert.equal(pending.models[0].main[0].rank, undefined, "a fallback must never be shown as the exact deadline ranking");
    assert.equal(pending.models[0].main[0].seed_rank, 23);
    assert.equal(pending.models[0].main[0].seed, 1);
    const published = await run({ job, cache: { "2026-11-02": [compact(1, 12)] } });
    assert.equal(published.models[0].main[0].rank, 12);
    assert.equal(published.models[0].main[0].seed_rank, 12);
});

test("empty calendars are valid but pagination truncation and malformed WTA identities fail", async () => {
    const empty = await run({ job: createEntryJob(), calendarPages: [page([])] });
    assert.equal(empty.status, 200);
    assert.equal(empty.done, true);
    assert.deepEqual(empty.models, []);
    const truncated = await run({ job: createEntryJob(), calendarPages: [page([], 0, 2)] });
    assert.equal(truncated.status, 422);
    assert.match(truncated.error, /incomplete/);
    const malformed = await run({ job: createEntryJob(), calendarPages: [page([{ ...tournament,
        tournamentGroup: { id: "../../bad", name: "BAD" } }])] });
    assert.equal(malformed.status, 422);
    assert.match(malformed.error, /identity/);
});

test("calendar pagination also yields after four upstream requests", async () => {
    const pages = Array.from({ length: 5 }, (_, index) => page(Array.from({ length: 100 }, () => ({ level: "ITF" })), index, 500));
    const first = await run({ job: createEntryJob(), calendarPages: pages });
    assert.equal(first.status, 200);
    assert.equal(first.done, false);
    assert.equal(first.calls.length, 4);
    assert.equal(first.job.calendar_page, 4);
    const second = await run({ job: first.job, calendarPages: pages });
    assert.equal(second.status, 200);
    assert.equal(second.calls.length, 1);
    assert.equal(second.done, true);
    assert.deepEqual(second.models, []);
});
