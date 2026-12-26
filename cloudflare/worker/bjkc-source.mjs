import { payloadBytes, requireWtargStorage, storageCharge } from "./wtarg-storage.mjs";
import { sourceEmail } from "./update-email.mjs";

const ORIGIN = "https://api.itf-production.sports-data.stadion.io/custom/";
const KIND = "wtarg:bjkc_results";
const JOB = "wtarg:bjkc_collection";
const HOUR = 3600000;
const madrid = new Intl.DateTimeFormat("en-CA", { timeZone: "Europe/Madrid",
    year: "numeric", month: "2-digit", day: "2-digit" });
const uuid = /^[a-f0-9]{8}(?:-[a-f0-9]{4}){3}-[a-f0-9]{12}$/i;
const iso = now => new Date(now).toISOString();
const text = (value, limit = 100) => typeof value === "string" ? value.trim().slice(0, limit) : "";
const day = value => {
    const date = text(value, 10);
    return /^\d{4}-\d{2}-\d{2}$/.test(date) && Number.isFinite(Date.parse(date)) && iso(Date.parse(date)).startsWith(date) ? date : "";
};
const arg = value => value?.nationISO === "ARG" || value?.nation === "Argentina";

export function argentinaTies(data) {
    if (!Array.isArray(data?.data) || !data.data.length) throw new Error("Unrecognized BJK Cup series response.");
    const result = new Map();
    let recognized = false;
    for (const block of data.data) for (const event of block.events || []) for (const draw of event.draws || []) {
        const content = typeof draw.content === "string" ? JSON.parse(draw.content || "null") : draw.content;
        if (!content) continue;
        const rows = Array.isArray(content) ? content.flatMap(round => round.ties || []) : content.recent;
        if (!Array.isArray(rows)) continue;
        recognized = true;
        for (const tie of rows) {
            if (!arg(tie.homeNation) && !arg(tie.awayNation)) continue;
            if (!uuid.test(tie.id)) throw new Error("Invalid Argentine BJK Cup tie ID.");
            const opponent = arg(tie.homeNation) ? tie.awayNation : tie.homeNation;
            result.set(tie.id, { id: tie.id, title: text(event.name), draw: text(draw.name),
                opponent: text(opponent?.nation), country: text(opponent?.nationISO, 3) });
        }
    }
    if (!recognized || result.size > 32) throw new Error("Incomplete BJK Cup series coverage.");
    return [...result.values()];
}

function parseSide(side) {
    const players = (side.sidePlayer || []).flatMap(({ player }) => {
        const name = text(player?._admin_name || player?.person?._admin_name);
        return name ? [{ name, country: text(player.person?.country?.ISOcode, 3),
            surname: text(player.person?.lastName), id: text(player.id, 36) }] : [];
    });
    return { players, sets: new Map((side.sideSets || []).map(set => [set.setNumber, set])) };
}

export function parseBjkcTie(data, event, year) {
    const tie = data?.data?.tie;
    const date = day(tie?.endDate || tie?.startDate);
    if (tie?.id !== event.id || !Array.isArray(tie.matches) || tie.matches.length > 10 || !date.startsWith(`${year}-`)) {
        throw new Error("Unrecognized BJK Cup tie details.");
    }
    const key = text(tie._name);
    if (!key) throw new Error("The BJK Cup tie is missing its edition key.");
    const matches = [];
    for (const match of tie.matches) {
        if (!match.winnerSideId) continue;
        if (!uuid.test(match.id) || !Array.isArray(match.sides) || match.sides.length !== 2) throw new Error("Invalid BJK Cup match.");
        const winner = match.sides.findIndex(side => side.id === match.winnerSideId);
        const sides = match.sides.map(parseSide);
        const arg = sides.findIndex(side => side.players.some(player => player.country === "ARG"));
        if (winner < 0 || arg < 0 || !sides[arg].players.length || !sides[1 - arg].players.length) {
            throw new Error("A completed BJK Cup match is missing its sides.");
        }
        const sets = [...sides[arg].sets].sort(([a], [b]) => a - b).flatMap(([number, left]) => {
            const right = sides[1 - arg].sets.get(number);
            if (![left?.setScore, right?.setScore].every(value => Number.isInteger(value) && value >= 0 && value <= 99)) return [];
            const a = left.setScore, b = right.setScore;
            const tb = a === 7 && b === 6 ? right.setTieBreakScore : a === 6 && b === 7 ? left.setTieBreakScore : null;
            return [`${a}-${b}${Number.isInteger(tb) ? `(${tb})` : ""}`];
        });
        matches.push({ id: match.id, order: Number(match.orderInRound) || 999,
            date: day(match.dateStartLocal), started: text(match.actualStartDate, 32), score: sets.join(" "),
            status: text(match.resultStatusDesc, 40), players: sides[arg].players, opponents: sides[1 - arg].players,
            result: winner === arg ? "W" : "L" });
    }
    return { ...event, key, date, surface: text(tie.surfaceFriendlyName, 30) || "Clay",
        venueCountry: text(tie.venue?.country?.ISOcode, 3), matches: matches.sort((a, b) => a.order - b.order || a.id.localeCompare(b.id)) };
}

