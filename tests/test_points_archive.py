import json
import sqlite3
from contextlib import closing
from datetime import date
from unittest.mock import Mock

import pytest

from canonical_data import PlayerIdentityIndex
from cloudflare.points_matches import itf_match_dates, itf_singles, united_cup_singles, wta_singles
from points_archive import (
    annotate_points_rules,
    annotate_profile_events,
    annotate_published_points,
    archive_players,
    points_identity_rows,
    preview_payload,
)
from runtime_paths import PROJECT_ROOT


def test_reviewed_points_ids_have_one_owner_in_the_published_registry():
    rows = points_identity_rows(PROJECT_ROOT / "data/player_aliases_wta_itf.json")
    index = PlayerIdentityIndex(rows)
    assert index.by_itf_id["800535273"] is index.by_wta_id["331422"]


def test_singles_export_links_provider_ids_and_recovers_slam_qualifying_rounds():
    identities = [{
        "player_key": "wta:301000", "display_name": "Test Player", "country": "ESP",
        "wta_id": "301000", "itf_id": "800301000",
    }, {"player_key": "wta:301001", "display_name": "Test Player (WTA 301001)", "presentation_name": "Test Player",
        "country": "ESP", "wta_id": "301001"},
        {"player_key": "wta:301004", "display_name": "Legacy Profile", "country": "RSA", "wta_id": "301004"},
        {"player_key": "wta:301005", "display_name": "Slam Entrant", "country": "ESP", "wta_id": "301005"}]
    with closing(sqlite3.connect(":memory:")) as db:
        db.row_factory = sqlite3.Row
        db.execute("""
            CREATE TABLE wtarg_match_archive (
                source, edition_key, draw, start_date, end_date, played_on, tournament_id, tournament_name,
                category, round_code, winner_side, player_a_id, player_b_id, participants_json, match_id, status
            )
        """)
        for source, match_id, draw, code, first, second in [
            ("wta", "q1a", "QS", "", "301000", "301001"),
            ("wta", "q1b", "QS", "", "301002", "301003"),
            ("wta", "q2", "QS", "", "301000", "301002"),
            ("wta", "m1", "MDS", "1", "301004", "301000"),
            ("itf", "i1", "MDS", "1st Round", "800301000", "800301002"),
            ("itf", "d1", "MDD", "1st Round", "800301007", "800301008"),
        ]:
            is_wta = source == "wta"
            sides = [[[first, "Test Player", "ESP"]], [[second, "Test Player", "ESP"]]]
            if first == "301004":
                sides[0] = [[first, "Slam Entrant", ""]]
            if first == "800301000":
                sides[0][0].append("Q")
            db.execute("INSERT INTO wtarg_match_archive VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)", (
                source, "slam" if is_wta else "itf-week", draw, "2026-01-19", "2026-02-01",
                "2026-01-19" if is_wta else None, "901" if is_wta else "321",
                "AUSTRALIAN OPEN" if is_wta else "W35 Test", "Grand Slam" if is_wta else "W35",
                code, 1, first, second, json.dumps(sides), match_id, "completed",
            ))
        result = preview_payload(db, identities)

    players = result["players"]
    canonical = next(index for index, value in enumerate(players) if value["key"] == "wta:301000")
    assert players[canonical]["wtaIds"] == ("301000",)
    assert players[canonical]["itfIds"] == ("800301000",)
    assert players[canonical]["itfQualifiers"] == [0]
    assert len({player["key"] for player in players}) == 6
    assert {player["name"] for player in players} == {"Test Player", "Slam Entrant"}
    assert players[result["matches"][1][4]]["key"] == "wta:301005"
    assert len(result["matches"]) == 5
    assert [row[3] for row in result["matches"] if row[1] == "Q"] == ["QR1", "QR1", "QR2"]
    assert {result["events"][row[0]]["type"] for row in result["matches"] if canonical in row[4:6]} == {"ITF", "GS"}
    assert result["matches"][0][2] == "2026-02-01"


def singles_row(source, draw, code, winner, loser):
    return {
        "source": source, "edition_key": "edition", "draw": draw, "round_code": code,
        "start_date": "2026-06-15", "end_date": "2026-06-21", "played_on": "2026-06-15",
        "tournament_id": "test", "tournament_name": "Test Open", "category": "W35" if source == "itf" else "WTA 125",
        "winner_side": 1, "player_a_id": winner[0], "player_b_id": loser[0],
        "participants_json": json.dumps([[winner], [loser]]), "status": "completed",
    }


