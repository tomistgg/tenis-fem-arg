"""Verify private WTN checkpoint recovery without GitHub, Cloudflare or provider requests."""

import hashlib
import io
import json
import zipfile
from datetime import UTC, datetime
from pathlib import Path

import pytest
import requests
import yaml

from cloudflare import recover_collector_wtn as recovery

NOW = datetime(2026, 11, 14, 12, tzinfo=UTC)
REPOSITORY = "owner/wtarg"
TOKEN = "github-fixture-secret"
PID = "800001234"
OBSERVATION = {"name": "Fixture Player", "wtn": "12.34", "source": "profile",
               "profile_url": f"https://www.itftennis.com/en/players/fixture/{PID}/arg/wt/s/overview/",
               "retrieved_at": "2026-11-12", "observed_on": "2026-11-12"}


class Response(requests.Response):
    def __init__(self, status=200, value=None, *, body=None, headers=None):
        super().__init__()
        self.status_code = status
        self.body = json.dumps(value).encode("utf-8") if body is None else body
        self.headers.update(headers or {})

    def __enter__(self):
        return self

    def __exit__(self, *args):
        return False

    def iter_content(self, size):
        for start in range(0, len(self.body), size):
            yield self.body[start:start + size]


class Session:
    def __init__(self, responses):
        self.responses = iter(responses)
        self.calls = []

    def get(self, url, **kwargs):
        self.calls.append((url, kwargs))
        return next(self.responses)


def artifact(identifier=10, run=101, **changes):
    return {"id": identifier, "name": f"wtarg-cloudflare-report-{run}", "size_in_bytes": 1024,
            "expired": False, "created_at": "2026-11-14T09:00:00Z", "expires_at": "2026-11-20T09:00:00Z",
            "workflow_run": {"id": run, "head_branch": "main", "repository_id": 1, "head_repository_id": 1},
            **changes}


def archive(summary=None, pending=None, *, extras=None):
    output = io.BytesIO()
    with zipfile.ZipFile(output, "w", zipfile.ZIP_DEFLATED) as target:
        target.writestr("cloudflare-latest.json", json.dumps(summary or {
            "status": "failed", "pending_wtn_observations": {PID: OBSERVATION},
            "error": {"private": "do not copy raw diagnostics"},
        }))
        if pending is not None:
            target.writestr("cloudflare-wtn-pending.json", json.dumps({"schemaVersion": 1,
                                                                     "pending_wtn_observations": pending}))
        for name, body in (extras or {}).items():
            target.writestr(name, body)
    return output.getvalue()


def call(session):
    return recovery.recover(REPOSITORY, 999, TOKEN, "main", session=session, now=NOW)


def downloadable(body, items=None):
    record = artifact(digest="sha256:" + hashlib.sha256(body).hexdigest(), size_in_bytes=len(body))
    return Session([Response(value={"total_count": len(items or [record]), "artifacts": items or [record]}),
                    Response(302, headers={"Location": "https://storage.example.test/archive?signature=private"}),
                    Response(body=body)])


def test_first_run_has_an_explicit_empty_recovery_checkpoint():
    session = Session([Response(value={"total_count": 0, "artifacts": []})])
    assert call(session) == {"schemaVersion": 1, "pending_wtn_observations": {}}
    assert len(session.calls) == 1


def test_recovers_only_pending_observations_without_forwarding_auth_or_renewing_dates():
    session = downloadable(archive())
    result = call(session)
    assert result == {"schemaVersion": 1, "pending_wtn_observations": {PID: OBSERVATION}}
    assert "error" not in result
    assert all(options["headers"].get("Authorization") == f"Bearer {TOKEN}" for _, options in session.calls[:2])
    assert "Authorization" not in session.calls[2][1]["headers"]
    assert all(options["allow_redirects"] is False for _, options in session.calls)


def test_durable_pending_map_including_empty_supersedes_an_older_summary():
    assert call(downloadable(archive(pending={}))) == {"schemaVersion": 1, "pending_wtn_observations": {}}
    updated = {**OBSERVATION, "wtn": 11.2, "retrieved_at": "2026-11-13", "observed_on": "2026-11-13"}
    result = call(downloadable(archive(pending={PID: updated})))
    assert result["pending_wtn_observations"] == {PID: updated}


