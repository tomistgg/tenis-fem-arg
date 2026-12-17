import json
from datetime import UTC, date, datetime, timedelta
from pathlib import Path

import pytest

import utils
import wta
import wta_calendar_cache
from pipeline_errors import DataValidationError
from utils import compress_wta_calendar_cache, expand_wta_calendar_cache


class FakeResponse:
    def __init__(self, payload):
        self.payload = payload

    def json(self):
        return self.payload


def _tournament(tournament_id, start_date, *, level="WTA 250"):
    return {
        "tournamentGroup": {"id": tournament_id, "name": f"EVENT {tournament_id}"},
        "year": int(start_date[:4]),
        "startDate": start_date,
        "endDate": start_date,
        "title": f"Event {tournament_id}",
        "level": level,
        "city": "CITY",
        "country": "USA",
        "singlesDrawSize": 32,
    }


def _isolate_cache(monkeypatch, tmp_path, *, run_id="run-20260819"):
    cache_file = tmp_path / "wta_full_calendar_cache.json"
    monkeypatch.setattr(wta_calendar_cache, "WTA_CALENDAR_CACHE_FILE", str(cache_file))
    monkeypatch.setattr(wta_calendar_cache, "madrid_today", lambda: date(2026, 8, 19))
    monkeypatch.setattr(
        wta_calendar_cache,
        "_tstrength_required_calendar_start",
        lambda current: current - timedelta(days=21),
    )
    monkeypatch.setattr(
        wta_calendar_cache,
        "utc_now",
        lambda: datetime(2026, 8, 19, 16, 0, tzinfo=UTC),
    )
    monkeypatch.setattr(wta_calendar_cache, "utc_timestamp", lambda: "2026-08-19T16:00:00Z")
    monkeypatch.setattr(
        wta_calendar_cache,
        "get_cache_timestamp",
        lambda _path, payload=None: (payload or {}).get("fetchedAt"),
    )
    monkeypatch.setattr(wta_calendar_cache, "set_cache_file_meta", lambda *_args, **_kwargs: None)
    monkeypatch.setattr(wta_calendar_cache, "report_run_issue", lambda *_args, **_kwargs: None)
    monkeypatch.setattr(wta_calendar_cache, "_attempted_without_run_id", False)
    if run_id:
        monkeypatch.setenv("WTARG_RUN_ID", run_id)
    else:
        monkeypatch.delenv("WTARG_RUN_ID", raising=False)
    return cache_file


def test_shared_calendar_is_fetched_once_and_filtered_for_each_consumer(monkeypatch, tmp_path):
    cache_file = _isolate_cache(monkeypatch, tmp_path)
    requests = []
    calendar = [
        _tournament(1, "2026-08-13"),
        _tournament(2, "2026-08-24"),
        _tournament(3, "2026-08-24", level="Grand Slam"),
        _tournament(4, "2026-10-05"),
        _tournament(1150, "2026-10-19"),
    ]
    calendar[-1]["tournamentGroup"]["metadata"] = {"cancelledSeasons": "2026"}
    calendar.append(_tournament(2, "2027-08-23"))

    def fake_get(url, **kwargs):
        requests.append((url, kwargs))
        return FakeResponse({"content": calendar, "last": True})

    monkeypatch.setattr(wta_calendar_cache, "get_with_retry", fake_get)

    results_window = wta_calendar_cache.get_shared_wta_calendar(
        "2026-08-10",
        "2026-08-30",
        exclude_levels={"Grand Slam"},
        component="wta-loader",
    )
    future_window = wta_calendar_cache.get_shared_wta_calendar(
        "2026-08-20",
        "2026-12-31",
        component="wta",
    )
    quiet_window = wta_calendar_cache.get_shared_wta_calendar(
        "2026-09-01",
        "2026-09-14",
        component="wta-loader",
    )
    full_calendar = wta_calendar_cache.get_shared_wta_calendar(component="wta")

    assert [item["tournamentGroup"]["id"] for item in results_window] == [1, 2]
    assert [item["tournamentGroup"]["id"] for item in future_window] == [2, 3, 4]
    assert quiet_window == []
    assert [(item["tournamentGroup"]["id"], item["year"]) for item in full_calendar] == [
        (1, 2026), (2, 2026), (3, 2026), (4, 2026), (2, 2027),
    ]
    assert len(requests) == 1
    assert requests[0][0] == wta_calendar_cache.WTA_CALENDAR_URL
    assert requests[0][1]["params"] == {
        "page": 0,
        "pageSize": 500,
        "excludeLevels": "ITF",
        "from": "2026-07-22",
        "to": "2027-12-31",
    }
    saved = json.loads(cache_file.read_text(encoding="utf-8"))
    assert saved["from"] == "2026-07-22"
    assert saved["to"] == "2027-12-31"
    assert saved["lastAttemptRunId"] == "run-20260819"


