import runpy
from datetime import date
from functools import partial

from requests import Response

import draws
import main
import runtime_paths
import tstrength
import wta
import wta_calendar_cache
from cloudflare.tournament_result_retries import RETRIES_ENV, load_result_retries
from http_client import request_with_retry
from populate_data import tournament_sizes_update, wta_load_new
from run_state import initialize_run_state, load_run_state


class _MatchesResponse:
    def json(self):
        return {"matches": []}


def test_wta_loader_accepts_empty_tournament_window(monkeypatch, tmp_path):
    calendar_requests = []
    monkeypatch.setattr(runtime_paths, "DATA_DIR", tmp_path)
    monkeypatch.setattr(
        wta_calendar_cache,
        "get_shared_wta_calendar",
        lambda *args, **kwargs: calendar_requests.append((args, kwargs)) or [],
    )
    monkeypatch.setenv("WTARG_TRANSACTION_ACTIVE", "1")

    runpy.run_path(wta_load_new.__file__, run_name="__main__")

    assert len(calendar_requests) == 1
    assert not (tmp_path / "wta_matches_arg.csv").exists()


def test_wta_results_loader_requests_completed_matches_only(monkeypatch):
    requested = []
    monkeypatch.setattr(wta_load_new, "fetch_json", lambda url: requested.append(url) or {"matches": []})

    wta_load_new.fetch_matches(1017, 2026)

    assert requested == ["https://api.wtatennis.com/tennis/tournaments/1017/2026/matches?states=C"]


def test_wta_results_retry_uses_the_saved_edition_after_it_leaves_the_calendar(monkeypatch, tmp_path):
    status_path = tmp_path / "status.json"
    retries = tmp_path / "retries.json"
    retries.write_text("{}", encoding="utf-8")
    monkeypatch.setenv(RETRIES_ENV, str(retries))
    monkeypatch.setenv("WTARG_RUN_STATUS_PATH", str(status_path))
    monkeypatch.setattr(wta_load_new.time, "sleep", lambda _delay: None)
    monkeypatch.setattr(wta_load_new, "madrid_today", lambda: date(2026, 8, 24))
    monkeypatch.setattr(wta_load_new, "DATA_DIR", str(tmp_path))
    monkeypatch.setattr(wta_load_new, "load_existing_match_ids", lambda _path: set())
    calendar = [
        {"tournamentGroup": {"id": 1166}, "title": "Retry Event", "startDate": "2026-08-17"},
        {"tournamentGroup": {"id": 1167}, "title": "Available Event", "startDate": "2026-08-17"},
    ]
    monkeypatch.setattr(wta_load_new, "get_shared_wta_calendar", lambda *_args, **_kwargs: calendar)
    saved = []
    monkeypatch.setattr(wta_load_new, "append_to_csv", lambda rows, _path: saved.extend(rows))
    monkeypatch.setattr(wta_load_new, "sync_itf_players", lambda *_args: 0)
    monkeypatch.setattr(wta_load_new, "sync_wta_match_players", lambda *_args: 0)
    monkeypatch.setattr(wta_load_new, "source_match_key", lambda row, _source: row["tournamentName"])
    monkeypatch.setattr(wta_load_new, "parse_match", lambda _match, meta, _rounds: meta)

    def request(_method, url, **_kwargs):
        response = Response()
        response.url = url
        response.status_code = 403 if calendar and "/1166/" in url else 200
        response._content = b'{"matches":[{"MatchState":"F","DrawMatchType":"S","PlayerCountryA":"ARG"}]}'
        return response

    monkeypatch.setattr(wta_load_new, "get_with_retry", partial(request_with_retry, "GET", requester=request))
    initialize_run_state(status_path, "first", tmp_path)
    wta_load_new.main()
    assert load_run_state(status_path)["status"] == "degraded"
    assert list(load_result_retries()["wta"]) == ["1166/2026"]
    assert [row["tournamentName"] for row in saved] == ["Available Event"]

    calendar.clear()
    monkeypatch.setattr(wta_load_new, "madrid_today", lambda: date(2026, 9, 14))
    initialize_run_state(status_path, "retry", tmp_path)
    wta_load_new.main()
    assert load_result_retries() == {}
    assert [row["tournamentName"] for row in saved] == ["Available Event", "Retry Event"]


