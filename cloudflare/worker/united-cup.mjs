import { decodeHTML } from "entities";
import { addDays } from "./entry-utils.mjs";
import { responseJSON } from "./shared-io.mjs";
import { strengthNameKey } from "./tournament-strength.mjs";
import roster2027 from "../../web/united-cup-2027.json" with { type: "json" };

const origin = "https://www.unitedcup.com";
const stages = { QF: "Quarterfinals", SF: "Semifinals", F: "Final" };
const rounds = { Quarterfinals: "Q", Semifinals: "S", Final: "F" };
const day = 86400000;
export const unitedCupDay = now => new Date(now + 11 * 3600000).toISOString().slice(0, 10);
export const isUnitedCup = item => String(item.tournamentGroup.id) === "2084";
// Teams can meet again in the knockout stage. There is only one singles
// match per country pair in each stage, even after a substitution.
const pairKey = ([a, b]) => [a.country, b.country].sort().join(":");
const tieKey = (label, players) => label + ":" + pairKey(players);
const validPlayer = player => /^\d{5,9}$/.test(player.wta_id) && /^[A-Z]{3}$/.test(player.country) && player.name;

function stage(value) {
    const round = String(value || "").replace(/[\s-]/g, "").toUpperCase();
    if (round.startsWith("QUARTER")) return stages.QF;
    if (round.startsWith("SEMI")) return stages.SF;
    if (round === "FINAL") return stages.F;
    return stages[round];
}

// Each tie also contains men's singles and mixed doubles. Only the women's
// singles H2H link has two numeric WTA IDs, in the order of the player rows.
export async function unitedCupSchedule(response, date) {
    if (!response.ok || !response.body || !response.headers.get("content-type")?.includes("text/html")) return [];
    const fixtures = [];
    let active = false, group, match, player;
    const parser = new HTMLRewriter()
        .on(".atp_uc-scheduled", { element(node) {
            active = node.getAttribute("data-matchdate") === date;
        } })
        .on(".match-group", { element() { group = ""; } })
        .on(".match-group-header .status span", { text(chunk) { group += chunk.text; } })
        .on(".match-item", { element(node) {
            if (!active) return;
            match = { players: [], round: "", ids: [] };
            node.onEndTag(() => {
                const { players, ids, round } = match;
                const label = /Group [A-F]\b/.exec(group)?.[0] || stage(round);
                if (label && players.length === 2 && players.every((p, i) => validPlayer(p) && p.wta_id === ids[i]) &&
                    players[0].country !== players[1].country) {
                    fixtures.push({ label, players, date });
                }
                match = player = null;
            });
        } })
        .on(".match-info .round", { text(chunk) { if (match) match.round += chunk.text; } })
        .on(".match-info a", { element(node) {
            const ids = /\/singles\/(\d+)\/(\d+)\/?$/.exec(node.getAttribute("href"));
            if (match && ids) match.ids = ids.slice(1);
        } })
        .on(".player-info", { element() {
            if (!match) return;
            player = { name: "" };
            match.players.push(player);
        } })
        .on(".player-info .country img", { element(node) {
            if (player) player.country = /\/([a-z]{3})\.svg$/i.exec(node.getAttribute("src"))?.[1].toUpperCase();
        } })
        .on(".player-info .names a", { element(node) {
            if (!player) return;
            player.wta_id = node.getAttribute("href")?.split("/").at(-1);
            node.onEndTag(() => { player.name = decodeHTML(player.name).trim().replace(/\s+/g, " "); });
        } })
        .on(".player-info .names span", { text(chunk) {
            if (player) player.name += chunk.text + (chunk.lastInTextNode ? " " : "");
        } });
    await parser.transform(response).arrayBuffer();
    return fixtures;
}

function liveScore(first, second) {
    const sets = [];
    for (const [index, set] of (first.SetScores || []).entries()) {
        const opponent = second.SetScores?.[index];
        const a = set.SetScore, b = opponent?.SetScore;
        if (![a, b].every(value => /^\d{1,2}$/.test(String(value)))) continue;
        const tiebreak = (Number(a) > Number(b) ? opponent : set).TieBreakScore;
        const tb = Math.max(a, b) === 7 && Math.min(a, b) === 6 && /^\d+$/.test(String(tiebreak));
        sets.push(`${a}-${b}${tb ? `(${tiebreak})` : ""}`);
    }
    return sets.join(" ");
}

