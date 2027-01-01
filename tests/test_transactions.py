import json
import os
from datetime import datetime
from pathlib import Path
from tempfile import TemporaryDirectory
from types import SimpleNamespace
from unittest.mock import patch

import pandas as pd
import pytest
import requests
import yaml

import pipeline_transaction
import populate_data.load_weekly_ranking as weekly_ranking
import wta
from canonical_data import CanonicalConstraintError, source_match_key
from data_quality import RankingRefreshModel
from generate_run_report import render_email_markdown
from http_client import request_with_retry
from pipeline_errors import DataPromotionError, SourceRequestError
from populate_data.load_weekly_ranking import csv_date_is_complete
from run_state import initialize_run_state, load_run_state, record_run_issue
from time_utils import MADRID
from transactional_io import atomic_write_csv, atomic_write_dataframe

PROJECT_DIR = Path(__file__).resolve().parents[1]


def ranking_row(week_date, *, player_id="1", rank="1", points="100"):
    return {
        "week_date": week_date,
        "id": player_id,
        "rank": rank,
        "points": points,
        "player": "Player One",
        "country": "USA",
        "dob": "2000-01-01",
    }


def test_scheduled_rankings_mirror_an_exact_worker_correction_without_refetching_wta(monkeypatch):
    previous, current = "2026-07-20", "2026-07-27"
    rows = {previous: [ranking_row(previous)], current: [ranking_row(current)]}
    status = {"requested_date": current, "status": "confirmed_frozen"}
    worker = {"date": previous, "rows": []}
    requests, writes = [], []

    def snapshot(resource, *, week):
        requests.append((resource, week))
        return worker

    def unexpected_fetch(*_args, **_kwargs):
        pytest.fail("A scheduled archival run contacted WTA directly")

    monkeypatch.setenv("WTARG_SHARED_RANKINGS_ONLY", "1")
    monkeypatch.setattr(wta, "shared_wta_snapshot", snapshot)
    monkeypatch.setattr(wta, "ranking_is_valid", bool)
    monkeypatch.setattr(weekly_ranking, "ranking_is_valid", bool)
    monkeypatch.setattr(weekly_ranking, "get_rankings", unexpected_fetch)
    monkeypatch.setattr(weekly_ranking, "load_csv_by_date", lambda: rows)
    monkeypatch.setattr(weekly_ranking, "load_status", lambda: dict(status))
    monkeypatch.setattr(weekly_ranking, "save_status", status.update)
    monkeypatch.setattr(weekly_ranking, "now_madrid", lambda: datetime(2026, 7, 30, 21, tzinfo=MADRID))
    monkeypatch.setattr(weekly_ranking, "sync_wta_players", lambda *_args: 0)
    monkeypatch.setattr(weekly_ranking, "rewrite_csv", lambda data: writes.append(dict(data)))

    weekly_ranking.main()
    assert rows[current][0]["points"] == "100" and not writes
    worker.update(date=current, rows=[{"id": "1", "rank": 1, "points": 125,
                                      "name": "Player One", "country": "USA", "dob": "2000-01-01"}])
    weekly_ranking.main()
    weekly_ranking.main()
    assert requests == [("rankings", current)] * 3
    assert len(writes) == 1 and rows[current][0]["points"] == "125"
    assert rows[previous] == [ranking_row(previous)] and status["status"] == "confirmed_changed"


def test_csv_date_completeness_checks_every_row():
    complete = [
        {"id": "1", "points": "100", "dob": "2000-01-01"},
        {"id": "2", "points": "90", "dob": "2001-02-02"},
    ]
    assert csv_date_is_complete(complete)
    assert not csv_date_is_complete([complete[0], {**complete[1], "dob": ""}])
    assert not csv_date_is_complete([complete[0], {**complete[1], "id": "1"}])


def test_new_week_ranking_sync_uses_player_table_path(tmp_path, monkeypatch):
    player_table = tmp_path / "players.json"
    current_rows = [{"id": "1", "rank": "1", "points": "100", "player": "Player One", "dob": "2000-01-01"}]
    captured = {}

    monkeypatch.setattr(weekly_ranking, "PLAYER_ALIASES_WTA_ITF_FILE", str(player_table))
    monkeypatch.setattr(weekly_ranking, "load_csv_by_date", lambda: {})
    monkeypatch.setattr(weekly_ranking, "load_status", lambda: {})
    monkeypatch.setattr(
        weekly_ranking,
        "now_madrid",
        lambda: datetime(2026, 7, 27, 12, 1, tzinfo=MADRID),
    )
    monkeypatch.setattr(weekly_ranking, "fetch_from_api", lambda date_str: current_rows)
    monkeypatch.setattr(weekly_ranking, "ranking_is_valid", lambda rows: True)
    monkeypatch.setattr(weekly_ranking, "save_status", lambda status: True)
    monkeypatch.setattr(weekly_ranking, "rewrite_csv", lambda by_date: None)

    def capture_sync(path, rows):
        captured["path"] = path
        captured["rows"] = rows
        return 0

    monkeypatch.setattr(weekly_ranking, "sync_wta_players", capture_sync)

    weekly_ranking.main()

    assert captured == {"path": player_table, "rows": current_rows}


@pytest.mark.parametrize(
    ("publication_now", "expected"),
    [
        (datetime(2026, 7, 27, 9, 59, tzinfo=MADRID), False),
        (datetime(2026, 7, 27, 10, 0, tzinfo=MADRID), True),
        # The boundary is Monday 10:00, not 10:00 on every later run day.
        (datetime(2026, 7, 28, 9, 0, tzinfo=MADRID), True),
    ],
)
def test_weekly_ranking_publication_window_starts_monday_at_10am(publication_now, expected):
    assert weekly_ranking.publication_window_is_open(publication_now) is expected


