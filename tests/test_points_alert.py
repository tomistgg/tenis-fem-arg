import csv
import json
import shutil
import sqlite3
from contextlib import closing
from datetime import date

import pytest

from cloudflare.collector_client import CollectorClient
from cloudflare.points_alert import accepted_points_alert, compare_points
from cloudflare.points_matches import refresh_matches
from cloudflare.points_publication import prepare_points
from generate_run_report import render_email_markdown

pytestmark = pytest.mark.skipif(shutil.which("node") is None, reason="Node.js unavailable")


def test_points_archive_calendar_reads_only_cloudflare(monkeypatch, tmp_path):
    seen = []

    class Client:
        def call(self, method, path, *, public):
            assert (method, public) == ("GET", True)
            seen.append(path)
            version = 2 if path == "/data/wta-calendar" else 1
            return {"snapshot": {"schema_version": version, "from": "2025-11-17", "to": "2027-12-31", "items": [
                {"key": "itf:w-itf-arg-2027-001", "tournamentGroup": {"id": 100, "name": "EXAMPLE"},
                 "year": 2027, "startDate": "2027-01-04", "endDate": "2027-01-10"},
            ]}}

    monkeypatch.setattr("requests.Session.get", lambda *args, **kwargs: pytest.fail("The WTA calendar was fetched"))
    monkeypatch.setattr("selenium.webdriver.Chrome", lambda *args, **kwargs: pytest.fail("ITF was fetched"))
    archive = tmp_path / "matches.sqlite"
    with closing(sqlite3.connect(archive)) as db:
        db.execute("CREATE TABLE wtarg_match_archive (end_date TEXT)")
    assert refresh_matches(archive, date(2026, 12, 14), date(2026, 12, 21), Client(),
                           retain_from=date(2025, 11, 17)) == []
    assert seen == ["/data/wta-calendar", "/wtarg/v1/itf-calendar"]