def test_supplement_restores_missing_qualifying_match_and_corrects_round_without_duplicates():
    players = [[str(i), f"Player {i}", "CAN"] for i in range(1, 5)]
    first, second, third, fourth = players
    missing = singles_row("wta", "QS", "1", first, second)
    final = singles_row("wta", "QS", "1", fourth, first)
    corrections = {"wta:edition": [
        {"draw": "QS", "round": "1", "date": "2026-06-15", "winner": first, "loser": second},
        {"draw": "QS", "round": "2", "date": "2026-06-16", "winner": fourth, "loser": first},
    ]}
    main = singles_row("wta", "MDS", "1", third, fourth)
    db = Mock()
    for rows in ([main, final], [main, missing, {**final, "round_code": "2"}]):
        db.execute.return_value = rows
        payload = preview_payload(db, [], corrections)
        assert payload["events"][0]["qual"] == 3
        assert sorted(
            (row[3], payload["players"][row[4]]["wtaIds"][0], payload["players"][row[5]]["wtaIds"][0])
            for row in payload["matches"] if row[1] == "Q"
        ) == [("QR1", "1", "2"), ("QR2", "4", "1")]


def test_profile_details_preserve_winner_order_and_keep_scoring_dates_separate():
    identities = [{"player_key": "wta:301000", "display_name": "Winner", "country": "CAN",
                   "wta_id": "301000", "itf_id": "800301000"}]
    row = singles_row("itf", "MDS", "Final", ["800301001", "Loser", "ITA", "DA", "1"],
                      ["800301000", "Winner", "CAN", "Q", ""])
    row.update(played_on=None, winner_side=2, match_id="0:1", surface="Hard")
    db = Mock()
    db.execute.return_value = [row]
    result = preview_payload(db, identities, match_details={
        "itf:edition": {"0:1": {"date": "2026-06-20", "score": "7-6(3) 6-4"}},
    })
    annotate_profile_events(result, {"2026-06-15": {"301000": (180, 400)}},
                            {"itf:edition": {"country": "FRA", "indoor": True}})
    match, = result["matches"]
    assert len(match) == 7
    assert match[2] == "2026-06-21"
    assert result["matchDetails"] == [["2026-06-20", "7-6(3) 6-4", "Q", "", "", "1"]]
    event, = result["events"]
    assert event["country"] == "FRA"
    assert event["surface"] == "Ind. Hard"
    assert event["ranks"] == {match[4]: 180}


def test_profile_preserves_retirements_stored_separately_from_the_score():
    winner, loser = (["800301000", "Winner", "CAN"], ["800301001", "Loser", "ITA"])
    row = singles_row("itf", "MDS", "2nd Round", winner, loser)
    db = Mock()
    for status, score, expected in (
        ("retired", "7-6(5) 2-6 4-2", "7-6(5) 2-6 4-2 ret."),
        ("retired", "6-3 ret.", "6-3 ret."),
        ("retired", "", "ret."),
        ("defaulted", "3-6 3-4", "3-6 3-4 def."),
        ("walkover", "", "W/O"),
    ):
        db.execute.return_value = [{**row, "status": status, "score": score}]
        result = preview_payload(db, [])
        assert result["matchDetails"][0][1] == expected
        assert result["matches"][0][6] is (status == "walkover")


