import { readFileSync } from 'node:fs';
import vm from 'node:vm';

const { archive, data, cutoff, previous, rankings, commitmentCandidates = {}, previousRankings = {} }
    = JSON.parse(readFileSync(0, 'utf8'));
const previousStart = new Date(`${previous}T00:00:00Z`);
previousStart.setUTCDate(previousStart.getUTCDate() - 55 * 7);
const previousCovered = previous < cutoff && archive.coverage.from <= previousStart.toISOString().slice(0, 10);
const context = vm.createContext({
    window: { WTARG_DATA: data },
    document: { addEventListener() {} },
    pointsDistribution: data.pointsDistribution,
    itfDrawSizes: data.itfDrawSizes,
    wtaDrawSizes: data.wtaDrawSizes,
});
vm.runInContext(readFileSync(new URL('../web/js/tabs/roadtogs.js', import.meta.url), 'utf8'), context);
// Compare the rule-based calculation with the WTA totals before validating the reviewed awards.
context._rtgsPrepareArchive(archive, {applyRankingNotes: false});

const byWtaId = new Map();
for (const player of archive.players) {
    for (const id of player.wtaIds) {
        byWtaId.set(id, byWtaId.has(id) ? null : player);
    }
}

function deductions(breakdown) {
    const records = [];
    for (const row of [...breakdown.countable, ...breakdown.nonCountable]) {
        const event = row.archiveEvent.key;
        const tournament = row.displayName || row.tournament;
        if (row.pointsExclusion && row.excludedPoints > 0) {
            records.push({ event, tournament, reason: row.pointsExclusion, removed: row.excludedPoints });
        }
        if (row.roundPointsDeduction) {
            const { reason, points } = row.roundPointsDeduction;
            records.push({ event, tournament, reason, removed: points });
        }
        if (row.commitmentZero) {
            const reason = row.bestMainWalkover ? 'Withdrawal before first match'
                : row.roundDisplay === 'DNP' ? 'Missed tournament' : row.roundDisplay;
            records.push({ event, tournament, reason, removed: null });
        }
    }
    return records;
}

const keyOf = ({ event, reason, removed }) => JSON.stringify([event, reason, removed]);
const differences = [], unlinked = [], newlyDeducted = [], confirmed = [];
const breakdowns = new Map();
for (const ranking of rankings) {
    const player = byWtaId.get(ranking.id);
    if (!player) {
        unlinked.push(ranking);
        continue;
    }
    let breakdown = context._rtgsComputeBreakdown(player.key, cutoff);
    const proposals = commitmentCandidates[ranking.id] || [];
    if (proposals.length && breakdown.totalPoints > ranking.points && previousRankings[ranking.id] != null) {
        const prior = context._rtgsComputeBreakdown(player.key, previous).totalPoints - previousRankings[ranking.id];
        const zeros = player.commitmentZeros;
        const shortfalls = player.commitment500Zeros;
        function apply({ event, shortfall }) {
            if (shortfall) player.commitment500Zeros = { ...shortfalls, [event]: shortfall };
            else player.commitmentZeros = [...(zeros || []), event];
        }
        const applicable = proposals.filter(candidate => {
            try {
                apply(candidate);
                const proposed = context._rtgsComputeBreakdown(player.key, cutoff);
                return proposed.totalPoints < breakdown.totalPoints && proposed.totalPoints - ranking.points === prior;
            } finally {
                player.commitmentZeros = zeros;
                player.commitment500Zeros = shortfalls;
            }
        });
        if (applicable.length === 1) {
            const [candidate] = applicable;
            apply(candidate);
            confirmed.push({ ...candidate, player: player.key, event: archive.events[candidate.event].key });
            breakdown = context._rtgsComputeBreakdown(player.key, cutoff);
        }
    }
    breakdowns.set(player, breakdown);
    const points = breakdown.totalPoints;
    if (points !== ranking.points) {
        const prior = previousRankings[ranking.id];
        const previousDifference = previousCovered && prior != null
            ? context._rtgsComputeBreakdown(player.key, previous).totalPoints - prior : null;
        differences.push({
            ...ranking, breakdown: points, difference: points - ranking.points, previous_difference: previousDifference,
        });
    }
}

