import { addDays, freshSpecialRankings, monday, rankingDates, slug, specialRanks, validDate } from "./entry-utils.mjs";
import { projectSeeds } from "./wta-ranking-weeks.mjs";
import { decodeHTML } from "entities";
import manualTournaments from "../../web/manual-tournaments.json" with { type: "json" };
import singlesSnapshot from "../../web/ao27-singles.json" with { type: "json" };
import qualifyingSnapshot from "../../web/ao27-qualifying.json" with { type: "json" };
import { readEntryPdfs } from "./ao-qualifying.mjs";

const LEVELS = new Set(["WTA 125", "WTA 250", "WTA 500", "WTA 1000", "Finals", "WTA Finals", "Grand Slam"]);
const titleCase = value => String(value).toLowerCase().replace(/(^|[\s'-])\p{L}/gu, letter => letter.toUpperCase());
const legacyId = label => label.replaceAll(" ", "_").replaceAll(".", "").replaceAll("-", "_").replaceAll("'", "").toUpperCase();

export function createEntryJob(nowMs = Date.now()) {
    const parts = Object.fromEntries(new Intl.DateTimeFormat("en", {
        timeZone: "Europe/Madrid", year: "numeric", month: "2-digit", day: "2-digit",
    }).formatToParts(new Date(nowMs)).map(part => [part.type, part.value]));
    const today = `${parts.year}-${parts.month}-${parts.day}`;
    const currentWeek = monday(today), start = today === currentWeek ? currentWeek : addDays(currentWeek, 7);
    const end = addDays(currentWeek, 35);
    const year = Number(end.slice(0, 4));
    const openingYear = year >= 2027 && end > `${year}-01-01` && start < `${year}-03-01` ? year : null;
    // Both calendar anchors can lie outside the visible entry-list window.
    const calendarEnd = openingYear ? `${year}-03-01` : end;
    return { started_at: new Date(nowMs).toISOString(), today, window_start: start, window_end: end,
        calendar_from: openingYear ? `${year - 1}-10-01` : addDays(start, -7),
        calendar_to: calendarEnd > end ? calendarEnd : end, opening_year: openingYear,
        stage: "calendar", progress: "Loading WTA calendar…", calendar_page: 0, calendar_count: 0,
        calendar_total: null, tournaments: [], entry_index: 0, models: [], ranking_dates: [], ranking_index: 0,
        ranking_page: 0, ranking_rows: [], ranking_total: null };
}

async function australianOpenEntries(tournament, path, io, old) {
    // The main and qualifying lists share the main event's edition key.
    const key = "https://www.wtatennis.com" + path;
    const config = manualTournaments.entryLists[key], qualifyingConfig = manualTournaments.entryLists[key + "#qual"];
    if (!config || !qualifyingConfig) return null;
    let main = { ...config, ...singlesSnapshot }, qualifying = { ...qualifyingConfig, ...qualifyingSnapshot };
    if (io.fetchEntryPdf) {
        try {
            const [singles, qualifiers] = await Promise.all([io.fetchEntryPdf(main.source), io.fetchEntryPdf(qualifying.source)]);
            const latest = await readEntryPdfs(singles, qualifiers, main, qualifying, old, () => io.loadRankings(main.entryRankDate));
            main = { ...config, ...latest.main };
            qualifying = { ...qualifyingConfig, ...latest.qualifying };
        } catch (error) {
            // A broken or older PDF must never roll back a newer accepted roster.
            if (old?.mainAsOf >= main.asOf || old?.qualifyingAsOf >= qualifying.asOf) throw error;
        }
    }
    const sources = {}, complete = {}, ids = new Set();
    function players(list, side) {
        if (!list?.[side]?.length) return [];
        if (side !== "alternates") sources[side] = list.source;
        complete[side] = true;
        return list[side].map(([name, country, label, , id]) => {
            const match = /^([1-9]\d*)(?: \((SR|WC)\))?$/.exec(label);
            if (!match || !/^\d+$/.test(id) || ids.has(id)) throw new Error("Invalid Australian Open PDF entry.");
            ids.add(id);
            const rank = Number(match[1]);
            if (match[2] === "SR") return { id, name, country, rank: "SR", entry_rank: rank, special_ranking: "official" };
            return { id, name, country, rank, ...(match[2] === "WC" ? { entry_type: "other" } : {}) };
        });
    }
    const model = { name: (main || qualifying).name, start: tournament.startDate, sources, verified: complete, complete,
        main: players(main, "main"), qualifying: players(qualifying, "qualifying") };
    if (qualifying?.alternates?.length) model.alternates = players(qualifying, "alternates");
    if (main?.withdrawals?.length) model.mainWithdrawals = main.withdrawals;
    if (qualifying?.withdrawals?.length) model.withdrawals = qualifying.withdrawals;
    model.mainAsOf = main.asOf;
    model.qualifyingAsOf = qualifying.asOf;
    return model;
}

export async function parseWorkerEntryList(html, tournament) {
    const lists = { Singles: new Map(), Qualifying: new Map() };
    const events = [];
    let section = null, card = null, link = null, jsonText = null, recognized = false;
    const save = (item, target, country) => {
        const match = /^\/players\/(\d+)\/([^/?#]+)/.exec(item.href || "");
        if (!match || !lists[target]) return;
        const name = decodeHTML(item.name || item.label || item.text.trim() || titleCase(match[2].replaceAll("-", " ")));
        const label = decodeHTML(item.card?.entry || "").trim();
        const entryType = /^(?:SR|PR|Special Ranking|Protected Ranking)$/i.test(label) ? "SR" :
            /^(?:WC|Wild ?Card|LL|Lucky Loser|SE|Special Exempt|ALT|Alternate)$/i.test(label) ||
                target === "Singles" && /^(?:Q|Qualifier)$/i.test(label) ? "other" : null;
        lists[target].set(match[1], { id: match[1], name, country: decodeHTML(country).trim() || "-",
            ...(entryType ? { entry_type: entryType } : {}) });
    };
    const rewriter = new HTMLRewriter()
        .on(".tournament-player-list__tab[data-ui-tab]", {
            element(element) {
                const previous = section;
                section = element.getAttribute("data-ui-tab");
                if (lists[section]) recognized = true;
                element.onEndTag(() => { section = previous; });
            },
        })
        .on(".tournament-player-card", {
            element(element) {
                const previous = card;
                const current = { name: element.getAttribute("data-player-name") || "", country: "", entry: "", links: [], section };
                card = current;
                element.onEndTag(() => {
                    for (const item of current.links) save(item, current.section, current.country);
                    card = previous;
                });
            },
        })
        .on('a[href^="/players/"]', {
            element(element) {
                const previous = link;
                const current = { href: element.getAttribute("href"), name: card?.name || "",
                    label: element.getAttribute("aria-label") || "", text: "", section, card };
                link = current;
                if (card) card.links.push(current);
                element.onEndTag(() => {
                    if (!current.card) save(current, current.section, "-");
                    link = previous;
                });
            },
            text(chunk) { if (link) link.text += chunk.text; },
        })
        .on(".tournament-player-card__country-text", {
            text(chunk) { if (card) card.country += chunk.text; },
        })
        .on(".tournament-player-card__entry", {
            text(chunk) { if (card) card.entry += chunk.text; },
        })
        .on('script[type="application/ld+json"]', {
            element(element) {
                jsonText = "";
                element.onEndTag(() => {
                    try {
                        const event = JSON.parse(jsonText);
                        if (event?.["@type"] === "SportsEvent" &&
                            String(event["@id"] || "").includes(`/tournaments/${tournament.tournamentGroup.id}/`)) events.push(event);
                    } catch { /* Ignore unrelated or invalid structured page metadata. */ }
                    jsonText = null;
                });
            },
            text(chunk) { if (jsonText !== null) jsonText += chunk.text; },
        });
    await rewriter.transform(new Response(html, { headers: { "Content-Type": "text/html; charset=utf-8" } })).text();
    if (!recognized) throw new Error("WTA returned an unrecognized entry-list page.");
    const event = events.find(item => !String(item["@id"]).includes("player-list")) || events[0];
    const start = String(event?.startDate || tournament.startDate).slice(0, 10);
    if (!validDate(start)) throw new Error("WTA returned an invalid tournament date.");
    const listed = events.find(item => String(item["@id"]).includes("player-list") && Array.isArray(item.subEvent));
    const count = tab => {
        const section = listed?.subEvent.find(item => String(item?.name || "").toLowerCase().includes(tab.toLowerCase()));
        return Array.isArray(section?.performer) ? section.performer.length : null;
    };
    const verified = {}, complete = {};
    const singlesCount = count("Singles"), qualCount = count("Qualifying");
    const combined = lists.Qualifying.size && qualCount === null && singlesCount === lists.Singles.size + lists.Qualifying.size;
    for (const [size, expected, key] of [[lists.Singles.size, singlesCount, "main"], [lists.Qualifying.size, qualCount, "qualifying"]]) {
        if (size && expected === size) verified[key] = true;
        if (size && (expected === size || expected === null || combined)) complete[key] = true;
    }
    return { main: [...lists.Singles.values()], qualifying: [...lists.Qualifying.values()], start,
        name: event?.name || tournament.title || tournament.tournamentGroup.name, verified, complete };
}

function calendarTournament(tournament, job) {
    if (!LEVELS.has(tournament?.level)) return null;
    const group = tournament.tournamentGroup;
    if (!group || !/^\d+$/.test(String(group.id)) || typeof group.name !== "string" ||
        !/^\d{4}$/.test(String(tournament.year))) throw new Error("WTA returned an invalid tournament identity.");
    if (String(group.metadata?.cancelledSeasons || "").includes(String(tournament.year))) return null;
    const start = String(tournament.startDate).slice(0, 10);
    if (!validDate(start)) throw new Error("WTA returned an invalid tournament date.");
    if (job.opening_year) {
        const id = String(group.id), year = Number(tournament.year);
        if (id === "808" && year === job.opening_year - 1) {
            const end = String(tournament.endDate).slice(0, 10);
            if (!validDate(end) || end < start) throw new Error("WTA returned an invalid Finals end date.");
            job.opening_ranking = monday(addDays(end, 7));
        }
        if (id === "901" && year === job.opening_year) job.australian_open_start = start;
    }
    const week = [0, 6].includes(new Date(start).getUTCDay()) ? addDays(monday(start), 7) : monday(start);
    if (week < job.window_start || week >= job.window_end) return null;
    return { tournamentGroup: { id: group.id, name: group.name }, year: tournament.year,
        level: tournament.level, startDate: start, title: tournament.title || group.name, city: tournament.city || "",
        country: tournament.country || tournament.countryCode || "", countryCode: tournament.countryCode || "",
        surface: tournament.surface || "", week };
}

function compactRanking(row) {
    const id = String(row?.player?.id || "");
    if (!/^\d+$/.test(id) || (row.player.fullName != null && typeof row.player.fullName !== "string") ||
        (row.player.countryCode != null && typeof row.player.countryCode !== "string")) {
        throw new Error("WTA returned an invalid ranked player.");
    }
    return { id, name: String(row.player.fullName || ""), country: String(row.player.countryCode || "-"),
        rank: Number(row.ranking) > 0 ? Number(row.ranking) : null };
}

function applyRankings(job, date, rows) {
    if (!Array.isArray(rows) || !rows.length) throw new Error("The WTA entry rankings are unavailable.");
    const ranked = new Map(rows.map(row => [row.id, row]));
    if (ranked.size !== rows.length || rows.some(row => !/^\d+$/.test(row.id) || typeof row.name !== "string" ||
        typeof row.country !== "string" || (row.rank !== null && !(Number.isFinite(row.rank) && row.rank > 0)))) {
        throw new Error("WTA returned invalid cached rankings.");
    }
    for (const model of job.models) {
        if (model.retained || model.sources) continue;
        for (const side of ["main", "qualifying"]) {
            if (model.dates[side] !== date) continue;
            model[side] = model[side].map(({ special_ranking, current_rank, entry_rank, entry_rank_inferred, ...player }) => {
                const row = ranked.get(player.id);
                const name = row?.name || player.name;
                return { ...player, id: player.id, name, country: name.toUpperCase() === "CATHERINE HARRISON"
                    ? "USA" : row?.country && row.country !== "-" ? row.country : player.country || "-", rank: row?.rank ?? null };
            }).sort((a, b) => (a.rank ?? Infinity) - (b.rank ?? Infinity));
        }
    }
}

function compareEntryRanks(a, b) {
    const rank = player => player.entry_rank ?? player.current_rank ?? player.rank;
    const first = rank(a), second = rank(b);
    // At the same number, the ordinary WTA ranking takes precedence.
    return (Number.isInteger(first) ? first : Infinity) - (Number.isInteger(second) ? second : Infinity) ||
        Number(a.rank === "SR") - Number(b.rank === "SR");
}

function applySpecialRankings(job, evidence) {
    const fresh = freshSpecialRankings(evidence, job.today);
    // The Australian Open PDFs can confirm an SR even when the player's absence
    // began before the rolling match archive. They do not confirm its use elsewhere.
    const open = job.models.find(model => model.wta_id === "901" && model.sources && model.entry_rank_date);
    const openingSR = new Map(open ? [...open.main, ...open.qualifying]
        .filter(player => player.special_ranking === "official").map(player => [player.id, player.entry_rank]) : []);
    const currentRank = player => player.current_rank ?? player.rank;
    for (const model of job.models) {
        if (model.retained || model.sources) continue;
        for (const side of ["main", "qualifying"]) {
            const list = model[side];
            const sameDeadline = open && model.year === open.year && model.week < open.week &&
                model.dates?.[side] === open.entry_rank_date;
            const canInfer = model.complete?.[side] && (side !== "main" || !model.main_retained);
            const publishedHobartMain = model.wta_id === "1050" && model.year === 2027 && side === "main";
            model[side] = list.map((player, index) => {
                const rank = currentRank(player);
                const official = player.entry_type === "SR";
                const confirmed = sameDeadline && openingSR.get(player.id);
                // Hobart published Wang's entry rank as 71, the SR confirmed by Melbourne's entry list.
                // https://www.tennis.com.au/hobart-international/news/2026/12/full-field-revealed-for-hobart-international-2027
                if (publishedHobartMain && player.id === "317510" && rank === null && !player.entry_type) {
                    return { ...player, current_rank: rank, rank: "SR", special_ranking: "inferred", entry_rank: 71 };
                }
                const above = index ? currentRank(list[index - 1]) : null;
                if (!official) {
                    if (!canInfer || player.entry_type || !Number.isInteger(above)) return player;
                    // A verified, unranked player below ranked entries also has a gap.
                    if (rank !== null && (!Number.isInteger(rank) || rank - above <= 10)) return player;
                }
                const ranks = specialRanks(fresh?.players, [player.id], model.week);
                // A published SR marker can still lack a number. Keep the provenance of the estimate separate.
                const entryRank = confirmed || (ranks.length === 1 ? ranks[0] : null);
                if (!official && (!entryRank || Number.isInteger(rank) && rank <= entryRank)) return player;
                return { ...player, current_rank: rank ?? null, rank: "SR", special_ranking: official ? "official" : "inferred",
                    ...(entryRank ? { entry_rank: entryRank } : {}),
                    ...(official && !confirmed && entryRank ? { entry_rank_inferred: true } : {}) };
            }).sort(compareEntryRanks);
        }
    }
}

async function applyProjectedSeeds(job, io) {
    if (!job.models.some(model => model.main.length || model.qualifying.length)) return;
    // Projected seeds for the entry-list window share one accepted ranking.
    const week = monday(job.today);
    const rows = await io.loadRankings(week) || await io.loadRankings(addDays(week, -7));
    if (!rows) return;
    const ranks = new Map(rows.map(row => [row.id, row.rank]));
    for (const { main, qualifying, level, retained } of job.models) {
        if (retained) continue;
        const grandSlam = level === "Grand Slam";
        const limit = grandSlam || main.length > 70 ? 32 : main.length >= 40 ? 16 : main.length >= 18 ? 8 : 4;
        for (const player of [...main, ...qualifying]) {
            player.seed_rank = ranks.get(player.id) ?? "";
            player.seed = "";
        }
        projectSeeds(main, limit);
        if (grandSlam) projectSeeds(qualifying, 32);
    }
}

// Each call makes at most four WTA requests; the JSON job resumes in the next Worker invocation.
export async function advanceEntryJob(job, io, previousModels = []) {
    let requests = 0;
    while (requests < 4) {
        if (job.stage === "calendar") {
            const page = job.calendar_page;
            const data = await io.fetchJSON("/api/tennis/tournaments/", {
                from: job.calendar_from, to: job.calendar_to, excludeLevels: "ITF", pageSize: 100, page,
            });
            requests++;
            const total = data?.pageInfo?.numEntries;
            if (!Array.isArray(data?.content) || !Number.isInteger(total) || total < 0 || total > 10000 ||
                Number(data.pageInfo.page) !== page || (job.calendar_total !== null && job.calendar_total !== total)) {
                throw new Error("The WTA calendar response is incomplete.");
            }
            job.calendar_total = total;
            job.calendar_count += data.content.length;
            if (job.calendar_count > total || (!data.content.length && job.calendar_count !== total)) {
                throw new Error("The WTA calendar response is incomplete.");
            }
            for (const item of data.content) {
                const tournament = calendarTournament(item, job);
                if (tournament) job.tournaments.push(tournament);
            }
            job.calendar_page++;
            if (job.calendar_count === total) {
                job.tournaments = [...new Map(job.tournaments.map(item => [item.tournamentGroup.id + ":" + item.year, item])).values()];
                job.stage = "entries";
            }
        } else if (job.stage === "entries") {
            if (job.entry_index === job.tournaments.length) {
                if (job.failed && !job.models.some(model => !model.retained)) {
                    throw new Error("All requested WTA entry lists were unavailable.");
                }
                job.ranking_dates = [...new Set(job.models.filter(model => !model.retained && !model.sources)
                    .flatMap(model => ["main", "qualifying"]
                    .filter(side => model[side].length).map(side => model.dates[side])))].sort();
                job.stage = "rankings";
                continue;
            }
            const tournament = job.tournaments[job.entry_index], group = tournament.tournamentGroup;
            // United Cup publishes team rosters rather than a WTA singles player list.
            if (String(group.id) === "2084") {
                job.entry_index++;
                continue;
            }
            const path = `/tournaments/${group.id}/${slug(group.name)}/${tournament.year}/player-list`;
            const edition = /#\s*(\S+)/.exec(group.name)?.[1];
            const label = tournament.level + " " + titleCase(tournament.city || group.name) + (edition ? " " + edition : "");
            const id = legacyId(label);
            const old = previousModels.find(model => model.week === tournament.week &&
                (model.wta_id ? model.wta_id === String(group.id) && model.year === Number(tournament.year) : model.id === id));
            job.entry_index++;
            job.progress = `Loading WTA entry lists (${job.entry_index}/${job.tournaments.length})…`;
            const australianOpen = String(group.id) === "901";
            let parsed;
            try {
                if (australianOpen && io.fetchEntryPdf && requests > 2) {
                    job.entry_index--;
                    return { job, done: false };
                }
                if (australianOpen && io.fetchEntryPdf) requests += 2;
                parsed = australianOpen ? await australianOpenEntries(tournament, path, io, old)
                    : await parseWorkerEntryList(await io.fetchHTML("/site" + path), tournament);
            } catch {
                // A failed page cannot establish withdrawals or replace the last good edition.
                if (old && (!australianOpen || old.sources)) job.models.push({ ...old, retained: true, verified: {}, complete: {} });
                if (tournament.week !== job.today) job.failed = true;
                return { job, done: false };
            }
            if (!parsed) continue;
            const openingRank = job.opening_year === Number(tournament.year) &&
                tournament.startDate >= `${job.opening_year}-01-01` &&
                tournament.startDate <= job.australian_open_start ? job.opening_ranking : undefined;
            const previousMain = !parsed.sources && !parsed.main.length && parsed.qualifying.length && old?.main;
            job.models.push({ id, label, week: tournament.week, name: parsed.name,
                wta_id: String(group.id), year: Number(tournament.year), level: tournament.level, country: tournament.country || "",
                ...(tournament.surface ? { surface: tournament.surface } : {}),
                ...(tournament.countryCode ? { countryCode: tournament.countryCode } : {}),
                player_list_path: path, verified: parsed.verified, complete: parsed.complete,
                ...(parsed.sources ? { sources: parsed.sources } : {}),
                ...(parsed.alternates ? { alternates: parsed.alternates } : {}),
                ...(parsed.mainWithdrawals ? { mainWithdrawals: parsed.mainWithdrawals } : {}),
                ...(parsed.withdrawals ? { withdrawals: parsed.withdrawals } : {}),
                ...(parsed.mainAsOf ? { mainAsOf: parsed.mainAsOf } : {}),
                ...(parsed.qualifyingAsOf ? { qualifyingAsOf: parsed.qualifyingAsOf } : {}),
                dates: rankingDates(parsed.start, job.today, openingRank), main: parsed.main, qualifying: parsed.qualifying,
                ...(openingRank ? { entry_rank_date: openingRank } : {}),
                ...(previousMain?.length ? { main: previousMain, main_retained: true } : {}) });
            if (australianOpen) continue;
            // WTA HTML pages can approach a megabyte; parse one per invocation to bound CPU work.
            return { job, done: false };
        } else if (job.stage === "rankings") {
            if (job.ranking_index === job.ranking_dates.length) {
                const evidence = job.models.some(model => model.main.length || model.qualifying.length)
                    ? await io.loadSpecialRankings?.() : null;
                applySpecialRankings(job, evidence);
                await applyProjectedSeeds(job, io);
                job.models.sort((a, b) => a.week.localeCompare(b.week) || a.label.localeCompare(b.label));
                job.stage = "complete";
                job.progress = "Entry lists are ready to save.";
                return { job, done: true, models: job.models };
            }
            const date = job.ranking_dates[job.ranking_index];
            if (date >= monday(job.today)) {
                const cached = await io.loadRankings(date);
                if (cached) applyRankings(job, date, cached);
                job.ranking_index++;
                job.ranking_page = 0;
                job.ranking_rows = [];
                job.ranking_total = null;
                continue;
            }
            if (!job.ranking_page) {
                const cached = await io.loadRankings(date);
                if (cached) {
                    applyRankings(job, date, cached);
                    job.ranking_index++;
                    continue;
                }
            }
            const page = job.ranking_page;
            if (page >= 100) throw new Error("The WTA rankings response is incomplete.");
            const data = await io.fetchJSON("/api/tennis/players/ranked", {
                metric: "SINGLES", type: "rankSingles", sort: "asc", at: date, pageSize: 100, page,
            });
            requests++;
            const rows = Array.isArray(data) ? data : data?.content;
            if (!Array.isArray(rows) || (!page && !rows.length) || rows.length > 100) {
                throw new Error("The WTA entry rankings are unavailable.");
            }
            if (data?.pageInfo) {
                const total = data.pageInfo.numEntries;
                if (Number(data.pageInfo.page) !== page || !Number.isInteger(total) || total < 0 ||
                    (job.ranking_total !== null && job.ranking_total !== total)) throw new Error("The WTA rankings response is incomplete.");
                job.ranking_total = total;
            }
            const found = new Set(job.ranking_rows.map(row => row.id));
            for (const row of rows) {
                if (row?.rankedAt && String(row.rankedAt).slice(0, 10) !== date) {
                    throw new Error("WTA returned a different ranking week.");
                }
                const player = compactRanking(row);
                if (found.has(player.id)) throw new Error("WTA returned incomplete or repeated ranking pages.");
                found.add(player.id);
                job.ranking_rows.push(player);
            }
            const count = job.ranking_rows.length;
            if (job.ranking_total !== null && (count > job.ranking_total ||
                (rows.length < 100 && count !== job.ranking_total))) throw new Error("The WTA rankings response is incomplete.");
            job.ranking_page++;
            job.progress = `Loading entry rankings (${job.ranking_index + 1}/${job.ranking_dates.length}, page ${job.ranking_page})…`;
            if (rows.length < 100 || count === job.ranking_total) {
                await io.saveRankings(date, job.ranking_rows);
                applyRankings(job, date, job.ranking_rows);
                job.ranking_index++;
                job.ranking_page = 0;
                job.ranking_rows = [];
                job.ranking_total = null;
            }
        } else if (job.stage === "complete") return { job, done: true, models: job.models };
        else throw new Error("Invalid entry-list refresh stage.");
    }
    return { job, done: false };
}