def test_authoritative_pending_checkpoint_does_not_depend_on_unrelated_summary_diagnostics():
    output = io.BytesIO()
    with zipfile.ZipFile(output, "w") as target:
        target.writestr("cloudflare-latest.json", '{"unrelated_private_diagnostic":NaN}')
        target.writestr("cloudflare-wtn-pending.json", json.dumps({"schemaVersion": 1,
                                                                 "pending_wtn_observations": {PID: OBSERVATION}}))
    assert recovery.archive_observations(output.getvalue()) == {PID: OBSERVATION}


@pytest.mark.parametrize("count, last_page_size", [(101, 1), (109, 8)])
def test_latest_artifact_is_selected_across_pages_without_assuming_api_order(count, last_page_size):
    page_one = [artifact()]
    page_one.extend({"id": index, "name": "unrelated"} for index in range(20, 119))
    latest = artifact(200, 200, created_at="2026-11-14T10:00:00Z")
    last_page = [latest]
    last_page.extend({"id": index, "name": "unrelated"} for index in range(201, 200 + last_page_size))
    body = archive()
    latest.update(size_in_bytes=len(body))
    next_link = {"Link": f'<https://api.github.com/repos/{REPOSITORY}/actions/artifacts?page=2>; rel="next"'}
    session = Session([Response(value={"total_count": count, "artifacts": page_one}, headers=next_link),
                       Response(value={"total_count": count, "artifacts": last_page}),
                       Response(302, headers={"Location": "https://storage.example.test/archive"}),
                       Response(body=body)])
    assert call(session)["pending_wtn_observations"] == {PID: OBSERVATION}
    assert session.calls[1][1]["params"]["page"] == 2
    assert session.calls[2][0].endswith("/artifacts/200/zip")


def test_current_expired_foreign_and_diagnostic_artifacts_are_not_recovery_sources():
    foreign = artifact(40, 404)
    foreign["workflow_run"]["head_repository_id"] = 2
    branch = artifact(50, 505)
    branch["workflow_run"]["head_branch"] = "untrusted"
    items = [artifact(11, 999), artifact(12, 202, expired=True), foreign, branch,
             artifact(60, 606, name="wtarg-cloudflare-diagnostic-606")]
    assert call(Session([Response(value={"total_count": len(items), "artifacts": items})])) == {
        "schemaVersion": 1, "pending_wtn_observations": {},
    }


def test_rerun_recovers_the_prior_attempt_of_the_same_workflow_run():
    body = archive()
    previous = artifact(10, 999, name="wtarg-cloudflare-report-999-1", size_in_bytes=len(body))
    current = artifact(11, 999, name="wtarg-cloudflare-report-999-2")
    session = Session([Response(value={"total_count": 2, "artifacts": [current, previous]}),
                       Response(302, headers={"Location": "https://storage.example.test/archive"}),
                       Response(body=body)])
    result = recovery.recover(REPOSITORY, 999, TOKEN, "main", run_attempt=2, session=session, now=NOW)
    assert result["pending_wtn_observations"] == {PID: OBSERVATION}
    assert session.calls[1][0].endswith("/artifacts/10/zip")


@pytest.mark.parametrize("payload", [
    {"total_count": 1001, "artifacts": []},
    {"total_count": 101, "artifacts": [artifact()]},
    {"total_count": 2, "artifacts": [{"id": 10, "name": "unrelated"}]},
    {"total_count": 2, "artifacts": [artifact(), artifact()]},
])
def test_incomplete_repeated_or_oversized_lists_fail_before_archive_download(payload):
    session = Session([Response(value=payload)])
    with pytest.raises(recovery.RecoveryError):
        call(session)
    assert len(session.calls) == 1


