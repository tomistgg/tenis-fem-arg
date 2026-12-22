import json
from datetime import date
from types import SimpleNamespace

from canonical_data import PlayerIdentityIndex
from cloudflare.import_operational import _Import
from cloudflare.tournament_strength_backfill import apply_reviewed_metrics
from html_generator import _wtn_tstrength_rows
from tstrength import import_saved_ranking_strength, verified_draw_players
from utils import compress_tstrength_cache, expand_tstrength_cache


def match(index, first, second, *, round_id="1", state="F"):
    return {"MatchID": f"LS{index:03}", "DrawMatchType": "S", "DrawLevelType": "M", "MatchState": state,
            "RoundID": round_id, "PlayerIDA": str(first), "PlayerIDB": str(second),
            "PlayerNameLastA": f"Player {first}", "PlayerNameLastB": f"Player {second}"}


def test_main_strength_waits_for_the_declared_field_and_deduplicates_names_by_id():
    edition = {"level": "WTA 125", "drawSize": 24}
    matches = [match(i, i * 2 - 1, i * 2) for i in range(1, 13)]
    final = match(30, 1, 3, round_id="F")
    final["PlayerNameLastA"] = "Alternate spelling"
    assert verified_draw_players(edition, "MD", [*matches[:11], final]) == []
    players = verified_draw_players(edition, "MD", [*matches, final])
    assert len(players) == 24
    assert "Alternate spelling" not in players


def test_worker_strength_import_preserves_accepted_scores_and_adds_verified_draws(tmp_path):
    archive = tmp_path / "tstrength_cache.json"
    accepted = {"id": "1072", "name": "LIMOGES 125", "year": "2026", "level": "WTA 125", "startDate": "2026-12-14",
                "draw": "MD", "rankingWeek": "2026-12-14", "rankings": list(range(101, 133)), "playerCount": 32,
                "gm": 116.1, "hm": 115.8, "participantsLocked": True, "drawComplete": True}
    archive.write_text(json.dumps(compress_tstrength_cache([accepted])), encoding="utf-8")
    qualifying = {**accepted, "draw": "Q", "rankingWeek": "2026-12-07", "rankings": [300] * 8,
                  "playerCount": 8, "gm": 300, "hm": 300, "verifiedRoster": True}
    invalid = {**qualifying, "id": "99", "rankings": []}

    def read(method, path, *, public):
        assert (method, path, public) == ("GET", "/wtarg/v1/ranking-strength/2026", True)
        return {"snapshot": {"rows": [{**accepted, "verifiedRoster": True, "gm": 120}, invalid, qualifying]}}

    client = SimpleNamespace(call=read)
    today = date(2026, 12, 22)
    assert import_saved_ranking_strength(archive, client, today=today) == 1
    result = expand_tstrength_cache(json.loads(archive.read_bytes()))
    assert len(result) == 2
    assert result[0]["gm"] == accepted["gm"]
    assert result[1]["rankings"] == qualifying["rankings"]
    assert result[1]["rankingWeek"] == qualifying["rankingWeek"]
    assert import_saved_ranking_strength(archive, client, today=today) == 0


def test_reviewed_ranking_revision_is_additive_and_wtn_qualifying_is_separate(tmp_path):
    reviewed, accepted = tmp_path / "reviewed", tmp_path / "accepted"
    reviewed.mkdir()
    accepted.mkdir()
    previous = {"id": "1", "name": "Example", "year": "2026", "draw": "MD", "participantsLocked": True,
                "playerCount": 2, "rankings": [50, 100], "hm": 66.7, "gm": 70.7, "wtnPlayerCount": 0}
    corrected = {**previous, "playerCount": 3, "rankings": [50, 100, 150], "hm": 81.8, "gm": 90.9,
                 "verifiedRoster": True, "historicalRecovery": True, "metricVersion": 2, "rankingWeek": "2026-10-12"}
    wtn_key = "https://www.wtatennis.com/tournaments/1/example/2026/player-list"
    wtn = {"status": "complete", "playerCount": 2, "wtnPlayerCount": 2, "wtn_gm": 12.5,
           "rosterHash": "event-roster", "startDate": "2026-10-12", "historicalRecovery": True}
    files = {"tstrength_cache.json": compress_tstrength_cache([previous]), "main_draw_wtn_gm.json": {wtn_key: wtn},
             "draw_fetch_errors.json": [], "itf_blocked_responses.json": [], "main_draw_wtn_errors.json": []}
    for filename, rows in files.items():
        (accepted / filename).write_text(json.dumps(rows), encoding="utf-8")
    (reviewed / "tstrength_cache.json").write_text(json.dumps(compress_tstrength_cache([corrected])), encoding="utf-8")
    (reviewed / "main_draw_wtn_gm.json").write_text(json.dumps({
        wtn_key: {**wtn, "wtn_gm": 20}, wtn_key + "#qualifying": {**wtn, "draw": "QS"},
    }), encoding="utf-8")

    def metrics():
        importer = _Import(accepted, PlayerIdentityIndex([]), lambda _key, _metadata: "example", "2026-12-08T00:00:00Z")
        importer.metrics()
        return importer.tables["wtarg_tournament_metrics"]

    before = metrics()
    assert apply_reviewed_metrics(reviewed, accepted) == {"ranking_scores": 1, "wtn_scores": 1}
    assert apply_reviewed_metrics(reviewed, accepted) == {"ranking_scores": 0, "wtn_scores": 0}
    after = metrics()
    assert all(row in after for row in before)
    assert any(row["version"] == 2 and row["expected_count"] == 3 for row in after)
    scores = expand_tstrength_cache(json.loads((accepted / "tstrength_cache.json").read_bytes()))
    assert scores[0]["playerCount"] == 3
    wtn_rows = _wtn_tstrength_rows(json.loads((accepted / "main_draw_wtn_gm.json").read_bytes()))
    assert [(row["draw"], row["gm"]) for row in wtn_rows] == [("MD", 12.5), ("Q", 12.5)]
