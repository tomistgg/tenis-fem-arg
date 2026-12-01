"""Resumable preparation must retain the same source and canonical integrity boundaries."""

import json
import sqlite3
import sys
from contextlib import closing
from pathlib import Path
from types import SimpleNamespace

import pytest
from test_cloudflare_catchup import staged as staged
from test_cloudflare_production_import import player, seal_plan

from cloudflare import catchup_package as packages
from cloudflare import prepare_catchup as catchup
from cloudflare.assess_import import ROOT, insert
from cloudflare.prepare_read_release import digest, encoded


@pytest.fixture
def prepared(staged, monkeypatch):
    original, sources, baseline, captured, model = staged
    schema = ROOT / "cloudflare/schema.sql"
    monkeypatch.setattr(catchup, "_contracts", lambda: {
        str(schema.relative_to(ROOT.parent)): digest(schema.read_bytes()),
    })

    def changed(*args):
        target = model(*args)
        with closing(sqlite3.connect(target)) as db, db:
            db.execute("UPDATE wtarg_players SET display_name='Reviewed corrected name'")
            for number in range(2, 64):
                insert(db, "wtarg_players", player(number))
        return target

    monkeypatch.setattr(catchup, "normalized_model", changed)
    result = catchup.prepare(original, snapshot=sources, resumable=True)
    assert result["status"] == "prepared", result
    path, plan = packages.load_package(Path(result["resumablePackage"]))
    return path, plan, baseline, captured, result, model


def reseal(path, plan):
    core = {key: value for key, value in plan.items() if key != "planId"}
    result = {**core, "planId": digest(encoded(core))}
    (path / "cutover-plan.json").write_bytes(encoded(result))
    return result


def test_resumable_package_is_immutable_bounded_and_explicitly_unapproved(prepared):
    path, plan, baseline, captured, result, _ = prepared
    assert result["activationBlocked"] and result["requiresRemoteCompletion"]
    assert plan["localOnly"] and plan["activationBlocked"] and not plan["reviewedProductionRevision"]
    assert plan["requiresFinalDataStateProof"] and plan["expectedPointers"] == {"read": None, "source": None}
    assert plan["dailyWriteAllowance"] == 40000 and len(plan["batches"]) == 3
    assert plan["totalOperations"] == 63 and plan["tableCountsAfter"]["wtarg_players"] == 63
    assert plan["tableCountsBefore"]["wtarg_players"] == 1
    assert digest(baseline.read_bytes()) == plan["beforeModelSha256"]
    assert Path(plan["sourceSnapshot"]) == captured["data"]
    assert len(plan["tableCountsBefore"]) == len(plan["tableHashesAfter"]) == 19
    for descriptor in plan["batches"]:
        batch = packages.read_batch(path, descriptor)
        assert descriptor["operations"] == len(batch) <= packages.MAX_BATCH_ROWS
        assert descriptor["bytes"] <= packages.BATCH_BYTES
        assert descriptor["estimatedWrites"] + packages.BATCH_RESERVE <= 40000
    with pytest.raises(ValueError, match="fresh isolated"):
        packages.build_package(baseline, Path(plan["afterModel"]), path, import_package=Path(plan["importPackage"]),
                               source={}, source_blobs={}, provenance={})


def test_full_delta_can_span_allowances_without_increasing_the_daily_ceiling(staged, monkeypatch):
    original, sources, baseline, _, model = staged
    schema = ROOT / "cloudflare/schema.sql"
    monkeypatch.setattr(catchup, "_contracts", lambda: {
        str(schema.relative_to(ROOT.parent)): digest(schema.read_bytes()),
    })

    def many(*args):
        target = model(*args)
        with closing(sqlite3.connect(target)) as db, db:
            for number in range(2, 14002):
                insert(db, "wtarg_players", player(number))
        return target

    monkeypatch.setattr(catchup, "normalized_model", many)
    before = baseline.read_bytes()
    result = catchup.prepare(original, snapshot=sources, resumable=True)
    assert result["status"] == "prepared", result
    _, plan = packages.load_package(Path(result["resumablePackage"]))
    assert plan["totalOperations"] == 14000 and plan["estimatedWrites"] > 40000
    assert plan["dailyWriteAllowance"] == 40000 and plan["undoBytes"] < 20 * 1024 * 1024
    assert baseline.read_bytes() == before
    assert result["delta"]["spansAllowances"] and result["activationBlocked"]


@pytest.mark.parametrize("target", ["batch", "artifact", "plan", "model", "snapshot", "transform"])
def test_changed_plan_inputs_are_rejected_before_execution(prepared, monkeypatch, target):
    path, plan, _, _, _, _ = prepared
    if target == "batch":
        file = path / plan["batches"][0]["path"]
        file.write_bytes(file.read_bytes() + b" ")
    elif target == "artifact":
        (path / "source-blobs.json").write_bytes(b"[] ")
    elif target == "plan":
        plan["dailyWriteAllowance"] = 60000
        reseal(path, plan)
    elif target == "model":
        with closing(sqlite3.connect(plan["afterModel"])) as db, db:
            db.execute("UPDATE wtarg_players SET display_name='Changed after preparation'")
    elif target == "snapshot":
        (Path(plan["sourceSnapshot"]) / "settings.json").write_bytes(b"{}")
    else:
        plan["contractHashes"]["tenis-fem-arg/missing_transform.py"] = "f" * 64
        reseal(path, plan)
    with pytest.raises(ValueError):
        packages.load_package(path)


