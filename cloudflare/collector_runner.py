"""Run the existing transactional collectors in isolation and publish fenced Cloudflare updates."""

from __future__ import annotations

import argparse
import os
import re
import shutil
import signal
import subprocess
import sys
import time
import uuid
from contextlib import suppress
from datetime import date, timedelta
from pathlib import Path

from cloudflare.assess_import import ROOT, fingerprints, json_text, read_json
from cloudflare.collector_client import (
    CollectorClient,
    CollectorError,
    Heartbeat,
    fetch_source_blob,
    log_workflow_error,
)
from cloudflare.collector_delta import (
    DeltaBudgetExceeded,
    changed_tournament_keys,
    migrate_legacy_entry_keys,
    new_tournament_source_keys,
    normalized_model,
    runtime_ranking_archives,
    stabilize_entry_keys,
    summarize_itf_entry_lists,
    write_delta_plan,
)
from cloudflare.itf_history_reconciliation import (
    ITF_GAP_PLAN,
    ITF_GAP_PLAN_ENV,
    accepted_itf_matches,
    reconcile_itf_history,
    verify_itf_history_append,
)
from cloudflare.itf_request_audit import install_itf_http_audit
from cloudflare.prepare_read_release import digest, encoded, resources_from_site, text_parts
from cloudflare.ranking_assets import build_ranking_assets, publish_ranking_assets
from cloudflare.source_checkpoint import (
    checkpoint_sources,
    overlay_authored,
    retire_sources,
    unpack_sources,
    validate_manifest,
)
from cloudflare.tournament_history import reconcile_tournament_history, restore_tournament_source_baselines
from cloudflare.tournament_result_retries import (
    RETRIES_CHECKPOINT_KEY,
    RETRIES_ENV,
    RETRIES_FILENAME,
    load_result_retries,
    validate_result_retries,
)
from cloudflare.wtn_recovery import load_pending, merge_observations, observation_date, save_pending, upload_pending
from run_state import _atomic_json, run_madrid_date
from time_utils import MADRID, itf_match_window, parse_utc_timestamp, utc_now

SUMMARY = ROOT / ".run_state/cloudflare-latest.json"
PENDING = ROOT / ".run_state/cloudflare-wtn-pending.json"
EMAIL = ROOT / ".run_snapshot/cloudflare_email_report.md"
WORK_ROOT = ROOT / "cloudflare/.local/collector-runs"
WTA_DRAW_SOURCE_LINE = re.compile(
    r"WTA draw source (\d{1,10}/\d{4}) (\d{4}-\d{2}-\d{2}) (MDS|QS|MDD) (cloudflare|pdf|matches) "
    r"(\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}\+00:00)(?: (draws|draw-size|wtn-roster))?$"
)
INDEPENDENT_COLLECTION_WARNINGS = (
    ("draw-sizes", "refresh draw sizes"),
    ("draw-sizes-wta-matches", "HTTP GET"),
    ("draw-sizes-wta-matches", "read qualifying matches"),
    ("itf-tournament-ids", "HTTP GET"),
    ("itf-tournament-ids", "fetch tournament ID"),
    ("itf", "fetch tournament event filters"),
    ("itf", "parse tournament event filters"),
    ("wta-tournament-results", "HTTP GET"),
    ("wta-tournament-results", "read completed matches"),
    ("itf-wtn", "refresh active singles draw WTNs"),
    ("main-draw-wtn", "calculate main-draw GMs"),
    ("bjkc-series", "HTTP GET"),
    ("bjkc-series", "parse series"),
    ("bjkc-tie", "HTTP GET"),
    ("bjkc-tie", "parse tie"),
)


def timestamp() -> str:
    return utc_now().isoformat()


def read_tournament_source_baselines(client: CollectorClient, before: Path, after: Path) -> list[tuple[dict, dict]]:
    # Permanent aliases can outlive the source checkpoint and later reappear.
    keys = new_tournament_source_keys(before, after)
    baselines = {}
    for offset in range(0, len(keys), 32):
        requested = keys[offset:offset + 32]
        result = client.call("POST", "/tournament-source-baselines", {"keys": requested})
        rows, tournaments = result.get("rows"), result.get("tournaments")
        if (not isinstance(rows, list) or not isinstance(tournaments, list)
                or any(not isinstance(row, dict) or not isinstance(row.get("tournament_key"), str)
                       for row in tournaments)):
            raise CollectorError("The Worker returned invalid tournament source baselines.")
        owners = {row["tournament_key"]: row for row in tournaments}
        for row in rows:
            if not isinstance(row, dict) or not isinstance(row.get("tournament_key"), str):
                raise CollectorError("The Worker returned an invalid tournament source row.")
            key = row.get("source"), row.get("source_event_key")
            owner = owners.get(row.get("tournament_key"))
            if key not in requested or key in baselines or owner is None:
                raise CollectorError("The Worker returned an unexpected tournament source row.")
            baselines[key] = (row, owner)
    return list(baselines.values())


def read_tournament_baselines(client: CollectorClient, before: Path, after: Path) -> dict[str, dict | None]:
    keys = changed_tournament_keys(before, after)
    baselines: dict[str, dict | None] = dict.fromkeys(keys)
    for offset in range(0, len(keys), 32):
        requested = keys[offset:offset + 32]
        result = client.call("POST", "/tournament-source-baselines", {"tournamentKeys": requested})
        rows = result.get("tournaments")
        if not isinstance(rows, list):
            raise CollectorError("The Worker returned invalid tournament baselines.")
        for row in rows:
            key = row.get("tournament_key") if isinstance(row, dict) else None
            if not isinstance(key, str) or key not in requested or baselines[key] is not None:
                raise CollectorError("The Worker returned an unexpected tournament baseline.")
            baselines[key] = row
    return baselines


def match_history_window(source: dict) -> dict:
    """Refuse known stale gaps; native lookback windows are not completeness certificates."""
    since_text = source.get("matchHistorySince")
    try:
        if not isinstance(since_text, str):
            raise ValueError("missing history boundary")
        since = parse_utc_timestamp(since_text)
    except (TypeError, ValueError):
        raise CollectorError(
            "The saved checkpoint needs a verified match-history boundary before collection."
        ) from None
    now = utc_now()
    if since > now:
        raise CollectorError("The saved match-history boundary is in the future; collection was stopped.")
    today = now.astimezone(MADRID).date()
    monday = today - timedelta(days=today.weekday())
    since_day = since.astimezone(MADRID).date()
    since_monday = since_day - timedelta(days=since_day.weekday())
    wta_start = monday - timedelta(days=7)
    if since_monday < wta_start:
        raise CollectorError(
            "The saved checkpoint has a match-history gap outside the native WTA/ITF windows; "
            "reviewed historical recovery is required before collection."
        )
    normal_itf_start, _ = itf_match_window(today)
    itf_start, _ = itf_match_window(today, since_monday)
    return {"since": since_text, "sinceMonday": since_monday.isoformat(), "wtaWindowStart": wta_start.isoformat(),
            "itfWindowStart": itf_start.isoformat(), "itfCatchup": itf_start < normal_itf_start}


def next_match_history_since(source: dict, state: dict, result_retries: dict | None = None) -> str:
    """Keep unresolved match collection in scope and advance only to a validated run's start."""
    previous = source["matchHistorySince"]
    if state["status"] != "success":
        issues = state.get("issues")
        retry_itf_ids = {
            event["tournamentId"] for event in (result_retries or {}).get("itf", {}).values() if event["tournamentId"]
        }
        if state["status"] != "degraded" or not isinstance(issues, list) or not issues or any(
            not isinstance(issue, dict)
            or issue.get("severity") != "degraded"
            or (
                (issue.get("component"), issue.get("operation")) not in INDEPENDENT_COLLECTION_WARNINGS
                and not (issue.get("component") == "itf-loader"
                         and issue.get("operation") in {"fetch drawsheet", "fetch drawsheet via HTTP"}
                         and (issue.get("context") or {}).get("tournament_id") in retry_itf_ids)
            )
            for issue in issues
        ):
            return previous
    try:
        started_text = state.get("started_at")
        if not isinstance(started_text, str):
            raise ValueError("missing native start")
        started = parse_utc_timestamp(started_text)
        if not parse_utc_timestamp(previous) <= started <= utc_now():
            raise ValueError("invalid native start")
    except (TypeError, ValueError):
        raise CollectorError(
            "The native run lacks a valid match-history start; the saved release was retained."
        ) from None
    return started_text


def source_revision() -> str:
    result = subprocess.run(["git", "rev-parse", "HEAD"], cwd=ROOT, capture_output=True, text=True,
                            timeout=30, check=True).stdout.strip()
    expected = os.environ.get("GITHUB_SHA")
    if expected and expected != result:
        raise ValueError("The checkout differs from the workflow's reviewed source revision.")
    return result


def reviewed_identity_hash(revision: str) -> str:
    from cloudflare.identity_patch import git_identity_hash

    return git_identity_hash(revision)