def test_bad_latest_checkpoint_is_not_silently_replaced_by_an_older_one(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    body = archive(extras={"../../must-not-exist.json": "secret"})
    assert recovery.archive_observations(body) == {PID: OBSERVATION}
    assert list(tmp_path.iterdir()) == []
    missing = io.BytesIO()
    with zipfile.ZipFile(missing, "w") as target:
        target.writestr("nested/cloudflare-latest.json", "{}")
    with pytest.raises(recovery.RecoveryError, match="checkpoint"):
        call(downloadable(missing.getvalue(), [artifact(), artifact(11, 102)]))


@pytest.mark.parametrize("pending", [[], {"bad-player": OBSERVATION}, {PID: {"token": "secret"}},
                                      {PID: {"wtn": float("nan")}}, {PID: {"name": {"nested": "invalid"}}}])
def test_invalid_pending_fields_are_rejected_instead_of_dropped(pending):
    with pytest.raises((ValueError, recovery.RecoveryError)):
        call(downloadable(archive(pending=pending)))


def test_network_digest_download_and_size_failures_stop_recovery():
    with pytest.raises(recovery.RecoveryError, match="listing failed"):
        call(Session([Response(403)]))
    body = archive()
    bad_hash = downloadable(body)
    bad_hash.responses = iter([Response(value={"total_count": 1, "artifacts": [artifact(digest="sha256:wrong")]}),
                              Response(302, headers={"Location": "https://storage.example.test/archive"}),
                              Response(body=body)])
    with pytest.raises(recovery.RecoveryError, match="checksum"):
        call(bad_hash)
    unsafe = Session([Response(value={"total_count": 1, "artifacts": [artifact()]}),
                      Response(302, headers={"Location": "http://storage.example.test/archive"})])
    with pytest.raises(recovery.RecoveryError, match="unsafe"):
        call(unsafe)
    assert len(unsafe.calls) == 2
    oversized = Session([Response(value={"total_count": 1, "artifacts": [artifact()]}),
                         Response(302, headers={"Location": "https://storage.example.test/archive"}),
                         Response(body=b"x" * (recovery.MAX_ARCHIVE + 1))])
    with pytest.raises(recovery.RecoveryError, match="size limit"):
        call(oversized)


def test_main_failure_does_not_expose_tokens_or_signed_download_urls(monkeypatch, capsys):
    def fail(*args, **kwargs):
        raise requests.RequestException(TOKEN + " https://storage.example.test/?signature=secret")

    monkeypatch.setattr(recovery, "recover", fail)
    monkeypatch.setenv("GITHUB_ACTIONS", "true")
    assert recovery.main() == 1
    message = capsys.readouterr().out
    assert "::error::WTN recovery failed. GitHub artifact recovery request failed (RequestException)." in message
    assert "Provider collection was not started" in message
    assert TOKEN not in message and "signature" not in message


def test_main_atomically_writes_only_the_filtered_recovery_map(tmp_path, monkeypatch, capsys):
    payload = {"schemaVersion": 1, "pending_wtn_observations": {PID: OBSERVATION}}
    monkeypatch.setattr(recovery, "ROOT", tmp_path)
    monkeypatch.setattr(recovery, "recover", lambda *args, **kwargs: payload)
    assert recovery.main() == 0
    target = tmp_path / ".run_state/cloudflare-recovery.json"
    assert json.loads(target.read_text(encoding="utf-8")) == payload
    assert [path.name for path in target.parent.iterdir()] == ["cloudflare-recovery.json"]
    assert "Fixture Player" not in capsys.readouterr().out


def test_zip_duplicate_or_oversized_selected_checkpoints_are_rejected():
    output = io.BytesIO()
    with zipfile.ZipFile(output, "w", zipfile.ZIP_DEFLATED) as target:
        target.writestr("cloudflare-latest.json", "x" * (recovery.MAX_JSON + 1))
    with pytest.raises(recovery.RecoveryError, match="unsafe checkpoint"):
        recovery.archive_observations(output.getvalue())
    with pytest.warns(UserWarning, match="Duplicate name"):
        output = io.BytesIO()
        with zipfile.ZipFile(output, "w") as target:
            target.writestr("cloudflare-latest.json", "{}")
            target.writestr("cloudflare-latest.json", "{}")
    with pytest.raises(recovery.RecoveryError, match="duplicate checkpoint"):
        recovery.archive_observations(output.getvalue())


def outcome_script():
    path = Path(__file__).resolve().parents[1] / ".github/workflows/cloudflare-collector.yml"
    workflow = yaml.load(path.read_text(encoding="utf-8"), Loader=yaml.BaseLoader)
    step = next(step for step in workflow["jobs"]["collect"]["steps"] if step.get("id") == "outcome")
    return step["run"].split("python - <<'PY'\n", 1)[1].rsplit("\nPY", 1)[0]


def test_workflow_carries_pending_after_runner_kill_and_does_not_mask_failed_recovery(tmp_path, monkeypatch, capsys):
    monkeypatch.chdir(tmp_path)
    monkeypatch.setenv("GITHUB_OUTPUT", str(tmp_path / "output"))
    monkeypatch.setenv("GITHUB_RUN_ID", "999")
    monkeypatch.setenv("GITHUB_RUN_ATTEMPT", "2")
    monkeypatch.setenv("RECOVERY_OUTCOME", "success")
    monkeypatch.setenv("COLLECTION_OUTCOME", "failure")
    checkpoint = {"schemaVersion": 1, "pending_wtn_observations": {PID: OBSERVATION}}
    (tmp_path / ".run_state").mkdir()
    (tmp_path / ".run_state/cloudflare-recovery.json").write_text(json.dumps(checkpoint), encoding="utf-8")
    (tmp_path / ".run_state/cloudflare-wtn-pending.json").write_text(json.dumps(checkpoint), encoding="utf-8")
    exec(compile(outcome_script(), "collector outcome", "exec"), {})
    assert "::error::The failed collector step did not produce a finished report." in capsys.readouterr().out
    private = tmp_path / ".run_snapshot/cloudflare-collector-report"
    summary = json.loads((private / "cloudflare-latest.json").read_text(encoding="utf-8"))
    assert summary["pending_wtn_observations"] == {PID: OBSERVATION}
    assert set(path.name for path in private.iterdir()) == {
        "cloudflare-latest.json", "cloudflare-wtn-pending.json", "email_report.md",
    }
    assert "artifact_name=wtarg-cloudflare-report-999-2\n" in (tmp_path / "output").read_text(encoding="utf-8")
    monkeypatch.setenv("RECOVERY_OUTCOME", "failure")
    monkeypatch.setenv("COLLECTION_OUTCOME", "skipped")
    with pytest.raises(SystemExit):
        exec(compile(outcome_script(), "collector outcome", "exec"), {})
    assert "artifact_name=wtarg-cloudflare-diagnostic-999-2\n" in (tmp_path / "output").read_text(encoding="utf-8")
    assert "The WTN recovery step failed" in (private / "cloudflare-latest.json").read_text(encoding="utf-8")


@pytest.mark.parametrize("status,notification_needed,expected", [
    ("degraded", False, False), ("degraded", True, True), ("degraded", None, True), ("failed", False, True),
])
def test_workflow_respects_confirmed_alerts_but_always_reports_failed_runs(
    tmp_path, monkeypatch, status, notification_needed, expected,
):
    monkeypatch.chdir(tmp_path)
    monkeypatch.setenv("GITHUB_OUTPUT", str(tmp_path / "output"))
    monkeypatch.setenv("GITHUB_RUN_ID", "999")
    monkeypatch.setenv("RECOVERY_OUTCOME", "success")
    monkeypatch.setenv("COLLECTION_OUTCOME", "success")
    state = tmp_path / ".run_state"
    state.mkdir()
    (state / "cloudflare-recovery.json").write_text(
        json.dumps({"schemaVersion": 1, "pending_wtn_observations": {}}), encoding="utf-8",
    )
    summary = {"status": status, "finished_at": "2026-11-14T12:00:00Z", "published": status == "degraded"}
    if notification_needed is not None:
        summary["notification_needed"] = notification_needed
    (state / "cloudflare-latest.json").write_text(json.dumps(summary), encoding="utf-8")
    exec(compile(outcome_script(), "collector outcome", "exec"), {})
    assert f"notification_needed={str(expected).lower()}\n" in (tmp_path / "output").read_text(encoding="utf-8")


def test_website_only_report_does_not_supersede_the_wtn_checkpoint(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    monkeypatch.setenv("GITHUB_OUTPUT", str(tmp_path / "output"))
    monkeypatch.setenv("GITHUB_RUN_ID", "999")
    monkeypatch.setenv("REPAIR_ITF_ENTRIES", "website")
    monkeypatch.setenv("RECOVERY_OUTCOME", "skipped")
    monkeypatch.setenv("COLLECTION_OUTCOME", "success")
    summary = {"status": "success", "finished_at": "2026-11-14T12:00:00Z", "published": True}
    (tmp_path / ".run_state").mkdir()
    (tmp_path / ".run_state/cloudflare-latest.json").write_text(json.dumps(summary), encoding="utf-8")

    exec(compile(outcome_script(), "collector outcome", "exec"), {})

    private = tmp_path / ".run_snapshot/cloudflare-collector-report"
    assert json.loads((private / "cloudflare-latest.json").read_text(encoding="utf-8")) == summary
    assert not (private / "cloudflare-wtn-pending.json").exists()
    assert "artifact_name=wtarg-cloudflare-diagnostic-999-" in (tmp_path / "output").read_text(encoding="utf-8")
