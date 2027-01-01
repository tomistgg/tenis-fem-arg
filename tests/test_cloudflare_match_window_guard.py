"""A stale saved checkpoint cannot silently skip the native loaders' lookback windows."""

from datetime import date, datetime
from pathlib import Path
from subprocess import TimeoutExpired
from unittest.mock import Mock

import pytest

import main
from cloudflare import collector_runner as runner
from cloudflare import wtn_recovery as wtn
from cloudflare.collector_client import CollectorError
from cloudflare.tournament_result_retries import RETRIES_ENV


def clock(monkeypatch, value):
    monkeypatch.setattr(runner, "utc_now", lambda: datetime.fromisoformat(value))


def test_new_year_poll_waits_for_both_calendars_before_claiming(monkeypatch, tmp_path):
    clock(monkeypatch, "2026-12-31T23:15:00+00:00")
    monkeypatch.setenv("WTARG_COLLECTOR_ENABLED", "1")
    for name in ("SUMMARY", "PENDING", "EMAIL"):
        monkeypatch.setattr(runner, name, tmp_path / name)
    monkeypatch.setattr(runner, "source_revision", lambda: "a" * 40)
    monkeypatch.setattr(runner, "verify_source_head", Mock())
    cleanup = Mock(return_value={})
    monkeypatch.setattr(runner, "cleanup", cleanup)
    client = Mock()
    client.claim.return_value = {"jobId": None}
    coverage = {"/data/wta-calendar": "2027-12-31", "/wtarg/v1/itf-calendar": "2027-12-31"}
    client.call.side_effect = lambda method, path, **kwargs: {"snapshot": {"to": coverage[path]}}

    for waiting, refreshed in ((["WTA", "ITF"], "/data/wta-calendar"), (["ITF"], "/wtarg/v1/itf-calendar")):
        result = runner.collect(client=client, scheduled_itf_job="auto")
        assert result["status"] == "skipped" and result["pending_calendar_refresh"] == waiting
        assert not result["notification_needed"]
        client.claim.assert_not_called()
        cleanup.assert_not_called()
        coverage[refreshed] = "2028-12-31"

    runner.collect(client=client, scheduled_itf_job="auto")
    client.claim.assert_called_once_with()
    assert not runner.pending_new_year_calendars(client, date(2027, 1, 2))
    assert client.call.call_count == 6


@pytest.mark.parametrize("verified_year,expected", [(2026, 1), (2027, 0)])
def test_scoped_job_imports_new_calendar_only_when_coverage_year_changed(monkeypatch, verified_year, expected):
    monkeypatch.setenv("WTARG_SHARED_CALENDARS_ONLY", "1")
    monkeypatch.setenv("WTARG_ITF_CALENDAR_MODE", "")
    monkeypatch.setattr(main.sys, "argv", ["main.py", "--scheduled-itf-job", "details"])
    monkeypatch.setattr(main, "run_madrid_date", lambda: date(2027, 1, 1))
    monkeypatch.setattr(main, "get_cache_file_meta", lambda path: {"year": verified_year})
    refresh = Mock()
    monkeypatch.setattr(main, "refresh_cloudflare_itf_calendar", refresh)
    job = Mock()
    monkeypatch.setattr(main, "_run_scheduled_itf_job", job)
    main.main()
    assert refresh.call_count == expected
    job.assert_called_once_with("details")


