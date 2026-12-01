"""Real-D1 staging protocol integrity, exercised through a transactional SQLite adapter."""

import json
import re
import sqlite3
from contextlib import suppress

import pytest
from test_cloudflare_production_import import local as local
from test_cloudflare_production_import import package_rows, player

from cloudflare import stage_production_import as staging
from cloudflare.rehearse_import import BACKEND, existing_data

CONTROL = "wtarg:production_import_remote"
JOURNAL = "wtarg:production_import_remote_batch"
DAY = "2026-11-14"


class FakeD1:
    """Match query/batch semantics, including CHECK failures rolling back every batch statement."""

    def __init__(self):
        self.db = sqlite3.connect(":memory:")
        self.db.row_factory = sqlite3.Row
        self.db.execute("PRAGMA foreign_keys=ON")
        self.db.executescript((BACKEND / "shared-schema.sql").read_text())
        self.db.executescript((BACKEND / "schema.sql").read_text())
        self.db.execute("INSERT INTO wta_snapshots VALUES('calendar','global','{\"live\":\"HC\"}','now',NULL)")
        self.db.execute("UPDATE entry_list_state SET snapshot='{\"live\":\"Tracker\"}' WHERE id=1")
        self.db.commit()
        self.clock = sqlite3.connect(":memory:")
        self.day = DAY
        self.db.create_function("date", -1, self.date)
        self.calls = []
        self.before_batch = None
        self.lose_commit_response = False
        self.data_commits = 0
        self.size_override = None
        self.missing_size = False
        self.metadata_write_override = None

    def date(self, *args):
        args = tuple(self.day + "T12:00:00Z" if item == "now" else item for item in args)
        return self.clock.execute("SELECT date(" + ",".join("?" for _ in args) + ")", args).fetchone()[0]

    @staticmethod
    def data_batch(statements):
        return any(re.search(r'INSERT\s+INTO\s+"?wtarg_players\b', item["sql"], re.I) for item in statements)

    def _execute(self, sql, params):
        self.calls.append((sql, list(params)))
        before = self.db.total_changes
        cursor = self.db.execute(sql, params)
        rows = [dict(row) for row in cursor.fetchall()] if cursor.description else []
        writes = self.db.total_changes - before
        if self.metadata_write_override is not None and re.search(r'INSERT\s+INTO\s+"?wtarg_players\b', sql, re.I):
            writes = self.metadata_write_override
        size = max(5000000, self.db.execute("PRAGMA page_count").fetchone()[0]
                   * self.db.execute("PRAGMA page_size").fetchone()[0])
        meta = {"rows_written": writes, "rows_read": len(rows), "changes": writes,
                "size_after": self.size_override if self.size_override is not None else size}
        if self.missing_size:
            meta.pop("size_after")
        return {"success": True, "results": rows, "meta": meta}

    def query(self, sql, params=None):
        with self.db:
            return self._execute(sql, params or [])

    def batch(self, statements):
        is_data = self.data_batch(statements)
        if self.before_batch:
            self.before_batch(self, statements)
        with self.db:
            results = [self._execute(item["sql"], item.get("params", [])) for item in statements]
        if is_data:
            self.data_commits += 1
            if self.lose_commit_response:
                self.lose_commit_response = False
                raise TimeoutError("The commit succeeded but its response was lost.")
        return results

    def state(self):
        row = self.db.execute("SELECT payload_json FROM wta_snapshots WHERE kind=? AND scope='global'",
                              (CONTROL,)).fetchone()
        return json.loads(row[0]) if row else None

    def scalar(self, sql, params=()):
        return self.db.execute(sql, params).fetchone()[0]

    def close(self):
        pass


@pytest.fixture
def client():
    fake = FakeD1()
    try:
        yield fake
    finally:
        fake.db.close()
        fake.clock.close()


def test_default_preflight_never_creates_schema_or_writes_data(local, client):
    package = package_rows(local, [("wtarg_players", [player(1)])])
    before = existing_data(client.db)
    tables = client.scalar("SELECT COUNT(*) FROM sqlite_schema WHERE type='table'")
    result = staging.run(package, client)
    assert result["status"] == "needs_schema"
    assert client.state() is None and existing_data(client.db) == before
    assert client.scalar("SELECT COUNT(*) FROM sqlite_schema WHERE type='table'") == tables
    assert all(not re.match(r"\s*(?:INSERT|UPDATE|DELETE|CREATE|ALTER|DROP)", sql, re.I) for sql, _ in client.calls)


