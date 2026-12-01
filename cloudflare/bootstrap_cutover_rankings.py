"""Prepare the reviewed final ranking dataset without an accepted collector checkpoint."""

from __future__ import annotations

import argparse
import json
import os
import re
import subprocess
import uuid
from datetime import datetime
from pathlib import Path

from cloudflare.assess_import import ROOT, fingerprints, read_json
from cloudflare.build_website import _render
from cloudflare.collector_delta import normalized_model
from cloudflare.cutover_provenance import CODE_SUFFIXES, WORKFLOW, _source_revision
from cloudflare.cutover_release import verify_published_ranking
from cloudflare.prepare_read_release import digest, encoded, resources_from_site
from cloudflare.ranking_assets import _checked_package, build_ranking_assets, publish_ranking_assets
from cloudflare.rehearse_import import local_path
from cloudflare.source_checkpoint import (
    MAX_FILE_BYTES,
    MAX_TOTAL_BYTES,
    authored_names,
    checkpoint_sources,
    source_names,
    validate_ranking_reference,
)
from time_utils import utc_now

API = "https://tennis-wta-api.schiter-tomas.workers.dev"
HASH = re.compile(r"[a-f0-9]{64}")
REVISION = re.compile(r"[a-f0-9]{40}")


def _git(*arguments: str) -> bytes:
    environment = {name: value for name, value in os.environ.items()
                   if not name.startswith(("CLOUDFLARE_", "WTARG_"))}
    try:
        result = subprocess.run(["git", *arguments], cwd=ROOT, env=environment, capture_output=True,
                                stdin=subprocess.DEVNULL, timeout=60, check=False)
    except (OSError, subprocess.TimeoutExpired):
        raise ValueError("The reviewed Git snapshot could not be inspected.") from None
    if result.returncode:
        raise ValueError("The reviewed Git snapshot is unavailable.")
    return result.stdout


def _text(*arguments: str) -> str:
    return _git(*arguments).decode("utf-8").strip()


def _checkout(revision: str, state_commit: str):
    if not REVISION.fullmatch(revision) or not REVISION.fullmatch(state_commit):
        raise ValueError("Reviewed code and data-state inputs must be exact Git commit IDs.")
    if _text("rev-parse", "HEAD") != revision or _text("status", "--porcelain=v1", "--untracked-files=all"):
        raise ValueError("Ranking bootstrap requires a clean checkout of the exact reviewed code revision.")
    if any(_text("cat-file", "-t", commit) != "commit" for commit in (revision, state_commit)):
        raise ValueError("The reviewed code or data-state object is not a commit.")
    producing = _source_revision(_text("show", "-s", "--format=%B", state_commit))
    if _text("cat-file", "-t", producing) != "commit":
        raise ValueError("The recorded producing code is not an available Git commit.")
    if producing != revision:
        changed = _git("diff", "--name-only", "--no-renames", "-z", producing, revision, "--")
        paths = changed.decode("utf-8").split("\0")
        if any(name and not name.startswith("data/")
               and (Path(name).suffix in CODE_SUFFIXES or name in {WORKFLOW, "requirements.txt", ".python-version"})
               for name in paths):
            raise ValueError("The final data-state commit belongs to different producing code.")


def _head(revision: str, default_branch: str):
    if (not default_branch or any(char.isspace() for char in default_branch)
            or default_branch.startswith("-") or ".." in default_branch):
        raise ValueError("The default branch is invalid.")
    if os.environ.get("GITHUB_REF", "refs/heads/" + default_branch) != "refs/heads/" + default_branch:
        raise ValueError("Ranking bootstrap publication is restricted to the default branch.")
    if os.environ.get("GITHUB_SHA", revision) != revision:
        raise ValueError("The workflow revision differs from its reviewed ranking inputs.")
    result = _text("ls-remote", "--heads", "origin", "refs/heads/" + default_branch).split()
    if result != [revision, "refs/heads/" + default_branch]:
        raise ValueError("The reviewed source was superseded before ranking publication.")


