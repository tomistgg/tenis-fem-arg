"""Seal reviewed WTARG cutovers using exact Git sources and independent GitHub evidence."""

from __future__ import annotations

import argparse
import json
import os
import re
import shutil
import subprocess
import urllib.error
import urllib.request
from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager
from datetime import datetime, timedelta
from pathlib import Path

from cloudflare.assess_import import ROOT, fingerprints, read_json
from cloudflare.prepare_read_release import digest, encoded
from cloudflare.rehearse_import import local_path
from cloudflare.source_checkpoint import authored_names, validate_manifest, validate_ranking_reference

REPOSITORY = "tomistgg/tenis-fem-arg"
WORKFLOW = ".github/workflows/hourly-update.yml"
PREFIX = "/repos/" + REPOSITORY
SHA = re.compile(r"[a-f0-9]{40}")
LIVE_STATUSES = ("in_progress", "queued", "waiting", "pending", "requested")
REQUIRED_STEPS = {"Require a promotable transaction", "Gate the exact refreshed data and deploy artifact",
                  "Save validated data on the dedicated state branch"}
CODE_SUFFIXES = {".py", ".js", ".mjs", ".cjs", ".css", ".html", ".sql", ".json", ".toml", ".lock", ".yml", ".yaml"}
MAX_RESPONSE_BYTES = 2_000_000
CLOCK_SKEW = timedelta(seconds=10)


def _git(*arguments: str) -> bytes:
    result = subprocess.run(["git", *arguments], cwd=ROOT, stdin=subprocess.DEVNULL,
                            capture_output=True, timeout=30, check=False)
    if result.returncode or len(result.stdout) > 128 * 1024 * 1024:
        raise ValueError("A required reviewed Git object is unavailable; provenance was not accepted.")
    return result.stdout


def _text(*arguments: str) -> str:
    return _git(*arguments).decode("utf-8").strip()


def _blob(revision: str, name: str) -> bytes:
    return _git("show", revision + ":" + name)


def _current_contracts() -> dict:
    from cloudflare.prepare_catchup import _contracts

    return _contracts()


def _application_version() -> str:
    from html_generator import frontend_application_version

    return frontend_application_version()


def _source_revision(message: str) -> str:
    revisions = re.findall(r"^Source revision: ([a-f0-9]{40})$", message, re.MULTILINE)
    if len(revisions) != 1:
        raise ValueError("The final data-state commit lacks one unambiguous producing Source revision.")
    return revisions[0]


def _instant(value) -> datetime:
    if not isinstance(value, str):
        raise ValueError("The producing workflow lacks an exact timestamped state-save proof.")
    try:
        stamp = datetime.fromisoformat(value.replace("Z", "+00:00"))
    except ValueError:
        raise ValueError("The producing workflow contains an invalid state-save timestamp.") from None
    if stamp.utcoffset() is None:
        raise ValueError("The producing workflow state-save timestamps must include a timezone.")
    return stamp


