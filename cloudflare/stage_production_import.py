"""Stage the reviewed WTARG baseline in D1 without activating the website or collector."""

from __future__ import annotations

import argparse
import json
import re
import sqlite3
import uuid
from contextlib import closing, nullcontext
from datetime import date
from pathlib import Path

from cloudflare.assess_import import ROOT, json_text
from cloudflare.d1_client import D1Client, D1Error
from cloudflare.prepare_production_import import _layouts, _row
from cloudflare.prepare_read_release import encoded
from cloudflare.rehearse_import import BACKEND, local_path
from cloudflare.rehearse_production_import import PUBLISHED, STAGED, _read_batch, load_plan
from time_utils import utc_now

CONTROL = "wtarg:production_import_remote"
JOURNAL = "wtarg:production_import_remote_batch"
ATTEMPTS = "wtarg:production_import_remote_attempt"
LIMIT = 400_000_000
RECOVERY = 32 * 1024 * 1024
BOOTSTRAP = 512
EXTRA_RESERVE = 14
BUDGET_AMENDMENT_RESERVE = 16
ONE_DAY_BUDGET = 90000
BUDGET_AMENDMENTS = (
    ("budgetAmendment", 60000, 70000, None),
    ("secondBudgetAmendment", 70000, 80000, None),
    ("oneDayBudgetAmendment", 80000, ONE_DAY_BUDGET, "2026-11-28"),
    ("secondOneDayBudgetAmendment", 80000, ONE_DAY_BUDGET, "2026-11-29"),
)
HIDDEN = "NOT EXISTS (SELECT 1 FROM wta_snapshots WHERE kind IN " + \
         "('wtarg:read_current','wtarg:read_accepted','wtarg:source_current'))"


def statement(sql, params=()):
    return {"sql": sql, "params": list(params)}


def stamp():
    return utc_now().isoformat()


def metadata(response):
    if not isinstance(response, dict) or response.get("success") is not True:
        raise D1Error("D1 did not confirm the request; check durable progress before continuing.")
    meta = response.get("meta", {})
    if any(type(meta.get(name)) is not int or meta[name] < 0 for name in ("rows_written", "rows_read", "size_after")):
        raise D1Error("D1 usage or storage metadata is unavailable; staging stopped.")
    if meta["size_after"] <= 0:
        raise D1Error("D1 storage metadata is unavailable; staging stopped.")
    return meta


def query(client, sql, params=()):
    response = client.query(sql, list(params))
    metadata(response)
    return response.get("results", [])


def snapshot(client, kind, scope):
    rows = query(client, "SELECT payload_json FROM wta_snapshots WHERE kind=? AND scope=?", (kind, scope))
    return json.loads(rows[0]["payload_json"]) if rows else None


def server_info(client, growth=0):
    response = client.query("SELECT date('now') AS utcDay", [])
    meta = metadata(response)
    day = response["results"][0]["utcDay"]
    if not isinstance(day, str) or date.fromisoformat(day).isoformat() != day:
        raise D1Error("D1 server UTC date is invalid.")
    if meta["size_after"] + growth + RECOVERY > LIMIT:
        raise D1Error("D1 has insufficient staging capacity with its recovery reserve.")
    return day, meta["size_after"]


def cas(previous, updated, day):
    sql = ("INSERT INTO wta_snapshots(kind,scope,payload_json,fetched_at,expires_at) VALUES(?, 'global', "
           "CASE WHEN (SELECT payload_json FROM wta_snapshots WHERE kind=? AND scope='global') IS ? "
           "AND date('now')=? AND " + HIDDEN + " THEN ? ELSE '[' END,?,NULL) "
           "ON CONFLICT(kind,scope) DO UPDATE SET payload_json=excluded.payload_json,fetched_at=excluded.fetched_at")
    return statement(sql, (CONTROL, CONTROL, json_text(previous), day, json_text(updated), stamp()))


def save_snapshot(kind, scope, payload):
    return statement("INSERT INTO wta_snapshots(kind,scope,payload_json,fetched_at,expires_at) VALUES(?,?,?,?,NULL)",
                     (kind, scope, json_text(payload), stamp()))


def block(client, state, day, reserved, actual):
    updated = {**state, "blocked": {"reason": "actual_write_cost", "reserved": reserved, "actual": actual}}
    metadata(client.query(**cas(state, updated, day)))
    raise D1Error("Actual writes exceeded the reservation; staging is blocked pending review.")


def _catalog(client):
    return query(client, "SELECT name,tbl_name,sql,type FROM sqlite_schema WHERE sql IS NOT NULL "
                 "AND (substr(tbl_name,1,6)='wtarg_' OR name='wta_snapshots') ORDER BY name")


