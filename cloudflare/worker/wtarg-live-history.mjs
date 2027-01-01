import { payloadBytes, storageCharge } from "./wtarg-storage.mjs";
import { itfDrawRoster } from "./itf-draw-roster.mjs";
import { monday } from "./entry-utils.mjs";
import { readPublishedRankingWeek, wtaIdsForItfPlayers } from "./wta-ranking-weeks.mjs";

export const LIVE_HISTORY = "wtarg:live_history";
const PAGE_SIZE = 16;
const MAX_EVENT_BYTES = 64000;
const datePattern = /^\d{4}-\d{2}-\d{2}$/;
const scopePattern = /^\d{4}-\d{2}-\d{2}:(?:wta|itf):[1-9]\d{0,14}(?::[MQ][012])?$/;
const validTimestamp = value => /^\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}\.\d{3}Z$/.test(value) &&
    Number.isFinite(Date.parse(value)) && new Date(value).toISOString() === value;
const nyDate = new Intl.DateTimeFormat("en-CA", { timeZone: "America/New_York",
    year: "numeric", month: "2-digit", day: "2-digit" });
const mainRounds = Object.freeze({ 1: "1st Round", 2: "2nd Round", 3: "3rd Round",
    4: "4th Round", 5: "5th Round", Q: "Quarter-finals", S: "Semi-finals", F: "Final" });
const text = (value, limit = 120) => typeof value === "string" || typeof value === "number"
    ? String(value).trim().slice(0, limit) : "";
const country = value => text(value, 3).toUpperCase();
const day = value => text(value, 10);
const validDate = value => datePattern.test(value) && Number.isFinite(Date.parse(value)) &&
    new Date(value).toISOString().slice(0, 10) === value;

function historyRow(event, match, winner, loser) {
    if (!/^[\w-]{1,32}$/.test(match.id) || !validDate(match.date) || !winner.id ||
        !winner.name || !loser.name || !match.round || !match.score) return null;
    const entry = value => value === "DA" ? "" : value === "L" ? "LL" : value;
    return {
        ...event, DATE: match.date, ROUND: match.round, SCORE: match.score, _matchId: match.id,
        _winnerId: winner.id, _winnerName: winner.name, _winnerCountry: winner.nation,
        _winnerEntry: entry(winner.entry), _winnerSeed: winner.seed,
        _loserId: loser.id, _loserName: loser.name, _loserCountry: loser.nation,
        _loserEntry: entry(loser.entry), _loserSeed: loser.seed, _resultStatusDesc: match.status,
    };
}

function roundOrder(value) {
    const code = /^Q?R?(\d+)$/.exec(value);
    if (code) return Number(code[1]);
    return ["1st Round", "2nd Round", "3rd Round", "4th Round"].indexOf(value) + 1 || 99;
}

// United Cup has no conventional WTA singles bracket. The country pairing and
// stage identify a tie even when the lineup, winner or score is corrected.
export function unitedCupHistoryEvents(event, draw) {
    const scope = `${event.start_date}:wta:2084`;
    const metadata = { MATCH_TYPE: "WTA", TOURNAMENT_ID: "2084", TOURNAMENT: "United Cup", DRAW: "M",
        CATEGORY: "WTA 500", TOURNAMENT_COUNTRY: event.country, SURFACE: event.surface,
        _eventStartDate: event.start_date, _eventEndDate: event.end_date };
    const players = new Map(draw.players.map(p => [p.pos, {
        id: p.wta_id, name: p.name, nation: p.country, seed: "", entry: "",
    }]));
    const stages = { Quarterfinals: "Q", Semifinals: "S", Final: "F" };
    const rows = [];
    for (const [label, first, second, result, live, date] of draw.extra) {
        if (!result || live || date < event.start_date || date > event.end_date) continue;
        const winner = players.get(first), loser = players.get(second);
        const stage = /^Group [A-F]$/.test(label) ? "RR" : stages[label];
        if (!stage || !winner?.id || !loser?.id || winner.nation === loser.nation) continue;
        const id = ["UC", stage, ...[winner.nation, loser.nation].sort()].join("-");
        const score = result.replace(/ (RET|DEF)$/, suffix => suffix.toLowerCase() + ".");
        const status = score === "W/O" ? "Walkover" : score.endsWith("ret.") ? "Retired" :
            score.endsWith("def.") ? "Default" : "";
        const row = historyRow(metadata, { id, date, round: mainRounds[stage] || "Round Robin", score, status }, winner, loser);
        if (row) rows.push(row);
    }
    return rows.length ? [{ scope, rows }] : [];
}