def test_accepted_rankings_report_all_differences_and_new_rule_adjustments(tmp_path, monkeypatch):
    before, after = tmp_path / "before", tmp_path / "after"
    before.mkdir()
    after.mkdir()
    status = {"requested_date": "2026-12-07", "status": "confirmed_changed"}
    (after / "wta_ranking_refresh_status.json").write_text(json.dumps(status), encoding="utf-8")
    (before / "wta_ranking_refresh_status.json").write_text(
        json.dumps({**status, "requested_date": "2026-11-30"}), encoding="utf-8",
    )
    with (after / "wta_rankings_20_29.csv").open("w", encoding="utf-8", newline="") as target:
        writer = csv.writer(target)
        writer.writerow(["week_date", "id", "player", "rank", "points"])
        writer.writerows([
            ["2026-12-07", "100", "W50 Player", 1, 21],
            ["2026-12-07", "101", "Skipping Player", 2, 0],
            ["2026-12-07", "102", "Unlinked Player", 3, 5],
        ])
    archive = {
        "coverage": {"from": "2025-11-17", "verifiedThrough": "2026-12-07"},
        "players": [
            {"key": "wta:100", "name": "W50 Player", "wtaIds": ["100"],
             "pointsExclusions": {"0": "ITF play-down rule"}},
            {"key": "wta:101", "name": "Skipping Player", "wtaIds": ["101"], "commitmentZeros": [1, 2]},
            {"key": "itf:103", "name": "Opponent", "wtaIds": []},
        ],
        "events": [
            {"key": "itf:orlando", "id": "orlando", "name": "W35 Orlando", "category": "W35", "type": "ITF",
             "start": "2026-11-23", "end": "2026-11-29", "main": 32, "qual": 32},
            {"key": "wta:doha", "id": "1003", "name": "Doha", "category": "WTA 1000", "type": "WTA",
             "start": "2026-11-30", "end": "2026-12-06", "main": 56, "qual": 32},
            {"key": "wta:dubai", "id": "718", "name": "Dubai", "category": "WTA 1000", "type": "WTA",
             "start": "2026-11-16", "end": "2026-11-22", "main": 56, "qual": 32},
            {"key": "itf:live", "id": "live", "name": "W50 Live", "category": "W50", "type": "ITF",
             "start": "2026-12-07", "end": "2026-12-13", "main": 32, "qual": 32},
        ],
        "matches": [[0, "M", "2026-11-24", "1st Round", 0, 2, False],
                    [0, "M", "2026-11-25", "2nd Round", 1, 0, False],
                    [3, "M", "2026-12-07", "1st Round", 0, 2, False]],
    }
    archive_path = tmp_path / "points-archive.json"
    archive_path.write_text(json.dumps(archive), encoding="utf-8")
    monkeypatch.setenv("WTARG_POINTS_ARCHIVE", str(archive_path))
    data = {"pointsDistribution": [
        {"Description": "W35 (32M, 64/48/32/24Q)", "R16": 4},
        {"Description": "W50 (32M, 32Q)", "R16": 6, "R32": 1},
    ], "itfDrawSizes": [], "wtaDrawSizes": []}
    bootstrap = tmp_path / "read-bootstrap.json"
    bootstrap.write_text(json.dumps({"data": data}), encoding="utf-8")

    audit = accepted_points_alert(before, after, bootstrap)
    assert audit["compared"] == 2
    assert [(row["name"], row["difference"]) for row in audit["differences"]] == [("W50 Player", -21)]
    assert [row["name"] for row in audit["unlinked"]] == ["Unlinked Player"]
    assert [(row["tournament"], row["removed"]) for row in audit["deductions"]] == [
        ("W35 Orlando", 4), ("Doha", None),
    ]
    report = render_email_markdown({"points_audit": audit})
    assert "W50 Player | 21 | 0 | -21" in report
    assert "Skipping Player at Doha (0 points, Missed tournament)" in report
    assert accepted_points_alert(after, after, bootstrap) is None

    archive["coverage"]["verifiedThrough"] = date(2026, 11, 30).isoformat()
    archive_path.write_text(json.dumps(archive), encoding="utf-8")
    assert "error" in accepted_points_alert(before, after, bootstrap)


def test_reviewed_exclusion_recalculates_the_replacement_and_gap_without_resending(monkeypatch):
    from cloudflare import points_publication

    def event(key, category="W50", start="2026-06-15"):
        return {"key": key, "id": key, "name": f"{category} {key}", "type": "ITF", "category": category,
                "start": start, "end": start, "main": 32, "qual": 32}

    events = [event(f"regular-{i}") for i in range(17)]
    events.extend([event("Bolszewo", "W35"), event("Lima", "W15", "2025-12-15"), event("Buenos Aires", "W35")])
    archive = {
        "coverage": {"from": "2025-11-24", "verifiedThrough": "2026-12-28"},
        "players": [
            {"key": "wta:1", "wtaIds": ["1"], "rankingNote": {
                "events": ["Bolszewo"], "projectionPoints": [0], "difference": -8,
                "text": "Possible omission.", "textEs": "Posible omisión.",
            }},
            {"key": "itf:2", "wtaIds": []},
        ],
        "events": events,
        "matches": [[i, "M", e["end"], "1st Round", 0, 1, False] for i, e in enumerate(events)]
        + [[i, "M", e["end"], "Quarter-finals", 1, 0, False] for i, e in enumerate(events[:17])]
        + [[17, "M", "2026-06-15", "Semi-finals", 1, 0, False],
           [18, "M", "2025-12-15", "Semi-finals", 1, 0, False],
           [19, "M", "2026-06-15", "2nd Round", 1, 0, False]],
    }
    data = {"pointsDistribution": [
        {"Description": "W50 (32M, 32Q)", "QF": 11},
        {"Description": "W35 (32M, 64/48/32/24Q)", "SF": 14, "R16": 4},
        {"Description": "W15 (32M, 64/48/32/24Q)", "SF": 6},
    ], "itfDrawSizes": [], "wtaDrawSizes": []}
    state = {"audited": {}, "confirmed": {}, "lists": {}}
    monkeypatch.setattr(points_publication, "season_500_proposals", lambda *args: {})
    for day, replacement, points in [("2026-12-21", "Lima", 6), ("2026-12-28", "Buenos Aires", 4)]:
        rows = [{"id": "1", "name": "Player", "rank": 1, "points": 17 * 11 + points}]
        args = (rows, data, archive, date.fromisoformat(day), {}, state, {}, {}, {})
        audit = points_publication._audit(*args)
        assert audit["differences"][0]["difference"] == 14 - points
        note = state["audited"][day]["rankingNotes"]["wta:1"]
        assert note["difference"] == points - 14
        assert f"{replacement} for {points} points" in note["text"]
        assert f"{replacement} con {points} puntos" in note["textEs"]
        del state["audited"][day]["rankingNotes"]
        assert points_publication._audit(*args) is None
        assert state["audited"][day]["rankingNotes"]["wta:1"] == note


