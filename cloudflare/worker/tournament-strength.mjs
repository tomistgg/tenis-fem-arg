import { addDays, monday } from "./entry-utils.mjs";

const levels = new Set(["WTA 125", "WTA 250", "WTA 500", "WTA 1000", "Grand Slam", "WTA Finals", "Finals"]);
const decoder = new TextDecoder("utf-8", { fatal: true });

export function strengthNameKey(name) {
    if (name.includes("Ã") && [...name].every(character => character.charCodeAt(0) <= 255)) {
        try { name = decoder.decode(Uint8Array.from(name, character => character.charCodeAt(0))); }
        catch { /* The original name already uses Unicode. */ }
    }
    return name.normalize("NFKD").replace(/\p{M}/gu, "").toUpperCase().replace(/\s+/gu, " ").trim();
}

export function strengthRankingWeek(startDate, draw, weeks) {
    const deadline = monday(draw === "Q" ? addDays(startDate, -1) : startDate);
    return weeks.reduce((best, week) => week <= deadline && week > best ? week : best, "");
}

function roster(matches, draw) {
    const participants = new Set(), played = new Set();
    for (const match of matches) {
        if (match.DrawMatchType !== "S" || match.DrawLevelType !== (draw === "Q" ? "Q" : "M")) continue;
        const started = Boolean(match.ResultString?.trim()) || ["F", "L"].includes(match.MatchState?.trim().toUpperCase());
        for (const side of ["A", "B"]) {
            const last = match["PlayerNameLast" + side];
            if (!last) continue;
            const name = `${match["PlayerNameFirst" + side] || ""} ${last}`.trim();
            participants.add(name);
            if (started) played.add(name);
        }
    }
    return { players: [...participants].sort(), participantsLocked: participants.size > 0 && participants.size === played.size };
}

function tenths(value) {
    // At exact quarter ties, round to even as Python does.
    if (value % 1 === 0.25) return Math.floor(value) + 0.2;
    if (value % 1 === 0.75) return Math.floor(value) + 0.8;
    return Number(value.toFixed(1));
}

function average(values, logarithmic) {
    if (!values.length) return 0;
    const total = values.reduce((sum, value) => sum + (logarithmic ? Math.log(value) : 1 / value), 0);
    return tenths(logarithmic ? Math.exp(total / values.length) : values.length / total);
}

export function calculateTournamentStrength({ edition, draw, today, matches, rankingWeeks, entries, officialRoster,
    verifiedPlayers }) {
    const finals = edition.level === "WTA Finals" || edition.level === "Finals";
    if (!levels.has(edition.level) || edition.name.trim().toUpperCase() === "UNITED CUP" ||
        draw !== "MD" && (draw !== "Q" || finals)) return { status: "excluded" };
    const { players, participantsLocked } = verifiedPlayers
        ? { players: verifiedPlayers.map(player => player.name), participantsLocked: true }
        : roster(matches, draw);
    const hasSinglesFinal = matches.some(match => match.DrawMatchType === "S" && match.DrawLevelType === "M" &&
        match.RoundID === "F" && match.MatchState === "F" && match.PlayerNameLastA && match.PlayerNameLastB);
    const drawComplete = draw === "Q" ? today > edition.startDate : hasSinglesFinal;
    const rankingWeek = strengthRankingWeek(edition.startDate, draw, Object.keys(rankingWeeks));
    const result = { status: "pending", drawComplete, participantsLocked: false, players, rankingWeek };
    if (!drawComplete || !participantsLocked || draw === "MD" && players.length < (finals ? 8 : 20) ||
        edition.endDate && today <= edition.endDate) return result;

    // Completed match rows alone cannot tell us whether the entire draw has started.
    if (!verifiedPlayers) {
        if (!Array.isArray(officialRoster)) return { ...result, status: "roster-unavailable" };
        const expected = new Set(officialRoster.map(strengthNameKey));
        if (expected.size !== players.length || players.some(name => !expected.has(strengthNameKey(name)))) return result;
    }
    const rows = rankingWeeks[rankingWeek];
    if (!rows?.length) return { ...result, status: "ranking-unavailable" };
    const ranks = new Map(), ids = new Map(), wtn = new Map();
    const shortName = key => key.split(" ").slice(0, 2).join(" ");
    for (const { name, rank, id } of rows) {
        const key = strengthNameKey(name);
        if (id) ids.set(String(id), rank);
        ranks.set(key, rank);
        const short = shortName(key);
        if (!ranks.has(short)) ranks.set(short, rank);
    }
    const haveEntries = Array.isArray(entries);
    for (const entry of haveEntries ? entries : []) {
        const value = Number(entry.wtn);
        if (Number.isFinite(value) && value > 0 && (entry.type === "QUAL") === (draw === "Q")) {
            wtn.set(strengthNameKey(entry.name), value);
        }
    }
    const keys = players.map(strengthNameKey);
    const rankings = keys.map((key, index) => ids.get(verifiedPlayers?.[index]?.id) ?? ranks.get(key) ??
        ranks.get(shortName(key)) ?? 2000).sort((a, b) => a - b);
    if (rankings.every(rank => rank === 2000)) return { ...result, status: "ranking-unavailable" };
    const wtValues = keys.map(key => wtn.get(key)).filter(value => value !== undefined);
    const padded = wtValues.concat(Array(players.length - wtValues.length).fill(30));
    return { ...result, status: "complete", participantsLocked: true, playerCount: players.length, rankings,
        hm: average(rankings, false), gm: average(rankings, true),
        wtnPlayerCount: haveEntries ? wtValues.length : null,
        wtn_hm: haveEntries ? average(wtValues, false) : null,
        wtn_gm: haveEntries ? average(padded, true) : null };
}