def test_weekly_ranking_does_not_fetch_or_publish_before_monday_10am(monkeypatch):
    previous_date = "2026-07-20"
    current_date = "2026-07-27"
    by_date = {
        previous_date: [ranking_row(previous_date)],
        # Simulate an unaccepted copy left by an older implementation.
        current_date: [ranking_row(current_date, points="110")],
    }
    captured = {}

    monkeypatch.setattr(weekly_ranking, "load_csv_by_date", lambda: by_date)
    monkeypatch.setattr(weekly_ranking, "load_status", lambda: {})
    monkeypatch.setattr(
        weekly_ranking,
        "now_madrid",
        lambda: datetime(2026, 7, 27, 9, 59, tzinfo=MADRID),
    )

    def unexpected_fetch(date_str):
        raise AssertionError(f"Fetched {date_str} before the publication boundary")

    monkeypatch.setattr(weekly_ranking, "fetch_from_api", unexpected_fetch)
    monkeypatch.setattr(weekly_ranking, "save_status", lambda status: captured.setdefault("status", status))
    monkeypatch.setattr(weekly_ranking, "rewrite_csv", lambda rows: captured.setdefault("rewritten", dict(rows)))

    weekly_ranking.main()

    assert current_date not in by_date
    assert current_date not in captured["rewritten"]
    assert captured["status"]["status"] == "pending_publication"
    assert captured["status"]["comparison"] == "not_checked_before_cutoff"
    assert captured["status"]["cutoff"] == "Monday 10:00 Europe/Madrid"


def test_weekly_ranking_accepts_unchanged_post_cutoff_result_as_frozen(monkeypatch):
    previous_date = "2026-07-20"
    current_date = "2026-07-27"
    previous_rows = [ranking_row(previous_date)]
    # Profile metadata corrections do not make an unchanged ranking non-frozen.
    current_rows = [
        {
            **ranking_row(current_date),
            "player": "Corrected Player Name",
            "country": "CAN",
            "dob": "1999-01-01",
        }
    ]
    by_date = {previous_date: previous_rows}
    captured = {}

    monkeypatch.setattr(weekly_ranking, "load_csv_by_date", lambda: by_date)
    monkeypatch.setattr(weekly_ranking, "load_status", lambda: {})
    monkeypatch.setattr(
        weekly_ranking,
        "now_madrid",
        lambda: datetime(2026, 7, 27, 12, 0, tzinfo=MADRID),
    )
    monkeypatch.setattr(weekly_ranking, "fetch_from_api", lambda date_str: current_rows)
    monkeypatch.setattr(weekly_ranking, "ranking_is_valid", lambda rows: True)
    monkeypatch.setattr(weekly_ranking, "sync_wta_players", lambda path, rows: 0)
    monkeypatch.setattr(weekly_ranking, "save_status", lambda status: captured.setdefault("status", status))
    monkeypatch.setattr(weekly_ranking, "rewrite_csv", lambda rows: None)

    weekly_ranking.main()

    assert by_date[current_date] == current_rows
    assert captured["status"]["status"] == "confirmed_frozen"
    assert captured["status"]["comparison"] == "same_as_previous_week"


@pytest.mark.parametrize(
    ("publication_now", "accepted_status"),
    [
        (datetime(2026, 7, 28, 9, tzinfo=MADRID), "confirmed_frozen"),
        (datetime(2026, 8, 1, 13, tzinfo=MADRID), "confirmed_frozen"),
        (datetime(2026, 7, 28, 13, tzinfo=MADRID), "confirmed_changed"),
    ],
)
def test_weekly_ranking_does_not_refetch_an_accepted_week(monkeypatch, publication_now, accepted_status):
    previous_date = "2026-07-20"
    current_date = "2026-07-27"
    by_date = {
        previous_date: [ranking_row(previous_date)],
        current_date: [ranking_row(current_date)],
    }
    accepted = {
        "requested_date": current_date,
        "previous_date": previous_date,
        "status": accepted_status,
    }

    monkeypatch.setattr(weekly_ranking, "load_csv_by_date", lambda: by_date)
    monkeypatch.setattr(weekly_ranking, "load_status", lambda: accepted)
    monkeypatch.setattr(
        weekly_ranking,
        "now_madrid",
        lambda: publication_now,
    )

    def unexpected_fetch(date_str):
        raise AssertionError(f"Refetched already accepted week {date_str}")

    monkeypatch.setattr(weekly_ranking, "fetch_from_api", unexpected_fetch)
    monkeypatch.setattr(weekly_ranking, "ranking_is_valid", lambda rows: True)
    monkeypatch.setattr(weekly_ranking, "rewrite_csv", lambda rows: None)

    weekly_ranking.main()


def test_weekly_ranking_refetches_a_corrupt_accepted_week(monkeypatch):
    previous_date = "2026-07-20"
    current_date = "2026-07-27"
    repaired = [ranking_row(current_date), ranking_row(current_date, player_id="2", rank="2")]
    by_date = {
        previous_date: [ranking_row(previous_date)],
        current_date: [ranking_row(current_date)],
    }
    accepted = {"requested_date": current_date, "status": "confirmed_changed"}
    fetched = []

    monkeypatch.setattr(weekly_ranking, "load_csv_by_date", lambda: by_date)
    monkeypatch.setattr(weekly_ranking, "load_status", lambda: accepted)
    monkeypatch.setattr(weekly_ranking, "now_madrid", lambda: datetime(2026, 7, 28, 9, tzinfo=MADRID))
    monkeypatch.setattr(weekly_ranking, "ranking_is_valid", lambda rows: len(rows or []) > 1)
    monkeypatch.setattr(weekly_ranking, "fetch_from_api", lambda date_str: fetched.append(date_str) or repaired)
    monkeypatch.setattr(weekly_ranking, "sync_wta_players", lambda path, rows: 0)
    monkeypatch.setattr(weekly_ranking, "save_status", lambda status: True)
    monkeypatch.setattr(weekly_ranking, "rewrite_csv", lambda rows: None)

    weekly_ranking.main()

    assert fetched == [current_date]
    assert by_date[current_date] == repaired


