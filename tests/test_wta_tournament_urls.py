from datetime import date

import pytest

import wta

ANTALYA_URL = (
    "https://www.wtatennis.com/tournaments/1173/"
    "antalya-125-atik/2026/player-list"
)
CINCINNATI_URL = "https://www.wtatennis.com/tournaments/1017/cincinnati/2026/player-list"


def _antalya_tournament():
    return {
        "tournamentGroup": {
            "id": 1173,
            "name": "ANTALYA 125 (ATIK)",
        },
        "year": 2026,
        "level": "WTA 125",
        "city": "ANTALYA",
        "country": "TUR",
        "surface": "Clay",
        "startDate": "2026-09-07",
        "endDate": "2026-09-13",
    }


def _cincinnati_tournament():
    return {
        "tournamentGroup": {
            "id": 1017,
            "name": "CINCINNATI",
        },
        "year": 2026,
        "level": "WTA 1000",
        "city": "CINCINNATI",
        "country": "USA",
        "surface": "Hard",
        "startDate": "2026-08-13",
        "endDate": "2026-08-23",
    }


def _wta_finals_tournament():
    return {
        "tournamentGroup": {"id": 808, "name": "WTA FINALS"},
        "year": 2026,
        "level": "Finals",
        "city": "INDIAN WELLS",
        "country": "USA",
        "surface": "Hard",
        "startDate": "2026-11-08",
        "endDate": "2026-11-15",
    }


def test_wta_parenthetical_tournament_name_uses_public_site_slug():
    clean_name, suffix, url_slug = wta._wta_tournament_name_parts("ANTALYA 125 (ATIK)")

    assert clean_name == "ANTALYA 125 (ATIK)"
    assert suffix == ""
    assert url_slug == "antalya-125-atik"


def test_wta_numbered_tournament_name_keeps_display_suffix_and_url_slug():
    clean_name, suffix, url_slug = wta._wta_tournament_name_parts("ANTALYA 125 #1")

    assert clean_name == "ANTALYA 125"
    assert suffix == " 1"
    assert url_slug == "antalya-125-1"


def test_entry_list_groups_use_normalized_parenthetical_slug(monkeypatch):
    monkeypatch.setattr(wta, "madrid_today", lambda: date(2026, 8, 12))
    monkeypatch.setattr(wta, "get_next_monday", lambda: date(2026, 8, 17))
    monkeypatch.setattr(wta, "_fetch_wta_tournaments_raw", lambda: [_antalya_tournament()])

    groups = wta.build_tournament_groups()

    assert ANTALYA_URL in groups["Week of September 7"]


def test_entry_list_groups_drop_current_week_on_tuesday(monkeypatch):
    monkeypatch.setattr(wta, "madrid_today", lambda: date(2026, 8, 18))
    monkeypatch.setattr(wta, "get_next_monday", lambda: date(2026, 8, 24))
    monkeypatch.setattr(wta, "_fetch_wta_tournaments_raw", lambda: [_cincinnati_tournament()])

    groups = wta.build_tournament_groups()

    assert groups == {}


@pytest.mark.parametrize(("season", "finals", "opening", "later", "rank_date"), [
    (2027, "2026-11-15", "2027-01-17", "2027-01-18", "2026-11-16"),
    (2028, "2027-11-14", "2028-01-23", "2028-01-24", "2027-11-15"),
])
def test_entry_list_groups_use_post_finals_rank_through_australian_open(
    monkeypatch, season, finals, opening, later, rank_date,
):
    canberra = {**_antalya_tournament(), "year": season, "startDate": f"{season}-01-04", "endDate": f"{season}-01-09"}
    australian_open = {**canberra, "tournamentGroup": {"id": 901, "name": "Australian Open"},
                       "level": "Grand Slam", "startDate": opening, "endDate": f"{season}-01-31"}
    next_event = {**canberra, "tournamentGroup": {"id": 1174, "name": "Next Event"},
                  "startDate": later, "endDate": f"{season}-01-31"}
    finals_event = {**_wta_finals_tournament(), "year": season - 1, "endDate": finals}
    tournaments = [canberra, australian_open, next_event, finals_event]
    monkeypatch.setattr(wta, "_fetch_wta_tournaments_raw", lambda: tournaments)
    monkeypatch.setattr(wta, "madrid_today", lambda: date(season - 1, 12, 21))
    monkeypatch.setattr(wta, "get_next_monday", lambda: date(season - 1, 12, 27))

    groups = wta.build_tournament_groups()
    dates = {key.split("/")[4]: info.get("entryRankDate") for group in groups.values() for key, info in group.items()}

    assert dates == {"1173": rank_date, "901": rank_date, "1174": None}


