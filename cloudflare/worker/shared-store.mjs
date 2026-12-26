import { createSharedJob, advanceSharedJob } from "./shared-collector.mjs";
import { mergeCalendar } from "./shared-models.mjs";
import { CALENDAR_TTL, createSharedIO } from "./shared-io.mjs";
import { calendarDue, nextRankingAttempt, rankingDue } from "./wta-schedule.mjs";
import { DEFAULT_WTARG_STORAGE_LIMIT, storageCharge, WTARG_RECOVERY_RESERVE } from "./wtarg-storage.mjs";
import { changedHistory, LIVE_HISTORY, wtaHistoryEvents } from "./wtarg-live-history.mjs";
import { updateWtaCalendarChanges } from "./wta-calendar-changes.mjs";
import { calendarAlerts, countryFlagAlerts, matchAlerts, sourceEmail } from "./update-email.mjs";
import { RANKING_WEEK, readPublishedRankingWeek, readRankingWeek } from "./wta-ranking-weeks.mjs";
import { addDays } from "./entry-utils.mjs";

const DAY = 86400000;
const COOLDOWN = 120000;
const LEASE = 90000;
const JOB_LIFETIME = 900000;
const BACKOFF = 15000;
const MAX_FORM_JOBS = 4;
const ARG_RANKING_WEEK = "wtarg:arg_ranking_week";
const encoder = new TextEncoder();
const iso = value => new Date(value).toISOString();
const today = value => iso(value).slice(0, 10);
const stateKey = route => [route.kind, route.scope];

function jsonText(value) {
    const text = JSON.stringify(value);
    if (encoder.encode(text).length > 1900000) throw new Error("Shared data exceeds the D1 row limit.");
    return text;
}

export function getSharedRoute(pathname) {
    if (pathname === "/wtarg/v1/arg-ranking-weeks") return { kind: "players", scope: "global", view: "arg_ranking_weeks", refresh: false };
    if (pathname === "/data/rankings") return { kind: "players", scope: "global", view: "rankings_public", refresh: false };
    if (pathname === "/data/rankings/weeks") return { kind: "players", scope: "global", view: "ranking_weeks", refresh: false };
    const ranking = /^\/data\/rankings\/(\d{4}-\d{2}-\d{2})$/.exec(pathname);
    if (ranking && Number.isFinite(Date.parse(ranking[1])) && today(Date.parse(ranking[1])) === ranking[1]) {
        return { kind: "players", scope: ranking[1], view: RANKING_WEEK, refresh: false };
    }
    if (pathname === "/data/wta-calendar") {
        return { kind: "calendar", scope: "global", view: "calendar_source", refresh: false };
    }
    const form = /^\/data\/players\/([1-9]\d{0,9})\/form(\/refresh)?$/.exec(pathname);
    if (form) return { kind: "player_form", scope: form[1], view: "player_form", refresh: !!form[2] };
    const match = /^\/data\/(players|calendar|results|draws|champions)(\/refresh)?$/.exec(pathname);
    if (!match) return null;
    return { kind: ["results", "draws", "champions"].includes(match[1]) ? "matches" : match[1],
        scope: "global", view: match[1], refresh: !!match[2] };
}

const snapshotRow = (db, kind, scope = "global") => db.prepare(
    "SELECT * FROM wta_snapshots WHERE kind = ? AND scope = ?").bind(kind, scope).first();
const readState = (db, route) => db.prepare(
    "SELECT * FROM wta_refresh_state WHERE kind = ? AND scope = ?").bind(...stateKey(route)).first();

