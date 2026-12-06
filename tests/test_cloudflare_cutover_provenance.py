"""Production preparation must prove Git/workflow provenance without trusting editable flags."""

import copy
import json
from contextlib import contextmanager
from pathlib import Path
from types import SimpleNamespace

import pytest

from cloudflare import catchup_package as packages
from cloudflare import cutover_provenance as provenance
from cloudflare import rehearse_import as legacy
from cloudflare import source_checkpoint as checkpoint
from cloudflare.prepare_read_release import digest, encoded

HEAD, PRODUCER, STATE, TREE = "c" * 40, "a" * 40, "b" * 40, "d" * 40
STAMP = "2026-11-15T00:00:00+00:00"


@pytest.fixture
def final_state(tmp_path, monkeypatch):
    root = tmp_path / "repo"
    root.mkdir()
    local = root / "cloudflare/.local"
    snapshot = local / "snapshot/data"
    snapshot.mkdir(parents=True)
    state_sources = {"player_aliases_wta_itf.json": b'[{"automatic_discovery":true}]\n',
                     "history.csv": b"match,date\noriginal,2026-11-14\n", "settings.json": b'{"reviewed":false}\n',
                     checkpoint.ITF_RANKING_FILE: b"{}\n"}
    reviewed_registry = b"[]\n"
    for name, body in state_sources.items():
        (snapshot / name).write_bytes(b'{"reviewed":true}\n' if name == "settings.json" else body)
    monkeypatch.setattr(legacy, "LOCAL", local)
    monkeypatch.setattr(provenance, "ROOT", root)
    monkeypatch.setattr(checkpoint, "source_names", lambda: set(state_sources) - {checkpoint.ITF_RANKING_FILE})
    monkeypatch.setattr(provenance, "authored_names", lambda: {"settings.json"})
    (root / "run.py").write_bytes(b"reviewed executable\n")
    contracts = {"repo/run.py": digest((root / "run.py").read_bytes())}
    monkeypatch.setattr(provenance, "_current_contracts", lambda: contracts)
    monkeypatch.setattr(provenance, "_application_version", lambda: "e" * 64)
    source, blobs = checkpoint.checkpoint_sources(snapshot, HEAD, normalized_at=STAMP, captured_at=STAMP)
    package = local / "package"
    package.mkdir()
    artifacts = {"source-manifest.json": encoded(source), "source-blobs.json": encoded(list(blobs.values())),
                 "schema.sql": b"reviewed schema\n"}
    for name, body in artifacts.items():
        (package / name).write_bytes(body)
    (package / "effective-after.sqlite").write_bytes(b"pinned local model fixture")
    plan = {"schemaVersion": 1, "sourceRevision": HEAD, "gitHead": HEAD,
            "contractHashes": contracts, "applicationVersion": "e" * 64,
            "afterSourceVersion": source["sourceVersion"], "sourceSnapshot": str(snapshot),
            "localOnly": True, "reviewedProductionRevision": False, "requiresFinalDataStateProof": True,
            "activationBlocked": True, "artifactHashes": {name: digest(body) for name, body in artifacts.items()},
            "batches": []}
    plan["planId"] = digest(encoded(plan))
    (package / "cutover-plan.json").write_bytes(encoded(plan))
    controls = {"dirty": False, "changed_code": False, "changed_json": False, "git_calls": [], "api_calls": []}

    def git(*arguments):
        controls["git_calls"].append(arguments)
        if arguments[0] == "status":
            return b" M run.py\n" if controls["dirty"] else b""
        if arguments == ("rev-parse", "HEAD"):
            return HEAD.encode()
        if arguments[0] == "rev-parse":
            return (TREE if arguments[1] == STATE + "^{tree}" else arguments[1].split("^")[0]).encode()
        if arguments == ("show", "-s", "--format=%B", STATE):
            return ("Refresh validated data\n\nSource revision: " + PRODUCER + "\n").encode()
        if arguments == ("ls-files", "-z"):
            return b"run.py\0schemas/validation.schema.json\0.github/workflows/hourly-update.yml\0data/history.csv\0"
        if arguments[0] == "show":
            revision, name = arguments[1].split(":", 1)
            if name.startswith("data/"):
                name = name.removeprefix("data/")
                if revision == STATE:
                    return state_sources[name]
                if name == "player_aliases_wta_itf.json":
                    return reviewed_registry
                return (snapshot / name).read_bytes()
            if name == "run.py":
                if controls["changed_code"] and revision == PRODUCER:
                    return b"different producer code"
                return b"reviewed executable\n"
            if name == "schemas/validation.schema.json":
                return b'{"rules":"changed"}' if controls["changed_json"] and revision == PRODUCER else b"{}"
            if name == provenance.WORKFLOW:
                return b"reviewed workflow\n"
        raise AssertionError(arguments)

    monkeypatch.setattr(provenance, "_git", git)
    prefix = provenance.PREFIX
    workflow_path = prefix + "/actions/workflows/hourly-update.yml"
    run = {"id": 123, "workflow_id": 77, "path": provenance.WORKFLOW,
           "repository": {"full_name": provenance.REPOSITORY}, "head_repository": {"full_name": provenance.REPOSITORY},
           "head_sha": PRODUCER, "head_branch": "main", "status": "completed", "conclusion": "success",
           "run_attempt": 2}
    responses = {workflow_path: {"id": 77, "path": provenance.WORKFLOW, "state": "disabled_manually"},
                 prefix + "/actions/runs/123": run,
                 prefix + "/actions/runs/123/attempts/2": copy.deepcopy(run),
                 prefix + "/actions/runs/123/attempts/2/jobs?per_page=100": {
                     "total_count": 1, "jobs": [{"id": 456, "run_id": 123, "head_sha": PRODUCER,
                                                  "name": "refresh-build-upload", "status": "completed",
                                                  "started_at": "2026-11-14T23:00:00Z",
                                                  "conclusion": "success", "steps": [
                                                      {"name": name, "status": "completed", "conclusion": "success",
                                                       "started_at": "2026-11-15T00:00:00Z",
                                                       "completed_at": "2026-11-15T00:00:05Z"}
                                                      for name in provenance.REQUIRED_STEPS]}]},
                 prefix + "/git/commits/" + STATE: {
                     "sha": STATE, "tree": {"sha": TREE}, "message": "Source revision: " + PRODUCER,
                     "committer": {"date": "2026-11-15T00:00:02Z"}},
                 prefix + "/git/ref/heads/data-state": {"object": {"sha": STATE}},
                 prefix + "/git/ref/heads/main": {"object": {"sha": HEAD}}}
    responses.update({workflow_path + "/runs?status=" + status + "&per_page=1": {"total_count": 0}
                      for status in provenance.LIVE_STATUSES})

    class API:
        def get(self, path):
            controls["api_calls"].append(path)
            return copy.deepcopy(responses[path])

    @contextmanager
    def github():
        yield API()

    monkeypatch.setattr(provenance, "_github", github)

    def load(path, *, recovery=False):
        path = Path(path)
        current = json.loads((path / "cutover-plan.json").read_bytes())
        if current["localOnly"] is False:
            provenance.validate_production(path, current, recovery=recovery)
        return path, current

    monkeypatch.setattr(packages, "load_package", load)
    return SimpleNamespace(root=root, local=local, package=package, plan=plan, source=source,
                           snapshot=snapshot, controls=controls, responses=responses, prefix=prefix)


