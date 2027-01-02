from datetime import date

from cloudflare.points_commitments import commitment_candidates, new_commitment_lists
from generate_run_report import render_email_markdown


def _sources(level="WTA 1000"):
    edition = {"start": "2027-02-08", "end": "2027-02-14", "level": level, "name": "Doha"}
    calendar = {"1003:2027": edition}
    rankings = {"2027-01-11": {str(rank): (rank, 1000 - rank) for rank in range(1, 100)}}
    model = {"wta_id": "1003", "year": 2027, "level": level, "verified": {"main": True},
             "dates": {"main": "2027-01-11"}, "main": [{"id": str(i)} for i in range(10, 41)],
             "qualifying": [{"id": "4"}]}
    return calendar, rankings, model


def test_entry_alert_uses_deadline_cutoff_and_preserves_it_after_withdrawals():
    calendar, rankings, model = _sources()
    today = date(2027, 1, 18)
    assert new_commitment_lists([{**model, "verified": {}}], rankings, today, calendar, {}) == {}
    lists = new_commitment_lists([model], rankings, today, calendar, {})
    assert lists["1003:2027"]["cutoff"] == 32
    revision = {**model, "main": [{"id": str(i)} for i in range(11, 42)]}
    lists = new_commitment_lists([revision], rankings, today, calendar, lists)
    assert lists["1003:2027"]["cutoff"] == 32
    assert new_commitment_lists([], rankings, date(2027, 2, 8), calendar, lists) == lists
    archive = {"events": [], "matches": [], "players": []}
    birthdays = {"3": date(2010, 3, 5), "5": date(1998, 3, 5)}
    alerts = commitment_candidates(lists, rankings, birthdays, archive, calendar, today)
    assert "1003:2027:4" not in alerts  # Published qualifying roster.
    assert "1003:2027:3" not in alerts  # Age eligibility.
    assert "1003:2027:42" not in alerts  # Outside the inferred cutoff.
    assert alerts["1003:2027:10"]["rank"] == 10  # A withdrawal from a previously observed list.
    assert alerts["1003:2027:5"]["event"] is None  # The prospective alert has no scoring row.
    report = render_email_markdown({"points_commitment_notices": [{**alerts["1003:2027:5"], "player": "Example"}]})
    assert "Possible WTA commitment penalties" in report
    assert "Example" in report and "estimated cutoff No. 32" in report


def test_wta_500_does_not_send_a_zero_warning_when_other_opportunities_cover_the_quota():
    calendar, rankings, model = _sources("WTA 500")
    calendar["555:2027"] = {**calendar["1003:2027"], "start": "2027-10-04", "end": "2027-10-10"}
    today = date(2027, 1, 18)
    lists = new_commitment_lists([model], rankings, today, calendar, {})
    archive = {"events": [], "matches": [], "players": []}
    assert commitment_candidates(lists, rankings, {}, archive, calendar, today) == {}
    alerts = commitment_candidates(lists, rankings, {}, archive, {"1003:2027": calendar["1003:2027"]}, today)
    assert "season shortfall" in alerts["1003:2027:5"]["reason"]


def test_slam_cutoff_uses_the_manual_pdfs_without_a_shared_entry_list():
    key = "901:2027"
    deadline = "2026-11-16"
    today = date(2027, 1, 2)
    event = {"start": "2027-01-17", "end": "2027-01-31", "level": "Grand Slam", "name": "Australian Open"}
    calendar = {key: event}
    rankings = {deadline: {
        "316959": (19, 2175), "327101": (46, 1153), "331330": (79, 895),
        "327367": (102, 772), "326678": (109, 699), "331102": (113, 690),
        "321179": (138, 548), "313169": (447, 127),
    }}
    old = {key: {**event, "deadline": deadline, "cutoff": 138, "roster": []}}
    archive = {"events": [], "matches": [], "players": []}
    assert commitment_candidates(old, rankings, {}, archive, calendar, today) == {}
    lists = new_commitment_lists([], rankings, today, {}, old)
    assert lists[key]["cutoff"] == 102
    assert lists[key]["deadline"] == deadline
    assert lists[key]["start"] == event["start"]
    assert lists[key]["source"].endswith("Womens-Singles.pdf")
    assert {"327367", "321179", "313169", "329081"} <= set(lists[key]["roster"])
    assert len(lists[key]["roster"]) == 239
    alerts = commitment_candidates(lists, rankings, {}, archive, calendar, today)
    assert {row["rank"] for row in alerts.values()} == {19, 46, 79}
    report = render_email_markdown({"points_commitment_notices": [{**alerts["901:2027:316959"], "player": "Example"}]})
    assert "main-draw direct-acceptance cutoff No. 102" in report
    assert "estimated cutoff" not in report

    stale = {"wta_id": "901", "year": 2027, "level": "Grand Slam", "verified": {"main": True},
             "dates": {"main": deadline}, "main": [{"id": str(i)} for i in range(1, 120)]}
    assert new_commitment_lists([stale], rankings, today, calendar, old) == lists
    assert new_commitment_lists([], rankings, date(2027, 1, 18), {}, lists) == lists

    updated = {
        **stale, "sources": {"qualifying": (
            "https://www.tennis.com.au/content/dam/tennisaustralia/documents/elite-player/"
            "ao27/entry-lists/Womens-Qualifying.pdf"
        )},
        "verified": {"qualifying": True}, "qualifyingAsOf": "2027-01-02",
        "qualifying": [{"id": str(i)} for i in range(1, 129)],
    }
    roster = new_commitment_lists([updated], rankings, date(2027, 1, 2), calendar, old)[key]["roster"]
    assert "1" in roster and "329081" not in roster
    assert "313169" in roster and len(roster) == 239
    with_main = {
        **updated, "sources": {**updated["sources"], "main": lists[key]["source"]},
        "verified": {"main": True, "qualifying": True}, "mainAsOf": "2027-01-03",
        "main": [{"id": str(i)} for i in range(500, 611)],
    }
    roster = new_commitment_lists([with_main], rankings, date(2027, 1, 3), calendar, old)[key]["roster"]
    assert "500" in roster and "313169" not in roster and len(roster) == 239
    updated["qualifying"].pop()
    assert new_commitment_lists([updated], rankings, date(2027, 1, 2), calendar, old) == lists
