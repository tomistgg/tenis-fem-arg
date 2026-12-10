import json
from datetime import date, datetime
from pathlib import Path

import pytest

import site_renderer
from site_renderer import (
    _calendar_inputs,
    _entry_inputs,
    _ranking_inputs,
    _tournament_inputs,
    _visible_schedule_monday_map,
)
from time_utils import NEW_YORK
from utils import compress_calendar_snapshot, compress_draws_store_cache


@pytest.mark.parametrize(
    ("week_label", "start_date", "expected_monday"),
    [
        ("Week of January 18", "2027-01-17", "2027-01-18"),
        ("Week of January 25", "2027-01-17", "2027-01-25"),
        ("Week of May 31", "2027-05-23", "2027-05-31"),
        ("Week of December 29", "2026-01-01", "2025-12-29"),
        ("Week of January 4", "2026-12-31", "2027-01-04"),
        ("Legacy week", "2026-11-04", "2026-11-02"),
    ],
)
def test_calendar_uses_displayed_week_instead_of_tournament_start(tmp_path, week_label, start_date, expected_monday):
    snapshot = [{
        "week_label": week_label, "column": "gs", "continent": "europe",
        "name": "Grand Slam", "startDate": start_date,
    }]
    (tmp_path / "calendar_snapshot.json").write_text(
        json.dumps(compress_calendar_snapshot(snapshot)), encoding="utf-8"
    )

    weeks = _calendar_inputs(tmp_path)

    assert [(week["week_label"], week["monday_date"]) for week in weeks] == [(week_label, expected_monday)]


def test_website_build_applies_the_same_draw_cutoff_to_wta_and_itf(tmp_path, monkeypatch):
    wta = "https://www.wtatennis.com/tournaments/2056/angers-125/2026/player-list"
    itf = "w-itf-per-2026-001"
    end = "2026-12-06T00:00:00"
    stored = {
        wta: {"name": "Angers", "endDate": end},
        itf: {"name": "Lima", "endDate": end, "arg_visibility": {"has_arg_any": True, "has_arg_main": True},
              "draws": {"MDS": {"players": [{"country": "ARG"}]}}},
    }
    saved = compress_draws_store_cache(stored)
    path = tmp_path / "draws_store_cache.json"
    path.write_text(json.dumps(saved), encoding="utf-8")
    rendered = []
    today = date(2026, 12, 7)
    monkeypatch.setattr(site_renderer, "madrid_today", lambda: today)
    monkeypatch.setattr(site_renderer, "generate_html", lambda *args, **kwargs: rendered.append(kwargs["draws_data"]))

    site_renderer.render_site_from_data(tmp_path, tmp_path / "monday")
    today = date(2026, 12, 8)
    site_renderer.render_site_from_data(tmp_path, tmp_path / "tuesday")

    assert set(rendered[0]) == {wta, itf}
    assert rendered[1] == {}
    assert json.loads(path.read_text(encoding="utf-8")) == saved


def test_website_hides_closed_entry_lists_from_saved_data_without_closure_markers(tmp_path, monkeypatch):
    events = [
        ("w-itf-per-2026-002", "2026-12-07", "ARG", "MDS"),
        ("w-itf-bra-2026-017", "2026-12-07", "ARG", "QS"),
        ("w-itf-usa-2026-065", "2026-12-07", "USA", None),
        ("w-itf-usa-2026-066", "2026-12-14", "USA", None),
    ]
    snapshot = {
        key: {"name": key, "level": "W15", "startDate": start, "endDate": start, "surface": "Hard",
              "country": country, "week": f"Week of December {int(start[-2:])}"}
        for key, start, country, _ in events
    }
    players = {key: [{"name": "Player", "country": country, "type": "MAIN"}] for key, _, country, _ in events}
    draws = {key: {"draws": {draw: {"players": players[key]}}} for key, _, _, draw in events if draw}
    files = {"tournament_snapshot": snapshot, "entry_lists_cache": players,
             "draws_store_cache": compress_draws_store_cache(draws)}
    for name, value in files.items():
        (tmp_path / f"{name}.json").write_text(json.dumps(value), encoding="utf-8")
    monkeypatch.setattr(site_renderer, "madrid_today", lambda: date(2026, 12, 10))
    rendered = {}
    monkeypatch.setattr(site_renderer, "generate_html", lambda *args, **kwargs: rendered.update(kwargs))

    site_renderer.render_site_from_data(tmp_path, tmp_path / "site")

    closed = {"w-itf-per-2026-002", "w-itf-usa-2026-065"}
    assert rendered["entry_list_hidden_keys"] == closed
    assert {key for key, event in rendered["schedule"]["events"].items() if event["closed"]} == closed