def test_fresh_disk_calendar_is_used_before_any_live_request(monkeypatch, tmp_path):
    cache_file = _isolate_cache(monkeypatch, tmp_path)
    payload = {
        "from": "2026-07-22",
        "to": "2027-12-31",
        "fetchedAt": "2026-08-19T15:30:00Z",
        "items": [_tournament(10, "2026-09-07")],
    }
    cache_file.write_text(json.dumps(payload), encoding="utf-8")
    monkeypatch.setattr(
        wta_calendar_cache,
        "get_with_retry",
        lambda *_args, **_kwargs: (_ for _ in ()).throw(AssertionError("fresh calendar was refetched")),
    )

    assert wta_calendar_cache.get_shared_wta_calendar(component="wta") == payload["items"]


def test_native_collector_reuses_covered_cloudflare_calendar_with_original_timestamp(monkeypatch, tmp_path):
    cache_file = _isolate_cache(monkeypatch, tmp_path)
    expected = [_tournament(10, "2026-09-07")]
    cloudflare = {"schema_version": 2, "from": "2026-01-01", "to": "2027-12-31",
                  "fetched_at": "2026-08-19T13:00:00Z", "items": [_tournament(9, "2026-06-07"), *expected]}
    monkeypatch.setattr(wta_calendar_cache, "shared_wta_snapshot", lambda _resource: cloudflare)
    monkeypatch.setattr(wta_calendar_cache, "_fetch_calendar_once", lambda *_args: pytest.fail("WTA was fetched again"))

    assert wta_calendar_cache.get_shared_wta_calendar() == expected
    saved = json.loads(cache_file.read_text(encoding="utf-8"))
    assert expand_wta_calendar_cache(saved)["items"] == expected
    assert saved["fetchedAt"] == cloudflare["fetched_at"]
    assert saved["lastAttemptAt"] == "2026-08-19T16:00:00Z"


def test_managed_calendar_keeps_accepted_data_if_worker_coverage_is_incomplete(monkeypatch, tmp_path):
    cache_file = _isolate_cache(monkeypatch, tmp_path)
    expected = [_tournament(10, "2026-09-07")]
    wta_calendar_cache._save_calendar_payload({"from": "2026-07-01", "to": "2027-12-31", "items": expected})
    monkeypatch.setenv("WTARG_SHARED_CALENDARS_ONLY", "1")
    monkeypatch.setattr(wta_calendar_cache, "shared_wta_snapshot", lambda _resource: {
        "schema_version": 2, "from": "2026-08-19", "to": "2027-12-31", "items": [_tournament(11, "2026-09-07")],
    })
    monkeypatch.setattr(wta_calendar_cache, "_fetch_calendar_once", lambda *_args: pytest.fail("WTA was fetched again"))

    assert wta_calendar_cache.get_shared_wta_calendar(force_refresh=True) == expected
    assert expand_wta_calendar_cache(json.loads(cache_file.read_text(encoding="utf-8")))["items"] == expected


@pytest.mark.parametrize(("fetched_at", "should_refresh"), [
    ("2026-08-13T16:01:00Z", False),
    ("2026-08-13T16:00:00Z", True),
    ("2026-08-11T16:00:00Z", True),
    (None, True),
])
def test_scheduled_publication_refreshes_calendar_before_the_age_limit(
    monkeypatch, tmp_path, fetched_at, should_refresh,
):
    cache_file = _isolate_cache(monkeypatch, tmp_path)
    monkeypatch.setattr(utils, "_CACHE_STATE_FILE", tmp_path / "cache_state.json")
    monkeypatch.setattr(utils, "_CACHE_STATE_CACHE", None)
    monkeypatch.setattr(wta_calendar_cache, "set_cache_file_meta", utils.set_cache_file_meta)
    utils.set_cache_file_meta(cache_file, fetchedAt=fetched_at)
    original = [_tournament(1, "2026-09-07")]
    cache_file.write_text(json.dumps({
        "from": "2026-07-22", "to": "2027-12-31", "fetchedAt": fetched_at or "2026-08-19T13:00:00Z",
        "items": original,
    }), encoding="utf-8")
    replacement = {
        "schema_version": 2, "from": "2026-01-01", "to": "2027-12-31",
        "fetched_at": "2026-08-19T13:00:00Z", "items": [_tournament(2, "2026-09-07")],
    }
    calls = []

    def shared_snapshot(resource):
        calls.append(resource)
        return replacement

    monkeypatch.setattr(wta_calendar_cache, "shared_wta_snapshot", shared_snapshot)
    monkeypatch.setattr(wta_calendar_cache, "_fetch_calendar_once", lambda *_args: pytest.fail("WTA was fetched again"))

    wta_calendar_cache.refresh_wta_calendar_for_publication()

    expected_timestamp = replacement["fetched_at"] if should_refresh else fetched_at
    assert calls == (["calendar"] if should_refresh else [])
    assert utils.get_cache_file_meta(cache_file)["fetchedAt"] == expected_timestamp
    saved = expand_wta_calendar_cache(json.loads(cache_file.read_text(encoding="utf-8")))
    assert saved["items"] == (replacement["items"] if should_refresh else original)


