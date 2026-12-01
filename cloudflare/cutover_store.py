"""Fenced, resumable WTARG canonical catch-up and exact reverse recovery."""

from __future__ import annotations

import json
import math
import uuid
from contextlib import nullcontext
from datetime import date
from pathlib import Path

from cloudflare.assess_import import json_text
from cloudflare.catchup_package import (
    BATCH_RESERVE,
    MAX_UNDO_BYTES,
    canonical_filter,
    hash_rows,
    load_package,
    pack_undo,
    read_batch,
    verify_undo,
)
from cloudflare.collector_delta import DELETABLE, TABLES
from cloudflare.d1_client import D1Client, D1Error
from cloudflare.prepare_production_import import SOURCE_STATE
from cloudflare.prepare_read_release import encoded
from cloudflare.stage_production_import import CONTROL as IMPORT_CONTROL
from cloudflare.stage_production_import import metadata, query, server_info, stamp, statement

CONTROL = "wtarg:cutover"
LOCK = "wtarg:admin_lock"
ATTEMPTS = "wtarg:cutover_attempt"
JOURNAL = "wtarg:cutover_batch"
UNDO = "wtarg:cutover_undo"
GUARD = "wtarg:cutover_guard"
POINTERS = ("wtarg:read_current", "wtarg:source_current", "wtarg:read_previous", "wtarg:source_previous")
NO_JOB = "NOT EXISTS(SELECT 1 FROM wtarg_jobs WHERE job_key='wtarg:collector:global' AND status='running')"
HIDDEN = "NOT EXISTS(SELECT 1 FROM wta_snapshots WHERE kind IN " \
         "('wtarg:read_accepted','wtarg:read_current','wtarg:source_current'))"
SHARED_ALLOWANCE = 60000
RESERVATION_BOUND = 16
MIN_RESERVATION = 32


def raw_snapshot(client, kind: str, scope: str = "global") -> str | None:
    rows = query(client, "SELECT payload_json FROM wta_snapshots WHERE kind=? AND scope=?", (kind, scope))
    return rows[0]["payload_json"] if rows else None


def read_state(client, plan_id: str) -> dict | None:
    raw = raw_snapshot(client, CONTROL, plan_id)
    return json.loads(raw) if raw is not None else None


def _undo_body(payload: str | None, descriptor: dict) -> bytes:
    try:
        journal = json.loads(payload) if payload is not None else None
        if (not isinstance(journal, dict) or journal.get("schemaVersion") != 2
                or journal.get("index") != descriptor["index"]
                or journal.get("operationsHash") != descriptor["sha256"]):
            raise ValueError("Invalid undo receipt identity.")
        return verify_undo(journal.get("packedOperations"), descriptor)
    except (TypeError, ValueError) as error:
        raise D1Error("Stored undo operations differ from their immutable canonical batch.") from error


def lock_payload(plan: dict) -> str:
    return json_text({"schemaVersion": 1, "planId": plan["planId"], "phase": "maintenance"})


def _put(kind: str, scope: str, payload: str, *, replace: bool = False):
    if len(payload.encode("utf-8")) > 1900000:
        raise D1Error("Cutover snapshot exceeds the reviewed payload bound.")
    suffix = " ON CONFLICT(kind,scope) DO UPDATE SET payload_json=excluded.payload_json," \
             "fetched_at=excluded.fetched_at,expires_at=NULL" if replace else ""
    return statement("INSERT INTO wta_snapshots(kind,scope,payload_json,fetched_at,expires_at) "
                     "VALUES(?,?,?,?,NULL)" + suffix, (kind, scope, payload, stamp()))


def _pool(client, day: str) -> int:
    initial = raw_snapshot(client, IMPORT_CONTROL)
    initial_value = json.loads(initial).get("writesByDay", {}).get(day, 0) if initial else 0
    collector = query(client, "SELECT payload_json FROM wtarg_source_state WHERE source='wtarg:collector' AND scope=?",
                      ("write-budget:" + day,))
    collector_value = json.loads(collector[0]["payload_json"]).get("reserved", 0) if collector else 0
    admin = query(client, "SELECT COALESCE(SUM(json_extract(payload_json,'$.reservedWrites')),0) AS n "
                  "FROM wta_snapshots WHERE kind=? AND json_extract(payload_json,'$.utcDay')=?",
                  (ATTEMPTS, day))[0]["n"]
    values = (initial_value, collector_value, admin)
    if any(type(value) is not int or value < 0 for value in values):
        raise D1Error("Shared import/collector/cutover reservations are invalid.")
    return sum(values)


