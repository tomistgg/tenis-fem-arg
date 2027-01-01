import { decodeHTML } from "entities";
import { addDays } from "./entry-utils.mjs";

const origin = "https://www.unitedcup.com";
const stages = { QF: "Quarterfinals", SF: "Semifinals", F: "Final" };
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

export async function unitedCupDraw(fetcher, event, previous, now) {
    const { start_date: start, end_date: end } = event;
    const players = new Map((previous?.players || []).map(p => [p.pos, p]));
    const fixtures = new Map();
    for (const [label, a, b, score, live, date] of previous?.extra || []) {
        const pair = [players.get(a), players.get(b)];
        fixtures.set(tieKey(label, pair), { label, players: pair, score, finished: Boolean(score && !live), date });
    }
    const get = path => fetcher(origin + path, { redirect: "manual", signal: AbortSignal.timeout(12000) });
    const today = new Date(now + 11 * 3600000).toISOString().slice(0, 10);
    // Load the six group days once. Recheck the current and next day's lineups
    // for substitutions and newly announced knockout ties.
    const days = new Set([today, addDays(today, 1)]);
    if (fixtures.size < 18) {
        for (let i = 0; i < 6; i++) days.add(addDays(start, i));
    }
    const feed = get("/-/tournaments/UCliveScoresApi/UnitedCupLiveScores")
        .then(response => response.ok ? response.json() : null).catch(() => null);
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
    if (!fixtures.size) return null;
    const roster = new Map(), extra = [];
    for (const { label, players: pair, score, finished, date } of fixtures.values()) {
        for (const player of pair) roster.set(player.wta_id, { ...player, pos: player.wta_id });
        extra.push([label, pair[0].wta_id, pair[1].wta_id, score || "", Boolean(score && !finished), date]);
    }
    return { players: [...roster.values()], extra, matches: [], byes: [], draw_size: 0, num_rounds: 0 };
}
