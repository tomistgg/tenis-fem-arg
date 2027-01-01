import { ITF_DRAW_INDEX, ITF_RANKING_LOOKBACK_DAYS, itfDrawSourceEnabled, readItfDrawSource } from "./itf-draw-source.mjs";
import { itfDrawRoster } from "./itf-draw-roster.mjs";
import { ITF_ORDER_OF_PLAY } from "./order-of-play-store.mjs";
import { readWtaBrackets, wtaDrawSourceEnabled, WTA_DRAW_LOOKAHEAD_DAYS } from "./wta-draw-source.mjs";
import { parseMatch } from "./shared-models.mjs";

const DAY = 86400000;
const madrid = new Intl.DateTimeFormat("en-CA", { timeZone: "Europe/Madrid",
    year: "numeric", month: "2-digit", day: "2-digit" });
const day = time => new Date(time).toISOString().slice(0, 10);
const playerId = /^[1-9]\d{0,14}$/;
const itfKey = /^w-itf-[a-z]{3}-\d{4}-\d{1,6}$/;

export function getLiveDrawRoute(path) {
    if (path === "/wtarg/v1/itf-draws") return { source: "itf", index: true };
    if (path === "/wtarg/v1/itf-schedule") return { source: "itf", index: true, schedule: true };
    if (path === "/wtarg/v1/wta-draws") return { source: "wta", index: true };
    if (path === "/wtarg/v1/wta-schedule") return { source: "wta", index: true, schedule: true };
    const itf = /^\/wtarg\/v1\/draw-results\/itf\/(w-itf-[a-z]{3}-\d{4}-\d{1,6})\/(MDS|QS)$/.exec(path);
    if (itf) return { source: "itf", key: itf[1], type: itf[2] };
    const wta = /^\/wtarg\/v1\/draw-results\/wta\/([1-9]\d{0,9})\/(\d{4})(?:\/(MDS|QS|MDD))?$/.exec(path);
    return wta ? { source: "wta", key: `${wta[1]}:${wta[2]}`, ...(wta[3] ? { type: wta[3] } : {}) } : null;
}

function formatSet(winner, loser, tiebreak) {
    if (![winner, loser].every(value => Number.isInteger(value) && value >= 0 && value <= 99)) return "";
    if (winner >= 10 || loser >= 10) return `${winner}-${loser}`;
    const tb = /^\d{1,2}$/.test(String(tiebreak)) && Math.abs(winner - loser) === 1 && Math.max(winner, loser) === 7;
    return `${winner}${loser}${tb ? `(${tiebreak})` : ""}`;
}

function projectItfDraw(draw) {
    const rounds = draw?.koGroups?.[0]?.rounds;
    const roster = itfDrawRoster(rounds);
    if (!roster) return null;
    const matches = [];
    for (const [roundIndex, round] of rounds.entries()) {
        for (const [slot, match] of round.matches.entries()) {
            const teams = match?.teams;
            const status = match?.resultStatusCode;
            if (teams?.length !== 2 || match.playStatusCode !== "PC" && !["WO", "RET", "DEF"].includes(status)) continue;
            const winners = teams.filter(team => team?.isWinner === true);
            if (winners.length !== 1) continue;
            const winnerTeam = winners[0], loserTeam = teams[1 - teams.indexOf(winnerTeam)];
            const winner = String(winnerTeam.players?.[0]?.playerId || ""), loser = String(loserTeam?.players?.[0]?.playerId || "");
            if (!playerId.test(winner) || !playerId.test(loser) || winner === loser) continue;
            const winnerScores = Array.isArray(winnerTeam.scores) ? winnerTeam.scores : [];
            const sets = winnerScores.slice(0, 5).map((score, index) => {
                const other = loserTeam.scores?.[index];
                return formatSet(score?.score, other?.score, other?.losingScore > 0 ? other.losingScore : "");
            }).filter(Boolean);
            const score = status === "WO" ? "W/O" : [...sets, ...(["RET", "DEF"].includes(status) ? [status] : [])].join(" ");
            if (score) matches.push({ round: roundIndex + 1, slot, winner, loser, score });
        }
    }
    return { matches, draw: { ...roster, matches: [], num_rounds: rounds.length,
        round_labels: rounds.map((round, index) => String(round?.roundDesc || `Round ${index + 1}`).slice(0, 40)) } };
}