def _blob(commit: str, name: str) -> bytes:
    if name in {".", ".."} or not re.fullmatch(r"[a-z0-9_.-]+", name):
        raise ValueError("A source filename is unsafe.")
    reference = commit + ":data/" + name
    try:
        size = int(_text("cat-file", "-s", reference))
    except ValueError:
        raise ValueError("A frozen source blob has no valid size.") from None
    if not 0 < size <= MAX_FILE_BYTES:
        raise ValueError("A frozen source blob exceeds its checkpoint bound.")
    raw = _git("show", reference)
    if len(raw) != size:
        raise ValueError("The immutable Git source size changed during restoration.")
    return raw


def _inputs(revision: str, state_commit: str, source_fingerprint: str, captured_at: str,
            normalized_at: str, expected_bundle_id: str) -> dict:
    if not HASH.fullmatch(source_fingerprint) or not HASH.fullmatch(expected_bundle_id):
        raise ValueError("The frozen source and expected ranking bundle require exact SHA-256 identities.")
    instants = []
    for value in (captured_at, normalized_at):
        try:
            instant = datetime.fromisoformat(value.replace("Z", "+00:00"))
        except (AttributeError, ValueError):
            raise ValueError("Ranking bootstrap instants must be timezone-aware ISO timestamps.") from None
        if instant.tzinfo is None or instant.utcoffset() is None:
            raise ValueError("Ranking bootstrap instants must be timezone-aware ISO timestamps.")
        instants.append(instant)
    if instants[0] < instants[1]:
        raise ValueError("The final source snapshot predates its normalization baseline.")
    _checkout(revision, state_commit)
    return {"sourceRevision": revision, "dataStateCommit": state_commit, "sourceFingerprint": source_fingerprint,
            "capturedAt": captured_at, "normalizedAt": normalized_at, "expectedBundleId": expected_bundle_id}


def prepare(*, revision: str, data_state_commit: str, source_fingerprint: str, captured_at: str,
            normalized_at: str, expected_bundle_id: str, output: Path | None = None, renderer=None) -> dict:
    inputs = _inputs(revision, data_state_commit, source_fingerprint, captured_at, normalized_at, expected_bundle_id)
    work = local_path(output or ROOT / "cloudflare/.local/bootstrap-rankings" / uuid.uuid4().hex)
    if work.exists():
        raise ValueError("Ranking bootstrap preparation needs a fresh isolated output directory.")
    data = work / "data"
    data.mkdir(parents=True)
    authored = authored_names() - {"player_aliases_wta_itf.json"}
    total = 0
    for name in sorted(source_names()):
        commit = revision if name in authored else data_state_commit
        raw = _blob(commit, name)
        total += len(raw)
        if total > MAX_TOTAL_BYTES:
            raise ValueError("Frozen source files exceed the total checkpoint bound.")
        with (data / name).open("xb") as handle:
            handle.write(raw)
    original = fingerprints(data)
    if digest(encoded(original)) != source_fingerprint:
        raise ValueError("Restored Git source bytes differ from the reviewed final source fingerprint.")
    source, _ = checkpoint_sources(data, revision, normalized_at=normalized_at, captured_at=captured_at,
                                    external_rankings=True)
    model = normalized_model(data, work / "models", normalized_at)
    site = work / "site"
    (renderer or _render)(data, site, captured_at, API)
    resources = resources_from_site(site)
    ranking = build_ranking_assets(data, resources, source, model.parent, work / "rankings")
    _checked_package(ranking)
    if ranking["bundle_id"] != expected_bundle_id:
        raise ValueError("Prepared rankings differ from the expected reviewed bundle; nothing was published.")
    if fingerprints(data) != original:
        raise ValueError("Frozen ranking bootstrap sources changed during preparation.")
    _checkout(revision, data_state_commit)
    report = {"schemaVersion": 1, "inputs": inputs, "output": str(work), "sourceManifest": source,
              "rankingPackage": ranking, "providersFetched": False, "published": False}
    (work / "bootstrap-rankings.json").write_bytes(encoded(report))
    return report


