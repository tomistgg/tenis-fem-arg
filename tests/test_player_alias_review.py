import hashlib
import json

import pytest

from canonical_data import PlayerIdentityIndex
from cloudflare.player_alias_review import Review, review_data, saved_registry


def write_singles(folder, *players):
    rows = ["matchType,draw,date,tournamentName,roundName,winnerId,loserId,winnerName,loserName,result"]
    for identifier, score in players:
        rows.append(f"ITF,M,2026-01-05,W15 Test,R32,{identifier},800099,Player,Opponent,{score}")
    (folder / "itf_matches_arg.csv").write_text("\n".join(rows), encoding="utf-8")


def test_itf_queue_uses_all_provider_ids_and_normalized_names(tmp_path):
    index = PlayerIdentityIndex([
        {"itf_id": "800001", "display_name": "Ana Díaz", "country": "ARG", "aliases": ["Ana Maria Diaz"]},
        {"itf_id": "800002", "display_name": "Already matched", "additional_wta_ids": ["12"]},
        {"wta_id": "13", "display_name": "Another player", "itf_id": "800003"},
    ])
    directory = [
        {"id": 10, "fullName": "Ana Diaz", "countryCode": "ARG"},
        {"id": 11, "fullName": "Ana Maria Diaz", "countryCode": "ESP"},
    ]
    write_singles(tmp_path, ("800001", "6-4 6-4"), ("800002", "6-2 6-4"), ("800003", "6-0 6-3"))
    data = review_data(index, directory, match_dirs=(tmp_path,))
    assert [p["id"] for p in data["players"]] == ["800001"]
    assert data["players"][0]["candidates"] == ["10", "11"]
    assert {p["id"]: p.get("linked") for p in data["wta"]}["12"] == "800002"


def test_latest_release_adds_missing_players_without_reopening_local_or_published_links(tmp_path):
    local = PlayerIdentityIndex([
        {"display_name": "Published link", "itf_id": "800001"},
        {"display_name": "Local link", "itf_id": "800002", "wta_id": "12", "additional_itf_ids": ["800003"]},
        {"display_name": "Former owner", "itf_id": "800006"},
    ])
    rows = [
        {"display_name": "Published link", "itf_id": "800001", "wta_id": "11"},
        {"display_name": "Local link", "itf_id": "800002"},
        {"display_name": "Local link", "itf_id": "800003"},
        {"display_name": "New player", "itf_id": "800004"},
        {"display_name": "New player", "itf_id": "800005", "wta_id": "15"},
        {"display_name": "Former owner", "itf_id": "800006", "wta_id": "12"},
    ]
    for label, date, data in [("new", "2027-01-02", rows), ("old", "2027-01-01", [])]:
        content = json.dumps(data).encode()
        (tmp_path / f"published-{label}.json").write_bytes(content)
        resource = {"bytes": len(content), "sha256": hashlib.sha256(content).hexdigest()}
        manifest = {"sourceFrozenAt": date, "resources": {"identities": resource}}
        (tmp_path / f"published-{label}.manifest.json").write_text(json.dumps(manifest), encoding="utf-8")
    write_singles(tmp_path, *((f"80000{i}", "6-2 6-4") for i in range(1, 7)))
    result = review_data(local, [], published=saved_registry(tmp_path), match_dirs=(tmp_path,))
    assert [row["id"] for row in result["players"]] == ["800004", "800006"]
    assert {row["id"]: row["linked"] for row in result["wta"]} == {"11": "800001", "12": "800002", "15": "800005"}
    (tmp_path / "published-new.json").write_bytes(b"[]")
    with pytest.raises(ValueError, match="checksum"):
        saved_registry(tmp_path)