def test_match_recovery_uses_the_accepted_calendar_without_refreshing_it(monkeypatch, tmp_path):
    cache_file = _isolate_cache(monkeypatch, tmp_path)
    event = _tournament(10, "2026-09-07")
    content = json.dumps({"from": "2026-09-01", "to": "2027-12-31", "items": [event]})
    cache_file.write_text(content, encoding="utf-8")
    monkeypatch.setattr(wta_calendar_cache, "shared_wta_snapshot", lambda *_args: pytest.fail("calendar was fetched"))

    assert wta_calendar_cache.get_shared_wta_calendar("2026-09-07", "2026-09-13", cached_only=True) == [event]
    with pytest.raises(DataValidationError, match="does not cover"):
        wta_calendar_cache.get_shared_wta_calendar("2026-08-31", "2026-09-13", cached_only=True)
    assert cache_file.read_text(encoding="utf-8") == content


def test_force_refresh_ignores_fresh_disk_calendar(monkeypatch, tmp_path):
    cache_file = _isolate_cache(monkeypatch, tmp_path)
    payload = {
        "from": "2026-07-22",
        "to": "2027-12-31",
        "fetchedAt": "2026-08-19T15:30:00Z",
        "items": [_tournament(1150, "2026-10-19")],
    }
    cache_file.write_text(json.dumps(payload), encoding="utf-8")
    replacement = [_tournament(1174, "2026-10-26")]
    monkeypatch.setattr(
        wta_calendar_cache,
        "get_with_retry",
        lambda *_args, **_kwargs: FakeResponse({"content": replacement, "last": True}),
    )

    result = wta_calendar_cache.get_shared_wta_calendar(component="wta", force_refresh=True)

    assert [item["tournamentGroup"]["id"] for item in result] == [1174]


def test_single_season_cache_is_refreshed_to_include_next_year(monkeypatch, tmp_path):
    cache_file = _isolate_cache(monkeypatch, tmp_path)
    current = _tournament(1074, "2026-11-02")
    upcoming = _tournament(1074, "2027-11-01")
    cache_file.write_text(
        json.dumps({
            "from": "2026-07-22", "to": "2026-12-31", "fetchedAt": "2026-08-19T15:30:00Z", "items": [current],
        }),
        encoding="utf-8",
    )
    monkeypatch.setattr(
        wta_calendar_cache,
        "get_with_retry",
        lambda *_args, **_kwargs: FakeResponse({"content": [current, upcoming], "last": True}),
    )

    assert wta_calendar_cache.get_shared_wta_calendar(component="wta") == [current, upcoming]
    assert json.loads(cache_file.read_text(encoding="utf-8"))["to"] == "2027-12-31"


def test_shared_calendar_fetches_all_pages_before_saving(monkeypatch, tmp_path):
    cache_file = _isolate_cache(monkeypatch, tmp_path)
    current = _tournament(1074, "2026-11-02")
    upcoming = _tournament(1074, "2027-11-01")
    requests = []

    def paginated_get(_url, **kwargs):
        page = kwargs["params"]["page"]
        requests.append(page)
        return FakeResponse({
            "content": [[current], [upcoming]][page],
            "pageInfo": {"page": page, "pageSize": 1, "numPages": 0, "numEntries": 2},
        })

    monkeypatch.setattr(wta_calendar_cache, "get_with_retry", paginated_get)

    assert wta_calendar_cache.get_shared_wta_calendar(component="wta") == [current, upcoming]
    assert requests == [0, 1]
    assert expand_wta_calendar_cache(json.loads(cache_file.read_text(encoding="utf-8")))["items"] == [current, upcoming]