function reviewedNote(note, breakdown, official) {
    if (note?.events?.length !== 1 || note.projectionPoints?.length !== 1) return null;
    const [event] = note.events;
    const [award] = note.projectionPoints;
    const rows = [...breakdown.countable, ...breakdown.nonCountable];
    const result = rows.find(row => row.archiveEvent?.key === event);
    if (!result || result.points === award) return null;
    const revised = context._rtgsSelectCountable(rows.map(row => row === result ? { ...row, points: award } : row));
    if (revised.totalPoints !== official) return null;
    const output = { ...note, difference: official - breakdown.totalPoints };
    const replacement = revised.countable.find(row =>
        row.archiveEvent?.key !== event && !breakdown.countable.includes(row));
    if (award === 0 && replacement?.points) {
        const name = (replacement.displayName || replacement.tournament).trim();
        const points = replacement.points;
        output.text += ` That would bring in ${name} for ${points} ${points === 1 ? 'point' : 'points'}.`;
        output.textEs += ` En ese caso, contaría ${name} con ${points} ${points === 1 ? 'punto' : 'puntos'}.`;
    }
    return output;
}

function rankingNotes() {
    const notes = {};
    const qualifiers = new Map();
    const official = new Map(rankings.map(row => [byWtaId.get(row.id), row.points]));
    for (const [player, breakdown] of breakdowns) {
        for (const row of breakdown.countable) {
            if (row.category !== 'W50' || !row.itfQualifier) continue;
            const key = row.archiveEvent.key;
            if (!qualifiers.has(key)) qualifiers.set(key, []);
            const eligible = row.playedQualWins === 2 && row.bestQualResult === 'W' && row.points >= 2;
            const note = eligible && reviewedNote({ events: [key], projectionPoints: [row.points - 1] },
                breakdown, official.get(player));
            qualifiers.get(key).push({ player, row, note });
        }
    }
    for (const [event, group] of qualifiers) {
        // A single discrepancy can have several causes. Require the same gap across the counted qualifiers.
        if (group.length < 3 || !group.every(({ note }) => note?.difference === -1)) continue;
        for (const { player, row } of group) {
            if (player.rankingNote || notes[player.key]) continue;
            const name = row.tournament;
            notes[player.key] = {
                difference: -1, events: [event], projectionPoints: [row.points - 1],
                text: `She won both qualifying matches at ${name}. The rules award 2 points for qualifying. `
                    + 'The WTA totals suggest a 1-point award for each qualifier whose result counted.',
                textEs: `Ganó los dos partidos de clasificación en ${name}. El reglamento otorga 2 puntos por `
                    + 'superar la clasificación. El ranking sugiere que la WTA asignó 1 punto a cada clasificada '
                    + 'cuyo resultado contó.',
            };
        }
    }
    for (const ranking of differences) {
        const player = byWtaId.get(ranking.id);
        const note = reviewedNote(player.rankingNote, breakdowns.get(player), ranking.points);
        if (note) notes[player.key] = note;
    }
    return notes;
}

for (const player of archive.players) {
    const current = breakdowns.get(player) ?? context._rtgsComputeBreakdown(player.key, cutoff);
    const candidate = deductions(current);
    if (!candidate.length) continue;
    const seen = new Map();
    for (const row of deductions(context._rtgsComputeBreakdown(player.key, previous))) {
        const key = keyOf(row);
        seen.set(key, (seen.get(key) ?? 0) + 1);
    }
    for (const row of candidate) {
        const key = keyOf(row);
        const count = seen.get(key) ?? 0;
        if (count > 0) {
            seen.set(key, count - 1);
        } else {
            newlyDeducted.push({ player: player.name, ...row });
        }
    }
}
process.stdout.write(JSON.stringify({ cutoff, compared: rankings.length - unlinked.length,
    differences, unlinked, deductions: newlyDeducted, confirmed, rankingNotes: rankingNotes() }));