async function readPlayers(db) {
    const [metadata, ranking, names, rows, titles] = await Promise.all([
        snapshotRow(db, "players", "metadata"), snapshotRow(db, "rankings_public"), snapshotRow(db, "player_names"),
        db.prepare("SELECT profile_json FROM wta_players").all(),
        db.prepare("SELECT champion_id, title_json FROM wta_titles ORDER BY end_date, " +
            "json_extract(title_json, '$.start_date'), tournament_id").all(),
    ]);
    if (!metadata) return null;
    const { snapshot_date: date, previous_ranks: previousRanks } = JSON.parse(metadata.payload_json);
    const current = previousRanks && ranking ? JSON.parse(ranking.payload_json) : null;
    const ranked = new Map(current?.date === date ? current.rows.map(row => [String(row.id), row]) : []);
    const cutoff = new Date(date + "T00:00:00Z");
    const cutoffMonth = cutoff.getUTCMonth();
    cutoff.setUTCFullYear(cutoff.getUTCFullYear() - 2);
    if (cutoff.getUTCMonth() !== cutoffMonth) cutoff.setUTCDate(0);
    const summaries = new Map();
    for (const row of titles.results) {
        const title = JSON.parse(row.title_json);
        const summary = summaries.get(row.champion_id) || { count: 0, ids: [], tour: null, wta125: null };
        if (["WTA 125", "125K"].includes(title.category)) summary.wta125 = title;
        else { summary.count++; summary.ids.push(String(title.tournament_id) + ":" + title.year); summary.tour = title; }
        summaries.set(row.champion_id, summary);
    }
    const players = rows.results.map(row => {
        const player = JSON.parse(row.profile_json);
        const rank = ranked.get(String(player.id));
        return rank ? { ...player, rank: rank.rank, points: rank.points, previous_rank: previousRanks[player.id] ?? null,
            last_rank: rank.rank, last_rank_date: date } : player;
    })
        .filter(player => player.last_rank_date >= today(cutoff.getTime())).map(player => {
            const title = summaries.get(String(player.id));
            return { ...player, previous_rank: player.rank === null ? null : player.previous_rank,
                tour_title_count: title?.count || 0, tour_title_ids: title?.ids || [],
                latest_title: title?.tour || title?.wta125 || null };
        }).sort((a, b) => (a.rank ?? Infinity) - (b.rank ?? Infinity) || a.name.toLowerCase().localeCompare(b.name.toLowerCase()));
    return { snapshot_date: date, players, player_names: names ? JSON.parse(names.payload_json) : { by_wta_id: {}, by_name: {} } };
}

async function readChampions(db, state) {
    const [metadata, records, refresh] = await Promise.all([
        snapshotRow(db, "champions", "metadata"),
        db.prepare("SELECT title_json FROM wta_titles ORDER BY end_date, json_extract(title_json, '$.start_date'), tournament_id").all(),
        state,
    ]);
    if (!metadata && !records.results.length) return null;
    const champions = records.results.map(row => JSON.parse(row.title_json));
    return { ...(metadata ? JSON.parse(metadata.payload_json) : {}),
        ...(refresh?.last_success_at ? { updated_at: refresh.last_success_at } : {}),
        champion_count: champions.length, champions };
}

function activeMatchSnapshot(kind, payload, now) {
    if (kind === "results") return { ...payload,
        matches: payload.matches.filter(match => Date.parse(match.completed_at) >= now - DAY && Date.parse(match.completed_at) <= now) };
    return { ...payload, tournaments: payload.tournaments.filter(tournament =>
        tournament.start_date.slice(0, 10) <= today(now) && tournament.end_date.slice(0, 10) >= today(now)) };
}

async function readSnapshot(db, route, now = Date.now(), state = null) {
    if (route.view === RANKING_WEEK) return readPublishedRankingWeek(db, route.scope);
    if (route.view === "players") return readPlayers(db);
    if (route.view === "champions") return readChampions(db, state);
    if (route.view === "ranking_weeks") {
        const { results } = await db.prepare("SELECT scope FROM wta_snapshots WHERE kind=? ORDER BY scope DESC")
            .bind(RANKING_WEEK).all();
        return { dates: results.map(row => row.scope) };
    }
    if (route.view === "arg_ranking_weeks") {
        const { results } = await db.prepare(`SELECT json_extract(r.value,'$.id') AS id,
            min(s.scope) AS first, max(s.scope) AS last, max(json_extract(r.value,'$.name')) AS name,
            max(json_extract(r.value,'$.dob')) AS dob FROM wta_snapshots s,json_each(s.payload_json,'$.rows') r
            WHERE s.kind=? GROUP BY id`).bind(ARG_RANKING_WEEK).all();
        return { players: results };
    }
    const row = await snapshotRow(db, route.view, route.scope);
    if (!row || row.expires_at !== null && row.expires_at <= now) return null;
    const payload = JSON.parse(row.payload_json);
    if (route.view === "calendar_source") return Date.parse(row.fetched_at) + CALENDAR_TTL > now
        ? { ...payload, fetched_at: row.fetched_at } : null;
    if (route.view === "results" || route.view === "draws") {
        const checkedAt = (await state)?.last_success_at || row.fetched_at;
        const active = activeMatchSnapshot(route.view, payload, now);
        if (route.view === "results") {
            if (Date.parse(checkedAt) + DAY <= now) return null;
            return { ...active, updated_at: checkedAt, window_start: iso(Date.parse(checkedAt) - DAY) };
        }
        if (!active.tournaments.length && Date.parse(checkedAt) + 300000 <= now) return null;
        return { ...active, updated_at: checkedAt };
    }
    return payload;
}

