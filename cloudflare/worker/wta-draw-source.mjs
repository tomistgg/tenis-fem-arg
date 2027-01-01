import { decodeHTML } from "entities";
import { addDays, slug } from "./entry-utils.mjs";
import { createSharedIO } from "./shared-io.mjs";
import { deferTournamentScan, tournamentScanDeferred } from "./tournament-scan.mjs";
import { payloadBytes, requireWtargStorage, storageCharge } from "./wtarg-storage.mjs";
import { drawAlert, drawLabels, drawScoreAlerts, sourceEmail } from "./update-email.mjs";
import { unitedCupDay, unitedCupDraw } from "./united-cup.mjs";
import { changedHistory, unitedCupHistoryEvents } from "./wtarg-live-history.mjs";

const TYPES = { LS: "MDS", RS: "QS", LD: "MDD" };
const KIND = "wtarg:wta_bracket";
const SCAN = "wtarg:wta_bracket_scan";
const DAY = 86400000;
export const WTA_DRAW_LOOKAHEAD_DAYS = 4;
const INTERVAL = 30 * 60000;
const MAX_HTML_BYTES = 3 * 1024 * 1024;
const madrid = new Intl.DateTimeFormat("en-CA", { timeZone: "Europe/Madrid",
    year: "numeric", month: "2-digit", day: "2-digit" });
const date = value => /^\d{4}-\d{2}-\d{2}$/.test(value) && Number.isFinite(Date.parse(value)) &&
    new Date(value).toISOString().slice(0, 10) === value;
const clean = value => decodeHTML(value.trim()).replace(/\s+/g, " ");

export const wtaDrawSourceEnabled = env => env.WTARG_WTA_DRAW_SOURCE_ENABLED === "true";

function displayName(label) {
    const name = clean(label);
    const parts = /^((?:\p{L}[.-]\s*)+)\s+(.+)$/u.exec(name);
    return parts ? `${parts[2]}, ${parts[1]}` : name;
}

function drawScore(winner, loser) {
    const sets = winner.sets.map((set, index) => {
        const other = loser.sets[index];
        const a = set?.games.trim(), b = other?.games.trim();
        if (!/^\d{1,2}$/.test(a) || !/^\d{1,2}$/.test(b)) return "";
        if (Number(a) >= 10 || Number(b) >= 10) return `${a}-${b}`;
        const tiebreak = (Number(a) > Number(b) ? other : set).tiebreak.trim();
        return a + b + (/^\d{1,2}$/.test(tiebreak) ? `(${tiebreak})` : "");
    }).filter(Boolean);
    return sets.join(" ");
}

