import json
import sys
from datetime import date

import pytest

import generate_run_report
import main_draw_wtn
import time_utils
from itf_wtn import refresh_draw_wtn
from run_state import finalize_run_state, initialize_run_state, run_madrid_date
from time_utils import parse_utc_timestamp


@pytest.mark.parametrize(
    ("started_at", "expected"),
    [
        ("2026-11-15T22:55:00Z", date(2026, 11, 15)),
        ("2026-11-15T23:05:00Z", date(2026, 11, 16)),
        ("2026-07-19T22:05:00Z", date(2026, 7, 20)),
    ],
)
def test_run_date_uses_madrid_at_start_including_daylight_saving_time(started_at, expected):
    assert run_madrid_date({"started_at": started_at}) == expected


def test_run_date_without_transaction_uses_current_madrid_date(monkeypatch):
    monkeypatch.delenv("WTARG_RUN_STATUS_PATH", raising=False)
    monkeypatch.setattr(time_utils, "utc_now", lambda: parse_utc_timestamp("2026-11-15T23:05:00Z"))
    assert run_madrid_date() == date(2026, 11, 16)
    assert run_madrid_date({}) == date(2026, 11, 16)


@pytest.mark.parametrize("report_path", ["cli", "cloudflare"])
def test_wtn_refresh_gm_and_email_keep_sunday_date_after_midnight(tmp_path, monkeypatch, report_path):
    now = parse_utc_timestamp("2026-11-15T22:55:00Z")
    monkeypatch.setattr(time_utils, "utc_now", lambda: now)
    status_path = tmp_path / "run.json"
    initialize_run_state(status_path, "midnight", tmp_path)
    monkeypatch.setenv("WTARG_RUN_STATUS_PATH", str(status_path))
    run_day = run_madrid_date()
    before = tmp_path / "before"
    after = tmp_path / "data"
    before.mkdir()
    after.mkdir()
    due, newly_due, doubles_only = [
        {"pos": i, "name": name, "country": "USA", "itf_id": f"80000000{i}"}
        for i, name in enumerate(("Already Due", "Newly Eligible", "Doubles Only"), 1)
    ]
    history = {
        "w-itf-prior": {"startDate": "2026-11-02", "endDate": "2026-11-08", "draws": {
            "MDS": {"players": [due]}, "MDD": {"players": [doubles_only]},
        }},
        "w-itf-last": {"startDate": "2026-11-09", "endDate": "2026-11-15", "draws": {
            "MDS": {"players": [newly_due]},
        }},
    }
    draw = {"name": "W15 Example", "startDate": "2026-11-16", "endDate": "2026-11-22", "draws": {
        "MDS": {"draw_size": 2, "players": [dict(due), dict(newly_due)]},
    }}
    key = "w-itf-next"
    cache_path = after / "itf_wtn_cache.json"
    cache_path.write_text(json.dumps({
        newly_due["itf_id"]: {"wtn": 16, "source": "profile", "retrieved_at": "2026-10-25"},
    }), encoding="utf-8")
    archive_path = after / "main_draw_wtn_gm.json"
    errors_path = after / "main_draw_wtn_errors.json"
    fetched = []

    def fetch(url):
        nonlocal now
        fetched.append(url)
        now = parse_utc_timestamp("2026-11-15T23:02:00Z")
        return 'var props = {"wtnSingles": 9};'

    refresh_draw_wtn(
        None, {}, cache_path, main_draws=[(key, draw)], today=run_day,
        require_previous_week_draw=True, recent_draws=history.items(), fetch_source=fetch,
    )
    assert len(fetched) == 2 and "/800000001/" in fetched[0] and "/800000002/" in fetched[1]
    profiles = json.loads(cache_path.read_text(encoding="utf-8"))
    assert profiles[newly_due["itf_id"]]["retrieved_at"] == "2026-11-15"
    assert time_utils.madrid_today() == date(2026, 11, 16)
    archive = main_draw_wtn.refresh_main_draw_wtn(
        [(key, draw)], archive_path, cache_path, errors_path, today=run_day, recent_draws=history.items(),
    )
    assert archive[key]["observedOn"] == "2026-11-15"
    assert archive[key]["wtnPlayerCount"] == 2
    assert archive[key]["wtn_gm"] == 9
    assert json.loads(errors_path.read_text(encoding="utf-8")) == []
    entries = {"https://wta.example/current": [{**newly_due, "wtn": "-", "type": "MAIN"}]}
    for directory in (before, after):
        (directory / "entry_lists_cache.json").write_text(json.dumps(entries), encoding="utf-8")
    (after / "wtn_singles_draw_history.json").write_text(json.dumps(history), encoding="utf-8")
    state = finalize_run_state(status_path, "success")
    email_path = tmp_path / "email.md"
    if report_path == "cli":
        monkeypatch.setattr(sys, "argv", [
            "generate_run_report.py", "--before", str(before), "--after", str(after),
            "--run-status", str(status_path), "--output", str(tmp_path / "report.md"),
            "--email-output", str(email_path),
        ])
        generate_run_report.main()
    else:
        from cloudflare import collector_runner

        monkeypatch.setattr(collector_runner, "EMAIL", email_path)
        monkeypatch.setattr(collector_runner, "SUMMARY", tmp_path / "summary.json")
        summary = {"status": "success", "run_status": state, "work_dir": str(tmp_path)}
        collector_runner.write_private_report(summary)
        assert "report_warning" not in summary
    assert "Singles Players Missing Current WTN" not in email_path.read_text(encoding="utf-8")

    refresh_draw_wtn(
        None, {}, cache_path, main_draws=[(key, draw)], today=run_madrid_date({}),
        require_previous_week_draw=True, recent_draws=history.items(), fetch_source=fetch,
    )
    assert len(fetched) == 2