def seal(fixture):
    return provenance.seal_package(fixture.package, fixture.local / "sealed", data_state_commit=STATE, workflow_run=123)


def test_sealing_proves_data_only_main_commit_and_preserves_automatic_identity_discoveries(final_state):
    fixture = final_state
    original = {path.name: path.read_bytes() for path in fixture.package.iterdir()}
    output, plan = seal(fixture)
    assert output != fixture.package and not plan["localOnly"] and plan["activationBlocked"]
    assert plan["reviewedProductionRevision"] and not plan["requiresFinalDataStateProof"]
    proof = plan["finalLegacyStateProof"]
    assert proof["sourceRevision"] == HEAD and proof["legacySourceRevision"] == PRODUCER and HEAD != PRODUCER
    assert proof["dataStateTree"] == TREE and proof["workflowAttempt"] == 2 and proof["workflowJobId"] == 456
    assert "settings.json" in proof["authoredOverlays"]
    source = json.loads((output / "source-manifest.json").read_bytes())
    assert source["sourceVersion"] == fixture.source["sourceVersion"]
    assert source["gitIdentityHash"] == proof["reviewedIdentityHash"] == digest(b"[]\n")
    assert source["matchHistorySince"] == proof["workflowJobStartedAt"] == "2026-11-14T23:00:00Z"
    assert (fixture.snapshot / "player_aliases_wta_itf.json").read_bytes() != b"[]\n"
    assert {path.name: path.read_bytes() for path in fixture.package.iterdir()} == original