def test_shared_w50_qualifier_note_requires_a_consistent_gap_across_the_draw():
    day = date(2026, 12, 28)
    archive = {
        "coverage": {"from": "2025-11-24", "verifiedThrough": day.isoformat()},
        "players": [{"key": "opponent", "wtaIds": []}] + [
            {"key": f"wta:{i}", "wtaIds": [str(i)], "itfQualifiers": [0]} for i in range(1, 4)
        ],
        "events": [{"key": "itf:example", "id": "1", "name": "W50 Example", "category": "W50",
                    "type": "ITF", "start": "2026-03-23", "end": "2026-03-29", "main": 32, "qual": 32}],
        "matches": [[0, draw, "2026-03-29", rnd, winner, loser, False] for i in range(1, 4)
                    for draw, rnd, winner, loser in [("Q", "QR1", i, 0), ("Q", "QR2", i, 0),
                                                     ("M", "1st Round", 0, i)]],
    }
    data = {"pointsDistribution": [{"Description": "W50 (32M, 32Q)", "QLFR": 2, "QR2": 1, "R32": 1}],
            "itfDrawSizes": [], "wtaDrawSizes": []}
    rankings = [{"id": str(i), "name": str(i), "rank": i, "points": 1} for i in range(1, 4)]
    result = compare_points(archive, data, day, day, rankings)
    assert len(result["rankingNotes"]) == 3
    note = result["rankingNotes"]["wta:1"]
    assert note["events"] == ["itf:example"] and note["difference"] == -1
    assert "W50 Example" in note["text"] and "W50 Example" in note["textEs"]
    rankings[2]["points"] = 2
    assert compare_points(archive, data, day, day, rankings)["rankingNotes"] == {}