def test_itf_daily_results_only_date_confirmed_singles_and_preserve_the_scoring_ledger():
    winner, loser = (["800301000", "Winner", "CAN"], ["800301001", "Loser", "ITA"])
    row = singles_row("itf", "QS", "1st Round", winner, loser)
    row.update(start_date="2026-12-28", end_date="2027-01-03", played_on=None, match_id="0:101", score="6-3 7-6(5)")
    teams = [
        {"players": [{"playerId": int(loser[0])}, None], "scores": [{"score": 3}, {"score": 6, "losingScore": 5}]},
        {"players": [{"playerId": int(winner[0])}, None], "scores": [{"score": 6}, {"score": 7}], "isWinner": True},
    ]
    result = {"matchId": 101, "matchDescription": "WSQ", "playStatusCode": "PC", "teams": teams}
    days = [{"playDate": "2026-12-29T00:00:00", "orderOfPlayDayId": 0},
            {"playDate": "2026-12-30T00:00:00", "orderOfPlayDayId": 1},
            {"playDate": "2026-12-31T00:00:00", "orderOfPlayDayId": 2}]
    schedule = {1: [{**result, "playStatusCode": "NP"}], 2: [result]}

    def read(endpoint, params):
        if endpoint == "GetOrderOfPlayDays":
            assert params == {"tournamentKey": "edition"}
            return days
        assert endpoint == "GetOrderOfPlay"
        return [{"matches": schedule[params["orderOfPlayDayId"]]}]

    dates = itf_match_dates([row], read)
    assert dates == {"0:101": "2026-12-31"}
    db = Mock()
    db.execute.return_value = [row]
    before = preview_payload(db, [])
    row["played_on"] = dates["0:101"]
    archive = preview_payload(db, [])
    assert archive["matches"] == before["matches"]
    assert archive["matchDetails"][0][:2] == ["2026-12-31", "6-3 7-6(5)"]
    for changed in (
        {"matchDescription": "WD"}, {"matchId": 102}, {"resultStatusCode": "WO"},
        {"teams": [{**teams[0], "isWinner": True}, teams[1]]},
        {"teams": [{**teams[0], "players": [{"playerId": 800301002}]}, teams[1]]},
        {"teams": [{**teams[0], "scores": [{"score": 2}, {"score": 6, "losingScore": 5}]}, teams[1]]},
    ):
        schedule[2] = [{**result, **changed}]
        assert not itf_match_dates([row], read)
    schedule[1] = schedule[2] = [result]
    assert not itf_match_dates([row], read)


def test_united_cup_publication_requires_a_complete_singles_edition():
    event = {"startDate": "2027-01-01", "endDate": "2027-01-10", "year": 2027, "level": "WTA 500",
             "tournamentGroup": {"id": 2084, "name": "UNITED CUP"}}
    row = {"MATCH_TYPE": "WTA", "DRAW": "M", "TOURNAMENT_ID": "2084", "SCORE": "7-5 6-1",
           "_eventStartDate": event["startDate"], "_eventEndDate": event["endDate"],
           "_winnerId": "325639", "_winnerName": "Maja Chwalinska", "_winnerCountry": "POL",
           "_loserId": "319001", "_loserName": "Belinda Bencic", "_loserCountry": "SUI", "_resultStatusDesc": ""}
    rounds = ["Round Robin"] * 18 + ["Quarter-finals"] * 4 + ["Semi-finals"] * 2 + ["Final"]
    results = [{**row, "ROUND": label, "_matchId": f"UC-{i}", "DATE": "2027-01-10" if label == "Final"
                else "2027-01-03"} for i, label in enumerate(rounds)]
    client = Mock()
    client.call.return_value = {"events": [{"scope": "2027-01-01:wta:2084", "rows": results}],
                                "through": "2027-01-11T00:00:00.000Z", "next": None}
    saved = united_cup_singles(event, client)
    assert len(saved) == 25
    assert saved[0][11:17] == ("RR", 1, "completed", "7-5 6-1", "325639", "319001")
    assert saved[-1][6] == "2027-01-10" and saved[-1][11] == "F"
    results.pop()
    with pytest.raises(ValueError, match="Incomplete"):
        united_cup_singles(event, client)


def test_archive_collector_keeps_official_scores_for_new_singles_matches():
    event = {"startDate": "2026-06-15", "endDate": "2026-06-21", "year": 2026, "level": "WTA 250",
             "tournamentGroup": {"id": 123, "name": "Test Open"}}
    wta, = wta_singles(event, {"matches": [{
        "DrawMatchType": "S", "DrawLevelType": "M", "MatchID": "1", "MatchState": "F",
        "PlayerIDA": 301000, "PlayerIDB": 301001, "RoundID": "F", "Winner": "3", "ScoreString": "6-4,6-2",
    }]})
    assert wta[14] == "6-4,6-2"

    teams = [
        {"players": [{"playerId": 800301000}], "scores": [{"score": 6, "losingScore": 4}, {"score": 1}]},
        {"players": [{"playerId": 800301001}], "scores": [{"score": 7}, {"score": 2}], "isWinner": True},
    ]
    sheet = {"koGroups": [{"rounds": [{"roundDesc": "Final", "matches": [
        {"matchId": 1, "teams": teams, "playStatusCode": "PC", "resultStatusCode": "RET"},
    ]}]}]}
    details = {"tournamentId": 123, "filters": [{"valueCode": "S", "subFilter": [{"valueCode": "M"}]}]}
    itf, = itf_singles({**event, "key": "itf:edition", "name": "W35 Test", "category": "W35"},
                       details, lambda *_: sheet)
    assert itf[14] == "7-6(4) 2-1 ret."