def test_initialization_is_additive_and_staging_never_activates_a_release(local, client):
    package = package_rows(local, [("wtarg_players", [player(1), player(2)])])
    before = existing_data(client.db)
    staging.run(package, client, initialize=True)
    result = staging.run(package, client, apply=True)
    assert result["status"] == "staged"
    assert client.scalar("SELECT COUNT(*) FROM wtarg_players") == 2
    assert client.scalar("SELECT COUNT(*) FROM wta_snapshots WHERE kind=?", (JOURNAL,)) == 1
    assert existing_data(client.db) == before
    assert client.scalar("SELECT COUNT(*) FROM wta_snapshots WHERE kind IN "
                         "('wtarg:read_current','wtarg:read_accepted','wtarg:source_current')") == 0


def test_sql_failure_rolls_back_the_whole_commit_but_keeps_the_attempt_reservation(local, client):
    first = player(1)
    second = {**player(2), "name_key": first["name_key"]}
    package = package_rows(local, [("wtarg_players", [first, second])])
    staging.run(package, client, initialize=True)
    before = client.state()
    with pytest.raises((ValueError, RuntimeError, sqlite3.IntegrityError)):
        staging.run(package, client, apply=True)
    state = client.state()
    assert state["nextBatch"] == 0
    assert sum(state["writesByDay"].values()) > sum(before["writesByDay"].values())
    assert client.scalar("SELECT COUNT(*) FROM wtarg_players") == 0
    assert client.scalar("SELECT COUNT(*) FROM wta_snapshots WHERE kind=?", (JOURNAL,)) == 0


@pytest.mark.parametrize("mode", ["delete", "change"])
def test_commit_cas_fails_closed_when_control_disappears_or_changes(local, client, mode):
    package = package_rows(local, [("wtarg_players", [player(1)])])
    staging.run(package, client, initialize=True)

    def interfere(fake, statements):
        if not fake.data_batch(statements):
            return
        fake.before_batch = None
        with fake.db:
            if mode == "delete":
                fake.db.execute("DELETE FROM wta_snapshots WHERE kind=?", (CONTROL,))
            else:
                state = fake.state()
                state["pending"]["token"] = "independent-reservation"
                fake.db.execute("UPDATE wta_snapshots SET payload_json=? WHERE kind=?", (json.dumps(state), CONTROL))

    client.before_batch = interfere
    with pytest.raises((ValueError, RuntimeError, sqlite3.IntegrityError)):
        staging.run(package, client, apply=True)
    assert client.scalar("SELECT COUNT(*) FROM wtarg_players") == 0
    assert client.scalar("SELECT COUNT(*) FROM wta_snapshots WHERE kind=?", (JOURNAL,)) == 0


def test_daily_quota_survives_restarts_and_new_days_use_the_d1_clock(local, client):
    package = package_rows(local, [("wtarg_players", [player(1)]), ("wtarg_players", [player(2)])], allowance=535)
    staging.run(package, client, initialize=True)
    first = staging.run(package, client, apply=True)
    assert first["status"] == "daily_budget"
    assert client.scalar("SELECT COUNT(*) FROM wtarg_players") == 1
    usage = client.state()["writesByDay"].copy()
    repeated = staging.run(package, client, apply=True)
    assert repeated["status"] == "daily_budget" and client.state()["writesByDay"] == usage
    client.day = "2026-11-15"
    assert staging.run(package, client, apply=True)["status"] == "staged"
    assert client.scalar("SELECT COUNT(*) FROM wtarg_players") == 2
    assert set(client.state()["writesByDay"]) == {DAY, "2026-11-15"}


def test_midnight_between_reservation_and_commit_cannot_apply_an_unfenced_batch(local, client):
    package = package_rows(local, [("wtarg_players", [player(1)])])
    staging.run(package, client, initialize=True)

    def midnight(fake, statements):
        if fake.data_batch(statements):
            fake.before_batch = None
            fake.day = "2026-11-15"

    client.before_batch = midnight
    with pytest.raises((ValueError, RuntimeError, sqlite3.IntegrityError)):
        staging.run(package, client, apply=True)
    assert client.scalar("SELECT COUNT(*) FROM wtarg_players") == 0
    assert client.scalar("SELECT COUNT(*) FROM wta_snapshots WHERE kind=?", (JOURNAL,)) == 0