def test_ranking_audit_only_adds_a_zero_after_the_effective_date_and_when_evidence_is_unique():
    prior = date(2026, 11, 30)
    cutoff = date(2026, 12, 7)
    event = {"key": "wta:1003:2026:2026-11-30", "id": "1003", "name": "Doha", "category": "WTA 1000",
             "type": "WTA", "start": "2026-11-30", "end": "2026-12-06", "main": 56, "qual": 32}
    results = [{**event, "key": f"itf:week{i}", "id": str(i), "name": f"W50 Week {i}", "category": "W50",
                "type": "ITF", "start": f"2026-11-{1 + i:02d}", "end": f"2026-11-{1 + i:02d}",
                "main": 32, "qual": 32} for i in range(18)]
    archive = {
        "coverage": {"from": "2025-11-10", "verifiedThrough": "2026-12-07"},
        "players": [{"key": "wta:100", "name": "Example", "wtaIds": ["100"]},
                    {"key": "itf:103", "name": "Opponent", "wtaIds": []}],
        "events": [event, *results, {**event, "key": "wta:718:2026:2026-11-30", "id": "718", "name": "Dubai"}],
        "matches": [[i + 1, "M", result["end"], "1st Round", 1, 0, False] for i, result in enumerate(results)],
    }
    data = {"pointsDistribution": [{"Description": "W50 (32M, 32Q)", "R32": 1}],
            "itfDrawSizes": [], "wtaDrawSizes": []}
    ranking = [{"id": "100", "name": "Example", "rank": 4, "points": 17}]
    doha = {"key": "1003:2026:100", "event": 0}
    dubai = {"key": "718:2026:100", "event": 19}
    options = {"previous_rankings": {"100": 18}}
    early = compare_points(archive, data, prior, prior, ranking, candidates={"100": [doha]}, **options)
    assert early["confirmed"] == []
    ambiguous = compare_points(archive, data, cutoff, prior, ranking, candidates={"100": [doha, dubai]}, **options)
    assert ambiguous["confirmed"] == []
    assert ambiguous["differences"][0]["difference"] == 1
    assert ambiguous["differences"][0]["previous_difference"] == 0
    accepted = compare_points(archive, data, cutoff, prior, ranking, candidates={"100": [doha]}, **options)
    assert accepted["confirmed"] == [{"key": doha["key"], "player": "wta:100", "event": event["key"]}]
    assert accepted["differences"] == []
    assert [row["tournament"] for row in accepted["deductions"]] == ["Doha"]


def test_current_published_ranking_is_audited_when_website_checkpoint_is_older(tmp_path, monkeypatch):
    from cloudflare import points_publication

    data = tmp_path / "data"
    data.mkdir()
    (data / "wta_ranking_refresh_status.json").write_text(
        '{"requested_date":"2026-11-30","status":"confirmed_changed"}', encoding="utf-8",
    )
    (data / "wta_rankings_20_29.csv").write_text(
        "week_date,id,rank,points\n2026-11-30,1,1,20\n", encoding="utf-8",
    )
    (data / "player_aliases_wta_itf.json").write_text("[]", encoding="utf-8")
    bootstrap = tmp_path / "site/data/read-bootstrap.json"
    bootstrap.parent.mkdir(parents=True)
    bootstrap.write_text('{"data":{}}', encoding="utf-8")

    rows = [{"id": str(rank), "name": f"Player {rank}", "rank": rank, "points": 30, "dob": "2000-01-01"}
            for rank in range(1, 1001)]

    class Response:
        status_code = 200

        def __init__(self, value):
            self.value = value

        def __enter__(self):
            return self

        def __exit__(self, *args):
            pass

        def iter_content(self, size):
            yield json.dumps({"snapshot": self.value}).encode()

    def request(method, url, *, headers, **kwargs):
        assert method == "GET"
        assert "Authorization" not in headers
        snapshots = {"/data/rankings": {"date": "2026-12-07", "rows": rows},
                     "/data/wta-calendar": {"items": []}, "/entry-lists": {"models": []}}
        return Response(snapshots[url.removeprefix("https://example.com")])

    client = CollectorClient("https://example.com", "x" * 32, requester=request)

    monkeypatch.setattr(points_publication, "build_points_payload", lambda *args, **kwargs: {
        "players": [], "events": [], "matches": [], "coverage": {"verifiedThrough": "2026-12-07"},
    })
    seen = []

    def audit(payload, data, cutoff, previous, rankings, **kwargs):
        seen.append((cutoff, previous, len(rankings)))
        return {"cutoff": cutoff.isoformat(), "differences": [], "unlinked": [], "confirmed": []}

    monkeypatch.setattr(points_publication, "compare_points", audit)
    files, reports = prepare_points(tmp_path, client, None, date(2026, 12, 10))
    assert seen == [(date(2026, 12, 7), date(2026, 11, 30), 1000)]
    assert [audit["cutoff"] for audit in reports["points_audits"]] == ["2026-12-07"]
    assert json.loads(files["points-state.json"])["audited"]["2026-12-07"]["differences"] == {}
    monkeypatch.setattr(points_publication, "read_points_assets", lambda *args: files)
    _, duplicate = prepare_points(tmp_path, client, {"accepted": True}, date(2026, 12, 10))
    assert "points_audits" not in duplicate
    with pytest.raises(ValueError, match="approved public read routes"):
        client.call("POST", "/entry-lists", public=True)


