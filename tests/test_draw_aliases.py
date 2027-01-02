import json
import sqlite3
from contextlib import closing
from datetime import date, timedelta
from unittest.mock import Mock

from canonical_data import PlayerIdentityIndex, PlayerRecord, load_player_rows, write_player_rows
from cloudflare.draw_aliases import (
    REGISTRY,
    DrawPlayer,
    archive_players,
    compare_draw_id_detection,
    draw_tournament_names,
    live_draw_players,
    new_unlinked_draw_players,
    review_wta_directory,
    saved_draw_players,
    update_draw_registry,
)


def player(source, identifier, name, country="FRA"):
    return DrawPlayer(source, identifier, name, country, "Sample MDS")


def test_directory_links_unique_full_names_and_keeps_ambiguous_names_for_review(tmp_path):
    path = tmp_path / REGISTRY
    write_player_rows(path, [])
    disha = player("itf", "800565717", "Disha Behera", "IND")
    shinde = player("itf", "800656713", "Prisha Nikhil Shinde", "IND")
    riddhi = player("itf", "800656861", "RIDDHI SHINDE", "IND")
    linked = player("itf", "800100001", "Alice Green")
    update_draw_registry(path, [disha, shinde, riddhi, linked, player("wta", "123458", "Alice Green")], [])
    saved = path.read_bytes()
    today = date(2026, 12, 27)
    queries = []

    def search(path, params):
        assert path == "/wta-directory"
        queries.append((params["name"], params["page"]))
        results = {
            "shinde": [[(336987, "Prisha Nikhil Shinde", "IND"), (336988, "Riddhi Shinde", "IND")],
                       [(123459, "Prisha Nikhil Shinde", "USA"), (123460, "Riddhi Shinde", "IND")]],
            "behera": [[(335401, "Disha Behera", "IND")]],
        }[params["name"]]
        content = [{"id": pid, "fullName": name, "countryCode": country}
                   for pid, name, country in results[params["page"]]]
        return {
            "pageInfo": {"page": params["page"], "numPages": len(results)}, "content": content,
        }

    client = Mock(paced_request=search)
    aliases = update_draw_registry(path, [shinde, riddhi], [])
    aliases["first_played"] = {p.identifier: "2026-12-13" for p in (disha, shinde, riddhi)}
    aliases["unavailable"] = []
    cache = review_wta_directory(tmp_path, client, aliases, {}, today)
    assert queries == [("shinde", 0), ("shinde", 1), ("behera", 0)]
    review = new_unlinked_draw_players(tmp_path, aliases["unlinked"])
    assert {row["id"]: row["candidate_ids"] for row in review} == {riddhi.identifier: ["123460", "336988"]}
    assert aliases["linked"] == 2
    assert path.read_bytes() != saved
    index = PlayerIdentityIndex(load_player_rows(path))
    assert index.by_itf_id[disha.identifier].wta_id == "335401"
    assert index.by_itf_id[shinde.identifier].wta_id == "336987"
    assert index.by_itf_id[shinde.identifier].wta_name == "Prisha Nikhil Shinde"
    assert not index.by_itf_id[riddhi.identifier].wta_id
    assert set(cache) == {riddhi.identifier}
    saved = path.read_bytes()
    repeat = update_draw_registry(path, [shinde, riddhi], [])
    repeat["unavailable"] = []
    assert review_wta_directory(tmp_path, client, repeat, cache, today) == cache
    assert repeat["directory"]["requests"] == 0
    assert not new_unlinked_draw_players(tmp_path, repeat["unlinked"])
    assert len(repeat["unlinked"]) == 1
    assert path.read_bytes() == saved


