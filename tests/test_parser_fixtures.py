import base64
import json
from datetime import date
from pathlib import Path

import fitz
import pandas as pd
import pytest
import requests

import draws
from draws import _parse_page, parse_draw_pdf
from itf import parse_itf_entry_list
from itf_wtn import propagate_wtn
from populate_data import bjkc_load_new, itf_load_new
from populate_data.bjkc_load_new import parse_tie_matches
from populate_data.wta_load_new import parse_match

FIXTURES = Path(__file__).parent / "fixtures"


def load_fixture(name):
    return json.loads((FIXTURES / name).read_text(encoding="utf-8"))


def test_saved_wta_match_response_parser():
    fixture = load_fixture("wta_match_response.json")
    parsed = parse_match(fixture["match"], fixture["meta"])
    assert parsed["matchId"] == "LS016"
    assert parsed["date"] == "2026-07-21"
    assert parsed["winnerName"] == "Maria Carle"
    assert parsed["winnerCountry"] == "ARG"
    assert parsed["result"] == "6-4 3-6 7-5 ret."
    assert parsed["resultStatusDesc"] == "Retired"


def test_saved_itf_drawsheet_response_parser(monkeypatch):
    fixture = load_fixture("itf_drawsheet_response.json")
    monkeypatch.setattr(itf_load_new, "new_york_today", lambda: date(2026, 7, 22))
    parsed = itf_load_new.parse_drawsheet(fixture["drawsheet"], fixture["tournament"], "M")
    assert len(parsed) == 1
    assert parsed[0]["matchId"] == "1100209999"
    assert parsed[0]["date"] == "2026-07-22"
    assert parsed[0]["winnerName"] == "Julia Riera"
    assert parsed[0]["result"] == "6-3 7-6(4)"


def test_history_and_bracket_use_the_shared_itf_drawsheet_without_fetching_it_again(monkeypatch):
    fixture = load_fixture("itf_drawsheet_response.json")
    raw = fixture["drawsheet"]
    monkeypatch.setattr(itf_load_new, "cloudflare_drawsheet", lambda *args: (raw, False))
    monkeypatch.setattr(draws, "cloudflare_drawsheet", lambda *args: (raw, False))

    def unexpected_request(*args, **kwargs):
        pytest.fail("a saved Cloudflare drawsheet should be reused")

    monkeypatch.setattr(itf_load_new.requests, "get", unexpected_request)
    monkeypatch.setattr(draws, "_fetch_itf_drawsheet", unexpected_request)
    monkeypatch.setattr(itf_load_new, "new_york_today", lambda: date(2026, 7, 22))
    result = itf_load_new.fetch_api_data("1100209999", "M")
    history = itf_load_new.parse_drawsheet(result, fixture["tournament"], "M")
    bracket = draws.fetch_itf_tournament_draws("1100209999", draw_types=["MDS"])
    assert history[0]["winnerName"] == "Julia Riera"
    assert bracket["MDS"]["matches"][0]["winner_name"] == "J. Riera"


def test_itf_history_corrects_saved_and_new_lima_matches(tmp_path, monkeypatch):
    monkeypatch.setattr(itf_load_new, "DATA_DIR", str(tmp_path))
    path = tmp_path / "itf_matches_arg.csv"
    zharkikh = {"tournamentId": "1100204846", "matchId": "1183802540", "date": "2026-12-05", "winnerSeed": "1.0"}
    leslie = {**zharkikh, "matchId": "1183802536", "winnerSeed": "1"}
    other_event = {**zharkikh, "tournamentId": "1100200000", "winnerSeed": "2"}
    pd.DataFrame([zharkikh, other_event]).to_csv(path, index=False)

    itf_load_new.update_csv_smart(path.name, pd.DataFrame())
    assert pd.read_csv(path, dtype=str).to_dict("records") == [
        {**zharkikh, "date": "2026-12-03"}, other_event,
    ]

    incoming = pd.DataFrame([zharkikh, leslie])
    itf_load_new.update_csv_smart(path.name, incoming)
    expected = [{**zharkikh, "date": "2026-12-03", "winnerSeed": "1"}, other_event, {**leslie, "date": "2026-12-04"}]
    assert pd.read_csv(path, dtype=str).to_dict("records") == expected

    corrected = path.read_bytes()
    itf_load_new.update_csv_smart(path.name, incoming)
    assert path.read_bytes() == corrected