def test_email_separates_new_and_existing_discrepancies_using_the_accepted_audit(monkeypatch):
    from cloudflare import points_publication

    prior, cutoff = date(2026, 12, 14), date(2026, 12, 21)
    rankings = [{"id": str(number), "rank": number, "name": name, "points": 100}
                for number, name in enumerate(("Same player renamed", "New discrepancy", "No history"), 1)]
    weeks = {prior.isoformat(): {row["id"]: (row["rank"], row["points"]) for row in rankings}}
    state = {"audited": {prior.isoformat(): {"checksum": "previous", "differences": {"1": -3}, "unlinked": ["3"]}},
             "lists": {}, "confirmed": {}}
    simulated = {"cutoff": cutoff.isoformat(), "compared": 3, "unlinked": [], "deductions": [], "confirmed": [],
                 "differences": [{**row, "breakdown": 102, "difference": 2, "previous_difference": 8}
                                 for row in rankings]}
    monkeypatch.setattr(points_publication, "compare_points", lambda *args, **kwargs: simulated)
    monkeypatch.setattr(points_publication, "season_500_proposals", lambda *args: {})
    audit = points_publication._audit(rankings, {}, {}, cutoff, weeks, state, {}, {}, {})
    assert [row["previous_difference"] for row in audit["differences"]] == [-3, 0, None]
    assert state["audited"][cutoff.isoformat()]["differences"] == {"1": 2, "2": 2, "3": 2}

    email = render_email_markdown({"points_audits": [audit]})
    new, existing = email.split("### Existing discrepancies")
    assert "### New discrepancies" in new and "| New discrepancy | 100 | 102 | +2 | 0 |" in new
    assert "| Same player renamed | 100 | 102 | +2 | -3 |" in existing
    assert "### No prior comparison" in existing and "| No history | 100 | 102 | +2 | — |" in existing


def test_saved_publication_preserves_the_coverage_retry_and_manual_refresh_is_bounded(tmp_path, monkeypatch):
    from cloudflare import points_publication

    today = date(2026, 12, 21)
    verified = date(2026, 12, 14)
    attempt = [today.isoformat(), today.isoformat()]
    (tmp_path / "points-matches.sqlite").write_bytes(b"fixture")
    (tmp_path / "data").mkdir()
    (tmp_path / "data/wta_rankings_20_29.csv").write_text("week_date,id,rank,points\n", encoding="utf-8")
    state = {"from": "2025-11-17", "through": verified.isoformat(), "pending": [],
             "lists": {}, "confirmed": {}, "audited": {}, "notified": {}}
    monkeypatch.setattr(points_publication, "_lookups", lambda *args: (None, {}, {}))
    monkeypatch.setattr(points_publication, "published_ranking",
                        lambda *args: (today.isoformat(), [{"id": "1", "rank": 1, "points": 30}]))
    monkeypatch.setattr(points_publication, "_calendar", lambda *args: {})
    monkeypatch.setattr(points_publication, "build_points_payload", lambda database, through, **kwargs: {
        "players": [], "events": [], "matches": [], "coverage": {"verifiedThrough": through.isoformat()},
    })

    class Client:
        def call(self, method, path, *, public):
            assert (method, path, public) == ("GET", "/entry-lists", True)
            return {"snapshot": {"models": []}}

    calls = []

    def refresh(database, start, cutoff, client, *, retain_from):
        calls.append((start, cutoff))
        return ["ITF calendar/draw feed"]

    monkeypatch.setattr(points_publication, "refresh_matches", refresh)
    files, reports = prepare_points(tmp_path, Client(), None, today, restored=(b"hold", state),
                                    refresh_provider_matches=False)
    assert "refreshAttempt" not in json.loads(files["points-state.json"])
    assert not calls and not reports

    state["refreshAttempt"] = attempt
    _, reports = prepare_points(tmp_path, Client(), None, today, restored=(b"hold", state), retry_coverage=True)
    assert calls == [(verified, today)]
    assert state["through"] == verified.isoformat()
    assert state["manualRefreshAttempt"] == attempt
    assert reports["points_audits"][0]["error"]

    prepare_points(tmp_path, Client(), None, today, restored=(b"hold", state), retry_coverage=True)
    prepare_points(tmp_path, Client(), None, today, restored=(b"hold", state))
    assert calls == [(verified, today)]


