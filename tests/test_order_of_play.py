import json
from pathlib import Path

from publish_order_of_play import PlayerNames, itf_day, match_time, wta_side


def test_itf_keeps_official_round_and_unassigned_court_without_mens_player_data():
    schedule = [{
        "courtName": "Court 7",
        "matches": [{
            "schedule": "After Rest, Not Before 13:30, Court TBA",
            "matchDescription": "MSQ",
            "roundGroupDesc": "3rd Round",
            "roundCode": "16",
            "teams": [{"players": [{"givenName": "Placeholder", "familyName": "Player"}]}],
        }],
    }]
    day = itf_day("2026-12-15", "1100204850", 2606196, schedule, identities=None)
    assert day == {
        "date": "2026-12-15",
        "pdf": "https://www.world.tennis/en/tournament/order-of-play/print/"
        "?tournamentid=1100204850&orderOfPlayDayId=2606196",
        "courts": [{
            "name": "Court to be announced",
            "matches": [{"event": "MSQ", "round": "QR3", "timing": "after_before", "time": "13:30"}],
        }],
    }


def test_match_time_preserves_schedule_clock_and_tba():
    assert match_time("Starting at 9:00") == ("", "09:00")
    assert match_time("Not before 1:00 PM") == ("before", "13:00")
    assert match_time("After Rest, Time TBA") == ("after_tba", "")


def test_wta_alternatives_preserve_sides_and_full_names():
    assert wta_side(["G. Minnen OR G. Feistel"]) == [["G. Minnen"], ["G. Feistel"]]
    assert wta_side(["Wing OR HKG", "Liv Boulard OR", "Elsa Jacquemot", "Jessica Ponchet"]) == [
        ["Wing OR HKG", "Liv Boulard"], ["Elsa Jacquemot", "Jessica Ponchet"],
    ]


def test_abbreviated_player_details_require_a_unique_identity(tmp_path):
    aliases = tmp_path / "aliases.json"
    aliases.write_text(json.dumps([
        {"display_name": "Greet Minnen", "country": "BEL"},
        {"display_name": "Gina Feistel", "country": "POL"},
        {"display_name": "Greta Feistel", "country": "GER"},
    ]), encoding="utf-8")
    names = PlayerNames(aliases, session=None, inputs=None)
    names.ranks["Singles"] = {"greet minnen": {(186, "BEL")}, "gina feistel": {(283, "POL")}}
    assert names.player("G. Minnen", "", "", "WS") == {"name": "Greet Minnen", "flag": "be", "rank": 186}
    assert names.player("G. Feistel", "POL", "", "WS") == {"name": "Gina Feistel", "flag": "pl", "rank": 283}
    assert names.player("G. Feistel", "", "", "WS") == {"name": "G. Feistel"}


def test_first_published_schedules_cover_the_four_current_draws():
    data = json.loads((Path(__file__).resolve().parents[1] / "web/order-of-play.json").read_text(encoding="utf-8"))
    assert len(data) >= 4
    limoges = data["https://www.wtatennis.com/tournaments/1072/limoges-125/2026/player-list"]
    assert limoges["days"][-1]["date"] == "2026-12-16"
    assert len(limoges["days"][-1]["courts"][0]["matches"]) == 7
    assert limoges["days"][-1]["courts"][0]["matches"][-1]["teams"][0] == [
        {"name": "Greet Minnen", "flag": "be", "rank": 186},
        {"name": "Gina Feistel", "flag": "pl", "rank": 283, "alternative": True},
    ]
    for key in ("w-itf-per-2026-003", "w-itf-sgp-2026-006", "w-itf-bra-2026-018"):
        day = next(day for day in data[key]["days"] if day["date"] == "2026-12-15")
        assert day["courts"] and all(court["matches"] for court in day["courts"])