@pytest.mark.parametrize("problem", ["dirty", "source", "registry", "producer_code", "json_code"])
def test_unreviewed_local_inputs_fail_before_any_http_or_credentials(final_state, problem):
    fixture = final_state
    if problem == "dirty":
        fixture.controls["dirty"] = True
    elif problem == "producer_code":
        fixture.controls["changed_code"] = True
    elif problem == "json_code":
        fixture.controls["changed_json"] = True
    else:
        file = "history.csv" if problem == "source" else "player_aliases_wta_itf.json"
        (fixture.snapshot / file).write_bytes(b"unreviewed")
    with pytest.raises(ValueError):
        seal(fixture)
    assert fixture.controls["api_calls"] == [] and not (fixture.local / "sealed").exists()


@pytest.mark.parametrize("problem", ["enabled", "inflight", "fork", "wrong_source", "wrong_tree", "advanced_state",
                                    "advanced_main", "failed_gate", "missing_jobs"])
def test_independent_github_checks_refuse_stale_or_unpromotable_generations(final_state, problem):
    fixture, prefix = final_state, final_state.prefix
    responses = fixture.responses
    if problem == "enabled":
        responses[prefix + "/actions/workflows/hourly-update.yml"]["state"] = "active"
    elif problem == "inflight":
        responses[prefix + "/actions/workflows/hourly-update.yml/runs?status=queued&per_page=1"]["total_count"] = 1
    elif problem == "fork":
        responses[prefix + "/actions/runs/123"]["head_repository"]["full_name"] = "someone/fork"
    elif problem == "wrong_source":
        responses[prefix + "/actions/runs/123"]["head_sha"] = "f" * 40
    elif problem == "wrong_tree":
        responses[prefix + "/git/commits/" + STATE]["tree"]["sha"] = "f" * 40
    elif problem.startswith("advanced_"):
        ref = "data-state" if problem == "advanced_state" else "main"
        responses[prefix + "/git/ref/heads/" + ref]["object"]["sha"] = "f" * 40
    elif problem == "failed_gate":
        job = responses[prefix + "/actions/runs/123/attempts/2/jobs?per_page=100"]["jobs"][0]
        job["steps"][0]["conclusion"] = "skipped"
    else:
        responses[prefix + "/actions/runs/123/attempts/2/jobs?per_page=100"]["total_count"] = 2
    with pytest.raises(ValueError):
        seal(fixture)
    assert not (fixture.local / "sealed").exists()


def test_recovery_verifies_recorded_successful_attempt_and_tree_without_requiring_latest_refs(final_state):
    fixture = final_state
    output, plan = seal(fixture)
    fixture.responses[fixture.prefix + "/git/ref/heads/main"]["object"]["sha"] = "f" * 40
    fixture.responses[fixture.prefix + "/git/ref/heads/data-state"]["object"]["sha"] = "f" * 40
    fixture.responses[fixture.prefix + "/actions/runs/123"].update(run_attempt=3, conclusion="failure")
    fixture.controls["api_calls"].clear()
    provenance.validate_production(output, plan, recovery=True)
    assert fixture.prefix + "/git/commits/" + STATE in fixture.controls["api_calls"]
    assert fixture.prefix + "/actions/runs/123/attempts/2" in fixture.controls["api_calls"]
    assert not any("/git/ref/" in path for path in fixture.controls["api_calls"])
    with pytest.raises(ValueError):
        provenance.validate_production(output, plan)


@pytest.mark.parametrize("started_at", [None, "2026-11-14T23:00:00", "2026-11-15T00:00:01Z"])
def test_producer_start_must_be_aware_and_precede_its_saved_checkpoint(final_state, started_at):
    fixture = final_state
    job = fixture.responses[fixture.prefix + "/actions/runs/123/attempts/2/jobs?per_page=100"]["jobs"][0]
    job["started_at"] = started_at
    with pytest.raises(ValueError):
        seal(fixture)
    assert not (fixture.local / "sealed").exists()


def test_production_history_boundary_cannot_be_replaced_by_snapshot_capture_time(final_state):
    fixture = final_state
    output, plan = seal(fixture)
    path = output / "source-manifest.json"
    source = json.loads(path.read_bytes())
    source["matchHistorySince"] = source["capturedAt"]
    path.write_bytes(encoded(source))
    with pytest.raises(ValueError, match="verified producing job start"):
        provenance.validate_production(output, plan)