@pytest.mark.parametrize("failure", ["capacity", "missing_metadata"])
def test_unverified_or_full_storage_refuses_mutations(local, client, failure):
    package = package_rows(local, [("wtarg_players", [player(1)])])
    staging.run(package, client, initialize=True)
    if failure == "capacity":
        client.size_override = 400000000
    else:
        client.missing_size = True
    before = client.state()
    with pytest.raises((ValueError, RuntimeError)):
        staging.run(package, client, apply=True)
    assert client.state() == before
    assert client.scalar("SELECT COUNT(*) FROM wtarg_players") == 0


def test_lost_commit_response_is_recovered_without_duplicate_rows_or_recharging(local, client):
    package = package_rows(local, [("wtarg_players", [player(1)])])
    staging.run(package, client, initialize=True)
    client.lose_commit_response = True
    with suppress(TimeoutError, ValueError, RuntimeError):
        staging.run(package, client, apply=True)
    usage = client.state()["writesByDay"].copy()
    assert staging.run(package, client, apply=True)["status"] == "staged"
    assert client.data_commits == 1
    assert client.scalar("SELECT COUNT(*) FROM wtarg_players") == 1
    assert client.scalar("SELECT COUNT(*) FROM wta_snapshots WHERE kind=?", (JOURNAL,)) == 1
    assert client.state()["writesByDay"] == usage


def test_retry_after_a_failed_commit_retains_the_old_charge_and_reserves_a_new_attempt(local, client):
    package = package_rows(local, [("wtarg_players", [player(1)])])
    staging.run(package, client, initialize=True)

    def fail_once(fake, statements):
        if fake.data_batch(statements):
            fake.before_batch = None
            raise RuntimeError("Transient failure before commit.")

    client.before_batch = fail_once
    with pytest.raises(RuntimeError):
        staging.run(package, client, apply=True)
    failed = client.state()
    assert failed["pending"] is not None and failed["attempts"] == 1 and failed["nextBatch"] == 0
    reserved = failed["pending"]["reservedWrites"]
    assert staging.run(package, client, apply=True)["status"] == "staged"
    recovered = client.state()
    assert recovered["attempts"] == 2 and recovered["pending"] is None
    assert recovered["writesByDay"][DAY] == failed["writesByDay"][DAY] + reserved
    assert client.scalar("SELECT COUNT(*) FROM wtarg_players") == 1
    assert client.scalar("SELECT COUNT(*) FROM wta_snapshots WHERE kind=?", (JOURNAL,)) == 1


def test_reset_accounting_is_rejected_before_importing_another_batch(local, client):
    package = package_rows(local, [("wtarg_players", [player(1)]), ("wtarg_players", [player(2)])])
    staging.run(package, client, initialize=True)
    staging.run(package, client, apply=True, max_batches=1)
    state = client.state()
    state["writesByDay"] = {}
    with client.db:
        client.db.execute("UPDATE wta_snapshots SET payload_json=? WHERE kind=?", (json.dumps(state), CONTROL))
    with pytest.raises((ValueError, RuntimeError)):
        staging.run(package, client, apply=True)
    assert client.scalar("SELECT COUNT(*) FROM wtarg_players") == 1


def test_import_ownership_cannot_be_replaced_by_a_different_package(local, client):
    rows = [("wtarg_players", [player(1)])]
    first = package_rows(local / "first", rows)
    second = package_rows(local / "second", rows, release_id="d" * 64)
    staging.run(first, client, initialize=True)
    state = client.state()
    with pytest.raises((ValueError, RuntimeError)):
        staging.run(second, client, initialize=True)
    assert client.state() == state
    assert client.scalar("SELECT COUNT(*) FROM wtarg_players") == 0


@pytest.mark.parametrize("kind", ["wtarg:read_current", "wtarg:source_current", "wtarg:read_accepted"])
def test_an_accepted_release_prevents_further_staging(local, client, kind):
    package = package_rows(local, [("wtarg_players", [player(1)])])
    staging.run(package, client, initialize=True)
    with client.db:
        client.db.execute("INSERT INTO wta_snapshots VALUES(?, 'global', '{}', 'now', NULL)", (kind,))
    with pytest.raises((ValueError, RuntimeError, sqlite3.IntegrityError)):
        staging.run(package, client, apply=True)
    assert client.scalar("SELECT COUNT(*) FROM wtarg_players") == 0