function projectDraw(type, rounds) {
    const first = rounds[0]?.matches;
    if (!first?.length || first.length > 64) return null;
    // Qualifying ends with several winners. A 24-player draw has 12 matches followed by six.
    if (type !== "QS" && first.length !== 2 ** (rounds.length - 1)) return null;
    if (type === "QS" && !Number.isInteger(Math.log2(first.length)) &&
        !(rounds.length === 2 && [12, 24, 48].includes(first.length))) return null;
    const players = [], byes = [], qualifiers = [], matches = [], positions = new Map(), ids = new Set();
    for (const [index, round] of rounds.entries()) {
        if (!round || round.matches.length !== first.length / (2 ** index)) return null;
        for (const [slot, match] of round.matches.entries()) {
            // The matches API only lists qualifying finals as they are scheduled.
            if (type === "QS" && index > 0 && !match) continue;
            if (!match?.id || ids.has(match.id) || match.teams.length !== 2) return null;
            ids.add(match.id);
            const teams = match.teams.map(team => {
                const members = team.members.map(({ id, name, country }) => ({ id, name: displayName(name), country }));
                return { ...team, members, key: members.map(player => player.id).sort().join(":"),
                    name: members.map(player => player.name).join(" / ") };
            });
            if (teams.some(team => team.members.some(member => !member.name) ||
                team.members.length && team.members.length !== (type === "MDD" ? 2 : 1))) return null;
            if (index === 0) {
                for (const [side, team] of teams.entries()) {
                    const pos = slot * 2 + side + 1;
                    if (team.bye) byes.push(pos);
                    else if (team.key) {
                        if (positions.has(team.key)) return null;
                        positions.set(team.key, pos);
                        players.push({ pos, name: team.name, country: team.members[0].country, seed: clean(team.seed).replace(/[()]/g, ""),
                            entry: clean(team.entry).replace(/[()]/g, ""), ...(type === "MDD" ? { members: team.members } :
                                { wta_id: team.key }) });
                    } else if (team.placeholder) qualifiers.push(pos);
                    else return null;
                }
            }
            if (match.status !== "F") continue;
            const winner = teams.find(team => team.winner || team.members.some(member => member.id === match.winnerId));
            const loser = teams.find(team => team !== winner);
            if (!winner?.key || !loser?.key || !positions.has(winner.key) || !positions.has(loser.key)) continue;
            const score = drawScore(winner, loser);
            const status = match.result.trim().toUpperCase();
            if (!score && !["WO", "W/O"].includes(status)) continue;
            const winnerPos = positions.get(winner.key);
            const width = 2 ** (index + 1);
            if (winnerPos <= slot * width || winnerPos > (slot + 1) * width) return null;
            matches.push({ round: index + 1, match_num: slot, winner_pos: winnerPos,
                winner_name: winner.name, score: [score, status].filter(Boolean).join(" ") });
        }
    }
    if (!players.length) return null;
    return { players, byes, qualifiers, matches, draw_size: first.length * 2,
        round_labels: rounds.map(round => clean(round.label)), num_rounds: rounds.length,
        complete: matches.filter(match => match.round === rounds.length).length === rounds.at(-1).matches.length };
}

export async function parseWtaBrackets(response, event) {
    if (!response.ok || !response.headers.get("content-type")?.includes("text/html") ||
        Number(response.headers.get("content-length")) > MAX_HTML_BYTES || !response.body) return {};
    const sections = new Map();
    const identifier = new RegExp(`^js-match-0*${event.id}-${event.year}-((?:LS|RS|LD)\\d+)$`);
    let active = false, rounds, round, match, team, player, set, total = 0;
    const bounded = response.body.pipeThrough(new TransformStream({ transform(chunk, controller) {
        total += chunk.byteLength;
        if (total > MAX_HTML_BYTES) throw new Error("The WTA draw page exceeded its size limit.");
        controller.enqueue(chunk);
    } }));
    const rewriter = new HTMLRewriter()
        .on('[data-widget="tournament-draw/draw-controller"]', { element(node) {
            active = node.getAttribute("data-event-id") === event.id && node.getAttribute("data-event-year") === event.year;
            node.onEndTag(() => { active = false; });
        } })
        .on(".tournament-draw__tab[data-event-type]", { element(node) {
            const type = TYPES[node.getAttribute("data-event-type")];
            if (!active || !type || sections.has(type)) return;
            rounds = [];
            sections.set(type, rounds);
            node.onEndTag(() => { rounds = null; });
        } })
        .on(".js-round-container[data-round-index]", { element(node) {
            const index = Number(node.getAttribute("data-round-index"));
            if (!rounds || !Number.isInteger(index) || index !== rounds.length || index >= 7) return;
            round = { matches: [], label: "" };
            rounds.push(round);
            node.onEndTag(() => { round = null; });
        } })
        .on(".tournament-draw__round-title", { text(chunk) { if (round) round.label += chunk.text; } })
        .on(".js-match-status", { element(node) {
            if (!round || round.matches.length >= 64) return;
            const id = (node.getAttribute("class") || "").split(/\s+/).map(value => identifier.exec(value)?.[1]).find(Boolean);
            if (!id) return;
            match = { id, teams: [], status: node.getAttribute("data-status"), winnerId: node.getAttribute("data-winner-id"), result: "" };
            round.matches.push(match);
            node.onEndTag(() => { match = null; });
        } })
        .on(".match-table__row", { element(node) {
            if (!match) return;
            team = { members: [], sets: [], seed: "", entry: "", bye: false, placeholder: false,
                winner: (node.getAttribute("class") || "").split(/\s+/).includes("is-winner") };
            match.teams.push(team);
            node.onEndTag(() => { team = null; });
        } })
        .on(".match-table__player[data-player-id]", { element(node) {
            const id = node.getAttribute("data-player-id");
            if (!team || !/^\d+$/.test(id)) return;
            player = { id, name: "", country: "" };
            team.members.push(player);
            node.onEndTag(() => { player = null; });
        } })
        .on(".match-table__player-fullname", { text(chunk) { if (player) player.name += chunk.text; } })
        .on(".match-table__player-flag img", { element(node) {
            const code = node.getAttribute("alt");
            if (player && /^[A-Z]{3}$/.test(code)) player.country = code;
        } })
        .on(".match-table__player-name--bye", { element() { if (team) team.bye = true; } })
        .on(".match-table__player-lname", { text(chunk) {
            if (team && /^(?:qualifier|qualifying|tbd|to be determined)$/i.test(clean(chunk.text))) team.placeholder = true;
        } })
        .on(".match-table__player-seed", { text(chunk) { if (team) team.seed += chunk.text; } })
        .on(".match-table__player-entry", { text(chunk) { if (team) team.entry += chunk.text; } })
        .on(".match-table__score-cell", { element(node) {
            const index = /\bjs-score-set-([1-5])[ab]\b/.exec(node.getAttribute("class") || "");
            if (!team || !index) return;
            set = { games: "", tiebreak: "", inTiebreak: false };
            team.sets[Number(index[1]) - 1] = set;
            node.onEndTag(() => { set = null; });
        }, text(chunk) { if (set && !set.inTiebreak) set.games += chunk.text; } })
        .on(".match-table__tie-break", { element(node) {
            if (!set) return;
            set.inTiebreak = true;
            node.onEndTag(() => { if (set) set.inTiebreak = false; });
        }, text(chunk) { if (set) set.tiebreak += chunk.text; } })
        .on(".match-table__result-status", { text(chunk) { if (match) match.result += chunk.text; } });
    const parsed = rewriter.transform(new Response(bounded));
    await parsed.body.pipeTo(new WritableStream({ write() {} }));
    return Object.fromEntries([...sections].flatMap(([type, value]) => {
        const draw = projectDraw(type, value);
        return draw ? [[type, draw]] : [];
    }));
}

