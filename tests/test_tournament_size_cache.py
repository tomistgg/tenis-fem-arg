import json
import signal
import time
from datetime import date, datetime, timedelta
from types import SimpleNamespace

import pytest
from requests import Response
from selenium.common.exceptions import TimeoutException

from cloudflare.collector_runner import next_match_history_since
from populate_data import tournament_sizes_update
from run_state import initialize_run_state, load_run_state
from time_utils import utc_now


def test_draw_lookup_range_is_last_and_current_week_on_monday():
    assert tournament_sizes_update.get_draw_lookup_range(date(2026, 8, 17)) == (
        "2026-08-10",
        "2026-08-23",
    )


def test_draw_lookup_range_is_current_week_tuesday_through_saturday():
    for day in (18, 19, 20, 21, 22):
        assert tournament_sizes_update.get_draw_lookup_range(date(2026, 8, day)) == (
            "2026-08-17",
            "2026-08-23",
        )


def test_draw_lookup_range_is_current_and_next_week_on_sunday():
    assert tournament_sizes_update.get_draw_lookup_range(date(2026, 8, 23)) == (
        "2026-08-17",
        "2026-08-30",
    )


def _wta_tournament(tournament_id, title):
    return {
        "tournamentGroup": {"id": tournament_id},
        "title": title,
        "country": "United States",
        "level": "WTA 125",
        "startDate": "2026-08-17",
        "singlesDrawSize": 32,
    }


def _itf_calendar_item(name, key):
    return {
        "startDate": "2026-08-17T00:00:00",
        "tournamentName": name,
        "tournamentLink": f"/en/tournament/{key}/",
        "category": "W35",
    }


def _published_draw(player_id, *, complete=True):
    return {
        "koGroups": [
            {
                "rounds": [
                    {
                        "matches": [
                            {"teams": [
                                {"players": [{"playerId": player_id}]},
                                {"players": [{"playerId": "800000002"}]} if complete else {"players": []},
                            ]},
                        ]
                    }
                ]
            }
        ]
    }


def _qualifying_bracket(size=8):
    return {
        "draw_type": "SINGLES QUALIFYING DRAW",
        "draw_size": size,
        "players": [{"pos": i} for i in range(1, size + 1)],
        "byes": [],
        "qualifiers": [],
    }


def test_saved_wta_size_skips_qualifying_matches_endpoint(monkeypatch):
    saved = {
        "source": "WTA",
        "date": "2026-08-17",
        "tournamentName": "Philadelphia",
        "tournamentId": "1166",
        "mainDrawSize": 32,
        "qualifyingSize": 8,
    }
    monkeypatch.setattr(
        tournament_sizes_update,
        "_load_wta_calendar_cache",
        lambda *_args: [_wta_tournament(1166, "Philadelphia")],
    )
    monkeypatch.setattr(
        tournament_sizes_update,
        "wta_qualifying_draw_size",
        lambda *_args: (_ for _ in ()).throw(AssertionError("saved WTA size was refetched")),
    )

    result = list(tournament_sizes_update.fetch_wta_updates(
        "2026-08-10",
        "2026-08-30",
        set(),
        tournament_sizes_update._valid_draw_size_aliases([saved]),
    ))

    assert result == []