def test_frozen_ranking_rechecks_daily_and_accepts_late_publication(monkeypatch):
    previous_date = "2026-07-20"
    current_date = "2026-07-27"
    previous_rows = [ranking_row(previous_date), ranking_row(previous_date, player_id="2", rank="2")]
    frozen_rows = [{**row, "week_date": current_date} for row in previous_rows]
    changed_rows = [{**row, "points": "120"} for row in frozen_rows]
    by_date = {previous_date: previous_rows, current_date: frozen_rows}
    status = {
        "requested_date": current_date,
        "previous_date": previous_date,
        "status": "confirmed_frozen",
        "comparison": "same_as_previous_week",
        "cutoff": "Monday 10:00 Europe/Madrid",
        "last_checked_at": "2026-07-27T12:00:00+02:00",
        "message": "Ranking unchanged after the publication cutoff.",
    }
    clock = {"now": datetime(2026, 7, 28, 11, 59, tzinfo=MADRID)}
    fetched = []
    rewrites = []
    responses = iter((frozen_rows, changed_rows))

    monkeypatch.setattr(weekly_ranking, "load_csv_by_date", lambda: by_date)
    monkeypatch.setattr(weekly_ranking, "load_status", lambda: dict(status))
    monkeypatch.setattr(weekly_ranking, "now_madrid", lambda: clock["now"])
    monkeypatch.setattr(weekly_ranking, "ranking_is_valid", lambda rows: len(rows or []) == 2)
    monkeypatch.setattr(weekly_ranking, "sync_wta_players", lambda path, rows: 0)
    monkeypatch.setattr(weekly_ranking, "fetch_from_api", lambda day: fetched.append(day) or next(responses))
    monkeypatch.setattr(weekly_ranking, "rewrite_csv", lambda rows: rewrites.append(dict(rows)))

    def remember(next_status):
        status.clear()
        status.update(next_status)
        return True

    monkeypatch.setattr(weekly_ranking, "save_status", remember)

    weekly_ranking.main()
    assert fetched == []
    assert status["last_checked_at"] == "2026-07-27T12:00:00+02:00"

    clock["now"] = datetime(2026, 7, 28, 12, 0, tzinfo=MADRID)
    weekly_ranking.main()
    assert fetched == [current_date]
    assert status["status"] == "confirmed_frozen"
    assert status["last_checked_at"] == "2026-07-28T12:00:00+02:00"
    assert rewrites == []

    clock["now"] = datetime(2026, 7, 28, 14, 0, tzinfo=MADRID)
    weekly_ranking.main()
    assert fetched == [current_date]

    clock["now"] = datetime(2026, 7, 29, 12, 0, tzinfo=MADRID)
    weekly_ranking.main()
    assert fetched == [current_date, current_date]
    assert by_date[current_date] == changed_rows
    assert status["status"] == "confirmed_changed"
    assert len(rewrites) == 1
    RankingRefreshModel.model_validate(status)


def test_friday_ranking_recheck_preserves_accepted_data_on_partial_responses(monkeypatch):
    previous_date = "2026-07-20"
    current_date = "2026-07-27"
    previous_rows = [
        ranking_row(previous_date, player_id=str(number), rank=str(number)) for number in range(1, 1101)
    ]
    current_rows = [
        ranking_row(current_date, player_id=str(number), rank=str(number), points="110")
        for number in range(1, 1101)
    ]
    corrected_rows = [{**row, "points": "120"} for row in current_rows]
    by_date = {previous_date: previous_rows, current_date: current_rows}
    status = {
        "requested_date": current_date,
        "previous_date": previous_date,
        "status": "confirmed_changed",
        "comparison": "different_from_previous_week",
        "cutoff": "Monday 10:00 Europe/Madrid",
        "message": "New WTA ranking accepted after the publication cutoff.",
    }
    clock = {"now": datetime(2026, 7, 31, 11, 59, tzinfo=MADRID)}
    fetched = []
    rewrites = []
    responses = iter((current_rows[:1], current_rows[:1000], corrected_rows))

    monkeypatch.setattr(weekly_ranking, "load_csv_by_date", lambda: by_date)
    monkeypatch.setattr(weekly_ranking, "load_status", lambda: dict(status))
    monkeypatch.setattr(weekly_ranking, "now_madrid", lambda: clock["now"])
    monkeypatch.setattr(weekly_ranking, "sync_wta_players", lambda path, rows: 0)
    monkeypatch.setattr(weekly_ranking, "fetch_from_api", lambda day: fetched.append(day) or next(responses))
    monkeypatch.setattr(weekly_ranking, "rewrite_csv", lambda rows: rewrites.append(dict(rows)))

    def remember(next_status):
        status.clear()
        status.update(next_status)
        return True

    monkeypatch.setattr(weekly_ranking, "save_status", remember)

    weekly_ranking.main()
    assert fetched == []

    clock["now"] = datetime(2026, 7, 31, 12, 0, tzinfo=MADRID)
    weekly_ranking.main()
    assert fetched == [current_date]
    assert by_date[current_date] == current_rows
    assert status["status"] == "confirmed_changed"
    assert "last_checked_at" not in status
    assert rewrites == []

    clock["now"] = datetime(2026, 7, 31, 14, 0, tzinfo=MADRID)
    weekly_ranking.main()
    assert fetched == [current_date, current_date]
    assert by_date[current_date] == current_rows
    assert "last_checked_at" not in status
    assert rewrites == []

    clock["now"] = datetime(2026, 7, 31, 16, 0, tzinfo=MADRID)
    weekly_ranking.main()
    assert fetched == [current_date, current_date, current_date]
    assert by_date[current_date] == corrected_rows
    assert status["last_checked_at"] == "2026-07-31T16:00:00+02:00"
    assert len(rewrites) == 1

    clock["now"] = datetime(2026, 7, 31, 18, 0, tzinfo=MADRID)
    weekly_ranking.main()
    clock["now"] = datetime(2026, 8, 1, 12, 0, tzinfo=MADRID)
    weekly_ranking.main()
    assert fetched == [current_date, current_date, current_date]