def identity_basis(source: dict, git_hash: str, *, has_patch: bool, staged: bool = False) -> dict | None:
    registry = next((item for item in source["files"] if item["name"] == "player_aliases_wta_itf.json"), None)
    expected = source.get("gitIdentityHash") or (registry["rawSha256"] if registry else None)
    if (not expected or git_hash != expected) and not has_patch and not (expected and staged):
        raise CollectorError("Reviewed Git identity changes require an explicit per-record identity patch.")
    return registry


def verify_source_head(revision: str, origin: str) -> None:
    if origin.startswith(("http://127.0.0.1:", "http://localhost:")):
        return
    result = subprocess.run(["git", "ls-remote", "--heads", "origin", "refs/heads/main"], cwd=ROOT,
                            capture_output=True, text=True, timeout=30, check=False)
    if result.returncode or result.stdout.split()[:1] != [revision]:
        raise ValueError("The reviewed source revision is no longer the main branch head; publication was refused.")


def checkout_authored(target: Path, revision: str) -> None:
    from cloudflare.source_checkpoint import authored_names
    from cloudflare.tournament_strength_backfill import METRIC_FILES

    target.mkdir()
    for name in sorted(authored_names() | METRIC_FILES):
        result = subprocess.run(["git", "show", f"{revision}:data/{name}"], cwd=ROOT,
                                capture_output=True, timeout=30, check=False)
        if result.returncode:
            raise ValueError(f"Reviewed Git source is missing: {name}")
        (target / name).write_bytes(result.stdout)


def stop_owned_process(process: subprocess.Popen) -> None:
    if process.poll() is not None:
        return
    if os.name == "nt":
        subprocess.run(["taskkill", "/PID", str(process.pid), "/T", "/F"], stdout=subprocess.DEVNULL,
                       stderr=subprocess.DEVNULL, timeout=15, check=False)
    else:
        os.killpg(process.pid, signal.SIGTERM)
    try:
        process.wait(timeout=10)
    except subprocess.TimeoutExpired:
        if os.name != "nt":
            os.killpg(process.pid, signal.SIGKILL)
        else:
            process.kill()
        process.wait(timeout=10)


def render_saved_website(
    work: Path, client: CollectorClient, heartbeat: Heartbeat, *, site: Path | None = None,
) -> dict:
    from cloudflare.build_website import _render

    heartbeat.update("Building the website from the saved data and validated corrections")
    _render(work / "data", site if site is not None else work / "site", timestamp(), client.origin)
    return {"status": "success", "finished_at": timestamp(), "promotion": {"deploy_site_promoted": True}}


def read_wta_draw_sources(path: Path) -> list[dict[str, str]]:
    fields = ("edition", "start_date", "draw", "source", "observed_at", "purpose")
    with path.open(encoding="utf-8", errors="replace") as log:
        observations = {match.groups("") for line in log if (match := WTA_DRAW_SOURCE_LINE.search(line.rstrip()))}
    return [{field: value for field, value in zip(fields, row, strict=True) if value} for row in sorted(observations)]


def run_pipeline(
    work: Path, client: CollectorClient, heartbeat: Heartbeat, *, repair_keys: list[str] | None = None,
    scheduled_itf_job: str | None = None, itf_history_start: str | None = None, identity_only: bool = False,
) -> dict:
    if identity_only:
        return render_saved_website(work, client, heartbeat)
    environment = dict(os.environ)
    environment.pop("WTARG_TRANSACTION_ACTIVE", None)
    environment.pop("CLOUDFLARE_API_TOKEN", None)
    environment.pop("WTARG_RANKING_PUBLISH_ENABLED", None)
    environment.pop("WTARG_ITF_MATCH_HISTORY_START", None)
    environment.pop(ITF_GAP_PLAN_ENV, None)
    environment.pop("WTARG_SCOPED_ITF", None)
    environment.update({
        "WTARG_DATA_DIR": str(work / "data"), "WTARG_SITE_ROOT": str(work / "generated"),
        "WTARG_LIVE_SITE_ROOT": str(work / "generated"), "WTARG_DEPLOY_ROOT": str(work / "site"),
        "WTARG_TRANSACTION_STAGING_PARENT": str(work / "transactions"),
        "WTARG_TRANSACTION_STATE_PARENT": str(work / "state"),
        "WTARG_COLLECTOR_JOB_ID": client.job_id, "WTARG_COLLECTOR_LEASE_TOKEN": client.lease_token,
        "WTARG_WTN_PENDING_PATH": str(PENDING), "WTARG_CLOUDFLARE_PACING": "1",
        "WTARG_ITF_DRAW_SOURCE_ENABLED": "1" if client.itf_draw_source_enabled else "0",
        "WTARG_ITF_ENTRIES_MANAGED": "1" if client.itf_entries_managed else "0",
        "WTARG_WTA_HISTORY_MANAGED": "1" if client.wta_history_managed else "0",
        "WTARG_WTA_DRAW_SOURCE_ENABLED": "1" if client.wta_draw_source_enabled else "0",
        "WTARG_WTN_SCORES_MANAGED": "1" if client.wtn_scores_managed else "0",
        "WTARG_RANKING_STRENGTH_ENABLED": "1" if client.ranking_strength_enabled else "0",
        "WTARG_SHARED_WTA_ORIGIN": client.origin,
        "WTARG_SHARED_CALENDARS_ONLY": "1",
        "WTARG_SHARED_WTA_ENTRIES_ONLY": "1",
        "WTARG_SHARED_RANKINGS_ONLY": "1" if repair_keys is None else "0",
        RETRIES_ENV: str(work / RETRIES_FILENAME),
        "WTARG_RUN_TIMEOUT_SECONDS": "6000", "WTARG_SITE_BUILD_TIMEOUT_SECONDS": "900",
        "PYTHONDONTWRITEBYTECODE": "1", "PYTHONUTF8": "1", "PYTHONIOENCODING": "utf-8",
    })
    if client.bjkc_source_enabled:
        environment["WTARG_BJKC_SOURCE_ENABLED"] = "true"
    if itf_history_start is not None:
        environment["WTARG_ITF_MATCH_HISTORY_START"] = itf_history_start
    if scheduled_itf_job in {"draws", "entries06", "entries08", "entries10", "calendar", "details", "itf-gaps"}:
        environment["WTARG_SCOPED_ITF"] = "1"
    if scheduled_itf_job == "itf-gaps":
        environment[ITF_GAP_PLAN_ENV] = str(work / ITF_GAP_PLAN)
    command = [sys.executable, "-B"]
    if repair_keys is None:
        command.append(str(ROOT / "main.py"))
        if scheduled_itf_job:
            command.extend(["--scheduled-itf-job", scheduled_itf_job])
        heartbeat.update("Running the scheduled ITF job" if scheduled_itf_job not in {None, "full"}
                         else "Collecting WTA/ITF data using the existing browser/PDF pipeline")
    else:
        command.extend(["-m", "cloudflare.repair_entry_lists", *repair_keys])
        heartbeat.update("Preparing the website fixes and selected ITF entry lists")
    with (work / "collector.log").open("x", encoding="utf-8") as log:
        options = {"creationflags": subprocess.CREATE_NEW_PROCESS_GROUP} if os.name == "nt" else {
            "start_new_session": True,
        }
        process = subprocess.Popen(command, cwd=ROOT, env=environment,
                                   stdin=subprocess.DEVNULL, stdout=log, stderr=log, **options)
        started = time.monotonic()
        try:
            while process.poll() is None:
                heartbeat.check()
                if time.monotonic() - started > 6300:
                    raise CollectorError("The bounded collector run exceeded 105 minutes.")
                time.sleep(1)
        except BaseException:
            stop_owned_process(process)
            raise
    if repair_keys is not None:
        if process.returncode:
            raise CollectorError("The limited entry-list and history repair failed. See the private collector log.")
        return render_saved_website(work, client, heartbeat)
    status_path = work / "state/latest.json"
    if not status_path.exists():
        raise CollectorError("The transactional collector did not create a final status.")
    status = read_json(status_path)
    if not status.get("finished_at") or status.get("status") not in {"success", "degraded", "partial", "failed"}:
        raise CollectorError("The transactional collector did not finish safely.")
    if process.returncode != 0 and status["status"] in {"success", "degraded"}:
        raise CollectorError("The collector process failed despite its saved success status.")
    if sources := read_wta_draw_sources(work / "collector.log"):
        status["wta_draw_sources"] = sources
    return status


def restore_verified_profiles(data: Path, observations: dict, work: Path) -> None:
    from itf_wtn import recover_profile_wtn_checkpoints
    from time_utils import madrid_today

    recent = {player_id: observation for player_id, observation in observations.items()
              if 0 <= (madrid_today() - date.fromisoformat(observation_date(observation))).days <= 5}
    if recent:
        path = work / "recovered-wtn.json"
        _atomic_json(path, recent)
        recover_profile_wtn_checkpoints(path, data / "itf_wtn_cache.json")


