import json
from datetime import UTC, date, datetime

import pytest

import main
from cloudflare import repair_entry_lists as repair
from populate_data import itf_load_new
from utils import expand_entry_lists_cache

PUNE = "w-itf-ind-2026-021"
OTHER = "w-itf-tun-2026-046"


@pytest.mark.parametrize("fresh", [True, False])
def test_repair_updates_only_the_selected_list_and_matches(tmp_path, monkeypatch, fresh):
    cloudflare = tmp_path / "cloudflare"
    data = cloudflare / ".local/collector-runs/fixture/data"
    data.mkdir(parents=True)
    monkeypatch.setattr(repair, "__file__", str(cloudflare / "repair_entry_lists.py"))
    monkeypatch.setattr(repair, "DATA_DIR", str(data))
    monkeypatch.setattr(repair, "madrid_today", lambda: date(2026, 12, 6))
    monkeypatch.setattr(itf_load_new, "DATA_DIR", str(data))
    monkeypatch.setattr(main, "utc_now", lambda: datetime(2026, 12, 6, 14, tzinfo=UTC))
    monkeypatch.setattr(main, "ENTRY_WITHDRAWALS_FILE", str(data / "entry_withdrawals.json"))
    monkeypatch.setattr(main, "_load_acceptance_state", dict)
    monkeypatch.setattr(main, "_save_acceptance_state", lambda state: None)
    monkeypatch.setattr(main, "get_wta_rankings_cached", lambda *_args, **_kwargs: [])
    requests = []
    monkeypatch.setattr(
        main, "get_itf_players", lambda key, _driver, **_kwargs: requests.append(key) or ([{}] if fresh else []),
    )
    player = {"name": "Fixture Player", "country": "ARG", "type": "MAIN", "pos": "1", "pos_num": 1}
    monkeypatch.setattr(main, "parse_itf_entry_list", lambda rows: [dict(player)] if rows else [])

    snapshot = {PUNE: {"name": "W35 Pune", "level": "W35", "week": "Week of December 21", "country": "IND",
                       "surface": "Hard", "startDate": "2026-12-21", "endDate": "2026-12-27"}}
    (data / "tournament_snapshot.json").write_text(json.dumps(snapshot), encoding="utf-8")
    cache = data / "entry_lists_cache.json"
    cache.write_text(json.dumps({OTHER: [player]}), encoding="utf-8")
    matches = data / "itf_matches_arg.csv"
    matches.write_text("tournamentId,matchId,date\n1100204846,1183802540,2026-12-05\n", encoding="utf-8")

    if not fresh:
        with pytest.raises(ValueError, match="No fresh ITF list"):
            repair.repair_entry_lists([PUNE])
        assert json.loads(cache.read_text(encoding="utf-8")) == {OTHER: [player]}
        assert "2026-12-05" in matches.read_text(encoding="utf-8")
    else:
        repair.repair_entry_lists([PUNE])
        entries = expand_entry_lists_cache(json.loads(cache.read_text(encoding="utf-8")))
        assert set(entries) == {PUNE, OTHER}
        assert {key: entries[OTHER][0].get(key) for key in player} == player
        assert entries[PUNE][0]["name"] == player["name"]
        assert "2026-12-03" in matches.read_text(encoding="utf-8-sig")
    assert requests == [PUNE]