def test_recovery_still_requires_retained_tree_paused_workflow_and_original_identity_basis(final_state):
    output, plan = seal(final_state)
    final_state.responses[final_state.prefix + "/git/commits/" + STATE]["tree"]["sha"] = "f" * 40
    with pytest.raises(ValueError, match="retained data-state"):
        provenance.validate_production(output, plan, recovery=True)


def test_current_local_profile_cannot_be_used_as_production_even_with_an_editable_proof(final_state):
    plan = {**final_state.plan, "finalLegacyStateProof": {"status": "validated"}}
    with pytest.raises(ValueError, match="independently verified"):
        provenance.validate_production(final_state.package, plan)
    assert final_state.controls["api_calls"] == []


def test_newer_failed_state_save_cannot_borrow_an_older_successful_run_at_same_source_revision(final_state):
    final_state.responses[final_state.prefix + "/git/commits/" + STATE]["committer"]["date"] = "2026-11-15T00:01:02Z"
    with pytest.raises(ValueError, match="not created by the successful validated state-save"):
        seal(final_state)
    assert not (final_state.local / "sealed").exists()


def test_http_transport_confines_credentials_to_official_origin_and_forbids_redirects(monkeypatch):
    requests = []

    class Response:
        status = 200

        def __enter__(self):
            return self

        def __exit__(self, *_):
            pass

        def read(self, maximum):
            assert maximum == provenance.MAX_RESPONSE_BYTES + 1
            return b'{"verified":true}'

    class Opener:
        def open(self, request, *, timeout):
            requests.append(request)
            assert timeout == 20
            return Response()

    def opener(handler):
        assert handler.redirect_request(None, None, 302, "", {}, "https://example.com") is None
        return Opener()

    monkeypatch.setattr(provenance.urllib.request, "build_opener", opener)
    api = provenance._GitHub("dummy-only-token")
    assert api.get(provenance.PREFIX + "/git/ref/heads/main") == {"verified": True}
    assert requests[0].full_url.startswith("https://api.github.com/repos/tomistgg/tenis-fem-arg/")
    assert requests[0].headers["Authorization"] == "Bearer dummy-only-token"
    with pytest.raises(ValueError, match="fixed repository API origin"):
        api.get("https://example.com/token-target")
    assert len(requests) == 1


@pytest.mark.parametrize("problem", [None, "partial", "wrong_csv", "wrong_plan"])
def test_changed_rankings_require_matching_frozen_sources_and_verified_publication(final_state, monkeypatch, problem):
    from canonical_data import RANKING_FILENAMES
    from cloudflare import cutover_release, ranking_assets

    fixture = final_state
    reference = {"schemaVersion": 1, "bundleId": "f" * 64,
                 "origin": "https://12345678.wtarg-ranking-files.pages.dev"}
    descriptors = {name: {"rawSha256": "a" * 64, "rawBytes": 10, "gzipSha256": "b" * 64,
                          "gzipBytes": 20, "parts": [{"sha256": "c" * 64, "bytes": 20}]}
                   for name in RANKING_FILENAMES}
    source = {**fixture.source, "files": [{"name": name, "storage": "ranking-assets", **item}
                                          for name, item in descriptors.items()]}
    mirror = {"bundle_id": "f" * 64, "cutoverPlanId": fixture.plan["planId"],
              "sourceVersion": source["sourceVersion"], "sourceRevision": source["sourceRevision"]}
    if problem == "wrong_csv":
        source["files"][0]["rawSha256"] = "d" * 64
    if problem == "wrong_plan":
        mirror["cutoverPlanId"] = "d" * 64
    ref_path, package_path, proof_path = [fixture.local / name for name in ("ref.json", "ranking.json", "proof.json")]
    ref_path.write_bytes(encoded(reference))
    package_path.write_bytes(encoded(mirror))
    proof_path.write_bytes(b"{}")
    monkeypatch.setattr(ranking_assets, "_checked_package", lambda prepared: {"sources": descriptors})
    proofs = []
    monkeypatch.setattr(cutover_release, "_ranking_proof", lambda ref, package, path: proofs.append((ref, path)))
    options = {"ranking_reference": ref_path, "ranking_package": package_path,
               "ranking_proof": None if problem == "partial" else proof_path}
    if problem:
        with pytest.raises(ValueError):
            provenance._attach_ranking_reference(source, fixture.plan, **options)
        assert not proofs
    else:
        updated = provenance._attach_ranking_reference(source, fixture.plan, **options)
        assert updated["rankingAssets"] == reference and proofs == [(reference, proof_path)]