def test_cloudflare_daily_ranking_check_keeps_failed_attempts_and_skips_historical_repairs(monkeypatch):
    previous, current = "2026-07-20", "2026-07-27"
    previous_rows = [ranking_row(previous), ranking_row(previous, player_id="2", rank="2")]
    current_rows = [{**row, "week_date": current, "points": "110"} for row in previous_rows]
    corrected = [{**row, "points": "120"} for row in current_rows]
    by_date = {"2020-01-06": [ranking_row("2020-01-06", points="")], previous: previous_rows, current: current_rows}
    status = {"requested_date": current, "previous_date": previous, "status": "confirmed_changed",
              "comparison": "different_from_previous_week", "cutoff": "Monday 10:00 Europe/Madrid",
              "last_checked_at": "2026-07-27T10:00:00+02:00", "message": "Accepted"}
    clock = {"now": datetime(2026, 7, 28, 11, 59, tzinfo=MADRID)}
    responses, fetched, rewrites = iter(([], corrected)), [], []
    monkeypatch.setenv("WTARG_DAILY_RANKINGS", "1")
    monkeypatch.setattr(weekly_ranking, "load_csv_by_date", lambda: by_date)
    monkeypatch.setattr(weekly_ranking, "load_status", lambda: dict(status))
    monkeypatch.setattr(weekly_ranking, "now_madrid", lambda: clock["now"])
    monkeypatch.setattr(weekly_ranking, "ranking_is_valid", lambda rows: len(rows or []) == 2)
    monkeypatch.setattr(weekly_ranking, "sync_wta_players", lambda *args: 0)
    monkeypatch.setattr(weekly_ranking, "fetch_from_api", lambda day: fetched.append(day) or next(responses))
    monkeypatch.setattr(weekly_ranking, "rewrite_csv", lambda rows: rewrites.append(dict(rows)))

    def remember(next_status):
        status.clear()
        status.update(next_status)
        return True

    monkeypatch.setattr(weekly_ranking, "save_status", remember)
    weekly_ranking.main()
    assert fetched == []
    clock["now"] = datetime(2026, 7, 28, 12, tzinfo=MADRID)
    weekly_ranking.main()
    assert fetched == [current] and by_date[current] == current_rows and rewrites == []
    assert status["last_checked_at"] == "2026-07-27T10:00:00+02:00"
    assert status["daily_last_attempt_at"] == "2026-07-28T12:00:00+02:00"
    clock["now"] = datetime(2026, 7, 28, 14, tzinfo=MADRID)
    weekly_ranking.main()
    assert fetched == [current]
    clock["now"] = datetime(2026, 7, 29, 12, tzinfo=MADRID)
    weekly_ranking.main()
    assert fetched == [current, current] and by_date[current] == corrected and len(rewrites) == 1
    RankingRefreshModel.model_validate(status)


def test_cloudflare_daily_mode_retains_cutoff_pending_retries_and_frozen_noon_followup(monkeypatch):
    previous, current = "2026-07-20", "2026-07-27"
    previous_rows = [ranking_row(previous), ranking_row(previous, player_id="2", rank="2")]
    frozen = [{**row, "week_date": current} for row in previous_rows]
    changed = [{**row, "points": "120"} for row in frozen]
    by_date, status = {previous: previous_rows}, {}
    clock = {"now": datetime(2026, 7, 27, 9, 59, tzinfo=MADRID)}
    responses, fetched = iter(([], frozen, changed)), []
    monkeypatch.setenv("WTARG_DAILY_RANKINGS", "1")
    monkeypatch.setattr(weekly_ranking, "load_csv_by_date", lambda: by_date)
    monkeypatch.setattr(weekly_ranking, "load_status", lambda: dict(status))
    monkeypatch.setattr(weekly_ranking, "now_madrid", lambda: clock["now"])
    monkeypatch.setattr(weekly_ranking, "ranking_is_valid", lambda rows: len(rows or []) == 2)
    monkeypatch.setattr(weekly_ranking, "sync_wta_players", lambda *args: 0)
    monkeypatch.setattr(weekly_ranking, "fetch_from_api", lambda day: fetched.append(day) or next(responses))
    monkeypatch.setattr(weekly_ranking, "rewrite_csv", lambda rows: None)

    def remember(next_status):
        status.clear()
        status.update(next_status)
        return True

    monkeypatch.setattr(weekly_ranking, "save_status", remember)
    weekly_ranking.main()
    assert fetched == [] and status["status"] == "pending_publication"
    clock["now"] = datetime(2026, 7, 27, 10, tzinfo=MADRID)
    weekly_ranking.main()
    assert fetched == [current] and status["status"] == "pending_publication"
    clock["now"] = datetime(2026, 7, 27, 11, tzinfo=MADRID)
    weekly_ranking.main()
    assert fetched == [current, current] and status["status"] == "confirmed_frozen"
    clock["now"] = datetime(2026, 7, 27, 12, tzinfo=MADRID)
    weekly_ranking.main()
    assert fetched == [current, current, current] and status["status"] == "confirmed_changed"
    clock["now"] = datetime(2026, 7, 27, 14, tzinfo=MADRID)
    weekly_ranking.main()
    assert fetched == [current, current, current]
    RankingRefreshModel.model_validate(status)


def test_itf_natural_key_is_not_match_id_alone():
    first = {"tournamentId": "100", "date": "2025-02-01", "matchId": "42"}
    reused = {"tournamentId": "200", "date": "2025-02-01", "matchId": "42"}
    next_season = {"tournamentId": "100", "date": "2026-02-01", "matchId": "42"}
    assert source_match_key(first, "itf") != source_match_key(reused, "itf")
    assert source_match_key(first, "itf") != source_match_key(next_season, "itf")


def test_itf_natural_key_rejects_missing_tournament_context():
    with pytest.raises(CanonicalConstraintError):
        source_match_key({"date": "2026-02-01", "matchId": "42"}, "itf")


def test_atomic_csv_failure_preserves_existing_file():
    with TemporaryDirectory() as directory:
        path = Path(directory) / "rows.csv"
        path.write_text("id,name\n1,original\n", encoding="utf-8")
        before = path.read_bytes()

        with pytest.raises(ValueError):
            atomic_write_csv(
                path,
                ["id", "name"],
                [{"id": "2", "name": "replacement", "unexpected": "field"}],
            )

        assert path.read_bytes() == before
        assert list(path.parent.glob(f".{path.name}.*.tmp")) == []


def test_atomic_dataframe_write_uses_windows_compatible_fsync(tmp_path):
    path = tmp_path / "rows.csv"

    atomic_write_dataframe(pd.DataFrame([{"id": 1, "name": "updated"}]), path, index=False)

    assert path.read_text(encoding="utf-8") == "id,name\n1,updated\n"


def test_atomic_promotion_copy_uses_windows_compatible_fsync(tmp_path):
    source = tmp_path / "source.txt"
    destination = tmp_path / "destination.txt"
    source.write_text("promoted", encoding="utf-8")

    pipeline_transaction._atomic_copy(source, destination, "test-run")

    assert destination.read_text(encoding="utf-8") == "promoted"
    assert not list(tmp_path.glob("*.promote"))


