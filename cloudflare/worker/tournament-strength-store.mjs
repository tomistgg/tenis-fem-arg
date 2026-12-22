import { addDays, monday } from "./entry-utils.mjs";
import { eligibleTournament } from "./shared-models.mjs";
import { createSharedIO } from "./shared-io.mjs";
import { calculateTournamentStrength, verifiedResultRoster } from "./tournament-strength.mjs";
import { RANKING_WEEK, readRankingWeek } from "./wta-ranking-weeks.mjs";
import { readWtaBrackets } from "./wta-draw-source.mjs";

export const STRENGTH_CRON = "7,22,37,52 * * * *";
const KIND = "wtarg:ranking_strength";
const LOOKBACK = 14;
const RETRY = 12 * 60 * 60 * 1000;
const madrid = new Intl.DateTimeFormat("en-CA", { timeZone: "Europe/Madrid",
    year: "numeric", month: "2-digit", day: "2-digit" });
const regionGroups = {
    "North America": "USA CAN MEX",
    "Central America": "CRC PAN",
    Caribbean: "DOM PUR JAM CUB",
    "South America": "ARG BRA CHI COL PER ECU URU VEN PAR BOL",
    Europe: "GBR FRA GER ESP ITA NED BEL SUI AUT CZE POL ROU HUN SVK CRO SRB SLO BUL GRE POR SWE NOR DEN FIN IRL RUS UKR BLR LTU LAT EST LUX MON MNE BIH MKD ALB GEO ARM CYP MLT ISR TUR",
    Asia: "CHN JPN KOR TPE HKG THA IND UZB KAZ MAS SGP SIN INA PHI VIE MYA",
    "Middle East": "UAE QAT KSA BRN KUW OMA",
    Oceania: "AUS NZL",
    Africa: "ANG RSA MAR TUN EGY NGR KEN",
};
const regions = new Map(Object.entries(regionGroups).flatMap(([region, codes]) => codes.split(" ").map(code => [code, region])));

export const rankingStrengthEnabled = env => env.WTARG_RANKING_STRENGTH_ENABLED === "true";

async function dueDraw(db, today, now) {
    return db.prepare(`WITH draws(code) AS (VALUES ('MD'),('Q')), editions AS (
        SELECT e.value AS event, json_extract(e.value,'$.year') AS year,
            json_extract(e.value,'$.tournamentGroup.id') AS id,
            json_extract(e.value,'$.startDate') AS starts,
            json_extract(e.value,'$.endDate') AS ends, json_extract(e.value,'$.level') AS level
        FROM wta_snapshots c, json_each(c.payload_json,'$.items') e
        WHERE c.kind='calendar_source' AND c.scope='global' AND ends>=? AND ends<?
    ), jobs AS (
        SELECT editions.*, draws.code AS draw, printf('%s:%s:%s:%s:%s',year,id,starts,level,draws.code) AS scope
        FROM editions CROSS JOIN draws
        WHERE level IN ('WTA 125','WTA 250','WTA 500','WTA 1000','Grand Slam','Finals','WTA Finals')
            AND (draws.code='MD' OR level NOT IN ('Finals','WTA Finals')) AND CAST(id AS TEXT)!='2084'
    ) SELECT jobs.event, jobs.draw, jobs.scope FROM jobs
    LEFT JOIN wta_snapshots score ON score.kind=? AND score.scope=jobs.scope
    LEFT JOIN wta_refresh_state lease ON lease.kind=? AND lease.scope=jobs.scope
    WHERE score.scope IS NULL AND coalesce(lease.next_refresh_at,0)<=?
        AND NOT EXISTS(SELECT 1 FROM wta_snapshots WHERE kind='wtarg:admin_lock' AND scope='global')
    ORDER BY jobs.ends DESC, jobs.scope LIMIT 1`).bind(addDays(today, -LOOKBACK), today, KIND, KIND, now).first();
}

async function rankingForDraw(env, start, draw, getWeek) {
    const deadline = monday(draw === "Q" ? addDays(start, -1) : start);
    const week = await env.ENTRY_LISTS_DB.prepare(`SELECT week FROM (
        SELECT scope AS week FROM wta_snapshots WHERE kind=? AND scope<=? ORDER BY scope DESC LIMIT 1
    ) UNION ALL SELECT week FROM (
        SELECT week_date AS week FROM wtarg_ranking_weeks WHERE series='wta_singles' AND week_date<=?
        ORDER BY week_date DESC LIMIT 1
    ) UNION ALL SELECT json_extract(payload_json,'$.date') AS week FROM wta_snapshots
        WHERE kind='rankings_public' AND scope='global' AND json_extract(payload_json,'$.date')<=?
        ORDER BY week DESC LIMIT 1`).bind(RANKING_WEEK, deadline, deadline, deadline).first("week");
    return getWeek(env, week || deadline);
}

