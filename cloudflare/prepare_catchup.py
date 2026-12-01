"""Plan a bounded fresh-source catch-up locally; never reads or writes production D1."""

from __future__ import annotations

import argparse
import hashlib
import json
import sqlite3
import subprocess
import uuid
from contextlib import closing
from pathlib import Path

from cloudflare.assess_import import ROOT, fingerprints, json_text, read_json
from cloudflare.canonical_keys import reconcile_canonical_keys
from cloudflare.collector_delta import TABLES, normalized_model, runtime_ranking_archives, write_delta_plan
from cloudflare.prepare_read_release import encoded
from cloudflare.rehearse_import import LOCAL, contracts, freeze_sources, local_path, schema_keys
from cloudflare.rehearse_production_import import _layout, _read_batch, _validate_rows, _verify_rows, load_plan
from cloudflare.source_checkpoint import checkpoint_sources, inventory_names, validate_manifest
from cloudflare.tournament_history import reconcile_tournament_history
from html_generator import frontend_application_version
from time_utils import utc_now


def _sha(path: Path) -> str:
    with path.open("rb") as handle:
        return hashlib.file_digest(handle, "sha256").hexdigest()


def _readonly(path: Path) -> sqlite3.Connection:
    return sqlite3.connect(path.resolve().as_uri() + "?mode=ro", uri=True)


def _git(*arguments: str) -> str:
    return subprocess.run(["git", *arguments], cwd=ROOT, capture_output=True,
                          text=True, encoding="utf-8", check=True).stdout.rstrip()


def _contracts() -> dict:
    result = contracts()
    for name in ("prepare_catchup.py", "collector_runner.py", "collector_delta.py", "canonical_keys.py",
                 "source_checkpoint.py", "tournament_history.py",
                 "prepare_read_release.py", "rehearse_production_import.py", "prepare_production_import.py",
                 "ranking_assets.py", "catchup_package.py", "cutover_store.py", "stage_catchup.py",
                 "cutover_release.py", "cutover_provenance.py", "local_d1.py"):
        path = ROOT / "cloudflare" / name
        if path.is_file():
            result[str(path.relative_to(ROOT.parent))] = _sha(path)
    return result


def _verified_baseline(package: Path, plan: dict, source: dict) -> tuple[Path, dict, str]:
    proof = read_json(LOCAL / "production-import-verification.json")
    if (proof.get("verified") is not True or proof.get("localOnly") is not True
            or proof.get("importId") != plan["importId"] or proof.get("status") != "staged"
            or proof.get("nextBatch") != len(plan["batches"]) or proof.get("totalBatches") != len(plan["batches"])
            or proof.get("sourceFingerprint") != source["sourceVersion"]
            or proof.get("normalizedRows") != sum(plan["tableCounts"][table] for table in TABLES)):
        raise ValueError("Catch-up requires the completed, verified local rehearsal of this exact import package.")
    baseline = local_path(Path(proof["database"]))
    if baseline.is_relative_to(package) or not baseline.is_file():
        raise ValueError("The verified baseline must exist outside the immutable import package.")
    checksum = _sha(baseline)
    with closing(_readonly(baseline)) as db:
        layouts = {table: _layout(db, table)[:2] for table in TABLES}
        counts, seen = dict.fromkeys(TABLES, 0), {table: set() for table in TABLES}
        for table in TABLES:
            if db.execute(f'SELECT COUNT(*) FROM "{table}"').fetchone()[0] != plan["tableCounts"][table]:
                raise ValueError(f"The local baseline row count differs from the immutable import: {table}.")
        for descriptor in plan["batches"]:
            table = descriptor["table"]
            if table not in TABLES:
                continue
            records = _read_batch(package, descriptor, plan)
            columns, keys = _validate_rows(db, descriptor, records)
            if (columns, keys) != layouts[table]:
                raise ValueError("The local baseline layout changed during verification.")
            for item in records:
                key = tuple(item["row"][column] for column in keys)
                if key in seen[table]:
                    raise ValueError("The immutable baseline package repeats a canonical row key.")
                seen[table].add(key)
            _verify_rows(db, table, columns, keys, records)
            counts[table] += len(records)
        if any(counts[table] != plan["tableCounts"][table] for table in TABLES):
            raise ValueError("The immutable package does not account for every baseline canonical row.")
        if db.execute("PRAGMA foreign_key_check").fetchone():
            raise ValueError("The verified baseline has a foreign-key violation.")
    if _sha(baseline) != checksum:
        raise ValueError("The local baseline changed while its original package rows were verified.")
    return baseline, counts, checksum