@pytest.mark.parametrize("failed_response", [None, b"partial"], ids=["unavailable", "incomplete-bracket"])
def test_wta_qualifying_size_failure_keeps_other_updates_and_retries(monkeypatch, tmp_path, failed_response):
    status_path = tmp_path / "status.json"
    monkeypatch.setenv("WTARG_RUN_STATUS_PATH", str(status_path))
    initialize_run_state(status_path, "first", tmp_path)
    monkeypatch.setattr(
        tournament_sizes_update,
        "_load_wta_calendar_cache",
        lambda *_args: [_wta_tournament(1166, "First Event"), _wta_tournament(1167, "Second Event")],
    )
    monkeypatch.setattr(tournament_sizes_update, "madrid_today", lambda: date(2026, 8, 19))
    monkeypatch.setattr(tournament_sizes_update, "fetch_cloudflare_wta_draw", lambda *args: None)
    monkeypatch.setattr(tournament_sizes_update, "wta_draw_polling_open", lambda _: True)
    available = False
    requested = []

    def fetch_pdf(tournament_id, year, draw):
        requested.append((tournament_id, year, draw))
        return failed_response if tournament_id == 1166 and not available else b"verified"

    def parse_pdf(pdf):
        bracket = _qualifying_bracket(16)
        if pdf == b"partial":
            bracket["players"] = bracket["players"][:8]
        return bracket

    monkeypatch.setattr(tournament_sizes_update, "fetch_draw_pdf_bytes", fetch_pdf)
    monkeypatch.setattr(tournament_sizes_update, "parse_draw_pdf", parse_pdf)
    first = list(tournament_sizes_update.fetch_wta_updates("2026-08-17", "2026-08-23", set()))
    assert [(row["tournamentId"], row["qualifyingSize"]) for row in first] == [("1167", 16)]
    state = load_run_state(status_path)
    assert state["status"] == "running"
    assert state["issues"] == []
    assert [(note["context"]["tournamentId"], note["context"]["draw"]) for note in state["notices"]] == [
        ("1166", "qualifying"),
    ]
    previous = datetime.fromisoformat(state["started_at"]) - timedelta(hours=1)
    assert next_match_history_since({"matchHistorySince": previous.isoformat()}, {**state, "status": "success"}) == (
        state["started_at"]
    )

    available = True
    initialize_run_state(status_path, "retry", tmp_path)
    retried = list(tournament_sizes_update.fetch_wta_updates(
        "2026-08-17", "2026-08-23", set(), tournament_sizes_update._valid_draw_size_aliases(first),
    ))
    assert [(row["tournamentId"], row["qualifyingSize"]) for row in retried] == [("1166", 16)]
    assert requested == [(1166, 2026, "QS"), (1167, 2026, "QS"), (1166, 2026, "QS")]
    assert load_run_state(status_path).get("notices", []) == []


@pytest.mark.parametrize("variant", ["complete", "wrong-edition", "bye", "missing-slot"])
def test_wta_size_prefers_the_saved_qualifying_draw_when_it_covers_all_players(monkeypatch, variant):
    monkeypatch.setenv("WTARG_WTA_DRAW_SOURCE_ENABLED", "1")
    monkeypatch.setenv("WTARG_SHARED_WTA_ORIGIN", "https://worker.example")
    monkeypatch.setattr(tournament_sizes_update, "_load_wta_calendar_cache", lambda *_: [_wta_tournament(1072, "Open")])
    monkeypatch.setattr(tournament_sizes_update, "wta_draw_polling_open", lambda _: True)
    draw = _qualifying_bracket()
    if variant == "bye":
        draw["players"].pop()
        draw["byes"].append(8)
    if variant == "missing-slot":
        draw["players"].pop()
    snapshot = {"start_date": "2026-08-24" if variant == "wrong-edition" else "2026-08-17", "draw": draw}

    def saved_draw(url, **_kwargs):
        assert url == "https://worker.example/wtarg/v1/draw-results/wta/1072/2026/QS"
        response = Response()
        response.status_code = 200
        response._content = json.dumps({"snapshot": snapshot}).encode()
        return response

    fetched = []

    def official_pdf(tournament_id, year, draw):
        fetched.append((tournament_id, year, draw))
        return b"verified"

    monkeypatch.setattr("draws.requests.get", saved_draw)
    monkeypatch.setattr(tournament_sizes_update, "fetch_draw_pdf_bytes", official_pdf)
    monkeypatch.setattr(tournament_sizes_update, "parse_draw_pdf", lambda _: _qualifying_bracket(16))
    sources = []

    def record_source(tournament_id, year, start_date, draw_type, source, *, purpose):
        sources.append((tournament_id, year, start_date, draw_type, source, purpose))

    monkeypatch.setattr(tournament_sizes_update, "record_wta_draw_source", record_source)
    result = list(tournament_sizes_update.fetch_wta_updates("2026-08-17", "2026-08-23", set()))
    worker_size = variant in {"complete", "bye"}
    assert result[0]["qualifyingSize"] == (8 if worker_size else 16)
    assert fetched == ([] if worker_size else [(1072, 2026, "QS")])
    assert sources == [(1072, 2026, "2026-08-17", "QS", "cloudflare" if worker_size else "pdf", "draw-size")]