def test_directory_links_cached_exact_matches_but_preserves_id_and_name_conflicts(tmp_path):
    path = tmp_path / REGISTRY
    candidates = [
        ("800100001", "Alicia Lopez", "ARG", "123450"),
        ("800100002", "Maria Diaz", "ARG", "123451"),
        ("800100003", "Maria Diaz", "ESP", "123452"),
        ("800100004", "Julia Gomez", "ARG", "123457"),
        ("800100005", "Sofia Castro", "ARG", "123453"),
        ("800100006", "Ana Green", "", "123454"),
    ]
    records = [{"player_key": "wta:123456", "wta_id": "123456", "display_name": "Other player",
                "additional_wta_ids": ["123457"]}]
    prior = {}
    for pid, name, country, wid in candidates:
        records.append({"player_key": "itf:" + pid, "itf_id": pid, "display_name": f"{name} ({country})",
                        "itf_name": name, "country": country})
        prior[pid] = {"name": name, "country": country, "firstPlayed": "2026-12-10",
                      "checked": "2026-12-25", "matches": {wid: name}}
    write_player_rows(path, records)
    aliases = update_draw_registry(path, [], [])
    aliases["unavailable"] = []
    aliases["unlinked"].append({"id": "800100005", "source": "itf", "candidate_ids": ["123455"]})
    client = Mock()
    cache = review_wta_directory(tmp_path, client, aliases, prior, date(2026, 12, 27))
    client.paced_request.assert_not_called()
    assert aliases["linked"] == 1
    updated = PlayerIdentityIndex(load_player_rows(path))
    assert updated.by_itf_id["800100001"].wta_id == "123450"
    assert set(cache) == set(prior) - {"800100001"}
    assert {r["id"] for r in aliases["unlinked"]} == set(cache)
    assert all(not updated.by_itf_id[pid].wta_id for pid in cache)


def test_directory_retries_incomplete_searches_and_rechecks_empty_results(tmp_path):
    path = tmp_path / REGISTRY
    write_player_rows(path, [])
    players = [player("itf", "800662916", "Aakruti Narayan Sonkusare", "IND"),
               player("itf", "800855977", "Prarthana Khedkar", "IND")]
    today = date(2026, 12, 27)
    client = Mock()
    none = {"pageInfo": {"page": 0, "numPages": 0}, "content": []}
    found = {
        "pageInfo": {"page": 0, "numPages": 1},
        "content": [{"id": 334366, "fullName": "Aakruti Sonkusa Narayan Sonkusare", "countryCode": "IND"}],
    }
    client.paced_request.side_effect = [{"providerStatus": 429}, found, none, found, none]
    aliases = update_draw_registry(path, players, [])
    aliases["unavailable"] = []
    aliases["first_played"] = {p.identifier: "2026-12-13" for p in players}
    pending = review_wta_directory(tmp_path, client, aliases, {}, today)
    assert all("checked" not in item for item in pending.values())
    assert "429" in aliases["unavailable"][0]
    cache = review_wta_directory(tmp_path, client, aliases, pending, today)
    assert cache["800662916"]["matches"] == {"334366": "Aakruti Sonkusa Narayan Sonkusare"}
    assert cache["800855977"]["matches"] == {}
    repeat = update_draw_registry(path, players, [])
    repeat["unavailable"] = []
    review_wta_directory(tmp_path, client, repeat, cache, today + timedelta(days=29))
    assert repeat["directory"]["requests"] == 0
    review_wta_directory(tmp_path, client, repeat, cache, today + timedelta(days=30))
    assert repeat["directory"]["requests"] == 2
    assert not new_unlinked_draw_players(tmp_path, repeat["unlinked"])