def _local_proof(package: Path, plan: dict, commit: str, workflow_run: int) -> dict:
    # A dirty checkout must fail before opening any credential store or network connection.
    if _text("status", "--porcelain=v1", "--untracked-files=all"):
        raise ValueError("Production sealing requires a clean, committed reviewed checkout.")
    reviewed = _text("rev-parse", "HEAD")
    if (not SHA.fullmatch(str(commit)) or type(workflow_run) is not int or workflow_run <= 0
            or not SHA.fullmatch(reviewed) or reviewed != plan.get("sourceRevision")
            or reviewed != plan.get("gitHead") or plan.get("contractHashes") != _current_contracts()
            or plan.get("applicationVersion") != _application_version()):
        raise ValueError("The production source revision, code fingerprints or workflow identity changed.")
    if _text("rev-parse", commit + "^{commit}") != commit:
        raise ValueError("The final data-state commit identity is unavailable.")
    message = _text("show", "-s", "--format=%B", commit)
    producing = _source_revision(message)
    if _text("rev-parse", producing + "^{commit}") != producing:
        raise ValueError("The legacy producing revision is unavailable.")
    tree = _text("rev-parse", commit + "^{tree}")
    if not SHA.fullmatch(tree):
        raise ValueError("The final data-state tree identity is invalid.")
    paths = _git("ls-files", "-z").decode("utf-8").split("\0")
    code_paths = {name for name in paths if name and not name.startswith("data/")
                  and (Path(name).suffix in CODE_SUFFIXES or name in {"requirements.txt", ".python-version"})}
    code_paths.add(WORKFLOW)
    if not code_paths:
        raise ValueError("The reviewed executable source inventory is unavailable.")
    for name in sorted(code_paths):
        if _blob(producing, name) != _blob(reviewed, name):
            raise ValueError("The producing code differs from the reviewed code; refresh under the reviewed revision.")
    for name, checksum in plan["contractHashes"].items():
        path = (ROOT.parent / name).resolve()
        if (not path.is_relative_to(ROOT.parent.resolve()) or not path.is_file()
                or digest(path.read_bytes()) != checksum):
            raise ValueError("A reviewed normalization or schema contract changed.")
        if (path.is_relative_to(ROOT.resolve())
                and digest(_blob(reviewed, path.relative_to(ROOT).as_posix())) != checksum):
            raise ValueError("A code fingerprint is not committed in the reviewed revision.")
    source = validate_manifest(read_json(package / "source-manifest.json"))
    snapshot = local_path(Path(plan["sourceSnapshot"]))
    expected = [{"name": item["name"], "bytes": item["rawBytes"], "sha256": item["rawSha256"]}
                for item in source["files"]]
    if (source.get("inventoryVersion") != 2 or source["sourceVersion"] != plan.get("afterSourceVersion")
            or source["sourceRevision"] != reviewed or fingerprints(snapshot) != expected):
        raise ValueError("The final frozen source generation changed.")
    overlays = {}
    authored = authored_names()
    for item in expected:
        name = item["name"]
        state_bytes = _blob(commit, "data/" + name)
        wanted = _blob(reviewed, "data/" + name) if name in authored else state_bytes
        if digest(wanted) != item["sha256"] or len(wanted) != item["bytes"]:
            if name == "player_aliases_wta_itf.json":
                raise ValueError("The registry differs from data-state; an explicit identity migration is required.")
            raise ValueError("The frozen sources differ from final data-state and the reviewed authored overlay.")
        if name in authored and state_bytes != wanted:
            overlays[name] = {"dataStateSha256": digest(state_bytes), "reviewedSha256": digest(wanted)}
    identity = digest(_blob(reviewed, "data/player_aliases_wta_itf.json"))
    return {"schemaVersion": 1, "status": "validated", "sourceRevision": reviewed,
            "legacySourceRevision": producing, "sourceFingerprint": source["sourceVersion"],
            "dataStateCommit": commit, "dataStateTree": tree, "successfulWorkflowRun": workflow_run,
            "reviewedIdentityHash": identity, "authoredOverlays": overlays,
            "contractFingerprint": digest(encoded(plan["contractHashes"])),
            "applicationVersion": plan["applicationVersion"]}


def _token() -> str:
    token = os.environ.get("GH_TOKEN") or os.environ.get("GITHUB_TOKEN")
    if not token:
        environment = dict(os.environ, GIT_TERMINAL_PROMPT="0", GCM_INTERACTIVE="Never", GCM_GUI_PROMPT="0")
        result = subprocess.run(["git", "-c", "credential.interactive=false", "credential", "fill"], cwd=ROOT,
                                input="protocol=https\nhost=github.com\n\n", capture_output=True, text=True,
                                encoding="utf-8", env=environment, timeout=30, check=False)
        if result.returncode or len(result.stdout) > 16384:
            raise ValueError("Read-only GitHub authentication is unavailable.")
        credential = dict(line.split("=", 1) for line in result.stdout.splitlines() if "=" in line)
        token = credential.get("password")
    if (not isinstance(token, str) or not 1 <= len(token) <= 4096
            or not token.isascii() or any(ord(character) < 33 or ord(character) > 126 for character in token)):
        raise ValueError("Read-only GitHub authentication is unavailable.")
    return token


class _NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, request, fp, code, message, headers, newurl):
        return None


