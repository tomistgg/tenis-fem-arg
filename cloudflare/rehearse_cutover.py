"""Rehearse migration and recovery on isolated SQLite; never connects to production D1."""

from __future__ import annotations

import argparse
import base64
import hashlib
import json
import sqlite3
import uuid
from contextlib import closing
from datetime import date, timedelta
from pathlib import Path

from cloudflare.assess_import import ROOT, fingerprints, read_json
from cloudflare.local_d1 import LocalD1
from cloudflare.prepare_read_release import encoded
from cloudflare.rehearse_import import existing_data, local_path
from cloudflare.rehearse_production_import import PUBLISHED, load_plan
from cloudflare.stage_production_import import run as stage_baseline_run


def stage_baseline(package: Path, work: Path, *, day: str = "2026-11-14", max_days: int = 20) -> dict:
    """Use the real bounded staging protocol, including its durable receipts and daily reservations."""
    work = local_path(work)
    if work.exists():
        raise ValueError("Use a fresh directory for the cutover rehearsal.")
    work.mkdir(parents=True)
    package, plan = load_plan(package)
    initial_day = date.fromisoformat(day)
    database = work / "database.sqlite"
    with LocalD1(database, day=day, initialize=True) as client:
        siblings = existing_data(client.db)
        stage_baseline_run(package, client, initialize=True)
        interrupted = stage_baseline_run(package, client, apply=True, max_batches=2)
        if interrupted["appliedBatches"] != min(2, len(plan["batches"])):
            raise ValueError("The initial staging interruption did not match its requested boundary.")
        days, retries = [], []
        for number in range(max_days):
            client.day = (initial_day + timedelta(days=number)).isoformat()
            result = stage_baseline_run(package, client, apply=True)
            if result["status"] == "daily_budget":
                retry = stage_baseline_run(package, client, apply=True)
                if (retry["appliedBatches"] or retry["measuredWritesThisRun"]
                        or retry["writesByDay"] != result["writesByDay"]):
                    raise ValueError("A same-day retry changed data or renewed its allowance.")
                retries.append({"day": client.day, "appliedBatches": 0, "mutationWrites": 0})
            days.append({"day": client.day, "nextBatch": result["nextBatch"], "status": result["status"]})
            if result["status"] == "staged":
                break
        else:
            raise ValueError("The local historical import exceeded its simulated-day bound.")
        if existing_data(client.db) != siblings or client.db.execute("PRAGMA foreign_key_check").fetchone():
            raise ValueError("Historical staging changed another site or violated a foreign key.")
        pointers = client.db.execute("SELECT COUNT(*) FROM wta_snapshots WHERE kind IN (?,?,?)",
                                     tuple(PUBLISHED)).fetchone()[0]
        if pointers:
            raise ValueError("Historical staging unexpectedly activated a release.")
        report = {"schemaVersion": 1, "localOnly": True, "remoteDataChanged": False,
                  "database": str(database), "importId": plan["importId"], "completed": True,
                  "lastSimulatedDay": client.day, "days": days, "sameDayRetries": retries,
                  "nextBatch": result["nextBatch"], "totalBatches": len(plan["batches"]),
                  "writesByDay": result["writesByDay"], "otherSitesUnchanged": True,
                  "publicationPointers": pointers, "foreignKeysValid": True,
                  "metadataScope": "SQLite transaction simulation, not Cloudflare billing or runtime evidence"}
    (work / "historical-staging.json").write_bytes(encoded(report))
    return report


def _sha(path: Path) -> str:
    with path.open("rb") as handle:
        return hashlib.file_digest(handle, "sha256").hexdigest()