@pytest.mark.parametrize("now,since,wta_start,itf_start,catchup", [
    ("2026-11-18T11:00:00+00:00", "2026-11-18T09:00:00Z", "2026-11-09", "2026-11-16", False),
    ("2026-12-09T06:44:15+00:00", "2026-12-03T07:37:29Z", "2026-11-30", "2026-11-30", True),
    ("2026-11-16T01:00:00+00:00", "2026-11-15T23:00:00+01:00", "2026-11-09", "2026-11-09", False),
    ("2026-11-17T11:00:00+00:00", "2026-11-15T11:00:00Z", "2026-11-09", "2026-11-09", False),
    ("2027-01-01T11:00:00+00:00", "2026-12-31T22:00:00Z", "2026-12-21", "2026-12-28", False),
    # UTC Sunday is already Madrid Monday; preserve the existing Monday rollover.
    ("2026-11-15T23:15:00+00:00", "2026-11-15T21:15:00Z", "2026-11-09", "2026-11-09", False),
])
def test_guard_keeps_the_required_week_in_scope(monkeypatch, now, since, wta_start, itf_start, catchup):
    clock(monkeypatch, now)
    result = runner.match_history_window({"matchHistorySince": since})
    assert result["since"] == since
    assert result["wtaWindowStart"] == wta_start and result["itfWindowStart"] == itf_start
    assert result["itfCatchup"] == catchup


def test_catchup_runs_both_match_loaders_without_full_collection(monkeypatch):
    monkeypatch.setenv("WTARG_WTA_HISTORY_MANAGED", "1")
    monkeypatch.setenv("WTARG_ITF_MATCH_HISTORY_START", "2026-11-30")
    calls = []

    def run(command, *, env, **kwargs):
        target = command[2] if command[1] == "-m" else Path(command[1]).name
        calls.append((target, env["WTARG_ITF_MATCH_HISTORY_START"], env.get("WTARG_WTA_MATCH_CALENDAR_SAVED")))

    monkeypatch.setattr(main.subprocess, "run", run)
    main._run_scheduled_itf_job("history")
    assert calls == [
        ("wta_calendar_cache", "2026-11-30", None),
        ("itf_load_new.py", "2026-11-30", None),
        ("wta_load_new.py", "2026-11-30", "1"),
    ]


def test_managed_wta_history_retries_only_the_saved_tournaments(monkeypatch, tmp_path):
    retries = tmp_path / "retries.json"
    retries.write_text("{}", encoding="utf-8")
    monkeypatch.setenv(RETRIES_ENV, str(retries))
    monkeypatch.setenv("WTARG_WTA_HISTORY_MANAGED", "1")
    monkeypatch.setenv("WTARG_BJKC_SOURCE_ENABLED", "true")
    monkeypatch.setattr(main, "HOURLY_PREFLIGHT_SCRIPTS", (("WTA loader", "wta_load_new.py"),))
    calls = []
    monkeypatch.setattr(main.subprocess, "run", lambda command, *, env, **_kwargs: calls.append(
        (command[1], env.get("WTARG_WTA_RESULTS_RETRY_ONLY")),
    ))
    main._run_hourly_preflight(scheduled_itf=True)
    assert calls == []
    runner._atomic_json(retries, {"wta": {"1166/2026": {
        "startDate": "2026-10-19", "endDate": "2026-10-25", "title": "Saved Event",
        "country": "ARG", "level": "WTA 125", "surface": "Clay", "inOutdoor": "Outdoor",
    }}})
    main._run_hourly_preflight(scheduled_itf=True)
    assert calls == [("wta_load_new.py", "1")]


def test_draw_size_preflight_timeout_leaves_the_other_steps_running(monkeypatch, tmp_path):
    monkeypatch.delenv("WTARG_DRAW_SIZES_FROM_CLOUDFLARE", raising=False)
    monkeypatch.setenv("WTARG_PREFLIGHT_TIMEOUT_SECONDS", "1500")
    monkeypatch.setattr(main, "DATA_DIR", str(tmp_path))
    monkeypatch.setattr(main, "run_madrid_date", lambda: date(2026, 12, 14))
    monkeypatch.setattr(main, "HOURLY_PREFLIGHT_SCRIPTS", (
        ("draw sizes updater", "tournament_sizes_update.py"), ("another updater", "other_update.py"),
    ))
    calls = []
    issues = []
    saved = tmp_path / "tournament_draw_sizes.json"
    saved.write_text("[]", encoding="utf-8")
    unfinished = tmp_path / ".tournament_draw_sizes.json.interrupted.tmp"
    unrelated = tmp_path / ".existing.tmp"
    unrelated.touch()

    def run(command, *, env, timeout, **_kwargs):
        calls.append((command[1], timeout))
        if command[1] == "tournament_sizes_update.py":
            assert 0 < int(env["WTARG_DRAW_SIZE_LOOKUP_SECONDS"]) < timeout
            unfinished.write_text("[", encoding="utf-8")
            raise TimeoutExpired(command, timeout)

    monkeypatch.setattr(main.subprocess, "run", run)
    monkeypatch.setattr(main, "report_run_issue", lambda *args, **kwargs: issues.append((*args, kwargs["severity"])))

    main._run_hourly_preflight(scheduled_itf=True)

    assert calls == [("tournament_sizes_update.py", 300), ("other_update.py", 1500)]
    assert len(issues) == 1
    component, operation, error, severity = issues[0]
    assert (component, operation) == ("draw-sizes", "refresh draw sizes")
    assert severity == "notice"
    assert isinstance(error, TimeoutExpired)
    assert saved.read_text(encoding="utf-8") == "[]"
    assert unrelated.exists()
    assert not unfinished.exists()


