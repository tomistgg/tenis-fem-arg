import { addDays, monday } from "./entry-utils.mjs";

const levels = new Set(["WTA 125", "WTA 250", "WTA 500", "WTA 1000", "Grand Slam", "WTA Finals", "Finals"]);
const decoder = new TextDecoder("utf-8", { fatal: true });

function nameKey(name) {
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

export function calculateTournamentStrength({ edition, draw, today, matches, rankingWeeks, entries, officialRoster }) {
    const finals = edition.level === "WTA Finals" || edition.level === "Finals";
    if (!levels.has(edition.level) || edition.name.trim().toUpperCase() === "UNITED CUP" ||
        draw !== "MD" && (draw !== "Q" || finals)) return { status: "excluded" };
    const { players, participantsLocked } = roster(matches, draw);
    const hasSinglesFinal = matches.some(match => match.DrawMatchType === "S" && match.DrawLevelType === "M" &&
        match.RoundID === "F" && match.MatchState === "F" && match.PlayerNameLastA && match.PlayerNameLastB);
    const drawComplete = draw === "Q" ? today > edition.startDate : hasSinglesFinal;
    const rankingWeek = strengthRankingWeek(edition.startDate, draw, Object.keys(rankingWeeks));
    const result = { status: "pending", drawComplete, participantsLocked: false, players, rankingWeek };
    if (!drawComplete || !participantsLocked || draw === "MD" && players.length < (finals ? 8 : 20) ||
        edition.endDate && today <= edition.endDate) return result;

    // Completed match rows alone cannot tell us whether the entire draw has started.
    if (!Array.isArray(officialRoster)) return { ...result, status: "roster-unavailable" };
    const expected = new Set(officialRoster.map(nameKey));
    if (expected.size !== players.length || players.some(name => !expected.has(nameKey(name)))) return result;
    const rows = rankingWeeks[rankingWeek];
    if (!rows?.length) return { ...result, status: "ranking-unavailable" };
    const ranks = new Map(), wtn = new Map();
    const shortName = key => key.split(" ").slice(0, 2).join(" ");
    for (const { name, rank } of rows) {
        const key = nameKey(name);
        ranks.set(key, rank);
        const short = shortName(key);
        if (!ranks.has(short)) ranks.set(short, rank);
    }
    const haveEntries = Array.isArray(entries);
    for (const entry of haveEntries ? entries : []) {
        const value = Number(entry.wtn);
        if (Number.isFinite(value) && value > 0 && (entry.type === "QUAL") === (draw === "Q")) {
            wtn.set(nameKey(entry.name), value);
        }
    }
    const keys = players.map(nameKey);
    const rankings = keys.map(key => ranks.get(key) ?? ranks.get(shortName(key)) ?? 2000).sort((a, b) => a - b);
    const wtValues = keys.map(key => wtn.get(key)).filter(value => value !== undefined);
    const padded = wtValues.concat(Array(players.length - wtValues.length).fill(30));
    return { ...result, status: "complete", participantsLocked: true, playerCount: players.length, rankings,
        hm: average(rankings, false), gm: average(rankings, true),
        wtnPlayerCount: haveEntries ? wtValues.length : null,
        wtn_hm: haveEntries ? average(wtValues, false) : null,
        wtn_gm: haveEntries ? average(padded, true) : null };
}