def test_directory_waits_fourteen_days_from_first_played_singles_match(tmp_path):
    path = tmp_path / REGISTRY
    write_player_rows(path, [])
    players = [player("itf", "800100001", "Bea One"), player("itf", "800100002", "Una Two"),
               player("itf", "800100003", "Alice Three")]
    (tmp_path / "itf_matches_arg.csv").write_text(
        "matchType,tournamentId,matchId,date,draw,result,tournamentName,winnerId,loserId,resultStatusDesc\n"
        "ITF,1,1,2026-11-01,Q,W/O,Example,800100003,800100001,Walkover\n"
        "ITF,1,2,2026-11-02,M,-,Example,800100003,,Bye\n"
        "ITF,1,3,2026-11-03,D,6-4 6-4,Example,800100003,800100001,\n"
        "ITF,2,4,2026-12-13,Q,6-4 6-4,Example,800100001,800100002,\n"
        "ITF,2,5,2026-12-14,M,6-4 6-4,Example,800100001,800100004,\n", encoding="utf-8",
    )
    client = Mock()
    client.paced_request.return_value = {"pageInfo": {"page": 0, "numPages": 0}, "content": []}
    aliases = update_draw_registry(path, players, [])
    aliases["unavailable"] = []
    legacy = {"800100001": {"checked": "2026-12-15", "name": "Bea One", "country": "FRA", "matches": {}}}
    cache = review_wta_directory(tmp_path, client, aliases, legacy, date(2026, 12, 26))
    assert aliases["directory"]["waiting_for_match"] == 1
    assert aliases["directory"]["waiting_for_14_days"] == 2
    assert set(cache) == {"800100001", "800100002"}
    assert [row["search_pending"] for row in aliases["unlinked"]] == [
        "Eligible from 2026-12-27", "Eligible from 2026-12-27", "Waiting for a played singles match",
    ]
    client.paced_request.assert_not_called()
    (tmp_path / "itf_matches_arg.csv").unlink()
    cache = review_wta_directory(tmp_path, client, aliases, cache, date(2026, 12, 27))
    assert aliases["directory"]["checked"] == 2
    assert all("search_pending" not in row for row in aliases["unlinked"][:2])
    assert {call.args[1]["name"] for call in client.paced_request.call_args_list} == {"one", "two"}
    assert all(item["firstPlayed"] == "2026-12-13" for item in cache.values())


def test_draws_add_aliases_and_link_both_providers_without_replacing_manual_display(tmp_path):
    path = tmp_path / "aliases.json"
    write_player_rows(path, [{"player_key": "wta:123456", "wta_id": "123456", "wta_name": "Sophie Martin",
                              "display_name": "Sophie M.", "country": "FRA"}])
    current = [player("itf", "800100001", "Sophie Martin"), player("itf", "800100002", "Élise de Beaufort"),
               player("wta", "123457", "Elise de Beaufort"), player("wta", "123458", "Alice Green", "GBR"),
               player("itf", "800100004", "Léa D'Amico")]
    archive = [player("itf", "800100003", "Alice Green", "GBR"), player("itf", "800100005", "Past Player")]
    result = update_draw_registry(path, current, [], archive)
    index = PlayerIdentityIndex(load_player_rows(path))
    assert (result["checked"], result["added"], result["linked"], result["missing_aliases"]) == (5, 3, 3, [])
    assert index.by_itf_id["800100001"].display_name == "Sophie M."
    assert index.by_wta_id["123457"] == index.by_itf_id["800100002"]
    assert index.by_wta_id["123457"].display_name == "Élise de Beaufort"
    assert index.by_wta_id["123458"].itf_id == "800100003"
    assert index.by_itf_id["800100004"].display_name == "Léa D'Amico"
    assert "800100005" not in index.by_itf_id
    saved = path.read_bytes()
    result = update_draw_registry(path, current, [], archive)
    assert (result["added"], result["linked"]) == (0, 0)
    assert path.read_bytes() == saved


def test_namesakes_remain_separate_and_missing_ids_or_names_are_reported(tmp_path):
    path = tmp_path / "aliases.json"
    write_player_rows(path, [])
    current = [player("itf", "800100001", "Sophie Martin"), player("wta", "123456", "Sophie Martin"),
               player("itf", "800100002", "Sophie Martin"), player("wta", "123457", "S. Martin"),
               player("itf", "", "Brigitte Bernard")]
    result = update_draw_registry(path, current, [])
    index = PlayerIdentityIndex(load_player_rows(path))
    assert len(index.records) == 3
    assert index.by_itf_id["800100002"].presentation_name == "Sophie Martin"
    assert not index.by_wta_id["123456"].itf_id
    assert {row["id"] for row in result["missing_aliases"]} == {"", "123457"}
    assert any(row.get("candidate_ids") == ["800100001", "800100002"] for row in result["unlinked"])


