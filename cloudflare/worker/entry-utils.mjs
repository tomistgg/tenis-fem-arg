const DAY = 86400000;

export const dateString = date => new Date(date).toISOString().slice(0, 10);
export const addDays = (date, days) => dateString(Date.parse(date) + days * DAY);
export function monday(date) {
    return addDays(date, -((new Date(date).getUTCDay() + 6) % 7));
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