def _schema(package, client):
    with closing(sqlite3.connect(":memory:")) as db:
        db.executescript((BACKEND / "shared-schema.sql").read_text(encoding="utf-8"))
        db.executescript((package / "schema.sql").read_text(encoding="utf-8"))
        expected = {name: " ".join(sql.split()) for name, sql in db.execute(
            "SELECT name,sql FROM sqlite_schema WHERE sql IS NOT NULL AND substr(tbl_name,1,6)='wtarg_'")}
    remote = _catalog(client)
    shared = next((row for row in remote if row["name"] == "wta_snapshots"), None)
    if shared is None or not re.search(r"json_valid\s*\(\s*payload_json\s*\)", shared["sql"], re.I):
        raise D1Error("The shared snapshot table lacks the JSON constraint required by staging guards.")
    present = {}
    for row in remote:
        if row["name"] == "wta_snapshots":
            continue
        if row["name"] not in expected or " ".join(row["sql"].split()) != expected[row["name"]]:
            raise D1Error("Existing WTARG schema differs from the reviewed additive schema.")
        present[row["name"]] = row
    return expected, present


def _empty(client, present):
    tables = [name for name, row in present.items() if row["type"] == "table"]
    for name in tables:
        if query(client, f'SELECT 1 FROM "{name}" LIMIT 1'):
            raise D1Error("Initial staging requires empty WTARG tables.")


def _budget_amendments(state, plan):
    amendments = []
    previous_allowance, previous_day = plan["dailyWriteAllowance"], ""
    for field, previous, target, approved_day in BUDGET_AMENDMENTS:
        if field not in state:
            continue
        amendment = state[field]
        if (not isinstance(amendment, dict)
                or set(amendment) != {"schemaVersion", "utcDay", "previousAllowance",
                                      "dailyWriteAllowance", "reservedWrites"}
                or type(amendment.get("schemaVersion")) is not int or amendment["schemaVersion"] != 1
                or previous_allowance != previous
                or type(amendment.get("previousAllowance")) is not int or amendment["previousAllowance"] != previous
                or type(amendment.get("dailyWriteAllowance")) is not int or amendment["dailyWriteAllowance"] != target
                or type(amendment.get("reservedWrites")) is not int
                or amendment["reservedWrites"] != BUDGET_AMENDMENT_RESERVE
                or not isinstance(amendment.get("utcDay"), str)):
            raise D1Error("Invalid historical-import budget amendment.")
        day = amendment["utcDay"]
        try:
            valid_day = date.fromisoformat(day).isoformat() == day and day >= previous_day
        except ValueError:
            valid_day = False
        if not valid_day or (approved_day is not None and day != approved_day):
            raise D1Error("Invalid historical-import budget amendment date.")
        amendments.append(amendment)
        previous_day = day
        if approved_day is None:
            previous_allowance = target
    return amendments


def daily_allowance(state, plan, day):
    """Use the approved allowance effective on the specified server UTC day."""
    allowance = plan["dailyWriteAllowance"]
    for amendment in _budget_amendments(state, plan):
        effective_day = amendment["utcDay"]
        target = amendment["dailyWriteAllowance"]
        if day == effective_day or (day > effective_day and target != ONE_DAY_BUDGET):
            allowance = target
    return allowance