async function newSinglesResults(db, year, additions) {
    if (!additions.length) return [];
    // A season can already have results in the accepted CSV before the first live snapshot.
    const { results } = await db.prepare(`SELECT json_extract(payload_json,'$.tournamentId') AS tournament,
        json_extract(payload_json,'$.matchId') AS id FROM wtarg_matches
        WHERE source='bjkc' AND discipline='S' AND played_on>=? AND played_on<?`)
        .bind(`${year}-01-01`, `${Number(year) + 1}-01-01`).all();
    const known = new Set(results.map(row => `${row.tournament}:${row.id}`.toLowerCase()));
    return additions.filter(({ tie, match }) => !known.has(`${tie.key}:${match.id}`.toLowerCase()))
        .map(({ tie, match }) => {
            const won = match.result === "W";
            const arg = match.players[0].name, opponent = match.opponents[0].name;
            const score = won ? match.score : match.score.replace(/(\d+)-(\d+)/g, "$2-$1");
            const result = [won ? arg : opponent, "def.", won ? opponent : arg, score, match.status].filter(Boolean).join(" ");
            return { action: "bjkc-result", key: tie.key, year, match_id: match.id,
                text: `Argentina vs ${tie.opponent || tie.country} (${match.date || tie.date}) — ${result}` };
        });
}

async function requestJson(fetcher, path) {
    const response = await fetcher(new URL(path, ORIGIN), { headers: { Accept: "application/json" },
        redirect: "error", signal: AbortSignal.timeout(15000) });
    if (!response.ok || !response.headers.get("content-type")?.includes("json")) throw new Error("BJK Cup data was unavailable.");
    const content = await response.text();
    if (content.length > 1500000) throw new Error("BJK Cup response exceeded its size limit.");
    return JSON.parse(content);
}