def test_itf_history_reuses_the_saved_observation_date_across_midnight(tmp_path, monkeypatch):
    monkeypatch.setattr(itf_load_new, "DATA_DIR", str(tmp_path))
    monkeypatch.setenv("WTARG_API_URL", "https://example.test")
    fixture = load_fixture("itf_drawsheet_response.json")
    monkeypatch.setattr(itf_load_new, "new_york_today", lambda: date(2026, 12, 8))
    matches = itf_load_new.parse_drawsheet(fixture["drawsheet"], fixture["tournament"], "M")
    row = {"MATCH_TYPE": "ITF", "TOURNAMENT_ID": matches[0]["tournamentId"],
           "_matchId": matches[0]["matchId"], "DATE": "2026-12-07"}
    cursor = "2026-12-07:itf:1100204000:Q0"
    pages = {
        "": {"next": cursor, "rows": [{**row, "MATCH_TYPE": "WTA"}, {**row, "DATE": "2026-02-31"}]},
        cursor: {"next": None, "rows": [row]},
    }

    def get(url, *, params, **kwargs):
        assert url == "https://example.test/wtarg/v1/match-history"
        assert params["since"] == "2026-12-07"
        response = requests.Response()
        response.status_code = 200
        response._content = json.dumps(pages.pop(params["after"])).encode()
        return response

    monkeypatch.setattr(itf_load_new.requests, "get", get)
    itf_load_new.apply_shared_match_dates(matches, date(2026, 12, 7))
    itf_load_new.update_csv_smart("itf_matches_arg.csv", pd.DataFrame(matches))
    assert pd.read_csv(tmp_path / "itf_matches_arg.csv")["date"].tolist() == ["2026-12-07"]
    assert not pages


def test_itf_history_repairs_all_three_december_7_lima_dates(tmp_path, monkeypatch):
    monkeypatch.setattr(itf_load_new, "DATA_DIR", str(tmp_path))
    path = tmp_path / "itf_matches_arg.csv"
    rows = pd.DataFrame({"tournamentId": "1100204848", "matchId": ["1183807526", "1183807528", "1183807532"],
                         "date": "2026-12-08"})
    rows.to_csv(path, index=False)

    itf_load_new.update_csv_smart(path.name, pd.DataFrame())
    itf_load_new.update_csv_smart(path.name, rows)

    rows["date"] = "2026-12-07"
    pd.testing.assert_frame_equal(pd.read_csv(path, dtype=str), rows)


def test_saved_bjkc_tie_response_parser():
    fixture = load_fixture("bjkc_tie_response.json")
    finished = fixture["tie"]["matches"][0]
    fixture["tie"]["matches"].append({**finished, "id": "scheduled", "winnerSideId": None})
    parsed = parse_tie_matches(fixture["tie"], fixture["tie_id"], current_year=2026)
    assert len(parsed) == 1
    assert parsed[0]["matchId"] == "fixture-match-1"
    assert parsed[0]["winnerName"] == "Solana Sierra"
    assert parsed[0]["winnerCountry"] == "ARG"
    assert parsed[0]["result"] == "7-6(5) 6-2"


def test_bjkc_seasonal_refresh_retries_until_success_then_skips_the_same_madrid_day(monkeypatch):
    dates = iter([date(2027, 3, 31), date(2027, 4, 1), date(2027, 4, 1), date(2027, 4, 1), date(2027, 11, 1)])
    results = iter([False, True, True])
    meta = {}
    calls = []

    def collect(*, failure_status):
        calls.append(failure_status)
        return next(results)

    monkeypatch.setattr(bjkc_load_new, "run_madrid_date", lambda: next(dates))
    monkeypatch.setattr(bjkc_load_new, "main", collect)
    monkeypatch.setattr(bjkc_load_new, "get_cache_file_meta", lambda _: meta)
    monkeypatch.setattr(bjkc_load_new, "set_cache_file_meta", lambda _, **updates: meta.update(updates))
    for _ in range(5):
        bjkc_load_new.refresh_seasonal()
    assert calls == ["degraded"] * 3
    assert meta["madridDate"] == "2027-11-01"