export async function scheduledRankingStrength(env, { now = Date.now(), getWeek = readRankingWeek,
    ioFactory = createSharedIO } = {}) {
    if (!rankingStrengthEnabled(env) || !env.ENTRY_LISTS_DB) return false;
    const db = env.ENTRY_LISTS_DB;
    const today = madrid.format(now);
    const job = await dueDraw(db, today, now);
    if (!job) return false;
    const reserved = await db.prepare(`INSERT INTO wta_refresh_state(kind,scope,next_refresh_at) VALUES(?,?,?)
        ON CONFLICT(kind,scope) DO UPDATE SET next_refresh_at=excluded.next_refresh_at
        WHERE wta_refresh_state.next_refresh_at<=? RETURNING scope`).bind(KIND, job.scope, now + RETRY, now).first();
    if (!reserved) return false;

    const item = JSON.parse(job.event);
    if (!eligibleTournament(item) || !/^[1-9]\d{0,9}$/.test(String(item.tournamentGroup.id)) ||
        /^UNITED CUP$/i.test(item.tournamentGroup.name.trim())) return false;
    const { year, level, city, startDate, endDate, surface } = item;
    const id = String(item.tournamentGroup.id), country = item.countryCode || item.country || "";
    const scope = `${id}:${year}`;
    const edition = { id, name: item.tournamentGroup.name, city, level, startDate, endDate, surface, country,
        region: regions.get(country.toUpperCase()) || country, year: String(year), drawSize: item.singlesDrawSize };
    const [cached, brackets] = await Promise.all([
        db.prepare("SELECT payload_json FROM wta_snapshots WHERE kind='wta_singles_archive' AND scope=?").bind(scope).first("payload_json"),
        readWtaBrackets(db, scope, startDate, endDate),
    ]);
    const bracket = brackets.find(item => item.start_date === startDate)?.draws?.[job.draw === "Q" ? "QS" : "MDS"];
    const archive = cached ? JSON.parse(cached) : null;
    let matches = archive?.tournament?.startDate === startDate ? archive.matches : [];
    let players = verifiedResultRoster(edition, job.draw, matches, bracket);
    // Verify against the full official response if the shared archive lacks sufficient evidence.
    if (!players) {
        const fresh = await ioFactory(db).fetchJSON(`/api/tennis/tournaments/${id}/${year}/matches`);
        if (fresh.tournament?.startDate && fresh.tournament.startDate.slice(0, 10) !== startDate) return false;
        matches = fresh.matches;
        if (!Array.isArray(matches) || matches.length > 1024) return false;
        players = verifiedResultRoster(edition, job.draw, matches, bracket);
    }
    if (!players) return false;

    const ranking = await rankingForDraw(env, startDate, job.draw, getWeek);
    if (!ranking?.rows?.length) return false;
    const score = calculateTournamentStrength({ edition, draw: job.draw, today, matches, verifiedPlayers: players,
        rankingWeeks: { [ranking.date]: ranking.rows } });
    if (score.status !== "complete") return false;
    const payload = { ...edition, draw: job.draw, gm: score.gm, hm: score.hm, playerCount: score.playerCount,
        rankings: score.rankings, rankingWeek: score.rankingWeek, verifiedRoster: true };
    const saved = await db.prepare(`INSERT INTO wta_snapshots(kind,scope,payload_json,fetched_at)
        SELECT ?,?,?,? WHERE NOT EXISTS(SELECT 1 FROM wta_snapshots WHERE kind='wtarg:admin_lock' AND scope='global')
        ON CONFLICT(kind,scope) DO NOTHING`).bind(KIND, job.scope, JSON.stringify(payload), new Date(now).toISOString()).run();
    return saved.meta.changes === 1;
}

export async function rankingStrengthResponse(db, year, headers) {
    const rows = await db.prepare(`SELECT json_group_array(json(payload_json)) AS rows FROM (
        SELECT payload_json FROM wta_snapshots WHERE kind=? AND scope>=? AND scope<? ORDER BY scope
    )`).bind(KIND, `${year}:`, `${year};`).first("rows");
    return new Response(`{"snapshot":{"rows":${rows || "[]"}}}`, {
        headers: { ...headers, "Content-Type": "application/json" },
    });
}