def _protect_history(before: Path, after: Path) -> dict:
    protected = {}
    with closing(_readonly(before)) as db:
        db.execute("ATTACH DATABASE ? AS following", (after.resolve().as_uri() + "?mode=ro",))
        for table in ("wtarg_matches", "wtarg_match_participants", "wtarg_tournament_metrics"):
            columns = ",".join(f'"{key}"' for key in schema_keys(db, table))
            predicate = " WHERE frozen=1 OR status='complete'" if table == "wtarg_tournament_metrics" else ""
            missing = db.execute(f'SELECT {columns} FROM main."{table}"{predicate} '
                                 f'EXCEPT SELECT {columns} FROM following."{table}" LIMIT 1').fetchone()
            if missing is not None:
                raise ValueError(f"Fresh sources removed a permanent historical key from {table}.")
            protected[table] = db.execute(f'SELECT COUNT(*) FROM main."{table}"{predicate}').fetchone()[0]
    return protected


def prepare(package: Path, *, snapshot: Path | None = None, resumable: bool = False) -> dict:
    """Return a reviewable local plan, or a blocked report; neither result authorizes publication."""
    work = local_path(LOCAL / "catchup-plans" / uuid.uuid4().hex)
    work.mkdir(parents=True, exist_ok=False)
    report = {"schemaVersion": 1, "status": "blocked", "output": str(work), "localOnly": True,
              "activationBlocked": True, "requiresRemoteCompletion": True, "reviewedProductionRevision": False,
              "remoteProgressChecked": False, "requiresFinalDataStateProof": True, "promoted": False,
              "sourceOrigin": "explicit_local_snapshot" if snapshot else "local_workspace"}
    baseline, baseline_sha, directory, original = None, None, None, None
    try:
        package, plan = load_plan(package)
        source = validate_manifest(read_json(package / "source-manifest.json"))
        if source["sourceVersion"] != plan["sourceVersion"] or not source.get("normalizedAt"):
            raise ValueError("The import source checkpoint differs from its immutable plan.")
        report.update(importId=plan["importId"], package=str(package), beforeSourceFingerprint=source["sourceVersion"])
        baseline, counts, baseline_sha = _verified_baseline(package, plan, source)
        report.update(beforeModel=str(baseline), beforeModelSha256=baseline_sha, verifiedTableCounts=counts)
        revision, git_status = _git("rev-parse", "HEAD"), _git("status", "--porcelain=v1")
        code, frontend = _contracts(), frontend_application_version()
        report.update(gitHead=revision, dirtyGitStatus=git_status, contractHashes=code, frontendHash=frontend,
                      plannerSha256=_sha(Path(__file__)))
        directory = (snapshot or ROOT / "data").resolve()
        if snapshot and (directory / "data").is_dir():
            directory = directory / "data"
        original = fingerprints(directory)
        if {item["name"] for item in original} != inventory_names(2):
            raise ValueError("Fresh catch-up sources require the complete active source inventory.")
        frozen = freeze_sources(directory, destination=work / "snapshot")
        stamp = utc_now().isoformat()
        candidate, blobs = checkpoint_sources(frozen / "data", revision, previous=source,
                                              normalized_at=source["normalizedAt"], captured_at=stamp,
                                              external_rankings=True)
        if candidate.get("inventoryVersion") != 2:
            raise ValueError("The catch-up checkpoint did not select the active inventory version.")
        report.update(afterSourceFingerprint=candidate["sourceVersion"], snapshot=str(frozen),
                      sourceFiles=len(candidate["files"]), inventoryVersion=2)
        after = normalized_model(frozen / "data", work / "models/after", source["normalizedAt"])
        candidate["canonicalKeyOverrides"] = reconcile_canonical_keys(
            baseline, after, source.get("canonicalKeyOverrides", {}),
        )
        history = reconcile_tournament_history(after, source.get("tournamentHistory"), before_model=baseline)
        if any(history.values()):
            candidate["tournamentHistory"] = history
            report["tournamentHistory"] = {kind: len(items) for kind, items in history.items()}
        candidate["rankingCheckpointWeeks"] = runtime_ranking_archives(
            baseline, after, source.get("rankingCheckpointWeeks", {}),
        )
        report.update(afterModel=str(after), afterModelSha256=_sha(after),
                      canonicalKeyOverrides=candidate["canonicalKeyOverrides"],
                      rankingCheckpointWeeks=candidate["rankingCheckpointWeeks"])
        report["protectedHistoryKeys"] = _protect_history(baseline, after)
        if resumable:
            from cloudflare.catchup_package import build_package

            package_path, package_plan = build_package(
                baseline, after, work / "resumable", import_package=package, source=candidate, source_blobs=blobs,
                provenance={"gitHead": revision, "contractHashes": code, "frontendHash": frontend,
                            "dirtyGitStatus": git_status, "sourceSnapshot": str(frozen / "data")},
            )
            report["resumablePackage"] = str(package_path)
            report["cutoverPlanId"] = package_plan["planId"]
            report["delta"] = {"operations": package_plan["totalOperations"],
                               "batches": len(package_plan["batches"]),
                               "estimatedWrites": package_plan["estimatedWrites"], "planningAllowance": 40000,
                               "spansAllowances": True}
        else:
            report["delta"] = write_delta_plan(baseline, after, work / "delta.json", max_writes=40000)
        if (_contracts() != code or frontend_application_version() != frontend or _git("rev-parse", "HEAD") != revision
                or fingerprints(directory) != original or fingerprints(frozen / "data") != original):
            raise ValueError("Code or source data changed during catch-up planning; prepare a fresh plan.")
        if _sha(baseline) != baseline_sha:
            raise ValueError("The verified local baseline changed during catch-up planning.")
        validate_manifest(candidate)
        (work / "source-manifest.json").write_bytes(encoded(candidate))
        (work / "source-blobs.json").write_bytes(encoded(list(blobs.values())))
        report.update(status="prepared",
                      sourceManifestSha256=_sha(work / "source-manifest.json"),
                      requiresRankingPublication="rankingAssets" not in candidate,
                      dirtyGitStatusAfter=_git("status", "--porcelain=v1"),
                      sourceDataUnchanged=True, baselineUnchanged=True)
        if not resumable:
            report["deltaSha256"] = _sha(work / "delta.json")
    except Exception as error:
        report["error"] = str(error)
    finally:
        if baseline is not None and baseline_sha is not None:
            try:
                report["baselineUnchanged"] = _sha(baseline) == baseline_sha
            except OSError:
                report["baselineUnchanged"] = False
            if not report["baselineUnchanged"]:
                report.update(status="blocked", error="The verified local baseline changed during catch-up planning.")
        if directory is not None and original is not None:
            try:
                report["sourceDataUnchanged"] = fingerprints(directory) == original
            except OSError:
                report["sourceDataUnchanged"] = False
            if not report["sourceDataUnchanged"]:
                report.update(status="blocked", error="Source data changed during catch-up planning.")
        (work / "catchup-plan.json").write_text(json_text(report) + "\n", encoding="utf-8")
    return report


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--package", type=Path, required=True)
    parser.add_argument("--snapshot", type=Path, help="Use an explicit local snapshot instead of current data.")
    parser.add_argument("--resumable", action="store_true", help="Prepare bounded batches spanning daily allowances.")
    arguments = parser.parse_args()
    report = prepare(arguments.package, snapshot=arguments.snapshot, resumable=arguments.resumable)
    print(json.dumps(report, ensure_ascii=False, indent=2))
    raise SystemExit(0 if report["status"] == "prepared" else 1)


if __name__ == "__main__":
    main()