def test_wta_pdf_without_country_uses_only_unique_registered_full_names(tmp_path):
    path = tmp_path / "aliases.json"
    write_player_rows(path, [
        {"player_key": "wta:123456", "wta_id": "123456", "itf_id": "800100001",
         "display_name": "Sophie Martin", "aliases": ["Sophie Martin-Dupont"], "country": "FRA"},
        {"player_key": "wta:123457", "wta_id": "123457", "display_name": "Marie Dubois", "country": "FRA"},
        {"player_key": "wta:123458", "wta_id": "123458", "display_name": "Marie Dubois (WTA 123458)",
         "wta_name": "Marie Dubois", "country": "CAN"},
    ])
    before = path.read_bytes()
    current = [player("wta", "", name, "") for name in (
        "Sophie Martin", "Sophie Martin-Dupont", "Marie Dubois", "S. Martin", "Martin",
    )]
    current.append(player("wta", "", "Sophie Martin", "USA"))
    result = update_draw_registry(path, current, [])
    assert [row["name"] for row in result["missing_aliases"]] == [
        "Marie Dubois", "S. Martin", "Martin", "Sophie Martin",
    ]
    assert result["unlinked"] == []
    assert path.read_bytes() == before


def test_ignored_itf_id_keeps_its_draw_alias_without_linking_or_review(tmp_path):
    path = tmp_path / "aliases.json"
    write_player_rows(path, [{"player_key": "wta:329083", "wta_id": "329083", "display_name": "Daianne Hayashida",
                              "country": "PER"}])
    current = [player("itf", "800886413", "Daianne Hayashida", "PER")]
    result = update_draw_registry(path, current, [])
    index = PlayerIdentityIndex(load_player_rows(path))
    assert index.by_itf_id["800886413"].player_key == "itf:800886413"
    assert not index.by_wta_id["329083"].itf_id
    assert result["missing_aliases"] == result["unlinked"] == []


def test_reviewed_secondary_ids_attach_without_a_new_alias_or_unreviewed_merge(tmp_path):
    path = tmp_path / "aliases.json"
    write_player_rows(path, [
        {"player_key": "wta:123456", "wta_id": "123456", "display_name": "Manual Martin", "itf_id": "800100001"},
        {"player_key": "wta:123458", "wta_id": "123458", "display_name": "Alice Green", "country": "GBR"},
        {"player_key": "itf:800100002", "itf_id": "800100002", "display_name": "Alice M. Green", "country": "GBR",
         "itf_name": "Alice Green"},
    ])
    verified = [PlayerRecord("wta:123456", "Sophie Martin", wta_id="123456", itf_id="800100001",
                             additional_wta_ids=("123457",))]
    current = [player("wta", "123457", "S. Martin"), player("wta", "123458", "Alice Green", "GBR")]
    result = update_draw_registry(path, current, verified)
    index = PlayerIdentityIndex(load_player_rows(path))
    assert result["added"] == 0
    assert index.by_wta_id["123457"].display_name == "Manual Martin"
    assert index.by_wta_id["123458"] != index.by_itf_id["800100002"]
    assert result["unlinked"][0]["candidate_ids"] == ["800100002"]


def test_archived_player_country_does_not_override_an_accepted_identity(tmp_path):
    path = tmp_path / "aliases.json"
    write_player_rows(path, [{"player_key": "wta:123456", "display_name": "Mia Wan", "country": "TPE",
                              "wta_id": "123456", "wta_name": "Mia Wan"}])
    current = [player("itf", "800100001", "Mia Wan", "AUS")]
    archive = [player("wta", "123456", "Mia Wan", "AUS")]
    result = update_draw_registry(path, current, [], archive)
    assert result["linked"] == 0
    assert result["unlinked"][0]["candidate_ids"] == ["123456"]


def test_saved_draws_read_official_itf_spelling_and_both_doubles_members(tmp_path):
    person = {"playerId": 800100002, "givenName": "Élise", "familyName": "de Beaufort", "nationality": "FRA"}
    match = {"teams": [{"player": person}, {"players": [person]}]}
    group = {"rounds": [{"matches": [match]}]}
    raw = {"12_M_0": {"data": {"koGroups": [group]}}}
    (tmp_path / "itf_drawsheets_cache.json").write_text(json.dumps(raw), encoding="utf-8")
    members = [{"id": "123456", "name": "MARTIN, Sophie"}, {"id": "123457", "name": "Anne Jones"}]
    draws = {"wta-event": {"meta": {}, "draws": {"MDD": {"players": [{"members": members}]}}}}
    (tmp_path / "draws_store_cache.json").write_text(json.dumps(draws), encoding="utf-8")
    assert {(p.identifier, p.name) for p in saved_draw_players(tmp_path)} == {
        ("800100002", "Élise de Beaufort"), ("123456", "Sophie Martin"), ("123457", "Anne Jones"),
    }