function qualifyingTeam(row, side) {
    const id = String(row["PlayerID" + side] || "");
    const first = String(row["PlayerNameFirst" + side] || "").trim();
    const last = String(row["PlayerNameLast" + side] || "").trim();
    const country = row["PlayerCountry" + side];
    if (!/^[1-9]\d*$/.test(id) || !first || !last || !/^[A-Z]{3}$/.test(country)) return null;
    return {
        members: [{ id, name: `${last}, ${first}`, country }],
        seed: String(row["Seed" + side] || ""),
        entry: String(row["EntryType" + side] || "").toUpperCase(),
        sets: [1, 2, 3].map(set => ({ games: String(row[`ScoreSet${set}${side}`] ?? ""),
            tiebreak: String(row[`ScoreTbSet${set}`] ?? "") })),
    };
}

// The matches feed can publish the opening pairs before the draw page contains a bracket.
// WTA numbers the two qualifying rounds from RS016 and RS008 for a 24-player field.
function qualifyingFromMatches(data, event) {
    const { tournament, matches } = data;
    const id = Number(event.tournamentGroup.id), year = Number(event.year);
    if (Number(tournament?.tournamentGroup?.id) !== id || Number(tournament.year) !== year ||
        tournament.startDate !== event.startDate) return null;
    const qualifying = matches.filter(row => row.DrawMatchType === "S" && row.DrawLevelType === "Q");
    const opening = qualifying.filter(row => [1, 11].includes(Number(row.RoundID)));
    const final = qualifying.filter(row => [2, 12].includes(Number(row.RoundID)));
    if (![4, 8, 12, 16, 24, 32].includes(opening.length) || qualifying.length !== opening.length + final.length ||
        final.length > opening.length / 2) return null;

    const base = 2 ** Math.ceil(Math.log2(opening.length));
    const rounds = [
        { label: "Round 1", matches: new Array(opening.length) },
        { label: "Round 2", matches: new Array(opening.length / 2) },
    ];
    for (const [index, rows] of [opening, final].entries()) {
        const start = base / 2 ** index;
        const slots = rounds[index].matches;
        for (const row of rows) {
            const node = /^RS(\d{3})$/.exec(row.MatchID);
            if (!node || Number(row.EventID) !== id || Number(row.EventYear) !== year) return null;
            const slot = Number(node[1]) - start;
            if (slot < 0 || slot >= slots.length || slots[slot]) return null;
            const teams = ["A", "B"].map(side => qualifyingTeam(row, side));
            if (teams.includes(null)) return null;
            const winner = String(row.Winner);
            const side = ["2", "4", "6"].includes(winner) ? 0 : ["3", "5", "7"].includes(winner) ? 1 : -1;
            const result = /def/i.test(row.ScoreString) ? "DEF" : ["4", "5"].includes(winner) ? "RET" :
                ["6", "7"].includes(winner) ? "W/O" : "";
            slots[slot] = { id: row.MatchID, teams, status: row.MatchState, winnerId: teams[side]?.members[0].id, result };
        }
    }
    const draw = projectDraw("QS", rounds);
    return draw && { ...draw, source: "matches" };
}