def test_schedule_starts_with_wta_ranked_players_only(tmp_path: Path, monkeypatch):
    (tmp_path / "wta_rankings_20_29.csv").write_text(
        "week_date,id,rank,points,player,country,dob\n"
        "2026-09-14,1,100,500,WTA Ranked,ARG,2000-01-01\n"
        "2026-09-14,2,,0,WTA Unranked,ARG,2000-01-01\n"
        "2026-09-14,3,50,900,Other Country,USA,2000-01-01\n",
        encoding="utf-8",
    )
    monkeypatch.setattr(site_renderer, "new_york_now", lambda: datetime(2026, 9, 21, 12, 1, tzinfo=NEW_YORK))

    players, all_players = _ranking_inputs(tmp_path, set())

    assert [player["Player"] for player in players] == ["WTA RANKED"]
    assert any(player["Country"] == "USA" for player in all_players)


def test_schedule_includes_unranked_players_only_from_entry_lists(tmp_path: Path):
    (tmp_path / "wta_rankings_20_29.csv").write_text(
        "week_date,id,rank,points,player,country,dob\n"
        "2026-09-14,1,100,500,WTA Ranked,ARG,2000-01-01\n"
        "2026-09-14,2,,0,WTA Unranked,ARG,2000-01-01\n",
        encoding="utf-8",
    )
    players, _ = _ranking_inputs(tmp_path, {"ITF WITH ENTRY", "ENTRY ONLY"})

    assert {player["Player"] for player in players} == {"WTA RANKED", "ITF WITH ENTRY", "ENTRY ONLY"}
    assert next(player for player in players if player["Player"] == "ITF WITH ENTRY")["Rank"] == "-"


def test_schedule_ignores_cached_unaccepted_current_ranking(tmp_path: Path, monkeypatch):
    (tmp_path / "wta_rankings_20_29.csv").write_text(
        "week_date,id,rank,points,player,country,dob\n"
        "2026-07-20,1,100,500,Previous Player,ARG,2000-01-01\n"
        "2026-07-27,2,90,600,Unaccepted Player,ARG,2001-01-01\n",
        encoding="utf-8",
    )
    (tmp_path / "wta_ranking_refresh_status.json").write_text(
        '{"requested_date":"2026-07-27","status":"pending_publication"}', encoding="utf-8"
    )
    monkeypatch.setattr(site_renderer, "new_york_now", lambda: datetime(2026, 7, 27, 12, 1, tzinfo=NEW_YORK))

    players, all_players = _ranking_inputs(tmp_path, set())

    assert [player["Player"] for player in players] == ["PREVIOUS PLAYER"]
    assert [player["Player"] for player in all_players] == ["PREVIOUS PLAYER"]


def test_schedule_shows_four_chronological_unique_weeks(tmp_path: Path):
    snapshot = {
        "w-itf-arg-2026-001": {
            "name": "ITF Example",
            "level": "W35",
            "surface": "Clay",
            "country": "ARG",
            "startDate": "2026-08-24",
            "endDate": "2026-08-30",
            "week": "Week of August 24",
        },
        "w-itf-arg-2026-002": {
            "name": "ITF Earlier",
            "level": "W35",
            "surface": "Clay",
            "country": "ARG",
            "startDate": "2026-08-17",
            "endDate": "2026-08-23",
            "week": "Week of August 17",
        },
        "https://www.wtatennis.com/tournaments/1001/later/2026/player-list": {
            "name": "WTA Later",
            "level": "WTA 250",
            "surface": "Hard",
            "country": "USA",
            "startDate": "2026-08-31",
            "endDate": "2026-09-06",
            "week": "Week of August 31",
        },
        "https://www.wtatennis.com/tournaments/1002/future/2026/player-list": {
            "name": "WTA Future",
            "level": "WTA 250",
            "surface": "Hard",
            "country": "USA",
            "startDate": "2026-09-07",
            "endDate": "2026-09-13",
            "week": "Week of September 7",
        },
        "https://www.wtatennis.com/tournaments/1003/too-far/2026/player-list": {
            "name": "WTA Too Far",
            "level": "WTA 250",
            "surface": "Hard",
            "country": "USA",
            "startDate": "2026-09-14",
            "endDate": "2026-09-20",
            "week": "Week of September 14",
        },
    }
    (tmp_path / "tournament_snapshot.json").write_text(json.dumps(snapshot), encoding="utf-8")

    _, monday_map = _tournament_inputs(tmp_path)
    visible_map = _visible_schedule_monday_map(monday_map)

    assert list(visible_map.items()) == [
        ("2026-08-17", "Week of August 17"),
        ("2026-08-24", "Week of August 24"),
        ("2026-08-31", "Week of August 31"),
        ("2026-09-07", "Week of September 7"),
    ]