def test_saved_pdf_fixture_parser():
    encoded = (FIXTURES / "wta_draw_fixture.pdf.b64").read_text(encoding="ascii")
    pdf_bytes = base64.b64decode(encoded)
    parsed = parse_draw_pdf(pdf_bytes)
    assert parsed["tournament_name"] == "Fixture Open"
    assert parsed["draw_size"] == 2
    assert [player["country"] for player in parsed["players"]] == ["ARG", "ESP"]
    assert parsed["matches"][0]["winner_name"] == "A. Playera"
    assert parsed["matches"][0]["score"] == "64 63"


@pytest.mark.parametrize("position", [16, 32])
@pytest.mark.parametrize("entry", ["{pos} LL", "{pos}\nLL"])
def test_wta_pdf_keeps_unnamed_lucky_loser_slots(position, entry):
    lines = ["Fixture Open", "SOPO, COL", "November 9-14 2026 | 115,000 | Clay", "SINGLES MAIN DRAW"]
    for pos in range(1, 33):
        if pos == position:
            lines.append(entry.format(pos=pos))
        else:
            lines.extend([str(pos), "ORTENZI, Jazmin" if pos == 31 else "PLAYER, Alice", "ARG"])
    lines.extend(["Round of 32", "Round of 16", "Quarterfinals", "Semifinals", "Final", "WTA Supervisor"])
    with fitz.open() as document:
        page = document.new_page(width=600, height=1600)
        page.insert_text((36, 36), "\n".join(lines), fontsize=10)
        parsed = parse_draw_pdf(document.tobytes())

    assert parsed["draw_size"] == 32
    assert len(parsed["players"]) == 32
    assert parsed["players"][position - 1] == {
        "pos": position, "seed": "", "entry": "LL", "name": "", "country": "",
    }
    assert parsed["players"][30]["name"] == "ORTENZI, Jazmin"
    assert parsed["byes"] == []
    assert parsed["num_rounds"] == 5


@pytest.mark.parametrize("entry", ["1 LL", "1\nLL"])
def test_wta_pdf_named_lucky_loser_replaces_placeholder(entry):
    players, *_ = _parse_page(f"{entry}\nPLAYER, Alice\nARG\nWTA Supervisor")

    assert len(players) == 1
    assert players[0]["name"] == "PLAYER, Alice"
    assert players[0]["entry"] == "LL"


@pytest.mark.parametrize("entry", ["4\n", "4 WC ", "4 WC 2 "])
@pytest.mark.parametrize("country_suffix", ["BRA", " BRA", "\nBRA"])
def test_wta_singles_pdf_extracts_country_from_name_line(entry, country_suffix):
    players, *_ = _parse_page(f"{entry}IBIARABA MELLEIRO, Catarina Mellei{country_suffix}\nQ1")

    assert len(players) == 1
    assert players[0]["pos"] == 4
    assert players[0]["name"] == "IBIARABA MELLEIRO, Catarina Mellei"
    assert players[0]["country"] == "BRA"
    assert players[0]["entry"] == ("WC" if "WC" in entry else "")
    assert players[0]["seed"] == ("2" if "2" in entry else "")


