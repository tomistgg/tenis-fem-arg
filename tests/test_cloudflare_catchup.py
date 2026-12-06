"""Catch-up must prove the complete local baseline and preserve permanent data before planning publication."""

import json
import shutil
import sqlite3
from contextlib import closing
from pathlib import Path

import pytest
from test_cloudflare_production_import import STAMP, package_rows, player, seal_plan

from cloudflare import prepare_catchup as catchup
from cloudflare import rehearse_import as legacy
from cloudflare import source_checkpoint as checkpoint
from cloudflare.assess_import import insert
from cloudflare.canonical_keys import apply_key_overrides
from cloudflare.prepare_read_release import digest, encoded


@pytest.fixture
def staged(tmp_path, monkeypatch):
    monkeypatch.setattr(legacy, "LOCAL", tmp_path)
    monkeypatch.setattr(catchup, "LOCAL", tmp_path)
    monkeypatch.setattr(legacy, "save_report", lambda report, path, data: path.write_bytes(encoded(report)))
    monkeypatch.setattr(checkpoint, "source_names", lambda: {"history.csv", "settings.json"})
    directory = tmp_path / "fresh"
    directory.mkdir()
    (directory / "history.csv").write_bytes(b"unchanged historical source\r\n")
    (directory / "settings.json").write_bytes(b'{"fresh":true}\n')
    (directory / checkpoint.ITF_RANKING_FILE).write_bytes(b"{}\n")
    old_directory = tmp_path / "old"
    shutil.copytree(directory, old_directory)
    for name in checkpoint.AO_FILES:
        (old_directory / name).write_bytes(b'{"old":true}\r\n')
    source, _ = checkpoint.checkpoint_sources(old_directory, "a" * 40, normalized_at=STAMP, captured_at=STAMP)
    baseline = tmp_path / "production-rehearsals/baseline.sqlite"
    baseline.parent.mkdir()
    with closing(sqlite3.connect(baseline)) as db, db:
        legacy.initialize(db)
        insert(db, "wtarg_players", player(1))
        db.execute("INSERT INTO wtarg_player_ids(source,source_id,player_key) VALUES('itf','800123','player-1')")
        db.execute("INSERT INTO wtarg_tournaments(tournament_key,source,name,updated_at) "
                   "VALUES('event','itf','Example',?)", (STAMP,))
        db.execute("INSERT INTO wtarg_matches(source,source_match_key,tournament_key,updated_at) "
                   "VALUES('itf','match-1','event',?)", (STAMP,))
        db.execute("INSERT INTO wtarg_match_participants(source,source_match_key,side,position,player_key,name) "
                   "VALUES('itf','match-1',0,1,'player-1','Player 1')")
        db.execute("INSERT INTO wtarg_ranking_weeks(series,week_date,status,content_hash) "
                   "VALUES('wta_singles','2026-11-09','imported',?)", ("c" * 64,))
        db.execute("INSERT INTO wtarg_tournament_metrics(tournament_key,draw_code,metric,version,status,value,"
                   "frozen,formula_version) VALUES('event','MDS','draw_size',1,'complete',32,1,'v1')")
        db.row_factory = sqlite3.Row
        groups = [(table, [dict(row) for row in db.execute(f'SELECT * FROM "{table}"')]) for table in catchup.TABLES]
    package = package_rows(tmp_path, [(table, rows) for table, rows in groups if rows])
    (package / "source-manifest.json").write_bytes(encoded(source))
    plan = json.loads((package / "import-plan.json").read_bytes())
    plan["sourceVersion"] = source["sourceVersion"]
    plan["artifactHashes"]["source-manifest.json"] = digest(encoded(source))
    plan = seal_plan(package, plan)
    proof = {"verified": True, "localOnly": True, "status": "staged", "importId": plan["importId"],
             "database": str(baseline), "nextBatch": len(plan["batches"]), "totalBatches": len(plan["batches"]),
             "sourceFingerprint": source["sourceVersion"],
             "normalizedRows": sum(plan["tableCounts"][table] for table in catchup.TABLES)}
    (tmp_path / "production-import-verification.json").write_bytes(encoded(proof))
    captured = {}

    def model(data, output, stamp):
        captured.update(data=data, stamp=stamp, raw=(data / "settings.json").read_bytes())
        output.mkdir(parents=True)
        target = output / "model.sqlite"
        shutil.copy2(baseline, target)
        return target

    monkeypatch.setattr(catchup, "normalized_model", model)
    monkeypatch.setattr(catchup, "_git", lambda *args: "a" * 40 if args == ("rev-parse", "HEAD") else "D AO.json")
    monkeypatch.setattr(catchup, "contracts", lambda: {"schema": "d" * 64})
    monkeypatch.setattr(catchup, "frontend_application_version", lambda: "e" * 64)
    return package, directory, baseline, captured, model


