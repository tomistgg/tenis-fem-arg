import json
from datetime import date

import pytest

from cloudflare.itf_history_reconciliation import (
    accepted_itf_matches,
    load_itf_history_targets,
    reconcile_itf_history,
    verify_itf_history_append,
)
from populate_data import itf_load_new


def test_report_distinguishes_archive_gaps_date_conflicts_and_unfinished_draws():
    def archived(event_id, match_id, draw, played):
        return {"matchType": "ITF", "tournamentId": event_id, "matchId": match_id, "draw": draw,
                "date": played, "result": "6-4 6-4", "tournamentName": "W15 Lima"}

    def observed(event_id, match_id, draw, played, score="6-4 6-4"):
        return {"MATCH_TYPE": "ITF", "TOURNAMENT_ID": event_id, "_matchId": match_id,
                "DRAW": draw, "DATE": played, "SCORE": score}

    def roster(event_id, draw, week, end, *, finished=False, players=None):
        return {"key": f"w-itf-per-2026-{event_id}", "event_id": event_id, "type": draw,
                "week_number": week, "start_date": "2026-12-07", "end_date": end,
                "finished": finished, "players": players or [], "complete": True}

    def read(path, params):
        if path.endswith("itf-schedule"):
            assert params == {"coverage": "1"}
            return {"coverage_since": "2026-12-07", "snapshot": {"rosters": [
                roster("12", "MDS", 2, "2026-12-20", players=[{"id": "800"}]),
                roster("12", "QS", 2, "2026-12-20", finished=True, players=[{"id": "800"}]),
                roster("13", "QS", 0, "2026-12-22", players=[{"id": "800"}]),
                roster("14", "QS", 0, "2026-12-20"),
            ]}}
        through = "2026-12-21T15:00:00.000Z"
        if params.get("after"):
            assert params["through"] == through
            return {"through": through, "next": None, "events": [
                {"scope": "2026-12-07:itf:12:M2", "rows": [observed("12", "200", "M", "2026-12-21")]},
            ]}
        return {"through": through, "next": "2026-12-14T12:00:00.000Z~2026-12-07:itf:12:Q2", "events": [
            {"scope": "2026-12-07:itf:12:Q2", "rows": [
                observed("12", "100", "Q", "2026-12-14"), observed("12", "102", "Q", "2026-12-15"),
            ]},
        ]}

    report = reconcile_itf_history(read, [
        archived("12", "100", "Q", "2026-12-13"), archived("15", "101", "Q", "2026-12-09"),
    ], date(2026, 12, 21))
    assert report["totals"] == {"archive_only": 1, "cloudflare_only": 2, "date_conflicts": 1,
                                "score_conflicts": 0, "matched": 1, "unfinished": 2}
    lima = next(row for row in report["draws"] if row["tournament_id"] == "15")
    assert lima["archive_only"] == ["101"]
    assert lima["finished"] is None
    qualifying = next(row for row in report["draws"] if row["tournament_id"] == "12" and row["draw"] == "Q")
    assert qualifying["date_conflicts"] == [{"match_id": "100", "accepted": "2026-12-13", "cloudflare": "2026-12-14"}]
    target = {"key": "w-itf-per-2026-12", "tournamentId": "12", "week_number": 2, "startDate": "2026-12-07"}
    assert report["recovery_targets"] == [
        {**target, "draw": "M"}, {**target, "draw": "Q", "match_dates": {"102": "2026-12-15"}},
    ]


def test_catch_up_plan_rejects_doubles(tmp_path):
    plan = tmp_path / "targets.json"
    plan.write_text(json.dumps({"targets": [{"key": "w-itf-per-2026-12", "tournamentId": "12",
                                             "draw": "D", "week_number": 0, "startDate": "2026-12-07"}]}))
    with pytest.raises(ValueError, match="Invalid ITF singles draw"):
        load_itf_history_targets(plan)