def test_special_ranking_history_rolls_independently_of_the_scoring_ledger(tmp_path, monkeypatch):
    import gzip

    from cloudflare import special_ranking_history as history
    from cloudflare.points_publication import entry_special_rankings
    from cloudflare.ranking_assets import ENTRY_SPECIAL_HISTORY

    def event(key, end):
        return {"key": key, "end": end, "type": "WTA", "category": "WTA 250"}

    old = {
        "coverage": {"from": "2023-12-01", "verifiedThrough": "2025-11-16"},
        "players": [{"itfIds": ["8001"], "wtaIds": []}, {"wtaIds": ["2"]}],
        "events": [event("old", "2023-12-28"), event("last", "2025-07-20")],
        "matches": [[0, "M", "2023-12-28", "F", 0, 1, False], [1, "M", "2025-07-20", "F", 0, 1, False]],
    }
    current = {
        "coverage": {"from": "2025-11-17", "verifiedThrough": "2026-12-21"},
        "players": [{"itfIds": ["8001"], "wtaIds": ["1"]}, {"wtaIds": ["2"]}],
        "events": [event("return", "2026-04-26")],
        "matches": [[0, "M", "2026-04-21", "R1", 1, 0, False]],
    }
    seed = tmp_path / "seed.gz"
    seed.write_bytes(gzip.compress(json.dumps(old).encode()))
    monkeypatch.setattr(history, "SEED", seed)
    original = json.dumps(current)
    merged, packed = history.special_ranking_history(tmp_path, current)
    assert json.dumps(current) == original
    assert merged["coverage"] == {"from": "2023-12-21", "verifiedThrough": "2026-12-21"}
    assert len(merged["matches"]) == 3
    summary = entry_special_rankings(merged, {"2025-07-21": {"1": (82, 833)}})
    assert summary["players"]["1"] == [{"rank": 82, "from": "2026-04-20", "until": "2027-04-19"}]
    saved = tmp_path / ENTRY_SPECIAL_HISTORY
    two_years = {**old, "coverage": {**old["coverage"], "from": "2024-12-21"}, "matches": old["matches"][1:]}
    saved.write_bytes(gzip.compress(json.dumps(two_years).encode()))
    upgraded, _ = history.special_ranking_history(tmp_path, current)
    assert upgraded["coverage"] == merged["coverage"]
    assert {row["key"] for row in upgraded["events"]} == {"old", "last", "return"}
    assert len(upgraded["matches"]) == 3
    assert entry_special_rankings(upgraded, {"2025-07-21": {"1": (82, 833)}}) == summary
    saved.write_bytes(packed)
    assert history.special_ranking_history(tmp_path, current)[1] == packed
    current["coverage"]["verifiedThrough"] = "2026-12-29"
    rolled, _ = history.special_ranking_history(tmp_path, current)
    assert [row["key"] for row in rolled["events"]] == ["return", "last", "old"]
    assert rolled["prior"] == [[2, 0], [2, 1]]
    assert len(rolled["matches"]) == 2
    saved.write_bytes(history.special_ranking_history(tmp_path, current)[1])
    assert history.special_ranking_history(tmp_path, current)[0] == rolled
    linked = {**old, "players": current["players"]}
    split = {**current, "players": [old["players"][0], old["players"][1], {"wtaIds": ["1"]}],
             "matches": [[0, "M", "2026-04-21", "R1", 1, 2, False]]}
    repaired = history.merge_history(linked, split)
    assert len(repaired["players"]) == 2
    assert repaired["matches"][0][5] == repaired["matches"][1][4]
    assert history.history_start(date(2028, 2, 29)) == date(2025, 2, 28)
    with pytest.raises(ValueError, match="coverage gap"):
        history.merge_history(old, {**current, "coverage": {**current["coverage"], "from": "2025-12-01"}})