async function publicState(db, route, now = Date.now()) {
    const state = readState(db, route);
    const [row, snapshot] = await Promise.all([state, readSnapshot(db, route, now, state)]);
    const job = row?.job_json && row.job_expires_at > now ? JSON.parse(row.job_json) : null;
    return { snapshot, refreshing: !!job || (row?.lease_until || 0) > now,
        next_refresh_at: row?.next_refresh_at || 0, progress: job?.progress || "", error: row?.error || null };
}

function snapshotStatement(db, route, token, kind, scope, payload, fetchedAt, expiresAt = null, renew = false) {
    return db.prepare("INSERT INTO wta_snapshots (kind, scope, payload_json, fetched_at, expires_at) " +
        "SELECT ?, ?, ?, ?, ? WHERE EXISTS (SELECT 1 FROM wta_refresh_state WHERE kind = ? AND scope = ? AND lease_token = ?) " +
        "ON CONFLICT(kind, scope) DO UPDATE SET payload_json = excluded.payload_json, fetched_at = excluded.fetched_at, expires_at = excluded.expires_at " +
        "WHERE wta_snapshots.payload_json IS NOT excluded.payload_json OR wta_snapshots.expires_at IS NOT excluded.expires_at OR ?")
        .bind(kind, scope, jsonText(payload), fetchedAt, expiresAt, ...stateKey(route), token, Number(renew));
}

async function singlesArchiveUpdates(db, route, token, events, recoveredHistory, fetchedAt, now, alerts) {
    const active = events.map(({ tournament, matches }) => ({
        scope: `${tournament.tournamentGroup.id}:${tournament.year}`, tournament,
        finals: matches.filter(match => match.MatchState === "F" && match.MatchID && match.PlayerIDA && match.PlayerIDB),
    })).filter(event => event.finals.length);
    const updates = await changedHistory(db, [...wtaHistoryEvents(events), ...recoveredHistory]);
    if (!active.length && !updates.length) return [];
    const existing = active.length ? await db.prepare("SELECT scope, payload_json FROM wta_snapshots " +
        "WHERE kind = 'wta_singles_archive' AND scope IN (SELECT value FROM json_each(?))")
        .bind(JSON.stringify(active.map(event => event.scope))).all() : { results: [] };
    const archives = new Map(existing.results.map(row => [row.scope, row.payload_json]));
    for (const { scope, tournament, finals } of active) {
        const old = archives.get(scope);
        const merged = new Map((old ? JSON.parse(old).matches : []).map(match => [match.MatchID, match]));
        for (const match of finals) merged.set(match.MatchID, match);
        const payload = { tournament, matches: [...merged.values()].sort((a, b) => String(a.MatchID).localeCompare(String(b.MatchID))) };
        const json = jsonText(payload);
        if (json !== old) updates.push({ kind: "wta_singles_archive", scope, payload,
            charge: storageCharge(encoder.encode(json).length) });
    }
    if (!updates.length) return [];
    const measurement = await db.prepare("SELECT 1 AS archive_storage_probe").run();
    const bytes = measurement.meta?.size_after;
    const growth = updates.reduce((total, update) => total + update.charge, 0);
    if (!Number.isSafeInteger(bytes) || bytes < 1 || bytes + growth + WTARG_RECOVERY_RESERVE > DEFAULT_WTARG_STORAGE_LIMIT) {
        return [];
    }
    alerts.push(...matchAlerts(updates.flatMap(update => update.added || []), now));
    return updates.map(({ kind, scope, payload }) => snapshotStatement(db, route, token, kind, scope, payload,
        kind === LIVE_HISTORY ? iso(now) : fetchedAt));
}