def test_supplement_restores_a_missing_itf_edition_without_duplicating_archived_matches():
    winner, loser = (["800301000", "Winner", "CAN"], ["800301001", "Loser", "CAN"])
    archived = singles_row("itf", "MDS", "1st Round", winner, loser)
    supplemental = {**archived, "tournament_id": "fallback"}
    key = "itf:edition"
    matches = {key: [
        {"round": "1st Round", "date": "2026-06-15", "winner": winner, "loser": loser},
        {"round": "1st Round", "date": "2026-06-16",
         "winner": ["800301002", "Another entrant", "CAN"], "loser": ["800301003", "Fourth entrant", "CAN"]},
    ]}
    db = Mock()
    for existing, expected_id in (([], "fallback"), ([archived], "test")):
        db.execute.return_value = existing
        payload = preview_payload(db, [], matches, edition_additions={key: supplemental})
        assert len(payload["events"]) == 1
        event = payload["events"][0]
        assert (event["key"], event["id"], event["type"], event["main"]) == (key, expected_id, "ITF", 4)
        assert [(row[1], row[2], row[3]) for row in payload["matches"]] == [
            ("M", "2026-06-15", "1st Round"),
            ("M", "2026-06-16", "1st Round"),
        ]


def test_complete_itf_draw_identifies_qualifier_replaced_by_lucky_loser():
    qualifiers = [[str(i), f"Qualifier {i}", "CAN", "Q"] for i in range(8)]
    opponents = [[str(i), f"Opponent {i}", "CAN", "DA"] for i in range(8, 32)]
    lucky_loser = [*opponents[0][:3], "LL"]
    main_draw = [*qualifiers[1:], lucky_loser, *opponents[1:], ["32", "Direct entry", "CAN", "DA"]]
    main = [singles_row("itf", "MDS", "1st Round", a, b) for a, b in zip(main_draw[::2], main_draw[1::2], strict=True)]
    finals = [
        singles_row("itf", "QS", "2nd Round", a[:3], b[:3])
        for a, b in zip(qualifiers, opponents[:8], strict=True)
    ]
    first_round = singles_row("itf", "QS", "1st Round", qualifiers[0][:3], ["33", "Another entrant", "CAN"])
    db = Mock()
    for rows, expected in ((main + [first_round] + finals, [0]), (main + [first_round] + finals[1:], [])):
        db.execute.return_value = rows
        payload = preview_payload(db, [])
        by_id = {p["itfIds"][0]: p for p in payload["players"]}
        assert by_id["0"].get("itfQualifiers", []) == expected
        assert "itfQualifiers" not in by_id["8"]


def test_archive_keeps_one_entry_for_linked_ids_and_preserves_namesakes():
    identities = [{
        "player_key": "wta:327283", "display_name": "Jazmín Ortenzi", "country": "ARG",
        "wta_id": "327283", "additional_wta_ids": ["337811"], "itf_id": "800512761",
    }, {"player_key": "wta:301000", "display_name": "Test Player", "wta_id": "301000"}]
    observed = {}
    for source, identifier, name, country, draw in [
        ("wta", "327283", "Jazmin Ortenzi", "ARG", "wta"),
        ("wta", "337811", "Jazmin Ortenzi", "", "slam"),
        ("itf", "800512761", "Jazmin Ortenzi", "ARG", "itf"),
        ("wta", "301000", "Test Player", "GRC", "wta"),
        ("itf", "800301000", "Test Player", "GRE", "itf"),
        ("itf", "800301001", "Test Player", "FRA", "itf"),
        ("itf", "800301002", "Namesake", "CAN", "same draw"),
        ("itf", "800301003", "Namesake", "CAN", "same draw"),
    ]:
        observed[(source, identifier)] = {"names": {(name, country): None}, "draws": {draw}}
    players, numbers = archive_players(identities, observed)

    assert len(players) == 5
    ortenzi = numbers["wta", "327283"]
    assert ortenzi == numbers["wta", "337811"] == numbers["itf", "800512761"]
    assert players[ortenzi]["name"] == "Jazmín Ortenzi"
    assert players[ortenzi]["wtaIds"] == ("327283", "337811")
    assert numbers["wta", "301000"] == numbers["itf", "800301000"] != numbers["itf", "800301001"]
    assert numbers["itf", "800301002"] != numbers["itf", "800301003"]


