import json
import subprocess
from datetime import UTC, date, datetime, timedelta
from types import SimpleNamespace

import pandas as pd
import pytest
from urllib3.exceptions import ReadTimeoutError

import draws
import itf
import itf_drawsheet_cache
import main
import site_renderer
import utils
import wta
from canonical_data import PlayerIdentityIndex
from cloudflare.tournament_result_retries import RETRIES_ENV, load_result_retries
from data_quality import QualityPolicyModel, _validate_freshness
from lazy_browser import LazyBrowserSession
from pipeline_errors import DataValidationError
from populate_data import itf_load_new, tournament_sizes_update
from run_state import initialize_run_state, load_run_state


@pytest.fixture(autouse=True)
def isolated_withdrawal_state(monkeypatch, tmp_path):
    monkeypatch.setattr(main, "ENTRY_WITHDRAWALS_FILE", str(tmp_path / "entry_withdrawals.json"))


def _tournaments():
    return pd.DataFrame(
        [
            {
                "startDate": "2026-07-20",
                "tournamentKey": "current-week",
                "tournamentId": "100",
            },
            {
                "startDate": "2026-07-27",
                "tournamentKey": "next-week",
                "tournamentId": "",
            },
        ]
    )


def test_next_week_missing_id_is_deferred_before_friday_id_validation():
    eligible, skipped = itf_load_new._filter_tournaments_for_polling(
        _tournaments(),
        today=date(2026, 7, 24),
    )

    assert eligible["tournamentKey"].tolist() == ["current-week"]
    assert int((eligible["tournamentId"] == "").sum()) == 0
    assert skipped == 1


def test_next_week_tournaments_become_eligible_on_saturday():
    eligible, skipped = itf_load_new._filter_tournaments_for_polling(
        _tournaments(),
        today=date(2026, 7, 25),
    )

    assert eligible["tournamentKey"].tolist() == ["current-week", "next-week"]
    assert skipped == 0


def test_match_loader_never_polls_tournament_with_argless_entry_list():
    tournaments = _tournaments()
    filtered, skipped = itf_load_new._filter_tournaments_with_arg_entry_lists(
        tournaments,
        {
            "current-week": [{"name": "Player One", "country": "ESP", "type": "MAIN"}],
            "next-week": [{"name": "Player Two", "country": "ARG", "type": "ALT"}],
        },
    )

    assert filtered["tournamentKey"].tolist() == ["next-week"]
    assert skipped == 1


def test_current_week_itf_tournaments_are_removed_on_tuesday(monkeypatch):
    current_week = "Week of August 3"
    future_weeks = {
        "2026-08-10": "Week of August 10",
        "2026-08-17": "Week of August 17",
        "2026-08-24": "Week of August 24",
        "2026-08-31": "Week of August 31",
    }
    tournament_groups = {
        current_week: {
            "https://www.wtatennis.com/tournaments/1000/current/2026/player-list": {
                "name": "WTA Current",
                "level": "WTA 1000",
                "surface": "Hard",
                "country": "CAN",
                "startDate": "2026-08-03",
                "endDate": "2026-08-09",
            }
        }
    }
    current_itf = {
        "tournamentName": "W35 Chacabuco",
        "tournamentKey": "W-ITF-ARG-2026-006",
        "surfaceDesc": "Clay",
        "hostNationCode": "ARG",
        "startDate": "2026-08-03T00:00:00",
        "endDate": "2026-08-09T00:00:00",
    }

    monkeypatch.setattr(main, "build_tournament_groups", lambda: tournament_groups)
    monkeypatch.setattr(main, "generate_dynamic_monday_map", lambda num_weeks: dict(future_weeks))
    monkeypatch.setattr(main, "madrid_now", lambda: datetime(2026, 8, 4, 12, 0))
    monkeypatch.setattr(main, "get_dynamic_itf_calendar", lambda driver, num_weeks: [current_itf])
    monkeypatch.setattr(main, "save_json_file", lambda *args, **kwargs: None)

    grouped, monday_map = main.build_all_tournament_groups(driver=None)

    assert "2026-08-03" not in monday_map
    assert "w-itf-arg-2026-006" not in grouped[current_week]


def test_dynamic_itf_calendar_excludes_current_week_on_tuesday(monkeypatch):
    current_itf = {
        "tournamentName": "W35 Chacabuco",
        "tournamentKey": "W-ITF-ARG-2026-006",
        "startDate": "2026-08-03T00:00:00",
    }
    next_itf = {
        "tournamentName": "W15 Campos do Jordao",
        "tournamentKey": "W-ITF-BRA-2026-011",
        "startDate": "2026-08-10T00:00:00",
    }
    monkeypatch.setattr(itf, "madrid_today", lambda: date(2026, 8, 4))
    monkeypatch.setattr(itf, "get_next_monday", lambda: date(2026, 8, 10))
    monkeypatch.setattr(itf, "_fetch_itf_calendar_raw", lambda driver: [current_itf, next_itf])

    tournaments = itf.get_dynamic_itf_calendar(driver=None, num_weeks=3)

    assert [item["tournamentKey"] for item in tournaments] == ["W-ITF-BRA-2026-011"]


def test_current_week_itf_tournaments_remain_grouped_without_current_wta(monkeypatch):
    current_week = "Week of August 17"
    future_weeks = {
        "2026-08-24": "Week of August 24",
        "2026-08-31": "Week of August 31",
        "2026-09-07": "Week of September 7",
        "2026-09-14": "Week of September 14",
    }
    current_itf = {
        "tournamentName": "W15 Campos do Jordao",
        "tournamentKey": "W-ITF-BRA-2026-011",
        "surfaceDesc": "Hard",
        "hostNationCode": "BRA",
        "startDate": "2026-08-17T00:00:00",
        "endDate": "2026-08-23T00:00:00",
    }

    monkeypatch.setattr(main, "build_tournament_groups", lambda: {})
    monkeypatch.setattr(main, "generate_dynamic_monday_map", lambda num_weeks: dict(future_weeks))
    monkeypatch.setattr(main, "madrid_now", lambda: datetime(2026, 8, 17, 12, 0))
    monkeypatch.setattr(main, "get_dynamic_itf_calendar", lambda driver, num_weeks: [current_itf])
    monkeypatch.setattr(main, "save_json_file", lambda *args, **kwargs: None)

    grouped, monday_map = main.build_all_tournament_groups(driver=None)

    assert list(monday_map) == ["2026-08-17", "2026-08-24", "2026-08-31", "2026-09-07"]
    assert "w-itf-bra-2026-011" in grouped[current_week]


@pytest.mark.parametrize("day", ["2026-01-07", "2026-07-08", "2026-11-08", "2026-07-12"])
@pytest.mark.parametrize("first_result", ["changed", "unchanged", "failed"])
def test_itf_acceptance_polls_first_run_and_madrid_noon_every_day(monkeypatch, day, first_result):
    start = datetime.fromisoformat(day).replace(tzinfo=main.MADRID)
    tournament_start = (start + timedelta(days=14 - start.weekday())).date().isoformat()
    key = "w-itf-arg-2026-fixture"
    player = {"name": "Carla Markus", "country": "ARG", "type": "MAIN", "pos": "1", "pos_num": 1}
    entry_cache = {key: [player]}
    acceptance_state = {}
    fetches = []
    current_time = start
    utils.save_json_file(main.ENTRY_WITHDRAWALS_FILE, {
        key: {"withdrawals": [], "last_seen": {}, "last_checked_date": day},
    })
    monkeypatch.setattr(main, "utc_now", lambda: current_time.astimezone(UTC))
    monkeypatch.setattr(main, "_load_acceptance_state", lambda: acceptance_state)
    monkeypatch.setattr(main, "_save_acceptance_state", lambda state: None)
    monkeypatch.setattr(main, "get_wta_rankings_cached", lambda *args, **kwargs: [])

    def fetch_players(key, driver, **_kwargs):
        fetches.append(current_time)
        if len(fetches) == 1 and first_result == "failed":
            return []
        return [{"entryClassificationCode": "MDA"}]

    def parse_players(entries):
        if not entries:
            return []
        position = 1 if len(fetches) == 1 and first_result == "unchanged" else 2
        return [{**player, "pos": str(position), "pos_num": position}]

    monkeypatch.setattr(main, "get_itf_players", fetch_players)
    monkeypatch.setattr(main, "parse_itf_entry_list", parse_players)

    # Repeated runs cover both windows, a day starting after noon, and local midnight.
    for day_offset, hour, minute, expected_fetches in [
        (0, 0, 5, 1),
        (0, 9, 0, 1),
        (0, 11, 59, 1),
        (0, 12, 0, 2),
        (0, 13, 0, 2),
        (0, 18, 0, 2),
        (0, 23, 59, 2),
        (1, 13, 0, 3),
        (1, 18, 0, 3),
        (2, 0, 5, 4),
    ]:
        current_time = (start + timedelta(days=day_offset)).replace(hour=hour, minute=minute)
        _, entry_cache = main.process_tournaments(
            None,
            {"Week": {key: {"name": "W15 Example", "level": "W15", "startDate": tournament_start}}},
            {tournament_start: "Week"},
            entry_cache,
        )
        assert len(fetches) == expected_fetches, current_time
        assert acceptance_state[key]["last_fetched_date"] == current_time.date().isoformat()
        if expected_fetches >= 2:
            assert entry_cache[key][0]["pos_num"] == 2
        if hour >= 12:
            assert acceptance_state[key]["last_fetched_midday_date"] == current_time.date().isoformat()