def test_csv_validation_supports_semicolon_delimiter(tmp_path):
    path = tmp_path / "national_team_order.csv"
    path.write_text(
        "N;Player;Country\n1;Mariana Díaz Oliva;Korea, Rep.\n",
        encoding="utf-8",
    )

    assert pipeline_transaction._validate_csv(path) == 1


def test_http_retries_are_bounded_and_use_timeouts():
    calls = []

    def unavailable(method, url, **kwargs):
        calls.append((method, url, kwargs))
        response = requests.Response()
        response.status_code = 503
        response.url = url
        return response

    with (
        patch("http_client.time.sleep"),
        patch("http_client.random.uniform", return_value=0),
        pytest.raises(SourceRequestError),
    ):
        request_with_retry(
            "GET",
            "https://example.invalid/data",
            component="test-source",
            attempts=3,
            requester=unavailable,
        )

    assert len(calls) == 3
    assert all(call[2]["timeout"] == (10.0, 30.0) for call in calls)


def test_http_does_not_retry_non_retryable_status():
    calls = []

    def not_found(method, url, **kwargs):
        calls.append((method, url, kwargs))
        response = requests.Response()
        response.status_code = 404
        response.url = url
        return response

    with pytest.raises(SourceRequestError) as captured:
        request_with_retry(
            "GET",
            "https://example.invalid/missing",
            component="test-source",
            attempts=4,
            requester=not_found,
        )

    assert len(calls) == 1
    assert captured.value.context["attempts"] == 1


def test_run_state_records_degraded_and_partial_outcomes(monkeypatch):
    with TemporaryDirectory() as directory:
        status_path = Path(directory) / "run.json"
        initialize_run_state(status_path, "test-run", Path(directory) / "stage")
        monkeypatch.setenv("WTARG_RUN_STATUS_PATH", str(status_path))

        record_run_issue("optional-cache", RuntimeError("stale"), severity="degraded")
        assert load_run_state(status_path)["status"] == "degraded"

        record_run_issue("required-source", RuntimeError("missing"), severity="partial")
        state = load_run_state(status_path)
        assert state["status"] == "partial"
        assert [issue["severity"] for issue in state["issues"]] == ["degraded", "partial"]


def test_failure_status_is_included_in_email_report():
    markdown = render_email_markdown(
        {
            "run_status": {
                "run_id": "run-123",
                "status": "partial",
                "finished_at": "2026-08-04T12:00:00Z",
                "promotion": "blocked",
                "issues": [
                    {
                        "component": "itf-loader",
                        "operation": "fetch drawsheet",
                        "message": "source unavailable",
                    }
                ],
            }
        }
    )

    assert "Website not updated — required information was incomplete" in markdown
    assert "Publishing was intentionally blocked" in markdown
    assert "Tournament draws could not be downloaded from the provider" in markdown
    assert "itf-loader / fetch drawsheet: source unavailable" in markdown


def test_degraded_draw_failure_email_says_other_updates_were_published():
    markdown = render_email_markdown(
        {
            "run_status": {
                "run_id": "run-456",
                "status": "degraded",
                "finished_at": "2026-08-04T12:00:00Z",
                "promotion": {"deploy_site_promoted": True},
                "issues": [
                    {
                        "component": "itf-loader",
                        "operation": "fetch drawsheet",
                        "message": "drawsheet blocked with no cached fallback",
                    }
                ],
            }
        }
    )

    assert "## Tournament draws that may be out of date" in markdown
    assert "Ready to publish; the public website is not confirmed yet" in markdown
    assert "The rest of the update passed its checks" in markdown
    assert "The affected draws may be older or missing" in markdown


def test_degraded_wta_draw_failure_email_identifies_missing_draws():
    markdown = render_email_markdown(
        {
            "run_status": {
                "run_id": "run-wta",
                "status": "degraded",
                "finished_at": "2026-08-23T12:00:00Z",
                "promotion": {"deploy_site_promoted": True},
                "issues": [
                    {
                        "component": "wta-draws",
                        "operation": "fetch published draw",
                        "message": "provider unavailable",
                    }
                ],
            }
        }
    )

    assert "## Tournament draws that may be out of date" in markdown
    assert "one or more tournament draws could not be refreshed" in markdown


def test_dataset_swap_rolls_back_when_later_promotion_fails(monkeypatch):
    with TemporaryDirectory() as directory:
        project = Path(directory) / "project"
        production = project / "data"
        staging_root = project / ".run_staging" / "test-run"
        staging_data = staging_root / "data"
        staging_site = staging_root / "generated-site"
        staging_deploy = staging_root / "deploy-site"
        production.mkdir(parents=True)
        staging_data.mkdir(parents=True)
        staging_site.mkdir(parents=True)
        (production / "value.txt").write_text("old", encoding="utf-8")
        (staging_data / "value.txt").write_text("new", encoding="utf-8")

        monkeypatch.setattr(pipeline_transaction, "PROJECT_ROOT", project)
        monkeypatch.setattr(pipeline_transaction, "PRODUCTION_DATA_DIR", production)
        monkeypatch.setattr(
            pipeline_transaction,
            "_promote_site_files",
            lambda *args, **kwargs: (_ for _ in ()).throw(RuntimeError("site failed")),
        )

        with pytest.raises(DataPromotionError):
            pipeline_transaction._promote_all(
                staging_root,
                staging_data,
                staging_site,
                staging_deploy,
                "test-run",
            )

        assert (production / "value.txt").read_text(encoding="utf-8") == "old"


def test_dataset_promotion_falls_back_when_live_directory_is_locked(monkeypatch, tmp_path):
    project = tmp_path / "project"
    production = project / "data"
    staging_root = project / ".run_staging" / "test-run"
    staging_data = staging_root / "data"
    staging_site = staging_root / "generated-site"
    staging_deploy = staging_root / "deploy-site"
    production.mkdir(parents=True)
    staging_data.mkdir(parents=True)
    staging_site.mkdir(parents=True)
    (production / "changed.txt").write_text("old", encoding="utf-8")
    (production / "removed.txt").write_text("remove me", encoding="utf-8")
    (staging_data / "changed.txt").write_text("new", encoding="utf-8")
    (staging_data / "added.txt").write_text("added", encoding="utf-8")

    monkeypatch.setattr(pipeline_transaction, "PROJECT_ROOT", project)
    monkeypatch.setattr(pipeline_transaction, "PRODUCTION_DATA_DIR", production)
    real_replace = os.replace

    def reject_live_directory_rename(source, destination):
        if Path(source) == production and Path(destination) == staging_root / "previous-data":
            raise PermissionError("directory is in use")
        return real_replace(source, destination)

    monkeypatch.setattr(pipeline_transaction.os, "replace", reject_live_directory_rename)

    result = pipeline_transaction._promote_all(
        staging_root,
        staging_data,
        staging_site,
        staging_deploy,
        "test-run",
    )

    assert result["dataset_promotion_mode"] == "atomic-file-fallback"
    assert (production / "changed.txt").read_text(encoding="utf-8") == "new"
    assert (production / "added.txt").read_text(encoding="utf-8") == "added"
    assert not (production / "removed.txt").exists()