def independent_profiles(client: CollectorClient, source_response: dict) -> dict:
    observations = source_response.get("wtnObservations", {})
    cursor, seen = source_response.get("nextWtnCursor"), set()
    while cursor:
        if cursor in seen or len(seen) >= 2000:
            raise CollectorError("The verified WTN source returned an invalid page sequence.")
        seen.add(cursor)
        page = client.call("POST", "/wtn-page", {"cursor": cursor})
        observations = merge_observations(observations, page.get("wtnObservations", {}))
        cursor = page.get("nextWtnCursor")
    return merge_observations(observations)


def make_read_release(
    resources: dict, source: dict, current: dict, *, static_history: bool = False,
) -> tuple[dict, list[dict]]:
    descriptions, uploads = {}, []
    ranking_assets = source.get("rankingAssets")
    for name, value in resources.items():
        raw = encoded(value)
        if ranking_assets and (name.startswith("rankings-") or name == "history" and static_history):
            parts = list(text_parts(raw.decode("utf-8")))
            descriptions[name] = {"storage": "asset", "assetStore": "rankings",
                                  "assetReleaseId": ranking_assets["bundleId"],
                                  "sha256": digest(raw), "bytes": len(raw),
                                  "parts": [{"sha256": digest(part.encode("utf-8")),
                                             "bytes": len(part.encode("utf-8"))} for part in parts]}
            continue
        old = current.get("resources", {}).get(name)
        if old and old["sha256"] == digest(raw) and old.get("assetStore") != "rankings":
            backing = "assetReleaseId" if old["storage"] == "asset" else "d1ReleaseId"
            descriptions[name] = {**old, backing: old.get(backing, current["releaseId"])}
            continue
        parts = list(text_parts(raw.decode("utf-8")))
        descriptions[name] = {"storage": "d1", "sha256": digest(raw), "bytes": len(raw),
                              "parts": [{"sha256": digest(part.encode("utf-8")),
                                         "bytes": len(part.encode("utf-8")),
                                         "storedBytes": len(encoded({"text": part}))} for part in parts]}
        uploads.extend({"resource": name, "index": index, "text": part} for index, part in enumerate(parts))
    manifest = {"schemaVersion": 1, "applicationVersion": resources["bootstrap"]["applicationVersion"],
                "sourceVersion": source["sourceVersion"], "sourceFrozenAt": source["capturedAt"],
                "preparedAt": timestamp(), "resources": descriptions}
    if ranking_assets:
        manifest["rankingAssets"] = ranking_assets
    manifest["releaseId"] = digest(encoded(manifest))
    return manifest, uploads


def rollback(client: CollectorClient) -> None:
    for _ in range(10001):
        state = client.call("POST", "/rollback")
        if state.get("complete") is True:
            return
    raise CollectorError("The bounded normalization rollback did not complete.")


def cleanup(client: CollectorClient, *, website_only: bool = False) -> dict:
    options = {"limit": 50, **({"websiteOnly": True} if website_only else {})}
    deleted = 0
    for page in range(200):
        result = client.call("POST", "/gc", options, fenced=False)
        if (type(result.get("continuation")) is not bool or type(result.get("complete")) is not bool
                or result["complete"] == result["continuation"] or type(result.get("deleted")) is not int):
            raise CollectorError("The collector cleanup response could not be verified.")
        if result["deleted"] < 0:
            raise CollectorError("The collector cleanup returned an invalid deletion count.")
        deleted += result["deleted"]
        if not result["continuation"]:
            return {"pages": page + 1, "deleted": deleted}
    raise CollectorError("Collector cleanup did not finish within its request budget; collection was stopped.")


def storage_capacity(client: CollectorClient) -> dict:
    result = client.call("GET", "/storage")
    fields = ("databaseBytes", "limitBytes", "recoveryReserveBytes", "availableBytes")
    if any(type(result.get(key)) is not int or result[key] < 0 for key in fields):
        raise CollectorError("The shared database capacity could not be verified.")
    if result["databaseBytes"] + result["recoveryReserveBytes"] >= result["limitBytes"]:
        raise CollectorError("The shared database needs a storage review before another collection can start.")
    return result