def _pool_guard(day: str, expected: int) -> tuple[str, list]:
    sql = ("COALESCE((SELECT json_extract(payload_json,?) FROM wta_snapshots WHERE kind=? AND scope='global'),0) "
           "+ COALESCE((SELECT json_extract(payload_json,'$.reserved') FROM wtarg_source_state "
           "WHERE source='wtarg:collector' AND scope=?),0) "
           "+ COALESCE((SELECT SUM(json_extract(payload_json,'$.reservedWrites')) FROM wta_snapshots "
           "WHERE kind=? AND json_extract(payload_json,'$.utcDay')=?),0)=?")
    return sql, ['$.writesByDay."' + day + '"', IMPORT_CONTROL, "write-budget:" + day, ATTEMPTS, day, expected]


def _guard(plan: dict, state: dict | None, day: str, *, initial: bool = False,
           condition: str = "1", values=()):
    scope = plan["planId"] + ":" + uuid.uuid4().hex
    expected = None if state is None else json_text(state)
    lock = "NOT EXISTS(SELECT 1 FROM wta_snapshots WHERE kind=? AND scope='global')" if initial else \
           "(SELECT payload_json FROM wta_snapshots WHERE kind=? AND scope='global') IS ?"
    params = [CONTROL, plan["planId"], expected, LOCK]
    if not initial:
        params.append(lock_payload(plan))
    sql = ("(SELECT payload_json FROM wta_snapshots WHERE kind=? AND scope=?) IS ? AND " + lock
           + " AND date('now')=? AND " + NO_JOB + " AND (" + condition + ")")
    start = statement("INSERT INTO wta_snapshots(kind,scope,payload_json,fetched_at,expires_at) "
                      "VALUES(?,?,CASE WHEN " + sql + " THEN '{}' ELSE '[' END,?,NULL)",
                      (GUARD, scope, *params, day, *values, stamp()))
    end = statement("DELETE FROM wta_snapshots WHERE kind=? AND scope=?", (GUARD, scope))
    return start, end, scope


def _actual(results) -> int:
    return sum(metadata(item)["rows_written"] for item in results)


def _quarantine(client, plan: dict, reason: str, *, reserved=None, actual=None):
    """Persist an emergency fence when a committed result cannot safely release maintenance."""
    state = read_state(client, plan["planId"])
    if state is None:
        raise D1Error("Cutover outcome is uncertain; preserve the maintenance evidence for review.")
    updated = {**state, "blocked": {"reason": reason, "reserved": reserved, "actual": actual}}
    scope = plan["planId"] + ":" + uuid.uuid4().hex
    condition = ("(SELECT payload_json FROM wta_snapshots WHERE kind=? AND scope=?) IS ? AND "
                 "((SELECT payload_json FROM wta_snapshots WHERE kind=? AND scope='global') IS NULL OR "
                 "(SELECT payload_json FROM wta_snapshots WHERE kind=? AND scope='global') IS ?)")
    guard = statement("INSERT INTO wta_snapshots(kind,scope,payload_json,fetched_at,expires_at) VALUES("
                      "?,?,CASE WHEN " + condition + " THEN '{}' ELSE '[' END,?,NULL)",
                      (GUARD, scope, CONTROL, plan["planId"], json_text(state), LOCK, LOCK,
                       lock_payload(plan), stamp()))
    _actual(client.batch([guard, _put(LOCK, "global", lock_payload(plan), replace=True),
                          _put(CONTROL, plan["planId"], json_text(updated), replace=True),
                          statement("DELETE FROM wta_snapshots WHERE kind=? AND scope=?", (GUARD, scope))]))
    raise D1Error("Cutover usage is uncertain or exceeded its reservation; maintenance is blocked for review.")


def _checked(client, plan: dict, statements: list) -> int:
    if len(statements) > 35 or len(encoded({"id": 100000, "op": "batch", "statements": statements})) > 1050000:
        raise D1Error("Cutover transaction exceeds its bounded administrative transport.")
    results = client.batch(statements)
    try:
        return _actual(results)
    except D1Error:
        _quarantine(client, plan, "missing_write_metadata")


def _block(client, plan: dict, state: dict, day: str, reserved: int, actual: int):
    _quarantine(client, plan, "actual_write_cost", reserved=reserved, actual=actual)