class _CheckpointClient:
    """Read the simulated accepted checkpoint, including its exact immutable ranking mirror."""

    origin = "https://tennis-wta-api.schiter-tomas.workers.dev"

    def __init__(self, client: LocalD1, release: dict):
        self.client, self.release = client, release

    def _saved(self, kind, scope="global"):
        row = self.client.db.execute("SELECT payload_json FROM wta_snapshots WHERE kind=? AND scope=?",
                                     (kind, scope)).fetchone()
        if row is None:
            raise ValueError("A simulated accepted checkpoint record is missing.")
        return json.loads(row[0])

    def call(self, method, path, *, public=False):
        if method != "GET":
            raise ValueError("Website rehearsal cannot mutate the simulated checkpoint.")
        if public and path == "/wtarg/v1/manifest":
            return self._saved("wtarg:read_manifest", self._saved("wtarg:read_current")["releaseId"])
        pointer = self._saved("wtarg:source_current")
        source = self._saved("wtarg:source_manifest", pointer.get("checkpointId", pointer["sourceVersion"]))
        if path == "/source":
            return {"manifest": source}
        if path.startswith("/source/blobs/"):
            checksum = path.rsplit("/", 1)[-1]
            files = [item for item in source["files"] if any(part["sha256"] == checksum for part in item["parts"])]
            if not files:
                raise ValueError("The website requested a blob outside its accepted checkpoint.")
            if files[0].get("storage") == "ranking-assets":
                raw = (Path(self.release["rankingMirror"]["assets"]) / "source" / (checksum + ".bin")).read_bytes()
                return {"sha256": checksum, "bytes": len(raw), "base64": base64.b64encode(raw).decode("ascii")}
            return self._saved("wtarg:source_blob", checksum)
        raise ValueError("Unexpected endpoint in the isolated website rehearsal.")