def normalization_budget(batches: list[list[dict]]) -> dict:
    # Leave room for JavaScript/Python float formatting and the per-batch journal envelope.
    return {"operations": sum(map(len, batches)), "batches": len(batches),
            "bytes": sum((len(encoded(batch)) * 101 + 99) // 100 + 1024 for batch in batches)}


def preflight_release(client: CollectorClient, manifest: dict, source: dict, plan: dict,
                      migration: tuple[str, dict] | None = None) -> tuple[dict, list[list[dict]], dict]:
    def approve(candidate_source, candidate_plan):
        batches = read_json(Path(candidate_plan["path"]))
        storage = client.call("POST", "/preflight", {
            "manifest": manifest, "sourceManifest": candidate_source, "deltaBudget": normalization_budget(batches),
        })
        return storage, batches, candidate_plan

    if migration:
        key, migrated_plan = migration
        stable_lists = sorted([*source.get("stableEntryLists", []), key])
        try:
            approved = approve({**source, "stableEntryLists": stable_lists}, migrated_plan)
        except CollectorError as error:
            # A capacity refusal with a quote occurs before the Worker saves a publication plan.
            if error.status not in {429, 507} or not error.write_reservation:
                raise
        else:
            source["stableEntryLists"] = stable_lists
            return approved
    return approve(source, plan)


def read_write_budget(client: CollectorClient) -> dict | None:
    try:
        budget = client.call("GET", "/write-budget")
        utc_date = date.fromisoformat(budget["utcDate"])
    except (CollectorError, KeyError, TypeError, ValueError):
        return None
    limit, reserved, remaining = (budget.get(key) for key in ("limit", "reserved", "remaining"))
    if (all(type(value) is int and value >= 0 for value in (limit, reserved, remaining))
            and remaining == max(0, limit - reserved)):
        return {"utcDate": utc_date.isoformat(), "limit": limit, "reserved": reserved, "remaining": remaining}
    return None


def write_budget_lines(summary: dict) -> list[str]:
    plan = summary.get("normalized_delta")
    if not plan:
        return []
    estimated, limit = plan["estimatedWrites"], plan["planningAllowance"]
    headroom = limit - estimated
    lines = ["", "### Write budget",
             f"- The normalized plan calls for **{estimated:,} estimated writes** "
             f"across {plan['operations']:,} row changes."]
    if headroom < 0:
        lines.append(f"- The plan exceeds the **{limit:,}-write local limit** by **{-headroom:,} writes**.")
    else:
        lines.append(f"- The plan leaves **{headroom:,} writes** under the **{limit:,}-write local limit**.")
    budget = summary.get("daily_write_budget")
    if budget:
        lines.append(f"- At planning time, **{budget['remaining']:,} of {budget['limit']:,} writes** remained "
                     f"in the collector's daily reserve ({budget['utcDate']} UTC).")
    else:
        lines.append("- The collector's remaining daily write reserve was unavailable.")
    table_writes = plan["estimatedWritesByTable"]
    if table_writes:
        lines.append("- Estimated writes by table")
    for table, cost in sorted(table_writes.items(), key=lambda item: (-item[1], item[0])):
        name = table.removeprefix("wtarg_").replace("_", " ").capitalize()
        rows = plan["operationsByTable"][table]
        lines.append(f"  - {name} (**{cost:,} estimated writes** across {rows:,} row changes)")

    storage_plan = summary.get("storage_plan", {})
    reservation = storage_plan.get("writeReservation") or summary.get("refused_write_reservation")
    total = sum(reservation.values()) if reservation else storage_plan.get("reservedWrites")
    if total is not None:
        lines.append(f"- The Worker projected a **{total:,}-write reservation** for the full release.")
        if budget:
            remaining = budget["remaining"] - total
            if remaining < 0:
                lines.append(f"- The full release is **{-remaining:,} writes** over the available daily reserve.")
            else:
                lines.append(f"- The full release would leave **{remaining:,} writes** in the daily reserve.")
    if reservation:
        for key, label in (("normalizedBatches", "Normalized batches"), ("sourceUploads", "Source uploads"),
                           ("publicUploads", "Public data uploads"), ("releaseMetadata", "Release metadata")):
            lines.append(f"  - {label} (**{reservation[key]:,} reserved writes**)")
    return lines


def omit_worker_alerts(report: dict, events: list[dict], data_dir: Path) -> None:
    """Keep the other changes in a mixed report, including unconfirmed withdrawals."""
    from calendar_changes import _normalized_calendar_field
    from generate_run_report import load_json, normalize_name

    report["reported_draw_ids"] = {(event["source"], event["id"]) for event in events
                                   if event["action"] == "draw-player-id"}
    entries = {event["key"] for event in events if event["action"] == "entry"}
    report["new_entry_lists"] = [row for row in report["new_entry_lists"] if row["tournament_key"] not in entries]
    withdrawals = {(event["key"], normalize_name(event["player"]), event["date"])
                   for event in events if event["action"] == "withdrawal" and not event.get("player_id")}
    wta_withdrawals = {(event["key"], normalize_name(event["player"]))
                       for event in events if event["action"] == "wta-withdrawal"}
    if withdrawals or wta_withdrawals:
        history = (load_json(data_dir / "entry_withdrawals.json") or {}) if withdrawals else {}
        for row in report["withdrawals"]:
            key = row["tournament_key"]
            confirmed = {normalize_name(player["name"]) for player in history.get(key, {}).get("withdrawals", [])
                         if (key, normalize_name(player["name"]), player["date"]) in withdrawals}
            row["players"] = [name for name in row["players"]
                              if name not in confirmed and (key, name) not in wta_withdrawals]
        report["withdrawals"] = [row for row in report["withdrawals"] if row["players"]]

    for action in ("added", "cancelled"):
        notified = {(event["key"], event["startDate"]) for event in events if event["action"] == action}
        section = f"{action}_calendar_tournaments"
        report[section] = [row for row in report[section]
                           if (row.get("calendarKey"), row.get("startDate")) not in notified]

    def transition(key, change):
        field = change["field"]
        column = "itf" if key and key.startswith("itf:") else "wta"
        return (key, field, *(_normalized_calendar_field({"column": column, field: change[side]}, field)
                              for side in ("before", "after")))

    changes = {transition(event["key"], change) for event in events if event["action"] == "changed"
               for change in event["changes"]}
    for row in report["changed_calendar_tournaments"]:
        key = row["after"].get("calendarKey")
        row["changes"] = [change for change in row["changes"] if transition(key, change) not in changes]
    report["changed_calendar_tournaments"] = [row for row in report["changed_calendar_tournaments"] if row["changes"]]


def points_email(report: dict) -> dict:
    from generate_run_report import points_alert_lines

    audits = report.get("points_audits", ())
    return {"cutoff": max((audit["cutoff"] for audit in audits), default=None),
            "body": "\n".join(points_alert_lines(report)).strip()}


def duplicate_entry_email(state: dict) -> str:
    """Include duplicates found only when the collector merges saved and fresh sections."""
    return "\n".join(
        notice["message"] for notice in state.get("notices", [])
        if notice.get("component") == "entry-list" and notice.get("operation") == "remove duplicate players"
    )


def draw_review(work: Path, aliases: dict) -> tuple[list, str | None]:
    from cloudflare.draw_aliases import new_unlinked_draw_players

    players = new_unlinked_draw_players(work / "before", aliases["unlinked"])
    repository, run_id = os.getenv("GITHUB_REPOSITORY", ""), os.getenv("GITHUB_RUN_ID", "")
    if re.fullmatch(r"[\w.-]+/[\w.-]+", repository) and re.fullmatch(r"[0-9]+", run_id):
        return players, f"https://github.com/{repository}/actions/runs/{run_id}#artifacts"
    return players, None


def draw_alias_lines(aliases: dict, reported_ids=()) -> list[str]:
    missing, unlinked = aliases["missing_aliases"], aliases["unlinked"]
    lines = ["", "## Draw player aliases",
             f"- Checked {aliases['checked']} player IDs, added {aliases['added']} aliases "
             f"and linked {aliases['linked']} ITF/WTA pairs.",
             f"- {len(missing)} players still need an alias. "
             f"{len(unlinked)} aliases still need a cross-provider ID."]
    for item in missing:
        if (item["source"], item["id"]) in reported_ids:
            continue
        name, identifier = item["name"] or "Name missing", item["id"] or "ID missing"
        lines.append(f"- {name} ({item['source'].upper()} {identifier}, {item['draw']})")
    lines.extend(f"- Draw alias check incomplete for {error}" for error in aliases["unavailable"])
    return lines


def omit_worker_draw_failures(report: dict, events: list[dict], state: dict) -> None:
    """Only match alerts that could account for this run's one-hour drawsheet fallback."""
    from generate_run_report import _format_itf_empty_draw_status

    if not state.get("started_at") or not state.get("finished_at"):
        return
    start = parse_utc_timestamp(state["started_at"]) - timedelta(hours=1)
    end = parse_utc_timestamp(state["finished_at"])
    failures = [
        event for event in events
        if event["action"] in {"itf-draw-failure", "wta-draw-failure"} and any(
            start <= parse_utc_timestamp(stamp) <= end
            for stamp in (event["observed_at"], event.get("last_failure_at")) if stamp
        )
    ]
    if not failures:
        return
    confirmed = {
        (str(event["tournament_id"]), event["type"], str(event["week_number"])): event for event in failures
        if event["action"] == "itf-draw-failure"
    }
    wta = {(event["key"], event["type"]) for event in failures if event["action"] == "wta-draw-failure"}

    def match(row, code):
        draw = {"M": "MDS", "Q": "QS"}.get(code, code)
        return confirmed.get((str(row.get("tournament_id")), draw, str(row.get("week_number", 0))))

    report["blocked_itf_responses"] = [
        row for row in report["blocked_itf_responses"]
        if row.get("endpoint") not in {"itf", "drawsheet"} or not (match(row, row.get("code")) or {}).get("blocked")
    ]
    # The website's empty-draw diagnostic groups the requested types under the tournament key.
    reported = wta | {(event["key"], event["type"]) for event in failures if event.get("week_number") == 0}
    remaining = []
    for row in report["failed_draw_fetches"]:
        types = row.get("drawTypes") or []
        missing = [kind for kind in types if (row.get("key"), kind) not in reported]
        if missing == types:
            remaining.append(row)
        elif missing:
            remaining.append({**row, "drawTypes": missing, "reason": _format_itf_empty_draw_status(missing)})
    report["failed_draw_fetches"] = remaining

    def reported_issue(issue):
        context = issue.get("context") or {}
        if issue.get("component") == "wta-draws" and issue.get("operation") == "fetch published draw":
            types = context.get("draw_types") or []
            return bool(types) and all((context.get("tournament_key"), kind) in wta for kind in types)
        if issue.get("component") != "itf-loader" or issue.get("operation") not in {
            "fetch drawsheet", "fetch drawsheet via HTTP",
        }:
            return False
        event = match(context, context.get("classification"))
        return event is not None and ("block" not in issue.get("message", "").lower() or event["blocked"])

    issues = state.get("issues") or []
    unreported = [issue for issue in issues if not reported_issue(issue)]
    if len(unreported) < len(issues):
        report["unreported_issues"] = unreported


def omit_worker_wtn_alerts(report: dict, events: list[dict], state: dict) -> None:
    from generate_run_report import normalize_exact_name

    covered = {}
    for event in events:
        if event["action"] == "missing-singles-wtn":
            covered.setdefault((event["key"], event["type"]), []).extend(event["players"])
    if not covered:
        return

    def unreported(player, tournament, draw):
        if player.get("reason") not in {
            None, "WTN unavailable", "Fresh singles WTN unavailable", "Fresh singles profile WTN unavailable",
            "ITF profile has no valid singles WTN",
        }:
            return True
        for saved in covered.get((tournament, draw), []):
            if saved.get("itf_id") and player.get("itf_id"):
                if saved["itf_id"] == str(player["itf_id"]):
                    return False
            elif normalize_exact_name(saved["name"]) == normalize_exact_name(player["name"]):
                return False
        return True

    report["main_draw_players_missing_wtn"] = [
        {**group, "players": players}
        for group in report.get("main_draw_players_missing_wtn", [])
        if (players := [player for player in group["players"]
                        if unreported(player, group["tournament_key"], player.get("draw", group.get("draw", "MDS")))])
    ]
    issues = report.get("unreported_issues", state.get("issues") or [])
    remaining = []
    for issue in issues:
        context = issue.get("context") or {}
        if issue.get("component") in {"itf-wtn", "main-draw-wtn"} and context.get("players"):
            players = [player for player in context["players"]
                       if unreported(player, player.get("tournament"), player.get("draw"))]
            if not players:
                continue
            issue = {**issue, "context": {**context, "players": players}}
        remaining.append(issue)
    if remaining != issues:
        report["unreported_issues"] = remaining


def collector_alerts(
    work: Path, client: CollectorClient | None, state: dict, *, check_draw_ids=False,
) -> tuple[dict, bool]:
    from generate_run_report import compute_report

    before = {row["name"]: row["sha256"] for row in fingerprints(work / "before")}
    after = {row["name"]: row["sha256"] for row in fingerprints(work / "data")}
    live_files = ("calendar_snapshot.json", "entry_lists_cache.json", "draws_snapshot.json",
                  "wta_ranking_refresh_status.json", "wta_matches_arg.csv", "itf_matches_arg.csv",
                  "bjkc_matches_arg.csv", "draw_fetch_errors.json", "itf_blocked_responses.json",
                  "draws_store_cache.json", "wta_rankings_20_29.csv", "main_draw_wtn_errors.json")
    events = []
    draw_issues = any(issue.get("component") in {"itf-loader", "wta-draws", "itf-wtn", "main-draw-wtn"}
                      for issue in state.get("issues", []))
    if client and (draw_issues or check_draw_ids
                   or any(before.get(name) != after.get(name) for name in live_files)):
        # Older Workers and transient read failures fall back to the full report.
        with suppress(CollectorError):
            events = client.call("GET", "/update-email").get("events") or []
    alerts = compute_report(str(work / "before"), str(work / "data"), sync_identities=False,
                            today=run_madrid_date(state), worker_events=events)
    if events:
        omit_worker_alerts(alerts, events, work / "data")
        omit_worker_draw_failures(alerts, events, state)
        omit_worker_wtn_alerts(alerts, events, state)
    return alerts, before != after


def players_to_notify(players: list, reported_ids) -> list:
    # A new match suggestion still needs review even when the draw email already named the player.
    return [player for player in players if player.get("candidate_ids")
            or (player["source"], player["id"]) not in reported_ids]


def prepare_publication_emails(summary: dict, client: CollectorClient | None, request: dict,
                               claim: dict) -> tuple[dict, bool] | None:
    """Reuse the same snapshot comparison in the private report after publication."""
    from generate_run_report import identity_alert_lines, singles_wtn_alert_lines

    if not (claim.get("identityEmailSupported") or claim.get("wtnEmailSupported")):
        return None
    work = Path(summary["work_dir"])
    aliases = summary.get("draw_aliases") or {}
    try:
        alerts, changed = collector_alerts(
            work, client, summary["run_status"],
            check_draw_ids=bool(aliases.get("unlinked") or aliases.get("missing_aliases")),
        )
        reported_ids = alerts.get("reported_draw_ids", ())
        if aliases.get("unlinked"):
            alerts["draw_review_players"], alerts["draw_review_url"] = draw_review(work, aliases)
            alerts["new_draw_players"] = players_to_notify(alerts["draw_review_players"], reported_ids)
        if claim.get("identityEmailSupported") is True:
            review = alerts
            worker_links = claim.get("identityLinksSupported") is True and request.get("state") != "unchanged"
            if worker_links:
                review = {**alerts, "player_identity_links": [
                    link for link in alerts.get("player_identity_links", [])
                    if len(link["source_ids"]) != 2
                    or {item.split()[0] for item in link["source_ids"]} != {"WTA", "ITF"}
                ]}
            lines = identity_alert_lines(review)
            if aliases and (lines or aliases["added"] or (aliases["linked"] and not worker_links)
                            or players_to_notify(aliases["missing_aliases"], reported_ids)):
                lines.extend(draw_alias_lines(aliases, reported_ids))
            if lines:
                request["identityEmail"] = "\n".join(lines).strip()
                if worker_links:
                    request["identityReviewOnly"] = True
        if claim.get("wtnEmailSupported") is True:
            state = summary["run_status"]
            if "unreported_issues" in alerts:
                state = {**state, "issues": alerts["unreported_issues"]}
            lines = singles_wtn_alert_lines({**alerts, "run_status": state})
            if lines:
                request["wtnEmail"] = "\n".join(lines).strip()
        return alerts, changed
    except Exception:
        # Report preparation must not prevent a verified release.
        return None


def write_private_report(summary: dict, client: CollectorClient | None = None,
                         prepared: tuple[dict, bool] | None = None) -> None:
    from execution_analysis import render_status_markdown, wtn_alert_lines
    from generate_run_report import new_draw_player_lines

    state = {**(summary.get("run_status") or {}), "status": summary["status"],
             "finished_at": summary.get("finished_at")}
    if summary.get("published"):
        warnings = " with warnings" if summary["status"] == "degraded" else ""
        publication = f"Published to Cloudflare{warnings}. The live site loads compatible data updates automatically."
    elif summary.get("unchanged"):
        publication = "The check finished with no changes to publish. The current data release stays active."
    elif summary["status"] == "skipped":
        publication = "The collector skipped this run. The current data release stays active."
    else:
        publication = "No new data release was published. The latest published data stays available."
    update_result = ["## Data publication", "", publication]
    report = render_status_markdown(state, title="WTARG Cloudflare data update", update_result=update_result)
    full_report = False
    work = Path(summary["work_dir"]) if summary.get("work_dir") else None
    aliases = summary.get("draw_aliases") or {}
    queued = summary.get("identity_email_queued")
    new_draw_players = []
    review_url = None
    reported_ids = ()
    if unlinked := aliases.get("unlinked"):
        from cloudflare.draw_aliases import REVIEW_FILE, write_draw_review

        if prepared:
            new_draw_players = prepared[0].get("draw_review_players", [])
            review_url = prepared[0].get("draw_review_url")
        elif work and (summary.get("published") or summary.get("unchanged")):
            new_draw_players, review_url = draw_review(work, aliases)
        EMAIL.parent.mkdir(parents=True, exist_ok=True)
        write_draw_review(EMAIL.with_name(REVIEW_FILE), unlinked, new_draw_players)
    if work and (work / "before").is_dir() and (work / "data").is_dir():
        try:
            from generate_run_report import render_email_markdown

            alerts, changed = prepared or collector_alerts(work, client, state,
                                                        check_draw_ids=bool(unlinked or aliases.get("missing_aliases")))
            reported_ids = alerts.get("reported_draw_ids", ())
            new_draw_players = players_to_notify(new_draw_players, reported_ids)
            if new_draw_players and not queued:
                summary["notification_needed"] = True
            # Keep the original result and issues in the private artifact and retry plan.
            remaining = alerts.get("unreported_issues", state.get("issues") or [])
            if summary.get("wtn_email_queued"):
                alerts["wtn_email_queued"] = True
                remaining = [
                    issue for issue in remaining
                    if not (issue.get("component") in {"itf-wtn", "main-draw-wtn"}
                            and issue.get("severity") == "degraded" and (issue.get("context") or {}).get("players"))
                ]
            if remaining != (state.get("issues") or []) and summary.get("published") and state["status"] == "degraded":
                state["issues"] = remaining
                if not remaining and not summary.get("cleanup_warning") and not summary.get("pending_wtn_observations"):
                    state["status"] = "success"
                    summary["notification_needed"] = False
            if summary.get("published") and os.environ.get("WTARG_POINTS_ENABLED") == "1":
                if not summary.get("points_email_queued"):
                    for key in ("points_audits", "points_commitment_notices", "points_warnings"):
                        if summary.get(key):
                            alerts[key] = summary[key]
            elif summary.get("published") and os.environ.get("WTARG_POINTS_ARCHIVE"):
                from cloudflare.points_alert import accepted_points_alert

                points_audit = accepted_points_alert(work / "before", work / "data",
                                                     work / "site/data/read-bootstrap.json")
                if points_audit:
                    summary["points_audit"] = alerts["points_audit"] = points_audit
                    if any(points_audit.get(key) for key in ("differences", "deductions", "unlinked", "error")):
                        summary["notification_needed"] = True
            alerts["run_status"] = state
            if queued:
                for key in ("new_draw_players", "player_identity_links", "player_identity_review_candidates",
                            "match_identity_issues"):
                    alerts.pop(key, None)
            else:
                alerts["new_draw_players"] = new_draw_players
                alerts["draw_review_url"] = review_url
            report = render_email_markdown(alerts, update_result=update_result)
            full_report = True
            needs_report = changed or "unreported_issues" in alerts or summary.get("wtn_email_needed")
            if needs_report and not report.rstrip().endswith("None detected."):
                summary["notification_needed"] = True
        except Exception:
            summary["report_warning"] = "The detailed private report could not be completed; run issues are retained."
            summary["notification_needed"] = True
    lines = [report, ""]
    if not summary.get("entry_duplicate_email_queued") and (duplicates := duplicate_entry_email(state)):
        lines.extend(["## Duplicate entry players", "", duplicates, ""])
        summary["notification_needed"] = True
    if summary.get("error"):
        lines.append("- " + summary["error"])
    if not full_report:
        if not summary.get("wtn_email_queued"):
            lines.extend(wtn_alert_lines(state))
        if not queued:
            lines.extend(new_draw_player_lines(new_draw_players, review_url))
    if summary.get("pending_wtn_observations"):
        lines.append(f"- {len(summary['pending_wtn_observations'])} verified singles WTN observations "
                     "remain in private recovery.")
    lines.extend(write_budget_lines(summary))
    if aliases and not queued:
        lines.extend(draw_alias_lines(aliases, reported_ids))
    EMAIL.parent.mkdir(parents=True, exist_ok=True)
    EMAIL.write_text("\n".join(lines) + "\n", encoding="utf-8")
    _atomic_json(SUMMARY, summary)


def failure_details(summary: dict, lease_token: str | None) -> dict:
    details = {
        "phase": summary["failure_phase"], "reason": summary["failure_reason"],
        "github_run_id": os.environ.get("GITHUB_RUN_ID"), "github_run_attempt": os.environ.get("GITHUB_RUN_ATTEMPT"),
        "issues": summary.get("run_status", {}).get("issues", [])[:30],
    }
    if details["phase"] == "collect and validate provider data" and (work := summary.get("work_dir")):
        with suppress(OSError):
            with (Path(work) / "collector.log").open("rb") as log:
                start = max(0, log.seek(0, os.SEEK_END) - 8192)
                log.seek(start)
                tail = log.read(8192)
            if start:
                tail = tail.partition(b"\n")[2]
            message = tail.decode("utf-8", errors="replace").replace("\r\n", "\n")
            for secret in (lease_token, os.environ.get("WTARG_COLLECTOR_TOKEN"),
                           os.environ.get("CLOUDFLARE_API_TOKEN"), os.environ.get("GH_TOKEN"),
                           os.environ.get("GITHUB_TOKEN")):
                if secret:
                    message = message.replace(secret, "[redacted]")
            details["collector_log_tail"] = message
    # Keep the emergency finish payload small enough to close the lease and roll back.
    while details["issues"] and len(json_text(details).encode("utf-8")) > 60000:
        details["issues"].pop()
    return details


def itf_history_report(client, data_dir):
    def read(path, params):
        return client.call("GET", path, public=True, params=params)

    return reconcile_itf_history(read, accepted_itf_matches(data_dir), run_madrid_date())


def claim_collection(client: CollectorClient, scheduled_itf_job: str | None, *, website_only: bool,
                     retry_points_coverage: bool) -> tuple[dict, str | None]:
    # Scheduled runs try the full lease first, regardless of when GitHub started the workflow.
    automatic = scheduled_itf_job == "auto"
    if automatic:
        scheduled_itf_job = "full"
    options = {"website_only": True} if website_only else {}
    if scheduled_itf_job not in {None, "full"} or retry_points_coverage:
        options["itf_only"] = True
    claim = client.claim(**options)
    if not claim.get("jobId"):
        delay = (claim.get("nextCollectionAt", 0) - time.time() * 1000) / 1000
        if 0 < delay <= 300:
            time.sleep(delay + 1)
            claim = client.claim(**options)
        elif automatic and delay > 0:
            return client.claim(itf_only=True), "draws"
    return claim, scheduled_itf_job


def collect(*, client: CollectorClient | None = None, pipeline=run_pipeline, asset_publisher=publish_ranking_assets,
            recovery_status: Path | None = None, seed_data: Path | None = None,
            identity_patch: Path | None = None, repair_keys: list[str] | None = None,
            scheduled_itf_job: str | None = None, retry_points_coverage: bool = False) -> dict:
    summary = {"schemaVersion": 1, "started_at": timestamp(), "finished_at": None,
               "status": "failed", "claimed": False, "skipped": False, "published": False,
               "notification_needed": True, "pending_wtn_observations": {}}
    heartbeat = None
    claim = None
    prepared = None
    needs_finish = False
    identity_only = identity_patch is not None
    website_only = identity_only or repair_keys == []
    if retry_points_coverage:
        summary["retry_points_coverage"] = True
    if scheduled_itf_job:
        summary["scheduled_itf_job"] = scheduled_itf_job
    phase = "prepare collection"
    try:
        pending = merge_observations(load_pending(PENDING), load_pending(recovery_status) if recovery_status else {})
        save_pending(PENDING, pending)
        summary["pending_wtn_observations"] = pending
        if os.environ.get("WTARG_COLLECTOR_ENABLED") != "1":
            raise CollectorError("The Cloudflare collector is disabled; publication remains unchanged.")
        client = client or CollectorClient.from_environment()
        revision = source_revision()
        verify_source_head(revision, client.origin)
        phase = "claim collection and check storage"
        summary["cleanup_before"] = cleanup(client, website_only=website_only)
        claim, scheduled_itf_job = claim_collection(
            client, scheduled_itf_job, website_only=website_only, retry_points_coverage=retry_points_coverage,
        )
        scoped_itf_job = scheduled_itf_job not in {None, "full"}
        if summary.get("scheduled_itf_job") == "auto":
            summary["scheduled_itf_job"] = scheduled_itf_job
        if not claim.get("jobId"):
            summary.update(status="skipped", skipped=True, notification_needed=False)
            return summary
        summary.update(claimed=True, job_id=claim["jobId"])
        needs_finish = True
        heartbeat = Heartbeat(client).start()
        summary["cleanup_claimed"] = cleanup(client, website_only=website_only)
        if claim.get("repairing"):
            phase = "restore interrupted database changes"
            rollback(client)
            needs_finish = False
            heartbeat.close()
            summary["cleanup_after"] = cleanup(client, website_only=website_only)
            summary.update(status="skipped", skipped=True, notification_needed=False,
                           repair_completed=True)
            return summary
        summary["storage_before"] = storage_capacity(client)
        phase = "restore saved source data"
        work = WORK_ROOT / uuid.uuid4().hex
        work.mkdir(parents=True)
        summary["work_dir"] = str(work)
        saved = client.call("GET", "/source")
        source = saved.get("manifest")
        if not source:
            if (seed_data is None or digest(json_text(fingerprints(seed_data)).encode("utf-8"))
                    != claim.get("baseSourceVersion")):
                raise CollectorError("An approved complete source checkpoint must be bootstrapped before collection.")
            raise CollectorError("Source seeding requires the reviewed Step 6 bootstrap; collection was not started.")
        validate_manifest(source)
        previous_result_retries = validate_result_retries(source.get(RETRIES_CHECKPOINT_KEY, {}))
        _atomic_json(work / RETRIES_FILENAME, previous_result_retries)
        if source["sourceVersion"] != claim.get("baseSourceVersion"):
            raise CollectorError("The claimed source version differs from its accepted checkpoint.")
        if "summarizedItfEntryLists" in source and claim.get("itfEntrySummariesSupported") is not True:
            raise CollectorError("The Worker must support the accepted ITF entry summaries before collection.")
        history_window = match_history_window(source)
        summary["match_history_window"] = history_window
        recover_history = not identity_only and not retry_points_coverage and repair_keys is None and (
            scheduled_itf_job == "history"
            or (not scoped_itf_job and history_window["itfCatchup"])
            or (scheduled_itf_job == "draws" and history_window["sinceMonday"] == history_window["wtaWindowStart"])
        )
        full_collection = (not identity_only and not retry_points_coverage and repair_keys is None
                           and not scoped_itf_job and not recover_history)
        unpack_sources(source, work / "before", lambda checksum: fetch_source_blob(client, checksum))
        heartbeat.check()
        shutil.copytree(work / "before", work / "data")
        summary["retired_sources"] = retire_sources(work / "data", source)
        if (ROOT / "data/flags").is_dir():
            shutil.copytree(ROOT / "data/flags", work / "data/flags")
        if not identity_only:
            checkout_authored(work / "authored", revision)
            summary["authored_overlays"] = overlay_authored(work / "authored", work / "data")
        if full_collection or repair_keys == []:
            from cloudflare.tournament_strength_backfill import apply_reviewed_metrics

            summary["reviewed_tournament_metrics"] = apply_reviewed_metrics(work / "authored", work / "data")
            if claim.get("rankingStrengthEnabled") is True:
                from tstrength import import_saved_ranking_strength

                summary["cloudflare_ranking_strength_imported"] = import_saved_ranking_strength(
                    work / "data" / "tstrength_cache.json", client, today=run_madrid_date(),
                )
        git_identity = reviewed_identity_hash(revision)
        from cloudflare.identity_patch import staged_identity_patch

        identity_source = identity_basis(source, git_identity, has_patch=identity_only,
                                         staged=not identity_only and staged_identity_patch(git_identity))
        identity_merges = {}
        wta_transfers = {}
        if identity_patch:
            from cloudflare.identity_patch import MAX_PATCH_BYTES, apply_identity_patch

            if identity_patch.stat().st_size > MAX_PATCH_BYTES:
                raise CollectorError("The reviewed identity patch exceeds its bounded input limit.")
            if identity_source is None:
                raise CollectorError("The accepted source checkpoint does not contain its identity registry.")
            summary["identity_patch"] = apply_identity_patch(
                work / "data", read_json(identity_patch), accepted_source_version=source["sourceVersion"],
                registry_sha256=identity_source["rawSha256"], source_revision=revision,
                git_registry_sha256=git_identity,
            )
            identity_merges = summary["identity_patch"]["merges"]
            wta_transfers = summary["identity_patch"].get("wtaTransfers", {})
        if full_collection:
            observations = independent_profiles(client, saved)
            restore_verified_profiles(work / "data", merge_observations(observations, pending), work)
        if pending:
            with suppress(CollectorError):
                upload_pending(client, PENDING)
        pipeline_options = {} if repair_keys is None else {"repair_keys": repair_keys}
        if identity_only:
            pipeline_options["identity_only"] = True
        if scheduled_itf_job:
            pipeline_options["scheduled_itf_job"] = scheduled_itf_job
        if recover_history:
            pipeline_options["scheduled_itf_job"] = "history"
            summary["match_history_recovery"] = True
        if full_collection or recover_history:
            pipeline_options["itf_history_start"] = history_window["sinceMonday"]
        if scheduled_itf_job == "itf-gaps":
            phase = "identify ITF results catch-up targets"
            heartbeat.update("Comparing saved ITF results and Cloudflare draw status")
            report = itf_history_report(client, work / "before")
            summary["itf_history_before_recovery"] = report
            if not report["draw_status_since"]:
                raise CollectorError("The Worker must expose ITF draw coverage before targeted catch-up can run.")
            if not (targets := report["recovery_targets"]):
                client.call("POST", "/finish", {"state": "unchanged"})
                needs_finish = False
                summary.update(status="success", unchanged=True, notification_needed=False)
                return summary
            _atomic_json(work / ITF_GAP_PLAN, {"targets": targets})
        phase = "render the website from saved data" if retry_points_coverage else "collect and validate provider data"
        summary["run_status"] = (render_saved_website(work, client, heartbeat) if retry_points_coverage
                                 else pipeline(work, client, heartbeat, **pipeline_options))
        state = summary["run_status"]
        if state["status"] not in {"success", "degraded"} or not state.get("promotion", {}).get("deploy_site_promoted"):
            summary["status"] = state["status"] if state["status"] in {"partial", "failed"} else "failed"
            if summary["status"] == "partial":
                raise CollectorError("Provider data was incomplete. See the run issues in the report artifact.")
            raise CollectorError("Native collection or validation failed. See the run issues in the report artifact.")
        if scheduled_itf_job == "itf-gaps":
            summary["itf_history_append"] = verify_itf_history_append(work / "before", work / "data")
        if full_collection or recover_history or scheduled_itf_job == "itf-gaps":
            try:
                summary["itf_history_reconciliation"] = itf_history_report(client, work / "data")
            except (CollectorError, OSError, ValueError, TypeError, KeyError, AttributeError) as error:
                summary["itf_history_reconciliation"] = {"unavailable": str(error)[:250]}
        release_site = work / "site"
        restored_points = None
        if full_collection or scheduled_itf_job == "draws":
            from cloudflare.draw_aliases import audit_draw_aliases

            phase = "check draw player aliases"
            heartbeat.update("Checking player aliases in the saved ITF and WTA draws")
            if os.environ.get("WTARG_POINTS_ENABLED") == "1":
                from cloudflare.points_publication import restore_points_snapshot

                restored_points = restore_points_snapshot(work, source.get("rankingAssets"))
            summary["draw_aliases"] = audit_draw_aliases(
                work / "data", client, ROOT / "data/points_archive_identities.json",
                work / "points-matches.sqlite" if restored_points else None, work / "before",
            )
            if summary["draw_aliases"]["added"] or summary["draw_aliases"]["linked"]:
                release_site = work / "site-with-aliases"
                render_saved_website(work, client, heartbeat, site=release_site)
        phase = "prepare the publication plan"
        # Native loaders read today's date independently; a run can cross a narrowing weekday boundary.
        match_history_window(source)
        result_retries = load_result_retries(work / RETRIES_FILENAME)
        history_since = (next_match_history_since(source, state, result_retries) if full_collection or recover_history
                         else source["matchHistorySince"])
        heartbeat.update("Preparing validated source and normalized changes", state="publishing")
        normalized_at = source.get("normalizedAt")
        if not normalized_at:
            raise CollectorError("The source checkpoint lacks its reconciled normalization timestamp.")
        captured = timestamp()
        updated_source, blobs = checkpoint_sources(work / "data", revision, previous=source,
                                                   normalized_at=normalized_at, captured_at=captured,
                                                   external_rankings=True)
        updated_source["gitIdentityHash"] = (git_identity if identity_only else
                                             source.get("gitIdentityHash") or identity_source["rawSha256"])
        updated_source["matchHistorySince"] = history_since
        if result_retries:
            updated_source[RETRIES_CHECKPOINT_KEY] = result_retries
        if identity_patch:
            updated_source["identityPatchRevision"] = revision
        current = client.call("GET", "/wtarg/v1/manifest", public=True)
        if current["releaseId"] != claim.get("baseReleaseId"):
            raise CollectorError("The public release changed while this collector was running.")
        duplicate_email = {}
        if claim.get("entryDuplicateEmailSupported") is True and (duplicates := duplicate_entry_email(state)):
            duplicate_email["entryDuplicateEmail"] = duplicates
        if (scoped_itf_job and state["status"] == "success"
                and history_since == source["matchHistorySince"]
                and result_retries == previous_result_retries
                and updated_source["sourceVersion"] == source["sourceVersion"]):
            from html_generator import frontend_application_version

            if current.get("applicationVersion") == frontend_application_version():
                finish = {"state": "unchanged", **duplicate_email}
                aliases = summary.get("draw_aliases", {})
                if aliases.get("missing_aliases") or claim.get("wtnEmailSupported") is True:
                    prepared = prepare_publication_emails(summary, client, finish, claim)
                receipt = client.call("POST", "/finish", finish)
                needs_finish = False
                if receipt.get("identityQueued") is True:
                    summary["identity_email_queued"] = True
                if receipt.get("entryDuplicatesQueued") is True:
                    summary["entry_duplicate_email_queued"] = True
                if receipt.get("wtnQueued") is True:
                    summary["wtn_email_queued"] = True
                elif "wtnEmail" in finish:
                    summary["wtn_email_needed"] = True
                needs_draw_alias_review = not summary.get("identity_email_queued") and bool(
                    aliases.get("missing_aliases") or aliases.get("unavailable"))
                summary.update(status="success", notification_needed=needs_draw_alias_review, unchanged=True)
                return summary
        from cloudflare.import_catalog import legacy_calendar_positions, reconcile_catalog_row_keys

        calendar_positions = source.get("calendarPositions")
        catalog_row_keys = source.get("catalogRowKeys")
        before_model = normalized_model(work / "before", work / "models/before", normalized_at,
                                        source.get("rankingCheckpointWeeks", {}), calendar_positions=calendar_positions,
                                        catalog_row_keys=catalog_row_keys)
        if calendar_positions is None:
            calendar_positions = legacy_calendar_positions(work / "before")
        updated_source["calendarPositions"] = calendar_positions
        catalog_row_keys = reconcile_catalog_row_keys(work / "before", work / "data", catalog_row_keys)
        updated_source["catalogRowKeys"] = catalog_row_keys
        from cloudflare.canonical_keys import apply_key_overrides, reconcile_canonical_keys

        prior_keys = source.get("canonicalKeyOverrides", {})
        apply_key_overrides(before_model, prior_keys)
        prior_history = source.get("tournamentHistory")
        reconcile_tournament_history(before_model, prior_history)
        heartbeat.check()
        after_model = normalized_model(work / "data", work / "models/after", normalized_at,
                                       calendar_positions=calendar_positions, catalog_row_keys=catalog_row_keys)
        updated_source["canonicalKeyOverrides"] = reconcile_canonical_keys(
            before_model, after_model, prior_keys, reviewed_merges=identity_merges,
            reviewed_wta_transfers=wta_transfers,
        )
        retained = read_tournament_source_baselines(client, before_model, after_model)
        if retained:
            prior_history = restore_tournament_source_baselines(before_model, after_model, retained, prior_history)
        history = reconcile_tournament_history(after_model, prior_history, before_model=before_model)
        if any(history.values()):
            updated_source["tournamentHistory"] = history
        if claim.get("itfEntrySummariesSupported") is True:
            summarized = summarize_itf_entry_lists(before_model, after_model, source.get("summarizedItfEntryLists", []))
            if summarized or "summarizedItfEntryLists" in source:
                updated_source["summarizedItfEntryLists"] = summarized
        stable_lists = stabilize_entry_keys(before_model, after_model, source.get("stableEntryLists", []))
        updated_source["rankingCheckpointWeeks"] = runtime_ranking_archives(
            before_model, after_model, source.get("rankingCheckpointWeeks", {}),
        )
        tournament_baselines = read_tournament_baselines(client, before_model, after_model)
        summary["daily_write_budget"] = read_write_budget(client)
        plan = write_delta_plan(before_model, after_model, work / "normalized-deltas.json",
                                checkpoint_entry_baselines=True, tournament_baselines=tournament_baselines)
        migration = None
        budget = summary["daily_write_budget"]
        if full_collection and budget and plan["operationsByTable"].get("wtarg_entries"):
            migrated = migrate_legacy_entry_keys(before_model, after_model, plan, stable_lists, budget["remaining"])
            if migrated:
                migration = (migrated, write_delta_plan(before_model, after_model,
                                                       work / "normalized-deltas-stable-entries.json",
                                                       checkpoint_entry_baselines=True,
                                                       tournament_baselines=tournament_baselines))
        if stable_lists:
            updated_source["stableEntryLists"] = stable_lists
        summary["normalized_delta"] = plan
        phase = "prepare immutable release files"
        resources = resources_from_site(release_site)
        static_history = (claim.get("staticHistorySupported") is True
                          and os.environ.get("WTARG_STATIC_HISTORY_ENABLED") == "true")
        asset_options = {"include_history": True} if static_history else {}
        points_report = {}
        if os.environ.get("WTARG_POINTS_ENABLED") == "1":
            from cloudflare.points_publication import prepare_points

            heartbeat.update("Checking all-player singles rankings and WTA entry lists")
            asset_options["points"], points_report = prepare_points(
                work, client, source.get("rankingAssets"), run_madrid_date(state), restored=restored_points,
                refresh_provider_matches=not website_only and scheduled_itf_job != "itf-gaps",
                retry_coverage=retry_points_coverage,
            )
        package = build_ranking_assets(work / "data", resources, updated_source, after_model.parent,
                                       work / "ranking-assets", **asset_options)
        heartbeat.update("Verifying immutable release files")
        verify_source_head(revision, client.origin)
        updated_source["rankingAssets"] = asset_publisher(package, revision, previous=source.get("rankingAssets"),
                                                         heartbeat=heartbeat)
        summary["ranking_assets"] = {"bundle_id": package["bundle_id"],
                                     "reused": source.get("rankingAssets") == updated_source["rankingAssets"]}
        manifest, parts = make_read_release(resources, updated_source, current, static_history=static_history)
        verify_source_head(revision, client.origin)
        phase = "check the publication write and storage budget"
        summary["storage_plan"], batches, plan = preflight_release(client, manifest, updated_source, plan, migration)
        summary["normalized_delta"] = plan
        hashes = []
        for index, operations in enumerate(batches):
            phase = f"save normalized batch {index + 1} of {len(batches)}"
            heartbeat.update(f"Saving normalized changes ({index + 1}/{plan['batches']})")
            try:
                response = client.call("POST", "/delta", {"batchId": index, "operations": operations})
            except CollectorError:
                summary["failed_tournament_source_changes"] = [
                    {"key": operation["key"], "expected_existing": operation["before"] is not None}
                    for operation in operations if operation["table"] == "wtarg_tournament_sources"
                ]
                raise
            hashes.append(response["operationsHash"])
        phase = "stage and upload the release"
        client.call("POST", "/stage", {"manifest": manifest, "sourceManifest": updated_source,
                                         "expectedBatches": len(hashes), "deltaHashes": hashes})
        for index, blob in enumerate(blobs.values()):
            heartbeat.update(f"Saving changed source parts ({index + 1}/{len(blobs)})")
            client.call("POST", "/source/blobs/" + blob["sha256"], blob)
        for index, part in enumerate(parts):
            heartbeat.update(f"Saving website data ({index + 1}/{len(parts)})")
            client.call("POST", "/part", part)
        commit = {"outcome": state["status"], **duplicate_email}
        if points_report and claim.get("pointsEmailSupported") is True:
            commit["pointsEmail"] = points_email(points_report)
        prepared = prepare_publication_emails(summary, client, commit, claim)
        heartbeat.check()
        verify_source_head(revision, client.origin)
        phase = "commit the release"
        receipt = {}
        try:
            receipt = client.call("POST", "/commit", commit)
        except CollectorError:
            accepted = client.call("GET", "/source").get("manifest")
            shown = client.call("GET", "/wtarg/v1/manifest", public=True)
            if (not accepted or accepted["sourceVersion"] != updated_source["sourceVersion"]
                    or shown["releaseId"] != manifest["releaseId"]):
                raise
            if ("pointsEmail" in commit or "identityEmail" in commit or "wtnEmail" in commit
                    or duplicate_email or claim.get("identityLinksSupported")):
                # The Worker can return the original queue receipt after a lost response.
                with suppress(CollectorError):
                    receipt = client.call("POST", "/commit", commit)
        summary.update(status=state["status"], published=True, release_id=manifest["releaseId"],
                       source_version=updated_source["sourceVersion"],
                       match_history_since=history_since,
                       notification_needed=state["status"] == "degraded")
        summary.update(points_report)
        if receipt.get("entryDuplicatesQueued") is True:
            summary["entry_duplicate_email_queued"] = True
        if receipt.get("wtnQueued") is True:
            summary["wtn_email_queued"] = True
        elif "wtnEmail" in commit:
            summary["wtn_email_needed"] = True
        if receipt.get("identityQueued") is True:
            summary["identity_email_queued"] = True
        elif (aliases := summary.get("draw_aliases")) and (aliases["missing_aliases"] or aliases["unavailable"]):
            summary["notification_needed"] = True
        if receipt.get("pointsQueued") is True:
            summary["points_email_queued"] = True
        elif (points_report.get("points_commitment_notices") or points_report.get("points_warnings")
                or any(audit.get(key) for audit in points_report.get("points_audits", ())
                       for key in ("differences", "deductions", "unlinked", "error"))):
            summary["notification_needed"] = True
        needs_finish = False
        heartbeat.close()
        try:
            summary["cleanup_after"] = cleanup(client, website_only=website_only)
        except CollectorError:
            summary["cleanup_warning"] = "The accepted update is saved, but bounded cleanup needs another attempt."
            summary.update(status="degraded", notification_needed=True)
        return summary
    except BaseException as error:
        if isinstance(error, (KeyboardInterrupt, SystemExit)):
            summary["error"] = "Collector execution was interrupted; the previous saved release remains active."
        else:
            summary["error"] = str(error)[:500]
        summary["failure_phase"] = phase
        if isinstance(error, DeltaBudgetExceeded):
            summary["normalized_delta"] = error.plan
        if isinstance(error, CollectorError) and error.write_reservation:
            summary["refused_write_reservation"] = error.write_reservation
        if isinstance(error, (CollectorError, DeltaBudgetExceeded, KeyboardInterrupt, SystemExit)):
            summary["failure_reason"] = summary["error"]
        else:
            summary["failure_reason"] = (
                f"{type(error).__name__}. See the collector report artifact for details."
            )
        if summary["status"] not in {"partial", "failed"}:
            summary["status"] = "failed"
        if client and claim and needs_finish and not summary["published"]:
            with suppress(CollectorError):
                upload_pending(client, PENDING)
            try:
                details = failure_details(summary, claim.get("leaseToken"))
                finished = client.call("POST", "/finish", {"state": summary["status"],
                                                            "error": "Collector update was not published.",
                                                            "details": details})
                if finished.get("needsRollback"):
                    rollback(client)
            except CollectorError:
                summary["rollback_pending"] = True
        if client and claim and claim.get("jobId"):
            if heartbeat:
                heartbeat.close()
            try:
                summary["cleanup_after"] = cleanup(client, website_only=website_only)
            except CollectorError:
                summary["cleanup_warning"] = "Temporary collector data could not be fully cleaned; saved data was kept."
        return summary
    finally:
        if client and claim and claim.get("jobId"):
            with suppress(CollectorError):
                upload_pending(client, PENDING)
        if heartbeat:
            heartbeat.close()
        summary["finished_at"] = timestamp()
        try:
            summary["pending_wtn_observations"] = load_pending(PENDING)
        except ValueError:
            summary["pending_recovery_error"] = "The private WTN recovery file could not be validated."
        if summary["pending_wtn_observations"] and summary["status"] == "success":
            summary.update(status="degraded", notification_needed=True)
        if prepared and (summary.get("published") or summary.get("unchanged")):
            write_private_report(summary, client, prepared)
        else:
            write_private_report(summary, client if claim else None)


def main() -> None:
    install_itf_http_audit()
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--recovery-status", type=Path)
    parser.add_argument("--seed-data", type=Path,
                        help="Only validates an approved bootstrap seed; never starts an import.")
    parser.add_argument("--identity-patch", type=Path, help="Publish a reviewed identity patch against saved data.")
    parser.add_argument("--repair-itf-entries", help="Space-separated active ITF keys, or website for site fixes only.")
    parser.add_argument("--retry-points-coverage", action="store_true", help="Retry the pending singles points audit.")
    parser.add_argument("--scheduled-itf-job", choices=("auto", "full", "draws", "entries06", "entries08", "entries10",
                                                       "calendar", "details", "history", "itf-gaps"))
    args = parser.parse_args()
    if args.repair_itf_entries is not None and (args.seed_data or args.identity_patch):
        parser.error("A limited repair cannot be combined with a source seed or identity patch.")
    if args.scheduled_itf_job and (args.repair_itf_entries is not None or args.seed_data or args.identity_patch):
        parser.error("The scheduled ITF jobs require the accepted production checkpoint.")
    if args.retry_points_coverage and (
        args.repair_itf_entries is not None or args.seed_data or args.identity_patch or args.scheduled_itf_job
    ):
        parser.error("A Points Breakdown retry cannot be combined with another collector job.")
    repair_keys = None
    if args.repair_itf_entries is not None:
        repair_keys = [] if args.repair_itf_entries == "website" else args.repair_itf_entries.split()
    result = collect(recovery_status=args.recovery_status, seed_data=args.seed_data, identity_patch=args.identity_patch,
                     repair_keys=repair_keys, scheduled_itf_job=args.scheduled_itf_job,
                     retry_points_coverage=args.retry_points_coverage)
    print(f"Cloudflare collector: {result['status']}; published={result['published']}. Private report: {SUMMARY}")
    if result["status"] in {"failed", "partial"}:
        message = f"Cloudflare collector could not {result['failure_phase']}. {result['failure_reason']}"
        job_id = result.get("job_id")
        if isinstance(job_id, str) and re.fullmatch(r"[a-f0-9-]{36}", job_id):
            message += f" Cloudflare Worker job {job_id}."
        log_workflow_error(message)
    raise SystemExit(0 if result["status"] in {"success", "degraded", "skipped"} else
                     2 if result["status"] == "partial" else 1)


if __name__ == "__main__":
    main()
