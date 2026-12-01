"""Cutover mutations, quotas and reverse recovery preserve exact generations through failure."""

import json
import sqlite3
from pathlib import Path

import pytest
from test_cloudflare_catchup import staged as staged
from test_cloudflare_catchup_package import prepared as prepared
from test_cloudflare_production_import import player

from cloudflare import cutover_store as store
from cloudflare import prepare_catchup as preparation
from cloudflare import stage_production_import as initial
from cloudflare.assess_import import ROOT, insert, json_text
from cloudflare.local_d1 import LocalD1
from cloudflare.prepare_read_release import digest
from cloudflare.rehearse_import import existing_data


@pytest.fixture
def database(prepared, tmp_path):
    package, plan, _, _, _, _ = prepared
    with LocalD1(tmp_path / "cutover.sqlite", day="2026-11-15", initialize=True) as client:
        result = initial.run(Path(plan["importPackage"]), client, initialize=True, apply=True)
        assert result["status"] == "staged"
        yield package, plan, client


def scalar(client, sql, params=()):
    return client.db.execute(sql, params).fetchone()[0]


def test_default_inspection_cannot_acquire_maintenance_or_write(database):
    package, plan, client = database
    before = client.db.total_changes
    outcome = store.run(package, client)
    assert outcome["nextBatch"] == 0 and outcome["changedBatches"] == 0
    assert client.db.total_changes == before
    assert store.read_state(client, plan["planId"]) is None
    assert store.raw_snapshot(client, store.LOCK) is None


def test_apply_resumes_exactly_and_never_publishes_or_changes_other_sites(database):
    package, plan, client = database
    other = existing_data(client.db)
    first = store.run(package, client, apply=True, max_batches=1)
    assert first["status"] == "paused" and first["nextBatch"] == 1 and first["maintenanceLocked"]
    second = store.run(package, client, apply=True)
    assert second["status"] == "staged" and second["nextBatch"] == len(plan["batches"])
    store.validate_canonical_state(client, plan, after=True)
    before = client.db.total_changes
    repeated = store.run(package, client, apply=True)
    assert repeated["changedBatches"] == 0 and client.db.total_changes == before
    assert scalar(client, "SELECT COUNT(*) FROM wta_snapshots WHERE kind IN "
                  "('wtarg:read_current','wtarg:source_current','wtarg:read_accepted')") == 0
    assert existing_data(client.db) == other


def test_failed_attempt_stays_charged_and_next_server_day_can_resume(database):
    package, plan, client = database
    first = store.run(package, client, apply=True, max_batches=1)
    state = store.read_state(client, plan["planId"])
    remaining = plan["dailyWriteAllowance"] - state["writesByDay"][client.day]
    charged, _ = store.reserve(client, plan, state, remaining - 32, "interrupted_preparation")
    assert charged["pending"] and first["nextBatch"] == 1
    stopped = store.run(package, client, apply=True)
    assert stopped["status"] == "daily_budget" and stopped["nextBatch"] == 1
    assert store.read_state(client, plan["planId"])["pending"] is None
    writes = dict(stopped["writesByDay"])
    assert writes[client.day] == plan["dailyWriteAllowance"]
    client.day = "2026-11-16"
    completed = store.run(package, client, apply=True)
    assert completed["status"] == "staged" and completed["writesByDay"]["2026-11-15"] == writes["2026-11-15"]
    assert completed["writesByDay"]["2026-11-16"] > 0


def test_lost_commit_response_replays_the_receipt_without_duplicate_mutation(database, monkeypatch):
    package, plan, client = database
    original = client.batch
    lost = False

    def after_commit(statements):
        nonlocal lost
        result = original(statements)
        if not lost and any('INSERT INTO "wtarg_players"' in item["sql"] for item in statements):
            lost = True
            raise TimeoutError("Committed response lost")
        return result

    monkeypatch.setattr(client, "batch", after_commit)
    with pytest.raises(TimeoutError, match="lost"):
        store.run(package, client, apply=True)
    saved = store.read_state(client, plan["planId"])
    assert saved["nextBatch"] == 1 and saved["pending"] is None
    completed = store.run(package, client, apply=True)
    assert completed["status"] == "staged"
    assert scalar(client, "SELECT COUNT(*) FROM wtarg_players") == plan["tableCountsAfter"]["wtarg_players"]