def _production(package: Path, plan: dict, *, recovery: bool = False):
    if plan.get("localOnly") is not False or plan.get("reviewedProductionRevision") is not True:
        raise D1Error("Remote cutover requires a reviewed production package and verified final legacy provenance.")
    from cloudflare.cutover_provenance import validate_production

    validate_production(package, plan, recovery=recovery)


def _import_state(client, plan: dict) -> tuple[dict, str]:
    raw = raw_snapshot(client, IMPORT_CONTROL)
    state = json.loads(raw) if raw else None
    if (not isinstance(state, dict) or state.get("importId") != plan["importId"]
            or state.get("schemaReady") is not True or state.get("pending") is not None or state.get("blocked")):
        raise D1Error("The matching historical import must be complete and free of unresolved attempts.")
    from cloudflare.rehearse_production_import import load_plan
    from cloudflare.stage_production_import import _schema, _validate_state

    _, initial = load_plan(Path(plan["importPackage"]))
    if state.get("nextBatch") != len(initial["batches"]):
        raise D1Error("Historical staging must finish before canonical catch-up starts.")
    expected, installed = _schema(Path(plan["importPackage"]), client)
    if set(expected) != set(installed):
        raise D1Error("Canonical catch-up requires the complete reviewed WTARG schema.")
    _validate_state(client, state, initial)
    return state, raw


def validate_canonical_state(client, plan: dict, *, after: bool = True) -> dict:
    """Compare all canonical rows, retaining only explicitly known runtime exclusions."""
    counts, hashes = {}, {}
    for table in TABLES:
        layout = plan["layouts"][table]
        order = ",".join('"' + key + '"' for key in layout["keys"])
        condition = canonical_filter(table)

        def rows(table=table, layout=layout, condition=condition, order=order):
            last, count = None, 0
            keys = layout["keys"]
            key_columns = ",".join('"' + key + '"' for key in keys)
            values = ",".join(f'"{name}"' for name in layout["columns"])
            # JSON objects add the quoted key and a colon for each value in the array.
            key_bytes = sum(len(json_text(name).encode("utf-8")) + 1 for name in layout["columns"])
            byte_size = f"length(CAST(json_array({values}) AS BLOB)) + {key_bytes}"
            while True:
                cursor = ""
                params = []
                if last is not None:
                    left = '"' + keys[0] + '"' if len(keys) == 1 else "(" + key_columns + ")"
                    right = "?" if len(keys) == 1 else "(" + ",".join("?" for _ in keys) + ")"
                    cursor = " AND " + left + ">" + right
                    params.extend(last)
                candidates = query(client, f'SELECT {key_columns},{byte_size} AS __size FROM "{table}" '
                                   f'WHERE ({condition}){cursor} ORDER BY {order} LIMIT 250', params)
                selected, size = 0, 0
                for row in candidates:
                    length = row["__size"] + 128
                    if length > 4000000:
                        raise D1Error("A canonical row exceeds the bounded verification response.")
                    if selected and size + length > 2000000:
                        break
                    size, selected = size + length, selected + 1
                if not selected:
                    counts[table] = count
                    break
                batch = query(client, f'SELECT * FROM "{table}" WHERE ({condition}){cursor} '
                              f'ORDER BY {order} LIMIT ?', (*params, selected))
                if len(batch) != selected:
                    raise D1Error("Canonical rows changed during bounded fingerprint verification.")
                yield from batch
                count += len(batch)
                last = [batch[-1][key] for key in keys]
                if len(candidates) < 250 and selected == len(candidates):
                    counts[table] = count
                    break

        hashes[table] = hash_rows(table, layout["columns"], rows())
    suffix = "After" if after else "Before"
    if counts != plan["tableCounts" + suffix] or hashes != plan["tableHashes" + suffix]:
        raise D1Error("Canonical SQL differs from the exact cutover " + suffix.lower() + " generation.")
    if query(client, "PRAGMA foreign_key_check"):
        raise D1Error("Canonical cutover data contains a foreign-key violation.")
    return {"counts": counts, "hashes": hashes}


