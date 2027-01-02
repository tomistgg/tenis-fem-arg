import flags from "./order-of-play-flags.json" with { type: "json" };
import { activePlayerAlias } from "./wta-ranking-weeks.mjs";

const ITF_EVENTS = new Set(["WS", "WD", "WSQ", "MS", "MD", "MSQ"]);
const WTA_ROUNDS = { 1: "F", 2: "SF", 3: "QF", 4: "R16", 5: "R32", 6: "R64", 7: "R128",
    11: "QR1", 12: "QR2", 13: "QR3" };
const compact = value => String(value ?? "").trim().replace(/\s+/g, " ");
const named = value => compact(value).normalize("NFKD").replace(/\p{M}/gu, "").toLowerCase();
const rankName = value => named(value).replace(/-/g, " ").replace(/’/g, "'");
const list = value => Array.isArray(value) ? value : value ? [value] : [];
const playerId = value => /^\d{1,15}$/.test(String(value ?? "")) ? String(value) : "";

export function matchTiming(value) {
    const text = compact(value).toLowerCase();
    const clock = /\b(\d{1,2}):(\d{2})(?:\s*([ap])m)?\b/.exec(text);
    const hour = clock && (clock[3] ? Number(clock[1]) % 12 + (clock[3] === "p" ? 12 : 0) : Number(clock[1]));
    const time = clock && hour < 24 && Number(clock[2]) < 60 ? `${String(hour).padStart(2, "0")}:${clock[2]}` : "";
    let timing = "";
    if (text.includes("after rest")) timing = text.includes("not before") ? "after_before" : text.includes("tba") ? "after_tba" : "after";
    else if (text.includes("not before")) timing = "before";
    else if (text.includes("followed by")) timing = "followed";
    else if (text.replace(/court tba$/, "").includes("tba")) timing = "tba";
    return { timing, time };
}

function courtName(value) {
    const name = compact(value);
    if (/^(quadra central|cent(er|re)( court)?)$/i.test(name)) return "Centre Court";
    const number = /^quadra (\d+)$/i.exec(name);
    return number ? "Court " + number[1] : name || "Court to be announced";
}

function player(source, id, name, country, tag) {
    return { source, id: playerId(id), name: compact(name) || "TBA", country: compact(country), tag: compact(tag) };
}

export function projectItfDay(date, eventId, dayId, schedule) {
    if (!Array.isArray(schedule) || !playerId(eventId) || !playerId(dayId)) throw new Error("Invalid ITF schedule.");
    const courts = new Map();
    for (const court of schedule) {
        for (const raw of court.matches) {
            const event = raw.matchDescription;
            if (!ITF_EVENTS.has(event)) continue;
            const name = /court tba/i.test(raw.schedule) ? "Court to be announced" : courtName(court.courtName);
            const qualifying = /^(\d+)/.exec(raw.roundGroupDesc);
            const code = compact(raw.roundCode).toUpperCase();
            const round = event.endsWith("Q") && qualifying ? "QR" + qualifying[1] : /^\d+$/.test(code) ? "R" + code : code;
            const match = { event, round, ...matchTiming(raw.schedule) };
            if (event.startsWith("W")) {
                if (raw.teams?.length !== 2) throw new Error("Invalid ITF schedule teams.");
                match.teams = raw.teams.map(team => {
                    const tag = ["Q", "WC", "LL"].includes(team.entryStatus) ? team.entryStatus : team.seeding || "";
                    return team.players.filter(Boolean).map(p => player("itf", p.playerId,
                        `${p.givenName || ""} ${p.familyName || ""}`, p.nationality, tag));
                });
            }
            if (!courts.has(name)) courts.set(name, []);
            courts.get(name).push(match);
        }
    }
    const weight = name => Number(/^Court (\d+)$/.exec(name)?.[1] || (name === "Court to be announced" ? 999 : 0));
    const query = new URLSearchParams({ tournamentid: eventId, orderOfPlayDayId: dayId });
    return { date, pdf: "https://www.world.tennis/en/tournament/order-of-play/print/?" + query,
        courts: [...courts].sort(([a], [b]) => weight(a) - weight(b)).map(([name, matches]) => ({ name, matches })) };
}