function playerUpdates(previous, rankings, rankingDate, previousDate, nameIndex, previousPublicRanks) {
    const ranked = new Map(rankings.map(row => [String(row.id), row]));
    const profiles = new Map(previous.map(profile => [String(profile.id), profile]));
    for (const row of rankings) if (!profiles.has(String(row.id))) profiles.set(String(row.id), { id: String(row.id),
        name: row.name, display_name: nameIndex.by_wta_id?.[row.id] || row.name, aliases: [row.name],
        country: row.country || "", dob: row.dob || "", rank: null, previous_rank: null, points: 0,
        last_rank: row.rank, last_rank_date: rankingDate, best_rank: null, best_rank_year: null });
    return [...profiles.values()].map(old => {
        const row = ranked.get(String(old.id));
        const name = row?.name || old.name;
        const advanced = previousDate < rankingDate;
        const best = row && old.best_rank && row.rank <= old.best_rank ? row.rank : old.best_rank;
        const profile = { ...old, name, display_name: nameIndex.by_wta_id?.[old.id] ||
            (old.display_name && old.display_name !== old.name ? old.display_name : name),
            aliases: [...new Set([...(old.aliases || []), old.name, name].filter(Boolean))],
            country: row?.country || old.country || "", dob: row?.dob || old.dob || "",
            best_rank: best ?? null, best_rank_year: row && old.best_rank && row.rank <= old.best_rank
                ? Number(rankingDate.slice(0, 4)) : old.best_rank_year ?? null };
        // The published week supplies changing rank fields for active players.
        if (previousPublicRanks && row) return profile;
        const priorRank = previousPublicRanks?.get(String(old.id));
        return { ...profile, rank: row?.rank ?? null, points: row?.points ?? 0,
            previous_rank: previousPublicRanks ? null : advanced ? old.rank ?? null : old.previous_rank ?? null,
            last_rank: row?.rank ?? priorRank ?? old.last_rank,
            last_rank_date: row ? rankingDate : priorRank == null ? old.last_rank_date : previousDate };
    });
}

async function rankingAlert(env, current, saved, now, guard, bindings) {
    const flags = await countryFlagAlerts(env, current.rows, saved?.rows || [], `WTA rankings for ${current.date}`);
    if (saved?.date === current.date) {
        return sourceEmail(env, `wta-${now}-ranking-flags`, "WTARG WTA ranking flags", flags, now, guard, bindings);
    }
    const previousDate = addDays(current.date, -7);
    const previous = saved?.date === previousDate ? saved : await readRankingWeek(env, previousDate).catch(() => null);
    const byId = new Map((previous?.rows || []).map(row => [String(row.id), row]));
    const frozen = byId.size === current.rows.length && current.rows.every(row => {
        const old = byId.get(row.id);
        return old?.rank === row.rank && old.points === row.points;
    });
    const status = !previous ? "" : frozen ? "confirmed_frozen" : "confirmed_changed";
    const comparison = !previous ? "Previous week unavailable for comparison." : frozen
        ? `Rankings stayed frozen since ${previousDate}.` : `Rankings changed since ${previousDate}.`;
    const event = { action: "ranking", key: current.date, status,
        text: `WTA singles rankings accepted for ${current.date}. ${current.rows.length} players. ${comparison}` };
    // Allow one full collector interval for the matching Points Breakdown audit.
    const ready = env.WTARG_COLLECTION_ENABLED === "true" ? now + 2 * 3600000 : now;
    return sourceEmail(env, `wta-${current.date}-ranking`, "WTARG WTA singles rankings", [event, ...flags], ready, guard, bindings);
}