async function readItfResults(db, env, route, start, end, now) {
    if (!itfDrawSourceEnabled(env)) return null;
    const { results } = await db.prepare(`SELECT scope FROM wta_snapshots WHERE kind=? AND expires_at>?
        AND json_extract(payload_json,'$.key')=? AND json_extract(payload_json,'$.type')=?
        AND json_extract(payload_json,'$.start_date')<=? AND json_extract(payload_json,'$.end_date')>=?
        ORDER BY scope DESC`).bind(ITF_DRAW_INDEX, now, route.key, route.type, end, start).all();
    for (const { scope } of results) {
        const saved = await readItfDrawSource(db, env, scope, now, { checkFallback: false });
        const published = projectItfDraw(saved.data);
        if (published) return { fetched_at: saved.fetched_at, ...published };
    }
    return null;
}

async function readItfIndex(db, env, start, end, now, schedule, forRankings) {
    if (!itfDrawSourceEnabled(env)) return null;
    const { results } = await db.prepare(`SELECT scope,payload_json FROM wta_snapshots WHERE kind=? AND expires_at>?
        AND json_extract(payload_json,'$.start_date')<=? AND json_extract(payload_json,'$.end_date')>=?
        ORDER BY scope`).bind(ITF_DRAW_INDEX, now, end, start).all();
    const tournaments = new Map();
    const rosters = [];
    for (const row of results) {
        const { key, name, country, start_date, end_date, type, players, complete, finished, surface, level,
            draw_size, event_id, week_number, entrant_count } = JSON.parse(row.payload_json);
        if (!itfKey.test(key)) continue;
        if (schedule) {
            if (Array.isArray(players)) rosters.push({ key, name, country, start_date, end_date, type, players, complete,
                surface, level, draw_size, event_id, week_number: week_number ?? Number(row.scope.split("_").at(-1)),
                entrant_count, finished });
            continue;
        }
        if (!tournaments.has(key)) tournaments.set(key, { key, name, country, start_date, end_date, types: [],
            ...(level && { level }), ...(surface && { surface }) });
        const { types } = tournaments.get(key);
        if (!types.includes(type)) types.push(type);
    }
    if (schedule) return { rosters };
    if (!forRankings) {
        const { results: schedules } = await db.prepare(`SELECT scope AS key,json_extract(payload_json,'$.name') AS name,
            json_extract(payload_json,'$.start') AS start_date,json_extract(payload_json,'$.end') AS end_date
            FROM wta_snapshots WHERE kind=? AND expires_at>?
            AND json_extract(payload_json,'$.start')<=? AND json_extract(payload_json,'$.end')>=?`)
            .bind(ITF_ORDER_OF_PLAY, now, end, start).all();
        for (const event of schedules) {
            if (!itfKey.test(event.key) || tournaments.has(event.key)) continue;
            tournaments.set(event.key, { ...event, country: event.key.slice(6, 9).toUpperCase(),
                types: [], has_order_of_play: true });
        }
    }
    return { tournaments: [...tournaments.values()].sort((a, b) => a.start_date.localeCompare(b.start_date) ||
        a.name.localeCompare(b.name) || a.key.localeCompare(b.key)) };
}

async function readWtaResults(db, route, start, end, now, useIds = false) {
    const row = await db.prepare("SELECT payload_json, fetched_at FROM wta_snapshots " +
        "WHERE kind = 'wta_singles_archive' AND scope = ?").bind(route.key).first();
    if (!row) return null;
    const { tournament, matches } = JSON.parse(row.payload_json);
    if (!tournament || !Array.isArray(matches) || matches.length > 512 || tournament.endDate < start ||
        tournament.startDate > end || !tournament.startDate || !tournament.endDate ||
        `${tournament.tournamentGroup?.id}:${tournament.year}` !== route.key) return null;
    const results = [];
    for (const match of matches) {
        const node = /^LS0*([1-9]\d{0,2})$/.exec(String(match?.MatchID || ""));
        if (!node || match.DrawLevelType !== "M" || ["R", "RR"].includes(match.RoundID)) continue;
        try {
            // The archive spans the edition, so preceding rounds can also fill a cached bracket.
            const result = parseMatch(match, tournament, now, Date.parse(tournament.startDate) - DAY);
            if (!result) continue;
            const sets = result.sets.map(set => formatSet(set.winner, set.loser, set.tiebreak)).filter(Boolean);
            if (!sets.length) continue;
            const score = [...sets, ...(result.status ? [result.status.replace(".", "")] : [])].join(" ");
            const identity = player => useIds ? player.id : `${player.last_name}, ${player.first_name}`;
            results.push({ node: Number(node[1]), winner: identity(result.winner), loser: identity(result.loser), score });
        } catch {
            // An incomplete match record cannot replace a published result.
        }
    }
    return { fetched_at: row.fetched_at, matches: results };
}