def test_cloudflare_sizes_pair_verified_counts_for_the_same_edition_and_week(monkeypatch):
    fallback = []

    def saved_draw(event_id, classification, week, *, accepted_only):
        fallback.append((event_id, classification, week, accepted_only))
        return "saved-bracket", False

    monkeypatch.setattr(tournament_sizes_update, "cloudflare_drawsheet", saved_draw)
    monkeypatch.setattr(tournament_sizes_update, "itf_count_draw_size", lambda sheet: 31 if sheet == "saved-bracket"
                        else None)
    edition = {"key": "w-itf-arg-2026-008", "event_id": "1100000000", "name": "W35 Example",
               "start_date": "2026-08-17", "week_number": 2, "draw_size": 64}
    rows = [
        {**edition, "type": "MDS"},
        {**edition, "type": "QS", "entrant_count": 40},
        {**edition, "type": "QS", "entrant_count": 50, "week_number": 1},
        {**edition, "type": "QS", "entrant_count": 51, "event_id": "1100000001"},
    ]
    sizes = list(tournament_sizes_update.cloudflare_itf_sizes(rows, {}))

    assert fallback == [("1100000000", "M", 2, True)]
    assert len(sizes) == 1
    assert sizes[0]["date"] == "2026-08-24"
    assert sizes[0]["mainDrawSize"] == 31
    assert sizes[0]["qualifyingSize"] == 40


def test_shared_wta_qualifying_size_never_downloads_a_provider_pdf(monkeypatch):
    monkeypatch.setattr(tournament_sizes_update, "fetch_cloudflare_wta_draw", lambda *args: None)
    monkeypatch.setattr(tournament_sizes_update, "fetch_draw_pdf_bytes",
                        lambda *args: pytest.fail("Cloudflare-only import requested a PDF"))
    assert tournament_sizes_update.wta_qualifying_draw_size(1072, 2026, "2026-08-17", shared_only=True) is None


def test_saved_legacy_itf_size_skips_id_and_drawsheet_endpoints(monkeypatch):
    saved = {
        "source": "ITF",
        "date": "2026-08-17",
        "tournamentName": "W35 Sao Paulo",
        "mainDrawSize": 32,
        "qualifyingSize": 32,
    }
    monkeypatch.setattr(
        tournament_sizes_update,
        "_load_itf_calendar_cache",
        lambda *_args: [_itf_calendar_item("W35 São Paulo", "w-itf-bra-2026-001")],
    )
    monkeypatch.setattr(tournament_sizes_update, "_load_itf_id_cache", lambda: {})
    monkeypatch.setattr(
        tournament_sizes_update,
        "_fill_ids_via_selenium",
        lambda *_args: (_ for _ in ()).throw(AssertionError("saved ITF ID was looked up")),
    )
    monkeypatch.setattr(
        tournament_sizes_update,
        "itf_fetch_drawsheet",
        lambda *_args, **_kwargs: (_ for _ in ()).throw(AssertionError("saved ITF draw was refetched")),
    )

    result = list(tournament_sizes_update.fetch_itf_updates(
        "2026-08-10",
        "2026-08-30",
        [],
        tournament_sizes_update._valid_draw_size_aliases([saved]),
    ))

    assert result == []


def test_itf_id_cache_drops_legacy_none_and_non_positive_values(monkeypatch, tmp_path):
    cache_path = tmp_path / "event-filters.json"
    cache_path.write_text(
        json.dumps(
            {
                "W-VALID": "123",
                "w-none-string": "None",
                "w-null": None,
                "w-zero": 0,
                "w-negative": -1,
            }
        ),
        encoding="utf-8",
    )
    monkeypatch.setattr(
        tournament_sizes_update,
        "ITF_EVENT_FILTERS_CACHE_FILE",
        str(cache_path),
    )

    assert tournament_sizes_update._load_itf_id_cache() == {"w-valid": "123"}


def test_itf_drawsheet_skips_request_for_legacy_none_id(monkeypatch):
    monkeypatch.setattr(
        tournament_sizes_update,
        "get_with_retry",
        lambda *_args, **_kwargs: (_ for _ in ()).throw(
            AssertionError("invalid tournament ID reached the ITF endpoint")
        ),
    )

    assert tournament_sizes_update.itf_fetch_drawsheet("None", "M") is None