async function publishResult(env, route, token, result, job, now) {
    const db = env.ENTRY_LISTS_DB;
    const fetchedAt = job.started_at || iso(now);
    const statements = [], alerts = [];
    const add = (kind, scope, payload, expiry = null, renew = false) => statements.push(snapshotStatement(
        db, route, token, kind, scope, payload, fetchedAt, expiry, renew));
    if (route.kind === "calendar") {
        const [old, saved] = await Promise.all([snapshotRow(db, "calendar"), snapshotRow(db, "calendar_source")]);
        const fallback = saved || await snapshotRow(db, "wtarg:calendar_previous");
        const { history, records } = updateWtaCalendarChanges(
            fallback ? JSON.parse(fallback.payload_json) : null, result.calendar_source, now);
        const calendar = { ...result.calendar_source, changes: history };
        alerts.push(...calendarAlerts(records));
        add("calendar_source", "global", calendar, null, true);
        add("calendar", "global", mergeCalendar(old ? JSON.parse(old.payload_json) : null, calendar));
    } else if (route.kind === "players") {
        const [old, metadata, names, previousRanking] = await Promise.all([
            db.prepare("SELECT profile_json FROM wta_players").all(), snapshotRow(db, "players", "metadata"), snapshotRow(db, "player_names"),
            snapshotRow(db, "rankings_public"),
        ]);
        const previous = metadata ? JSON.parse(metadata.payload_json) : {};
        const previousDate = previous.snapshot_date || "";
        if (previousDate > result.ranking_date) throw new Error("Refusing an older WTA ranking week.");
        const savedRanks = previousRanking ? JSON.parse(previousRanking.payload_json) : null;
        const complete = result.rankings.length >= 1000 && result.rankings.some(row => row.rank === 1) &&
            result.rankings.every(row => row.dob) && (savedRanks?.date !== result.ranking_date ||
                result.rankings.length >= savedRanks.rows.length * 0.95);
        if (!complete && savedRanks) throw new Error("Refusing to replace a complete WTA ranking with a partial response.");
        const oldProfiles = old.results.map(row => JSON.parse(row.profile_json));
        const previousPublicRanks = complete ? new Map(previous.previous_ranks && savedRanks?.date === previousDate
            ? savedRanks.rows.map(row => [String(row.id), row.rank]) : []) : null;
        const nextMetadata = { snapshot_date: result.ranking_date, complete };
        if (complete) {
            const sameWeek = previousDate === result.ranking_date;
            const rankPairs = oldProfiles.map(player => [String(player.id), sameWeek ? player.previous_rank : previous.previous_ranks
                ? previousPublicRanks.get(String(player.id)) : player.rank]);
            nextMetadata.previous_ranks = sameWeek && previous.previous_ranks ? previous.previous_ranks :
                Object.fromEntries(rankPairs.filter(([, rank]) => Number.isInteger(rank)));
        }
        const profiles = playerUpdates(oldProfiles, result.rankings, result.ranking_date, previousDate,
            names ? JSON.parse(names.payload_json) : {}, previousPublicRanks);
        statements.push(db.prepare(
            "INSERT INTO wta_players (player_id, profile_json, updated_at) SELECT json_extract(value, '$.id'), value, ? FROM json_each(?) " +
            "WHERE EXISTS (SELECT 1 FROM wta_refresh_state WHERE kind = ? AND scope = ? AND lease_token = ?) " +
            "ON CONFLICT(player_id) DO UPDATE SET profile_json = excluded.profile_json, updated_at = excluded.updated_at " +
            "WHERE wta_players.profile_json IS NOT excluded.profile_json")
            .bind(fetchedAt, jsonText(profiles), ...stateKey(route), token));
        add("players", "metadata", nextMetadata, null, true);
        if (complete) {
            const current = { date: result.ranking_date, rows: result.rankings };
            const weeks = savedRanks && savedRanks.date < current.date ? [savedRanks, current] : [current];
            const { results } = await db.prepare("SELECT scope,payload_json FROM wta_snapshots WHERE kind=? " +
                "AND scope IN (SELECT value FROM json_each(?))").bind(RANKING_WEEK, JSON.stringify(weeks.map(week => week.date))).all();
            const saved = new Map(results.map(row => [row.scope, row.payload_json]));
            const changes = weeks.filter(week => saved.get(week.date) !== jsonText(week));
            if (changes.length) {
                const { meta } = await db.prepare("SELECT 1 AS ranking_archive_storage").run();
                const growth = changes.reduce((sum, week) => sum + storageCharge(encoder.encode(jsonText(week)).length), 0);
                if (Number.isSafeInteger(meta?.size_after) && meta.size_after > 0 &&
                    meta.size_after + growth + WTARG_RECOVERY_RESERVE <= DEFAULT_WTARG_STORAGE_LIMIT) {
                    for (const week of changes) {
                        add(RANKING_WEEK, week.date, week);
                        add(ARG_RANKING_WEEK, week.date, { rows: week.rows.filter(row => row.country === "ARG")
                            .map(({ id, name, dob }) => ({ id, name, dob })) });
                    }
                }
            }
            add("rankings_public", "global", current);
            const email = await rankingAlert(env, current, savedRanks, now,
                "EXISTS(SELECT 1 FROM wta_refresh_state WHERE kind=? AND scope=? AND lease_token=?)", [...stateKey(route), token]);
            if (email) statements.push(email.statement);
        }
        add("rankings", "singles:" + result.ranking_date, result.rankings.map(row =>
            ({ id: String(row.id), name: row.name, country: row.country || "-", rank: row.rank })), now + DAY);
    } else if (route.kind === "matches") {
        add("results", "global", { matches: result.results.matches });
        add("draws", "global", { date: result.draws.date, tournaments: result.draws.tournaments });
        statements.push(...await singlesArchiveUpdates(db, route, token, result.event_matches,
            result.recovered_history || [], fetchedAt, now, alerts));
        add("title_tracking", "global", result.title_tracking);
        for (const title of result.champions) statements.push(db.prepare(
            "INSERT INTO wta_titles (tournament_id, year, champion_id, end_date, title_json) SELECT ?, ?, ?, ?, ? " +
            "WHERE EXISTS (SELECT 1 FROM wta_refresh_state WHERE kind = ? AND scope = ? AND lease_token = ?) " +
            "ON CONFLICT(tournament_id, year) DO UPDATE SET champion_id = excluded.champion_id, end_date = excluded.end_date, " +
            "title_json = json_patch(wta_titles.title_json, excluded.title_json) " +
            "WHERE wta_titles.champion_id IS NOT excluded.champion_id OR wta_titles.end_date IS NOT excluded.end_date " +
            "OR wta_titles.title_json IS NOT json_patch(wta_titles.title_json, excluded.title_json)")
            .bind(String(title.tournament_id), title.year, String(title.champion.id), title.end_date,
                jsonText(title), ...stateKey(route), token));
        const previous = await snapshotRow(db, "champions", "metadata");
        const metadata = previous ? JSON.parse(previous.payload_json) : {};
        if (Array.isArray(metadata.missing_champions)) {
            const complete = new Set(result.champions.map(title => String(title.tournament_id) + ":" + title.year));
            metadata.missing_champions = metadata.missing_champions.filter(title => !complete.has(String(title.tournament_id) + ":" + title.year));
            metadata.missing_champion_count = metadata.missing_champions.length;
        }
        const latestTitleDate = result.champions.reduce((latest, title) => title.end_date > latest ? title.end_date : latest, "");
        if (latestTitleDate && (!metadata.through || latestTitleDate > metadata.through)) metadata.through = latestTitleDate;
        delete metadata.updated_at;
        add("champions", "metadata", metadata);
    } else add("player_form", route.scope, result, now + 300000);
    if (alerts.length) {
        const subject = route.kind === "calendar" ? "WTARG WTA calendar update" : "WTARG WTA match results";
        const email = sourceEmail(env, `wta-${now}-${route.kind}`, subject, alerts, now,
            "EXISTS(SELECT 1 FROM wta_refresh_state WHERE kind=? AND scope=? AND lease_token=?)", [...stateKey(route), token]);
        if (email) statements.push(email.statement);
    }
    statements.push(db.prepare("UPDATE wta_refresh_state SET next_refresh_at = max(next_refresh_at, ?), job_json = NULL, job_expires_at = 0, " +
        "lease_token = NULL, lease_until = 0, last_success_at = ?, error = NULL WHERE kind = ? AND scope = ? AND lease_token = ?")
        .bind(now + COOLDOWN, route.kind === "matches" ? fetchedAt : iso(now), ...stateKey(route), token));
    await db.batch(statements);
}