async function fetchBrackets(fetcher, path, id, year) {
    try {
        const response = await fetcher(`https://www.wtatennis.com${path}/draws/`, {
            redirect: "manual", headers: { Accept: "text/html" }, signal: AbortSignal.timeout(15000), cache: "no-store",
        });
        if (!response.ok) return { draws: {}, reason: `WTA returned HTTP ${response.status}` };
        const draws = await parseWtaBrackets(response, { id, year });
        return { draws, reason: "WTA returned no valid bracket for this draw" };
    } catch (error) {
        const reason = error.name === "TimeoutError" ? "The draw request timed out" : "The draw request or parsing failed";
        return { draws: {}, reason };
    }
}

function refreshFailures(saved, draws, today, stamp, reason, alerts) {
    const failures = {};
    if (today < saved.start_date || today > saved.end_date) return failures;
    for (const type of Object.values(TYPES)) {
        const previous = saved.draws[type];
        if (draws[type] || previous?.complete || (type !== "MDS" && !previous?.players?.length)) continue;
        // The next scheduled poll is the retry. A successful refresh ends this failure sequence.
        const prior = saved.refresh_failures?.[type];
        failures[type] = { last: stamp, alerted: prior?.alerted || null };
        if (!prior || prior.alerted) continue;
        failures[type].alerted = stamp;
        alerts.push({ action: "wta-draw-failure", key: saved.key, type, observed_at: stamp,
            text: `Could not refresh ${saved.name} (${saved.start_date}). ${drawLabels[type]} failed after retry. ${reason}.` });
    }
    return failures;
}