export function verifiedResultRoster(edition, draw, matches, bracket) {
    const finals = edition.level === "WTA Finals" || edition.level === "Finals";
    const rows = matches.filter(match => match.DrawMatchType === "S" &&
        match.DrawLevelType === (draw === "Q" ? "Q" : "M") && match.PlayerNameLastA && match.PlayerNameLastB);
    if (draw === "MD" && rows.filter(row => row.RoundID === "F" && row.MatchState === "F").length !== 1) return null;

    const players = new Map();
    for (const row of rows) {
        for (const side of ["A", "B"]) {
            const name = `${row[`PlayerNameFirst${side}`] || ""} ${row[`PlayerNameLast${side}`]}`.trim();
            const id = String(row[`PlayerID${side}`] || "");
            const key = id && id !== "0" ? id : strengthNameKey(name);
            if (!players.has(key)) players.set(key, { name, id });
        }
    }
    const count = players.size;
    if (!finals && bracket?.complete && !bracket.qualifiers?.length && bracket.players?.length &&
        bracket.players.length + (bracket.byes?.length || 0) === bracket.draw_size) {
        const roster = new Map(bracket.players.map(player => {
            const id = String(player.wta_id || "");
            const [last, given] = player.name.split(", ");
            return [id, players.get(id) || { name: given ? `${given} ${last}` : last, id }];
        }));
        if (!roster.has("") && !roster.has("0") && roster.size === bracket.players.length &&
            [...players.keys()].every(id => roster.has(id))) return [...roster.values()];
    }

    if (!rows.length || rows.some(row => row.MatchState !== "F" && !/\d\s*-\s*\d/.test(row.ScoreString || "")) ||
        new Set(rows.map(row => row.MatchID).filter(Boolean)).size !== rows.length) return null;
    const names = [...players.values()].map(({ name }) => ({ name }));
    if (finals) return count >= 8 && count <= 10 && rows.length >= 15 ? names : null;
    const drawSize = Number(edition.drawSize);
    if (edition.level === "Grand Slam" && count !== 128) return null;
    if (draw === "MD" && (count < 20 || (drawSize ? count < drawSize : rows.length !== count - 1))) return null;
    return names;
}

export function calculateWtnTournamentScore(values, unfilledPositions) {
    if (!values.length || !Number.isSafeInteger(unfilledPositions) || unfilledPositions < 0 ||
        values.some(value => value !== null && (!Number.isFinite(value) || value <= 0 || value > 40))) return null;
    const wtnPlayerCount = values.filter(value => value !== null).length;
    const logSum = values.reduce((sum, value) => sum + Math.log(value ?? 30), 0);
    return {
        wtn_gm: unfilledPositions ? null : Number(Math.exp(logSum / values.length).toFixed(4)),
        playerCount: values.length,
        wtnPlayerCount,
        unfilledPositions,
        status: !unfilledPositions && wtnPlayerCount === values.length ? "complete" : "pending",
    };
}