def test_draw_size_refresh_requests_the_current_itf_host_directly(monkeypatch):
    payload = {"koGroups": []}

    def fetch(url, *, headers, **kwargs):
        assert url == "https://www.world.tennis/tennis/api/TournamentApi/GetDrawsheet"
        assert headers["Origin"] == "https://www.world.tennis"
        assert headers["Referer"].startswith("https://www.world.tennis/en/tournament/")
        return SimpleNamespace(json=lambda: payload)

    monkeypatch.setattr(tournament_sizes_update, "get_cached_drawsheet", lambda *args, **kwargs: None)
    monkeypatch.setattr(tournament_sizes_update, "get_with_retry", fetch)
    monkeypatch.setattr(tournament_sizes_update, "save_drawsheet", lambda *args: None)

    assert tournament_sizes_update.itf_fetch_drawsheet("123", "M") == payload


@pytest.mark.parametrize("variant", ["complete", "incomplete", "retry"])
def test_draw_size_refresh_reuses_an_accepted_filled_worker_drawsheet(monkeypatch, variant):
    use_worker = variant == "complete"
    payload = _published_draw("800000001", complete=variant != "incomplete")
    monkeypatch.setattr(tournament_sizes_update, "get_cached_drawsheet", lambda *args, **kwargs: None)
    worker_lookup = tournament_sizes_update.cloudflare_drawsheet.__wrapped__
    monkeypatch.setattr(tournament_sizes_update, "cloudflare_drawsheet", worker_lookup)
    monkeypatch.setenv("WTARG_ITF_DRAW_SOURCE_ENABLED", "1")
    monkeypatch.setattr(
        "itf_drawsheet_cache.save_drawsheet", lambda *a, **k: pytest.fail("Worker size lookup cached data"),
    )
    stamp = (utc_now() - timedelta(hours=2)).isoformat()

    def saved_draw(method, path):
        assert (method, path) == ("GET", "/itf-drawsheet/123_Q_2")
        return {"enabled": True, "retry": variant == "retry", "data": payload, "fetched_at": stamp}

    monkeypatch.setattr("cloudflare.provider_pacing.collector_client", lambda: SimpleNamespace(call=saved_draw))
    official = {"koGroups": []}
    calls = []

    def direct_draw(url, **kwargs):
        calls.append(kwargs["params"]["weekNumber"])
        return SimpleNamespace(json=lambda: official)

    monkeypatch.setattr(tournament_sizes_update, "get_with_retry", direct_draw)
    monkeypatch.setattr(tournament_sizes_update, "save_drawsheet", lambda *_: None)
    assert tournament_sizes_update.itf_fetch_drawsheet("123", "Q", 2) == (payload if use_worker else official)
    assert calls == ([] if use_worker else [2])


def test_new_itf_tournament_is_fetched_while_saved_neighbor_is_skipped(monkeypatch):
    known_key = "w-itf-bra-2026-001"
    new_key = "w-itf-arg-2026-002"
    saved = {
        "source": "ITF",
        "date": "2026-08-17",
        "tournamentName": "W35 Sao Paulo",
        "mainDrawSize": 32,
    }
    monkeypatch.setattr(
        tournament_sizes_update,
        "_load_itf_calendar_cache",
        lambda *_args: [
            _itf_calendar_item("W35 Sao Paulo", known_key),
            _itf_calendar_item("W35 Buenos Aires", new_key),
        ],
    )
    monkeypatch.setattr(
        tournament_sizes_update,
        "_load_itf_id_cache",
        lambda: {new_key: "1100209999"},
    )
    monkeypatch.setattr(tournament_sizes_update.time, "sleep", lambda *_args: None)
    draw_calls = []

    def fetch_draw(tournament_id, classification, week_number=0):
        draw_calls.append((tournament_id, classification, week_number))
        return _published_draw("800000001")

    monkeypatch.setattr(tournament_sizes_update, "itf_fetch_drawsheet", fetch_draw)

    result = list(tournament_sizes_update.fetch_itf_updates(
        "2026-08-10",
        "2026-08-30",
        [],
        tournament_sizes_update._valid_draw_size_aliases([saved]),
    ))

    assert draw_calls == [
        ("1100209999", "M", 0),
        ("1100209999", "Q", 0),
    ]
    assert [entry["tournamentName"] for entry in result] == ["W35 Buenos Aires"]
    assert result[0]["tournamentId"] == new_key


