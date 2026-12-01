"""First acceptance must preserve paired source/public state and remain reversible under failure."""

import sqlite3
from pathlib import Path

import pytest
from test_cloudflare_catchup import staged as staged
from test_cloudflare_catchup_package import prepared as prepared

from cloudflare import cutover_release as release
from cloudflare import cutover_store as store
from cloudflare import prepare_catchup as catchup
from cloudflare import stage_production_import as staging
from cloudflare.assess_import import read_json
from cloudflare.catchup_package import build_package
from cloudflare.d1_client import D1Error
from cloudflare.local_d1 import LocalD1
from cloudflare.prepare_read_release import digest, encoded
from cloudflare.source_checkpoint import checkpoint_sources


@pytest.fixture
def ready(prepared, tmp_path, monkeypatch):
    package, plan, _, _, _, _ = prepared
    release_path, client = prepare_ready(package, plan, tmp_path, monkeypatch)
    try:
        yield package, plan, release_path, client
    finally:
        client.close()


def prepare_ready(package, plan, tmp_path, monkeypatch):
    import html_generator

    monkeypatch.setattr(release, "LOCAL", tmp_path)
    monkeypatch.setattr(release, "ROOT", tmp_path)
    monkeypatch.setattr(html_generator, "frontend_application_version", lambda: plan["applicationVersion"])
    resources = {"bootstrap": {"schemaVersion": 1, "applicationVersion": plan["applicationVersion"],
                                "data": {"new": True}}, "identities": [], "history": [],
                 "rankings-latest": {"p": [], "d": {}}}
    monkeypatch.setattr(release, "resources_from_site", lambda _: resources)
    def renderer(*args):
        return {"success": True, "sources_unchanged": True, "network_attempts": 0}
    result = release.prepare_release(package, renderer=renderer)
    release_path = Path(result["output"])
    client = LocalD1(tmp_path / "release.sqlite", day="2026-11-14", initialize=True)
    staging.run(Path(plan["importPackage"]), client, initialize=True)
    staging.run(Path(plan["importPackage"]), client, apply=True)
    source = read_json(package / "source-manifest.json")
    _, original_blobs = checkpoint_sources(Path(plan["sourceSnapshot"]), plan["sourceRevision"],
                                           normalized_at=source["normalizedAt"], captured_at=source["capturedAt"])
    for checksum, blob in original_blobs.items():
        client.query("INSERT INTO wta_snapshots VALUES('wtarg:source_blob',?,?,?,NULL)",
                     [checksum, encoded(blob).decode(), source["capturedAt"]])
    client.day = "2026-11-15"
    assert store.run(package, client, apply=True)["status"] == "staged"
    return release_path, client


def snapshot(client, kind, scope="global"):
    return store.raw_snapshot(client, kind, scope)


def test_default_acceptance_is_read_only_and_first_release_is_atomic_retryable(ready):
    package, plan, path, client = ready
    before = client.mutation_writes
    assert release.accept(package, client, path)["status"] == "ready"
    assert client.mutation_writes == before
    first = release.accept(package, client, path, apply=True, max_rows=2)
    assert first["status"] == "paused" and snapshot(client, "wtarg:read_current") is None
    assert snapshot(client, store.LOCK) is not None
    result = release.accept(package, client, path, apply=True)
    assert result["status"] == "accepted" and snapshot(client, store.LOCK) is None
    state = store.read_state(client, plan["planId"])
    assert snapshot(client, "wtarg:read_current") == state["publication"]["readPointer"]
    assert snapshot(client, "wtarg:source_current") == state["publication"]["sourcePointer"]
    before = client.mutation_writes
    assert release.accept(package, client, path, apply=True)["applied"] is False
    assert client.mutation_writes == before


@pytest.mark.parametrize("alteration", ["part", "receipt", "source"])
def test_changed_staged_parts_or_receipts_refuse_acceptance_and_keep_maintenance(ready, alteration):
    package, plan, path, client = ready
    release.accept(package, client, path, apply=True, max_rows=10)
    _, value, _, _ = release.load_release(path, package)
    if alteration == "part":
        row = next(row for row in release._rows(path, value) if row["kind"] == "wtarg:read_part")
        client.query("UPDATE wta_snapshots SET payload_json=? WHERE kind=? AND scope=?",
                     [encoded({"text": "changed"}).decode(), row["kind"], row["scope"]])
    elif alteration == "receipt":
        client.query("DELETE FROM wta_snapshots WHERE kind='wtarg:cutover_release_row' AND scope=?",
                     [f"{plan['planId']}:000000"])
    else:
        client.query("DELETE FROM wta_snapshots WHERE kind='wtarg:source_blob'")
    with pytest.raises(ValueError):
        release.accept(package, client, path, apply=True)
    assert snapshot(client, "wtarg:read_current") is None and snapshot(client, "wtarg:source_current") is None
    assert snapshot(client, store.LOCK) is not None


