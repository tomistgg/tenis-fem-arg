import { eligibleTournament } from "./shared-models.mjs";

const DAY = 86400000;
const madrid = new Intl.DateTimeFormat("en-CA", { timeZone: "Europe/Madrid",
    year: "numeric", month: "2-digit", day: "2-digit" });
const trackedFields = ["city", "level", "surface", "country", "startDate", "endDate"];

function events(source) {
    return new Map((source?.items || []).filter(eligibleTournament).map(item => {
        const key = `wta:${item.tournamentGroup.id}:${item.year}`;
        const country = item.countryCode || /,\s*([A-Z]{3})$/.exec(item.title)?.[1] || item.country || "";
        return [key, { key, group: item.tournamentGroup.name, city: item.city || item.tournamentGroup.name,
            level: item.level, surface: item.surface || "", country,
            startDate: item.startDate, endDate: item.endDate }];
    }));
}

export function updateWtaCalendarChanges(previous, source, now) {
    const date = madrid.format(new Date(now));
    const oldest = new Date(Date.parse(date) - 2 * DAY).toISOString().slice(0, 10);
    const before = events(previous);
    const after = events(source);
    const visible = new Map((previous?.changes || []).filter(group => oldest <= group.date && group.date <= date)
        .map(group => [group.date, [...group.changes]]));
    const changes = [];
    if (previous && before.size) {
        const covers = (window, day) => window.from <= day && day <= window.to;
        for (const [key, old] of before) {
            const current = after.get(key);
            if (!current) {
                if (old.startDate > date && covers(source, old.startDate)) {
                    changes.push({ action: "cancelled", before: old });
                }
                continue;
            }
            if (old.endDate < date && current.endDate < date) continue;
            const fields = trackedFields.filter(field => old[field] && current[field] &&
                String(old[field]).trim().toUpperCase() !== String(current[field]).trim().toUpperCase());
            if (fields.length) changes.push({ action: "changed", before: old, after: current, fields });
        }
        for (const [key, current] of after) {
            if (!before.has(key) && current.startDate >= date && covers(previous, current.startDate)) {
                changes.push({ action: "added", after: current });
            }
        }
    }
    const records = [];
    if (changes.length) {
        const day = visible.get(date) || [];
        for (const change of changes) {
            if (day.some(saved => JSON.stringify(saved) === JSON.stringify(change))) continue;
            day.push(change);
            records.push(change);
        }
        visible.set(date, day);
    }
    const history = [...visible.entries()].sort(([a], [b]) => a.localeCompare(b))
        .map(([groupDate, entries]) => ({ date: groupDate, changes: entries }));
    return { history, records };
}