def test_dataset_promotion_falls_back_when_staged_directory_is_locked(monkeypatch, tmp_path):
    project = tmp_path / "project"
    production = project / "data"
    staging_root = project / ".run_staging" / "test-run"
    staging_data = staging_root / "data"
    staging_site = staging_root / "generated-site"
    staging_deploy = staging_root / "deploy-site"
    production.mkdir(parents=True)
    staging_data.mkdir(parents=True)
    staging_site.mkdir(parents=True)
    (production / "value.txt").write_text("old", encoding="utf-8")
    (staging_data / "value.txt").write_text("new", encoding="utf-8")
    real_replace = os.replace

    monkeypatch.setattr(pipeline_transaction, "PROJECT_ROOT", project)
    monkeypatch.setattr(pipeline_transaction, "PRODUCTION_DATA_DIR", production)

    def reject_staged_directory_rename(source, destination):
        if Path(source) == staging_data and Path(destination) == production:
            raise PermissionError("staging directory is in use")
        return real_replace(source, destination)

    monkeypatch.setattr(pipeline_transaction.os, "replace", reject_staged_directory_rename)

    result = pipeline_transaction._promote_all(
        staging_root,
        staging_data,
        staging_site,
        staging_deploy,
        "test-run",
    )

    assert result["dataset_promotion_mode"] == "atomic-file-fallback"
    assert (production / "value.txt").read_text(encoding="utf-8") == "new"


def test_dataset_file_fallback_rolls_back_when_site_promotion_fails(monkeypatch, tmp_path):
    project = tmp_path / "project"
    production = project / "data"
    staging_root = project / ".run_staging" / "test-run"
    staging_data = staging_root / "data"
    staging_site = staging_root / "generated-site"
    staging_deploy = staging_root / "deploy-site"
    production.mkdir(parents=True)
    staging_data.mkdir(parents=True)
    staging_site.mkdir(parents=True)
    (production / "value.txt").write_text("old", encoding="utf-8")
    (staging_data / "value.txt").write_text("new", encoding="utf-8")

    monkeypatch.setattr(pipeline_transaction, "PROJECT_ROOT", project)
    monkeypatch.setattr(pipeline_transaction, "PRODUCTION_DATA_DIR", production)
    real_replace = os.replace

    def reject_live_directory_rename(source, destination):
        if Path(source) == production and Path(destination) == staging_root / "previous-data":
            raise PermissionError("directory is in use")
        return real_replace(source, destination)

    monkeypatch.setattr(pipeline_transaction.os, "replace", reject_live_directory_rename)
    monkeypatch.setattr(
        pipeline_transaction,
        "_promote_site_files",
        lambda *args, **kwargs: (_ for _ in ()).throw(RuntimeError("site failed")),
    )

    with pytest.raises(DataPromotionError):
        pipeline_transaction._promote_all(
            staging_root,
            staging_data,
            staging_site,
            staging_deploy,
            "test-run",
        )

    assert (production / "value.txt").read_text(encoding="utf-8") == "old"


def test_deploy_promotion_falls_back_when_live_directory_is_locked(monkeypatch, tmp_path):
    project = tmp_path / "project"
    production = project / "data"
    deploy_target = project / ".site"
    staging_root = project / ".run_staging" / "test-run"
    staging_data = staging_root / "data"
    staging_site = staging_root / "generated-site"
    staging_deploy = staging_root / "deploy-site"
    production.mkdir(parents=True)
    deploy_target.mkdir(parents=True)
    staging_data.mkdir(parents=True)
    staging_site.mkdir(parents=True)
    staging_deploy.mkdir(parents=True)
    (production / "value.txt").write_text("new", encoding="utf-8")
    (staging_data / "value.txt").write_text("new", encoding="utf-8")
    (deploy_target / "index.html").write_text("old", encoding="utf-8")
    (deploy_target / "obsolete.html").write_text("old", encoding="utf-8")
    (staging_deploy / "index.html").write_text("new", encoding="utf-8")

    monkeypatch.setattr(pipeline_transaction, "PROJECT_ROOT", project)
    monkeypatch.setattr(pipeline_transaction, "PRODUCTION_DATA_DIR", production)
    real_replace = os.replace

    def reject_deploy_directory_rename(source, destination):
        if Path(source) == deploy_target and Path(destination) == staging_root / "previous-deploy-site":
            raise PermissionError("directory is in use")
        return real_replace(source, destination)

    monkeypatch.setattr(pipeline_transaction.os, "replace", reject_deploy_directory_rename)

    result = pipeline_transaction._promote_all(
        staging_root,
        staging_data,
        staging_site,
        staging_deploy,
        "test-run",
    )

    assert result["deploy_site_promoted"] is True
    assert result["deploy_promotion_mode"] == "atomic-file-fallback"
    assert (deploy_target / "index.html").read_text(encoding="utf-8") == "new"
    assert not (deploy_target / "obsolete.html").exists()