def test_acceptance_pointer_conflict_rolls_back_marker_and_both_pointer_writes(ready):
    package, plan, path, client = ready
    original_batch = client.batch
    changed = False

    def racing(statements):
        nonlocal changed
        if not changed and any("wtarg:read_accepted" in item["params"] for item in statements):
            changed = True
            client.query("INSERT INTO wta_snapshots VALUES('wtarg:source_current','global',?,'2026-11-15',NULL)",
                         [encoded({"schemaVersion": 1, "sourceVersion": "f" * 64}).decode()])
        return original_batch(statements)

    client.batch = racing
    with pytest.raises(sqlite3.IntegrityError):
        release.accept(package, client, path, apply=True)
    assert changed and snapshot(client, "wtarg:read_current") is None
    assert not client.query("SELECT 1 FROM wta_snapshots WHERE kind='wtarg:read_accepted'")["results"]
    assert snapshot(client, store.LOCK) is not None


def test_lost_acceptance_response_is_safe_to_resume_without_duplicate_mutations(ready):
    package, _, path, client = ready
    original_batch = client.batch
    lost = False

    def lose_response(statements):
        nonlocal lost
        result = original_batch(statements)
        if not lost and any("wtarg:read_accepted" in item["params"] for item in statements):
            lost = True
            raise TimeoutError("Acceptance committed but the response was lost.")
        return result

    client.batch = lose_response
    with pytest.raises(TimeoutError):
        release.accept(package, client, path, apply=True)
    before = client.mutation_writes
    result = release.accept(package, client, path, apply=True)
    assert result["status"] == "accepted" and result["applied"] is False
    assert before == client.mutation_writes


def test_accepted_cutover_reverses_sql_and_paired_pointers_without_touching_other_apps(ready):
    package, plan, path, client = ready
    other = client.query("SELECT payload_json FROM wta_snapshots WHERE kind='calendar'")["results"]
    release.accept(package, client, path, apply=True)
    result = store.run(package, client, rollback=True)
    assert result["status"] == "rolled_back"
    assert snapshot(client, "wtarg:read_current") is None and snapshot(client, "wtarg:source_current") is None
    assert snapshot(client, store.LOCK) is None
    assert not client.query("SELECT 1 FROM wta_snapshots WHERE kind='wtarg:read_accepted'")["results"]
    store.validate_canonical_state(client, plan, after=False)
    assert client.query("SELECT payload_json FROM wta_snapshots WHERE kind='calendar'")["results"] == other
    provenance = {"frontendHash": plan["applicationVersion"], "gitHead": plan["gitHead"],
                  "contractHashes": plan["contractHashes"], "dirtyGitStatus": "Second reviewed local rehearsal",
                  "sourceSnapshot": plan["sourceSnapshot"]}
    blobs = read_json(package / "source-blobs.json")
    next_package, _ = build_package(
        Path(plan["beforeModel"]), Path(plan["afterModel"]), package.parent / "corrected-rehearsal",
        import_package=Path(plan["importPackage"]), source=read_json(package / "source-manifest.json"),
        source_blobs={blob["sha256"]: blob for blob in blobs}, provenance=provenance,
    )
    assert store.run(next_package, client, apply=True)["status"] == "staged"


def test_newer_generation_refuses_post_commit_rollback_before_deleting_history(ready):
    package, plan, path, client = ready
    release.accept(package, client, path, apply=True)
    client.query("UPDATE wta_snapshots SET payload_json=? WHERE kind='wtarg:read_current' AND scope='global'",
                 [encoded({"schemaVersion": 1, "releaseId": "f" * 64}).decode()])
    before = client.mutation_writes
    with pytest.raises(D1Error):
        store.run(package, client, rollback=True)
    store.validate_canonical_state(client, plan, after=True)
    assert client.mutation_writes == before


@pytest.mark.parametrize("alteration", ["source", "application", "extra-row"])
def test_even_rehashed_release_metadata_must_match_cutover_and_exact_inventory(ready, alteration):
    package, _, path, _ = ready
    value = read_json(path / "release-plan.json")
    if alteration == "source":
        value["sourceVersion"] = "f" * 64
    elif alteration == "application":
        value["applicationVersion"] = "f" * 64
    else:
        row = {"kind": "wtarg:read_part", "scope": "unexpected", "payload_json": "{}",
               "fetched_at": "2026-11-15", "expires_at": None}
        index = len(value["rows"])
        raw = encoded(row)
        relative = f"rows/{index:06d}.json"
        (path / relative).write_bytes(raw)
        value["rows"].append({"index": index, "path": relative, "sha256": digest(raw), "bytes": len(raw)})
    value["releasePlanId"] = digest(encoded({key: item for key, item in value.items() if key != "releasePlanId"}))
    (path / "release-plan.json").write_bytes(encoded(value))
    with pytest.raises(ValueError):
        release.load_release(path, package)