function wtaLabel(text, players) {
    const match = /^(?:\[(\w+)\]\s*)?(.+?)(?:\s+\(([A-Z]{3})\))?(?:\s+\[(\w+)\])?$/.exec(compact(text));
    if (!match) return player("wta", "", "", "", "");
    const [, entry, name, country, seed] = match;
    const known = players.find(p => rankName(p.name) === rankName(name) && (!country || p.country === country));
    return player("wta", known?.id, name, country || known?.country, entry || seed || known?.tag);
}

function wtaMatch(raw) {
    const type = raw.MatchId?.slice(0, 2);
    if (raw.AssociationCode === "ATP") {
        // Combined events supply only the ATP match ID and court position.
        const event = { QS: "MSQ", MS: "MS", MD: "MD" }[type];
        if (!event) throw new Error("Invalid ATP match type.");
        return { event, round: "", ...matchTiming(raw.NotBefore) };
    }
    const event = { RS: "WSQ", LS: "WS", LD: "WD" }[type];
    if (!event) throw new Error("Invalid WTA match type.");
    const players = list(raw.Players);
    const names = [1, 2].map(team => players.filter(side => Number(side.plyrTeam) === team).flatMap(side =>
        list(side.Player).map(p => player("wta", p.id, `${p.FirstName || ""} ${p.SurName || ""}`,
            p.Country, side.EntryType || side.Seed || ""))));
    const sides = compact(raw.MatchupDisplayLine).split(/\s+vs\.?\s+/i);
    const teams = names.map((known, index) => {
        const label = sides.length === 2 ? sides[index] : "";
        if (label && (!known.length || /\sOR\s/.test(label))) {
            return label.split(/\s+OR\s+/).flatMap((option, i) => option.split(/\s+\/\s+/).map((text, j) => ({
                ...wtaLabel(text, known), ...(i && !j ? { alternative: true } : {}),
            })));
        }
        return known;
    });
    const round = event === "WSQ" && Number(raw.RoundId) === 10 ? "QR2" : WTA_ROUNDS[raw.RoundId] || "";
    return { event, round, ...matchTiming(raw.NotBefore), teams };
}