def test_wta_doubles_pdf_groups_two_players_per_team_and_wrapped_match_tiebreaks():
    lines = [
        "Fixture Open", "LJUBLJANA, SLO", "September 14-20 2026 | 100,000 | Clay",
        "DOUBLES MAIN DRAW", "1", "1 CASCINO, Estelle", "FRA", "FENG, Shuo", "CHN",
        "2", "BASILETTI, Noemi", "ITA", "ZANTEDESCHI, Aurora", "ITA",
        "3", "NOVAK, Kristina", "SLO", "SEBESTOVA, Ivana", "CZE",
        "4", "2 KUCMOVA, Aneta", "CZE", "LABOUTKOVA, Aneta", "CZE",
        "E. Cascino", "S. Feng 1", "62 57 10-", "5",
        "A. Kucmova", "A. Laboutkova 2", "64 63",
        "E. Cascino", "S. Feng 1", "WO",
        "Semifinals", "Final", "WTA Supervisor",
    ]
    document = fitz.open()
    page = document.new_page(width=600, height=1200)
    page.insert_text((36, 36), "\n".join(lines), fontsize=10)
    parsed = parse_draw_pdf(document.tobytes())
    document.close()

    assert parsed["draw_size"] == 4
    assert len(parsed["players"]) == 4
    assert parsed["players"][0]["members"] == [
        {"name": "CASCINO, Estelle", "country": "FRA"},
        {"name": "FENG, Shuo", "country": "CHN"},
    ]
    assert [(match["round"], match["match_num"], match["score"]) for match in parsed["matches"]] == [
        (1, 0, "62 57 10-5"), (1, 1, "64 63"), (2, 0, "WO"),
    ]


def test_wta_doubles_pdf_keeps_wrapped_winner_and_tournament_names():
    lines = [
        "Guadalajara Open presentado por", "Santander", "GUADALAJARA, MEX",
        "September 13-19 2026 | $ 1,206,446 | Hard", "DOUBLES MAIN DRAW",
        "1", "1 BUCSA, Cristina", "ESP", "MELICHAR-MARTINEZ, Nicole", "USA",
        "2", "CABEZAS DOMINGUEZ, Sofia", "VEN", "GOMEZ PEZUELA CANO, Marian", "MEX",
        "3", "DOLEHIDE, Caroline", "USA", "KHROMACHEVA, Irina",
        "4", "2 LEPCHENKO, Varvara", "USA", "STEARNS, Peyton", "USA",
        "C. Bucsa", "N. Melichar-", "Martinez 1", "62 61",
        "C. Dolehide", "I. Khromacheva", "61 75",
        "C. Bucsa", "N. Melichar-", "Martinez 1", "62 62",
        "Semifinals", "Final", "WTA Supervisor",
    ]
    document = fitz.open()
    page = document.new_page(width=600, height=1200)
    page.insert_text((36, 36), "\n".join(lines), fontsize=10)
    parsed = parse_draw_pdf(document.tobytes())
    document.close()

    assert parsed["tournament_name"] == "Guadalajara Open presentado por Santander"
    assert parsed["location"] == "GUADALAJARA, MEX"
    assert parsed["dates"] == "September 13-19 2026"
    assert [(match["round"], match["match_num"], match["winner_name"]) for match in parsed["matches"]] == [
        (1, 0, "C. Bucsa / N. Melichar-Martinez"),
        (1, 1, "C. Dolehide / I. Khromacheva"),
        (2, 0, "C. Bucsa / N. Melichar-Martinez"),
    ]


def test_itf_acceptance_parser_preserves_id_for_ambiguous_name():
    parsed = parse_itf_entry_list([{
        "entryClassificationCode": "MDA",
        "entries": [{
            "positionDisplay": "1",
            "players": [{
                "playerId": "800409958",
                "givenName": "Camila",
                "familyName": "Romero",
                "nationalityCode": "ECU",
            }],
        }],
    }])
    assert parsed[0]["player_id"] == "800409958"
    assert parsed[0]["name"] == "Camila Romero"


def test_itf_entry_rank_uses_acceptance_list_wta_then_itf_then_wtn():
    for wta, itf, rating, expected in (
        (421, 90, "11.33", "421"),
        (None, 90, "11.33", "ITF 90"),
        (None, None, "11.33", "WTN 11.33"),
        (None, None, None, "-"),
    ):
        players = parse_itf_entry_list([{
            "entryClassificationCode": "MDA",
            "entries": [{"positionDisplay": "1", "players": [{
                "playerId": "800000001", "givenName": "Entry", "familyName": "Player",
                "atpWtaRank": wta, "itfWorldTennisRanking": itf, "worldRating": rating,
            }]}],
        }])
        assert players[0]["rank"] == expected


