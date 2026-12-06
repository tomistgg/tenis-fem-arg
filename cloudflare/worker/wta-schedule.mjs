const HOUR = 3600000;
const madrid = new Intl.DateTimeFormat("en-CA", {
    timeZone: "Europe/Madrid", year: "numeric", month: "2-digit", day: "2-digit",
    hour: "2-digit", hourCycle: "h23",
});

function localTime(time) {
    const parts = Object.fromEntries(madrid.formatToParts(time).map(part => [part.type, part.value]));
    return { date: `${parts.year}-${parts.month}-${parts.day}`, hour: Number(parts.hour) };
}

function daysFrom(date, days) {
    return new Date(Date.parse(date + "T00:00:00Z") + days * 24 * HOUR).toISOString().slice(0, 10);
}

export function calendarDue(now, fetchedAt) {
    const current = localTime(now);
    const date = current.hour < 10 ? daysFrom(current.date, -1) : current.date;
    const hour = current.hour < 10 || current.hour >= 20 ? 20 : 10;
    const fetched = Date.parse(fetchedAt);
    if (!Number.isFinite(fetched) || fetched > now) return true;
    const previous = localTime(fetched);
    return previous.date < date || previous.date === date && previous.hour < hour;
}

export function rankingDue(now, week, acceptedWeek, lastSuccess) {
    const { date, hour } = localTime(now);
    if (date === daysFrom(week, 3) && hour === 20) {
        const successTime = Date.parse(lastSuccess);
        if (!Number.isFinite(successTime)) return true;
        const success = localTime(successTime);
        return success.date !== date || success.hour < 20;
    }
    return acceptedWeek < week && (date !== week || hour >= 10);
}

export function nextRankingAttempt(now) {
    return Math.floor(now / HOUR) * HOUR + HOUR;
}