function updateScores(fixtures, feed, year) {
    const event = feed?.LiveMatchesTournamentsOrdered?.find(item =>
        String(item.Eventyear) === year && String(item.EventId) === "9900" && item.EventType === "UC");
    for (const tie of event?.LiveTeamTieDetails || []) {
        for (const match of tie.Matches || []) {
            let sides = [match.PlayerTeam, match.OpponentTeam];
            if (match.IsDoubles || !sides.every(side => side?.IsWTAPlayer && side.Player && !side.Partner?.PlayerId)) continue;
            const winner = String(match.WinningPlayerId || "");
            const finished = match.MatchStatus === "F";
            if (finished && !sides.some(side => String(side.Player.PlayerId) === winner)) continue;
            if (finished && String(sides[1].Player.PlayerId) === winner) sides.reverse();
            const players = sides.map(({ Player: p }) => ({
                wta_id: String(p.PlayerId), country: p.PlayerCountry?.toUpperCase(),
                name: [p.PlayerFirstName, p.PlayerLastName].join(" ").trim(),
            }));
            if (!players.every(validPlayer) || players[0].country === players[1].country) continue;
            const label = stage(match.RoundName) || [...fixtures.values()].find(fixture =>
                fixture.label.startsWith("Group ") && pairKey(fixture.players) === pairKey(players))?.label;
            if (!label) continue;
            const key = tieKey(label, players), previous = fixtures.get(key);
            if (previous?.finished && !finished) continue;
            let score = liveScore(...sides);
            if (finished) {
                if (/walkover|w\/?o\b/i.test(match.ExtendedMessage)) score = "W/O";
                else if (/retir|\bret\b/i.test(match.ExtendedMessage)) score = (score + " RET").trim();
                else if (/default/i.test(match.ExtendedMessage)) score = (score + " DEF").trim();
                if (!score) continue;
            }
            fixtures.set(key, { label, players, date: previous?.date, score, finished });
        }
    }
}

// The WTA results page uses Sportradar competitor IDs. Only the women's roster
// and the scheduled lineups identify those competitors by their WTA IDs.
function standingsPlayers(fixtures, year) {
    const roster = year === "2027" ? [...roster2027] : [];
    for (const fixture of fixtures.values()) roster.push(...fixture.players);
    const names = new Map();
    for (const { name, country, wta_id } of roster) {
        const key = strengthNameKey(name);
        const existing = names.get(key);
        if (existing === undefined) names.set(key, { name, country, wta_id });
        else if (existing?.wta_id !== wta_id) names.set(key, null);
    }
    return names;
}

function standingsScore(status, winner) {
    const side = winner.qualifier;
    if (!["home", "away"].includes(side)) return "";
    const opponent = side === "home" ? "away" : "home";
    const result = status.match_status;
    if (result === "walkover") return "W/O";
    const sets = status.period_scores;
    if (!Array.isArray(sets) || !sets.length || sets.length > 3) return "";
    const scores = sets.map(set => {
        const a = set[side + "_score"], b = set[opponent + "_score"];
        if (set.type !== "set" || ![a, b].every(v => Number.isInteger(v) && v >= 0 && v <= 99)) return "";
        const tb = set[(a > b ? opponent : side) + "_tiebreak_score"];
        const tie = Math.max(a, b) === 7 && Math.min(a, b) === 6 && Number.isInteger(tb) && tb >= 0;
        return `${a}-${b}${tie ? `(${tb})` : ""}`;
    });
    if (scores.includes("")) return "";
    const suffix = result === "retired" ? " RET" : result === "defaulted" ? " DEF" : "";
    return scores.join(" ") + suffix;
}

function updateStandings(fixtures, response, event) {
    const year = event.start_date.slice(0, 4);
    const tournament = response?.tournament;
    if (String(tournament?.tournamentGroup?.id) !== "2084" || String(tournament.year) !== year ||
        tournament.startDate !== event.start_date) return;
    const raw = Array.isArray(response.standingInfo) ? response.standingInfo[0] : response.standingInfo;
    const rows = (typeof raw === "string" ? JSON.parse(raw) : raw)?.STANDINGS;
    if (!Array.isArray(rows)) return;
    const names = standingsPlayers(fixtures, year);
    const parents = new Map(rows.filter(row => row?.sport_event?.type === "parent")
        .map(row => [row.sport_event.id, row.sport_event]));
    for (const row of rows) {
        const { sport_event: match, sport_event_status: status } = row || {};
        if (match?.type !== "child" || !["closed", "ended"].includes(status?.status) ||
            String(match.sport_event_context?.season?.year) !== year || !Array.isArray(match.competitors) ||
            match.competitors.length !== 2 || match.competitors.some(p => p?.players || typeof p?.name !== "string")) continue;
        const parent = parents.get(match.parent_id);
        const context = parent?.sport_event_context;
        const group = context?.groups?.[0]?.group_name;
        const label = /^[A-F]$/.test(group) ? "Group " + group : stage(context?.round?.name);
        if (!label) continue;
        const players = match.competitors.map(p => {
            const [last, first] = p.name.split(", ");
            return names.get(strengthNameKey(first ? first + " " + last : p.name));
        });
        if (!players.every(Boolean) || players[0].country === players[1].country) continue;
        const winner = match.competitors.findIndex(p => p.id === status.winner_id);
        if (winner < 0 || !status.winner_id) continue;
        const score = standingsScore(status, match.competitors[winner]);
        if (!score) continue;
        if (winner === 1) players.reverse();
        const key = tieKey(label, players);
        const date = fixtures.get(key)?.date || parent.start_time?.slice(0, 10);
        if (!date || date < event.start_date || date > event.end_date) continue;
        fixtures.set(key, { label, players, date, score, finished: true, start: match.start_time });
    }
}