def test_itf_play_down_uses_the_pre_tournament_ranking_for_the_linked_player():
    payload = {
        "players": [
            {"key": "wta:a", "wtaIds": ("primary", "older")},
            {"key": "wta:b", "wtaIds": ("b",)},
            {"key": "itf:c", "wtaIds": ()},
        ],
        "events": [
            {"key": "one", "type": "ITF", "category": "W35", "start": "2026-11-02"},
            {"key": "two", "type": "ITF", "category": "W50", "start": "2026-11-02"},
            {"key": "three", "type": "ITF", "category": "W15", "start": "2026-12-14"},
        ],
        "matches": [
            [0, "M", "2026-11-03", "1st Round", 0, 1, False],
            [1, "Q", "2026-11-02", "QR1", 1, 0, False],
            [1, "M", "2026-11-06", "1st Round", 2, 1, False],
            [2, "M", "2026-12-16", "1st Round", 1, 0, False],
        ],
    }
    weeks = {
        "2026-10-12": {"older": (150, 500), "b": (50, 900)},
        "2026-11-02": {"primary": (51, 900), "b": (151, 490)},
        "2026-12-07": {"primary": (51, 900), "b": (151, 490)},
    }
    matches_before = [row.copy() for row in payload["matches"]]
    annotate_points_rules(payload, [{"player_key": "itf:c", "dob": "2012-11-04"}], weeks, {})

    older, top50, under14 = payload["players"]
    assert older["pointsExclusions"] == {0: "ITF play-down rule (WTA No. 150 on 2026-10-12)"}
    assert top50["pointsExclusions"] == dict.fromkeys((0, 1), "ITF play-down rule (WTA No. 50 on 2026-10-12)")
    assert under14["pointsExclusions"] == {1: "Age eligibility"}
    assert payload["matches"] == matches_before


def test_missed_wta_1000_candidates_use_the_original_entry_cutoff():
    ids = ("41", "46", "38")
    players = [{"key": f"wta:{identifier}", "wtaIds": (identifier,)} for identifier in ids]
    payload = {
        "players": [*players, {"key": "wta:opponent", "wtaIds": ("opponent",)}],
        "events": [
            {"key": "wuhan", "type": "WTA", "category": "WTA 1000", "start": "2026-10-12"},
            {"key": "finals", "type": "WTA", "category": "Finals", "start": "2026-11-08", "end": "2026-11-15"},
        ],
        "matches": [[0, "Q", "2026-10-10", "QR1", 3, 2, False]],
    }
    weeks = {
        "2026-09-14": {identifier: (int(identifier), 1000) for identifier in ids},
        "2026-10-12": {"41": (51, 900), "46": (40, 1000), "38": (38, 1100)},
        "2026-12-07": {"41": (78, 886), "46": (40, 1000), "38": (38, 1100)},
    }
    identities = [{"player_key": player["key"], "dob": "2001-01-03"} for player in players]
    annotate_points_rules(payload, identities, weeks, {}, entry_cutoffs={"wuhan": ("2026-09-14", 45, "entry list")})

    assert players[0]["commitmentCheck"]["events"] == [0]
    assert "commitmentCheck" not in players[1]
    assert "commitmentCheck" not in players[2]
    assert all("commitmentZeros" not in player for player in players)


def test_published_points_use_the_latest_covered_week_and_unambiguous_wta_ids():
    players = [{"wtaIds": ids} for ids in (("primary", "older"), ("other", "older"), ("legacy", "unique"), ())]
    weeks = {
        "2026-11-30": {"primary": (1, 150)},
        "2026-12-07": {"primary": (1, 120), "older": (2, 50), "unique": (3, 10)},
        "2026-12-14": {"primary": (1, 200)},
    }
    payload = {"players": players}

    annotate_published_points(payload, weeks, date(2026, 12, 10))

    assert payload["rankingDate"] == "2026-12-07"
    assert [player.get("rankingPoints") for player in players] == [None, None, 10, None]