def test_plan_proves_all_canonical_tables_without_promoting_local_rehearsal_to_remote_completion(staged):
    package, directory, baseline, captured, _ = staged
    original = baseline.read_bytes()
    result = catchup.prepare(package, snapshot=directory)
    assert result["status"] == "prepared", result
    assert result["localOnly"] and result["activationBlocked"] and result["requiresRemoteCompletion"]
    assert not result["reviewedProductionRevision"] and not result["remoteProgressChecked"] and not result["promoted"]
    assert result["requiresFinalDataStateProof"] and result["sourceOrigin"] == "explicit_local_snapshot"
    assert set(result["verifiedTableCounts"]) == set(catchup.TABLES) and len(catchup.TABLES) == 19
    assert result["protectedHistoryKeys"] == {"wtarg_matches": 1, "wtarg_match_participants": 1,
                                              "wtarg_tournament_metrics": 1}
    assert result["inventoryVersion"] == 2 and result["sourceFiles"] == 3
    assert result["delta"]["operations"] == 0 and result["delta"]["planningAllowance"] == 40000
    assert captured["stamp"] == STAMP and captured["raw"] == b'{"fresh":true}\n'
    assert captured["data"].is_relative_to(Path(result["output"]))
    assert baseline.read_bytes() == original and result["baselineUnchanged"]
    assert (package / "source-manifest.json").read_bytes().find(b"ao27_md_race.json") >= 0


def test_provider_key_promotion_keeps_accepted_sql_identity(staged, monkeypatch):
    package, directory, _, _, model = staged

    def promoted(*args):
        target = model(*args)
        apply_key_overrides(target, {"player-1": "new-wta-key"})
        return target

    monkeypatch.setattr(catchup, "normalized_model", promoted)
    result = catchup.prepare(package, snapshot=directory)
    assert result["status"] == "prepared", result
    assert result["canonicalKeyOverrides"] == {"new-wta-key": "player-1"}
    assert result["delta"]["operations"] == 0


@pytest.mark.parametrize("alteration", ["changed-row", "extra-row", "incomplete-proof"])
def test_wrong_or_partial_local_baseline_is_rejected_before_normalization(staged, alteration):
    package, directory, baseline, captured, _ = staged
    if alteration == "incomplete-proof":
        path = baseline.parent.parent / "production-import-verification.json"
        proof = json.loads(path.read_bytes())
        proof["nextBatch"] -= 1
        path.write_bytes(encoded(proof))
    else:
        with closing(sqlite3.connect(baseline)) as db, db:
            if alteration == "changed-row":
                db.execute("UPDATE wtarg_players SET display_name='Altered'")
            else:
                insert(db, "wtarg_players", player(2))
    result = catchup.prepare(package, snapshot=directory)
    assert result["status"] == "blocked" and result["error"] and not captured
    assert not (Path(result["output"]) / "delta.json").exists()


@pytest.mark.parametrize("alteration", ["match", "participant", "ranking-week", "frozen-metric", "missing-metric"])
def test_history_and_frozen_metric_guards_block_plans(staged, monkeypatch, alteration):
    package, directory, baseline, _, model = staged
    original = baseline.read_bytes()

    def missing(*args):
        target = model(*args)
        with closing(sqlite3.connect(target)) as db, db:
            if alteration in ("match", "participant"):
                db.execute("DELETE FROM wtarg_match_participants")
                if alteration == "match":
                    db.execute("DELETE FROM wtarg_matches")
            elif alteration == "ranking-week":
                db.execute("DELETE FROM wtarg_ranking_weeks")
            elif alteration == "missing-metric":
                db.execute("DELETE FROM wtarg_tournament_metrics")
            else:
                db.execute("UPDATE wtarg_tournament_metrics SET value=64")
        return target

    monkeypatch.setattr(catchup, "normalized_model", missing)
    result = catchup.prepare(package, snapshot=directory)
    assert result["status"] == "blocked" and result["error"]
    expected = {"match": "wtarg_matches", "participant": "wtarg_match_participants",
                "ranking-week": "Historical ranking weeks", "frozen-metric": "frozen tournament metric",
                "missing-metric": "wtarg_tournament_metrics"}[alteration]
    assert expected in result["error"]
    assert result["baselineUnchanged"] and baseline.read_bytes() == original
    assert result["sourceDataUnchanged"]
    assert not (Path(result["output"]) / "source-manifest.json").exists()


def test_unknown_or_missing_active_file_cannot_be_frozen_into_a_plan(staged):
    package, directory, _, captured, _ = staged
    (directory / "settings.json").unlink()
    result = catchup.prepare(package, snapshot=directory)
    assert result["status"] == "blocked" and "active source inventory" in result["error"] and not captured


def test_existing_delta_budget_failure_is_recorded_without_bypassing_limit(staged, monkeypatch):
    package, directory, _, _, _ = staged

    def over_budget(before, after, target, *, max_writes):
        assert max_writes == 40000
        raise ValueError("Normalized changes exceed the reserved write budget; the update remains unpublished.")

    monkeypatch.setattr(catchup, "write_delta_plan", over_budget)
    result = catchup.prepare(package, snapshot=directory)
    assert result["status"] == "blocked" and "write budget" in result["error"]
    assert result["activationBlocked"] and not result["promoted"]
    assert result["sourceDataUnchanged"] and result["baselineUnchanged"]
    assert result["afterModelSha256"]
    assert json.loads((Path(result["output"]) / "catchup-plan.json").read_bytes()) == result