def _initialize(client, plan: dict) -> dict | None:
    _, import_raw = _import_state(client, plan)
    if query(client, "SELECT 1 FROM wta_snapshots WHERE kind IN "
             "('wtarg:read_accepted','wtarg:read_current','wtarg:source_current') LIMIT 1"):
        raise D1Error("Initial catch-up requires an unaccepted historical baseline.")
    if query(client, "SELECT 1 FROM wtarg_jobs WHERE job_key='wtarg:collector:global' AND status='running'"):
        raise D1Error("Finish or repair the existing collector job before maintenance.")
    if raw_snapshot(client, LOCK) is not None:
        raise D1Error("Another administrative migration owns the maintenance lock.")
    validate_canonical_state(client, plan, after=False)
    day, _ = server_info(client, plan["undoBytes"] + 65536)
    pool = _pool(client, day)
    cost = MIN_RESERVATION
    if cost > plan["dailyWriteAllowance"] or pool + cost > SHARED_ALLOWANCE:
        return None
    state = {"schemaVersion": 1, "planId": plan["planId"],
             "phase": "applying" if plan["batches"] else "staged", "nextBatch": 0,
             "undoneBatches": 0, "attempts": 1, "writesByDay": {day: cost}, "pending": None,
             "basePointers": {kind: raw_snapshot(client, kind) for kind in POINTERS}, "publication": None,
             "journalBytes": 0}
    pool_condition, pool_values = _pool_guard(day, pool)
    condition = HIDDEN + " AND (SELECT payload_json FROM wta_snapshots WHERE kind=? AND scope='global') IS ? AND " \
                + pool_condition
    start, end, _ = _guard(plan, None, day, initial=True, condition=condition,
                            values=(IMPORT_CONTROL, import_raw, *pool_values))
    attempt = {"schemaVersion": 1, "attempt": 0, "action": "initialize", "index": None,
               "utcDay": day, "reservedWrites": cost, "token": uuid.uuid4().hex}
    actual = _checked(client, plan, [start, _put(LOCK, "global", lock_payload(plan)),
                                    _put(CONTROL, plan["planId"], json_text(state)),
                                    _put(ATTEMPTS, plan["planId"] + ":0", json_text(attempt)), end])
    if actual > cost:
        _block(client, plan, state, day, cost, actual)
    return state


def _validate_state(client, plan: dict, state: dict):
    if (not isinstance(state, dict) or state.get("schemaVersion") != 1 or state.get("planId") != plan["planId"]
            or state.get("phase") not in {"applying", "staged", "accepted", "rolling_back", "rolled_back"}
            or any(type(state.get(key)) is not int for key in ("nextBatch", "undoneBatches", "attempts"))
            or not 0 <= state["undoneBatches"] <= state["nextBatch"] <= len(plan["batches"])
            or not isinstance(state.get("writesByDay"), dict) or state.get("blocked")):
        raise D1Error("Cutover progress is invalid or blocked; preserve its recovery evidence.")
    if state["phase"] not in {"accepted", "rolled_back"} and raw_snapshot(client, LOCK) != lock_payload(plan):
        raise D1Error("The administrative maintenance lock changed.")
    pending = state.get("pending")
    if pending is not None and (not isinstance(pending, dict) or type(pending.get("attempt")) is not int
                                or raw_snapshot(client, ATTEMPTS, plan["planId"] + ":"
                                                + str(pending["attempt"])) != json_text(pending)):
        raise D1Error("The pending cutover reservation differs from its durable attempt.")
    rows = query(client, "SELECT json_extract(payload_json,'$.utcDay') AS day,"
                 "SUM(json_extract(payload_json,'$.reservedWrites')) AS writes,COUNT(*) AS n "
                 "FROM wta_snapshots WHERE kind=? AND scope>=? AND scope<? GROUP BY day",
                 (ATTEMPTS, plan["planId"] + ":", plan["planId"] + ";"))
    totals = {row["day"]: row["writes"] for row in rows}
    if (sum(row["n"] for row in rows) != state["attempts"] or totals != state["writesByDay"]
            or any(type(value) is not int or not 0 < value <= plan["dailyWriteAllowance"] for value in totals.values())
            or any(date.fromisoformat(day).isoformat() != day for day in totals)):
        raise D1Error("Cutover lost its durable attempt accounting.")
    for kind, expected in ((JOURNAL, state["nextBatch"]), (UNDO, state["undoneBatches"])):
        receipts = query(client, "SELECT j.scope,json_extract(j.payload_json,'$.index') AS idx,"
                         "json_extract(j.payload_json,'$.operationsHash') AS checksum,"
                         "json_type(j.payload_json,'$.index') AS indexType,"
                         "json_type(j.payload_json,'$.attempt') AS attemptType,"
                         "json_extract(a.payload_json,'$.action') AS action,"
                         "json_extract(a.payload_json,'$.index') AS attemptIndex,"
                         "length(CAST(j.payload_json AS BLOB)) AS bytes FROM wta_snapshots j "
                         "LEFT JOIN wta_snapshots a ON a.kind=? AND a.scope=?"
                         "||CAST(json_extract(j.payload_json,'$.attempt') AS TEXT) "
                         "WHERE j.kind=? AND j.scope>=? AND j.scope<? ORDER BY j.scope",
                         (ATTEMPTS, plan["planId"] + ":", kind,
                          plan["planId"] + ":", plan["planId"] + ";"))
        indices = list(range(expected)) if kind == JOURNAL else \
                  list(range(state["nextBatch"] - expected, state["nextBatch"]))
        if len(receipts) != expected or [row["idx"] for row in receipts] != indices or any(
            row["checksum"] != plan["batches"][row["idx"]]["sha256"]
            or row["scope"] != plan["planId"] + f':{row["idx"]:06d}' for row in receipts
        ):
            raise D1Error("Cutover progress differs from its immutable forward/undo receipts.")
        if any(row["indexType"] != "integer" or row["attemptType"] != "integer"
               or row["action"] != ("apply" if kind == JOURNAL else "undo")
               or row["attemptIndex"] != row["idx"] for row in receipts):
            raise D1Error("A canonical recovery receipt lost its exact reserved-attempt linkage.")
        if kind == JOURNAL and (sum(row["bytes"] for row in receipts) != state.get("journalBytes")
                                or not 0 <= state["journalBytes"] <= MAX_UNDO_BYTES):
            raise D1Error("Canonical undo storage differs from its durable recovery counters.")
        if kind == JOURNAL:
            for offset in range(0, len(receipts), 8):
                group = receipts[offset:offset + 8]
                payloads = query(client, "SELECT scope,payload_json FROM wta_snapshots "
                                 "WHERE kind=? AND scope>=? AND scope<=? ORDER BY scope",
                                 (JOURNAL, group[0]["scope"], group[-1]["scope"]))
                if [row["scope"] for row in group] != [row["scope"] for row in payloads]:
                    raise D1Error("Stored undo operations changed during verification.")
                for row, saved in zip(group, payloads, strict=True):
                    _undo_body(saved["payload_json"], plan["batches"][row["idx"]])