def test_provider_draw_ids_get_calendar_names_for_review(tmp_path):
    itf_key = "w-itf-ind-2026-021"
    calendar = [
        {"source": "ITF", "tournamentKey": itf_key, "name": "W35 Pune"},
        {"source": "WTA", "tournamentKey": "wta:1072:2026", "name": "WTA 125 Limoges"},
    ]
    (tmp_path / "calendar_snapshot.json").write_text(json.dumps(calendar), encoding="utf-8")
    (tmp_path / "itf_event_filters_cache.json").write_text(json.dumps({itf_key: 1100205943}), encoding="utf-8")

    class DrawFeed:
        def call(self, method, path):
            assert (method, path) == ("GET", "/draw-identities/itf")
            return {"draws": [{"event": "1100205943_M_0", "type": "MDS",
                               "playedIds": ["800100002"], "resultsSavedAt": "2026-12-13T23:15:00Z",
                               "players": [{"id": "800100002", "name": "Sample Player", "country": "IND"}]}],
                    "next": None}

    names = draw_tournament_names(tmp_path)
    assert names["wta"]["1072:2026"] == "WTA 125 Limoges"
    assert list(live_draw_players(DrawFeed(), "itf", names["itf"])) == [
        DrawPlayer("itf", "800100002", "Sample Player", "IND", "W35 Pune MDS", "2026-12-14"),
    ]
    shadow = {"itf": set()}
    assert list(live_draw_players(DrawFeed(), "itf", names["itf"], shadow))
    assert shadow == {"itf": None}  # The old Worker still supplies the existing roster.


def test_worker_detection_compares_same_live_ids_and_reports_native_only_reviews(tmp_path):
    write_player_rows(tmp_path / "player_aliases_wta_itf.json", [
        {"player_key": "itf:800100005", "display_name": "Known Player", "itf_id": "800100005",
         "additional_itf_ids": ["800100001"]},
    ])
    live = [player("itf", identifier, name) for identifier, name in (
        ("800100001", "Known Player"), ("800100002", "Worker And Collector"), ("800100003", "Collector Only"),
        ("800886413", "Ignored Player"),
    )]
    shadow = {"itf": {"800100001", "800100002", "800886413"}, "wta": None}
    review = [{"source": "itf", "id": identifier} for identifier in ("800100002", "800100004")]
    assert compare_draw_id_detection(tmp_path, live, shadow, review) == {
        "itf": {"status": "compared", "live_ids": 3, "worker_new_ids": 2, "collector_new_ids": 2,
                "worker_only_ids": ["800100001"], "collector_only_ids": ["800100003"],
                "worker_ids_for_review": ["800100002"], "review_ids_outside_worker_draws": ["800100004"]},
        "wta": {"status": "unavailable"},
    }


def test_archive_uses_official_ids_and_skips_legacy_wta_slam_ids(tmp_path):
    db = tmp_path / "points.sqlite"
    side = [[["800100003", "Alice Green", "GBR"]]]
    with closing(sqlite3.connect(db)) as connection, connection:
        connection.execute("CREATE TABLE wtarg_match_archive(source, draw, category, participants_json, "
                           "winner_side, status, played_on, end_date)")
        connection.executemany("INSERT INTO wtarg_match_archive VALUES (?,?,?,?,?,?,?,?)", [
            ("itf", "MDS", "W50", json.dumps(side), 1, "completed", None, "2026-12-13"),
            ("itf", "QS", "W50", json.dumps(side), 1, "walkover", "2026-11-01", "2026-11-08"),
            ("itf", "QS", "W50", json.dumps(side), 1, "retired", "2026-12-06", "2026-12-13"),
            ("wta", "QS", "Grand Slam", json.dumps([[["123457", "Alice Green", "GBR"]]]),
             1, "completed", None, "2026-12-06"),
        ])
    assert [(p.source, p.identifier, p.played_on) for p in archive_players(db)] == [
        ("itf", "800100003", "2026-12-06"),
    ]