def test_changed_before_image_rolls_back_the_whole_batch_and_keeps_reservation(database, monkeypatch):
    package, plan, client = database
    original = client.batch
    changed = False

    def interfere(statements):
        nonlocal changed
        if not changed and any('INSERT INTO "wtarg_players"' in item["sql"] for item in statements):
            changed = True
            with client.db:
                client.db.execute("UPDATE wtarg_players SET display_name='Independent edit'")
        return original(statements)

    monkeypatch.setattr(client, "batch", interfere)
    with pytest.raises(sqlite3.IntegrityError):
        store.run(package, client, apply=True)
    state = store.read_state(client, plan["planId"])
    assert state["nextBatch"] == 0 and state["pending"] and state["attempts"] == 2
    assert scalar(client, "SELECT COUNT(*) FROM wtarg_players") == 1
    assert scalar(client, "SELECT display_name FROM wtarg_players") == "Independent edit"
    assert store.raw_snapshot(client, store.LOCK) is not None


def test_conflict_on_the_last_expected_insert_refuses_the_whole_batch(database, monkeypatch):
    package, plan, client = database
    last = store.read_batch(package, plan["batches"][0])[-1]
    assert last["before"] is None
    original = client.batch

    def interfere(statements):
        if any('INSERT INTO "wtarg_players"' in item["sql"] for item in statements):
            with client.db:
                insert(client.db, "wtarg_players", last["after"])
        return original(statements)

    monkeypatch.setattr(client, "batch", interfere)
    with pytest.raises(sqlite3.IntegrityError):
        store.run(package, client, apply=True)
    assert store.read_state(client, plan["planId"])["nextBatch"] == 0
    assert scalar(client, "SELECT COUNT(*) FROM wtarg_players") == 2
    original_name = scalar(client, "SELECT display_name FROM wtarg_players WHERE player_key='player-1'")
    assert original_name != "Reviewed corrected name"


def test_missing_control_is_a_transaction_failure_even_if_update_would_affect_zero_rows(database, monkeypatch):
    package, plan, client = database
    original = client.batch
    changed = False

    def interfere(statements):
        nonlocal changed
        if not changed and any('INSERT INTO "wtarg_players"' in item["sql"] for item in statements):
            changed = True
            with client.db:
                client.db.execute("DELETE FROM wta_snapshots WHERE kind=? AND scope=?", (store.CONTROL, plan["planId"]))
        return original(statements)

    monkeypatch.setattr(client, "batch", interfere)
    with pytest.raises(sqlite3.IntegrityError):
        store.run(package, client, apply=True)
    assert scalar(client, "SELECT COUNT(*) FROM wtarg_players") == 1


def test_observed_write_overrun_blocks_the_owned_maintenance_state(database, monkeypatch):
    package, plan, client = database
    original = client.batch
    changed = False

    def overrun(statements):
        nonlocal changed
        result = original(statements)
        if not changed and any('INSERT INTO "wtarg_players"' in item["sql"] for item in statements):
            changed = True
            result[0]["meta"]["rows_written"] = 1000
        return result

    monkeypatch.setattr(client, "batch", overrun)
    with pytest.raises(store.D1Error, match="exceeded"):
        store.run(package, client, apply=True)
    state = store.read_state(client, plan["planId"])
    assert state["blocked"]["reason"] == "actual_write_cost"
    assert store.raw_snapshot(client, store.LOCK) is not None
    with pytest.raises(store.D1Error, match="blocked"):
        store.run(package, client, apply=True)


def test_incomplete_import_and_running_collector_block_before_any_cutover_write(database):
    package, plan, client = database
    original = json.loads(store.raw_snapshot(client, initial.CONTROL))
    incomplete = {**original, "nextBatch": original["nextBatch"] - 1}
    with client.db:
        client.db.execute("UPDATE wta_snapshots SET payload_json=? WHERE kind=?",
                          (json_text(incomplete), initial.CONTROL))
    before = client.db.total_changes
    with pytest.raises(store.D1Error, match="finish"):
        store.run(package, client, apply=True)
    assert client.db.total_changes == before
    with client.db:
        client.db.execute("UPDATE wta_snapshots SET payload_json=? WHERE kind=?",
                          (json_text(original), initial.CONTROL))
        client.db.execute("INSERT INTO wtarg_jobs(job_key,source,kind,scope,status) "
                          "VALUES('wtarg:collector:global','wtarg','collector_cycle','global','running')")
    before = client.db.total_changes
    with pytest.raises(store.D1Error, match="collector"):
        store.run(package, client, apply=True)
    assert client.db.total_changes == before


def test_remote_client_cannot_apply_a_local_unreviewed_package(database):
    package, _, client = database
    client.is_remote = True
    before = client.db.total_changes
    with pytest.raises(store.D1Error, match="reviewed production"):
        store.run(package, client, apply=True)
    assert client.db.total_changes == before


