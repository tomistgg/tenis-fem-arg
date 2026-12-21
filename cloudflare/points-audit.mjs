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
context._rtgsPrepareArchive(archive);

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
    breakdowns.set(player.key, breakdown);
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
for (const player of archive.players) {
    const current = breakdowns.get(player.key) ?? context._rtgsComputeBreakdown(player.key, cutoff);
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
    differences, unlinked, deductions: newlyDeducted, confirmed }));
