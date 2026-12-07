import { ITF_DRAW_INDEX, itfDrawSourceEnabled, readItfDrawSource } from "./itf-draw-source.mjs";
import { itfDrawRoster } from "./itf-draw-roster.mjs";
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
    const itf = /^\/wtarg\/v1\/draw-results\/itf\/(w-itf-[a-z]{3}-\d{4}-\d{1,6})\/(MDS|QS)$/.exec(path);
    if (itf) return { source: "itf", key: itf[1], type: itf[2] };
    const wta = /^\/wtarg\/v1\/draw-results\/wta\/([1-9]\d{0,9})\/(\d{4})$/.exec(path);
    return wta ? { source: "wta", key: `${wta[1]}:${wta[2]}` } : null;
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
    if (!roster?.players.some(player => player.country === "ARG")) return null;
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
    const event = await db.prepare(`SELECT s.event_id,
        EXISTS(SELECT 1 FROM json_each(t.payload_json, '$.catalog_records')
            WHERE instr(lower(json_extract(value, '$.category')), 'multi-week') > 0) AS multi_week
        FROM wtarg_tournament_sources s JOIN wtarg_tournaments t ON s.tournament_key = t.tournament_key
        WHERE s.source = 'itf' AND s.source_event_key = ? AND t.source = 'itf'
        AND t.start_date <= ? AND t.end_date >= ? AND instr(lower(t.name), 'cancel') = 0`)
        .bind(route.key, end, start).first();
    if (!playerId.test(String(event?.event_id || ""))) return null;
    const code = route.type === "QS" ? "Q" : "M";
    for (const week of event.multi_week ? [1, 2] : [0]) {
        const key = `${event.event_id}_${code}_${week}`;
        const saved = await readItfDrawSource(db, env, key, now);
        const published = projectItfDraw(saved.data);
        if (published) {
            const index = await db.prepare("SELECT payload_json FROM wta_snapshots WHERE kind = ? AND scope = ? AND expires_at > ?")
                .bind(ITF_DRAW_INDEX, key, now).first();
            const sameEdition = index && JSON.parse(index.payload_json).key === route.key;
            return { fetched_at: saved.fetched_at, matches: published.matches, draw: sameEdition ? published.draw : null };
        }
    }
    return null;
}

async function readItfIndex(db, env, start, end, now, schedule) {
    if (!itfDrawSourceEnabled(env)) return null;
    const { results } = await db.prepare("SELECT payload_json FROM wta_snapshots WHERE kind = ? AND expires_at > ? " +
        "ORDER BY scope LIMIT 257").bind(ITF_DRAW_INDEX, now).all();
    if (results.length > 256) return null;
    const tournaments = new Map();
    const rosters = [];
    for (const row of results) {
        const { key, name, country, start_date, end_date, type, players, complete, surface, level } = JSON.parse(row.payload_json);
        if (!itfKey.test(key) || start_date > end || end_date < start) continue;
        if (schedule) {
            if (Array.isArray(players)) rosters.push({ key, name, country, start_date, type, players, complete, surface, level });
            continue;
        }
        if (Array.isArray(players) && !players.length) continue;
        if (!tournaments.has(key)) tournaments.set(key, { key, name, country, start_date, end_date, types: [] });
        const { types } = tournaments.get(key);
        if (!types.includes(type)) types.push(type);
    }
    if (schedule) return { rosters };
    return { tournaments: [...tournaments.values()].sort((a, b) => a.start_date.localeCompare(b.start_date) ||
        a.name.localeCompare(b.name) || a.key.localeCompare(b.key)) };
}

async function readWtaResults(db, route, start, end, now) {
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
            const name = player => `${player.last_name}, ${player.first_name}`;
            results.push({ node: Number(node[1]), winner: name(result.winner), loser: name(result.loser), score });
        } catch {
            // An incomplete match record cannot replace a published result.
        }
    }
    return { fetched_at: row.fetched_at, matches: results };
}

export async function liveDrawResponse(request, env, headers, route, ctx) {
    const url = new URL(request.url);
    const cache = globalThis.caches?.default;
    const key = new Request(`${url.origin}${url.pathname}`);
    const cached = await cache?.match(key).catch(() => undefined);
    if (cached) return new Response(cached.body, { headers: { ...headers, "Content-Type": "application/json" } });
    const now = Date.now(), today = Date.parse(madrid.format(new Date(now)) + "T00:00:00Z");
    const start = day(today - DAY), end = day(today + 2 * DAY);
    const db = env.ENTRY_LISTS_DB;
    const snapshot = route.index ? await readItfIndex(db, env, start, end, now, route.schedule)
        : route.source === "itf" ? await readItfResults(db, env, route, start, end, now)
        : await readWtaResults(db, route, start, end, now);
    const response = Response.json({ snapshot }, { headers });
    if (cache && ctx) {
        const copy = new Response(response.clone().body, {
            headers: { "Content-Type": "application/json", "Cache-Control": `public, max-age=${route.schedule ? 120 : route.index ? 60 : 30}` },
        });
        ctx.waitUntil(cache.put(key, copy).catch(() => {}));
    }
    return response;
}