def test_itf_id_timeout_skips_one_tournament_and_keeps_collecting(monkeypatch):
    slow_key = "w-itf-bra-2026-001"
    ready_key = "w-itf-arg-2026-002"
    monkeypatch.setattr(tournament_sizes_update, "_load_itf_calendar_cache", lambda *_args: [
        _itf_calendar_item("W35 Sao Paulo", slow_key),
        _itf_calendar_item("W35 Buenos Aires", ready_key),
    ])
    monkeypatch.setattr(tournament_sizes_update, "_load_itf_id_cache", dict)
    monkeypatch.setattr(tournament_sizes_update.time, "sleep", lambda *_args: None)
    closed = []
    issues = []
    draw_calls = []

    def navigate(url):
        if url.endswith(slow_key):
            raise TimeoutException("page timed out")

    driver = SimpleNamespace(
        get=navigate,
        find_element=lambda *_args: SimpleNamespace(text='{"tournamentId": 1100209999}'),
        quit=lambda: closed.append(True),
    )
    monkeypatch.setattr(tournament_sizes_update, "_make_itf_driver", lambda: driver)
    monkeypatch.setattr(
        tournament_sizes_update, "report_run_issue", lambda *_args, **kwargs: issues.append(kwargs["context"]),
    )

    def fetch_drawsheet(number, code, week_number=0):
        draw_calls.append((number, code))
        return _published_draw("800000001")

    monkeypatch.setattr(tournament_sizes_update, "itf_fetch_drawsheet", fetch_drawsheet)

    result = list(tournament_sizes_update.fetch_itf_updates("2026-08-10", "2026-08-30", []))

    assert draw_calls == [("1100209999", "M"), ("1100209999", "Q")]
    assert [entry["tournamentId"] for entry in result] == [ready_key]
    assert [(issue["tournamentKey"], issue["draw"]) for issue in issues] == [(slow_key, "tournament ID")]
    assert closed == [True]


def test_valid_size_replaces_unresolved_row_and_zero_size_is_not_added():
    existing = [
        {
            "source": "ITF",
            "date": "2026-08-17",
            "tournamentName": "W35 Buenos Aires",
            "mainDrawSize": 0,
            "qualifyingSize": 32,
        }
    ]
    published = {
        "source": "ITF",
        "date": "2026-08-17",
        "tournamentName": "W35 Buenos Aires",
        "tournamentId": "w-itf-arg-2026-002",
        "mainDrawSize": 32,
        "qualifyingSize": 32,
    }
    unresolved = {
        "source": "ITF",
        "date": "2026-08-24",
        "tournamentName": "W35 Cordoba",
        "mainDrawSize": 0,
        "qualifyingSize": 0,
    }

    added, updated = tournament_sizes_update._merge_draw_size_updates(
        existing,
        [published, unresolved],
    )

    assert (added, updated) == (0, 1)
    assert existing == [published]


def test_main_still_scans_calendar_when_next_week_has_a_saved_tournament(monkeypatch, tmp_path):
    points_path = tmp_path / "points_distribution.json"
    points_path.write_text(json.dumps([]), encoding="utf-8")
    existing = [
        {
            "source": "WTA",
            "date": "2026-08-24",
            "tournamentName": "Known Event",
            "tournamentId": "100",
            "mainDrawSize": 32,
        }
    ]
    late_event = {
        "source": "WTA",
        "date": "2026-08-24",
        "tournamentName": "Late Event",
        "tournamentId": "101",
        "mainDrawSize": 32,
        "qualifyingSize": 0,
    }
    calls = []
    saved_rows = []

    monkeypatch.setattr(tournament_sizes_update, "POINTS_DIST_PATH", str(points_path))
    monkeypatch.setattr(tournament_sizes_update, "madrid_today", lambda: date(2026, 8, 19))
    monkeypatch.setattr(tournament_sizes_update, "load_existing", lambda: list(existing))
    monkeypatch.setattr(
        tournament_sizes_update,
        "fetch_wta_updates",
        lambda *args, **kwargs: calls.append(("WTA", args)) or [late_event],
    )
    monkeypatch.setattr(
        tournament_sizes_update,
        "fetch_itf_updates",
        lambda *args, **kwargs: calls.append(("ITF", args)) or [],
    )
    monkeypatch.setattr(
        tournament_sizes_update,
        "save_results",
        lambda rows: saved_rows.extend(rows),
    )

    tournament_sizes_update.main()

    assert [source for source, _args in calls] == ["WTA", "ITF"]
    assert [row["tournamentId"] for row in saved_rows] == ["100", "101"]