def test_changed_staged_rows_are_detected_before_resuming(local, client):
    package = package_rows(local, [("wtarg_players", [player(1)]), ("wtarg_players", [player(2)])])
    staging.run(package, client, initialize=True)
    staging.run(package, client, apply=True, max_batches=1)
    with client.db:
        client.db.execute("UPDATE wtarg_players SET display_name='Independent edit' WHERE player_key='player-1'")
    with pytest.raises((ValueError, RuntimeError)):
        staging.run(package, client, apply=True)
    assert client.scalar("SELECT COUNT(*) FROM wtarg_players") == 1


def test_unexpected_actual_write_cost_blocks_later_batches_and_restarts(local, client):
    package = package_rows(local, [("wtarg_players", [player(1)]), ("wtarg_players", [player(2)])])
    staging.run(package, client, initialize=True)
    client.metadata_write_override = 10000
    with suppress(ValueError, RuntimeError):
        staging.run(package, client, apply=True)
    assert client.scalar("SELECT COUNT(*) FROM wtarg_players") == 1
    client.metadata_write_override = None
    with pytest.raises((ValueError, RuntimeError)):
        staging.run(package, client, apply=True)
    assert client.scalar("SELECT COUNT(*) FROM wtarg_players") == 1


def test_reviewed_budget_raise_resumes_above_sixty_thousand_without_changing_package_or_old_receipts(local, client):
    package = package_rows(local, [("wtarg_players", [player(index * 250 + row) for row in range(250)])
                                   for index in range(96)])
    frozen = {str(path.relative_to(package)): path.read_bytes() for path in package.rglob("*") if path.is_file()}
    staging.run(package, client, initialize=True)
    initial = staging.run(package, client, apply=True)
    assert initial["status"] == "daily_budget" and initial["nextBatch"] == 77
    old = client.state()
    receipts = client.db.execute("SELECT scope,payload_json FROM wta_snapshots WHERE kind=? ORDER BY scope",
                                (JOURNAL,)).fetchall()
    before = client.db.total_changes
    raised = staging.run(package, client, apply=True, daily_writes=70000)
    state = client.state()
    assert raised["status"] == "daily_budget" and raised["nextBatch"] == 90
    assert raised["dailyWriteAllowance"] == 70000 and raised["planDailyWriteAllowance"] == 60000
    assert raised["measuredWritesThisRun"] == client.db.total_changes - before
    assert state["importId"] == old["importId"]
    assert state["writesByDay"][DAY] == 69828
    assert state["budgetAmendment"] == {
        "schemaVersion": 1, "utcDay": DAY, "previousAllowance": 60000,
        "dailyWriteAllowance": 70000, "reservedWrites": staging.BUDGET_AMENDMENT_RESERVE,
    }
    for scope, payload in receipts:
        assert client.scalar("SELECT payload_json FROM wta_snapshots WHERE kind=? AND scope=?",
                             (JOURNAL, scope)) == payload
    unchanged = {str(path.relative_to(package)): path.read_bytes() for path in package.rglob("*") if path.is_file()}
    assert unchanged == frozen
    for options in ({}, {"daily_writes": 70000}):
        repeated = staging.run(package, client, apply=True, **options)
        assert repeated["measuredWritesThisRun"] == 0 and client.state() == state
    client.day = "2026-11-15"
    resumed = staging.run(package, client, apply=True)
    assert resumed["status"] == "staged" and resumed["dailyWriteAllowance"] == 70000
    assert client.state()["writesByDay"][DAY] == 69828
    assert client.state()["writesByDay"][client.day] == 4620
    assert client.scalar("SELECT COUNT(*) FROM wtarg_players") == 24000