def test_queue_requires_played_senior_singles_and_keeps_saved_decisions(tmp_path, monkeypatch):
    index = PlayerIdentityIndex([
        {"itf_id": "800001", "display_name": "Alternate"},
        {"itf_id": "800002", "display_name": "Walkover"},
        {"itf_id": "800003", "display_name": "Qualifying"},
        {"itf_id": "800004", "display_name": "Cup player"},
        {"itf_id": "800005", "display_name": "Reviewed"},
        {"itf_id": "800006", "display_name": "Archived"},
        {"itf_id": "800007", "display_name": "WTA qualifying"},
        {"itf_id": "800008", "display_name": "ITF main draw"},
        {"itf_id": "800009", "display_name": "ITF qualifying only"},
        {"itf_id": "800010", "display_name": "Archived WTA qualifying"},
    ])
    write_singles(tmp_path, ("800002", "W/O"), ("800008", "6-4 2-1 RET"))
    with (tmp_path / "itf_matches_arg.csv").open("a", encoding="utf-8") as rows:
        rows.write("\nITF,Q,2026-01-05,W15 Test,QR1,800009,800099,Player,Opponent,6-4 6-2\n")
    (tmp_path / "wta_matches_arg.csv").write_text(
        "matchType,draw,date,tournamentName,roundName,winnerId,loserId,winnerName,loserName,result\n"
        "WTA,Q,2002-02-18,Bogota,QR1,800007,800099,Player,Opponent,6-4 6-2\n",
        encoding="utf-8",
    )
    (tmp_path / "manually_added_matches.csv").write_text(
        "matchType,date,tournamentName,roundName,winnerId,loserId,winnerName,loserName,result\n"
        "Fed/BJK Cup,1979-05-06,World Group,Last 16,a,b,Opponent,Cup player,6-4 6-3\n"
        "Fed/BJK Cup,1979-05-06,World Group,Last 16,a,b,Opponent,Alternate / Partner,6-2 6-1\n",
        encoding="utf-8",
    )
    monkeypatch.setattr("cloudflare.player_alias_review.read_history_index", lambda root: {"2026": []})
    history = (
        [["w-itf-first", "W15 Test", "2026-02-02"], ["w-itf-second", "W15 Test", "2026-03-02"],
         ["legacy-wta-2026-294", "Bogota", "2026-04-06"]],
        [["itf:800006", "Archived"], ["itf:800099", "Opponent"], ["itf:800002", "Walkover"],
         ["itf:800003", "Qualifying"], ["itf:800010", "Archived WTA qualifying"]],
        [[0, "MDS", "R32", 0, 1, "64 62"], [0, "MDS", "R32", 2, 1, "W/O"],
         [1, "QS", "QR1", 0, 1, "62 62"], [1, "QS", "QR1", 3, 1, "64 64"],
         [2, "QS", "QR1", 4, 1, "64 61"]],
        {"itf:800006": [0, 2], "itf:800002": [1], "itf:800003": [3], "itf:800010": [4]},
    )
    monkeypatch.setattr("cloudflare.player_alias_review.read_history", lambda root, year: history)
    data = review_data(index, [], tmp_path, match_dirs=(tmp_path,), decisions={"800005": ""})
    matches = {p["id"]: p["singles"] for p in data["players"]}
    assert set(matches) == {"800004", "800005", "800006", "800007", "800008", "800010"}
    assert matches["800004"]["date"] == "1979-05-06"
    assert matches["800005"] is None
    assert matches["800006"]["week"] == "2026-02-02"
    assert matches["800007"]["round"] == "QR1"
    assert matches["800008"]["score"] == "6-4 2-1 RET"
    assert matches["800010"]["event"] == "Bogota"


def test_applied_matches_remain_visible_without_reopening_the_decision(tmp_path):
    index = PlayerIdentityIndex([{"itf_id": "800001", "wta_id": "10", "display_name": "Reviewed player"}])
    decisions = {"800001": "10"}
    data = review_data(index, [], decisions=decisions)
    assert data["players"][0]["applied"]
    path = tmp_path / "decisions.json"
    path.write_text(json.dumps(decisions), encoding="utf-8")
    review = Review(data, path)
    with pytest.raises(ValueError, match="Unknown ITF player"):
        review.save({"itf_id": "800001", "wta_id": None, "previous": "10"})
    assert review.decisions == decisions


def test_decisions_persist_and_reject_duplicate_and_stale_links(tmp_path):
    data = {"players": [{"id": "800001"}, {"id": "800002"}], "wta": [{"id": "13", "linked": "800003"}]}
    path = tmp_path / "decisions.json"
    first = {"itf_id": "800001", "wta_id": "10", "previous": None}
    second = {**first, "itf_id": "800002"}
    Review(data, path).save(first)
    review = Review(data, path)
    with pytest.raises(ValueError, match="already selected"):
        review.save(second)
    with pytest.raises(ValueError, match="another ITF player"):
        review.save({**second, "wta_id": "13"})
    with pytest.raises(ValueError, match="another tab"):
        review.save({**first, "wta_id": "11"})
    assert json.loads(path.read_bytes()) == {"800001": "10"}
    review.save({**first, "previous": "10", "wta_id": None})
    review.save({**second, "wta_id": ""})
    assert Review(data, path).decisions == {"800002": ""}