def reserve(client, plan: dict, state: dict, count: int, action: str, index: int | None = None):
    """Charge a durable attempt before work; a failed or lost result never renews this allowance."""
    if type(count) is not int or not MIN_RESERVATION <= count <= plan["dailyWriteAllowance"]:
        raise D1Error("Cutover transaction reservation exceeds its reviewed allowance.")
    if state.get("pending") is not None or state.get("blocked"):
        raise D1Error("Resolve the saved cutover attempt before reserving another.")
    day, _ = server_info(client)
    pool = _pool(client, day)
    spent = state["writesByDay"].get(day, 0)
    if spent + count > plan["dailyWriteAllowance"] or pool + count > SHARED_ALLOWANCE:
        return None, day
    attempt = {"schemaVersion": 1, "attempt": state["attempts"], "action": action, "index": index,
               "utcDay": day, "reservedWrites": count, "token": uuid.uuid4().hex}
    charged = {**state, "attempts": state["attempts"] + 1, "pending": attempt,
               "writesByDay": {**state["writesByDay"], day: spent + count}}
    condition, values = _pool_guard(day, pool)
    start, end, _ = _guard(plan, state, day, condition=condition, values=values)
    actual = _checked(client, plan, [start, _put(CONTROL, plan["planId"], json_text(charged), replace=True),
                                    _put(ATTEMPTS, plan["planId"] + ":" + str(attempt["attempt"]),
                                         json_text(attempt)), end])
    if actual > RESERVATION_BOUND:
        _block(client, plan, charged, day, count, actual)
    return charged, day


def commit(client, plan: dict, charged: dict, updated: dict, statements: list, day: str, *, release_lock=False):
    pending = charged.get("pending")
    if not isinstance(pending, dict) or pending.get("utcDay") != day:
        raise D1Error("Cutover transaction lacks its exact durable reservation.")
    updated = {**updated, "pending": None}
    start, end, _ = _guard(plan, charged, day)
    operations = [start, *statements, _put(CONTROL, plan["planId"], json_text(updated), replace=True)]
    if release_lock:
        operations.append(statement("DELETE FROM wta_snapshots WHERE kind=? AND scope='global'", (LOCK,)))
    operations.append(end)
    actual = _checked(client, plan, operations)
    total = actual + RESERVATION_BOUND
    if total > pending["reservedWrites"]:
        _block(client, plan, updated, day, pending["reservedWrites"], total)
    return updated, total