def _validate_state(client, state, plan):
    if (not isinstance(state, dict) or state.get("schemaVersion") != 2 or state.get("importId") != plan["importId"]
            or type(state.get("nextBatch")) is not int or not 0 <= state["nextBatch"] <= len(plan["batches"])
            or type(state.get("attempts")) is not int or state["attempts"] < state["nextBatch"]
            or not isinstance(state.get("writesByDay"), dict) or not isinstance(state.get("bootstrapCharges"), list)
            or type(state.get("schemaReady")) is not bool):
        raise D1Error("Remote staging belongs to another import or has invalid progress.")
    if state.get("blocked"):
        raise D1Error("Remote staging is blocked pending a review of its observed write cost.")
    totals = {}
    for entry in state["bootstrapCharges"]:
        if entry.get("writes") != BOOTSTRAP or date.fromisoformat(entry["utcDay"]).isoformat() != entry["utcDay"]:
            raise D1Error("Invalid schema write reservation.")
        totals[entry["utcDay"]] = totals.get(entry["utcDay"], 0) + BOOTSTRAP
    for amendment in _budget_amendments(state, plan):
        totals[amendment["utcDay"]] = totals.get(amendment["utcDay"], 0) + amendment["reservedWrites"]
    rows = query(client, "SELECT json_extract(payload_json,'$.utcDay') AS utcDay,"
                 "SUM(json_extract(payload_json,'$.reservedWrites')) AS reservedWrites,COUNT(*) AS attempts "
                 "FROM wta_snapshots WHERE kind=? AND scope>=? AND scope<? "
                 "GROUP BY json_extract(payload_json,'$.utcDay')",
                 (ATTEMPTS, plan["importId"] + ":", plan["importId"] + ";"))
    attempts = 0
    for row in rows:
        if (type(row["reservedWrites"]) is not int or row["reservedWrites"] <= 0
                or date.fromisoformat(row["utcDay"]).isoformat() != row["utcDay"]):
            raise D1Error("Invalid durable attempt reservation.")
        totals[row["utcDay"]] = totals.get(row["utcDay"], 0) + row["reservedWrites"]
        attempts += row["attempts"]
    receipts = query(client, "SELECT COUNT(*) AS n FROM wta_snapshots WHERE kind=? AND scope>=? AND scope<?",
                     (JOURNAL, plan["importId"] + ":", plan["importId"] + ";"))[0]["n"]
    if (attempts != state["attempts"] or receipts != state["nextBatch"] or totals != state["writesByDay"]
            or any(type(value) is not int or not 0 <= value <= daily_allowance(state, plan, day)
                   for day, value in totals.items())):
        raise D1Error("Remote staging lost its durable write accounting or receipts.")


def _amend_budget(client, state, plan, daily_writes):
    amendments = _budget_amendments(state, plan)
    day, _ = server_info(client)
    if daily_writes == ONE_DAY_BUDGET and not any(
        day == approved_day for _, _, _, approved_day in BUDGET_AMENDMENTS
    ):
        raise D1Error(f"No 90,000-write allowance is approved for {day} UTC.")
    if amendments and day < amendments[-1]["utcDay"]:
        raise D1Error("D1's current date precedes the latest budget amendment.")
    previous = daily_allowance(state, plan, day)
    if daily_writes == previous:
        return state, 0
    field = next(
        (key for key, start, end, approved_day in BUDGET_AMENDMENTS
         if (start, end) == (previous, daily_writes) and approved_day in (None, day)),
        None,
    )
    if field is None or state["pending"] is not None:
        raise D1Error("The budget increase requires the preceding approved allowance and no pending reservation.")
    amendment = {"schemaVersion": 1, "utcDay": day, "previousAllowance": previous,
                 "dailyWriteAllowance": daily_writes, "reservedWrites": BUDGET_AMENDMENT_RESERVE}
    updated = {**state, field: amendment,
               "writesByDay": {**state["writesByDay"],
                               day: state["writesByDay"].get(day, 0) + BUDGET_AMENDMENT_RESERVE}}
    response = client.query(**cas(state, updated, day))
    try:
        actual = metadata(response)["rows_written"]
    except D1Error:
        block(client, updated, day, BUDGET_AMENDMENT_RESERVE, None)
    if actual > BUDGET_AMENDMENT_RESERVE:
        block(client, updated, day, BUDGET_AMENDMENT_RESERVE, actual)
    _validate_state(client, updated, plan)
    return updated, actual


def _initialize(package, plan, client, state, present):
    day, _ = server_info(client, 10 * 1024 * 1024)
    _empty(client, present)
    if state is None:
        if query(client, "SELECT 1 FROM wta_snapshots WHERE kind LIKE 'wtarg:%' LIMIT 1"):
            raise D1Error("WTARG staging already contains records without import ownership.")
        state = {"schemaVersion": 2, "importId": plan["importId"], "nextBatch": 0, "attempts": 0,
                 "writesByDay": {}, "bootstrapCharges": [], "schemaReady": False, "pending": None}
        predicates = " AND ".join(f'NOT EXISTS(SELECT 1 FROM "{name}")' for name, row in present.items()
                                  if row["type"] == "table") or "1"
        sql = ("INSERT INTO wta_snapshots(kind,scope,payload_json,fetched_at,expires_at) VALUES(?,'global',"
               "CASE WHEN NOT EXISTS(SELECT 1 FROM wta_snapshots WHERE kind LIKE 'wtarg:%') AND "
               + predicates + " THEN ? ELSE '[' END,?,NULL)")
        metadata(client.query(sql, [CONTROL, json_text(state), stamp()]))
    _validate_state(client, state, plan)
    spent = state["writesByDay"].get(day, 0)
    if spent + BOOTSTRAP > daily_allowance(state, plan, day):
        raise D1Error("The schema reservation exceeds today's import allowance.")
    charged = {**state, "writesByDay": {**state["writesByDay"], day: spent + BOOTSTRAP},
               "bootstrapCharges": [*state["bootstrapCharges"], {"utcDay": day, "writes": BOOTSTRAP}]}
    metadata(client.query(**cas(state, charged, day)))
    statements, pending = [], ""
    for character in (package / "schema.sql").read_text(encoding="utf-8"):
        pending += character
        if character == ";" and sqlite3.complete_statement(pending):
            statements.append(statement(pending))
            pending = ""
    if pending.strip():
        raise D1Error("The reviewed additive schema has an incomplete statement.")
    actual = 0
    for offset in range(0, len(statements), 20):
        actual += sum(metadata(item)["rows_written"] for item in client.batch(statements[offset:offset + 20]))
    if actual > BOOTSTRAP:
        block(client, charged, day, BOOTSTRAP, actual)
    expected, installed = _schema(package, client)
    if set(expected) != set(installed):
        raise D1Error("The additive schema is incomplete; resume initialization before loading data.")
    ready = {**charged, "schemaReady": True}
    metadata(client.query(**cas(charged, ready, day)))
    return ready