async function knownTitleEditions(db, editions) {
    if (!editions.length) return [];
    const { results } = await db.prepare(`SELECT t.tournament_id,t.year FROM json_each(?) e
        CROSS JOIN wta_titles t ON t.tournament_id=json_extract(e.value,'$[0]') AND t.year=json_extract(e.value,'$[1]')`)
        .bind(JSON.stringify(editions)).all();
    return results.map(title => `${title.tournament_id}:${title.year}`);
}

async function advanceRefresh(env, route, ioFactory, now = Date.now(), automatic = false) {
    const db = env.ENTRY_LISTS_DB;
    if (route.kind === "player_form" && !await db.prepare("SELECT player_id FROM wta_players WHERE player_id = ?")
        .bind(route.scope).first()) return { status: 404, state: { snapshot: null, refreshing: false,
        next_refresh_at: 0, progress: "", error: "This player is not in the saved WTA directory." } };
    await db.prepare("INSERT OR IGNORE INTO wta_refresh_state (kind, scope) VALUES (?, ?)").bind(...stateKey(route)).run();
    const token = crypto.randomUUID();
    const row = await db.prepare("UPDATE wta_refresh_state SET lease_token = ?, lease_until = ?, " +
        "next_refresh_at = CASE WHEN job_json IS NULL THEN max(next_refresh_at, ?) ELSE next_refresh_at END " +
        "WHERE kind = ? AND scope = ? AND lease_until <= ? AND (job_json IS NOT NULL OR next_refresh_at <= ?) " +
        "AND (kind != 'player_form' OR (job_json IS NOT NULL AND job_expires_at > ?) OR " +
        "(SELECT count(*) FROM wta_refresh_state WHERE kind = 'player_form' AND " +
        "(lease_until > ? OR (job_json IS NOT NULL AND job_expires_at > ?))) < ?) RETURNING *")
        .bind(token, now + LEASE, automatic && route.kind === "players" ? nextRankingAttempt(now) : 0,
            ...stateKey(route), now, now, now, now, now, MAX_FORM_JOBS).first();
    if (!row) {
        const state = await publicState(db, route);
        if (route.kind === "player_form" && !state.refreshing && state.next_refresh_at <= now) {
            return { status: 429, state: { ...state, next_refresh_at: now + BACKOFF,
                error: "Several player forms are updating. Please try again shortly." } };
        }
        return { state, failed: false };
    }
    try {
        let job = row.job_json && row.job_expires_at > now ? JSON.parse(row.job_json) : null;
        if (!job || (route.kind === "matches" && job.title_scan?.version !== 1)) {
            let titles = null;
            if (route.kind === "matches") {
                const tracking = await snapshotRow(db, "title_tracking");
                titles = { ...(tracking ? JSON.parse(tracking.payload_json) : { pending: [] }), known: [] };
            }
            job = createSharedJob(route.kind, route.scope, now, titles);
        }
        const collected = await advanceSharedJob(job, {
            ...ioFactory(db), knownTitleEditions: editions => knownTitleEditions(db, editions),
        });
        if (collected.done) await publishResult(env, route, token, collected.result, collected.job, Date.now());
        else await db.prepare("UPDATE wta_refresh_state SET job_json = ?, job_expires_at = ?, lease_token = NULL, lease_until = 0, " +
            "error = NULL WHERE kind = ? AND scope = ? AND lease_token = ?")
            .bind(jsonText(collected.job), Date.now() + JOB_LIFETIME, ...stateKey(route), token).run();
        return { state: await publicState(db, route), failed: false };
    } catch {
        await db.prepare("UPDATE wta_refresh_state SET job_json = NULL, job_expires_at = 0, lease_token = NULL, lease_until = 0, " +
            "next_refresh_at = max(next_refresh_at, ?), error = ? WHERE kind = ? AND scope = ? AND lease_token = ?")
            .bind(Date.now() + BACKOFF, "WTA could not be refreshed. The last saved data is still available.", ...stateKey(route), token).run();
        return { state: await publicState(db, route), failed: true };
    }
}