class _GitHub:
    def __init__(self, token: str):
        self.token = token

    def get(self, path: str):
        if (not path.startswith(PREFIX + "/") or "#" in path or "\\" in path
                or any(ord(character) < 33 or ord(character) > 126 for character in path)):
            raise ValueError("GitHub provenance requests require the fixed repository API origin.")
        request = urllib.request.Request("https://api.github.com" + path, headers={
            "Authorization": "Bearer " + self.token, "Accept": "application/vnd.github+json",
            "X-GitHub-Api-Version": "2022-11-28", "User-Agent": "WTARG-cutover-verifier",
        })
        try:
            with urllib.request.build_opener(_NoRedirect()).open(request, timeout=20) as response:
                body = response.read(MAX_RESPONSE_BYTES + 1)
                if response.status != 200 or len(body) > MAX_RESPONSE_BYTES:
                    raise ValueError("The GitHub provenance response is incomplete or too large.")
                payload = json.loads(body.decode("utf-8"))
                if not isinstance(payload, dict):
                    raise ValueError("The GitHub provenance response has an invalid shape.")
                return payload
        except (OSError, urllib.error.URLError, UnicodeError, json.JSONDecodeError):
            raise ValueError("GitHub provenance could not be verified; no mutation is permitted.") from None


@contextmanager
def _github():
    client = _GitHub(_token())
    try:
        yield client
    finally:
        client.token = ""


def _remote_proof(local: dict, *, recovery: bool, recorded: dict | None = None) -> dict:
    with _github() as api:
        workflow = api.get(PREFIX + "/actions/workflows/hourly-update.yml")
        if (workflow.get("path") != WORKFLOW or workflow.get("state") != "disabled_manually"
                or type(workflow.get("id")) is not int or workflow["id"] <= 0):
            raise ValueError("The legacy workflow must be explicitly paused before a cutover operation.")
        with ThreadPoolExecutor(max_workers=len(LIVE_STATUSES)) as executor:
            active = list(executor.map(lambda status: api.get(
                PREFIX + "/actions/workflows/hourly-update.yml/runs?status=" + status + "&per_page=1",
            ), LIVE_STATUSES))
        if any(type(item.get("total_count")) is not int or item["total_count"] != 0 for item in active):
            raise ValueError("An active legacy workflow must finish before a cutover operation.")
        run_id = local["successfulWorkflowRun"]
        run_path = PREFIX + "/actions/runs/" + str(run_id)
        if recovery:
            attempt = (recorded or {}).get("workflowAttempt")
            if type(attempt) is not int or attempt <= 0:
                raise ValueError("Historical recovery requires the recorded successful workflow attempt.")
            run_path += "/attempts/" + str(attempt)
        run = api.get(run_path)
        if (run.get("id") != run_id or run.get("workflow_id") != workflow["id"] or run.get("path") != WORKFLOW
                or run.get("repository", {}).get("full_name") != REPOSITORY
                or run.get("head_repository", {}).get("full_name") != REPOSITORY
                or run.get("head_sha") != local["legacySourceRevision"] or run.get("head_branch") != "main"
                or run.get("status") != "completed" or run.get("conclusion") != "success"
                or type(run.get("run_attempt")) is not int or run["run_attempt"] <= 0):
            raise ValueError("The producing GitHub workflow run is not the verified successful source run.")
        attempt = run["run_attempt"]
        if recovery and attempt != recorded["workflowAttempt"]:
            raise ValueError("The historical workflow attempt differs from the recovery evidence.")
        jobs = api.get(PREFIX + f"/actions/runs/{run_id}/attempts/{attempt}/jobs?per_page=100")
        entries = jobs.get("jobs")
        if (not isinstance(entries, list) or type(jobs.get("total_count")) is not int
                or jobs["total_count"] != len(entries) or not 1 <= len(entries) <= 100):
            raise ValueError("The producing workflow job inventory is incomplete.")
        matching = [job for job in entries if job.get("name") == "refresh-build-upload"]
        if (len(matching) != 1 or matching[0].get("status") != "completed"
                or matching[0].get("conclusion") != "success" or matching[0].get("run_id") != run_id
                or matching[0].get("head_sha") != local["legacySourceRevision"]
                or type(matching[0].get("id")) is not int or matching[0]["id"] <= 0):
            raise ValueError("The producing refresh-build-upload job did not complete successfully.")
        steps = matching[0].get("steps")
        if not isinstance(steps, list) or len(steps) > 100:
            raise ValueError("The producing workflow steps are unavailable.")
        confirmed_steps = {}
        for name in REQUIRED_STEPS:
            selected = [step for step in steps if step.get("name") == name]
            if (len(selected) != 1 or selected[0].get("status") != "completed"
                    or selected[0].get("conclusion") != "success"):
                raise ValueError("The producing workflow lacks successful validation and promotion steps.")
            confirmed_steps[name] = selected[0]
        commit = api.get(PREFIX + "/git/commits/" + local["dataStateCommit"])
        if (commit.get("sha") != local["dataStateCommit"] or commit.get("tree", {}).get("sha") != local["dataStateTree"]
                or _source_revision(str(commit.get("message", ""))) != local["legacySourceRevision"]):
            raise ValueError("GitHub does not confirm the retained data-state commit and tree.")
        saved = confirmed_steps["Save validated data on the dedicated state branch"]
        started, finished = _instant(saved.get("started_at")), _instant(saved.get("completed_at"))
        producer_started = _instant(matching[0].get("started_at"))
        created = _instant(commit.get("committer", {}).get("date"))
        # Bind this commit to this successful save, allowing only small runner/API clock skew.
        if finished < started or not started - CLOCK_SKEW <= created <= finished + CLOCK_SKEW:
            raise ValueError("The data-state commit was not created by the successful validated state-save step.")
        if producer_started > started:
            raise ValueError("The producing workflow job started after its validated state-save step.")
        if not recovery:
            state = api.get(PREFIX + "/git/ref/heads/data-state")
            main = api.get(PREFIX + "/git/ref/heads/main")
            if (state.get("object", {}).get("sha") != local["dataStateCommit"]
                    or main.get("object", {}).get("sha") != local["sourceRevision"]):
                raise ValueError("The final data-state or reviewed main revision advanced; freeze a new generation.")
    return {**local, "workflowId": workflow["id"], "workflowAttempt": attempt,
            "workflowJobId": matching[0]["id"], "workflowPath": WORKFLOW, "repository": REPOSITORY,
            "workflowJobStartedAt": matching[0]["started_at"],
            "stateSaveStartedAt": saved["started_at"], "stateSaveCompletedAt": saved["completed_at"],
            "stateCommitCreatedAt": commit["committer"]["date"]}