def _validate_records(descriptor, records, layouts, costs):
    table = descriptor["table"]
    if descriptor["estimatedWrites"] != len(records) * costs[table] + 6:
        raise D1Error("Prepared write estimates differ from the reviewed schema.")
    seen = set()
    for record in records:
        key = _row(table, record["row"], layouts[table])
        if key in seen:
            raise D1Error("Duplicate import batch key.")
        seen.add(key)
        if table == "wta_snapshots" and (record["row"]["kind"] not in STAGED
                                         or record["row"]["expires_at"] is not None):
            raise D1Error("Staging cannot activate a release or modify another site's snapshots.")


def _verify_rows(client, table, records, layout):
    keys = [name for name in sorted(layout, key=lambda name: layout[name][2]) if layout[name][2]]
    join = " AND ".join(f't."{key}" IS json_extract(j.value,\'$.row.{key}\')' for key in keys)
    rows = query(client, f'SELECT t.* FROM "{table}" t JOIN json_each(?) j ON {join}', (json_text(records),))
    expected = {tuple(row["row"][key] for key in keys): row["row"] for row in records}
    if len(rows) != len(records) or any(row != expected.get(tuple(row[key] for key in keys)) for row in rows):
        raise D1Error("Previously staged rows changed; import cannot resume.")


