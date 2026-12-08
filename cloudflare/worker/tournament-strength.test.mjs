import assert from "node:assert/strict";
import test from "node:test";
import { calculateTournamentStrength } from "./tournament-strength.mjs";

const week = "2026-11-02";
const names = Array.from({ length: 22 }, (_, index) => `Player ${index + 1}`);
const edition = { name: "Example", level: "WTA 125", startDate: week };
const match = (draw, a, b) => ({ DrawMatchType: "S", DrawLevelType: draw, MatchState: "F",
    PlayerNameLastA: a, PlayerNameLastB: b });

test("a main draw needs the verified names, including a late replacement", () => {
    const roster = [...names.slice(0, -1), "Late replacement"];
    const matches = names.filter((_, position) => position % 2 === 0)
        .map((name, index) => match("M", name, names[index * 2 + 1]));
    const args = { edition, draw: "MD", today: "2026-11-04", officialRoster: roster, entries: null,
        rankingWeeks: { [week]: roster.map((name, index) => ({ name, rank: index + 1 })) } };
    assert.equal(calculateTournamentStrength({ ...args, matches: matches.slice(0, -1) }).status, "pending");
    const final = { ...match("M", names[0], names[1]), RoundID: "F" };
    assert.equal(calculateTournamentStrength({ ...args, matches: [...matches, final] }).status, "pending");
    matches[matches.length - 1] = match("M", names.at(-2), roster.at(-1));
    assert.equal(calculateTournamentStrength({ ...args, matches }).status, "pending", "the final must be recorded");
    const complete = calculateTournamentStrength({ ...args, matches: [...matches, final] });
    assert.equal(complete.status, "complete");
    assert.equal(complete.playerCount, 22);
    assert.equal(complete.wtn_gm, null, "missing edition entries cannot become a published WTN score");
});

test("qualifying uses the prior ranking and retains the current missing-WTN rule", () => {
    const args = { edition, draw: "Q", matches: [match("Q", "Ana Pérez", "Bea Dos")],
        officialRoster: ["Ana Pérez", "Bea Dos"], entries: [{ type: "QUAL", name: "Ana Perez", wtn: 10 }],
        rankingWeeks: { "2026-10-26": [{ name: "Ana Perez", rank: 100 }], [week]: [{ name: "Ana Perez", rank: 10 }] } };
    assert.equal(calculateTournamentStrength({ ...args, today: week }).status, "pending");
    const score = calculateTournamentStrength({ ...args, today: "2026-11-03" });
    assert.equal(score.rankingWeek, "2026-10-26");
    assert.deepEqual(score.rankings, [100, 2000]);
    assert.equal(score.wtnPlayerCount, 1);
    assert.equal(score.wtn_hm, 10);
    assert.equal(score.wtn_gm, 17.3);
});