export function projectWtaDays(html, event, tournamentId, from, through) {
    const marker = /console\.log\(\s*["']tennisTournamentOop:["']\s*,\s*/.exec(html);
    if (!marker) throw new Error("Official WTA page did not include a schedule.");
    const start = marker.index + marker[0].length;
    const payload = /^(\[[^\r\n]*\])\s*\);/.exec(html.slice(start))?.[1];
    if (!payload) throw new Error("Incomplete WTA schedule script.");
    let schedule;
    try {
        schedule = JSON.parse(payload)?.[0]?.OOP?.Schedule;
    } catch {
        throw new Error("Invalid WTA schedule data.");
    }
    return projectWtaSchedule(schedule, event, tournamentId, from, through);
}

export function projectWtaApiDays(payload, event, tournamentId, year, from, through) {
    const edition = payload?.tournament;
    if (String(edition?.tournamentGroup?.id) !== tournamentId || String(edition?.year) !== year ||
        !Array.isArray(payload.orderOfPlay)) throw new Error("Invalid WTA schedule API edition.");
    return payload.orderOfPlay.flatMap(item => {
        const data = typeof item === "string" ? JSON.parse(item) : item;
        return projectWtaSchedule(data?.OOP?.Schedule, event, tournamentId, from, through);
    });
}

function projectWtaSchedule(schedule, event, tournamentId, from, through) {
    if (String(schedule?.WtaEventCode) !== tournamentId) throw new Error("WTA schedule edition did not match.");
    return list(schedule.Day).filter(day => /^\d{4}-\d{2}-\d{2}$/.test(day.ISODate) &&
        from <= day.ISODate && day.ISODate <= through && event.start <= day.ISODate && day.ISODate <= event.end)
        .map(day => ({ date: day.ISODate, pdf: event.source,
            courts: list(day.Court).map(court => ({ name: courtName(court.CourtName),
                matches: list(court.Matches?.Match).map(wtaMatch) })).filter(court => court.matches.length) }));
}

function rankings(rows) {
    const ids = new Map(), names = new Map();
    for (const { id, name, country, rank } of rows) {
        if (!Number.isSafeInteger(rank) || rank < 1) continue;
        ids.set(String(id), { country, rank });
        const key = rankName(name);
        if (!names.has(key)) names.set(key, []);
        names.get(key).push({ country, rank });
    }
    return { ids, names };
}

export async function schedulePlayers(db, days, singles, doubles) {
    const allTeams = days.flatMap(day => day.courts.flatMap(court => court.matches.flatMap(match =>
        (match.teams || []).map(team => ({ team, event: match.event })))));
    const requested = allTeams.flatMap(({ team }) => team.map(({ source, id, name, country }) =>
        ({ source, id, name: named(name), country })));
    for (const { team } of allTeams) {
        if (!team.length) team.push({ name: "TBA" });
    }
    if (!requested.length) return;
    const { results } = await db.prepare(`WITH requested AS (
        SELECT key AS idx, json_extract(value,'$.source') AS source, json_extract(value,'$.id') AS id,
            json_extract(value,'$.name') AS name, json_extract(value,'$.country') AS country
        FROM json_each(?)
    ), identities AS (
        SELECT r.*, coalesce(i.player_key, (SELECT CASE WHEN count(*)=1 THEN min(player_key) END FROM (
            SELECT DISTINCT a.player_key FROM wtarg_player_aliases a JOIN wtarg_players p USING (player_key)
            WHERE a.normalized_alias=r.name AND (p.country='' OR r.country='' OR p.country=r.country)
                AND ${activePlayerAlias}
        ))) AS player_key
        FROM requested r LEFT JOIN wtarg_player_ids i ON i.source=r.source AND i.source_id=r.id
    )
    SELECT i.idx, p.country, coalesce(nullif(p.presentation_name,''),p.display_name) AS name,
        w.source_id AS wta_id FROM identities i JOIN wtarg_players p USING (player_key)
    LEFT JOIN wtarg_player_ids w ON w.player_key=i.player_key AND w.source='wta' AND w.is_primary=1
    WHERE p.country='' OR i.country='' OR p.country=i.country`).bind(JSON.stringify(requested)).all();
    const identity = new Map(results.map(row => [Number(row.idx), row]));
    const singlesIndex = rankings(singles), doublesIndex = rankings(doubles);
    let idx = 0;
    for (const { team, event } of allTeams) {
        const index = event === "WD" ? doublesIndex : singlesIndex;
        for (const [pos, raw] of team.entries()) {
            if (!raw.source) continue;
            const known = identity.get(idx++);
            const name = (known?.name || raw.name).replace(/\s+\((?:ITF|WTA)\s+\d+\)$/i, "");
            const country = raw.country || known?.country || "";
            const id = raw.source === "wta" && raw.id || known?.wta_id;
            const candidates = id && index.ids.has(id) ? [index.ids.get(id)]
                : [...index.names.get(rankName(name)) || [], ...index.names.get(rankName(raw.name)) || []];
            const ranks = new Set(candidates.filter(row => !country || !row.country || country === row.country).map(row => row.rank));
            const flag = flags[country];
            team[pos] = { name, ...(flag ? { flag } : {}), ...(raw.tag ? { tag: raw.tag } : {}),
                ...(ranks.size === 1 ? { rank: [...ranks][0] } : {}), ...(raw.alternative ? { alternative: true } : {}) };
        }
    }
}