def test_full_model_hashing_uses_keyset_pages_and_detects_unknown_rows(database, monkeypatch):
    _, plan, client = database
    with client.db:
        for number in range(1000, 1503):
            insert(client.db, "wtarg_players", player(number))
    calls, original = [], client.query

    def capture(sql, params=None):
        calls.append(sql)
        return original(sql, params)

    monkeypatch.setattr(client, "query", capture)
    with pytest.raises(store.D1Error, match="differs"):
        store.validate_canonical_state(client, plan, after=False)
    assert not any("OFFSET" in sql for sql in calls)
    assert any('"player_key">?' in sql for sql in calls)


def test_canonical_verification_fits_d1_function_argument_limit(database):
    _, plan, client = database
    client.db.setlimit(sqlite3.SQLITE_LIMIT_FUNCTION_ARG, 32)
    assert store.validate_canonical_state(client, plan, after=False)["counts"] == plan["tableCountsBefore"]


def test_uncommitted_prefix_reverses_exact_rows_and_releases_maintenance(database):
    package, plan, client = database
    original = store.validate_canonical_state(client, plan, after=False)
    other = existing_data(client.db)
    store.run(package, client, apply=True, max_batches=1)
    result = store.run(package, client, rollback=True)
    assert result["status"] == "rolled_back" and result["undoneBatches"] == 1
    assert not result["maintenanceLocked"] and store.validate_canonical_state(client, plan, after=False) == original
    assert existing_data(client.db) == other
    before = client.db.total_changes
    assert store.run(package, client, rollback=True)["status"] == "rolled_back"
    assert client.db.total_changes == before


def accepted_fixture(package, plan, client):
    store.run(package, client, apply=True)
    state = store.read_state(client, plan["planId"])
    read = json_text({"schemaVersion": 1, "releaseId": "f" * 64})
    source = json_text({"schemaVersion": 1, "sourceVersion": plan["afterSourceVersion"], "checkpointId": "f" * 64})
    charged, day = store.reserve(client, plan, state, 64, "accept_fixture")
    statements = [store._put("wtarg:read_current", "global", read),
                  store._put("wtarg:source_current", "global", source)]
    publication = {"readPointer": read, "sourcePointer": source, "releaseId": "f" * 64,
                   "sourceVersion": plan["afterSourceVersion"]}
    return store.commit(client, plan, charged, {**charged, "phase": "accepted", "publication": publication},
                        statements, day, release_lock=True)[0]


def test_accepted_cutover_restores_sql_and_paired_pointers_together(database):
    package, plan, client = database
    accepted_fixture(package, plan, client)
    assert store.raw_snapshot(client, store.LOCK) is None
    result = store.run(package, client, rollback=True)
    assert result["status"] == "rolled_back" and not result["maintenanceLocked"]
    assert store.raw_snapshot(client, "wtarg:read_current") is None
    assert store.raw_snapshot(client, "wtarg:source_current") is None
    store.validate_canonical_state(client, plan, after=False)


def test_newer_generation_prevents_postcommit_rollback_without_any_write(database):
    package, plan, client = database
    accepted_fixture(package, plan, client)
    with client.db:
        client.db.execute("UPDATE wta_snapshots SET payload_json=? WHERE kind='wtarg:read_current'",
                          (json_text({"schemaVersion": 1, "releaseId": "a" * 64}),))
    before = client.db.total_changes
    with pytest.raises(store.D1Error, match="newer accepted generation"):
        store.run(package, client, rollback=True)
    assert client.db.total_changes == before and store.raw_snapshot(client, store.LOCK) is None


def test_rollback_refuses_a_changed_after_image_and_keeps_recovery_lock(database):
    package, plan, client = database
    store.run(package, client, apply=True, max_batches=1)
    with client.db:
        client.db.execute("UPDATE wtarg_players SET display_name='Independent later edit' WHERE player_key='player-1'")
    with pytest.raises(sqlite3.IntegrityError):
        store.run(package, client, rollback=True)
    state = store.read_state(client, plan["planId"])
    assert state["phase"] == "rolling_back" and state["undoneBatches"] == 0
    name = scalar(client, "SELECT display_name FROM wtarg_players WHERE player_key='player-1'")
    assert name == "Independent later edit"
    assert store.raw_snapshot(client, store.LOCK) is not None