def test_wta_draw_size_requests_completed_matches_only(monkeypatch):
    requested = []

    def fake_get(url, **_kwargs):
        requested.append(url)
        return _MatchesResponse()

    monkeypatch.setattr(tournament_sizes_update, "get_with_retry", fake_get)

    tournament_sizes_update.wta_count_qualifying_players(1166, 2026)

    assert requested == ["https://api.wtatennis.com/tennis/tournaments/1166/2026/matches?states=C"]


def test_tournament_strength_requests_completed_matches_only(monkeypatch):
    requested = []

    def fake_get(url, **_kwargs):
        requested.append(url)
        return _MatchesResponse()

    monkeypatch.setattr(tstrength, "get_with_retry", fake_get)

    tstrength._fetch_tournament_matches(1017, 2026)

    assert requested == ["https://api.wtatennis.com/tennis/tournaments/1017/2026/matches?states=C"]


def test_tournament_strength_retries_partial_or_unconfirmed_draws():
    partial_main = {
        "draw": "MD",
        "playerCount": 12,
        "participantsLocked": True,
        "rankings": [10, 20, 30],
        "gm": 20,
        "hm": 16,
    }
    complete_main = {**partial_main, "playerCount": 20}
    unconfirmed_qualifying = {**partial_main, "draw": "Q", "playerCount": 8}
    complete_qualifying = {**unconfirmed_qualifying, "drawComplete": True}

    assert tstrength._needs_refresh(partial_main)
    assert not tstrength._needs_refresh(complete_main)
    assert tstrength._needs_refresh(unconfirmed_qualifying)
    assert not tstrength._needs_refresh(complete_qualifying)


def test_wta_player_metadata_lookup_requests_completed_matches_only(monkeypatch):
    requested = []

    class _PlayerResponse:
        def json(self):
            return {"player": {"fullName": "Test Player", "countryCode": "ARG"}}

    def fake_get(url, **kwargs):
        requested.append((url, kwargs["params"]))
        return _PlayerResponse()

    monkeypatch.setattr(wta, "get_with_retry", fake_get)

    assert wta.fetch_player_info(123) == {"name": "Test Player", "country": "ARG"}
    assert requested == [
        (
            "https://api.wtatennis.com/tennis/players/123/matches",
            {"page": 0, "pageSize": 1, "sort": "desc", "states": "C"},
        )
    ]


def test_wta_draw_more_than_two_days_away_skips_pdfs_and_matches_api(monkeypatch):
    pdf_requests = []
    api_requests = []
    monkeypatch.setattr(
        draws,
        "fetch_draw_pdf_bytes",
        lambda tournament_id, year, draw_type: pdf_requests.append((tournament_id, year, draw_type)) or None,
    )
    monkeypatch.setattr(
        draws,
        "_fetch_draw_from_wta_api",
        lambda tournament_id, year: api_requests.append((tournament_id, year)) or None,
    )
    monkeypatch.setattr(draws, "madrid_today", lambda: date(2026, 8, 19))

    result = draws.fetch_tournament_draws(
        "https://www.wtatennis.com/tournaments/1039/monterrey/2026/player-list",
        2026,
        start_date="2026-08-23",
    )

    assert result == {}
    assert pdf_requests == []
    assert api_requests == []


def test_wta_draw_two_days_away_checks_pdfs_without_calling_matches_api(monkeypatch):
    pdf_requests = []
    api_requests = []
    monkeypatch.setattr(
        draws,
        "fetch_draw_pdf_bytes",
        lambda tournament_id, year, draw_type: pdf_requests.append((tournament_id, year, draw_type)) or None,
    )
    monkeypatch.setattr(
        draws,
        "_fetch_draw_from_wta_api",
        lambda tournament_id, year: api_requests.append((tournament_id, year)) or None,
    )
    monkeypatch.setattr(draws, "madrid_today", lambda: date(2026, 8, 21))

    result = draws.fetch_tournament_draws(
        "https://www.wtatennis.com/tournaments/1039/monterrey/2026/player-list",
        2026,
        start_date="2026-08-23",
    )

    assert result == {}
    assert pdf_requests == [("1039", 2026, "MDS"), ("1039", 2026, "QS"), ("1039", 2026, "MDD")]
    assert api_requests == []