export async function scheduledWtaDrawSource(env, { now = Date.now(), fetcher = fetch } = {}) {
    const db = env.ENTRY_LISTS_DB;
    if (!db || !wtaDrawSourceEnabled(env)) return;
    if (await db.prepare("SELECT 1 FROM wta_snapshots WHERE kind='wtarg:admin_lock' AND scope='global'").first()) return;
    const calendar = await db.prepare(`SELECT kind,fetched_at FROM wta_snapshots
        WHERE kind IN ('calendar_source','wtarg:calendar_previous') AND scope='global' ORDER BY kind LIMIT 1`).first();
    if (!calendar) return;
    const scanScope = `${calendar.kind}:${calendar.fetched_at}`;
    if (await tournamentScanDeferred(db, SCAN, scanScope, now)) return;
    const today = madrid.format(now);
    const slot = Math.floor(now / INTERVAL) * INTERVAL;
    const eligible = await db.prepare(`SELECT t.value AS event FROM wta_snapshots c, json_each(c.payload_json,'$.items') t
        LEFT JOIN wta_snapshots d ON d.kind=? AND d.scope=printf('%s:%s',json_extract(t.value,'$.tournamentGroup.id'),json_extract(t.value,'$.year'))
        WHERE c.kind=? AND c.scope='global' AND c.fetched_at=?
        AND json_extract(t.value,'$.startDate')<=? AND json_extract(t.value,'$.endDate')>=?
        AND (CAST(json_extract(t.value,'$.tournamentGroup.id') AS TEXT)!='2084' OR json_extract(t.value,'$.endDate')>=?)
        AND CAST(json_extract(t.value,'$.tournamentGroup.id') AS TEXT) NOT IN ('903','904','905')
        AND lower(json_extract(t.value,'$.level')) NOT IN ('finals','wta finals')
        AND NOT EXISTS(SELECT 1 FROM json_each(t.value,'$.tournamentGroup.metadata.cancelledSeasons')
            WHERE instr(CAST(value AS TEXT), CAST(json_extract(t.value,'$.year') AS TEXT))>0)
        AND (d.fetched_at IS NULL OR d.fetched_at<?)
        AND (d.payload_json IS NULL OR json_extract(d.payload_json,'$.complete') IS NOT 1)
        ORDER BY d.fetched_at LIMIT 1`).bind(KIND, calendar.kind, calendar.fetched_at, addDays(today, WTA_DRAW_LOOKAHEAD_DAYS),
        addDays(today, -1), unitedCupDay(now), new Date(slot).toISOString()).first("event");
    if (!eligible) {
        await deferTournamentScan(db, SCAN, scanScope, now, slot + INTERVAL);
        return;
    }
    const item = JSON.parse(eligible);
    const id = String(item.tournamentGroup.id), year = String(item.year), start = item.startDate, end = item.endDate;
    const name = (item.city || item.tournamentGroup.name).trim();
    const path = `/tournaments/${id}/${slug(item.tournamentGroup.name)}/${year}`;
    if (!date(start) || !date(end) || !/^\d{1,10}$/.test(id) || !/^\d{4}$/.test(year) ||
        !/^\/tournaments\/\d+\/[a-z\d-]+\/\d{4}$/.test(path) || /finals/i.test(item.level) ||
        String(item.tournamentGroup.metadata?.cancelledSeasons || "").split(/\D+/).includes(year)) return;
    const country = item.countryCode || /,\s*([A-Z]{3})$/.exec(item.title)?.[1] || item.country || "";
    // Keep the private source through the next Tuesday export. The public draw
    // catalogue independently stops showing the event after its last live day.
    const key = `${id}:${year}`, fetchedAt = new Date(now).toISOString(), expires = Date.parse(end) + 9 * DAY;
    const initial = { key: `https://www.wtatennis.com${path}/player-list`, name: id === "2084" ? "United Cup" : `${item.level} ${name}`,
        level: item.level, surface: item.surface || "",
        country: /^[A-Z]{3}$/.test(country) ? country : "", start_date: start, end_date: end, draws: {} };
    const row = await db.prepare(`INSERT INTO wta_snapshots(kind,scope,payload_json,fetched_at,expires_at) VALUES (?,?,?,?,?)
        ON CONFLICT(kind,scope) DO UPDATE SET fetched_at=excluded.fetched_at WHERE fetched_at<? RETURNING payload_json`)
        .bind(KIND, key, JSON.stringify(initial), fetchedAt, expires, new Date(slot).toISOString()).first("payload_json");
    if (!row) return;
    const saved = JSON.parse(row);
    if (id === "2084") {
        const draw = await unitedCupDraw(fetcher, initial, saved.draws.MDS, now);
        if (!draw) return;
        const payload = JSON.stringify({ ...initial, grouped: true, draws: { MDS: draw }, saved_at: fetchedAt,
            complete: draw.extra.some(([label, , , score, live]) => label === "Final" && score && !live) });
        const [history] = await changedHistory(db, unitedCupHistoryEvents(initial, draw));
        const growth = storageCharge(Math.max(0, payloadBytes(payload) - payloadBytes(row)), 1);
        await requireWtargStorage(db, env, growth + (history?.charge || 0));
        const save = db.prepare("UPDATE wta_snapshots SET payload_json=?,expires_at=? WHERE kind=? AND scope=? AND fetched_at=?")
            .bind(payload, expires, KIND, key, fetchedAt);
        if (!history) {
            await save.run();
            return;
        }
        // The draw and both players' history must describe the same refresh.
        const record = db.prepare(`INSERT INTO wta_snapshots(kind,scope,payload_json,fetched_at)
            SELECT ?,?,?,? WHERE EXISTS (
                SELECT 1 FROM wta_snapshots WHERE kind=? AND scope=? AND fetched_at=? AND payload_json=?)
            ON CONFLICT(kind,scope) DO UPDATE SET payload_json=excluded.payload_json,fetched_at=excluded.fetched_at
            WHERE wta_snapshots.fetched_at<=excluded.fetched_at AND wta_snapshots.payload_json<>excluded.payload_json`)
            .bind(history.kind, history.scope, history.serialized, fetchedAt, KIND, key, fetchedAt, payload);
        await db.batch([save, record]);
        return;
    }
    const { draws, reason } = await fetchBrackets(fetcher, path, id, year);
    const previous = saved.draws.QS;
    const needsQualifying = previous ? previous.source === "matches" && !previous.complete : today < start;
    if (!draws.QS && needsQualifying) {
        const io = createSharedIO(db, { now: () => now, fetch: fetcher });
        const data = await io.fetchJSON(`/api/tennis/tournaments/${id}/${year}/matches`, {}, { saveSource: false })
            .catch(() => null);
        const qualifying = data && qualifyingFromMatches(data, item);
        if (qualifying) draws.QS = qualifying;
    }
    const first_seen_at = saved.first_seen_at || {};
    const alerts = [];
    const failures = refreshFailures(saved, draws, today, fetchedAt, reason, alerts);
    for (const [type, draw] of Object.entries(draws)) {
        if (!Object.hasOwn(saved.draws, type)) {
            first_seen_at[type] = fetchedAt;
            alerts.push(drawAlert(initial.key, initial.name, start, type));
        }
        if (draw.matches.length >= (saved.draws[type]?.matches.length || 0)) {
            alerts.push(...drawScoreAlerts(initial.key, initial.name, type, draw.matches, saved.draws[type]?.matches));
            saved.draws[type] = draw;
        }
    }
    const refreshed = Object.keys(draws).length > 0;
    if (!refreshed && !Object.keys(failures).length) return;
    // Keep checking for newly published draw types until the edition ends.
    const complete = (Object.keys(saved.draws).length === Object.keys(TYPES).length || end < today) &&
        Object.values(saved.draws).every(draw => draw.complete);
    const payload = JSON.stringify({ ...initial, draws: saved.draws, complete,
        saved_at: refreshed ? fetchedAt : saved.saved_at, first_seen_at,
        ...(Object.keys(failures).length && { refresh_failures: failures }) });
    const email = sourceEmail(env, `wta-${now}-draw-${id}-${year}`, "WTARG WTA draws", alerts, now,
        "EXISTS(SELECT 1 FROM wta_snapshots WHERE kind=? AND scope=? AND fetched_at=? AND payload_json=?)",
        [KIND, key, fetchedAt, payload]);
    const growth = Math.max(0, payloadBytes(payload) - payloadBytes(row)) + (email?.bytes || 0);
    await requireWtargStorage(db, env, storageCharge(growth, email ? 2 : 1));
    const save = db.prepare("UPDATE wta_snapshots SET payload_json=?,expires_at=? WHERE kind=? AND scope=? AND fetched_at=?")
        .bind(payload, expires, KIND, key, fetchedAt);
    await db.batch(email ? [save, email.statement] : [save]);
}

export async function readWtaBrackets(db, key, start, end) {
    const { results } = key
        ? await db.prepare("SELECT payload_json FROM wta_snapshots WHERE kind=? AND scope=?").bind(KIND, key).all()
        : await db.prepare("SELECT payload_json FROM wta_snapshots WHERE kind=? LIMIT 36").bind(KIND).all();
    return results.map(row => JSON.parse(row.payload_json)).filter(row => row.saved_at &&
        row.start_date <= end && row.end_date >= start);
}