def recover_pending(client, plan: dict, state: dict) -> dict | None:
    if state.get("pending") is None:
        return state
    day, _ = server_info(client)
    cost, pool = MIN_RESERVATION, _pool(client, day)
    spent = state["writesByDay"].get(day, 0)
    if spent + cost > plan["dailyWriteAllowance"] or pool + cost > SHARED_ALLOWANCE:
        return None
    condition, values = _pool_guard(day, pool)
    start, end, _ = _guard(plan, state, day, condition=condition, values=values)
    updated = {**state, "pending": None, "attempts": state["attempts"] + 1,
               "writesByDay": {**state["writesByDay"], day: spent + cost}}
    attempt = {"schemaVersion": 1, "attempt": state["attempts"], "action": "abandon_pending",
               "index": state["pending"].get("index"), "utcDay": day,
               "reservedWrites": cost, "token": uuid.uuid4().hex}
    actual = _checked(client, plan, [start, _put(CONTROL, plan["planId"], json_text(updated), replace=True),
                                    _put(ATTEMPTS, plan["planId"] + ":" + str(attempt["attempt"]),
                                         json_text(attempt)), end])
    if actual > cost:
        _block(client, plan, updated, day, cost, actual)
    return updated


def _validate_operation(operation: dict, plan: dict, *, restoring: bool = False):
    if not isinstance(operation, dict) or set(operation) != {"table", "key", "before", "after"}:
        raise D1Error("Invalid canonical operation.")
    table, key = operation["table"], operation["key"]
    if table not in TABLES or not isinstance(key, dict):
        raise D1Error("Unknown canonical table or key.")
    layout = plan["layouts"][table]
    if set(key) != set(layout["keys"]) or operation["before"] is operation["after"] is None:
        raise D1Error("Invalid canonical primary key.")
    for row in (operation["before"], operation["after"]):
        if row is None:
            continue
        if (not isinstance(row, dict) or set(row) != set(layout["columns"])
                or any(type(value) not in (str, int, float, type(None))
                       or type(value) is float and not math.isfinite(value) for value in row.values())
                or any(row[name] != key[name] for name in layout["keys"])):
            raise D1Error("Invalid canonical row layout or scalar.")
        if table == "wtarg_jobs" and (not str(row["job_key"]).startswith("wtarg:wtn_gm:")
                                     or row["kind"] != "wtn_gm" or row["discipline"] != "S"
                                     or row["draw_code"] not in {"MDS", "QS"} or row["lease_token"] is not None
                                     or row["lease_until"] != 0 or row["job_expires_at"] != 0):
            raise D1Error("Canonical catch-up cannot replace collector coordination or doubles WTN work.")
        if table == "wtarg_source_state" and (not SOURCE_STATE.fullmatch(row["source"])
                                              or row["lease_token"] is not None or row["lease_until"] != 0):
            raise D1Error("Canonical catch-up cannot replace provider coordination.")
        if table in {"wtarg_draw_wtn", "wtarg_tournament_metrics"} and row.get("metric", "wtn_gm") == "wtn_gm" \
                and row.get("draw_code") not in {"MDS", "QS"}:
            raise D1Error("WTN catch-up must concern singles draws only.")
    before, after = operation["before"], operation["after"]
    if not restoring and (after is None and table not in DELETABLE
                          or table == "wtarg_rankings" and (after or before)["series"] == "wta_singles"
                          or table == "wtarg_tournament_metrics" and before and before["frozen"] and before != after):
        raise D1Error("Permanent history, frozen metrics and file-backed WTA rankings are protected.")


def _before_image_guard(operations: list, plan: dict, *, restoring: bool) -> tuple[str, list[str]]:
    table = operations[0]["table"]
    layout = plan["layouts"][table]
    images = []
    for operation in operations:
        _validate_operation(operation, plan, restoring=restoring)
        if operation["table"] != table:
            raise D1Error("A cutover transaction must contain operations for one table.")
        old = operation["after" if restoring else "before"]
        images.append({"key": operation["key"], "row": old})
    match = " AND ".join(f"""t."{name}" IS json_extract(e.value,'$.key.{name}')""" for name in layout["keys"])
    values = " AND ".join(f"""t."{name}" IS json_extract(e.value,'$.row.{name}')""" for name in layout["columns"])
    absent = "json_type(e.value,'$.row')='null'"
    present = f'EXISTS(SELECT 1 FROM "{table}" AS t WHERE {match} AND ({absent} OR ({values})))'
    return f"NOT EXISTS(SELECT 1 FROM json_each(?) AS e WHERE ({absent}) = {present})", [json_text(images)]