def publish_prepared(path: Path, *, inputs: dict, default_branch: str = "main", publisher=None, verifier=None) -> dict:
    path = local_path(path)
    report = read_json(path)
    if report.get("schemaVersion") != 1 or report.get("inputs") != inputs:
        raise ValueError("Prepared ranking inputs differ from the explicit reviewed workflow inputs.")
    _inputs(inputs["sourceRevision"], inputs["dataStateCommit"], inputs["sourceFingerprint"],
            inputs["capturedAt"], inputs["normalizedAt"], inputs["expectedBundleId"])
    work = local_path(Path(report["output"]))
    if path != work / "bootstrap-rankings.json":
        raise ValueError("Prepared ranking metadata must stay in its isolated source directory.")
    source = report["sourceManifest"]
    original = fingerprints(work / "data")
    if (source["sourceVersion"] != inputs["sourceFingerprint"] or digest(encoded(original)) != source["sourceVersion"]
            or source["sourceRevision"] != inputs["sourceRevision"]
            or source["capturedAt"] != inputs["capturedAt"] or source["normalizedAt"] != inputs["normalizedAt"]):
        raise ValueError("Prepared ranking sources changed before publication.")
    ranking = report["rankingPackage"]
    _checked_package(ranking)
    if ranking["bundle_id"] != inputs["expectedBundleId"]:
        raise ValueError("The prepared ranking bundle is not the explicitly reviewed bundle.")
    _head(inputs["sourceRevision"], default_branch)
    reference = (publisher or publish_ranking_assets)(ranking, inputs["sourceRevision"])
    validate_ranking_reference(reference)
    if reference["bundleId"] != inputs["expectedBundleId"]:
        raise ValueError("The ranking publisher returned a different immutable bundle.")
    verified = (verifier or verify_published_ranking)({"rankingMirror": ranking,
                                                     "sourceManifest": {**source, "rankingAssets": reference}})
    if verified != {"filesVerified": ranking["files"], "bytesVerified": ranking["bytes"]}:
        raise ValueError("Ranking publication was not completely verified; no accepted reference was saved.")
    _head(inputs["sourceRevision"], default_branch)
    if fingerprints(work / "data") != original:
        raise ValueError("Frozen source bytes changed while ranking files were being published.")
    proof = {"schemaVersion": 1, "verified": True, "checkedAt": utc_now().isoformat(), "reference": reference,
             **verified, "filesExpected": ranking["files"], "bytesExpected": ranking["bytes"]}
    publication = work / "publication"
    publication.mkdir(exist_ok=False)
    (publication / "ranking-production-reference.json").write_bytes(encoded(reference))
    (publication / "ranking-deployment-verification.json").write_bytes(encoded(proof))
    return {"published": True, "bundleId": inputs["expectedBundleId"], "reference": reference,
            "filesVerified": ranking["files"], "bytesVerified": ranking["bytes"], "output": str(publication)}


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--revision", required=True)
    parser.add_argument("--data-state-commit", required=True)
    parser.add_argument("--source-fingerprint", required=True)
    parser.add_argument("--captured-at", required=True)
    parser.add_argument("--normalized-at", required=True)
    parser.add_argument("--expected-bundle-id", required=True)
    parser.add_argument("--output", type=Path)
    parser.add_argument("--prepared", type=Path)
    parser.add_argument("--publish", action="store_true")
    parser.add_argument("--default-branch", default="main")
    arguments = parser.parse_args()
    inputs = _inputs(arguments.revision, arguments.data_state_commit, arguments.source_fingerprint,
                     arguments.captured_at, arguments.normalized_at, arguments.expected_bundle_id)
    if arguments.prepared:
        path = arguments.prepared
        if not arguments.publish:
            parser.error("--prepared is only used with an explicit --publish operation")
    else:
        report = prepare(revision=arguments.revision, data_state_commit=arguments.data_state_commit,
                         source_fingerprint=arguments.source_fingerprint, captured_at=arguments.captured_at,
                         normalized_at=arguments.normalized_at, expected_bundle_id=arguments.expected_bundle_id,
                         output=arguments.output)
        path = Path(report["output"]) / "bootstrap-rankings.json"
    result = publish_prepared(path, inputs=inputs, default_branch=arguments.default_branch) if arguments.publish else \
             {"published": False, "bundleId": arguments.expected_bundle_id, "report": str(path)}
    print(json.dumps(result, indent=2))


if __name__ == "__main__":
    main()