export function wtaHistoryEvents(events) {
    return events.flatMap(({ tournament, matches }) => {
        if (tournament.level === "Grand Slam") return [];
        const id = text(tournament.tournamentGroup?.id, 15);
        if (id === "2084") return [];
        const scope = `${tournament.startDate}:wta:${id}`;
        if (!scopePattern.test(scope)) return [];
        const qualifying = [...new Set(matches.filter(match => match.DrawLevelType === "Q")
            .map(match => text(match.RoundID, 24)).filter(Boolean))].sort((a, b) => roundOrder(a) - roundOrder(b));
        const qualifyingSize = tournament.level === "WTA 125" ? new Set(matches.filter(match => match.DrawLevelType === "Q")
            .flatMap(match => [text(match.PlayerIDA, 15), text(match.PlayerIDB, 15)]).filter(id => /^[1-9]\d*$/.test(id))).size : 0;
        const mainDrawSize = Number(tournament.singlesDrawSize);
        const title = text(tournament.title || tournament.tournamentGroup.name);
        const suffix = ", " + text(tournament.country);
        const surface = text(tournament.surface, 32);
        const host = tournament.countryCode || /,\s*([A-Z]{3})$/.exec(title)?.[1] || tournament.country;
        const event = { MATCH_TYPE: "WTA", TOURNAMENT_ID: id, TOURNAMENT: title.endsWith(suffix) ? title.slice(0, -suffix.length) : title,
            TOURNAMENT_COUNTRY: /^[A-Z]{3}$/.test(host) ? host : "",
            CATEGORY: text(tournament.level, 32), SURFACE: tournament.inOutdoor === "I" && surface ? "Ind. " + surface : surface,
            ...(Number.isInteger(mainDrawSize) && mainDrawSize >= 8 && mainDrawSize <= 128 ? { _mainDrawSize: mainDrawSize } : {}),
            ...(qualifyingSize > 8 && qualifyingSize <= 64 ? { _qualifyingDrawSize: qualifyingSize } : {}) };
        const rows = [];
        for (const match of matches) {
            const code = text(match.Winner);
            if (match.DrawMatchType !== "S" || match.MatchState !== "F" || !/^[2-7]$/.test(code) ||
                !["M", "Q"].includes(match.DrawLevelType) ||
                country(match.PlayerCountryA) !== "ARG" && country(match.PlayerCountryB) !== "ARG") continue;
            const side = ["2", "4", "6"].includes(code) ? "A" : "B";
            const player = key => ({ id: text(match["PlayerID" + key], 15), nation: country(match["PlayerCountry" + key]),
                name: [text(match["PlayerNameFirst" + key]), text(match["PlayerNameLast" + key])].filter(Boolean).join(" "),
                entry: text(match["EntryType" + key], 6).toUpperCase(), seed: text(match["Seed" + key], 3) });
            const score = ["6", "7"].includes(code) ? "W/O" : text(match.ScoreString, 120)
                .replace(/,/g, " ").replace(/ret'd/gi, "ret.").replace(/(?<!\S)(\d)(\d)(?=\s|$)/g, "$1-$2")
                .replace(/\s+/g, " ").trim();
            const draw = match.DrawLevelType, round = text(match.RoundID, 24);
            const row = historyRow({ ...event, DRAW: draw, TOURNAMENT_ID: text(match.EventID, 15) || id }, {
                id: text(match.MatchID, 32), date: day(match.MatchTimeStamp), score,
                round: draw === "Q" && qualifying.includes(round) ? `QR${qualifying.indexOf(round) + 1}` :
                    Object.hasOwn(mainRounds, round) ? mainRounds[round] : round,
                status: score === "W/O" ? "Walkover" : score.endsWith("ret.") ? "Retired" : score.endsWith("def.") ? "Default" : "",
            }, player(side), player(side === "A" ? "B" : "A"));
            if (row) rows.push(row);
        }
        return rows.length ? [{ scope, rows }] : [];
    });
}

export function itfHistoryEvents(job, data, now) {
    const tournament = job.event;
    const scope = `${tournament?.start_date}:itf:${job.id}:${job.code}${job.week}`;
    if (!scopePattern.test(scope) || !tournament?.name) return [];
    const surface = text(tournament.surface, 32);
    const event = { MATCH_TYPE: "ITF", TOURNAMENT_ID: job.id, TOURNAMENT: text(tournament.name), DRAW: job.code,
        TOURNAMENT_COUNTRY: /^w-itf-([a-z]{3})-/.exec(tournament.key)?.[1].toUpperCase() || "",
        CATEGORY: text(tournament.category, 32), SURFACE: tournament.indoor && surface ? "Ind. " + surface : surface,
        ...(validDate(tournament.end_date) ? { _eventEndDate: tournament.end_date } : {}) };
    const groups = data.koGroups;
    const qualifying = job.code === "Q" ? [...new Map(groups.flatMap(group => group.rounds)
        .filter(round => round.roundDesc).sort((a, b) => (a.roundNumber ?? 9999) - (b.roundNumber ?? 9999))
        .map(round => [round.roundDesc, round])).keys()] : [];
    const rows = [];
    // The drawsheet has no played-on date. Keep the existing New York first-observation convention.
    const date = nyDate.format(new Date(now));
    for (const group of groups) for (const round of group.rounds) for (const match of round.matches) {
        const code = match.resultStatusCode;
        if (match.teams.length !== 2 || match.MatchTypeCode && match.MatchTypeCode !== "S" ||
            match.playStatusCode !== "PC" && !["BYE", "WO", "RET", "DEF"].includes(code)) continue;
        if (!match.teams.some(team => country(team.players?.[0]?.nationality) === "ARG")) continue;
        const winning = match.teams.filter(team => String(team.isWinner).toLowerCase() === "true");
        if (winning.length !== 1) continue;
        const [winner] = winning, loser = match.teams[1 - match.teams.indexOf(winner)];
        const player = team => ({ id: text(team.players?.[0]?.playerId, 15), nation: country(team.players?.[0]?.nationality),
            name: [text(team.players?.[0]?.givenName), text(team.players?.[0]?.familyName)].filter(Boolean).join(" "),
            entry: text(team.entryStatus, 6).toUpperCase(), seed: text(team.seeding, 3) });
        const sets = (Array.isArray(winner.scores) ? winner.scores : []).slice(0, 5).flatMap((set, index) => {
            const other = loser.scores?.[index];
            if (![set?.score, other?.score].every(score => Number.isInteger(score) && score >= 0 && score <= 99)) return [];
            const tb = other.losingScore || set.losingScore;
            return [`${set.score}-${other.score}${Number.isInteger(tb) && tb > 0 && tb <= 99 ? `(${tb})` : ""}`];
        });
        const status = code === "BYE" ? "Bye" : code === "WO" ? "Walkover" : code === "RET" ? "Retired" :
            code === "DEF" ? "Defaulted" : text(match.resultStatusDesc, 32);
        const score = code === "BYE" ? "-" : code === "WO" ? "W/O" :
            sets.length ? sets.join(" ") + (status === "Retired" ? " ret." : status === "Defaulted" ? " def." : "") : "";
        const opponent = player(loser);
        if (code === "BYE" || code === "WO" && !opponent.name) {
            opponent.name = code === "BYE" ? "Bye" : "Unknown";
            opponent.nation = code === "BYE" ? "-" : "";
        }
        const qRound = qualifying.indexOf(round.roundDesc);
        const row = historyRow(event, { id: text(match.matchId, 32), date, score, status,
            round: qRound >= 0 ? `QR${qRound + 1}` : text(round.roundDesc, 32) }, player(winner), opponent);
        if (row) rows.push(row);
    }
    if (!rows.length) return [];
    const rosters = groups.map(group => itfDrawRoster(group.rounds));
    if (rosters.every(roster => roster && roster.players.length + roster.byes.length === roster.draw_size)) {
        const size = new Set(rosters.flatMap(roster => roster.players.map(player => player.itf_id))).size;
        if (size >= 8 && size <= 128) {
            const field = job.code === "Q" ? "_qualifyingDrawSize" : "_mainDrawSize";
            for (const row of rows) row[field] = size;
        }
    }
    return [{ scope, rows }];
}

async function rankNewMatches(db, candidates) {
    const byWeek = new Map();
    for (const row of candidates) {
        const week = monday(row.DATE);
        if (!byWeek.has(week)) byWeek.set(week, []);
        byWeek.get(week).push(row);
    }
    // Older accepted rows are never candidates. Bound the work if a feed delivers many dates at once.
    for (const week of [...byWeek.keys()].sort().slice(-2)) {
        const snapshot = await readPublishedRankingWeek(db, week).catch(() => null);
        if (!snapshot) continue;
        const matches = byWeek.get(week);
        const itfIds = matches.filter(row => row.MATCH_TYPE === "ITF").flatMap(row => [row._winnerId, row._loserId]);
        const identities = await wtaIdsForItfPlayers(db, itfIds).catch(() => null);
        const ranks = new Map(snapshot.rows.map(row => [row.id, row.rank]));
        for (const row of matches) {
            if (row.MATCH_TYPE === "ITF" && !identities) continue;
            const id = player => row.MATCH_TYPE === "ITF" ? identities.get(player) : player;
            row._winnerRank = ranks.get(id(row._winnerId)) ?? "";
            row._loserRank = ranks.get(id(row._loserId)) ?? "";
            row._rankingWeek = week;
        }
    }
}

export async function changedHistory(db, events) {
    if (!events.length) return [];
    const byScope = new Map();
    for (const { scope, rows } of events) {
        if (!byScope.has(scope)) byScope.set(scope, new Map());
        for (const row of rows) byScope.get(scope).set(row._matchId, row);
    }
    const { results } = await db.prepare("SELECT scope,payload_json FROM wta_snapshots WHERE kind=? " +
        "AND scope IN (SELECT value FROM json_each(?))").bind(LIVE_HISTORY, JSON.stringify([...byScope.keys()])).all();
    const saved = new Map(results.map(row => [row.scope, row.payload_json]));
    const mergedEvents = [], candidates = [];
    for (const [scope, rows] of byScope) {
        const old = saved.get(scope);
        const merged = new Map((old ? JSON.parse(old) : []).map(row => [row._matchId, row]));
        const added = [];
        for (const row of rows.values()) {
            const previous = merged.get(row._matchId);
            const next = { ...previous, ...row };
            if (!previous) added.push(next);
            if (previous && row.MATCH_TYPE === "ITF") next.DATE = previous.DATE;
            if (!previous || previous._winnerId !== next._winnerId || previous._loserId !== next._loserId ||
                previous._rankingWeek === "" ||
                previous._rankingWeek && previous._rankingWeek !== monday(next.DATE)) {
                next._rankingWeek = "";
                next._winnerRank = "";
                next._loserRank = "";
                candidates.push(next);
            }
            merged.set(row._matchId, next);
        }
        mergedEvents.push({ scope, old, rows: [...merged.values()], added });
    }
    await rankNewMatches(db, candidates);
    const changed = [];
    for (const { scope, old, rows, added } of mergedEvents) {
        const payload = rows.sort((a, b) => a._matchId.localeCompare(b._matchId));
        const serialized = JSON.stringify(payload);
        const bytes = payloadBytes(serialized);
        if (serialized !== old && bytes <= MAX_EVENT_BYTES) changed.push({ kind: LIVE_HISTORY, scope, payload, added,
            serialized, charge: storageCharge(bytes) });
    }
    return changed;
}

export async function liveHistoryResponse(request, db, headers, ctx, now = Date.now()) {
    const url = new URL(request.url);
    const updatedSince = url.searchParams.get("updatedSince");
    if (updatedSince !== null) return historyUpdates(db, url, updatedSince, headers, ctx, now);
    const since = url.searchParams.get("since") || "1900-01-01";
    const after = url.searchParams.get("after") || "";
    if (!validDate(since) || after && (!scopePattern.test(after) || after.slice(0, 10) < since)) {
        return Response.json({ error: "Invalid match history range." }, { status: 400, headers });
    }
    url.search = new URLSearchParams({ since, after });
    const key = new Request(url);
    const cache = globalThis.caches?.default;
    const cached = await cache?.match(key).catch(() => undefined);
    if (cached) return new Response(cached.body, { headers: { ...headers, "Content-Type": "application/json" } });
    const { results } = await db.prepare("SELECT scope,payload_json FROM wta_snapshots WHERE kind=? AND scope>? " +
        "ORDER BY scope LIMIT ?").bind(LIVE_HISTORY, after || since, PAGE_SIZE + 1).all();
    const page = results.slice(0, PAGE_SIZE);
    const body = '{"rows":[' + page.map(row => row.payload_json.slice(1, -1)).join(",") +
        '],"next":' + JSON.stringify(results.length > PAGE_SIZE ? page.at(-1).scope : null) + '}';
    if (cache && ctx) ctx.waitUntil(cache.put(key, new Response(body, {
        headers: { "Content-Type": "application/json", "Cache-Control": "public, max-age=60" },
    })).catch(() => {}));
    return new Response(body, { headers: { ...headers, "Content-Type": "application/json" } });
}

async function historyUpdates(db, url, since, headers, ctx, now) {
    // Use a fixed end for every page so results arriving during a sync enter the next sync.
    const latest = new Date(Math.floor(now / 60000) * 60000).toISOString();
    const firstSync = since === "1900-01-01T00:00:00.000Z";
    const midnight = latest.slice(0, 10) + "T00:00:00.000Z";
    const through = url.searchParams.get("through") || (firstSync ? midnight : latest);
    const after = url.searchParams.get("after") || "";
    const [stamp, scope, extra] = after.split("~");
    if (!validTimestamp(since) || !validTimestamp(through) || since > through || through > latest ||
        after && (!validTimestamp(stamp) || stamp < since || stamp >= through || !scopePattern.test(scope) || extra !== undefined)) {
        return Response.json({ error: "Invalid match history update range." }, { status: 400, headers });
    }
    url.search = new URLSearchParams({ updatedSince: since, through, after });
    const key = new Request(url);
    const cache = globalThis.caches?.default;
    const cached = await cache?.match(key).catch(() => undefined);
    if (cached) return new Response(cached.body, { headers: { ...headers, "Content-Type": "application/json" } });

    const { results } = await db.prepare(`SELECT scope, fetched_at, payload_json
        FROM wta_snapshots INDEXED BY wta_snapshots_history_updates
        WHERE kind='wtarg:live_history' AND fetched_at>=? AND fetched_at<? AND (fetched_at,scope)>(?,?)
        ORDER BY fetched_at,scope LIMIT ?`).bind(since, through, stamp || since, scope || "", PAGE_SIZE + 1).all();
    const page = results.slice(0, PAGE_SIZE);
    const last = page.at(-1);
    const next = results.length > PAGE_SIZE ? `${last.fetched_at}~${last.scope}` : null;
    const events = page.map(row => `{"scope":${JSON.stringify(row.scope)},"rows":${row.payload_json}}`);
    const body = `{"events":[${events.join(",")}],"through":${JSON.stringify(through)},"next":${JSON.stringify(next)}}`;
    if (cache && ctx) ctx.waitUntil(cache.put(key, new Response(body, {
        headers: { "Content-Type": "application/json", "Cache-Control": `public, max-age=${firstSync && through <= midnight ? 3600 : 60}` },
    })).catch(() => {}));
    return new Response(body, { headers: { ...headers, "Content-Type": "application/json" } });
}