def test_second_budget_raise_preserves_previous_caps_and_existing_reservations(local, client):
    package = package_rows(local, [("wtarg_players", [player(index)]) for index in range(1, 5)])
    staging.run(package, client, initialize=True)
    with pytest.raises(staging.D1Error, match="preceding approved allowance"):
        staging.run(package, client, apply=True, daily_writes=80000)
    staging.run(package, client, apply=True, max_batches=1)
    client.day = "2026-11-15"
    staging.run(package, client, apply=True, daily_writes=70000, max_batches=1)
    client.day = "2026-11-16"
    staging.run(package, client, apply=True, max_batches=1)
    before = client.state()
    raised = staging.run(package, client, apply=True, daily_writes=80000)
    state = client.state()
    _, plan = staging.load_plan(package)

    assert raised["status"] == "staged" and raised["appliedBatches"] == 1
    assert raised["dailyWriteAllowance"] == 80000
    assert state["budgetAmendment"] == before["budgetAmendment"]
    assert raised["secondBudgetAmendment"] == {
        "schemaVersion": 1, "utcDay": client.day, "previousAllowance": 70000,
        "dailyWriteAllowance": 80000, "reservedWrites": staging.BUDGET_AMENDMENT_RESERVE,
    }
    assert state["writesByDay"] == {
        **before["writesByDay"],
        client.day: before["writesByDay"][client.day] + staging.BUDGET_AMENDMENT_RESERVE
        + plan["batches"][3]["estimatedWrites"] + staging.EXTRA_RESERVE,
    }
    assert [staging.daily_allowance(state, plan, day) for day in (
        DAY, "2026-11-15", client.day, "2026-11-17",
    )] == [60000, 70000, 80000, 80000]
    repeated = staging.run(package, client, apply=True, daily_writes=80000)
    assert repeated["measuredWritesThisRun"] == 0 and client.state() == state


def test_one_day_budget_expires_at_utc_rollover_and_preserves_its_reservations(local, client):
    package = package_rows(local, [("wtarg_players", [player(index)]) for index in range(1, 7)])
    staging.run(package, client, initialize=True)
    staging.run(package, client, apply=True, daily_writes=70000, max_batches=1)
    client.day = "2026-11-15"
    staging.run(package, client, apply=True, daily_writes=80000, max_batches=1)

    client.day = "2026-11-28"
    before = staging.run(package, client, apply=True, max_batches=1)
    topped_up = staging.run(package, client, apply=True, daily_writes=90000, max_batches=1)
    _, plan = staging.load_plan(package)
    expected_extra = (staging.BUDGET_AMENDMENT_RESERVE + staging.EXTRA_RESERVE
                      + plan["batches"][3]["estimatedWrites"])
    assert topped_up["dailyWriteAllowance"] == 90000
    assert topped_up["writesByDay"] == {
        **before["writesByDay"], client.day: before["writesByDay"][client.day] + expected_extra,
    }
    repeated = staging.run(package, client)
    assert repeated["dailyWriteAllowance"] == 90000 and repeated["writesByDay"] == topped_up["writesByDay"]

    client.day = "2026-11-29"
    assert staging.run(package, client)["dailyWriteAllowance"] == 80000
    second_top_up = staging.run(package, client, apply=True, daily_writes=90000, max_batches=1)
    assert second_top_up["dailyWriteAllowance"] == 90000
    assert second_top_up["writesByDay"]["2026-11-29"] == (
        staging.BUDGET_AMENDMENT_RESERVE + staging.EXTRA_RESERVE + plan["batches"][4]["estimatedWrites"]
    )
    assert second_top_up["oneDayBudgetAmendment"] == topped_up["oneDayBudgetAmendment"]
    assert second_top_up["secondOneDayBudgetAmendment"]["utcDay"] == "2026-11-29"
    client.day = "2026-11-30"
    before_retry = client.state()
    with pytest.raises(staging.D1Error, match="approved for 2026-11-30"):
        staging.run(package, client, apply=True, daily_writes=90000)
    assert client.state() == before_retry
    resumed = staging.run(package, client, apply=True)
    assert resumed["status"] == "staged" and resumed["dailyWriteAllowance"] == 80000
    assert resumed["writesByDay"]["2026-11-28"] == topped_up["writesByDay"]["2026-11-28"]
    assert resumed["writesByDay"]["2026-11-29"] == second_top_up["writesByDay"]["2026-11-29"]


@pytest.mark.parametrize("daily_writes,apply", [(70000, False), (80000, False), (90000, False),
                                                (60000, True), (80001, True),
                                                (True, True), (70000.0, True)])
def test_budget_raise_requires_explicit_bounded_apply_and_does_not_write_on_invalid_requests(
    local, client, daily_writes, apply,
):
    package = package_rows(local, [("wtarg_players", [player(1)])])
    staging.run(package, client, initialize=True)
    before, changes = client.state(), client.db.total_changes
    client.calls.clear()
    with pytest.raises(ValueError, match="daily-writes 70000"):
        staging.run(package, client, apply=apply, daily_writes=daily_writes)
    assert client.state() == before and client.db.total_changes == changes and client.calls == []