export async function sharedDataResponse(request, env, headers = {}, ioFactory = createSharedIO, ctx) {
    const json = (payload, status = 200) => Response.json(payload, { status, headers });
    const route = getSharedRoute(new URL(request.url).pathname);
    if (!route) return json({ error: "Unknown shared data endpoint." }, 404);
    if (request.method !== (route.refresh ? "POST" : "GET")) return json({ error: "Method not allowed." }, 405);
    if (!env.ENTRY_LISTS_DB) return json({ error: "Shared data storage is not configured." }, 503);
    try {
        if (route.view === RANKING_WEEK || route.view === "ranking_weeks" || route.view === "arg_ranking_weeks") {
            const { origin, pathname } = new URL(request.url);
            const key = new Request(origin + pathname);
            const cache = globalThis.caches?.default;
            const existing = await cache?.match(key).catch(() => undefined);
            if (existing) return new Response(existing.body, { headers: { ...headers, "Content-Type": "application/json" } });
            const snapshot = await readSnapshot(env.ENTRY_LISTS_DB, route);
            const response = json({ snapshot });
            if (cache && ctx && snapshot) ctx.waitUntil(cache.put(key, new Response(response.clone().body, {
                headers: { "Content-Type": "application/json", "Cache-Control": "public, max-age=60" },
            })).catch(() => {}));
            return response;
        }
        if (!route.refresh) return json(await publicState(env.ENTRY_LISTS_DB, route));
        const result = await advanceRefresh(env, route, ioFactory);
        const response = json(result.state, result.status || (result.failed ? 502 : result.state.refreshing ? 202 : 200));
        if (result.status === 429) response.headers.set("Retry-After", String(BACKOFF / 1000));
        return response;
    } catch {
        return json({ error: "Shared data storage is unavailable. Check the shared schema and baseline import." }, 503);
    }
}