def test_special_ranking_windows_use_played_matches_and_the_points_processing_week():
    from cloudflare.points_publication import entry_special_rankings

    payload = {
        "coverage": {"from": "2025-11-17", "verifiedThrough": "2026-12-14"},
        "events": [
            {"type": "ITF", "category": "W15", "end": "2026-01-11"},
            {"type": "WTA", "category": "WTA 250", "end": "2026-02-22"},
            {"type": "WTA", "category": "WTA 250", "end": "2026-07-19"},
        ],
        "players": [{"wtaIds": [str(i)]} for i in (1, 2, 3, 4, 319112, 6, 7)],
        "matches": [
            [0, "M", "2026-01-08", "R2", 0, 1, False],
            [0, "M", "2026-01-09", "R3", 3, 1, False],
            [1, "M", "2026-02-20", "R2", 1, 2, False],
            [1, "M", "2026-02-22", "F", 0, 2, True],
            [2, "M", "2026-07-13", "R1", 0, 1, False],
            [2, "M", "2026-07-14", "R1", 5, 6, False],
            [2, "M", "2026-07-14", "R2", 4, 6, True],
        ],
    }
    weeks = {"2026-01-12": {"1": (120, 10)}, "2026-01-19": {"1": (125, 10), "4": (50, 20)}}

    summary = entry_special_rankings(payload, weeks)
    assert summary["from"] == "2025-11-17"
    assert summary["players"] == {
        "1": [{"rank": 125, "from": "2026-07-13", "until": "2027-07-12"}],
        "4": [{"rank": 50, "from": "2026-07-06", "until": "2029-01-01"}],
        "319112": [{"rank": 106, "from": "2026-03-30", "until": "2027-03-29"}],
    }


def test_special_rankings_limit_absences_and_require_evidence_for_a_possible_freeze():
    from cloudflare.points_publication import entry_special_rankings

    payload = {
        "coverage": {"from": "2023-12-21", "verifiedThrough": "2026-12-21"},
        "players": [{"wtaIds": [str(i)]} for i in (324834, 327144, 1, 2)],
        "events": [{"type": "ITF", "category": "W35", "end": day}
                   for day in ("2024-03-10", "2024-09-01", "2025-08-10", "2026-06-28", "2023-12-24")],
        "matches": [
            [0, "M", "2024-03-10", "F", 1, 2, False],
            [1, "Q", "2024-09-01", "Q1", 2, 0, False],
            [2, "Q", "2025-08-10", "Q1", 2, 0, False],
            [3, "M", "2026-06-28", "F", 2, 0, False],
        ],
        "prior": [[4, 3]],
    }
    weeks = {
        "2024-01-01": {"2": (15, 123)},
        "2024-03-18": {"327144": (486, 112)},
        "2024-04-01": {"327144": (493, 112)},
        "2024-09-09": {"324834": (585, 75)},
    }
    summary = entry_special_rankings(payload, weeks)
    assert summary["players"] == {"327144": [{"rank": 486, "from": "2024-09-02", "until": "2027-03-01"}]}
    assert summary["possibleFreezes"] == {"324834": [{"rank": 585, "from": "2026-08-10", "until": "2027-08-23"}]}
    del weeks["2024-03-18"]
    assert entry_special_rankings(payload, weeks)["players"] == {}
    payload["coverage"]["verifiedThrough"] = "2026-08-10"
    payload["events"][2]["end"] = payload["matches"][2][2] = "2026-04-05"
    assert entry_special_rankings(payload, weeks)["possibleFreezes"] == {}