def test_schedule_orders_same_week_tournaments_by_player_priority(tmp_path: Path):
    tournaments = [
        ("w-itf-esp-2026-023", "W50 Yecla", "3"),
        ("w-itf-usa-2026-043", "W50 Berkeley, CA", "1"),
        ("w-itf-bul-2026-006", "W50 Plovdiv", "2"),
        ("w-itf-ita-2026-033", "W35 Santa Margherita di Pula", "4"),
    ]
    snapshot = {
        key: {
            "name": name,
            "level": name.split()[0],
            "surface": "Hard",
            "country": "USA",
            "startDate": "2026-09-21",
            "endDate": "2026-09-27",
            "week": "Week of September 21",
        }
        for key, name, _ in tournaments
    }
    entry_cache = {
        key: [
            {
                "pos": "16",
                "name": "Martina Capurro",
                "country": "ARG",
                "priority": priority,
                "pos_num": 16,
                "type": "MAIN",
            }
        ]
        for key, _, priority in tournaments
    }
    (tmp_path / "tournament_snapshot.json").write_text(json.dumps(snapshot), encoding="utf-8")
    (tmp_path / "entry_lists_cache.json").write_text(json.dumps(entry_cache), encoding="utf-8")

    tournament_groups, _ = _tournament_inputs(tmp_path)
    _, schedule_map, _ = _entry_inputs(tmp_path, tournament_groups)

    assert schedule_map["MARTINA CAPURRO"]["Week of September 21"] == (
        "W50 Berkeley, CA<br>W50 Plovdiv<br>W50 Yecla<br>W35 Santa Marg."
    )


def test_schedule_places_wta_before_itf_regardless_of_player_priority(tmp_path: Path):
    week = "Week of September 21"
    ankara_key = "https://www.wtatennis.com/tournaments/1178/ankara-125/2026/player-list"
    berkeley_key = "w-itf-usa-2026-043"
    snapshot = {
        ankara_key: {
            "name": "WTA 125 Ankara",
            "level": "WTA 125",
            "surface": "Hard",
            "country": "TUR",
            "startDate": "2026-09-21",
            "endDate": "2026-09-27",
            "week": week,
        },
        berkeley_key: {
            "name": "W50 Berkeley, CA",
            "level": "W50",
            "surface": "Hard",
            "country": "USA",
            "startDate": "2026-09-21",
            "endDate": "2026-09-27",
            "week": week,
        },
    }
    entry_cache = {
        ankara_key: [
            {
                "name": "Julia Riera",
                "country": "ARG",
                "priority": "2",
                "pos_num": 17,
                "type": "MAIN",
            }
        ],
        berkeley_key: [
            {
                "name": "Julia Riera",
                "country": "ARG",
                "priority": "1",
                "pos_num": 2,
                "type": "MAIN",
            }
        ],
    }
    (tmp_path / "tournament_snapshot.json").write_text(json.dumps(snapshot), encoding="utf-8")
    (tmp_path / "entry_lists_cache.json").write_text(json.dumps(entry_cache), encoding="utf-8")

    tournament_groups, _ = _tournament_inputs(tmp_path)
    _, schedule_map, _ = _entry_inputs(tmp_path, tournament_groups)

    assert schedule_map["JULIA RIERA"][week] == "WTA 125 Ankara<br>W50 Berkeley, CA"