@pytest.mark.parametrize("second_page", [[], [_tournament(1074, "2027-11-01")]])
def test_incomplete_or_repeated_calendar_page_preserves_previous_cache(monkeypatch, tmp_path, second_page):
    cache_file = _isolate_cache(monkeypatch, tmp_path)
    cached = _tournament(1074, "2026-11-02")
    cache_file.write_text(json.dumps({
        "from": "2026-07-22", "to": "2026-12-31", "fetchedAt": "2026-08-19T12:00:00Z", "items": [cached],
    }), encoding="utf-8")
    responses = iter((
        {"content": [cached], "pageInfo": {"page": 0, "numEntries": 2}},
        {"content": second_page, "pageInfo": {"page": 0, "numEntries": 2}},
    ))
    monkeypatch.setattr(
        wta_calendar_cache, "get_with_retry", lambda *_args, **_kwargs: FakeResponse(next(responses)),
    )

    assert wta_calendar_cache.get_shared_wta_calendar(component="wta") == [cached]
    saved = expand_wta_calendar_cache(json.loads(cache_file.read_text(encoding="utf-8")))
    assert saved["items"] == [cached]
    assert saved["fetchedAt"] == "2026-08-19T12:00:00Z"
    assert saved["to"] == "2026-12-31"


def test_cancelled_season_is_preserved_in_cache_and_filtered():
    miami = _tournament(1169, "2026-11-02", level="WTA 125")
    miami["tournamentGroup"]["metadata"] = {"cancelledSeasons": "2026", "websiteUrl": "unused"}
    earlier_season = _tournament(1169, "2025-11-03", level="WTA 125")
    earlier_season["year"] = 2025
    earlier_season["tournamentGroup"]["metadata"] = {"cancelledSeasons": "2026"}
    active = _tournament(1176, "2026-11-02", level="WTA 125")

    cached = compress_wta_calendar_cache({"items": [miami, earlier_season, active]})
    assert cached["items"][0]["tournamentGroup"]["metadata"] == {"cancelledSeasons": "2026"}
    restored = expand_wta_calendar_cache(cached)["items"]
    result = wta_calendar_cache.filter_wta_calendar(restored, "2025-01-01", "2026-12-31")

    assert [(item["tournamentGroup"]["id"], item["year"]) for item in result] == [(1169, 2025), (1176, 2026)]


def test_shared_range_expands_when_tournament_strength_needs_catch_up(monkeypatch, tmp_path):
    strength_cache = tmp_path / "tstrength_cache.json"
    strength_cache.write_text(
        json.dumps(
            [
                {
                    "year": "2026",
                    "startDate": "2026-06-01",
                    "playerCount": 32,
                }
            ]
        ),
        encoding="utf-8",
    )
    monkeypatch.setattr(wta_calendar_cache, "TSTRENGTH_CACHE_FILE", str(strength_cache))

    assert wta_calendar_cache.canonical_wta_calendar_range(date(2026, 8, 19)) == (
        "2026-05-11",
        "2027-12-31",
    )


def test_failed_calendar_refresh_is_not_retried_by_later_consumers(monkeypatch, tmp_path):
    cache_file = _isolate_cache(monkeypatch, tmp_path)
    requests = []
    issues = []
    monkeypatch.setattr(
        wta_calendar_cache,
        "report_run_issue",
        lambda *args, **kwargs: issues.append(kwargs["severity"]),
    )

    def blocked(*_args, **_kwargs):
        requests.append("attempt")
        raise RuntimeError("HTTP 403")

    monkeypatch.setattr(wta_calendar_cache, "get_with_retry", blocked)

    assert wta_calendar_cache.get_shared_wta_calendar(component="wta-loader") == []
    assert wta_calendar_cache.get_shared_wta_calendar(component="tstrength") == []
    assert requests == ["attempt"]
    assert issues == ["partial"]
    assert json.loads(cache_file.read_text(encoding="utf-8"))["lastAttemptRunId"] == "run-20260819"


def test_wta_module_delegates_calendar_loading_to_shared_cache(monkeypatch):
    calls = []
    expected = [_tournament(20, "2026-09-14")]
    monkeypatch.setattr(wta, "_wta_tournaments_raw", None)
    monkeypatch.setattr(
        wta,
        "get_shared_wta_calendar",
        lambda **kwargs: calls.append(kwargs) or expected,
    )

    assert wta._fetch_wta_tournaments_raw() == expected
    assert wta._fetch_wta_tournaments_raw() == expected
    assert calls == [{"component": "wta"}]


def test_only_shared_module_contains_the_wta_calendar_endpoint():
    root = Path(__file__).resolve().parents[1]
    calendar_literal = '"https://api.wtatennis.com/tennis/tournaments/"'
    consumers = [
        root / "wta.py",
        root / "tstrength.py",
        root / "populate_data" / "wta_load_new.py",
        root / "populate_data" / "tournament_sizes_update.py",
    ]

    assert calendar_literal in (root / "wta_calendar_cache.py").read_text(encoding="utf-8")
    for path in consumers:
        assert calendar_literal not in path.read_text(encoding="utf-8")