def exercise(package: Path, cutover_package: Path, baseline: Path, *, release_path: Path | None = None) -> dict:
    """Copy a completed local baseline, rehearse acceptance, then restore its exact canonical state."""
    from cloudflare import build_website, cutover_release, cutover_store
    from cloudflare.catchup_package import load_package

    package, initial = load_plan(package)
    cutover_package, plan = load_package(cutover_package)
    baseline = local_path(baseline)
    original = read_json(baseline / "historical-staging.json")
    if (original.get("localOnly") is not True or original.get("completed") is not True
            or original.get("importId") != initial["importId"] or plan["importId"] != initial["importId"]):
        raise ValueError("The cutover rehearsal requires its complete isolated historical baseline.")
    source_database = local_path(Path(original["database"]))
    source_sha, repository_sources = _sha(source_database), fingerprints(ROOT / "data")
    work = local_path(baseline / "exercises" / uuid.uuid4().hex)
    work.mkdir(parents=True, exist_ok=False)
    database = work / "database.sqlite"
    with (
        closing(sqlite3.connect(source_database.as_uri() + "?mode=ro", uri=True)) as before,
        closing(sqlite3.connect(database)) as following,
    ):
        before.backup(following)
    if release_path is None:
        release_path = Path(cutover_release.prepare_release(cutover_package)["output"])
    release_path, release, _, _ = cutover_release.load_release(release_path, cutover_package)
    notes, retries = [], []

    def drive(client, action, success, changed_key):
        for _ in range(30):
            result = action()
            notes.append({"day": client.day, "status": result["status"],
                          "changed": result.get(changed_key, 0)})
            if result["status"] == success:
                return result
            if result["status"] != "daily_budget":
                raise ValueError("Unexpected phase in the bounded cutover rehearsal.")
            writes = client.mutation_writes
            retry = action()
            if retry["status"] != "daily_budget" or client.mutation_writes != writes:
                raise ValueError("A quota-stopped retry changed data or its durable reservations.")
            retries.append({"day": client.day, "mutationWrites": 0})
            client.day = (date.fromisoformat(client.day) + timedelta(days=1)).isoformat()
        raise ValueError("The cutover rehearsal exceeded its simulated-day bound.")

    with LocalD1(database, day=original["lastSimulatedDay"]) as client:
        siblings = existing_data(client.db)
        writes = client.mutation_writes
        cutover_store.run(cutover_package, client)
        if client.mutation_writes != writes:
            raise ValueError("The default cutover command unexpectedly wrote data.")
        interruption = cutover_store.run(cutover_package, client, apply=True, max_batches=2)
        if interruption["status"] not in {"paused", "staged", "daily_budget"}:
            raise ValueError("Canonical catch-up could not be interrupted safely.")
        staged = drive(client, lambda: cutover_store.run(cutover_package, client, apply=True),
                       "staged", "changedBatches")
        cutover_release.accept(cutover_package, client, release_path, apply=True, max_rows=1)
        drive(client, lambda: cutover_release.accept(cutover_package, client, release_path, apply=True),
              "accepted", "appliedRows")
        accepted_state = cutover_store.read_state(client, plan["planId"])
        verified_release = cutover_release.validate_release(client, release_path, cutover_package)
        writes = client.mutation_writes
        retry = cutover_release.accept(cutover_package, client, release_path, apply=True)
        if retry.get("applied") is not False or client.mutation_writes != writes:
            raise ValueError("Accepted-release retry changed data or charged another reservation.")
        website = build_website.prepare(work / "website", _CheckpointClient(client, release))
        website.update(localFixtureOnly=True, productionAcceptedCheckpoint=False)
        (work / "website-build.json").write_bytes(encoded(website))
        (build_website.LOCAL / "website-build-latest.json").write_bytes(encoded(website))
        with closing(sqlite3.connect(work / "accepted.sqlite")) as accepted:
            client.db.backup(accepted)
        rolled_back = drive(client, lambda: cutover_store.run(cutover_package, client, rollback=True),
                            "rolled_back", "changedBatches")
        cutover_store.validate_canonical_state(client, plan, after=False)
        pointers = client.db.execute("SELECT COUNT(*) FROM wta_snapshots WHERE kind IN (?,?,?)",
                                     tuple(PUBLISHED)).fetchone()[0]
        if pointers or cutover_store.raw_snapshot(client, cutover_store.LOCK) is not None:
            raise ValueError("Completed rollback retained an active pointer or maintenance lock.")
        if existing_data(client.db) != siblings or client.db.execute("PRAGMA foreign_key_check").fetchone():
            raise ValueError("Cutover or recovery changed another site or violated a foreign key.")
        if _sha(source_database) != source_sha or fingerprints(ROOT / "data") != repository_sources:
            raise ValueError("The original baseline or repository data changed during rehearsal.")
        report = {"schemaVersion": 1, "localOnly": True, "remoteDataChanged": False,
                  "output": str(work), "database": str(database), "cutoverPackage": str(cutover_package),
                  "release": str(release_path), "planId": plan["planId"], "importId": initial["importId"],
                  "canonicalOperations": plan["totalOperations"], "canonicalBatches": len(plan["batches"]),
                  "estimatedCanonicalWrites": plan["estimatedWrites"], "phases": notes, "sameDayRetries": retries,
                  "forwardReservations": accepted_state["writesByDay"],
                  "allReservations": rolled_back["writesByDay"], "stagedNextBatch": staged["nextBatch"],
                  "rollbackUndoneBatches": rolled_back["undoneBatches"], "releaseVerified": True,
                  "publicResources": len(verified_release["manifest"]["resources"]),
                  "restoredSourceFiles": len(verified_release["sourceManifest"]["files"]),
                  "website": website, "acceptedRetryMutationWrites": 0, "rollbackVerified": True,
                  "originalBaselineUnchanged": True, "repositoryDataUnchanged": True, "otherSitesUnchanged": True,
                  "finalPublicationPointers": 0, "finalMaintenanceLock": False, "foreignKeysValid": True,
                  "metadataScope": "SQLite transaction simulation, not Cloudflare billing or runtime evidence"}
    (work / "rehearsal.json").write_bytes(encoded(report))
    (ROOT / "cloudflare/.local/cutover-rehearsal-latest.json").write_bytes(encoded(report))
    return report


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--package", type=Path, required=True)
    parser.add_argument("--catchup-package", type=Path, required=True)
    parser.add_argument("--baseline", type=Path, help="Reuse a completed isolated historical-staging rehearsal.")
    parser.add_argument("--release", type=Path, help="Reuse an exact prepared offline release.")
    arguments = parser.parse_args()
    baseline = arguments.baseline
    if baseline is None:
        baseline = ROOT / "cloudflare/.local/cutover-rehearsals" / uuid.uuid4().hex
        stage_baseline(arguments.package, baseline)
    report = exercise(arguments.package, arguments.catchup_package, baseline, release_path=arguments.release)
    print(json.dumps(report, indent=2))


if __name__ == "__main__":
    main()