@pytest.mark.parametrize("warning", ["provider", "freshness", "draw-size"])
def test_refresh_validates_builds_and_promotes_with_nonblocking_status(tmp_path, monkeypatch, warning):
    project = tmp_path / "project"
    production = project / "data"
    production.mkdir(parents=True)
    (production / "existing.json").write_text("{}", encoding="utf-8")

    monkeypatch.setattr(pipeline_transaction, "PROJECT_ROOT", project)
    monkeypatch.setattr(pipeline_transaction, "PRODUCTION_DATA_DIR", production)
    monkeypatch.setattr(pipeline_transaction, "STAGING_PARENT", project / ".run_staging")
    monkeypatch.setattr(pipeline_transaction, "STATE_PARENT", project / ".run_state")
    monkeypatch.setattr(
        pipeline_transaction,
        "LATEST_STATE_PATH",
        project / ".run_state" / "latest.json",
    )
    monkeypatch.setattr(pipeline_transaction, "_new_run_id", lambda: "test-run")

    calls = []

    def run_child(*args, **kwargs):
        calls.append("extract-transform")
        monkeypatch.setenv("WTARG_RUN_STATUS_PATH", kwargs["env"]["WTARG_RUN_STATUS_PATH"])
        if warning == "provider":
            record_run_issue("itf-loader", RuntimeError("draw unavailable"), severity="degraded")
        elif warning == "draw-size":
            record_run_issue("draw-sizes", RuntimeError("size unavailable"), severity="notice")
        return SimpleNamespace(returncode=0)

    def validate_dataset(path):
        calls.append("validate-data")
        if warning == "freshness":
            return {"quality_gate": {"freshness_warnings": ["Saved WTA rankings are over 14 days old"]}}
        return {"valid": True}

    def build_site(path, environment):
        calls.append("build-site")
        path.mkdir(parents=True)

    def validate_site(site_root, deploy_root):
        calls.append("validate-site")
        return {"valid": True}

    def promote(*args):
        calls.append("promote")
        return {"deploy_site_promoted": True}

    monkeypatch.setattr(pipeline_transaction.subprocess, "run", run_child)
    monkeypatch.setattr(pipeline_transaction, "validate_staged_dataset", validate_dataset)
    monkeypatch.setattr(pipeline_transaction, "_build_staged_deploy_site", build_site)
    monkeypatch.setattr(pipeline_transaction, "validate_staged_site", validate_site)
    monkeypatch.setattr(pipeline_transaction, "_promote_all", promote)

    result = pipeline_transaction.run_refresh_transaction(
        ["python", "main.py"],
        include_generated_site=True,
    )

    assert result == 0
    latest_state = load_run_state(project / ".run_state" / "latest.json")
    if warning == "draw-size":
        assert latest_state["status"] == "success"
        assert latest_state["issues"] == []
        assert latest_state["notices"][0]["component"] == "draw-sizes"
    else:
        assert latest_state["status"] == "degraded"
        assert latest_state["issues"][0]["component"] == ("wta-saved-data" if warning == "freshness" else "itf-loader")
    assert latest_state["staging_retained"] is False
    assert not (project / ".run_staging" / "test-run").exists()
    assert [path.name for path in (project / ".run_state").iterdir()] == ["latest.json"]
    assert calls == [
        "extract-transform",
        "validate-data",
        "build-site",
        "validate-site",
        "promote",
    ]


@pytest.mark.parametrize(
    ("outcome", "expected_status", "expected_result"),
    [
        ("failed", "failed", 1),
        ("partial", "partial", 2),
        ("interrupted", "failed", 1),
    ],
)
def test_unsuccessful_refresh_discards_run_files(
    tmp_path,
    monkeypatch,
    outcome,
    expected_status,
    expected_result,
):
    project = tmp_path / "project"
    production = project / "data"
    production.mkdir(parents=True)
    (production / "existing.json").write_text("{}", encoding="utf-8")

    monkeypatch.setattr(pipeline_transaction, "PROJECT_ROOT", project)
    monkeypatch.setattr(pipeline_transaction, "PRODUCTION_DATA_DIR", production)
    monkeypatch.setattr(pipeline_transaction, "STAGING_PARENT", project / ".run_staging")
    monkeypatch.setattr(pipeline_transaction, "STATE_PARENT", project / ".run_state")
    monkeypatch.setattr(
        pipeline_transaction,
        "LATEST_STATE_PATH",
        project / ".run_state" / "latest.json",
    )
    monkeypatch.setattr(pipeline_transaction, "_new_run_id", lambda: "test-run")

    def run_child(*args, **kwargs):
        if outcome == "interrupted":
            raise KeyboardInterrupt
        if outcome == "partial":
            monkeypatch.setenv(
                "WTARG_RUN_STATUS_PATH",
                kwargs["env"]["WTARG_RUN_STATUS_PATH"],
            )
            record_run_issue("itf-loader", RuntimeError("source incomplete"), severity="partial")
            return SimpleNamespace(returncode=0)
        return SimpleNamespace(returncode=1)

    monkeypatch.setattr(pipeline_transaction.subprocess, "run", run_child)

    result = pipeline_transaction.run_refresh_transaction(
        ["python", "main.py"],
        include_generated_site=True,
    )

    latest_state = load_run_state(project / ".run_state" / "latest.json")
    assert result == expected_result
    assert latest_state["status"] == expected_status
    assert latest_state["staging_retained"] is False
    assert not (project / ".run_staging" / "test-run").exists()
    assert [path.name for path in (project / ".run_state").iterdir()] == ["latest.json"]


@pytest.mark.parametrize("status", ["partial", "failed"])
def test_rejected_transaction_preserves_only_verified_wtn_profiles(tmp_path, monkeypatch, status):
    from datetime import date

    import itf_wtn

    production = tmp_path / "data"
    production.mkdir()
    original = {"800000001": {"name": "Alice", "country": "USA", "wtn": 20,
                              "source": "profile", "retrieved_at": "2026-09-01",
                              "main_draw_observations": {"old": {"wtn": 20}}}}
    (production / "itf_wtn_cache.json").write_text(json.dumps(original))
    (production / "main_draw_wtn_gm.json").write_text('{"old":{"wtn_gm":20}}')
    (production / "entry_lists_cache.json").write_text('{"old":[]}')
    staged = tmp_path / ".run_staging" / "test-run"
    (staged / "data").mkdir(parents=True)
    # These unaccepted changes must never be copied to production.
    (staged / "data" / "entry_lists_cache.json").write_text('{"unsafe":true}')
    (staged / "data" / "main_draw_wtn_gm.json").write_text('{}')
    journal = staged / "wtn_profile_checkpoints.json"
    monkeypatch.setenv("WTARG_WTN_CHECKPOINT_PATH", str(journal))
    monkeypatch.setattr(itf_wtn, "madrid_today", lambda: date(2026, 10, 4))
    cache = json.loads(json.dumps(original))
    itf_wtn._store_observation(cache, "800000001", {"name": "Alice", "country": "USA"}, {
        "wtn": 9, "source": "profile", "retrieved_at": "2026-10-04",
        "profile_url": "https://www.itftennis.com/en/players/alice/800000001/usa/wt/s/overview/",
    })
    itf_wtn.checkpoint_profile_wtn(staged / "data" / "itf_wtn_cache.json", cache, "800000001")
    assert json.loads(journal.read_text())["800000001"]["wtn"] == 9
    state = tmp_path / ".run_state" / "run.json"
    initialize_run_state(state, "test-run", staged)
    latest = state.with_name("latest.json")
    monkeypatch.setattr(pipeline_transaction, "PRODUCTION_DATA_DIR", production)
    monkeypatch.setattr(pipeline_transaction, "LATEST_STATE_PATH", latest)
    pipeline_transaction._finish(state, status, staged, promotion="blocked")
    saved = json.loads((production / "itf_wtn_cache.json").read_text())
    assert saved["800000001"]["wtn"] == 9
    assert saved["800000001"]["main_draw_observations"] == original["800000001"]["main_draw_observations"]
    assert (production / "entry_lists_cache.json").read_text() == '{"old":[]}'
    assert (production / "main_draw_wtn_gm.json").read_text() == '{"old":{"wtn_gm":20}}'
    assert load_run_state(latest)["wtn_profiles_preserved"] == 1
    assert load_run_state(latest)["status"] == status
    assert not staged.exists()