def validate_production(package: Path, plan: dict, *, recovery: bool = False) -> None:
    proof = plan.get("finalLegacyStateProof")
    if (plan.get("localOnly") is not False or plan.get("reviewedProductionRevision") is not True
            or plan.get("requiresFinalDataStateProof") is not False or plan.get("activationBlocked") is not True
            or not isinstance(proof, dict) or proof.get("status") != "validated"):
        raise ValueError("A reviewed production cutover requires independently verified final legacy provenance.")
    local = _local_proof(package, plan, proof.get("dataStateCommit"), proof.get("successfulWorkflowRun"))
    fresh = _remote_proof(local, recovery=recovery, recorded=proof)
    if (fresh != proof or _local_proof(package, plan, proof.get("dataStateCommit"),
                                     proof.get("successfulWorkflowRun")) != local):
        raise ValueError("The recorded production provenance changed; prepare and review a new generation.")
    source = read_json(package / "source-manifest.json")
    if source.get("gitIdentityHash") != proof["reviewedIdentityHash"]:
        raise ValueError("The accepted identity authoring basis differs from the reviewed Git registry.")
    if source.get("matchHistorySince") != proof["workflowJobStartedAt"]:
        raise ValueError("The match-history boundary differs from the verified producing job start.")


def _attach_ranking_reference(source: dict, plan: dict, *, ranking_reference: Path | None,
                             ranking_proof: Path | None, ranking_package: Path | None) -> dict:
    supplied = (ranking_reference, ranking_proof, ranking_package)
    if not any(supplied):
        return source
    if not all(supplied):
        raise ValueError("Changed rankings require their prepared package, immutable reference and verification proof.")
    from cloudflare.cutover_release import _ranking_proof
    from cloudflare.ranking_assets import _checked_package

    reference = validate_ranking_reference(read_json(ranking_reference))
    mirror = read_json(ranking_package)
    core = _checked_package(mirror)
    expected = {item["name"]: {key: value for key, value in item.items() if key not in {"name", "storage"}}
                for item in source["files"] if item.get("storage") == "ranking-assets"}
    if (mirror.get("cutoverPlanId") != plan["planId"] or mirror.get("sourceVersion") != source["sourceVersion"]
            or mirror.get("sourceRevision") != source["sourceRevision"] or core["sources"] != expected):
        raise ValueError("The prepared ranking files differ from the exact frozen cutover sources.")
    _ranking_proof(reference, mirror, ranking_proof)
    return {**source, "rankingAssets": reference}