def _run(package, plan, client, initialize, apply, max_batches, daily_writes=None):
    _validate_budget_request(daily_writes, apply)
    day, size = server_info(client)
    if query(client, "SELECT 1 FROM wta_snapshots WHERE kind IN (?,?,?) LIMIT 1", tuple(PUBLISHED)):
        raise D1Error("Staging is disabled once a WTARG release has been accepted.")
    expected, present = _schema(package, client)
    state = snapshot(client, CONTROL, "global")
    if state is not None:
        _validate_state(client, state, plan)
    if initialize and (state is None or not state["schemaReady"]):
        state = _initialize(package, plan, client, state, present)
        expected, present = _schema(package, client)
    if set(expected) != set(present) or state is None or not state["schemaReady"]:
        if apply:
            raise D1Error("Initialize the reviewed additive staging schema before loading records.")
        return {"status": "needs_schema", "databaseBytes": size, "importId": plan["importId"], "appliedBatches": 0}
    layouts, costs = _layouts()
    for descriptor in plan["batches"][:state["nextBatch"]]:
        records = _read_batch(package, descriptor, plan)
        saved = snapshot(client, JOURNAL, f"{plan['importId']}:{descriptor['index']}")
        if not saved or saved.get("descriptor") != descriptor:
            raise D1Error("A completed batch receipt differs from its immutable package.")
        _verify_rows(client, descriptor["table"], records, layouts[descriptor["table"]])
    applied, measured = 0, 0
    status = "ready"
    if apply:
        if daily_writes is not None:
            state, amended_writes = _amend_budget(client, state, plan, daily_writes)
            measured += amended_writes
            day, size = server_info(client)
        if state["pending"] is not None:
            updated = {**state, "pending": None}
            metadata(client.query(**cas(state, updated, day)))
            state = updated
        while state["nextBatch"] < len(plan["batches"]):
            descriptor = plan["batches"][state["nextBatch"]]
            records = _read_batch(package, descriptor, plan)
            _validate_records(descriptor, records, layouts, costs)
            growth = len(encoded(records)) * 2 + len(records) * 8192 + 32768
            day, size = server_info(client, growth)
            reserved = descriptor["estimatedWrites"] + EXTRA_RESERVE
            spent = state["writesByDay"].get(day, 0)
            if spent + reserved > daily_allowance(state, plan, day):
                status = "daily_budget"
                break
            attempt = {"index": descriptor["index"], "sha256": descriptor["sha256"], "attempt": state["attempts"],
                       "token": uuid.uuid4().hex, "utcDay": day, "reservedWrites": reserved}
            charged = {**state, "pending": attempt, "attempts": state["attempts"] + 1,
                       "writesByDay": {**state["writesByDay"], day: spent + reserved}}
            reserve_results = client.batch([cas(state, charged, day), save_snapshot(
                ATTEMPTS, f"{plan['importId']}:{attempt['attempt']}", attempt)])
            reserve_actual = sum(metadata(item)["rows_written"] for item in reserve_results)
            if reserve_actual > reserved:
                block(client, charged, day, reserved, reserve_actual)
            updated = {**charged, "nextBatch": state["nextBatch"] + 1, "pending": None}
            columns = list(layouts[descriptor["table"]])
            names = ",".join(f'"{name}"' for name in columns)
            values = ",".join(f"json_extract(value,'$.row.{name}')" for name in columns)
            insert_sql = f'INSERT INTO "{descriptor["table"]}"({names}) SELECT {values} FROM json_each(?)'
            receipt = {"descriptor": descriptor, "attempt": attempt["attempt"], "utcDay": day,
                       "reservedWrites": reserved}
            committed = client.batch([cas(charged, updated, day), statement(insert_sql, (json_text(records),)),
                                      save_snapshot(JOURNAL, f"{plan['importId']}:{descriptor['index']}", receipt)])
            actual = reserve_actual + sum(metadata(item)["rows_written"] for item in committed)
            if actual > reserved:
                block(client, updated, day, reserved, actual)
            state, applied, measured = updated, applied + 1, measured + actual
            if max_batches and applied >= max_batches:
                status = "paused"
                break
        else:
            status = "staged"
    _validate_state(client, state, plan)
    return {"schemaVersion": 1, "status": status, "importId": plan["importId"], "nextBatch": state["nextBatch"],
            "totalBatches": len(plan["batches"]), "appliedBatches": applied, "attempts": state["attempts"],
            "writesByDay": state["writesByDay"], "measuredWritesThisRun": measured, "databaseBytes": size,
            "dailyWriteAllowance": daily_allowance(state, plan, day),
            "planDailyWriteAllowance": plan["dailyWriteAllowance"],
            "budgetAmendment": state.get("budgetAmendment"),
            "secondBudgetAmendment": state.get("secondBudgetAmendment"),
            "oneDayBudgetAmendment": state.get("oneDayBudgetAmendment"),
            "secondOneDayBudgetAmendment": state.get("secondOneDayBudgetAmendment"),
            "publicationAllowed": False, "requiresFreshCatchUp": True, "collectorEnabled": False}


def _validate_budget_request(daily_writes, apply):
    if daily_writes is not None and (
        not apply or type(daily_writes) is not int or daily_writes not in (70000, 80000, ONE_DAY_BUDGET)
    ):
        raise ValueError("Use --apply --daily-writes 70000, 80000, or 90000 for an approved increase.")


def run(package: Path, client=None, *, initialize=False, apply=False, max_batches=None, daily_writes=None):
    _validate_budget_request(daily_writes, apply)
    package, plan = load_plan(package)
    if max_batches is not None and (type(max_batches) is not int or max_batches < 1):
        raise ValueError("max-batches must be positive.")
    context = nullcontext(client) if client is not None else D1Client()
    with context as connection:
        return _run(package, plan, connection, initialize, apply, max_batches, daily_writes)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--package", type=Path, required=True)
    parser.add_argument("--initialize", action="store_true", help="Create only additive WTARG schema and ownership.")
    parser.add_argument("--apply", action="store_true", help="Load hidden batches within the current UTC-day budget.")
    parser.add_argument("--max-batches", type=int)
    parser.add_argument("--daily-writes", type=int, help="With --apply, record an approved budget increase.")
    args = parser.parse_args()
    result = run(args.package, initialize=args.initialize, apply=args.apply, max_batches=args.max_batches,
                 daily_writes=args.daily_writes)
    output = local_path(ROOT / "cloudflare/.local/production-import-remote-latest.json")
    output.write_bytes(encoded({"checkedAt": stamp(), **result}))
    print(json.dumps(result, indent=2))


if __name__ == "__main__":
    main()