def test_local_rehearsal_release_cannot_mutate_remote_client(ready):
    package, _, path, client = ready
    client.is_remote = True
    before = client.mutation_writes
    with pytest.raises((ValueError, D1Error)):
        release.accept(package, client, path, apply=True)
    assert client.mutation_writes == before


def test_zero_canonical_delta_can_accept_the_new_active_source_generation(staged, tmp_path, monkeypatch):
    original, sources, _, _, _ = staged
    schema = catchup.ROOT / "cloudflare/schema.sql"
    monkeypatch.setattr(catchup, "_contracts", lambda: {
        str(schema.relative_to(catchup.ROOT.parent)): digest(schema.read_bytes()),
    })
    result = catchup.prepare(original, snapshot=sources, resumable=True)
    package, plan = release.load_package(Path(result["resumablePackage"]))
    assert plan["batches"] == [] and plan["beforeSourceVersion"] != plan["afterSourceVersion"]
    path, client = prepare_ready(package, plan, tmp_path, monkeypatch)
    try:
        assert store.read_state(client, plan["planId"])["phase"] == "staged"
        assert release.accept(package, client, path, apply=True)["status"] == "accepted"
    finally:
        client.close()


def test_changed_rankings_can_be_built_offline_before_any_publication_reference_exists(ready, monkeypatch):
    package, plan, _, _ = ready
    seen = {}

    def build(data, resources, source, archives, output):
        assert "rankingAssets" not in source
        seen.update(sourceVersion=source["sourceVersion"], archives=archives, resources=resources)
        directory = output / "prepared/assets"
        directory.mkdir(parents=True)
        return {"bundle_id": "f" * 64, "assets": str(directory), "output": str(directory.parent)}

    monkeypatch.setattr(release, "build_ranking_assets", build)
    monkeypatch.setattr(release, "_checked_package", lambda _: {})
    result = release.prepare_ranking_package(package, renderer=lambda *args: {
        "success": True, "sources_unchanged": True, "network_attempts": 0,
    })
    assert result["bundle_id"] == "f" * 64 and result["cutoverPlanId"] == plan["planId"]
    assert not result["published"] and not result["providersFetched"]
    assert seen["sourceVersion"] == plan["afterSourceVersion"]
    assert seen["archives"] == Path(plan["afterModel"]).parent


def test_release_uploads_pause_at_daily_budget_and_resume_without_early_acceptance(ready):
    package, plan, path, client = ready
    state = store.read_state(client, plan["planId"])
    amount = plan["dailyWriteAllowance"] - state["writesByDay"][client.day] - 48
    charged, day = store.reserve(client, plan, state, amount, "quota_rehearsal")
    store.commit(client, plan, charged, {**charged, "pending": None}, [], day)
    result = release.accept(package, client, path, apply=True)
    assert result["status"] == "daily_budget" and result["releaseNext"] == 1
    assert snapshot(client, "wtarg:read_current") is None and snapshot(client, store.LOCK) is not None
    client.day = "2026-11-16"
    assert release.accept(package, client, path, apply=True)["status"] == "accepted"


@pytest.mark.parametrize("alteration", ["none", "bytes", "identity"])
def test_public_ranking_recheck_fetches_pinned_bytes_without_forwarding_credentials(tmp_path, monkeypatch, alteration):
    mirror = tmp_path / "ranking"
    mirror.mkdir()
    raw = b'{"public":"ranking"}'
    (mirror / "manifest.json").write_bytes(raw)
    reference = {"schemaVersion": 1, "bundleId": digest(raw),
                 "origin": "https://1234abcd.wtarg-ranking-files.pages.dev"}
    monkeypatch.setattr(release, "_checked_package", lambda _: {})
    calls = []

    def fetch(url, maximum):
        calls.append((url, maximum))
        return b"changed" if alteration == "bytes" else raw

    bundle_id = "f" * 64 if alteration == "identity" else digest(raw)
    value = {"rankingMirror": {"assets": str(mirror), "bundle_id": bundle_id},
             "sourceManifest": {"rankingAssets": reference}}
    if alteration != "none":
        with pytest.raises(ValueError, match="differs"):
            release.verify_published_ranking(value, fetcher=fetch)
    else:
        assert release.verify_published_ranking(value, fetcher=fetch) == {"filesVerified": 1, "bytesVerified": len(raw)}
    assert calls == ([] if alteration == "identity" else [(reference["origin"] + "/manifest.json", len(raw))])