def test_shared_import_pool_prevents_a_new_catchup_allowance_on_same_day(database):
    package, plan, client = database
    state = json.loads(store.raw_snapshot(client, initial.CONTROL))
    used = state["writesByDay"].get(client.day, 0)
    attempt = {"utcDay": client.day, "reservedWrites": 60000 - used}
    with client.db:
        client.db.execute("INSERT INTO wta_snapshots VALUES(?,?,?,'now',NULL)",
                          (initial.ATTEMPTS, plan["importId"] + ":" + str(state["attempts"]), json_text(attempt)))
        state["attempts"] += 1
        state["writesByDay"][client.day] = 60000
        client.db.execute("UPDATE wta_snapshots SET payload_json=? WHERE kind=?", (json_text(state), initial.CONTROL))
    before = client.db.total_changes
    result = store.run(package, client, apply=True)
    assert result["status"] == "daily_budget" and result["nextBatch"] == 0
    assert client.db.total_changes == before and store.raw_snapshot(client, store.LOCK) is None


@pytest.mark.parametrize("failure", ["overrun", "missing_metadata"])
def test_finalization_usage_failure_restores_a_sticky_maintenance_fence(database, monkeypatch, failure):
    package, plan, client = database
    original, failed = client.batch, False

    def unavailable(statements):
        nonlocal failed
        result = original(statements)
        if not failed and any(item["params"] == [store.LOCK] and item["sql"].startswith("DELETE")
                              for item in statements):
            failed = True
            if failure == "overrun":
                result[0]["meta"]["rows_written"] = 1000
            else:
                result[0]["meta"].pop("size_after")
        return result

    monkeypatch.setattr(client, "batch", unavailable)
    with pytest.raises(store.D1Error, match="blocked for review"):
        accepted_fixture(package, plan, client)
    state = store.read_state(client, plan["planId"])
    assert state["phase"] == "accepted" and state["blocked"]
    assert store.raw_snapshot(client, store.LOCK) == store.lock_payload(plan)
    with pytest.raises(store.D1Error, match="blocked"):
        store.run(package, client, rollback=True)


def test_zero_delta_can_reach_the_staged_phase_needed_for_first_acceptance(staged, tmp_path, monkeypatch):
    original, sources, _, _, _ = staged
    schema = ROOT / "cloudflare/schema.sql"
    monkeypatch.setattr(preparation, "_contracts", lambda: {
        str(schema.relative_to(ROOT.parent)): digest(schema.read_bytes()),
    })
    report = preparation.prepare(original, snapshot=sources, resumable=True)
    assert report["status"] == "prepared", report
    package = Path(report["resumablePackage"])
    _, plan = store.load_package(package)
    assert plan["batches"] == []
    with LocalD1(tmp_path / "zero.sqlite", day="2026-11-15", initialize=True) as client:
        initial.run(original, client, initialize=True, apply=True)
        result = store.run(package, client, apply=True)
        assert result["status"] == "staged" and result["phase"] == "staged"
        assert store.read_state(client, plan["planId"])["phase"] == "staged"
        assert result["nextBatch"] == 0 and result["maintenanceLocked"]


def test_same_length_journal_value_change_is_rejected_before_resume(database):
    package, plan, client = database
    store.run(package, client, apply=True, max_batches=1)
    scope = plan["planId"] + ":000000"
    raw = store.raw_snapshot(client, store.JOURNAL, scope)
    journal = json.loads(raw)
    packed = journal["packedOperations"]
    journal["packedOperations"] = ("B" if packed.startswith("A") else "A") + packed[1:]
    changed = json_text(journal)
    assert len(raw.encode()) == len(changed.encode())
    with client.db:
        client.db.execute("UPDATE wta_snapshots SET payload_json=? WHERE kind=? AND scope=?",
                          (changed, store.JOURNAL, scope))
    before = client.db.total_changes
    with pytest.raises(store.D1Error, match="undo operations"):
        store.run(package, client, apply=True)
    assert client.db.total_changes == before and store.raw_snapshot(client, store.LOCK) is not None


@pytest.mark.parametrize("ddl", ["CREATE INDEX unreviewed_cost ON wtarg_players(display_name)",
                                 "ALTER TABLE wtarg_players ADD COLUMN unreviewed_column TEXT"])
def test_unreviewed_remote_index_or_column_fails_before_new_reservation(database, ddl):
    package, plan, client = database
    with client.db:
        client.db.execute(ddl)
    before = client.db.total_changes
    with pytest.raises(store.D1Error, match="schema differs"):
        store.run(package, client, apply=True)
    assert client.db.total_changes == before
    assert store.read_state(client, plan["planId"]) is None and store.raw_snapshot(client, store.LOCK) is None