def seal_package(package: Path, output: Path, *, data_state_commit: str, workflow_run: int,
                 ranking_reference: Path | None = None, ranking_proof: Path | None = None,
                 ranking_package: Path | None = None) -> tuple[Path, dict]:
    from cloudflare.catchup_package import load_package

    package, plan = load_package(package)
    if plan.get("localOnly") is not True:
        raise ValueError("Production sealing starts from a fresh local rehearsal package.")
    output = local_path(output)
    if output.exists() or output.is_relative_to(package):
        raise ValueError("Production sealing requires a new isolated output; the reviewed package stays immutable.")
    local = _local_proof(package, plan, data_state_commit, workflow_run)
    source = _attach_ranking_reference(read_json(package / "source-manifest.json"), plan,
                                       ranking_reference=ranking_reference, ranking_proof=ranking_proof,
                                       ranking_package=ranking_package)
    proof = _remote_proof(local, recovery=False)
    source["matchHistorySince"] = proof["workflowJobStartedAt"]
    validate_manifest(source)
    output.mkdir(parents=True, exist_ok=False)
    names = {"effective-after.sqlite", *plan["artifactHashes"], *(item["path"] for item in plan["batches"])}
    for name in sorted(names):
        source_path = package / name
        if source_path.is_symlink() or not source_path.resolve().is_relative_to(package):
            raise ValueError("A production sealing input escaped its immutable package.")
        destination = output / name
        destination.parent.mkdir(parents=True, exist_ok=True)
        shutil.copyfile(source_path, destination)
    source["gitIdentityHash"] = proof["reviewedIdentityHash"]
    source_body = encoded(source)
    (output / "source-manifest.json").write_bytes(source_body)
    core = {key: value for key, value in plan.items() if key != "planId"}
    core.update(localOnly=False, reviewedProductionRevision=True, requiresFinalDataStateProof=False,
                finalLegacyStateProof=proof,
                artifactHashes={**plan["artifactHashes"], "source-manifest.json": digest(source_body)})
    sealed = {**core, "planId": digest(encoded(core))}
    with (output / "cutover-plan.json").open("xb") as handle:
        handle.write(encoded(sealed))
    return load_package(output)


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--package", type=Path, required=True)
    parser.add_argument("--output", type=Path, required=True)
    parser.add_argument("--data-state-commit", required=True)
    parser.add_argument("--workflow-run", type=int, required=True)
    parser.add_argument("--ranking-reference", type=Path)
    parser.add_argument("--ranking-proof", type=Path)
    parser.add_argument("--ranking-package", type=Path)
    args = parser.parse_args()
    path, plan = seal_package(args.package, args.output, data_state_commit=args.data_state_commit,
                              workflow_run=args.workflow_run, ranking_reference=args.ranking_reference,
                              ranking_proof=args.ranking_proof, ranking_package=args.ranking_package)
    print(json.dumps({"output": str(path), "planId": plan["planId"], "sourceRevision": plan["sourceRevision"],
                      "sourceVersion": plan["afterSourceVersion"], "productionProvenanceValidated": True,
                      "activationBlocked": True, "published": False}, indent=2))


if __name__ == "__main__":
    main()
