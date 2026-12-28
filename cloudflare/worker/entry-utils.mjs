const DAY = 86400000;

export const dateString = date => new Date(date).toISOString().slice(0, 10);
export const addDays = (date, days) => dateString(Date.parse(date) + days * DAY);
export const validDate = date => /^\d{4}-\d{2}-\d{2}$/.test(date) && Number.isFinite(Date.parse(date)) &&
    dateString(date) === date;

export function freshSpecialRankings(evidence, today) {
    const through = evidence?.verifiedThrough;
    return validDate(through) && through <= today && through >= addDays(today, -14) ? evidence : null;
}

export function specialRanks(evidence, ids, week) {
    const ranks = new Set();
    for (const id of ids) {
        const windows = evidence?.players?.[id];
        if (!Array.isArray(windows)) continue;
        for (const window of windows) {
            if (Number.isInteger(window?.rank) && window.rank >= 1 && window.rank <= 750 &&
                validDate(window.from) && window.from <= week &&
                (window.until === null || validDate(window.until) && week <= window.until)) {
                ranks.add(window.rank);
            }
        }
    }
    return [...ranks];
}

export function monday(date) {
    return addDays(date, -((new Date(date).getUTCDay() + 6) % 7));
}

export async function entryPlayerNames(db, source, ids) {
    if (!ids.length) return new Map();
    // Older entry-list databases can still publish using provider names.
    const aliases = await db.prepare(`SELECT i.source_id AS id, coalesce(nullif(p.presentation_name,''),p.display_name) AS name
        FROM json_each(?) requested
        CROSS JOIN wtarg_player_ids i ON i.source=? AND i.source_id=requested.value
        CROSS JOIN wtarg_players p ON p.player_key=i.player_key`).bind(JSON.stringify(ids), source).all().catch(() => null);
    return new Map(aliases?.results.map(({ id, name }) => [id, name.replace(/\s+\((?:ITF|WTA)\s+\d+\)$/i, "")]));
}

export function rankingDates(start, today, openingRank) {
    const weekend = [0, 6].includes(new Date(start).getUTCDay());
    const main = addDays(monday(start), -7 * (weekend ? 3 : 4));
    const qualifying = addDays(monday(start), -7 * (weekend ? 2 : 3));
    const current = monday(today);
    return {
        main: openingRank ?? (main < current ? main : current),
        qualifying: openingRank ?? (qualifying < current ? qualifying : current),
        mainAvailable: addDays(main, 4), qualAvailable: addDays(qualifying, 4),
    };
}
export function slug(name) {
    return name.normalize("NFKD").replace(/[\u0300-\u036f]/g, "").trim()
        .replace(/\s*#\s*/g, "-").replace(/[ ']/g, "-").replace(/[()]/g, "").toLowerCase();
}