export async function scheduledBjkcSource(env, { now = Date.now(), fetcher = fetch } = {}) {
    const db = env.ENTRY_LISTS_DB;
    if (!db || env.WTARG_BJKC_SOURCE_ENABLED !== "true") return;
    const today = madrid.format(now);
    if (!["04", "11"].includes(today.slice(5, 7))) return;
    if (await db.prepare("SELECT 1 FROM wta_snapshots WHERE kind='wtarg:admin_lock' AND scope='global'").first()) return;
    const state = await db.prepare("SELECT job_json,next_refresh_at,lease_until,last_success_at FROM wta_refresh_state " +
        "WHERE kind=? AND scope='global'").bind(JOB).first();
    if (state?.last_success_at === today || state?.next_refresh_at > now || state?.lease_until > now) return;
    const token = crypto.randomUUID();
    const lease = await db.prepare(`INSERT INTO wta_refresh_state(kind,scope,lease_until,lease_token) VALUES(?,'global',?,?)
        ON CONFLICT(kind,scope) DO UPDATE SET lease_until=excluded.lease_until,lease_token=excluded.lease_token
        WHERE lease_until<=? AND next_refresh_at<=? AND last_success_at IS NOT ? RETURNING job_json`)
        .bind(JOB, now + 45000, token, now, now, today).first();
    if (!lease) return;
    const year = today.slice(0, 4), previous = lease.job_json && JSON.parse(lease.job_json);
    let job = previous?.day === today ? previous : null, error = null, finished = false;
    const statements = [];
    try {
        if (!job) {
            const series = await requestJson(fetcher, `wcotDrawsModeled/bjkc/${year}`);
            job = { day: today, remaining: argentinaTies(series), ties: [] };
        } else if (job.remaining.length) {
            const event = job.remaining[0];
            const tie = parseBjkcTie(await requestJson(fetcher, `tieCentre/${event.id}`), event, year);
            job = { ...job, remaining: job.remaining.slice(1), ties: [...job.ties, tie] };
        }
        if (!job.remaining.length) {
            const saved = await db.prepare("SELECT payload_json FROM wta_snapshots WHERE kind=? AND scope=?")
                .bind(KIND, year).first("payload_json");
            const ties = new Map((saved ? JSON.parse(saved) : []).map(tie => [tie.id, tie]));
            const additions = [];
            for (const tie of job.ties) if (tie.matches.length) {
                const matches = new Map((ties.get(tie.id)?.matches || []).map(match => [match.id, match]));
                for (const match of tie.matches) {
                    if (!matches.has(match.id) && match.players.length === 1 && match.opponents.length === 1) {
                        additions.push({ tie, match });
                    }
                    matches.set(match.id, match);
                }
                ties.set(tie.id, { ...tie, matches: [...matches.values()].sort((a, b) => a.order - b.order || a.id.localeCompare(b.id)) });
            }
            const payload = JSON.stringify([...ties.values()]);
            if (ties.size && payload !== saved) {
                const growth = storageCharge(Math.max(0, payloadBytes(payload) - payloadBytes(saved || "")));
                const capacity = await requireWtargStorage(db, env, growth);
                const guard = "EXISTS(SELECT 1 FROM wta_refresh_state WHERE kind=? AND scope='global' AND lease_token=?)";
                const events = await newSinglesResults(db, year, additions);
                const email = sourceEmail(env, `bjkc-${now}-results`, "WTARG Billie Jean King Cup results",
                    events, now, guard, [JOB, token]);
                statements.push(db.prepare(`INSERT INTO wta_snapshots(kind,scope,payload_json,fetched_at)
                    SELECT ?,?,?,? WHERE ${guard}
                    ON CONFLICT(kind,scope) DO UPDATE SET payload_json=excluded.payload_json,fetched_at=excluded.fetched_at`)
                    .bind(KIND, year, payload, iso(now), JOB, token));
                if (email && capacity.projectedBytes + storageCharge(email.bytes) <= capacity.limitBytes) {
                    statements.push(email.statement);
                }
            }
            finished = true;
        }
    } catch (issue) {
        error = issue.message;
    }
    const finish = db.prepare(`UPDATE wta_refresh_state SET job_json=?,last_success_at=coalesce(?,last_success_at),
        error=?,next_refresh_at=?,lease_token=NULL,lease_until=0 WHERE kind=? AND scope='global' AND lease_token=?`)
        .bind(finished || !job ? null : JSON.stringify(job), finished ? today : null, error, error ? now + 2 * HOUR : 0, JOB, token);
    await db.batch([...statements, finish]);
}

export async function bjkcSourceResponse(env, headers) {
    const db = env.ENTRY_LISTS_DB;
    if (!db || env.WTARG_BJKC_SOURCE_ENABLED !== "true") return Response.json({ snapshot: null }, { headers });
    const { results } = await db.prepare("SELECT payload_json,fetched_at FROM wta_snapshots WHERE kind=? ORDER BY scope DESC LIMIT 50")
        .bind(KIND).all();
    const saved_at = results.map(row => row.fetched_at).sort().at(-1);
    const ties = results.flatMap(row => JSON.parse(row.payload_json));
    return Response.json({ snapshot: saved_at ? { schema_version: 1, saved_at, ties } : null }, { headers });
}