export async function pruneSharedData(db, now = Date.now()) {
    const expired = await db.prepare("SELECT kind, scope, payload_json FROM wta_snapshots WHERE kind IN ('results', 'draws')").all();
    for (const row of expired.results) {
        const payload = activeMatchSnapshot(row.kind, JSON.parse(row.payload_json), now);
        if (payload && jsonText(payload) !== row.payload_json) await db.prepare(
            "UPDATE wta_snapshots SET payload_json = ? WHERE kind = ? AND scope = ? AND payload_json = ? " +
            "AND NOT EXISTS (SELECT 1 FROM wta_refresh_state WHERE kind = 'matches' AND scope = 'global' AND lease_until > ?)")
            .bind(jsonText(payload), row.kind, row.scope, row.payload_json, now).run();
    }
    await db.batch([
        db.prepare("DELETE FROM wta_snapshots WHERE expires_at IS NOT NULL AND expires_at <= ?").bind(now),
        db.prepare("UPDATE wta_refresh_state SET job_json = NULL, job_expires_at = 0, lease_token = NULL, lease_until = 0 " +
            "WHERE job_expires_at <= ? AND lease_until <= ? AND job_json IS NOT NULL " +
            "AND (kind <> 'itf_drawsheet_source' OR COALESCE(json_array_length(job_json,'$.attempts'),0)=0)").bind(now, now),
        db.prepare("DELETE FROM wta_refresh_state WHERE kind = 'player_form' AND job_json IS NULL AND lease_until <= ? " +
            "AND next_refresh_at <= ? AND NOT EXISTS (SELECT 1 FROM wta_snapshots WHERE kind = 'player_form' " +
            "AND wta_snapshots.scope = wta_refresh_state.scope)").bind(now, now),
        db.prepare("DELETE FROM wta_refresh_state WHERE kind = 'player_form' AND lease_until <= ? " +
            "AND NOT EXISTS (SELECT 1 FROM wta_players WHERE player_id = wta_refresh_state.scope)").bind(now),
    ]);
}

export async function scheduledSharedRefresh(env, ioFactory = createSharedIO) {
    if (!env.ENTRY_LISTS_DB) return false;
    const db = env.ENTRY_LISTS_DB;
    try {
        await pruneSharedData(db);
        const now = Date.now();
        const inflight = await db.prepare("SELECT kind, scope, job_expires_at FROM wta_refresh_state WHERE job_json IS NOT NULL " +
            "AND kind IN ('calendar', 'matches', 'players', 'player_form') " +
            "AND lease_until <= ? AND job_expires_at > ?").bind(now, now).all();
        // Job expiry is renewed after each stage; subtracting its lifetime gives the last stage's turn.
        const candidates = inflight.results.map(row => ({ route: { kind: row.kind, scope: row.scope,
            view: row.kind === "matches" ? "results" : row.kind }, nextRefresh: row.job_expires_at - JOB_LIFETIME }));
        for (const [kind, view, snapshotKind, scope, interval] of [
            ["calendar", "calendar", "calendar_source", "global", 0],
            ["matches", "results", "results", "global", 300000],
            ["players", "players", "players", "metadata", 0],
        ]) {
            const route = { kind, scope: "global", view };
            const [saved, gate] = await Promise.all([snapshotRow(db, snapshotKind, scope), readState(db, route)]);
            const ranking = kind === "players" && saved ? JSON.parse(saved.payload_json) : null;
            const sourceDate = ranking?.complete === false ? "" : ranking?.snapshot_date || "";
            const due = kind === "players"
                ? rankingDue(now, createSharedJob("players", "global", now).ranking_date, sourceDate, saved?.fetched_at)
                : kind === "calendar" ? calendarDue(now, saved?.fetched_at)
                    : !saved || now - Date.parse(gate?.last_success_at || saved.fetched_at) >= interval;
            if (due && (gate?.lease_until || 0) <= now && (gate?.next_refresh_at || 0) <= now &&
                !candidates.some(candidate => candidate.route.kind === kind && candidate.route.scope === "global")) {
                candidates.push({ route, nextRefresh: gate?.next_refresh_at || 0 });
            }
        }
        candidates.sort((a, b) => a.nextRefresh - b.nextRefresh);
        if (candidates.length) {
            await advanceRefresh(env, candidates[0].route, ioFactory, now, true);
            return true;
        }
    } catch {
        console.error("Shared data refresh is unavailable; check the shared schema and baseline import.");
    }
    return false;
}