function savedFixtures(previous) {
    const players = new Map((previous?.players || []).map(p => [p.pos, p]));
    const fixtures = new Map();
    for (const [label, a, b, score, live, date] of previous?.extra || []) {
        const pair = [players.get(a), players.get(b)];
        if (!pair.every(Boolean)) continue;
        fixtures.set(tieKey(label, pair), { label, players: pair, score, finished: Boolean(score && !live), date });
    }
    return fixtures;
}

// Use the same winner-first fixtures as the grouped draw. A country pair can
// meet again in the knockout stage, but a lineup change must keep the same ID.
export function unitedCupSingles(event, standings, saved, archived, now) {
    const fixtures = savedFixtures(saved?.draws?.MDS);
    updateStandings(fixtures, standings, { start_date: event.startDate, end_date: event.endDate });
    const matches = new Map(archived.map(match => [match.MatchID, match]));
    for (const { label, players, date, score, finished, start } of fixtures.values()) {
        if (!finished || score === "W/O" || !date || date < event.startDate || date > event.endDate) continue;
        const round = rounds[label] || "RR";
        const id = ["UC", round, ...players.map(p => p.country).sort()].join("-");
        const previous = matches.get(id);
        if (previous && !start) continue;
        const started = Date.parse(start || date) - (start ? 0 : 11 * 3600000);
        if (!Number.isFinite(started) || started > now) continue;
        // Standings have no finish time. Keep the first observation across
        // refreshes, and never make an old result appear new on a backfill.
        const observed = started < now - day ? started : now;
        const match = {
            MatchID: id, DrawMatchType: "S", DrawLevelType: "M", RoundID: round, MatchState: "F",
            Winner: score.endsWith(" RET") ? "4" : "2", ScoreString: score,
            MatchTimeStamp: start || date, LastUpdated: previous?.LastUpdated || new Date(observed).toISOString(),
        };
        for (const [i, player] of players.entries()) {
            const side = i ? "B" : "A";
            const names = player.name.split(" ");
            match["PlayerID" + side] = player.wta_id;
            match["PlayerNameFirst" + side] = names.shift();
            match["PlayerNameLast" + side] = names.join(" ");
            match["PlayerCountry" + side] = player.country;
        }
        for (const [index, set] of score.split(" ").entries()) {
            const values = /^(\d+)-(\d+)(?:\((\d+)\))?$/.exec(set);
            if (!values) continue;
            const n = index + 1;
            match["ScoreSet" + n + "A"] = values[1];
            match["ScoreSet" + n + "B"] = values[2];
            if (values[3]) match["ScoreTbSet" + n] = values[3];
        }
        if (match.ScoreSet1A !== undefined) matches.set(id, match);
    }
    return [...matches.values()];
}

export async function unitedCupDraw(fetcher, event, previous, now) {
    const { start_date: start, end_date: end } = event;
    const today = unitedCupDay(now);
    if (today > end) return previous;
    const fixtures = savedFixtures(previous);
    const get = path => fetcher(origin + path, { redirect: "manual", signal: AbortSignal.timeout(12000) });
    // Load the six group days once. Recheck the current and next day's lineups
    // for substitutions and newly announced knockout ties.
    const days = new Set([today, addDays(today, 1)]);
    if (fixtures.size < 18) {
        for (let i = 0; i < 6; i++) days.add(addDays(start, i));
    }
    const feed = get("/-/tournaments/UCliveScoresApi/UnitedCupLiveScores")
        .then(response => response.ok ? response.json() : null).catch(() => null);
    const standings = fetcher(`https://api.wtatennis.com/tennis/tournaments/2084/${start.slice(0, 4)}/standings`, {
        headers: { Accept: "application/json", account: "wta", Origin: "https://www.wtatennis.com",
            Referer: "https://www.wtatennis.com/" },
        redirect: "manual", signal: AbortSignal.timeout(12000), cache: "no-store",
    }).then(response => response.ok ? responseJSON(response) : null).catch(() => null);
    for (const date of [...days].sort()) {
        if (date < start || date > end) continue;
        const day = 1 + (Date.parse(date) - Date.parse(start)) / 86400000;
        const scheduled = await get("/en/scores/schedule?day=" + day)
            .then(response => unitedCupSchedule(response, date)).catch(() => []);
        for (const match of scheduled) {
            const key = tieKey(match.label, match.players);
            if (!fixtures.get(key)?.score) fixtures.set(key, match);
        }
    }
    updateScores(fixtures, await feed, start.slice(0, 4));
    try { updateStandings(fixtures, await standings, event); }
    catch { /* A malformed response must not discard the scheduled matches or previous scores. */ }
    if (!fixtures.size) return null;
    const roster = new Map(), extra = [];
    for (const { label, players: pair, score, finished, date } of fixtures.values()) {
        for (const player of pair) roster.set(player.wta_id, { ...player, pos: player.wta_id });
        extra.push([label, pair[0].wta_id, pair[1].wta_id, score || "", Boolean(score && !finished), date]);
    }
    return { players: [...roster.values()], extra, matches: [], byes: [], draw_size: 0, num_rounds: 0 };
}
