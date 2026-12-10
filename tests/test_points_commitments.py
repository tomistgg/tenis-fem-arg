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