@pytest.mark.parametrize("day", ["2026-01-07", "2026-07-08"])
def test_cloudflare_itf_acceptance_polls_madrid_slots_with_same_day_catch_up(monkeypatch, day):
    start = datetime.fromisoformat(day).replace(tzinfo=main.MADRID)
    tournament_start = (start + timedelta(days=14 - start.weekday())).date().isoformat()
    key = "w-itf-arg-2026-fixture"
    player = {"name": "CARLA MARKUS", "country": "ARG", "type": "MAIN", "pos": "1", "pos_num": 1}
    cache = {key: [player]}
    state = {key: {"last_fetched_date": day}}
    calls = []
    current_time = start
    monkeypatch.setenv("WTARG_CLOUDFLARE_PACING", "1")
    monkeypatch.setattr(main, "utc_now", lambda: current_time.astimezone(UTC))
    monkeypatch.setattr(main, "_load_acceptance_state", lambda: state)
    monkeypatch.setattr(main, "_save_acceptance_state", lambda state: None)
    monkeypatch.setattr(main, "get_wta_rankings_cached", lambda *args, **kwargs: [])

    def blocked_fetch(key, driver, **_kwargs):
        calls.append(current_time)
        return []

    monkeypatch.setattr(main, "get_itf_players", blocked_fetch)
    groups = {"Week": {key: {"name": "W15 Example", "level": "W15", "startDate": tournament_start}}}
    for day_offset, hour, minute, expected_fetches in [
        (0, 5, 59, 0),
        (0, 6, 0, 1),
        (0, 7, 59, 1),
        (0, 8, 0, 2),
        (0, 10, 40, 3),
        (0, 11, 59, 3),
        (0, 12, 0, 3),
        (0, 20, 0, 3),
        (1, 8, 0, 4),
        (1, 12, 0, 5),
        (1, 14, 0, 5),
        (2, 5, 59, 5),
        (2, 13, 0, 6),
        (2, 20, 0, 6),
    ]:
        current_time = (start + timedelta(days=day_offset)).replace(hour=hour, minute=minute)
        _, cache = main.process_tournaments(None, groups, {tournament_start: "Week"}, cache)
        assert len(calls) == expected_fetches
        assert cache[key][0]["name"] == player["name"]
        assert cache[key][0]["pos"] == player["pos"]
        if calls:
            last_slot = calls[-1].replace(hour=min(calls[-1].hour // 2 * 2, 10), minute=0)
            assert state[key]["last_cloudflare_poll_slot"] == last_slot.strftime("%Y-%m-%dT%H:%M")


def test_scheduled_itf_entries_keep_their_slot_when_the_runner_is_delayed(monkeypatch):
    now = datetime(2026, 12, 6, 8, 20, tzinfo=main.MADRID)
    key = "w-itf-arg-2026-fixture"
    start = "2026-12-14"
    groups = {"Week": {key: {"name": "W15 Example", "level": "W15", "startDate": start}}}
    state = {}
    calls = []
    monkeypatch.setenv("WTARG_CLOUDFLARE_PACING", "1")
    monkeypatch.setattr(main, "utc_now", lambda: now.astimezone(UTC))
    monkeypatch.setattr(main, "_load_acceptance_state", lambda: state)
    monkeypatch.setattr(main, "_save_acceptance_state", lambda state: None)
    monkeypatch.setattr(main, "get_itf_players", lambda key, driver, **_kwargs: calls.append(key) or [])

    main.process_tournaments(None, groups, {start: "Week"}, {}, use_saved_itf_entries=True)
    assert calls == []
    for hour, expected in ((6, 1), (6, 1), (8, 2), (6, 2), (10, 3)):
        if hour == 10:
            now = now.replace(hour=10)
        main.process_tournaments(None, groups, {start: "Week"}, {}, scheduled_itf_entry_hour=hour)
        assert len(calls) == expected
    assert state[key]["last_cloudflare_poll_slot"] == "2026-12-06T10:00"


def test_itf_seed_report_remembers_returning_players_without_worker_receipts(monkeypatch, tmp_path):
    from generate_run_report import compute_report

    key, start = "w-itf-fra-2027-001", "2027-01-11"
    groups = {"Week": {key: {"name": "W35 Le Lamentin", "level": "W35", "startDate": start}}}
    player = {"player_id": "8001", "name": "Ana Uno", "country": "FRA", "type": "MAIN", "pos": "1", "pos_num": 1}
    other = {**player, "player_id": "8002", "name": "Bea Dos"}
    monkeypatch.setattr(main, "ITF_ACCEPTANCE_STATE_FILE", str(tmp_path / "itf_acceptance_state.json"))
    monkeypatch.setattr(main, "get_wta_rankings_cached", lambda *args, **kwargs: [])
    monkeypatch.setattr(main, "get_itf_players", lambda *args, **kwargs: ["entries"])
    cache = {}
    returning = {**player, "pos": "2", "pos_num": 2}
    updates = [([player], ["Ana Uno"]), ([other], ["Bea Dos"]), ([other, returning], [])]
    for day, (roster, expected) in enumerate(updates, 1):
        before = tmp_path / str(day)
        before.mkdir()
        (before / "entry_lists_cache.json").write_text(json.dumps(cache), encoding="utf-8")
        if day > 1:
            (before / "itf_acceptance_state.json").write_bytes(
                (tmp_path / "itf_acceptance_state.json").read_bytes()
            )
        monkeypatch.setattr(main, "utc_now", lambda day=day: datetime(2027, 1, day, 9, tzinfo=UTC))
        monkeypatch.setattr(main, "parse_itf_entry_list", lambda entries, roster=roster: roster)
        _, cache = main.process_tournaments(None, groups, {start: "Week"}, cache)
        (tmp_path / "entry_lists_cache.json").write_text(json.dumps(cache), encoding="utf-8")
        report = compute_report(before, tmp_path, sync_identities=False)
        assert [p["name"] for alert in report["itf_seed_missing_rankings"] for p in alert["players"]] == expected


def test_managed_itf_entries_reuse_worker_lists_and_keep_saved_data_on_failure(monkeypatch):
    now = datetime(2026, 12, 17, 11, 30, tzinfo=UTC)
    key = "w-itf-arg-2026-004"
    start = "2026-12-21"
    groups = {"Week": {key: {"name": "W15 Example", "level": "W15", "startDate": start}}}
    prior = {"player_id": "8001", "name": "Ana Uno", "country": "ARG", "type": "MAIN", "pos": "1", "pos_num": 1}
    qualifier = {**prior, "player_id": "8002", "name": "Ana Dos", "type": "QUAL"}
    model = {
        "key": key,
        "fetched_at": "2026-12-17T10:00:00.000Z",
        "seed_alerted": ["8001", "8003"],
        "sections": ["MAIN"],
        "players": [{**prior, "player_id": "8003", "name": "Ana Tres"}],
        "withdrawals": [{**prior, "date": "2026-12-16"}],
    }
    snapshot = {"snapshot": {"schema_version": 1, "models": [model]}}
    state = {}
    requests = []

    def read_feed(method, path, *, public):
        requests.append((method, path, public))
        return snapshot

    monkeypatch.setenv("WTARG_CLOUDFLARE_PACING", "1")
    monkeypatch.setenv("WTARG_ITF_ENTRIES_MANAGED", "1")
    monkeypatch.setattr(itf, "collector_client", lambda: SimpleNamespace(call=read_feed))
    monkeypatch.setattr(main, "utc_now", lambda: now)
    monkeypatch.setattr(main, "_load_acceptance_state", lambda: state)
    monkeypatch.setattr(main, "_save_acceptance_state", lambda state: None)
    monkeypatch.setattr(main, "get_wta_rankings_cached", lambda *args, **kwargs: [])
    monkeypatch.setattr(main, "get_itf_players", lambda *args, **kwargs: pytest.fail("GitHub fetched World Tennis"))

    _, updated = main.process_tournaments(None, groups, {start: "Week"}, {key: [prior, qualifier]},
                                          use_saved_itf_entries=True)
    assert requests == [("GET", "/wtarg/v1/itf-entries", True)]
    assert [row["player_id"] for row in updated[key]] == ["8003", "8002"]
    assert state[key]["seed_alerted"] == ["8001", "8003"]
    withdrawals = json.loads(main.Path(main.ENTRY_WITHDRAWALS_FILE).read_text(encoding="utf-8"))[key]["withdrawals"]
    assert [(row["player_id"], row["pos"], row["date"]) for row in withdrawals] == [("8001", "1", "2026-12-16")]

    model["players"] = [prior]
    _, repeated = main.process_tournaments(None, groups, {start: "Week"}, updated, scheduled_itf_entry_hour=10)
    assert [row["player_id"] for row in repeated[key]] == ["8003", "8002"]

    snapshot["snapshot"] = None
    _, unavailable = main.process_tournaments(None, groups, {start: "Week"}, updated, force_itf_acceptance=True)
    assert [row["player_id"] for row in unavailable[key]] == ["8003", "8002"]


def test_managed_itf_entries_keep_worker_withdrawals_when_qualifying_is_published(monkeypatch):
    now = datetime(2026, 12, 19, 12, tzinfo=UTC)
    fetched_at = datetime(2026, 12, 18, 8, tzinfo=UTC)
    key, start = "w-itf-arg-2026-004", "2026-12-21"
    groups = {"Week": {key: {"name": "W15 Example", "level": "W15", "startDate": start}}}
    player = {"player_id": "8001", "name": "Ana Uno", "country": "ARG", "type": "MAIN", "pos": "1", "pos_num": 1}
    model = {
        "sections": ["MAIN"],
        "players": [{**player, "player_id": "8002", "name": "Ana Dos", "wtn": "16.41"}],
        "withdrawals": [{**player, "date": "2026-12-18"}],
    }
    state = {key: {"last_fetched_date": "2026-12-17"}}
    monkeypatch.setenv("WTARG_CLOUDFLARE_PACING", "1")
    monkeypatch.setenv("WTARG_ITF_ENTRIES_MANAGED", "1")
    monkeypatch.setattr(main, "read_cloudflare_itf_entries", lambda now: {key: (fetched_at, model)})
    monkeypatch.setattr(main, "utc_now", lambda: now)
    monkeypatch.setattr(main, "_load_acceptance_state", lambda: state)
    monkeypatch.setattr(main, "_save_acceptance_state", lambda state: None)
    monkeypatch.setattr(main, "get_wta_rankings_cached", lambda *args, **kwargs: [])
    monkeypatch.setattr(main, "get_itf_players", lambda *args, **kwargs: pytest.fail("GitHub fetched World Tennis"))

    for _ in range(2):
        fresh = {}
        _, updated = main.process_tournaments(None, groups, {start: "Week"}, {key: [player]},
                                              qualifying_draw_available_keys={key}, use_saved_itf_entries=True,
                                              fresh_itf_entry_lists=fresh)
        assert fresh[key]["players"][0]["wtn"] == "16.41"
        assert fresh[key]["fetched_at"] == "2026-12-18"
        assert [row["player_id"] for row in updated[key]] == ["8001"]
        withdrawals = json.loads(main.Path(main.ENTRY_WITHDRAWALS_FILE).read_text(encoding="utf-8"))[key]
        assert withdrawals["last_checked_date"] == "2026-12-18"
        assert [(row["player_id"], row["pos"], row["date"]) for row in withdrawals["withdrawals"]] == [
            ("8001", "1", "2026-12-18"),
        ]
        assert state[key]["last_worker_fetch"] == fetched_at.isoformat()
        assert state[key]["last_fetched_date"] == "2026-12-17"


@pytest.mark.parametrize("reported_rank", ["WTN 12.30", "99"])
def test_saved_itf_entries_use_the_deadline_ranking_only_if_no_wta_rank_is_reported(monkeypatch, reported_rank):
    key, start = "w-itf-arg-2027-001", "2027-01-04"
    monkeypatch.setattr(itf, "PLAYER_IDENTITY_INDEX", PlayerIdentityIndex([{
        "player_key": "wta:123", "display_name": "Ana María López", "country": "ARG",
        "wta_id": "123", "aliases": ["Ana López"],
    }]))
    monkeypatch.setattr(main, "utc_now", lambda: datetime(2026, 12, 19, 10, tzinfo=UTC))
    monkeypatch.setattr(main, "_load_acceptance_state", lambda: {})
    monkeypatch.setattr(main, "_save_acceptance_state", lambda state: None)
    monkeypatch.setattr(main, "get_itf_players", lambda *args, **kwargs: pytest.fail("Use the saved singles list"))
    monkeypatch.setattr(main, "_load_wta_csv", lambda: {
        "2026-12-14": [{"Id": "123", "Player": "Ana María López", "Country": "ARG", "Rank": 245}],
        "2026-12-21": [{"Id": "123", "Player": "Ana María López", "Country": "ARG", "Rank": 180}],
    })
    monkeypatch.setattr(main, "get_wta_rankings_cached", lambda *args, **kwargs: [
        {"Id": "123", "Player": "Ana Lopez", "Country": "ARG", "Rank": 200},
    ])
    main_player = {"name": "Ana Lopez", "country": "ARG", "type": "MAIN", "pos": "1", "pos_num": 1,
                   "player_id": "801234999", "rank": reported_rank, "wtn": "12.30"}
    qualifier = {**main_player, "name": "Berta Ejemplo", "player_id": "801234998", "type": "QUAL", "rank": "WTN 17"}
    groups = {"Week": {key: {"name": "W35 Example", "startDate": start, "endDate": "2027-01-10"}}}

    store, updated = main.process_tournaments(
        None, groups, {start: "Week"}, {key: [main_player, qualifier]}, use_saved_itf_entries=True,
    )

    expected_rank = "245" if reported_rank == "WTN 12.30" else reported_rank
    assert [(row["type"], row["pos"], row["rank"]) for row in updated[key]] == [
        ("MAIN", "1", expected_rank), ("QUAL", "1", "WTN 17"),
    ]
    assert updated[key][0]["wtn"] == "12.30"
    assert store[key][0]["seed_rank"] == 200


def test_cloudflare_wta_entries_report_withdrawals_without_scraping(monkeypatch, tmp_path):
    from generate_run_report import compute_report

    start = "2026-08-03"
    key = "https://www.wtatennis.com/tournaments/123/example/2026/player-list"
    old = {"player_id": "1", "name": "Ana Uno", "country": "ARG", "type": "MAIN", "pos": "1", "rank": "100"}
    qualifier = {**old, "player_id": "3", "name": "Ana Tres", "type": "QUAL"}
    feed = {"schema_version": 1, "fetched_at": "2026-08-03T08:00:00Z", "models": [{
        "wta_id": "123", "year": 2026, "week": start, "complete": {"main": True},
        "main": [{"id": "2", "name": "Ana Dos", "country": "ARG", "rank": 90}],
        "qualifying": [{"id": "4", "name": "Ana Cuatro", "country": "ARG", "rank": 110}],
    }]}
    monkeypatch.setenv("WTARG_SHARED_WTA_ENTRIES_ONLY", "1")
    monkeypatch.setattr(wta, "shared_wta_snapshot", lambda resource: feed)
    monkeypatch.setattr(main, "utc_now", lambda: datetime(2026, 8, 3, 10, tzinfo=UTC))
    state = {}
    monkeypatch.setattr(main, "_load_acceptance_state", lambda: state)
    monkeypatch.setattr(main, "_save_acceptance_state", lambda state: None)
    monkeypatch.setattr(main, "get_wta_rankings_cached", lambda *args, **kwargs: [])
    monkeypatch.setattr(main, "scrape_tournament_players", lambda *args, **kwargs: pytest.fail("WTA was fetched again"))
    groups = {"Week": {key: {"name": "WTA 125 Example", "startDate": start, "endDate": "2026-08-09"}}}
    before = {key: [old, qualifier]}
    _, after = main.process_tournaments(None, groups, {start: "Week"}, before.copy())
    assert [row["player_id"] for row in after[key]] == ["2", "3"]
    withdrawals = json.loads(main.Path(main.ENTRY_WITHDRAWALS_FILE).read_text(encoding="utf-8"))[key]["withdrawals"]
    assert [(row["player_id"], row["date"]) for row in withdrawals] == [("1", start)]

    for label, cache in (("before", before), ("after", after)):
        directory = tmp_path / label
        directory.mkdir()
        (directory / "entry_lists_cache.json").write_text(json.dumps(cache), encoding="utf-8")
    report = compute_report(tmp_path / "before", tmp_path / "after", sync_identities=False, today=date(2026, 8, 3))
    assert report["withdrawals"][0]["players"] == ["ANA UNO"]

    feed["fetched_at"] = "2026-08-03T07:00:00Z"
    feed["models"][0]["main"] = [{"id": "1", "name": "Ana Uno", "country": "ARG", "rank": 100}]
    _, older = main.process_tournaments(None, groups, {start: "Week"}, after.copy())
    assert [row["player_id"] for row in older[key]] == ["2", "3"]

    feed["models"] = []
    _, unavailable = main.process_tournaments(None, groups, {start: "Week"}, after.copy())
    assert [row["player_id"] for row in unavailable[key]] == ["2", "3"]


def test_current_week_acceptance_is_refetched_and_withdrawal_removed(monkeypatch):
    tournament_key = "w-itf-bra-2026-010"
    week = "Week of August 10"
    cached_players = [
        {
            "pos": "1",
            "name": "Carla Markus",
            "country": "ARG",
            "type": "MAIN",
            "pos_num": 1,
        }
    ]
    fresh_players = [
        {
            "pos": "1",
            "name": "Lan Mi",
            "country": "CHN",
            "type": "MAIN",
            "pos_num": 1,
        }
    ]
    fetches = []

    monkeypatch.setattr(
        main,
        "utc_now",
        lambda: datetime(2026, 8, 10, 10, 0, tzinfo=UTC),
    )
    monkeypatch.setattr(main, "_load_acceptance_state", lambda: {})
    monkeypatch.setattr(main, "_save_acceptance_state", lambda state: None)
    monkeypatch.setattr(main, "get_wta_rankings_cached", lambda *args, **kwargs: [])
    monkeypatch.setattr(main, "parse_itf_entry_list", lambda entries: fresh_players)

    def fetch_players(key, driver, **_kwargs):
        fetches.append(key)
        return ["fresh acceptance response"]

    monkeypatch.setattr(main, "get_itf_players", fetch_players)

    fresh_itf_entry_lists = {}
    tournament_store, updated_cache = main.process_tournaments(
        driver=None,
        tournament_groups={
            week: {
                tournament_key: {
                    "name": "W15 Campos do Jordao",
                    "level": "W15",
                    "surface": "Hard",
                    "country": "BRA",
                    "startDate": "2026-08-10T00:00:00",
                    "endDate": "2026-08-16T00:00:00",
                }
            }
        },
        monday_map={"2026-08-10": week},
        entry_cache={tournament_key: cached_players},
        fresh_itf_entry_lists=fresh_itf_entry_lists,
    )

    assert fetches == [tournament_key]
    assert {player["name"].upper() for player in tournament_store[tournament_key]} == {"LAN MI"}
    assert {player["name"].upper() for player in updated_cache[tournament_key]} == {"LAN MI"}
    assert fresh_itf_entry_lists[tournament_key][0]["name"] == "Lan Mi"
    assert "seed_rank" not in fresh_itf_entry_lists[tournament_key][0]
    assert fresh_itf_entry_lists[tournament_key] is not fresh_players


@pytest.mark.parametrize("include_valid_rows", [False, True])
def test_malformed_itf_acceptance_preserves_cached_players_and_withdrawals(monkeypatch, include_valid_rows):
    key = "w-itf-arg-2026-fixture"
    cached_players = [{
        "player_id": "800999001", "name": "Saved Player", "country": "ARG",
        "pos": "1", "pos_num": 1, "type": "MAIN", "rank": "123",
    }]
    saved_withdrawals = [{
        "player_id": "800999003", "name": "Earlier Withdrawal", "country": "ARG",
        "pos": "2", "type": "QUAL", "rank": "400", "date": "2026-09-16",
    }]
    utils.save_json_file(main.ENTRY_WITHDRAWALS_FILE, {
        key: {"withdrawals": saved_withdrawals, "last_seen": {}, "last_checked_date": "2026-09-16"},
    })
    classifications = []
    if include_valid_rows:
        classifications = [
            {"entryClassificationCode": "MDA", "entries": [{"positionDisplay": "1", "players": [{
                "playerId": "800999002", "givenName": "Partial", "familyName": "Player",
                "nationalityCode": "ARG",
            }]}]},
            {"entryClassificationCode": "W", "entries": [{"information": "W 17 Sep 2026", "players": [{
                "playerId": "800999001", "givenName": "Saved", "familyName": "Player",
                "nationalityCode": "ARG",
            }]}]},
        ]
    classifications.append(None)
    monkeypatch.setattr(main, "utc_now", lambda: datetime(2026, 9, 17, 10, tzinfo=UTC))
    monkeypatch.setattr(main, "_load_acceptance_state", lambda: {})
    monkeypatch.setattr(main, "_save_acceptance_state", lambda state: None)
    monkeypatch.setattr(main, "get_wta_rankings_cached", lambda *args, **kwargs: [])
    monkeypatch.setattr(itf, "_fetch_itf_json", lambda *args, **kwargs: {"entryClassifications": classifications})
    fresh_itf_entry_lists = {}

    tournament_store, updated_cache = main.process_tournaments(
        None,
        {"Week": {key: {"name": "W15 Example", "level": "W15", "startDate": "2026-09-28"}}},
        {"2026-09-28": "Week"},
        {key: cached_players},
        fresh_itf_entry_lists=fresh_itf_entry_lists,
    )

    assert updated_cache[key] == cached_players
    assert [(row["player_id"], row["name"]) for row in tournament_store[key]] == [("800999001", "Saved Player")]
    assert fresh_itf_entry_lists == {}
    withdrawal_state = main.load_withdrawals(main.ENTRY_WITHDRAWALS_FILE)[key]
    assert withdrawal_state["withdrawals"] == saved_withdrawals
    assert withdrawal_state["last_checked_date"] == "2026-09-16"


def test_published_main_draw_permanently_closes_acceptance_refresh(monkeypatch):
    tournament_key = "w-itf-bra-2026-010"
    week = "Week of August 10"
    acceptance_state = {}
    cached_players = [
        {
            "pos": "1",
            "name": "Carla Markus",
            "country": "ARG",
            "type": "MAIN",
            "pos_num": 1,
        }
    ]
    tournament_groups = {
        week: {
            tournament_key: {
                "name": "W15 Campos do Jordao",
                "level": "W15",
                "surface": "Hard",
                "country": "BRA",
                "startDate": "2026-08-10T00:00:00",
                "endDate": "2026-08-16T00:00:00",
            }
        }
    }

    current_time = [datetime(2026, 8, 10, 10, 0, tzinfo=UTC)]
    monkeypatch.setattr(main, "utc_now", lambda: current_time[0])
    monkeypatch.setattr(main, "_load_acceptance_state", lambda: acceptance_state)
    monkeypatch.setattr(main, "_save_acceptance_state", lambda state: None)
    monkeypatch.setattr(main, "get_wta_rankings_cached", lambda *args, **kwargs: [])
    monkeypatch.setattr(
        main,
        "get_itf_players",
        lambda *args, **kwargs: (_ for _ in ()).throw(
            AssertionError("closed acceptance list was fetched")
        ),
    )

    process_args = {
        "driver": None,
        "tournament_groups": tournament_groups,
        "monday_map": {"2026-08-10": week},
        "entry_cache": {tournament_key: cached_players},
        "force_itf_acceptance": True,
        "fresh_itf_entry_lists": {},
    }
    main.process_tournaments(
        **process_args,
        itf_main_draw_available_keys={tournament_key},
    )

    assert acceptance_state[tournament_key]["main_draw_available_date"] == "2026-08-10"
    assert process_args["fresh_itf_entry_lists"] == {}

    current_time[0] = datetime(2026, 8, 11, 10, 0, tzinfo=UTC)
    main.process_tournaments(
        **process_args,
        itf_main_draw_available_keys=set(),
    )


def test_published_qualifying_draw_closes_acceptance_but_keeps_cached_list(monkeypatch):
    tournament_key = "w-itf-bra-2026-010"
    week = "Week of August 10"
    acceptance_state = {}
    cached_players = [
        {
            "pos": "1",
            "name": "Carla Markus",
            "country": "ARG",
            "type": "MAIN",
            "pos_num": 1,
        }
    ]
    monkeypatch.setattr(main, "utc_now", lambda: datetime(2026, 8, 8, 10, 0, tzinfo=UTC))
    monkeypatch.setattr(main, "_load_acceptance_state", lambda: acceptance_state)
    monkeypatch.setattr(main, "_save_acceptance_state", lambda state: None)
    monkeypatch.setattr(main, "get_wta_rankings_cached", lambda *args, **kwargs: [])
    monkeypatch.setattr(
        main,
        "get_itf_players",
        lambda *args, **kwargs: (_ for _ in ()).throw(
            AssertionError("acceptance list was fetched after qualifying publication")
        ),
    )

    tournament_store, updated_cache = main.process_tournaments(
        driver=None,
        tournament_groups={
            week: {
                tournament_key: {
                    "name": "W50 Example",
                    "level": "W50",
                    "surface": "Hard",
                    "country": "BRA",
                    "startDate": "2026-08-10T00:00:00",
                    "endDate": "2026-08-16T00:00:00",
                }
            }
        },
        monday_map={"2026-08-10": week},
        entry_cache={tournament_key: cached_players},
        force_itf_acceptance=True,
        qualifying_draw_available_keys={tournament_key},
    )

    assert acceptance_state[tournament_key]["qualifying_draw_available_date"] == "2026-08-08"
    assert tournament_store[tournament_key]
    assert updated_cache[tournament_key]


@pytest.mark.parametrize("day,open_for_entries", [(9, True), (10, False), (11, False)])
def test_argless_entry_list_closes_even_if_the_monday_job_was_missed(monkeypatch, day, open_for_entries):
    tournament_key = "w-itf-bra-2026-010"
    week = "Week of August 10"
    acceptance_state = {
        tournament_key: {
            "qualifying_draw_available_date": "2026-08-08",
            "main_draw_available_date": "2026-08-09",
        }
    }
    players = [
        {
            "pos": "1",
            "name": "Lan Mi",
            "country": "CHN",
            "type": "MAIN",
            "pos_num": 1,
        }
    ]
    monkeypatch.setattr(main, "utc_now", lambda: datetime(2026, 8, day, 10, 0, tzinfo=UTC))
    monkeypatch.setattr(main, "_load_acceptance_state", lambda: acceptance_state)
    monkeypatch.setattr(main, "_save_acceptance_state", lambda state: None)
    monkeypatch.setattr(main, "get_wta_rankings_cached", lambda *args, **kwargs: [])
    fetches = []

    def fetch_players(key, driver, **_kwargs):
        fetches.append(key)
        return []

    monkeypatch.setattr(main, "get_itf_players", fetch_players)

    tournament_store, _ = main.process_tournaments(
        driver=None,
        tournament_groups={
            week: {
                tournament_key: {
                    "name": "W50 Example",
                    "level": "W50",
                    "surface": "Hard",
                    "country": "BRA",
                    "startDate": "2026-08-10T00:00:00",
                    "endDate": "2026-08-16T00:00:00",
                }
            }
        },
        monday_map={"2026-08-10": week},
        entry_cache={tournament_key: players},
        force_itf_acceptance=True,
        qualifying_draw_available_keys={tournament_key},
        main_draw_available_keys={tournament_key},
    )

    assert tournament_store[tournament_key]
    state = acceptance_state[tournament_key]
    assert fetches == ([tournament_key] if open_for_entries else [])
    assert state.get("argless_entry_list_removed_date") == (None if open_for_entries else f"2026-08-{day}")
    assert "qualifying_draw_available_date" not in acceptance_state[tournament_key]
    assert "main_draw_available_date" not in acceptance_state[tournament_key]


def test_wta_argless_list_still_refreshes_until_qualifying_draw(monkeypatch):
    tournament_key = "https://www.wtatennis.com/tournaments/1000/example/2026/player-list"
    week = "Week of August 10"
    acceptance_state = {}
    cached_players = [
        {
            "pos": "1",
            "name": "Lan Mi",
            "country": "CHN",
            "type": "MAIN",
            "pos_num": 1,
        }
    ]
    monkeypatch.setattr(main, "utc_now", lambda: datetime(2026, 8, 8, 10, 0, tzinfo=UTC))
    monkeypatch.setattr(main, "_load_acceptance_state", lambda: acceptance_state)
    monkeypatch.setattr(main, "_save_acceptance_state", lambda state: None)
    monkeypatch.setattr(main, "get_wta_rankings_cached", lambda *args, **kwargs: [])
    monkeypatch.setattr(
        main,
        "scrape_tournament_players",
        lambda *args, **kwargs: (_ for _ in ()).throw(
            AssertionError("WTA player list was fetched after qualifying publication")
        ),
    )

    tournament_store, _ = main.process_tournaments(
        driver=None,
        tournament_groups={
            week: {
                tournament_key: {
                    "name": "WTA 125 Example",
                    "level": "WTA 125",
                    "surface": "Hard",
                    "country": "USA",
                    "startDate": "2026-08-10",
                    "endDate": "2026-08-16",
                }
            }
        },
        monday_map={"2026-08-10": week},
        entry_cache={tournament_key: cached_players},
        qualifying_draw_available_keys={tournament_key},
    )

    assert acceptance_state[tournament_key]["qualifying_draw_available_date"] == "2026-08-08"
    assert tournament_store[tournament_key]


def test_published_main_draw_sources_map_to_canonical_itf_keys(monkeypatch):
    monkeypatch.setattr(
        main,
        "tournament_ids_with_published_main_draw",
        lambda tournament_ids: {"101"},
    )

    result = main._itf_keys_with_published_main_draw(
        {
            "Week of August 10": {
                "W-ITF-BRA-2026-010": {"tournamentId": 101},
            }
        },
        {
            "W-ITF-USA-2026-020": {
                "draws": {"MDS": {"players": ["cached player"], "matches": []}},
            }
        },
        {
            "W-ITF-ESP-2026-030": {
                "MDS": {"players": ["prefetched player"], "matches": []},
            },
            "W-ITF-EMPTY-2026-040": {
                "MDS": {"players": [], "matches": ["empty bracket slot"]},
            }
        },
    )

    assert result == {
        "w-itf-bra-2026-010",
        "w-itf-usa-2026-020",
        "w-itf-esp-2026-030",
    }


def test_published_argless_qualifying_draw_maps_to_entry_list_key(monkeypatch):
    monkeypatch.setattr(
        main,
        "tournament_ids_with_published_qualifying_draw",
        lambda tournament_ids: {"101"},
    )

    result = main._itf_keys_with_published_qualifying_draw(
        {
            "Week of August 10": {
                "W-ITF-BRA-2026-010": {"tournamentId": 101},
            }
        },
        {},
        {},
    )

    assert result == {"w-itf-bra-2026-010"}


def test_main_draw_state_hides_entry_list_from_renderer(tmp_path):
    state_path = tmp_path / "itf_acceptance_state.json"
    state_path.write_text(
        json.dumps(
            {
                "w-itf-bra-2026-010": {"main_draw_available_date": "2026-08-09"},
                "w-itf-esp-2026-020": {"qualifying_draw_available_date": "2026-08-08"},
                "w-itf-usa-2026-030": {"argless_entry_list_removed_date": "2026-08-10"},
            }
        ),
        encoding="utf-8",
    )

    assert site_renderer._entry_list_hidden_keys(tmp_path) == {
        "w-itf-bra-2026-010",
        "w-itf-usa-2026-030",
    }


def test_missing_acceptance_data_does_not_suppress_started_itf_draw():
    tournament = {
        "startDate": "2026-08-03T00:00:00",
        "endDate": "2026-08-09T00:00:00",
    }

    reason = main._itf_draw_skip_reason(
        "w-itf-test-2026-001",
        tournament,
        acceptance_players=[],
        cached_draw_entry={},
        today=datetime(2026, 8, 4, 12, 0),
    )

    assert reason is None


def test_real_acceptance_list_without_arg_never_polls_itf_draw():
    tournament = {
        "startDate": "2026-08-03T00:00:00",
        "endDate": "2026-08-09T00:00:00",
    }
    acceptance_players = [{"name": "Player", "country": "ESP", "type": "MAIN"}]

    reason = main._itf_draw_skip_reason(
        "w-itf-test-2026-002",
        tournament,
        acceptance_players=acceptance_players,
        cached_draw_entry={},
        today=datetime(2026, 8, 4, 12, 0),
    )

    assert reason == "published acceptance list contains no ARG players"


def _published_draw(nationalities):
    return {
        "koGroups": [{
            "rounds": [{
                "matches": [{
                    "teams": [
                        {"players": [{"nationality": nationality}]}
                        for nationality in nationalities
                    ]
                }]
            }]
        }]
    }


def _published_draw_with_singular_players(nationalities):
    return {
        "koGroups": [{
            "rounds": [{
                "matches": [{
                    "teams": [
                        {"player": {"nationality": nationality}}
                        for nationality in nationalities
                    ]
                }]
            }]
        }]
    }


def _empty_draw_slots(match_count=16):
    return {
        "koGroups": [{
            "rounds": [{
                "matches": [
                    {"teams": [{"entryStatus": None}, {"entryStatus": None}]}
                    for _ in range(match_count)
                ]
            }]
        }]
    }


def test_published_qualifying_and_main_draws_can_prove_no_arg(monkeypatch):
    cache = {
        "123_Q_0": {"data": _published_draw(["ESP", "BRA"])},
        "123_M_0": {"data": _published_draw(["USA", "FRA"])},
        "456_Q_0": {"data": _published_draw(["ESP", "ARG"])},
        "456_M_0": {"data": _published_draw_with_singular_players(["USA", "FRA"])},
        "789_Q_0": {"data": _published_draw(["ESP", "BRA"])},
        "999_M_0": {"data": _empty_draw_slots()},
    }
    monkeypatch.setattr(itf_drawsheet_cache, "_load_raw_cache", lambda: cache)

    result = itf_drawsheet_cache.tournament_ids_with_definitive_no_nationality(
        [123, 456, 789],
        "ARG",
    )
    published_main_draws = itf_drawsheet_cache.tournament_ids_with_published_main_draw(
        [123, 456, 789, 999],
    )
    published_qualifying_draws = itf_drawsheet_cache.tournament_ids_with_published_qualifying_draw(
        [123, 456, 789, 999],
    )

    assert result == {"123"}
    assert published_main_draws == {"123", "456"}
    assert published_qualifying_draws == {"123", "456", "789"}

    draw_codes = (
        itf_drawsheet_cache.tournament_draw_codes_with_definitive_no_nationality(
            [123, 456, 789],
            "ARG",
        )
    )
    assert draw_codes == {
        "123": {"Q", "M"},
        "789": {"Q"},
    }

    decided_without_arg = _published_draw(["ESP", "BRA"])
    for team in decided_without_arg["koGroups"][0]["rounds"][0]["matches"][0]["teams"]:
        team["isWinner"] = False
    decided_without_arg["koGroups"][0]["rounds"][0]["matches"][0]["teams"][0]["isWinner"] = True
    assert itf_drawsheet_cache.drawsheet_is_complete_for_nationality(decided_without_arg, "ARG")

    undecided_without_arg = _published_draw(["ESP", "BRA"])
    assert not itf_drawsheet_cache.drawsheet_is_complete_for_nationality(undecided_without_arg, "ARG")


def test_no_requested_tournaments_returns_an_empty_draw_code_mapping():
    assert (
        itf_drawsheet_cache.tournament_draw_codes_with_definitive_no_nationality(
            [],
            "ARG",
        )
        == {}
    )


def test_website_fetch_can_request_only_arg_relevant_draw_type(monkeypatch):
    payload = _published_draw(["ARG", "ESP"])

    monkeypatch.setattr(draws, "get_cached_drawsheet", lambda *args, **kwargs: payload)
    monkeypatch.setattr(
        draws,
        "_parse_itf_draw",
        lambda data: {"players": ["ARG"], "matches": []},
    )

    result = draws.fetch_itf_tournament_draws(
        123,
        draw_types=["MDS"],
    )

    assert result == {"MDS": {"players": ["ARG"], "matches": []}}


def test_definitive_no_arg_draw_skips_website_polling():
    reason = main._itf_draw_skip_reason(
        "w-itf-test-2026-003",
        {
            "startDate": "2026-08-03T00:00:00",
            "endDate": "2026-08-09T00:00:00",
        },
        acceptance_players=[],
        cached_draw_entry={},
        today=datetime(2026, 8, 5, 12, 0),
        definitive_no_arg_draw=True,
    )

    assert reason == "published qualifying and main draws contain no ARG players"


def test_match_history_filter_skips_definitive_no_arg_regular_event(monkeypatch):
    tournaments = pd.DataFrame([
        {
            "tournamentKey": "w-itf-test-2026-001",
            "category": "W35",
        },
        {
            "tournamentKey": "w-itf-test-2026-002",
            "category": "W75",
        },
    ])
    monkeypatch.setattr(
        itf_load_new,
        "tournament_ids_with_definitive_no_nationality",
        lambda tournament_ids, nationality: {"101"},
    )

    eligible, skipped = itf_load_new._filter_tournaments_with_possible_arg_draws(
        tournaments,
        {
            "w-itf-test-2026-001": "101",
            "w-itf-test-2026-002": "202",
        },
    )

    assert eligible["tournamentKey"].tolist() == ["w-itf-test-2026-002"]
    assert skipped == 1


def test_missing_tournament_ids_never_change_run_status(monkeypatch):
    recorded_issues = []
    monkeypatch.setattr(
        itf_load_new,
        "record_run_issue",
        lambda *args, **kwargs: recorded_issues.append((args, kwargs)),
    )

    unresolved = itf_load_new._warn_unresolved_tournament_ids(_tournaments())

    assert unresolved == 1
    assert recorded_issues == []


def test_stale_draw_fallback_does_not_navigate_tournament_page(monkeypatch):
    stale_draws = {
        "Q": {"koGroups": [{"rounds": []}], "draw": "qualifying"},
        "M": {"koGroups": [{"rounds": []}], "draw": "main"},
    }
    navigations = []

    class FakeDriver:
        def get_cookies(self):
            return []

        def get(self, url):
            navigations.append(url)

    def cached_drawsheet(tournament_id, code, week_number, allow_stale=False):
        return stale_draws[code] if allow_stale else None

    monkeypatch.setattr(itf_load_new, "get_cached_drawsheet", cached_drawsheet)
    monkeypatch.setattr(
        itf_load_new.requests,
        "get",
        lambda *args, **kwargs: SimpleNamespace(
            status_code=403,
            text="<meta name='robots' content='noindex,nofollow'>",
        ),
    )
    monkeypatch.setattr(itf_load_new.time, "sleep", lambda seconds: None)
    monkeypatch.setattr(itf_load_new, "record_run_issue", lambda *args, **kwargs: None)

    result = itf_load_new.fetch_tournament_draw_data(
        123,
        "Cached Event",
        ["Q", "M"],
        max_attempts=1,
        external_driver=FakeDriver(),
    )

    assert result == stale_draws
    assert navigations == []


def test_draw_size_fetch_uses_stale_cache_when_optional_api_is_blocked(monkeypatch):
    stale_draw = _published_draw(["ARG", "ESP"])
    for player_id, team in enumerate(stale_draw["koGroups"][0]["rounds"][0]["matches"][0]["teams"], start=800000001):
        team["players"][0]["playerId"] = str(player_id)
    cache_calls = []
    request_kwargs = {}

    def cached_drawsheet(tournament_id, code, week_number, allow_stale=False):
        cache_calls.append(allow_stale)
        return stale_draw if allow_stale else None

    def blocked_request(*args, **kwargs):
        request_kwargs.update(kwargs)
        raise RuntimeError("HTTP 403")

    monkeypatch.setattr(
        tournament_sizes_update,
        "get_cached_drawsheet",
        cached_drawsheet,
    )
    monkeypatch.setattr(
        tournament_sizes_update,
        "get_with_retry",
        blocked_request,
    )

    result = tournament_sizes_update.itf_fetch_drawsheet(123, "M")

    assert result == stale_draw
    assert cache_calls == [False, True]
    assert request_kwargs["failure_status"] is None
    assert request_kwargs["attempts"] == 1
    assert request_kwargs["params"] == {
        "eventClassificationCode": "M",
        "matchTypeCode": "S",
        "tourType": "N",
        "tournamentId": "123",
        "weekNumber": 0,
    }
    assert "json" not in request_kwargs


def test_invalid_itf_browser_session_fast_fails_to_http_fallback(monkeypatch):
    calls = {"browser": 0, "http": 0}

    class InvalidDriver:
        def execute_async_script(self, *args):
            calls["browser"] += 1
            raise itf.InvalidSessionIdException("invalid session id")

        def get_cookies(self):
            raise AssertionError("dead browser should not be queried again")

    def http_fallback(*args, **kwargs):
        calls["http"] += 1
        return {"tournamentId": 123}

    monkeypatch.setattr(itf, "_itf_browser_unavailable", False)
    monkeypatch.setattr(itf, "_itf_session_warmed", True)
    monkeypatch.setattr(itf, "_itf_wait_for_rate_limit", lambda: None)
    monkeypatch.setattr(itf, "_fetch_itf_json_via_requests", http_fallback)

    result = itf._fetch_itf_json(
        InvalidDriver(),
        "https://example.test/GetEventFilters",
        retries=3,
    )

    assert result == {"tournamentId": 123}
    assert calls == {"browser": 1, "http": 1}
    assert itf._itf_browser_unavailable is True


def test_itf_schedule_day_list_survives_browser_navigation(monkeypatch):
    days = [{"orderOfPlayDayId": 123, "playDate": "2026-12-04T00:00:00"}]

    class Driver:
        def get(self, url):
            assert url.endswith("GetOrderOfPlayDays")

        def find_element(self, *_):
            return SimpleNamespace(text=json.dumps(days))

    monkeypatch.setattr(itf, "_itf_session_warmed", True)
    monkeypatch.setattr(itf, "_itf_browser_unavailable", False)
    monkeypatch.setattr(itf, "_fetch_itf_text", lambda *args, **kwargs: "")
    monkeypatch.setattr(itf, "_itf_wait_for_rate_limit", lambda: None)
    monkeypatch.setattr(itf.time, "sleep", lambda _: None)
    monkeypatch.setattr(itf, "_fetch_itf_json_via_requests", lambda *args, **kwargs: pytest.fail("Extra request"))
    assert itf._fetch_itf_json(Driver(), "https://example.test/GetOrderOfPlayDays", retries=1) == days


def test_itf_navigation_transport_timeout_falls_back_to_http(monkeypatch):
    calls = {"navigation": 0, "http": 0}
    endpoint = "https://example.test/TournamentApi/GetCalendar"

    class TimedOutDriver:
        def execute_async_script(self, *args):
            return {"ok": False, "error": "timeout"}

        def get(self, url):
            calls["navigation"] += 1
            raise ReadTimeoutError(None, url, "read timed out")

        def get_cookies(self):
            return []

    def http_fallback(*args, **kwargs):
        calls["http"] += 1
        return {"items": [{"tournamentKey": "w-test"}], "totalItems": 1}

    monkeypatch.setattr(itf, "_itf_browser_unavailable", False)
    monkeypatch.setattr(itf, "_itf_session_warmed", True)
    monkeypatch.setattr(itf, "_itf_wait_for_rate_limit", lambda: None)
    monkeypatch.setattr(itf, "_fetch_itf_json_via_requests", http_fallback)

    result = itf._fetch_itf_json(TimedOutDriver(), endpoint, retries=1)

    assert result == {"items": [{"tournamentKey": "w-test"}], "totalItems": 1}
    assert calls == {"navigation": 1, "http": 1}


def test_itf_lazy_browser_stays_dormant_when_direct_json_succeeds(monkeypatch):
    browser_starts = []
    lazy_driver = LazyBrowserSession(lambda: browser_starts.append(True))

    monkeypatch.setattr(
        itf,
        "_fetch_itf_json_via_requests",
        lambda *args, **kwargs: {"items": [{"tournamentKey": "w-test"}], "totalItems": 1},
    )

    result = itf._fetch_itf_json(
        lazy_driver,
        "https://example.test/TournamentApi/GetCalendar",
        retries=1,
    )

    assert result["totalItems"] == 1
    assert browser_starts == []
    assert lazy_driver.started is False


def test_itf_lazy_browser_starts_after_direct_request_is_blocked(monkeypatch):
    browser_starts = []
    navigations = []
    request_options = []

    class Browser:
        def get(self, url):
            navigations.append(url)

        def execute_async_script(self, *args):
            return {"ok": True, "status": 200, "text": '{"tournamentId":123}'}

    def create_browser():
        browser_starts.append(True)
        return Browser()

    def blocked_direct_request(*args, **kwargs):
        request_options.append(kwargs)
        return None

    lazy_driver = LazyBrowserSession(create_browser)
    monkeypatch.setattr(itf, "_itf_browser_unavailable", False)
    monkeypatch.setattr(itf, "_itf_session_warmed", False)
    monkeypatch.setattr(itf, "_itf_wait_for_rate_limit", lambda: None)
    monkeypatch.setattr(itf.time, "sleep", lambda seconds: None)
    monkeypatch.setattr(itf, "_fetch_itf_json_via_requests", blocked_direct_request)

    result = itf._fetch_itf_json(
        lazy_driver,
        "https://example.test/TournamentApi/GetEventFilters",
        retries=1,
    )

    assert result == {"tournamentId": 123}
    assert browser_starts == [True]
    assert navigations == [itf.ITF_CALENDAR_PAGE_URL]
    assert request_options[0]["report_failure"] is False


def test_itf_blocked_request_reports_response_details(monkeypatch):
    recorded = []
    response = SimpleNamespace(
        status_code=200,
        text="<html><script src='/_Incapsula_Resource'></script></html>",
        headers={"content-type": "text/html"},
    )

    monkeypatch.setattr(itf, "_itf_wait_for_rate_limit", lambda: None)
    monkeypatch.setattr(itf.requests, "get", lambda *args, **kwargs: response)
    monkeypatch.setattr(itf, "report_run_issue", lambda *args, **kwargs: recorded.append((args, kwargs)))

    assert (
        itf._fetch_itf_json_via_requests(
            "https://example.test/api",
            retries=1,
            failure_severity="degraded",
            failure_component="itf-player-profile",
            failure_operation="fetch player profile",
        )
        is None
    )

    assert recorded[0][0][:2] == ("itf-player-profile", "fetch player profile")
    assert recorded[0][1]["severity"] == "degraded"
    error = recorded[0][0][2]
    assert error.component == "itf-player-profile"
    assert error.operation == "fetch player profile"
    assert error.context["cause"] == "Incapsula HTML challenge"
    assert error.context["status_code"] == 200
    assert error.context["content_type"] == "text/html"
    assert error.context["response_bytes"] > 0


@pytest.mark.parametrize(
    ("json_payload", "html_recovered", "has_saved_list", "expected_status"),
    [
        (None, True, False, "running"),
        (None, False, False, "partial"),
        (None, False, True, "degraded"),
        ({"entryClassifications": []}, False, False, "running"),
    ],
)
def test_itf_acceptance_reports_only_unrecovered_failure(
    monkeypatch, tmp_path, json_payload, html_recovered, has_saved_list, expected_status
):
    status_path = tmp_path / "run.json"
    initialize_run_state(status_path, "test-run", tmp_path / "stage")
    monkeypatch.setenv("WTARG_RUN_STATUS_PATH", str(status_path))
    monkeypatch.setattr(itf, "_itf_calendar_raw", [{
        "tournamentKey": "w-test",
        "tournamentLink": "https://www.itftennis.com/en/tournament/w-test",
    }])
    monkeypatch.setattr(itf, "_itf_session_warmed", True)
    monkeypatch.setattr(itf, "_itf_browser_unavailable", False)
    monkeypatch.setattr(itf, "_itf_wait_for_rate_limit", lambda: None)
    monkeypatch.setattr(itf, "_itf_note_blocked_response", lambda: None)
    monkeypatch.setattr(itf.time, "sleep", lambda seconds: None)
    monkeypatch.setattr(itf.requests, "get", lambda *args, **kwargs: SimpleNamespace(
        status_code=403,
        text="<html>blocked</html>",
        headers={"content-type": "text/html"},
    ))
    navigated_urls = []

    class AcceptanceDriver:
        page_source = (
            '<div class="acceptance-lists__details"><h3>Main Draw</h3>'
            '<tbody class="acceptance-list__information">'
            '<tr><td>1</td><td>ARG Test Player</td><td>123</td></tr>'
            '</tbody></div>'
            if html_recovered else ""
        )

        def get(self, url):
            navigated_urls.append(url)

        def execute_async_script(self, *args):
            if json_payload is not None:
                return {"ok": True, "text": json.dumps(json_payload)}
            return {"ok": False}

        def find_element(self, *args):
            raise itf.WebDriverException("no JSON body")

        def get_cookies(self):
            return []

    entries = itf.get_itf_players("w-test", AcceptanceDriver(), has_saved_list=has_saved_list)

    assert navigated_urls[-1] == "https://www.world.tennis/en/tournament/w-test/acceptance-list"
    assert bool(entries) is html_recovered
    state = load_run_state(status_path)
    assert state["status"] == expected_status
    assert [issue["severity"] for issue in state["issues"]] == (
        [expected_status] if expected_status != "running" else []
    )


@pytest.mark.parametrize(
    ("recovered_tid", "expected_status"),
    [(123, "running"), (None, "partial")],
)
def test_itf_event_filters_classify_after_navigation(monkeypatch, tmp_path, recovered_tid, expected_status):
    status_path = tmp_path / "run.json"
    initialize_run_state(status_path, "test-run", tmp_path / "stage")
    monkeypatch.setenv("WTARG_RUN_STATUS_PATH", str(status_path))
    monkeypatch.setattr(itf, "madrid_today", lambda: date(2026, 8, 10))
    monkeypatch.setattr(itf, "_fetch_itf_calendar_raw", lambda driver: [{
        "tournamentKey": "w-test",
        "tournamentName": "W35 Example",
        "startDate": "2026-08-10",
    }])
    monkeypatch.setattr(itf, "_load_itf_event_filters_cache", lambda: {})
    monkeypatch.setattr(itf, "_save_itf_event_filters_cache", lambda cache: None)
    monkeypatch.setattr(itf, "_itf_session_warmed", True)
    monkeypatch.setattr(itf, "_itf_browser_unavailable", False)
    monkeypatch.setattr(itf, "_itf_wait_for_rate_limit", lambda: None)
    monkeypatch.setattr(itf, "_itf_note_blocked_response", lambda: None)
    monkeypatch.setattr(itf.time, "sleep", lambda seconds: None)
    monkeypatch.setattr(itf.requests, "get", lambda *args, **kwargs: SimpleNamespace(
        status_code=403,
        text="<html>blocked</html>",
        headers={"content-type": "text/html"},
    ))
    navigation_responses = iter([None, {"tournamentId": recovered_tid} if recovered_tid else None])
    monkeypatch.setattr(itf, "_fetch_itf_json_via_navigation", lambda *args, **kwargs: next(navigation_responses))

    class Driver:
        def get(self, url):
            pass

        def execute_async_script(self, *args):
            return {"ok": False}

        def get_cookies(self):
            return []

    result = itf.get_draws_itf_tournament_list(Driver())

    assert next(iter(next(iter(result.values())).values()))["tournamentId"] == recovered_tid
    assert load_run_state(status_path)["status"] == expected_status


def test_itf_event_filter_ids_for_next_week_are_deferred_on_weekdays(monkeypatch, tmp_path):
    status_path = tmp_path / "run.json"
    initialize_run_state(status_path, "test-run", tmp_path / "stage")
    monkeypatch.setenv("WTARG_RUN_STATUS_PATH", str(status_path))
    monkeypatch.setattr(itf, "madrid_today", lambda: date(2026, 8, 11))
    monkeypatch.setattr(itf, "_fetch_itf_calendar_raw", lambda driver: [{
        "tournamentKey": "w-next-week",
        "tournamentName": "W35 Example",
        "startDate": "2026-08-17",
    }])
    monkeypatch.setattr(itf, "_load_itf_event_filters_cache", lambda: {})
    monkeypatch.setattr(itf, "_fetch_itf_json", lambda *args, **kwargs: pytest.fail("unexpected event-filter request"))

    result = itf.get_draws_itf_tournament_list(driver=None, include_next_week=True)
    tournament = next(iter(next(iter(result.values())).values()))

    assert tournament["tournamentId"] is None
    assert load_run_state(status_path)["status"] == "running"
    assert load_run_state(status_path)["issues"] == []


def test_scheduled_draws_fill_sunday_finals_on_monday_and_remove_them_on_tuesday(monkeypatch, tmp_path):
    wta_key = "https://www.wtatennis.com/tournaments/2056/angers-125/2026/player-list"
    itf_key = "w-itf-per-2026-001"
    today = date(2026, 12, 7)
    incomplete = {"players": [{"name": "Player", "country": "ARG"}], "num_rounds": 2,
                  "matches": [{"round": 1, "winner_name": "Player", "score": "61 61"}]}
    final = {"round": 2, "winner_name": "Player", "score": "64 62"}
    complete = {**incomplete, "matches": [*incomplete["matches"], final]}
    brackets = {
        key: {"name": name, "week": "Week of November 30", "startDate": "2026-11-30", "endDate": "2026-12-06",
              "draws": {"MDS": incomplete}}
        for key, name in ((wta_key, "WTA 125 Angers"), (itf_key, "W15 Lima"))
    }
    brackets[itf_key]["draws"]["QS"] = complete
    saved = utils.compress_draws_store_cache(brackets)
    completed, fetched = set(), []

    monkeypatch.setattr(main, "madrid_today", lambda: today)
    monkeypatch.setattr(main, "ITF_ACCEPTANCE_STATE_FILE", str(tmp_path / "itf_acceptance_state.json"))
    monkeypatch.setattr(main, "madrid_now", lambda: datetime.combine(today, datetime.min.time()))
    monkeypatch.setattr(itf, "madrid_today", lambda: today)
    monkeypatch.setattr(itf, "_fetch_itf_calendar_raw", lambda driver: [{
        "tournamentKey": itf_key, "tournamentName": "W15 Lima", "startDate": "2026-11-30", "endDate": "2026-12-06",
    }])
    monkeypatch.setattr(itf, "_load_itf_event_filters_cache", lambda: {itf_key: 100})
    monkeypatch.setattr(main, "_load_itf_event_filters_cache", lambda: {itf_key: 100})
    monkeypatch.setattr(main, "tournament_draw_codes_with_definitive_no_nationality", lambda *args: {})
    monkeypatch.setattr(main.subprocess, "run", lambda *args, **kwargs: None)
    monkeypatch.setattr(main, "load_cache", lambda path: saved if path == main.DRAWS_STORE_CACHE_FILE else {})
    monkeypatch.setattr(main, "set_cache_entry_meta", lambda *args, **kwargs: None)
    monkeypatch.setattr(main, "mark_draw_completed", completed.add)
    monkeypatch.setattr(main, "is_draw_completed", completed.__contains__)
    monkeypatch.setattr(main, "load_wtn_cache", lambda path: {})
    monkeypatch.setattr(main, "propagate_wtn", lambda *args, **kwargs: None)

    def save(path, data, **kwargs):
        if path == main.DRAWS_STORE_CACHE_FILE:
            saved.clear()
            saved.update(utils.compress_draws_store_cache(data))
        elif path == main.ITF_ACCEPTANCE_STATE_FILE:
            utils.save_json_file(path, data, **kwargs)

    def fetch_wta(key, year, *, start_date, draw_types):
        assert (key, year, start_date, draw_types) == (wta_key, "2026", "2026-11-30", ["MDS"])
        fetched.append(key)
        return {"MDS": complete}

    def fetch_itf(tid, **kwargs):
        assert tid == 100 and "MDS" in kwargs["draw_types"]
        fetched.append(itf_key)
        return {"MDS": complete}, {}

    monkeypatch.setattr(main, "save_json_file", save)
    monkeypatch.setattr(main, "fetch_tournament_draws", fetch_wta)
    monkeypatch.setattr(main, "fetch_itf_tournament_draws", fetch_itf)

    main._collect_scheduled_itf_draws(driver=None)
    assert set(fetched) == {itf_key, wta_key}
    restored = utils.expand_draws_store_cache(saved)
    for key in fetched:
        assert restored[key]["draws"]["MDS"]["matches"][-1] == final
    acceptance = main._load_acceptance_state()
    assert acceptance[wta_key]["main_draw_available_date"] == "2026-12-07"
    assert acceptance[itf_key]["main_draw_available_date"] == "2026-12-07"
    assert acceptance[itf_key]["qualifying_draw_available_date"] == "2026-12-07"

    main._collect_scheduled_itf_draws(driver=None)
    assert len(fetched) == 2
    assert len(saved) == 2

    today = date(2026, 12, 8)
    main._collect_scheduled_itf_draws(driver=None)
    assert len(fetched) == 2
    assert saved == {}


def test_itf_event_filter_ids_for_next_week_are_fetched_on_weekends(monkeypatch):
    monkeypatch.setattr(itf, "madrid_today", lambda: date(2026, 8, 15))
    monkeypatch.setattr(itf, "_fetch_itf_calendar_raw", lambda driver: [{
        "tournamentKey": "w-next-week",
        "tournamentName": "W35 Example",
        "startDate": "2026-08-17",
    }])
    monkeypatch.setattr(itf, "_load_itf_event_filters_cache", lambda: {})
    monkeypatch.setattr(itf, "_save_itf_event_filters_cache", lambda cache: None)
    monkeypatch.setattr(itf, "_fetch_itf_json", lambda *args, **kwargs: {"tournamentId": 123})
    monkeypatch.setattr(itf.time, "sleep", lambda seconds: None)

    result = itf.get_draws_itf_tournament_list(driver=None, include_next_week=True)

    assert next(iter(next(iter(result.values())).values()))["tournamentId"] == 123


def test_itf_event_filter_cache_normalizes_ids_and_drops_invalid_values(monkeypatch, tmp_path):
    cache_path = tmp_path / "event-filters.json"
    cache_path.write_text(
        json.dumps({"W-VALID": "123", "w-none": "None", "w-zero": 0}),
        encoding="utf-8",
    )
    monkeypatch.setattr(itf, "_ITF_EVENT_FILTERS_CACHE_FILE", str(cache_path))
    monkeypatch.setattr(itf, "_itf_event_filters_cache", None)

    assert itf._load_itf_event_filters_cache() == {"w-valid": 123}


def test_itf_id_failure_retries_a_tournament_outside_the_normal_history_window(monkeypatch, tmp_path):
    status_path = tmp_path / "status.json"
    retries = tmp_path / "retries.json"
    retries.write_text("{}", encoding="utf-8")
    monkeypatch.setenv(RETRIES_ENV, str(retries))
    monkeypatch.setenv("WTARG_RUN_STATUS_PATH", str(status_path))
    monkeypatch.setenv("WTARG_ITF_CALENDAR_MODE", "saved")
    key = "w-itf-arg-2026-001"
    event = {"tournamentKey": key, "tournamentName": "W35 Retry Event", "category": "W35",
             "startDate": "2026-08-17", "endDate": "2026-08-23"}
    initialize_run_state(status_path, "unavailable", tmp_path)
    monkeypatch.setattr(itf, "madrid_today", lambda: date(2026, 8, 20))
    monkeypatch.setattr(itf, "_fetch_itf_calendar_raw", lambda _driver: [event])
    monkeypatch.setattr(itf, "_load_itf_event_filters_cache", lambda: {})
    monkeypatch.setattr(itf, "_fetch_itf_json", lambda *_args, **_kwargs: None)
    monkeypatch.setattr(itf, "_fetch_itf_json_via_navigation", lambda *_args, **_kwargs: None)
    monkeypatch.setattr(itf.time, "sleep", lambda _delay: None)
    itf.get_draws_itf_tournament_list(None)
    assert load_run_state(status_path)["status"] == "degraded"
    assert list(load_result_retries()["itf"]) == [key]

    initialize_run_state(status_path, "retry", tmp_path)
    monkeypatch.setattr(itf_load_new, "madrid_today", lambda: date(2026, 9, 14))
    monkeypatch.setattr(itf_load_new, "_load_cached_calendar_tournaments", lambda *_args, **_kwargs: [])
    monkeypatch.setattr(itf_load_new, "ITF_EVENT_FILTERS_CACHE_FILE", str(tmp_path / "event-ids.json"))
    available = False
    monkeypatch.setattr(itf_load_new, "get_with_retry", lambda *_args, **_kwargs: SimpleNamespace(
        status_code=200, text='{"tournamentId":123}' if available else "<html>Unavailable</html>",
        json=lambda: {"tournamentId": 123},
    ))
    monkeypatch.setattr(itf_load_new, "load_cache", lambda _path: {})
    monkeypatch.setattr(itf_load_new, "save_json_file", lambda *_args: None)
    monkeypatch.setattr(itf_load_new, "is_draw_completed", lambda _key: False)
    monkeypatch.setattr(itf_load_new, "tournament_draw_codes_with_definitive_no_nationality", lambda *_args: {})
    monkeypatch.setattr(itf_load_new, "tournament_ids_with_definitive_no_nationality", lambda *_args: set())
    monkeypatch.setattr(itf_load_new, "fetch_tournament_draw_data", lambda _tid, _name, codes, **_kwargs: {
        code: {"code": code} for code in codes
    })
    monkeypatch.setattr(itf_load_new, "parse_drawsheet", lambda _data, tournament, code, **_kwargs: [
        {"tournamentId": tournament["tournamentId"], "draw": code},
    ])
    monkeypatch.setattr(itf_load_new, "apply_shared_match_dates", lambda *_args: None)
    monkeypatch.setattr(itf_load_new, "sync_itf_players", lambda *_args: 0)
    archived = []
    monkeypatch.setattr(itf_load_new, "update_csv_smart", lambda _path, rows, **_kwargs: archived.extend(
        rows.to_dict("records"),
    ))

    itf_load_new.main()
    assert archived == []
    assert load_run_state(status_path)["status"] == "degraded"
    assert list(load_result_retries()["itf"]) == [key]

    available = True
    initialize_run_state(status_path, "recovered", tmp_path)
    itf_load_new.main()
    assert [(row["tournamentId"], row["draw"]) for row in archived] == [("123", "Q"), ("123", "M")]
    assert load_result_retries() == {}


def test_itf_id_loader_does_not_cache_null_tournament_id(monkeypatch, tmp_path):
    cache_path = tmp_path / "event-filters.json"
    response = SimpleNamespace(
        status_code=200,
        text='{"tournamentId":null}',
        json=lambda: {"tournamentId": None},
    )
    monkeypatch.setattr(itf_load_new, "ITF_EVENT_FILTERS_CACHE_FILE", str(cache_path))
    monkeypatch.setattr(itf_load_new, "get_with_retry", lambda *args, **kwargs: response)

    assert json.loads(itf_load_new.fetch_itf_ids_to_json(["w-null"])) == []
    assert not cache_path.exists()


def test_itf_calendar_refresh_uses_cached_items_as_degraded_fallback(monkeypatch):
    cached_items = [{"tournamentKey": "cached-event", "startDate": "2026-08-24"}]
    refresh_calls = []

    monkeypatch.setattr(itf, "_itf_calendar_raw", None)
    monkeypatch.setattr(
        itf,
        "_load_itf_calendar_disk_cache",
        lambda target_year, max_age_seconds=None: cached_items,
    )

    def failed_refresh(*args, **kwargs):
        refresh_calls.append(kwargs)
        return [], 0, False

    monkeypatch.setattr(itf, "_fetch_itf_calendar_range", failed_refresh)

    assert itf._fetch_itf_calendar_raw(None) == cached_items
    assert refresh_calls[0]["failure_severity"] == "degraded"


@pytest.mark.parametrize("mode,complete,expected_calls", [
    ("saved", True, 0), ("refresh", False, 1), ("refresh", True, 1),
])
def test_scheduled_calendar_uses_saved_or_complete_provider_data(monkeypatch, mode, complete, expected_calls):
    saved = [{"tournamentKey": "saved"}]
    live = [{"tournamentKey": "current"}]
    calls = []
    saves = []
    monkeypatch.setenv("WTARG_ITF_CALENDAR_MODE", mode)
    monkeypatch.setattr(itf, "_itf_calendar_raw", None)
    monkeypatch.setattr(itf, "madrid_today", lambda: date(2026, 12, 6))
    monkeypatch.setattr(itf, "_load_itf_calendar_disk_cache", lambda *args, **kwargs: saved)

    def fetch(_driver, date_from, date_to, **kwargs):
        calls.append((date_from, date_to))
        return live, 1, complete

    monkeypatch.setattr(itf, "_fetch_itf_calendar_range", fetch)
    monkeypatch.setattr(itf, "_save_itf_calendar_disk_cache", lambda *args, **kwargs: saves.append(args))
    expected = live if mode == "refresh" and complete else saved
    assert itf._fetch_itf_calendar_raw(None) == expected
    assert calls == [("2026-01-01", "2027-12-31")] * expected_calls
    assert saves == ([(live, 2026)] if expected is live else [])


@pytest.mark.parametrize("fresh_cache", [False, True])
def test_itf_calendar_refresh_includes_next_season(monkeypatch, fresh_cache):
    cached = {"tournamentKey": "w-itf-tun-2026-048", "startDate": "2026-12-28"}
    published = {"tournamentKey": "w-itf-tun-2027-001", "startDate": "2027-01-04"}
    calls = []
    saves = []
    monkeypatch.setattr(itf, "madrid_today", lambda: date(2026, 10, 27))
    monkeypatch.setattr(itf, "_itf_calendar_raw", None)
    monkeypatch.setattr(
        itf,
        "_load_itf_calendar_disk_cache",
        lambda target_year, max_age_seconds=None: [cached] if fresh_cache or max_age_seconds is None else [],
    )
    monkeypatch.setattr(itf, "_save_itf_calendar_disk_cache", lambda *args, **kwargs: saves.append((args, kwargs)))

    def refresh(_driver, date_from, date_to, **kwargs):
        calls.append((date_from, date_to))
        return [cached, published], 2, True

    monkeypatch.setattr(itf, "_fetch_itf_calendar_range", refresh)

    assert itf._fetch_itf_calendar_raw(None) == [cached, published]
    assert calls == [("2026-10-27" if fresh_cache else "2026-01-01", "2027-12-31")]
    assert saves[0][0] == ([cached, published], 2026)
    assert saves[0][1].get("complete", False) is not fresh_cache


def test_itf_calendar_partial_refresh_preserves_cache_and_next_season(monkeypatch):
    cached = {"tournamentKey": "cached-event", "startDate": "2026-12-21"}
    published = {"tournamentKey": "new-event", "startDate": "2027-01-04"}
    calls = []
    monkeypatch.setattr(itf, "madrid_today", lambda: date(2026, 10, 27))
    monkeypatch.setattr(itf, "_itf_calendar_raw", None)
    monkeypatch.setattr(
        itf,
        "_load_itf_calendar_disk_cache",
        lambda target_year, max_age_seconds=None: [cached] if max_age_seconds is None else [],
    )
    monkeypatch.setattr(itf, "_save_itf_calendar_disk_cache", lambda *args, **kwargs: None)

    def partial_refresh(_driver, date_from, date_to, **kwargs):
        calls.append((date_from, date_to))
        return ([], 0, False) if kwargs["ascending"] else ([published], 1, True)

    monkeypatch.setattr(itf, "_fetch_itf_calendar_range", partial_refresh)

    assert itf._fetch_itf_calendar_raw(None) == [cached, published]
    assert calls == [("2026-01-01", "2027-12-31"), ("2026-10-27", "2027-12-31")]


def test_itf_calendar_old_single_season_cache_requires_wider_refresh(monkeypatch, tmp_path):
    cache_path = tmp_path / "itf_calendar_cache.json"
    cached = {"tournamentKey": "cached-event", "startDate": "2026-12-21"}
    cache_path.write_text(json.dumps({"year": 2026, "items": [cached]}), encoding="utf-8")
    monkeypatch.setattr(itf, "ITF_CALENDAR_CACHE_FILE", str(cache_path))
    monkeypatch.setattr(utils, "_CACHE_STATE_FILE", str(tmp_path / "cache_state.json"))
    monkeypatch.setattr(utils, "_CACHE_STATE_CACHE", None)
    monkeypatch.setattr(itf, "utc_now", lambda: datetime(2026, 10, 27, 12, tzinfo=UTC))
    monkeypatch.setattr(itf, "utc_now_iso", lambda: "2026-10-27T12:00:00Z")
    utils.set_cache_file_meta(cache_path, year=2026, fetchedAt="2026-10-27T12:00:00Z")

    assert itf._load_itf_calendar_disk_cache(target_year=2026) == [cached]
    assert itf._load_itf_calendar_disk_cache(target_year=2026, max_age_seconds=itf._ITF_CALENDAR_CACHE_TTL) == []

    itf._save_itf_calendar_disk_cache([cached], 2026, complete=True)
    assert utils.get_cache_file_meta(cache_path)["endYear"] == 2027
    assert itf._load_itf_calendar_disk_cache(target_year=2026, max_age_seconds=itf._ITF_CALENDAR_CACHE_TTL) == [cached]


def test_full_itf_calendar_numbers_duplicates_per_season(monkeypatch):
    rows = [
        {"tournamentName": "W15 Monastir", "startDate": "2026-11-02", "tournamentKey": "w-itf-tun-2026-040"},
        {"tournamentName": "W15 Monastir", "startDate": "2026-12-21", "tournamentKey": "w-itf-tun-2026-047"},
        {"tournamentName": "W15 Monastir", "startDate": "2026-12-28", "tournamentKey": "w-itf-tun-2027-001"},
        {"tournamentName": "W15 Monastir", "startDate": "2027-01-04", "tournamentKey": "w-itf-tun-2027-002"},
        {"tournamentName": "W75 Porto", "startDate": "2026-11-02", "tournamentKey": "w-itf-por-2026-001"},
        {"tournamentName": "W75 Porto", "startDate": "2027-01-04", "tournamentKey": "w-itf-por-2027-001"},
    ]
    monkeypatch.setattr(itf, "madrid_today", lambda: date(2026, 10, 27))
    monkeypatch.setattr(itf, "_fetch_itf_calendar_raw", lambda _driver: rows)

    assert [item["name"] for item in itf.get_full_itf_calendar(None)] == [
        "W15 Monastir 1", "W15 Monastir 2", "W15 Monastir 1", "W15 Monastir 2", "W75 Porto", "W75 Porto",
    ]


def test_itf_calendar_rollover_preserves_published_events_when_refresh_fails(monkeypatch, tmp_path):
    cache_path = tmp_path / "itf_calendar_cache.json"
    past = {"tournamentKey": "past-event", "startDate": "2026-12-21", "endDate": "2026-12-27"}
    ongoing = {"tournamentKey": "ongoing-event", "startDate": "2026-12-28", "endDate": "2027-01-03"}
    published = {"tournamentKey": "published-event", "startDate": "2027-01-04"}
    monkeypatch.setattr(itf, "ITF_CALENDAR_CACHE_FILE", str(cache_path))
    monkeypatch.setattr(utils, "_CACHE_STATE_FILE", str(tmp_path / "cache_state.json"))
    monkeypatch.setattr(utils, "_CACHE_STATE_CACHE", None)
    itf._save_itf_calendar_disk_cache([past, ongoing, published], 2026, complete=True)
    monkeypatch.setattr(itf, "madrid_today", lambda: date(2027, 1, 1))
    monkeypatch.setattr(itf, "_itf_calendar_raw", None)
    monkeypatch.setattr(itf, "_fetch_itf_calendar_range", lambda *args, **kwargs: ([], 0, False))

    assert itf._load_itf_calendar_disk_cache(target_year=2027) == [ongoing, published]
    assert itf._fetch_itf_calendar_raw(None) == [ongoing, published]
    assert utils.get_cache_file_meta(cache_path)["year"] == 2026
    assert itf._load_itf_calendar_disk_cache(target_year=2027, max_age_seconds=itf._ITF_CALENDAR_CACHE_TTL) == []


def test_itf_calendar_fallback_does_not_renew_release_freshness(monkeypatch, tmp_path):
    cache_path = tmp_path / "itf_calendar_cache.json"
    monkeypatch.setattr(itf, "ITF_CALENDAR_CACHE_FILE", str(cache_path))
    monkeypatch.setattr(utils, "_CACHE_STATE_FILE", str(tmp_path / "cache_state.json"))
    monkeypatch.setattr(utils, "_CACHE_STATE_CACHE", None)
    clock = {"now": "2026-08-01T12:00:00Z"}
    monkeypatch.setattr(itf, "utc_now_iso", lambda: clock["now"])
    monkeypatch.setattr(itf, "utc_now", lambda: datetime.fromisoformat(clock["now"].replace("Z", "+00:00")))
    monkeypatch.setattr(
        itf, "madrid_today", lambda: datetime.fromisoformat(clock["now"].replace("Z", "+00:00")).date()
    )

    cached = {"tournamentKey": "cached-event", "startDate": "2026-08-24"}
    live = {"tournamentKey": "new-event", "startDate": "2026-08-31"}
    itf._save_itf_calendar_disk_cache([cached], 2026, complete=True)

    def partial_refresh(_driver, _date_from, _date_to, **kwargs):
        return ([live], 0, False) if kwargs["ascending"] else ([], 0, False)

    monkeypatch.setattr(itf, "_fetch_itf_calendar_range", partial_refresh)
    clock["now"] = "2026-08-01T13:00:00Z"
    monkeypatch.setattr(itf, "_itf_calendar_raw", None)
    assert len(itf._fetch_itf_calendar_raw(None)) == 2
    assert utils.get_cache_file_meta(cache_path)["fetchedAt"] == "2026-08-01T12:00:00Z"

    for attempted_at in ("2026-08-20T12:00:00Z", "2026-08-21T12:00:00Z"):
        clock["now"] = attempted_at
        monkeypatch.setattr(itf, "_itf_calendar_raw", None)
        assert len(itf._fetch_itf_calendar_raw(None)) == 2
        metadata = utils.get_cache_file_meta(cache_path)
        assert metadata["fetchedAt"] == "2026-08-01T12:00:00Z"
        assert metadata["lastAttemptAt"] == attempted_at

    policy = QualityPolicyModel(
        schema_version=1, tables={}, cache_freshness={"itf_calendar_cache.json": 7}
    )
    with pytest.raises(DataValidationError, match="cache was fetched"):
        _validate_freshness(tmp_path, policy, date(2026, 8, 22))

    monkeypatch.setattr(itf, "_itf_calendar_raw", None)
    monkeypatch.setattr(itf, "_fetch_itf_calendar_range", lambda *args, **kwargs: ([cached, live], 2, True))
    assert len(itf._fetch_itf_calendar_raw(None)) == 2
    assert utils.get_cache_file_meta(cache_path)["fetchedAt"] == clock["now"]
    assert "cache:itf_calendar_cache.json" in _validate_freshness(tmp_path, policy, date(2026, 8, 22))


def test_cloudflare_itf_calendar_import_keeps_dates_and_rejects_partial_updates(monkeypatch, tmp_path):
    cache_path = tmp_path / "itf_calendar_cache.json"
    monkeypatch.setattr(itf, "ITF_CALENDAR_CACHE_FILE", str(cache_path))
    monkeypatch.setattr(itf, "madrid_today", lambda: date(2026, 12, 17))
    monkeypatch.setattr(itf, "utc_now", lambda: datetime(2026, 12, 17, 12, tzinfo=UTC))
    monkeypatch.setattr(itf, "_itf_calendar_raw", None)
    monkeypatch.setenv("WTARG_SHARED_CALENDARS_ONLY", "1")
    monkeypatch.setattr(itf, "_fetch_itf_calendar_range", lambda *args, **kwargs: pytest.fail("ITF was fetched again"))
    event = {"key": "itf:w-itf-arg-2027-001", "name": "W35 Buenos Aires", "level": "W35", "country": "ARG",
             "startDate": "2027-04-05", "endDate": "2027-04-11", "surface": "Clay", "multiweek": True}
    snapshot = {"schema_version": 1, "from": "2026-01-01", "to": "2027-12-31",
                "fetched_at": "2026-12-17T10:00:00Z", "items": [event]}

    def worker_get(method, path, *, public):
        assert (method, path, public) == ("GET", "/wtarg/v1/itf-calendar", True)
        return {"snapshot": snapshot}

    meta = {}
    monkeypatch.setattr(itf, "get_cache_file_meta", lambda path: meta)
    monkeypatch.setattr(itf, "set_cache_file_meta", lambda path, **fields: meta.update(fields))
    monkeypatch.setattr(itf, "collector_client", lambda: SimpleNamespace(call=worker_get))
    itf.refresh_cloudflare_itf_calendar()
    assert itf.get_full_itf_calendar(None)[0]["calendarKey"] == event["key"]
    assert meta["fetchedAt"] == snapshot["fetched_at"]
    saved = cache_path.read_bytes()
    assert itf._load_itf_calendar_disk_cache()[0]["category"] == "ITF Womens Multi-Week Circuit"

    snapshot["to"] = "2027-06-30"
    snapshot["items"] = [{**event, "cancelled": True}]
    itf.refresh_cloudflare_itf_calendar()
    assert itf.get_full_itf_calendar(None)
    assert cache_path.read_bytes() == saved

    snapshot.update(to="2027-12-31", fetched_at="2026-12-17T11:00:00Z")
    snapshot["items"] = [{**event, "name": "W35 Buenos Aires (Postponed)", "cancelled": True}]
    itf.refresh_cloudflare_itf_calendar()
    cancelled = itf._load_itf_calendar_disk_cache()[0]
    assert cancelled["tournamentKey"] == event["key"].removeprefix("itf:")
    assert cancelled["tournamentName"] == event["name"]
    assert itf._is_cancelled_itf_calendar_item(cancelled)
    assert itf.get_full_itf_calendar(None) == []


def test_itf_calendar_missing_total_requires_a_finished_page(monkeypatch):
    item = {"tournamentKey": "one"}
    responses = iter(({"items": [item]}, None))

    def fetch(_driver, url, **kwargs):
        assert url.startswith("https://www.world.tennis/tennis/api/TournamentApi/GetCalendar?")
        assert itf.ITF_CALENDAR_PAGE_URL.startswith("https://www.world.tennis/")
        return next(responses)

    monkeypatch.setattr(itf, "_fetch_itf_json", fetch)
    assert itf._fetch_itf_calendar_range(None, "2026-01-01", "2026-12-31", take=1) == ([item], 0, False)

    monkeypatch.setattr(itf, "_fetch_itf_json", lambda *args, **kwargs: {"items": [item]})
    assert itf._fetch_itf_calendar_range(None, "2026-01-01", "2026-12-31", take=2) == ([item], 0, True)


def test_postponed_calendar_event_stays_hidden_after_compaction():
    event = {"tournamentName": "W15 Oslo (Postponed)", "tourStatusCode": "CN", "tourStatusDesc": "CANCELLED"}
    cached = utils.compress_itf_calendar_cache({"items": [event]})["items"][0]
    assert itf._is_cancelled_itf_calendar_item(cached)


def test_itf_calendar_new_year_requires_complete_fetch(monkeypatch, tmp_path):
    cache_path = tmp_path / "itf_calendar_cache.json"
    monkeypatch.setattr(itf, "ITF_CALENDAR_CACHE_FILE", str(cache_path))
    monkeypatch.setattr(utils, "_CACHE_STATE_FILE", str(tmp_path / "cache_state.json"))
    monkeypatch.setattr(utils, "_CACHE_STATE_CACHE", None)
    clock = {"now": "2026-12-31T23:00:00Z"}
    monkeypatch.setattr(itf, "utc_now_iso", lambda: clock["now"])
    monkeypatch.setattr(itf, "utc_now", lambda: datetime.fromisoformat(clock["now"].replace("Z", "+00:00")))
    cached = {"tournamentKey": "old-year", "startDate": "2026-12-28"}
    current = {"tournamentKey": "new-year", "startDate": "2027-01-04"}
    itf._save_itf_calendar_disk_cache([cached], 2026, complete=True)

    clock["now"] = "2027-01-01T00:30:00Z"
    monkeypatch.setattr(itf, "madrid_today", lambda: date(2027, 1, 1))
    monkeypatch.setattr(itf, "_fetch_itf_calendar_range", lambda *args, **kwargs: ([current], 0, False))
    monkeypatch.setattr(itf, "_itf_calendar_raw", None)
    assert itf._fetch_itf_calendar_raw(None) == [current]
    assert utils.get_cache_file_meta(cache_path)["year"] == 2026
    assert itf._load_itf_calendar_disk_cache(target_year=2027, max_age_seconds=itf._ITF_CALENDAR_CACHE_TTL) == []

    policy = QualityPolicyModel(schema_version=1, tables={}, cache_freshness={"itf_calendar_cache.json": 7})
    with pytest.raises(DataValidationError, match="no complete fetch for 2027"):
        _validate_freshness(tmp_path, policy, date(2027, 1, 1))
    assert _validate_freshness(tmp_path, policy, date(2027, 1, 1), allow_stale=True)

    clock["now"] = "2027-01-01T01:00:00Z"
    monkeypatch.setattr(itf, "_fetch_itf_calendar_range", lambda *args, **kwargs: ([current], 1, True))
    monkeypatch.setattr(itf, "_itf_calendar_raw", None)
    assert itf._fetch_itf_calendar_raw(None) == [current]
    assert utils.get_cache_file_meta(cache_path)["year"] == 2027
    assert _validate_freshness(tmp_path, policy, date(2027, 1, 1))


def test_uncached_blocked_draw_retries_without_poisoning_browser_session(monkeypatch):
    navigations = []
    recorded_issues = []
    request_count = 0

    class FakeDriver:
        def get_cookies(self):
            return []

        def get(self, url):
            navigations.append(url)

    monkeypatch.setattr(itf_load_new, "get_cached_drawsheet", lambda *args, **kwargs: None)
    def blocked_request(*args, **kwargs):
        nonlocal request_count
        request_count += 1
        return SimpleNamespace(
            status_code=403,
            text="<meta name='robots' content='noindex,nofollow'>",
        )

    monkeypatch.setattr(itf_load_new.requests, "get", blocked_request)
    monkeypatch.setattr(itf_load_new.time, "sleep", lambda seconds: None)
    monkeypatch.setattr(
        itf_load_new,
        "record_run_issue",
        lambda *args, **kwargs: recorded_issues.append((args, kwargs)),
    )

    result = itf_load_new.fetch_tournament_draw_data(
        456,
        "Uncached Event",
        ["Q", "M"],
        max_attempts=1,
        external_driver=FakeDriver(),
    )

    assert result == {}
    assert navigations == []
    assert request_count == 4
    assert recorded_issues
    assert {kwargs.get("severity") for _, kwargs in recorded_issues} == {"degraded"}


def test_completed_itf_draw_type_uses_stale_cache_without_live_poll(monkeypatch):
    qualifying = {"koGroups": [{"rounds": []}], "draw": "qualifying"}
    main_draw = {"koGroups": [{"rounds": []}], "draw": "main"}
    live_codes = []

    def cached_drawsheet(tournament_id, code, week_number, allow_stale=False):
        if code == "Q" and allow_stale:
            return qualifying
        return None

    def fetch_api_data(tournament_id, code, **kwargs):
        live_codes.append(code)
        return main_draw

    monkeypatch.setattr(itf_load_new, "get_cached_drawsheet", cached_drawsheet)
    monkeypatch.setattr(itf_load_new, "fetch_api_data", fetch_api_data)
    monkeypatch.setattr(itf_load_new.time, "sleep", lambda seconds: None)

    result = itf_load_new.fetch_tournament_draw_data(
        456,
        "Partly Complete Event",
        ["Q", "M"],
        max_attempts=1,
        external_driver=object(),
        skip_live_codes={"Q"},
    )

    assert result == {"Q": qualifying, "M": main_draw}
    assert live_codes == ["M"]


def test_drawsheet_block_recovers_after_quiet_period_without_browser_cookies(monkeypatch):
    payload = {"koGroups": [{"rounds": []}]}
    responses = iter([
        SimpleNamespace(
            status_code=403,
            text="<meta name='robots' content='noindex,nofollow'>",
        ),
        SimpleNamespace(
            status_code=200,
            text='{"koGroups":[{"rounds":[]}]}',
            json=lambda: payload,
        ),
    ])
    request_kwargs = []
    sleeps = []
    saved = []
    recorded_issues = []

    monkeypatch.setattr(itf_load_new, "get_cached_drawsheet", lambda *args, **kwargs: None)
    monkeypatch.setattr(itf_load_new, "_wait_for_itf_drawsheet_request_slot", lambda: None)
    monkeypatch.setattr(
        itf_load_new.requests,
        "get",
        lambda *args, **kwargs: (
            request_kwargs.append(kwargs), next(responses)
        )[1],
    )
    monkeypatch.setattr(itf_load_new.time, "sleep", sleeps.append)
    monkeypatch.setattr(
        itf_load_new,
        "save_drawsheet",
        lambda *args: saved.append(args),
    )
    monkeypatch.setattr(
        itf_load_new,
        "record_run_issue",
        lambda *args, **kwargs: recorded_issues.append((args, kwargs)),
    )

    result = itf_load_new.fetch_api_data(
        1100203744,
        "M",
        tournament_name="W35 Roehampton",
    )

    assert result == payload
    assert len(request_kwargs) == 2
    assert all("cookies" not in kwargs for kwargs in request_kwargs)
    assert sleeps == [itf_load_new.ITF_DRAWSHEET_BLOCK_COOLDOWN_SECONDS]
    assert saved == [(1100203744, "M", 0, payload)]
    assert recorded_issues == []


def test_website_draw_fetch_uses_direct_get_without_touching_browser(monkeypatch):
    payloads = {
        "M": {"koGroups": [{"rounds": []}], "draw": "main"},
        "Q": {"koGroups": [{"rounds": []}], "draw": "qualifying"},
    }
    direct_calls = []

    class BlockedBrowser:
        def get(self, url):
            raise AssertionError(f"Drawsheet must not prime the protected print page: {url}")

        def execute_async_script(self, *args):
            raise AssertionError("Drawsheet must not use the browser's blocked session")

    def direct_fetch(tournament_id, classification, week_number=0):
        direct_calls.append((tournament_id, classification, week_number))
        return payloads[classification]

    monkeypatch.setattr(draws, "get_cached_drawsheet", lambda *args, **kwargs: None)
    monkeypatch.setattr(draws, "_fetch_itf_drawsheet", direct_fetch)
    monkeypatch.setattr(draws, "save_drawsheet", lambda *args: None)
    monkeypatch.setattr(
        draws,
        "_parse_itf_draw",
        lambda data: {"players": [data["draw"]], "matches": []},
    )

    result, meta = draws.fetch_itf_tournament_draws(
        1100204032,
        driver=BlockedBrowser(),
        tournament_name="W100 Landisville, PA",
        return_meta=True,
    )

    assert result == {
        "MDS": {"players": ["main"], "matches": []},
        "QS": {"players": ["qualifying"], "matches": []},
    }
    assert direct_calls == [
        (1100204032, "M", 0),
        (1100204032, "Q", 0),
    ]
    assert meta == {"blocked_responses": []}


def test_website_draw_alert_only_reports_blocks_that_survive_the_retry(monkeypatch):
    payload = {"koGroups": [{"rounds": []}]}
    responses = iter([draws._ITF_DRAW_BLOCKED, payload, draws._ITF_DRAW_BLOCKED, draws._ITF_DRAW_BLOCKED])
    monkeypatch.setattr(draws, "cloudflare_drawsheet", lambda *args: (None, True))
    monkeypatch.setattr(draws, "get_cached_drawsheet", lambda *args, **kwargs: None)
    monkeypatch.setattr(draws, "_fetch_itf_drawsheet", lambda *args: next(responses))
    monkeypatch.setattr(draws, "save_drawsheet", lambda *args: None)
    monkeypatch.setattr(draws, "_parse_itf_draw", lambda data: {"players": ["Player"]})
    monkeypatch.setattr(draws.time, "sleep", lambda seconds: None)

    result, meta = draws.fetch_itf_tournament_draws(100, tournament_name="W15 Example", return_meta=True)
    assert list(result) == ["MDS"]
    assert [row["code"] for row in meta["blocked_responses"]] == ["QS"]


def test_website_drawsheet_direct_get_uses_query_parameters(monkeypatch):
    payload = {"koGroups": [{"rounds": []}]}
    captured = {}

    def direct_get(url, **kwargs):
        captured.update(url=url, kwargs=kwargs)
        return SimpleNamespace(
            status_code=200,
            text='{"koGroups":[{"rounds":[]}]}',
            json=lambda: payload,
        )

    monkeypatch.setattr(draws, "_wait_for_itf_drawsheet_request_slot", lambda: None)
    monkeypatch.setattr(draws.requests, "get", direct_get)

    result = draws._fetch_itf_drawsheet(1100204032, "M", 0)

    assert result == payload
    assert captured["url"] == "https://www.world.tennis/tennis/api/TournamentApi/GetDrawsheet"
    headers = captured["kwargs"]["headers"]
    assert headers["Origin"] == "https://www.world.tennis"
    assert headers["Referer"].startswith("https://www.world.tennis/en/tournament/")
    assert captured["kwargs"]["params"] == {
        "eventClassificationCode": "M",
        "matchTypeCode": "S",
        "tourType": "N",
        "tournamentId": "1100204032",
        "weekNumber": 0,
    }
    assert "json" not in captured["kwargs"]


def test_driver_uses_bounded_eager_page_loading(monkeypatch):
    configured = {}

    class FakeOptions:
        page_load_strategy = None

        def add_argument(self, argument):
            pass

    class FakeDriver:
        def set_page_load_timeout(self, seconds):
            configured["page_load_timeout"] = seconds

        def set_script_timeout(self, seconds):
            configured["script_timeout"] = seconds

    options = FakeOptions()
    monkeypatch.setattr(itf_load_new.uc, "ChromeOptions", lambda: options)
    monkeypatch.setattr(itf_load_new.uc, "Chrome", lambda **kwargs: FakeDriver())
    monkeypatch.setattr(itf_load_new, "_get_chrome_major_version", lambda: None)
    monkeypatch.setattr(itf_load_new, "_get_chrome_executable_path", lambda: None)

    itf_load_new.create_driver()

    assert options.page_load_strategy == "eager"
    assert configured == {
        "page_load_timeout": itf_load_new.ITF_PAGE_LOAD_TIMEOUT_SECONDS,
        "script_timeout": itf_load_new.ITF_SCRIPT_TIMEOUT_SECONDS,
    }


def test_chrome_version_probe_is_bounded(monkeypatch):
    captured = {}

    def version_output(command, *, stderr, timeout):
        captured.update(command=command, stderr=stderr, timeout=timeout)
        return b"Google Chrome 140.0.0.0"

    monkeypatch.setattr(
        itf_load_new,
        "_get_chrome_executable_path",
        lambda: "C:\\Program Files\\Google\\Chrome\\Application\\chrome.exe",
    )
    monkeypatch.setattr(subprocess, "check_output", version_output)

    assert itf_load_new._get_chrome_major_version() == 140
    assert captured["command"][-1] == "--version"
    assert captured["timeout"] == 5