@pytest.mark.parametrize("now,since", [
    ("2026-11-18T11:00:00+00:00", "2026-11-08T11:00:00Z"),
    ("2026-11-16T01:00:00+00:00", "2026-11-08T11:00:00Z"),
    ("2027-01-01T11:00:00+00:00", "2026-12-20T11:00:00Z"),
])
def test_guard_refuses_gaps_outside_either_native_window(monkeypatch, now, since):
    clock(monkeypatch, now)
    with pytest.raises(CollectorError, match="historical recovery"):
        runner.match_history_window({"matchHistorySince": since})


@pytest.mark.parametrize("source", [
    {}, {"matchHistorySince": None}, {"matchHistorySince": 123},
    {"matchHistorySince": "2026-11-18"}, {"matchHistorySince": "2026-11-18T10:00:00"},
    {"matchHistorySince": "invalid"}, {"matchHistorySince": "2026-11-19T10:00:00Z"},
    # A freshly copied snapshot is not evidence of provider collection.
    {"capturedAt": "2026-11-18T10:59:00Z"},
])
def test_missing_invalid_or_future_boundary_never_uses_snapshot_capture(monkeypatch, source):
    clock(monkeypatch, "2026-11-18T11:00:00+00:00")
    with pytest.raises(CollectorError, match="boundary"):
        runner.match_history_window(source)


def test_success_advances_to_native_start_while_degraded_retains_unfinished_boundary(monkeypatch):
    clock(monkeypatch, "2026-11-18T11:00:00+00:00")
    source = {"matchHistorySince": "2026-11-17T10:00:00Z"}
    state = {"status": "success", "started_at": "2026-11-18T09:00:00Z",
             "finished_at": "2026-11-18T10:59:00Z"}
    assert runner.next_match_history_since(source, state) == state["started_at"]
    assert runner.next_match_history_since(source, {**state, "status": "degraded"}) == source["matchHistorySince"]


def test_independent_collection_warnings_do_not_hold_back_completed_match_history(monkeypatch):
    clock(monkeypatch, "2026-12-07T10:00:00+00:00")
    source = {"matchHistorySince": "2026-12-03T07:37:29Z"}
    warnings = [
        {"component": "draw-sizes", "operation": "refresh draw sizes", "severity": "degraded"},
        {"component": "itf-wtn", "operation": "refresh active singles draw WTNs", "severity": "degraded"},
        {"component": "main-draw-wtn", "operation": "calculate main-draw GMs", "severity": "degraded"},
        {"component": "bjkc-tie", "operation": "HTTP GET", "severity": "degraded"},
    ]
    state = {"status": "degraded", "started_at": "2026-12-07T09:00:00Z", "issues": warnings}
    boundary = runner.next_match_history_since(source, state)
    assert boundary == state["started_at"]
    clock(monkeypatch, "2026-12-09T10:00:00+00:00")
    assert runner.match_history_window({"matchHistorySince": boundary})["itfWindowStart"] == "2026-12-07"

    match_issue = {"component": "itf-loader", "operation": "fetch drawsheet", "severity": "degraded",
                   "context": {"tournament_id": "123"}}
    unresolved = {**state, "issues": [*warnings, match_issue]}
    assert runner.next_match_history_since(source, unresolved) == source["matchHistorySince"]
    tracked = {"itf": {"w-itf-arg-2026-001": {"tournamentId": "123"}}}
    assert runner.next_match_history_since(source, unresolved, tracked) == state["started_at"]
    assert runner.next_match_history_since(source, {**state, "status": "partial"}) == source["matchHistorySince"]