@pytest.mark.parametrize("status", ["partial", "failed"])
def test_rejected_transaction_preserves_verified_no_wtn_check(tmp_path, monkeypatch, status):
    from datetime import date

    import itf_wtn

    production = tmp_path / "data"
    production.mkdir()
    cache_path = production / "itf_wtn_cache.json"
    original = {"800000001": {"name": "Alice", "country": "USA", "wtn": 20,
                              "source": "entry_list", "retrieved_at": "2026-09-01",
                              "main_draw_observations": {"old": {"wtn": 20}}}}
    cache_path.write_text(json.dumps(original))
    staged = tmp_path / ".run_staging" / "test-run"
    (staged / "data").mkdir(parents=True)
    monkeypatch.setenv("WTARG_WTN_CHECKPOINT_PATH", str(staged / "wtn_profile_checkpoints.json"))
    monkeypatch.setattr(itf_wtn, "madrid_today", lambda: date(2026, 10, 7))
    cache = json.loads(json.dumps(original))
    url = "https://www.itftennis.com/en/players/alice/800000001/usa/wt/s/overview/"
    itf_wtn._store_no_wtn_check(cache, "800000001", original["800000001"], url, date(2026, 10, 7))
    itf_wtn.checkpoint_profile_wtn(staged / "data" / "itf_wtn_cache.json", cache, "800000001")

    state = tmp_path / ".run_state" / "run.json"
    initialize_run_state(state, "test-run", staged)
    monkeypatch.setattr(pipeline_transaction, "PRODUCTION_DATA_DIR", production)
    monkeypatch.setattr(pipeline_transaction, "LATEST_STATE_PATH", state.with_name("latest.json"))
    pipeline_transaction._finish(state, status, staged, promotion="blocked")

    saved = json.loads(cache_path.read_text())["800000001"]
    assert saved["no_wtn_checked_at"] == "2026-10-07"
    assert saved["last_profile_url"] == url
    assert saved["wtn"] == 20
    assert saved["main_draw_observations"] == original["800000001"]["main_draw_observations"]


def test_invalid_checkpoint_never_overwrites_production_and_newer_observation_wins(tmp_path, monkeypatch):
    from datetime import date

    import itf_wtn

    monkeypatch.setattr(itf_wtn, "madrid_today", lambda: date(2026, 10, 4))
    cache = tmp_path / "cache.json"
    original = '{"800000001":{"wtn":8,"source":"profile","retrieved_at":"2026-10-04"}}'
    cache.write_text(original)
    journal = tmp_path / "journal.json"
    observation = {"name": "Alice", "country": "USA", "wtn": 9, "source": "profile",
                   "retrieved_at": "2026-10-03",
                   "profile_url": "https://www.itftennis.com/en/players/alice/800000001/usa/wt/s/overview/"}
    journal.write_text(json.dumps({"800000001": observation}))
    assert itf_wtn.recover_profile_wtn_checkpoints(journal, cache) == 1  # Identity metadata supplied.
    assert json.loads(cache.read_text())["800000001"]["wtn"] == 8
    before = cache.read_bytes()
    journal.write_text(json.dumps({"800000001": {**observation, "wtn": 41}}))
    with pytest.raises(ValueError, match="Invalid verified"):
        itf_wtn.recover_profile_wtn_checkpoints(journal, cache)
    assert cache.read_bytes() == before


def test_staging_cleanup_retries_transient_lock(tmp_path, monkeypatch):
    staging_root = tmp_path / "test-run"
    staging_root.mkdir()
    (staging_root / "data.json").write_text("{}", encoding="utf-8")
    real_rmtree = pipeline_transaction.shutil.rmtree
    attempts = []

    def flaky_rmtree(path):
        attempts.append(Path(path))
        if len(attempts) < pipeline_transaction.STAGING_CLEANUP_ATTEMPTS:
            raise PermissionError("temporarily locked")
        real_rmtree(path)

    monkeypatch.setattr(pipeline_transaction.shutil, "rmtree", flaky_rmtree)
    monkeypatch.setattr(pipeline_transaction.time, "sleep", lambda _seconds: None)

    retained, warning = pipeline_transaction._cleanup_staging(staging_root)

    assert retained is False
    assert warning is None
    assert len(attempts) == pipeline_transaction.STAGING_CLEANUP_ATTEMPTS
    assert not staging_root.exists()


def test_all_ci_jobs_have_timeouts():
    workflow_dir = PROJECT_DIR / ".github" / "workflows"
    workflows = {
        path: yaml.safe_load(path.read_text(encoding="utf-8"))["jobs"]
        for path in workflow_dir.glob("*.yml")
    }
    for workflow, jobs in workflows.items():
        for name, job in jobs.items():
            if "uses" in job:
                # GitHub applies timeouts to the jobs in the called workflow.
                target = PROJECT_DIR / job["uses"]
                assert target in workflows and workflows[target], f"{workflow.name}: {name}"
                continue
            assert "timeout-minutes" in job, f"{workflow.name}: {name}"