def test_even_rehashed_permanent_deletion_is_rejected(prepared):
    path, plan, _, _, _, _ = prepared
    descriptor = plan["batches"][0]
    batch = packages.read_batch(path, descriptor)
    assert batch[0]["before"] is not None
    previous = encoded(batch)
    batch[0]["after"] = None
    body = encoded(batch)
    (path / descriptor["path"]).write_bytes(body)
    plan["undoBytes"] += len(packages.pack_undo(body)) - len(packages.pack_undo(previous))
    descriptor.update(sha256=digest(body), bytes=len(body))
    reseal(path, plan)
    with pytest.raises(ValueError, match="permanent tennis history"):
        packages.load_package(path)


def test_logical_hashes_match_d1_integral_float_serialization():
    assert packages.hash_rows("table", ["number"], [{"number": 32.0}]) == packages.hash_rows(
        "table", ["number"], [{"number": 32}],
    )
    assert packages.hash_rows("table", ["number"], [{"number": 32}]) != packages.hash_rows(
        "table", ["number"], [{"number": 320}],
    )


def test_undo_decode_refuses_a_stream_that_expands_past_its_declared_batch():
    raw = b"[]"
    descriptor = {"sha256": digest(raw), "bytes": len(raw)}
    assert packages.verify_undo(packages.pack_undo(raw), descriptor) == raw
    with pytest.raises(ValueError, match="checksum or size"):
        packages.verify_undo(packages.pack_undo(raw + b" " * 1000), descriptor)


def test_effective_after_model_keeps_permanent_rows_omitted_from_fresh_sources(staged, monkeypatch):
    original, sources, baseline, _, model = staged
    with closing(sqlite3.connect(baseline)) as db, db:
        insert(db, "wtarg_players", player(2))
    initial = json.loads((original / "import-plan.json").read_bytes())
    descriptor = initial["batches"][0]
    batch_path = original / descriptor["path"]
    batch = json.loads(batch_path.read_bytes())
    batch["rows"].append({"table": "wtarg_players", "row": player(2)})
    body = encoded(batch)
    unit = descriptor["estimatedWrites"] - 6
    descriptor.update(sha256=digest(body), rows=2, estimatedWrites=unit * 2 + 6)
    batch_path.write_bytes(body)
    initial["tableCounts"]["wtarg_players"] = 2
    initial = seal_plan(original, initial)
    proof_path = baseline.parent.parent / "production-import-verification.json"
    proof = json.loads(proof_path.read_bytes())
    proof.update(importId=initial["importId"], normalizedRows=proof["normalizedRows"] + 1)
    proof_path.write_bytes(encoded(proof))
    schema = ROOT / "cloudflare/schema.sql"
    monkeypatch.setattr(catchup, "_contracts", lambda: {
        str(schema.relative_to(ROOT.parent)): digest(schema.read_bytes()),
    })

    def without_permanent_row(*args):
        target = model(*args)
        with closing(sqlite3.connect(target)) as db, db:
            db.execute("DELETE FROM wtarg_players WHERE player_key='player-2'")
        return target

    monkeypatch.setattr(catchup, "normalized_model", without_permanent_row)
    result = catchup.prepare(original, snapshot=sources, resumable=True)
    assert result["status"] == "prepared", result
    _, plan = packages.load_package(Path(result["resumablePackage"]))
    assert packages.model_summary(Path(plan["afterModel"]))[0]["wtarg_players"] == 1
    assert plan["tableCountsAfter"]["wtarg_players"] == 2 and plan["totalOperations"] == 0
    assert plan["tableHashesAfter"]["wtarg_players"] == plan["tableHashesBefore"]["wtarg_players"]


def test_production_flag_changes_require_substantive_provenance_validation(prepared, monkeypatch):
    path, plan, _, _, _, _ = prepared
    plan.update(localOnly=False, reviewedProductionRevision=True, requiresFinalDataStateProof=False)
    reseal(path, plan)
    calls = []

    def reject(package, proposed, *, recovery=False):
        assert recovery is False
        calls.append((package, proposed["planId"]))
        raise ValueError("The final workflow and frozen source provenance is unverified.")

    monkeypatch.setitem(sys.modules, "cloudflare.cutover_provenance", SimpleNamespace(validate_production=reject))
    with pytest.raises(ValueError, match="source provenance is unverified"):
        packages.load_package(path)
    assert len(calls) == 1 and calls[0][0] == path


def test_only_known_runtime_rows_are_excluded_from_fingerprints(prepared):
    path, plan, _, _, _, _ = prepared
    model = path / "effective-after.sqlite"
    counts, hashes, _ = packages.model_summary(model)
    with closing(sqlite3.connect(model)) as db, db:
        db.execute("INSERT INTO wtarg_jobs(job_key,source,kind,scope) "
                   "VALUES('wtarg:collector:global','wtarg','collector_cycle','global')")
        db.execute("INSERT INTO wtarg_source_state(source,scope) VALUES('wtarg:collector','global')")
        db.execute("INSERT INTO wtarg_source_state(source,scope) VALUES('wtarg:collector','write-budget:2026-11-15')")
        db.execute("INSERT INTO wtarg_source_state(source,scope) VALUES('wtarg:pace','itf')")
    following_counts, following_hashes, _ = packages.model_summary(model)
    assert following_counts == counts and following_hashes == hashes
    with closing(sqlite3.connect(model)) as db, db:
        db.execute("INSERT INTO wtarg_source_state(source,scope) VALUES('wtarg:collector','unexpected')")
    following_counts, following_hashes, _ = packages.model_summary(model)
    assert following_counts["wtarg_source_state"] == counts["wtarg_source_state"] + 1
    assert following_hashes["wtarg_source_state"] != hashes["wtarg_source_state"]
    assert plan["tableHashesAfter"] == hashes