def test_started_wta_draw_can_use_completed_matches_fallback(monkeypatch):
    api_draw = {"players": [{"name": "Player"}], "matches": [], "draw_size": 2}
    api_requests = []
    monkeypatch.setattr(draws, "fetch_draw_pdf_bytes", lambda *_args: None)
    monkeypatch.setattr(
        draws,
        "_fetch_draw_from_wta_api",
        lambda tournament_id, year: api_requests.append((tournament_id, year)) or api_draw,
    )
    monkeypatch.setattr(draws, "madrid_today", lambda: date(2026, 8, 19))

    result = draws.fetch_tournament_draws(
        "https://www.wtatennis.com/tournaments/1017/cincinnati/2026/player-list",
        2026,
        start_date="2026-08-13",
    )

    assert result["MDS"] == api_draw
    assert api_requests == [("1017", 2026)]


def test_wta_draw_only_polls_requested_incomplete_type(monkeypatch):
    pdf_requests = []
    api_requests = []
    monkeypatch.setattr(
        draws,
        "fetch_draw_pdf_bytes",
        lambda tournament_id, year, draw_type: pdf_requests.append((tournament_id, year, draw_type)) or None,
    )
    monkeypatch.setattr(
        draws,
        "_fetch_draw_from_wta_api",
        lambda tournament_id, year: api_requests.append((tournament_id, year)) or None,
    )
    monkeypatch.setattr(draws, "madrid_today", lambda: date(2026, 8, 19))

    result = draws.fetch_tournament_draws(
        "https://www.wtatennis.com/tournaments/1017/cincinnati/2026/player-list",
        2026,
        start_date="2026-08-13",
        draw_types=["QS"],
    )

    assert result == {}
    assert pdf_requests == [("1017", 2026, "QS")]
    assert api_requests == []


def test_accepted_worker_bracket_replaces_pdf_but_wrong_edition_keeps_fallback(monkeypatch):
    draw = {"players": [{"name": "Player"}], "draw_size": 2, "matches": []}
    pdf_requests = []

    class Response:
        def __init__(self, path):
            self.path = path

        def raise_for_status(self):
            pass

        def json(self):
            date = "2026-08-23" if self.path.endswith("/MDS") else "2026-08-22"
            return {"snapshot": {"draw": draw, "start_date": date}}

    monkeypatch.setenv("WTARG_WTA_DRAW_SOURCE_ENABLED", "1")
    monkeypatch.setenv("WTARG_SHARED_WTA_ORIGIN", "https://worker.example")
    monkeypatch.setattr(draws, "madrid_today", lambda: date(2026, 8, 21))
    monkeypatch.setattr(draws.requests, "get", lambda url, **_: Response(url))
    monkeypatch.setattr(draws, "fetch_draw_pdf_bytes", lambda _id, _year, code: pdf_requests.append(code))

    result = draws.fetch_tournament_draws(
        "https://www.wtatennis.com/tournaments/1039/monterrey/2026/player-list", 2026,
        start_date="2026-08-23", draw_types=["MDS", "QS"],
    )

    assert result == {"MDS": draw}
    assert pdf_requests == ["QS"]


def test_wta_draw_fetch_failure_degrades_only_when_requested_draw_was_due(monkeypatch, tmp_path):
    status_path = tmp_path / "run.json"
    initialize_run_state(status_path, "test-run", tmp_path)
    monkeypatch.setenv("WTARG_RUN_STATUS_PATH", str(status_path))
    tournament = {"startDate": "2026-08-23"}
    error = RuntimeError("provider unavailable")

    # A draw that has never been published may legitimately be absent before start.
    main._report_wta_draw_fetch_failure("event", tournament, ["MDS"], {}, {}, date(2026, 8, 21), error)
    main._report_wta_draw_fetch_failure("event", tournament, ["QS"], {}, {}, date(2026, 8, 23), error)
    main._report_wta_draw_fetch_failure(
        "event", tournament, ["MDS"], {}, {"MDS": {"players": [{"name": "Player"}]}}, date(2026, 8, 23)
    )
    assert load_run_state(status_path)["status"] == "running"

    # The request helpers turn network failures into empty responses; these must still be reported.
    main._report_wta_draw_fetch_failure("event", tournament, ["MDS"], {}, {}, date(2026, 8, 23))
    main._report_wta_draw_fetch_failure(
        "event", tournament, ["QS"], {"QS": {"players": [{"name": "Player"}]}}, {}, date(2026, 8, 21), error
    )
    state = load_run_state(status_path)
    assert state["status"] == "degraded"
    assert len(state["issues"]) == 2
    assert all(issue["component"] == "wta-draws" for issue in state["issues"])