async function readArchivedWtaRoster(db, route, today) {
    const row = await db.prepare("SELECT payload_json,fetched_at FROM wta_snapshots " +
        "WHERE kind='wta_singles_archive' AND scope=?").bind(route.key).first();
    if (!row) return null;
    const { tournament, matches } = JSON.parse(row.payload_json);
    const start = String(tournament?.startDate || "").slice(0, 10), end = String(tournament?.endDate || "").slice(0, 10);
    if (![start, end].every(value => /^\d{4}-\d{2}-\d{2}$/.test(value)) || start > end || end >= today ||
        `${tournament.tournamentGroup?.id}:${tournament.year}` !== route.key ||
        !Array.isArray(matches) || matches.length > 512) return null;
    const main = route.type === "MDS";
    const singles = matches.filter(match => match?.DrawMatchType === "S" && match.DrawLevelType === (main ? "M" : "Q"));
    const opening = singles.filter(match => match.RoundID === "1");
    const drawSize = 2 * opening.length;
    // A results-only roster can prove all players only when every opening slot is present.
    if (![4, 8, 16, 32, 64, 128].includes(drawSize) || (main &&
        (Number(tournament.singlesDrawSize) !== drawSize || singles.length !== drawSize - 1 ||
            !singles.some(match => match.MatchID === "LS001" && match.RoundID === "F")))) return null;
    const pattern = main ? /^LS0*([1-9]\d{0,2})$/ : /^RS0*([1-9]\d{0,2})$/;
    const indexed = new Map(), ids = new Set(), players = [];
    for (const match of singles) {
        const node = Number(pattern.exec(match.MatchID)?.[1]);
        if (!node || node >= drawSize || indexed.has(node) || match.MatchState !== "F") return null;
        indexed.set(node, match);
    }
    for (let node = drawSize / 2; node < drawSize; node++) {
        const match = indexed.get(node);
        if (match?.RoundID !== "1") return null;
        for (const side of ["A", "B"]) {
            const id = String(match[`PlayerID${side}`] || "");
            const given = String(match[`PlayerNameFirst${side}`] || "").trim();
            const family = String(match[`PlayerNameLast${side}`] || "").trim();
            const country = String(match[`PlayerCountry${side}`] || "").trim();
            if (!playerId.test(id) || ids.has(id) || !given || !family || !/^[A-Z]{3}$/.test(country)) return null;
            ids.add(id);
            players.push({ pos: players.length + 1, name: `${family}, ${given}`, country, wta_id: id });
        }
    }
    if (singles.some(match => !ids.has(String(match.PlayerIDA)) || !ids.has(String(match.PlayerIDB)))) return null;
    return { fetched_at: row.fetched_at, start_date: start, draw: { draw_size: drawSize, players, byes: [], matches: [] } };
}

function addWtaSinglesScores(draw, results) {
    const roster = new Map(draw.players.map(player => [player.pos, player]));
    let players = Array.from({ length: draw.draw_size }, (_, index) => roster.get(index + 1));
    for (const pos of draw.byes) players[pos - 1] = null;
    const saved = new Map(draw.matches.map(match => [2 ** (draw.num_rounds - match.round) + match.match_num, match]));
    const archived = new Map();
    for (const result of results) {
        archived.set(result.node, archived.has(result.node) ? null : result);
    }
    const matches = [];
    for (let round = 1; round <= draw.num_rounds; round++) {
        const advancing = [];
        for (let slot = 0; slot < players.length / 2; slot++) {
            const a = players[slot * 2], b = players[slot * 2 + 1];
            const node = players.length / 2 + slot;
            const result = archived.get(node);
            let match = saved.get(node);
            const winner = result && a && b && (a.wta_id === result.winner && b.wta_id === result.loser ? a :
                b.wta_id === result.winner && a.wta_id === result.loser ? b : null);
            if (winner) {
                if (!match) {
                    match = { round, match_num: slot, winner_pos: winner.pos, winner_name: winner.name, score: result.score };
                } else if (match.winner_pos === winner.pos && ["RET", "DEF"].some(status => result.score === `${match.score} ${status}`)) {
                    match = { ...match, score: result.score };
                }
            }
            if (match) matches.push(match);
            advancing.push(match ? roster.get(match.winner_pos) : a === null ? b : b === null ? a : undefined);
        }
        players = advancing;
    }
    return { ...draw, matches, complete: draw.complete || matches.some(match => match.round === draw.num_rounds) };
}