def test_local_australian_open_entries_use_the_pdf_lists_without_requesting_wta(monkeypatch):
    monkeypatch.setattr(wta, "get_with_retry", lambda *args, **kwargs: pytest.fail("WTA page requested"))
    url = "https://www.wtatennis.com/tournaments/901/australian-open/2027/player-list"
    observation = {}
    entries = wta.scrape_tournament_players(url, [], [], observation=observation)

    assert observation["complete_sections"] == ["MAIN", "QUAL", "ALT"]
    assert len(observation["section_player_ids"]["MAIN"]) == 111
    assert len(observation["section_player_ids"]["QUAL"]) == 128
    assert [row["player_id"] for row in entries[102:104]] == ["324261", "328139"]
    assert entries[111]["name"] == "Solana Sierra"
    assert entries[111]["rank"] == "105"
    assert entries[111]["pos_num"] == 1
    assert [row["player_id"] for row in entries[227:230]] == ["323677", "316009", "320759"]
    assert not {"320319", "330799", "325826"} & {row["player_id"] for row in entries}
    assert [(row["pos_num"], row["rank_num"]) for row in entries if row["type"] == "ALT"] == [
        (1, 232), (2, 233), (3, 234), (4, 236),
    ]
    assert wta.scrape_tournament_players(url.replace("2027", "2028"), [], []) == []


def test_shared_opening_entry_import_uses_exact_worker_ranks_and_ignores_old_deadline_ranks():
    url = "https://www.wtatennis.com/tournaments/901/australian-open/2027/player-list"
    week, frozen = "2027-01-18", "2026-11-16"
    model = {
        "complete": {"main": True, "qualifying": True, "alternates": True},
        "dates": {"main": frozen, "qualifying": "2026-12-28"},
        "main": [{"id": "1", "name": "Main Player", "rank": 20},
                 {"id": "3", "name": "Returning Player", "rank": "SR", "current_rank": 434,
                  "special_ranking": "inferred"}],
        "qualifying": [{"id": "2", "name": "Qualifying Player", "rank": 100}],
        "alternates": [{"id": "4", "name": "Alternate Player", "rank": 229}],
    }

    entries = wta.import_cloudflare_wta_entries(
        url, week, {("901", "2027", week): model}, [], [], [], observation={}, entry_rank_date=frozen,
    )

    assert [(row["type"], row["rank"]) for row in entries] == [
        ("MAIN", "20"), ("MAIN", "SR"), ("QUAL", "-"), ("ALT", "229"),
    ]
    assert entries[1]["rank_num"] == 434
    assert entries[1]["special_ranking"] == "inferred"

    model["main"][1]["entry_rank"] = 20
    model["main"][0]["name"] = "Zoe Main"
    model["main"].append({"id": "5", "name": "Other Player", "rank": 30})
    entries = wta.import_cloudflare_wta_entries(
        url, week, {("901", "2027", week): model}, [], [], [], observation={}, entry_rank_date=frozen,
    )
    assert [row["rank"] for row in entries if row["type"] == "MAIN"] == ["20", "20 (SR)", "30"]


def test_draw_groups_use_normalized_parenthetical_slug(monkeypatch):
    monkeypatch.setattr(wta, "madrid_today", lambda: date(2026, 9, 1))
    monkeypatch.setattr(wta, "_fetch_wta_tournaments_raw", lambda: [_antalya_tournament()])

    groups = wta.get_draws_tournament_list()

    assert ANTALYA_URL in groups["Week of September 7"]


def test_draw_groups_keep_ongoing_tournament_from_previous_week(monkeypatch):
    monkeypatch.setattr(wta, "madrid_today", lambda: date(2026, 8, 17))
    monkeypatch.setattr(wta, "_fetch_wta_tournaments_raw", lambda: [_cincinnati_tournament()])

    groups = wta.get_draws_tournament_list()

    assert CINCINNATI_URL in groups["Week of August 10"]


def test_draw_groups_still_include_sunday_tournament_when_checking_finals_on_monday(monkeypatch):
    monkeypatch.setattr(wta, "madrid_today", lambda: date(2026, 8, 24))
    monkeypatch.setattr(wta, "_fetch_wta_tournaments_raw", lambda: [_cincinnati_tournament()])

    assert CINCINNATI_URL in wta.get_draws_tournament_list()["Week of August 10"]

    monkeypatch.setattr(wta, "madrid_today", lambda: date(2026, 8, 25))
    assert wta.get_draws_tournament_list() == {}