def test_itf_acceptance_parser_preserves_mdo_position():
    players = parse_itf_entry_list([{
        "entryClassificationCode": "A",
        "entries": [
            {"positionDisplay": label, "players": [{"givenName": name, "atpWtaRank": rank}]}
            for label, name, rank in (("1", "First", 827), ("MDO", "Second", 1406), ("3", "Third", 508))
        ],
    }])

    assert [(row["pos"], row["pos_num"], row["rank"]) for row in players] == [
        ("1", 1, "827"), ("MDO", 2, "1406"), ("3", 3, "508"),
    ]


def test_itf_acceptance_wtn_rank_stays_put_when_profile_wtn_changes():
    key = "w-itf-usa-2026-049"
    players = parse_itf_entry_list([{
        "entryClassificationCode": "Q",
        "entries": [{"positionDisplay": "1", "players": [{
            "playerId": "800000001", "givenName": "Entry", "familyName": "Player", "worldRating": "11.33",
        }]}],
    }])
    propagate_wtn({key: players}, {"800000001": {"wtn": "8.7", "source": "profile"}})

    assert players[0]["rank"] == "WTN 11.33"
    assert players[0]["wtn"] == "8.7"


def test_itf_acceptance_parser_formats_special_entries_and_repositions_placeholders():
    parsed = parse_itf_entry_list([
        {
            "entryClassificationCode": "MDA",
            "entries": [
                {"positionDisplay": "17", "isExemption": True, "players": []},
                {"positionDisplay": "18", "isExemption": True, "players": []},
            ],
        },
        {
            "entryClassificationCode": "JA",
            "entries": [{
                "positionDisplay": "17",
                "priority": 1,
                "players": [{
                    "playerId": "800631038",
                    "givenName": "Hannah",
                    "familyName": "Klugman",
                    "nationalityCode": "",
                    "atpWtaRank": 365,
                    "itfBTRank": 1,
                    "profileLink": "/en/players/hannah-klugman/800631038/gbr/jt/",
                }],
            }],
        },
        {
            "entryClassificationCode": "CA",
            "entries": [{
                "positionDisplay": "18",
                "priority": 1,
                "players": [{
                    "playerId": "800537726",
                    "givenName": "Reese",
                    "familyName": "Brantmeier",
                    "nationalityCode": None,
                    "atpWtaRank": 431,
                    "worldRating": 12.3,
                }],
            }],
        },
    ])

    assert [(row["pos"], row["name"], row["country"], row["rank"], row["entry"]) for row in parsed] == [
        ("17", "Hannah Klugman", "GBR", "JA (365)", "JA"),
        ("18", "Reese Brantmeier", "USA", "CA (431)", "CA"),
        ("19", "(Special Exempt)", "-", "-", ""),
        ("20", "(Special Exempt)", "-", "-", ""),
    ]
    assert [row["wtn"] for row in parsed] == ["-", "12.3", "-", "-"]
    assert parsed[0]["profile_url"] == "https://www.world.tennis/en/players/hannah-klugman/800631038/gbr/jt/"


def test_itf_acceptance_parser_special_entry_without_wta_rank_uses_dash():
    for class_code in ("JR", "JE", "SE", "WC"):
        parsed = parse_itf_entry_list([{
            "entryClassificationCode": class_code,
            "entries": [{
                "positionDisplay": "1",
                "players": [{
                    "givenName": "No",
                    "familyName": "WTA Rank",
                    "nationalityCode": "ARG",
                    "itfBTRank": 12,
                    "worldRating": 18.2,
                }],
            }],
        }])

        assert parsed[0]["rank"] == f"{class_code} (-)"
        assert parsed[0]["entry"] == class_code