@pytest.mark.parametrize("finished", [False, True])
def test_targeted_catch_up_appends_new_results_and_keeps_saved_dates(monkeypatch, tmp_path, finished):
    archive = tmp_path / "itf_matches_arg.csv"
    archive.write_text(
        "matchType,tournamentId,matchId,date,draw,result,tournamentName\n"
        "ITF,1100204846,1183802540,2026-12-29,Q,6-4 6-4,W15 Lima\n",
        encoding="utf-8",
    )
    existing, = accepted_itf_matches(tmp_path)
    key = "w-itf-per-2026-12"
    targets = [{"key": key, "tournamentId": "1100204846", "draw": "Q",
                "week_number": 0, "startDate": "2026-12-28"}]
    if finished:
        targets[0]["match_dates"] = {"1183802541": "2027-01-01", "1183802542": "2026-12-30"}
    monkeypatch.setattr(itf_load_new, "DATA_DIR", str(tmp_path))
    monkeypatch.setattr(itf_load_new, "madrid_today", lambda: date(2027, 1, 2))
    monkeypatch.setattr(itf_load_new, "ITF_MATCH_DATES", {
        ("1100204846", "1183802540"): "2026-12-30",
        ("1100204846", "1183802541"): "2026-12-31",
    })
    monkeypatch.setattr(itf_load_new, "_load_cached_calendar_tournaments", lambda *args, **kwargs: [
        {"tournamentKey": key, "startDate": "2026-12-28", "endDate": "2027-01-01",
         "tournamentName": "W15 Lima", "category": "W15"},
    ])
    monkeypatch.setattr(itf_load_new, "_load_cached_tournament_ids", lambda: {key: "1100204846"})
    monkeypatch.setattr(itf_load_new, "get_cached_drawsheet", lambda *args, **kwargs: None)
    monkeypatch.setattr(itf_load_new, "apply_shared_match_dates", lambda *args: None)
    monkeypatch.setattr(itf_load_new, "sync_itf_players", lambda *args: 0)
    requests = []
    completed = {"koGroups": [{"rounds": [{"matches": [{"teams": [{"isWinner": True}]}]}]}]}

    def saved(event_id, draw, week, *, accepted_only):
        requests.append((event_id, draw, week, "saved", accepted_only))
        return completed, False

    def fetch(event_id, draw, *, week_number, tournament_name, retry_unfinished):
        requests.append((event_id, draw, week_number, tournament_name, retry_unfinished))
        return completed

    new_match = {**existing, "matchId": "1183802541", "date": "2027-01-02", "result": "6-2 6-2"}
    dated_match = {**new_match, "matchId": "1183802542"}
    monkeypatch.setattr(itf_load_new, "cloudflare_drawsheet", saved)
    monkeypatch.setattr(itf_load_new, "fetch_api_data", fetch)
    monkeypatch.setattr(itf_load_new, "parse_drawsheet", lambda *args, **kwargs: [
        {**existing, "date": "2027-01-02", "result": "6-0 6-0"}, new_match, *([dated_match] if finished else []),
    ])

    itf_load_new.recover_itf_history(targets)
    assert requests == [("1100204846", "Q", 0, "saved" if finished else "W15 Lima", True)]
    expected = [existing, {**new_match, "date": "2026-12-31"}]
    if finished:
        expected.append({**dated_match, "date": "2026-12-30"})
    assert accepted_itf_matches(tmp_path) == expected


def test_publication_requires_all_existing_match_dates_and_scores(tmp_path):
    baseline = tmp_path / "before"
    baseline.mkdir()
    header = "matchType,tournamentId,matchId,date,draw,result,tournamentName\n"
    archived = "ITF,1100204846,1183802540,2026-12-03,Q,6-4 6-4,W15 Lima\n"
    (baseline / "itf_matches_arg.csv").write_text(header + archived, encoding="utf-8")
    candidate = tmp_path / "itf_matches_arg.csv"
    new = "ITF,1100204846,1183802541,2026-12-04,Q,6-2 6-2,W15 Lima\n"

    candidate.write_text(header + archived + new, encoding="utf-8")
    assert verify_itf_history_append(baseline, tmp_path) == {"preserved": 1, "added_main": 0, "added_qualifying": 1}
    for changed in (archived.replace("2026-12-03", "2026-12-04"), archived.replace("6-4 6-4", "6-0 6-0")):
        candidate.write_text(header + changed + new, encoding="utf-8")
        with pytest.raises(ValueError, match="changed or removed an accepted match"):
            verify_itf_history_append(baseline, tmp_path)