@pytest.mark.parametrize("started", [None, 123, "invalid", "2026-11-18T09:00:00",
                                      "2026-11-17T09:00:00Z", "2026-11-18T12:00:00Z"])
def test_success_cannot_advance_from_missing_naive_backwards_or_future_start(monkeypatch, started):
    clock(monkeypatch, "2026-11-18T11:00:00+00:00")
    with pytest.raises(CollectorError, match="valid match-history start"):
        runner.next_match_history_since({"matchHistorySince": "2026-11-17T10:00:00Z"},
                                        {"status": "success", "started_at": started})


def test_stale_runner_stops_before_provider_work_and_retains_pending_singles_wtn(tmp_path, monkeypatch):
    clock(monkeypatch, "2026-11-18T11:00:00+00:00")
    monkeypatch.setenv("WTARG_COLLECTOR_ENABLED", "1")
    for name, path in (("WORK_ROOT", tmp_path / "runs"), ("PENDING", tmp_path / "pending.json"),
                       ("SUMMARY", tmp_path / "summary.json"), ("EMAIL", tmp_path / "email.md")):
        monkeypatch.setattr(runner, name, path)
    monkeypatch.setattr(runner, "source_revision", lambda: "a" * 40)
    monkeypatch.setattr(runner, "validate_manifest", lambda source: source)
    monkeypatch.setattr(runner, "write_private_report", lambda summary, client=None: None)

    def forbidden(*args, **kwargs):
        raise AssertionError("Stale history must stop before provider or profile recovery work")

    for name in ("unpack_sources", "independent_profiles", "restore_verified_profiles"):
        monkeypatch.setattr(runner, name, forbidden)
    observation = {"name": "Example", "country": "ARG", "wtn": "11.2", "source": "profile",
                   "profile_url": "https://www.itftennis.com/en/players/example/800123/arg/wt/s/overview/",
                   "retrieved_at": "2026-11-17"}
    wtn.save_pending(runner.PENDING, {"800123": observation})
    expected_pending = wtn.merge_observations({"800123": observation})
    source = {"sourceVersion": "b" * 64, "matchHistorySince": "2026-11-08T11:00:00Z"}

    class Client:
        origin = "http://127.0.0.1:8766"

        def __init__(self):
            self.calls = []

        def claim(self):
            return {"jobId": "job", "baseSourceVersion": source["sourceVersion"]}

        def heartbeat(self, *args):
            return {}

        def call(self, method, path, body=None, **kwargs):
            self.calls.append((method, path))
            if path == "/gc":
                return {"complete": True, "continuation": False, "deleted": 0}
            if path == "/storage":
                return {"databaseBytes": 1000, "limitBytes": 400000000,
                        "recoveryReserveBytes": 33554432, "availableBytes": 366444568}
            if path == "/source":
                return {"manifest": source}
            if path == "/wtn":
                raise CollectorError("Private recovery is temporarily unavailable", status=503)
            if path == "/finish":
                return {"needsRollback": False}
            raise AssertionError(f"Unexpected mutation after stale gap: {method} {path}")

    client = Client()
    result = runner.collect(client=client, pipeline=forbidden)
    assert not result["published"] and result["status"] == "failed"
    assert "historical recovery" in result["error"]
    assert source["matchHistorySince"] == "2026-11-08T11:00:00Z"
    assert result["pending_wtn_observations"] == wtn.load_pending(runner.PENDING) == expected_pending
    assert all(path not in {"/delta", "/preflight", "/stage", "/part", "/commit"} for _, path in client.calls)