@pytest.mark.parametrize("problem", ["pending", "blocked", "smaller_base"])
def test_budget_raise_cannot_clear_pending_or_blocked_work_or_override_an_unrelated_package(local, client, problem):
    package = package_rows(local, [("wtarg_players", [player(1)])],
                           allowance=535 if problem == "smaller_base" else 60000)
    staging.run(package, client, initialize=True)
    if problem in {"pending", "blocked"}:
        state = client.state()
        if problem == "pending":
            def fail(fake, statements):
                if fake.data_batch(statements):
                    fake.before_batch = None
                    raise RuntimeError("Unresolved data commit")
            client.before_batch = fail
            with pytest.raises(RuntimeError):
                staging.run(package, client, apply=True)
        else:
            state["blocked"] = {"reason": "observed_cost"}
            with client.db:
                client.db.execute("UPDATE wta_snapshots SET payload_json=? WHERE kind=?", (json.dumps(state), CONTROL))
    before, changes = client.state(), client.db.total_changes
    with pytest.raises(staging.D1Error):
        staging.run(package, client, apply=True, daily_writes=70000)
    assert client.state() == before and client.db.total_changes == changes


@pytest.mark.parametrize("field,value", [("reservedWrites", 0), ("utcDay", "2026-02-30"),
                                        ("dailyWriteAllowance", 80000), ("previousAllowance", 535)])
def test_budget_amendment_tampering_is_rejected_before_more_rows(local, client, field, value):
    package = package_rows(local, [("wtarg_players", [player(1)]), ("wtarg_players", [player(2)])])
    staging.run(package, client, initialize=True)
    staging.run(package, client, apply=True, daily_writes=70000, max_batches=1)
    state = client.state()
    state["budgetAmendment"][field] = value
    with client.db:
        client.db.execute("UPDATE wta_snapshots SET payload_json=? WHERE kind=?", (json.dumps(state), CONTROL))
    changes = client.db.total_changes
    with pytest.raises(staging.D1Error):
        staging.run(package, client, apply=True)
    assert client.db.total_changes == changes and client.scalar("SELECT COUNT(*) FROM wtarg_players") == 1


@pytest.mark.parametrize("race", ["midnight", "independent_writer"])
def test_budget_amendment_is_fenced_by_server_day_and_exact_previous_control(local, client, monkeypatch, race):
    package = package_rows(local, [("wtarg_players", [player(1)])])
    staging.run(package, client, initialize=True)
    previous = client.state()
    original = client.query

    def query(sql, params=None):
        if params and len(params) == 6 and isinstance(params[4], str) and '"budgetAmendment"' in params[4]:
            if race == "midnight":
                client.day = "2026-11-15"
            else:
                with client.db:
                    client.db.execute("UPDATE wta_snapshots SET payload_json=? WHERE kind=?",
                                      (json.dumps({**previous, "independent_writer": True}), CONTROL))
        return original(sql, params)

    monkeypatch.setattr(client, "query", query)
    with pytest.raises(sqlite3.IntegrityError):
        staging.run(package, client, apply=True, daily_writes=70000)
    assert "budgetAmendment" not in client.state()
    assert client.state()["writesByDay"] == previous["writesByDay"]
    assert client.scalar("SELECT COUNT(*) FROM wtarg_players") == 0


@pytest.mark.parametrize("failure", ["unknown", "overrun"])
def test_unverified_budget_amendment_metadata_blocks_further_staging(local, client, monkeypatch, failure):
    package = package_rows(local, [("wtarg_players", [player(1)])])
    staging.run(package, client, initialize=True)
    original = client.query

    def query(sql, params=None):
        result = original(sql, params)
        if (params and len(params) == 6 and isinstance(params[4], str)
                and '"budgetAmendment"' in params[4] and '"blocked"' not in params[4]):
            if failure == "unknown":
                result["meta"].pop("rows_written")
            else:
                result["meta"]["rows_written"] = 1000
        return result

    monkeypatch.setattr(client, "query", query)
    with pytest.raises(staging.D1Error):
        staging.run(package, client, apply=True, daily_writes=70000)
    state = client.state()
    assert state["blocked"] and state["budgetAmendment"]["reservedWrites"] == staging.BUDGET_AMENDMENT_RESERVE
    assert client.scalar("SELECT COUNT(*) FROM wtarg_players") == 0
    with pytest.raises(staging.D1Error, match="blocked"):
        staging.run(package, client, apply=True)