def _row_mutation(operation: dict, plan: dict, *, restoring: bool):
    table = operation["table"]
    layout = plan["layouts"][table]
    new = operation["before" if restoring else "after"]
    columns, keys = layout["columns"], layout["keys"]
    if new is None:
        return statement(f'DELETE FROM "{table}" WHERE ' + " AND ".join('"' + name + '" IS ?' for name in keys),
                         [operation["key"][name] for name in keys])
    updates = [name for name in columns if name not in keys]
    return statement(f'INSERT INTO "{table}" (' + ",".join('"' + name + '"' for name in columns)
                     + ") VALUES(" + ",".join("?" for _ in columns) + ") ON CONFLICT("
                     + ",".join('"' + name + '"' for name in keys) + ") "
                     + ("DO UPDATE SET " + ",".join('"' + name + '"=excluded."' + name + '"'
                                                    for name in updates) if updates else "DO NOTHING"),
                     [new[name] for name in columns])


def _data_commit(client, plan: dict, state: dict, descriptor: dict, operations: list, *, restoring=False):
    condition, values = _before_image_guard(operations, plan, restoring=restoring)
    journal = {"schemaVersion": 2, "index": descriptor["index"], "operationsHash": descriptor["sha256"],
               "attempt": state["attempts"]}
    if not restoring:
        journal["packedOperations"] = pack_undo(encoded(operations))
    journal_payload = json_text(journal)
    journal_bytes = len(journal_payload.encode("utf-8"))
    if not restoring and state["journalBytes"] + journal_bytes > MAX_UNDO_BYTES:
        raise D1Error("The canonical undo journal exceeds its recovery storage reserve.")
    server_info(client, len(encoded(operations)) * 2 + len(operations) * 8192 + journal_bytes + 32768)
    charged, day = reserve(client, plan, state, max(MIN_RESERVATION, descriptor["estimatedWrites"] + BATCH_RESERVE),
                            "undo" if restoring else "apply", descriptor["index"])
    if charged is None:
        return None
    start, end, _ = _guard(plan, charged, day, condition=condition, values=values)
    ordered = reversed(operations) if restoring else operations
    statements = [start, *(_row_mutation(op, plan, restoring=restoring) for op in ordered)]
    updated = {**charged, "pending": None}
    if restoring:
        updated["undoneBatches"] += 1
    else:
        updated["nextBatch"] += 1
        updated["journalBytes"] += journal_bytes
        if updated["nextBatch"] == len(plan["batches"]):
            updated["phase"] = "staged"
    statements.extend([_put(UNDO if restoring else JOURNAL,
                            plan["planId"] + f':{descriptor["index"]:06d}', journal_payload),
                       _put(CONTROL, plan["planId"], json_text(updated), replace=True), end])
    actual = _checked(client, plan, statements) + RESERVATION_BOUND
    if actual > charged["pending"]["reservedWrites"]:
        _block(client, plan, updated, day, charged["pending"]["reservedWrites"], actual)
    return updated


def _begin_rollback(client, plan: dict, state: dict):
    if state["phase"] == "accepted":
        publication = state.get("publication") or {}
        if (raw_snapshot(client, "wtarg:read_current") != publication.get("readPointer")
                or raw_snapshot(client, "wtarg:source_current") != publication.get("sourcePointer")):
            raise D1Error("A newer accepted generation prevents this cutover rollback.")
        validate_canonical_state(client, plan, after=True)
        day, _ = server_info(client)
        pool = _pool(client, day)
        spent, cost = state["writesByDay"].get(day, 0), MIN_RESERVATION
        if spent + cost > plan["dailyWriteAllowance"] or pool + cost > SHARED_ALLOWANCE:
            return None
        pool_condition, pool_values = _pool_guard(day, pool)
        condition = ("(SELECT payload_json FROM wta_snapshots WHERE kind='wtarg:read_current' "
                     "AND scope='global') IS ? "
                     "AND (SELECT payload_json FROM wta_snapshots WHERE kind='wtarg:source_current' "
                     "AND scope='global') IS ? "
                     "AND " + pool_condition)
        start, end, _ = _guard(plan, state, day, initial=True, condition=condition,
                                values=(publication["readPointer"], publication["sourcePointer"], *pool_values))
        attempt = {"schemaVersion": 1, "attempt": state["attempts"], "action": "begin_rollback",
                   "index": None, "utcDay": day, "reservedWrites": cost, "token": uuid.uuid4().hex}
        updated = {**state, "phase": "rolling_back", "attempts": state["attempts"] + 1,
                   "writesByDay": {**state["writesByDay"], day: spent + cost}}
        actual = _checked(client, plan, [start, _put(LOCK, "global", lock_payload(plan)),
                                        _put(CONTROL, plan["planId"], json_text(updated), replace=True),
                                        _put(ATTEMPTS, plan["planId"] + ":" + str(attempt["attempt"]),
                                             json_text(attempt)), end])
        if actual > cost:
            _block(client, plan, updated, day, cost, actual)
        return updated
    charged, day = reserve(client, plan, state, MIN_RESERVATION, "begin_rollback")
    if charged is None:
        return None
    updated, _ = commit(client, plan, charged, {**charged, "phase": "rolling_back"}, [], day)
    return updated


