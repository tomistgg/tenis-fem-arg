import assert from "node:assert/strict";
import test from "node:test";
import { calendarDue, nextRankingAttempt, rankingDue } from "./wta-schedule.mjs";

test("calendar collection uses Madrid time on both sides of daylight saving", () => {
    assert.equal(calendarDue(Date.parse("2026-03-28T08:59:00Z"), "2026-03-27T19:10:00Z"), false);
    assert.equal(calendarDue(Date.parse("2026-03-28T09:00:00Z"), "2026-03-27T19:10:00Z"), true);
    assert.equal(calendarDue(Date.parse("2026-03-29T07:59:00Z"), "2026-03-28T19:10:00Z"), false);
    assert.equal(calendarDue(Date.parse("2026-03-29T08:00:00Z"), "2026-03-28T19:10:00Z"), true);
});

test("weekly rankings wait for Monday at 10:00 and get one Thursday evening correction slot", () => {
    const week = "2026-11-09";
    const previous = "2026-11-02";
    assert.equal(rankingDue(Date.parse("2026-11-09T08:59:00Z"), week, previous), false);
    assert.equal(rankingDue(Date.parse("2026-11-09T09:00:00Z"), week, previous), true);
    assert.equal(rankingDue(Date.parse("2026-11-09T10:00:00Z"), week, week), false);
    assert.equal(rankingDue(Date.parse("2026-11-12T19:00:00Z"), week, week, "2026-11-09T09:02:00Z"), true);
    assert.equal(rankingDue(Date.parse("2026-11-12T19:45:00Z"), week, week, "2026-11-12T19:03:00Z"), false);
    assert.equal(nextRankingAttempt(Date.parse("2026-11-12T19:03:00Z")), Date.parse("2026-11-12T20:00:00Z"));
});