async function readWtaDraw(db, env, route, start, end, now) {
    if (wtaDrawSourceEnabled(env) && (route.index || route.type)) {
        const brackets = await readWtaBrackets(db, route.key, start, end);
        if (route.schedule) return { rosters: brackets.flatMap(({ draws, saved_at, complete, ...event }) =>
            ["MDS", "QS"].flatMap(type => {
                const draw = draws[type];
                if (!draw || event.grouped) return [];
                const players = draw.players.filter(player => player.country === "ARG")
                    .map(player => ({ id: player.wta_id, name: player.name }));
                const fieldSize = draw.draw_size - draw.byes.length;
                return [{ ...event, type, players, draw_size: fieldSize,
                    complete: draw.players.length === fieldSize &&
                        draw.players.every(player => /^[A-Z]{3}$/.test(player.country)) }];
            })) };
        if (route.index) return { tournaments: brackets.map(({ draws, saved_at, ...event }) => ({
            ...event, types: Object.keys(draws),
        })) };
        const event = brackets[0];
        const draw = event?.draws[route.type];
        if (draw) {
            if (event.grouped) return { fetched_at: event.saved_at, start_date: event.start_date, draw, matches: [] };
            const archive = route.type === "MDS" ? await readWtaResults(db, route, start, end, now, true).catch(() => null) : null;
            return { fetched_at: archive?.fetched_at > event.saved_at ? archive.fetched_at : event.saved_at,
                start_date: event.start_date, draw: archive ? addWtaSinglesScores(draw, archive.matches) : draw, matches: [] };
        }
    }
    return route.index || route.type && route.type !== "MDS" ? null : readWtaResults(db, route, start, end, now);
}

export async function liveDrawResponse(request, env, headers, route, ctx) {
    const url = new URL(request.url);
    const forRankings = route.source === "itf" && !route.schedule && url.searchParams.get("rankings") === "1";
    const coverage = route.source === "itf" && route.schedule && url.searchParams.get("coverage") === "1";
    const forRoster = route.source === "wta" && ["MDS", "QS"].includes(route.type) &&
        wtaDrawSourceEnabled(env) && url.searchParams.get("roster") === "1";
    const cache = globalThis.caches?.default;
    const query = coverage ? "?coverage=1" : forRankings ? "?rankings=1" : forRoster ? "?roster=1" : "";
    const key = new Request(`${url.origin}${url.pathname}${query}`);
    const cached = await cache?.match(key).catch(() => undefined);
    if (cached) return new Response(cached.body, { headers: { ...headers, "Content-Type": "application/json" } });
    const now = Date.now(), today = Date.parse(madrid.format(new Date(now)) + "T00:00:00Z");
    const start = day(today - (forRankings || coverage ? ITF_RANKING_LOOKBACK_DAYS : 1) * DAY);
    const end = day(today + (route.source === "wta" ? WTA_DRAW_LOOKAHEAD_DAYS : 2) * DAY);
    const db = env.ENTRY_LISTS_DB;
    let snapshot = route.source === "wta" ? await readWtaDraw(db, env, route, start, end, now)
        : route.index ? await readItfIndex(db, env, start, end, now, route.schedule, forRankings)
        : await readItfResults(db, env, route, start, end, now);
    if (forRoster && snapshot?.draw?.extra) snapshot = null;
    else if (forRoster && !snapshot?.draw) snapshot = await readArchivedWtaRoster(db, route, day(today));
    const response = Response.json({ snapshot, ...(coverage && { coverage_since: start }) }, { headers });
    if (cache && ctx) {
        const copy = new Response(response.clone().body, {
            headers: { "Content-Type": "application/json", "Cache-Control": `public, max-age=${route.schedule ? 120 : route.index ? 60 : 30}` },
        });
        ctx.waitUntil(cache.put(key, copy).catch(() => {}));
    }
    return response;
}