def _finish_rollback(client, plan: dict, state: dict):
    from cloudflare.cutover_release import rollback_statements

    validate_canonical_state(client, plan, after=False)
    charged, day = reserve(client, plan, state, 64, "finish_rollback")
    if charged is None:
        return None
    return commit(client, plan, charged, {**charged, "phase": "rolled_back"},
                  rollback_statements(plan, state), day, release_lock=True)[0]


def run(package: Path, client=None, *, apply=False, rollback=False, max_batches=None):
    directory, plan = load_package(package, recovery=rollback)
    if apply and rollback or max_batches is not None and (type(max_batches) is not int or max_batches < 1):
        raise ValueError("Choose one cutover operation and a positive batch limit.")
    if (apply or rollback) and (client is None or getattr(client, "is_remote", True)):
        _production(directory, plan, recovery=rollback)
    context = nullcontext(client) if client is not None else D1Client()
    with context as connection:
        _import_state(connection, plan)
        state = read_state(connection, plan["planId"])
        if state is not None:
            _validate_state(connection, plan, state)
        status, changed = "ready", 0
        if state is None and (apply or rollback):
            if rollback:
                raise D1Error("No owned cutover exists to roll back.")
            state = _initialize(connection, plan)
            if state is None:
                status = "daily_budget"
        if state is not None and (apply or rollback):
            state = recover_pending(connection, plan, state)
            if state is None:
                status = "daily_budget"
            if state is not None and rollback and state["phase"] not in {"rolling_back", "rolled_back"}:
                state = _begin_rollback(connection, plan, state)
                if state is None:
                    status = "daily_budget"
            if state is not None and apply and state["phase"] not in {"applying", "staged"}:
                raise D1Error("A cutover in recovery or already accepted cannot resume forward writes.")
            while state is not None:
                if rollback:
                    if state["phase"] == "rolled_back":
                        status = "rolled_back"
                        break
                    index = state["nextBatch"] - state["undoneBatches"] - 1
                    if index < 0:
                        following = _finish_rollback(connection, plan, state)
                        if following is None:
                            status = "daily_budget"
                        else:
                            state, status = following, "rolled_back"
                        break
                else:
                    index = state["nextBatch"]
                    if index == len(plan["batches"]):
                        validate_canonical_state(connection, plan, after=True)
                        status = "staged"
                        break
                descriptor = plan["batches"][index]
                operations = read_batch(directory, descriptor)
                if rollback:
                    saved = raw_snapshot(connection, JOURNAL, plan["planId"] + f':{index:06d}')
                    if _undo_body(saved, descriptor) != encoded(operations):
                        raise D1Error("The immutable undo journal differs from its owned canonical batch.")
                following = _data_commit(connection, plan, state, descriptor, operations, restoring=rollback)
                if following is None:
                    status = "daily_budget"
                    break
                state, changed = following, changed + 1
                if max_batches and changed >= max_batches:
                    status = "paused"
                    break
        final = read_state(connection, plan["planId"])
        if final is not None:
            _validate_state(connection, plan, final)
        day, size = server_info(connection)
        return {"schemaVersion": 1, "planId": plan["planId"], "status": status,
                "phase": final.get("phase") if final else None, "nextBatch": final["nextBatch"] if final else 0,
                "undoneBatches": final["undoneBatches"] if final else 0, "totalBatches": len(plan["batches"]),
                "changedBatches": changed, "writesByDay": final["writesByDay"] if final else {},
                "serverUtcDay": day, "databaseBytes": size, "publicationAllowed": False,
                "maintenanceLocked": raw_snapshot(connection, LOCK) is not None,
                "localSimulation": getattr(connection, "is_remote", True) is False}