def test_itf_keeps_unavailable_draws_out_of_the_permanent_archive(monkeypatch):
    keys = [f"w-itf-arg-2026-00{index}" for index in range(1, 5)]
    monkeypatch.setattr(tournament_sizes_update, "_load_itf_calendar_cache", lambda *_: [
        _itf_calendar_item("W35 Buenos Aires", key) for key in keys
    ])
    monkeypatch.setattr(tournament_sizes_update, "_load_itf_id_cache", lambda: dict(zip(keys, "1234", strict=True)))
    monkeypatch.setattr(tournament_sizes_update.time, "sleep", lambda _: None)
    calls = []

    def fetch(tournament_id, classification, week_number=0):
        calls.append((tournament_id, classification))
        if tournament_id == "1" or (tournament_id, classification) == ("2", "Q"):
            return None
        if classification == "Q":
            return {"koGroups": []}
        main = _published_draw("800000001")
        if tournament_id == "4":
            match = main["koGroups"][0]["rounds"][0]["matches"][0]
            match["playStatusCode"] = "PC"
            match["teams"][0]["isWinner"] = True
        return main

    monkeypatch.setattr(tournament_sizes_update, "itf_fetch_drawsheet", fetch)
    updates = list(tournament_sizes_update.fetch_itf_updates("2026-08-17", "2026-08-23", []))

    assert calls == [("1", "M"), ("2", "M"), ("2", "Q"), ("3", "M"), ("3", "Q"), ("4", "M"), ("4", "Q")]
    assert [(row["tournamentKey"], row["qualifyingSize"]) for row in updates] == [(keys[3], 0)]


@pytest.mark.skipif(not hasattr(signal, "setitimer"), reason="The GitHub runner uses a POSIX interval timer")
def test_pacing_deadline_saves_the_completed_sizes_and_retries_the_rest(monkeypatch, tmp_path):
    points = tmp_path / "points_distribution.json"
    points.write_text("[]", encoding="utf-8")
    archive = tmp_path / "tournament_draw_sizes.json"
    status = tmp_path / "run-status.json"
    initialize_run_state(status, "draw-size-budget", tmp_path)
    monkeypatch.setenv("WTARG_RUN_STATUS_PATH", str(status))
    monkeypatch.setenv("WTARG_DRAW_SIZE_LOOKUP_SECONDS", "1")
    monkeypatch.setattr(tournament_sizes_update, "POINTS_DIST_PATH", str(points))
    monkeypatch.setattr(tournament_sizes_update, "OUTPUT_PATH", str(archive))
    monkeypatch.setattr(tournament_sizes_update, "madrid_today", lambda: date(2026, 8, 19))
    monkeypatch.setattr(tournament_sizes_update, "_load_wta_calendar_cache", lambda *_: [])
    done_key = "w-itf-arg-2026-001"
    slow_key = "w-itf-arg-2026-002"
    monkeypatch.setattr(tournament_sizes_update, "_load_itf_calendar_cache", lambda *_: [
        _itf_calendar_item("W35 Buenos Aires", done_key), _itf_calendar_item("W35 Cordoba", slow_key),
    ])
    monkeypatch.setattr(tournament_sizes_update, "_load_itf_id_cache", lambda: {done_key: "101", slow_key: "102"})
    calls = []
    paced = True

    def fetch(tournament_id, classification, week_number=0):
        calls.append((tournament_id, classification))
        if paced and tournament_id == "102":
            time.sleep(8)
            pytest.fail("The collector waited past its lookup budget")
        return _published_draw("800000001")

    monkeypatch.setattr(tournament_sizes_update, "itf_fetch_drawsheet", fetch)
    tournament_sizes_update.main()
    assert [row["tournamentId"] for row in tournament_sizes_update.load_existing()] == [done_key]
    state = load_run_state(status)
    assert state["issues"] == []
    assert [(note["component"], note["operation"]) for note in state["notices"]] == [
        ("draw-sizes", "refresh draw sizes"),
    ]

    paced = False
    calls.clear()
    tournament_sizes_update.main()
    assert calls == [("102", "M"), ("102", "Q")]
    assert [row["tournamentId"] for row in tournament_sizes_update.load_existing()] == [done_key, slow_key]
