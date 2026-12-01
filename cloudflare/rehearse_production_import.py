"""Rehearse bounded production-import batches locally; never contacts or publishes to Cloudflare."""

from __future__ import annotations

import argparse
import json
import re
import sqlite3
from contextlib import closing
from datetime import date, timedelta
from pathlib import Path

from cloudflare.assess_import import ROOT, insert, json_text, read_json
from cloudflare.prepare_read_release import digest, encoded
from cloudflare.rehearse_import import BACKEND, TABLE_ORDER, existing_data, initialize, local_path, snapshot_row
from time_utils import utc_now

CONTROL = "wtarg:production_import"
JOURNAL = "wtarg:production_import_batch"
STAGED = {"wtarg:source_blob", "wtarg:read_part", "wtarg:read_part_meta",
          "wtarg:read_manifest", "wtarg:source_manifest"}
PUBLISHED = {"wtarg:read_accepted", "wtarg:read_current", "wtarg:source_current"}
ARTIFACTS = {"schema.sql", "manifest.json", "source-manifest.json", "acceptance-plan.json"}
HASH = re.compile(r"[a-f0-9]{64}")


def load_plan(package: Path) -> tuple[Path, dict]:
    package = local_path(package)
    plan = read_json(package / "import-plan.json")
    core = {key: value for key, value in plan.items() if key != "importId"}
    if (plan.get("schemaVersion") != 1 or not HASH.fullmatch(str(plan.get("importId", "")))
            or digest(encoded(core)) != plan["importId"] or plan.get("activationBlocked") is not True
            or plan.get("requiresFreshCatchUp") is not True
            or type(plan.get("dailyWriteAllowance")) is not int or not 1 <= plan["dailyWriteAllowance"] <= 60000
            or set(plan.get("tableCounts", {})) != set(TABLE_ORDER)
            or any(type(value) is not int or value < 0 for value in plan["tableCounts"].values())
            or set(plan.get("artifactHashes", {})) != ARTIFACTS):
        raise ValueError("Invalid or changed production import plan.")
    for field, maximum in (("batchRows", 250), ("batchBytes", 500000)):
        value = plan.get(field, maximum)
        if type(value) is not int or not 1 <= value <= maximum:
            raise ValueError("Production import batch limits exceed their reviewed bounds.")
    for name, checksum in plan["artifactHashes"].items():
        path = _file(package, name)
        if not HASH.fullmatch(str(checksum)) or digest(path.read_bytes()) != checksum:
            raise ValueError("Production import artifact checksum failed.")
    if (package / "schema.sql").read_bytes() != (ROOT / "cloudflare/schema.sql").read_bytes():
        raise ValueError("Production import schema differs from the reviewed schema.")
    if not isinstance(plan.get("batches"), list) or not plan["batches"]:
        raise ValueError("Production import has no batches.")
    paths = set()
    for index, descriptor in enumerate(plan["batches"]):
        if (descriptor.get("index") != index or descriptor.get("table") not in TABLE_ORDER
                or not re.fullmatch(r"batches/[0-9]{6}\.json", str(descriptor.get("path", "")))
                or descriptor["path"] in paths or not HASH.fullmatch(str(descriptor.get("sha256", "")))
                or type(descriptor.get("estimatedWrites")) is not int
                or not 0 < descriptor["estimatedWrites"] <= plan["dailyWriteAllowance"]):
            raise ValueError("Invalid production import batch descriptor.")
        paths.add(descriptor["path"])
        _read_batch(package, descriptor, plan)
    return package, plan


def _file(package: Path, relative: str) -> Path:
    path = (package / relative).resolve()
    if not path.is_relative_to(package) or not path.is_file():
        raise ValueError("Import artifact escapes its package or is missing.")
    return path


def _read_batch(package: Path, descriptor: dict, limits: dict) -> list[dict]:
    path = _file(package, descriptor["path"])
    if path.stat().st_size > limits.get("batchBytes", 500000):
        raise ValueError("Import batch exceeds its bounded size.")
    raw = path.read_bytes()
    if digest(raw) != descriptor["sha256"]:
        raise ValueError("Production batch checksum failed.")
    batch = json.loads(raw)
    records = batch.get("rows")
    if (batch.get("schemaVersion") != 1 or batch.get("index") != descriptor["index"]
            or batch.get("table") != descriptor["table"] or not isinstance(records, list)
            or not 1 <= len(records) <= limits.get("batchRows", 250) or len(records) != descriptor["rows"]
            or any(not isinstance(row, dict) or set(row) != {"table", "row"}
                   or row["table"] != descriptor["table"] or not isinstance(row["row"], dict) for row in records)):
        raise ValueError("Invalid production batch rows.")
    return records


def _layout(db: sqlite3.Connection, table: str) -> tuple[list[str], list[str], int]:
    fields = db.execute(f'PRAGMA table_info("{table}")').fetchall()
    columns = [row[1] for row in fields]
    keys = [row[1] for row in sorted(fields, key=lambda item: item[5]) if row[5]]
    indexes = db.execute(f'PRAGMA index_list("{table}")').fetchall()
    schema = db.execute("SELECT sql FROM sqlite_schema WHERE name=?", (table,)).fetchone()[0]
    cost = 1 + sum(not (index[3] == "pk" and "WITHOUT ROWID" in schema.upper()) for index in indexes)
    return columns, keys, cost


def _validate_rows(db: sqlite3.Connection, descriptor: dict, records: list[dict]) -> tuple[list[str], list[str]]:
    table = descriptor["table"]
    columns, keys, cost = _layout(db, table)
    if descriptor["estimatedWrites"] != len(records) * cost + 6:
        raise ValueError("Import batch write estimate differs from the actual schema.")
    seen = set()
    for item in records:
        row = item["row"]
        if set(row) != set(columns) or any(type(value) not in (str, int, float, type(None)) for value in row.values()):
            raise ValueError("Import row differs from the reviewed table layout.")
        key = tuple(row[column] for column in keys)
        if key in seen:
            raise ValueError("Duplicate key in import batch.")
        seen.add(key)
        if table == "wta_snapshots" and (row["kind"] not in STAGED or row["expires_at"] is not None):
            raise ValueError("Import cannot publish pointers or write unrelated snapshots.")
        if table == "wtarg_rankings" and row["series"] != "itf_singles":
            raise ValueError("WTA player rankings must remain outside D1.")
        if table in ("wtarg_jobs", "wtarg_source_state") and (row["lease_token"] or row["lease_until"]):
            raise ValueError("Production import cannot carry an old lease.")
    return columns, keys


def _verify_rows(db: sqlite3.Connection, table: str, columns: list[str], keys: list[str], records: list[dict]) -> None:
    join = " AND ".join(f't."{key}" IS json_extract(j.value,\'$.row.{key}\')' for key in keys)
    actual = db.execute(f'SELECT t.* FROM "{table}" t JOIN json_each(?) j ON {join}', (json_text(records),)).fetchall()
    expected = {tuple(row["row"][key] for key in keys): row["row"] for row in records}
    if len(actual) != len(records) or any(
        dict(zip(columns, row, strict=True)) != expected.get(tuple(row[columns.index(key)] for key in keys))
        for row in actual
    ):
        raise ValueError("Previously staged import rows changed; refusing to resume.")


def _snapshot(db: sqlite3.Connection, kind: str, scope: str) -> dict | None:
    saved = db.execute("SELECT payload_json FROM wta_snapshots WHERE kind=? AND scope=?", (kind, scope)).fetchone()
    return json.loads(saved[0]) if saved else None


def rehearse(package: Path, database: Path | None = None, *, utc_day: str | None = None,
             stop_after_batches: int | None = None) -> dict:
    package, plan = load_plan(package)
    today = date.fromisoformat(utc_day) if utc_day else utc_now().date()
    day = today.isoformat()
    if stop_after_batches is not None and (type(stop_after_batches) is not int or stop_after_batches < 1):
        raise ValueError("A deliberate interruption needs a positive batch count.")
    target = local_path(database or package.parent.parent / "production-rehearsals" / (plan["importId"] + ".sqlite"))
    if target.is_relative_to(package):
        raise ValueError("Rehearsal state must remain outside the immutable package.")
    fresh = not target.exists()
    target.parent.mkdir(parents=True, exist_ok=True)
    with closing(sqlite3.connect(target)) as db:
        db.execute("PRAGMA foreign_keys=ON")
        if fresh:
            initialize(db)
        else:
            for path in (BACKEND / "shared-schema.sql", BACKEND / "schema.sql", package / "schema.sql"):
                db.executescript(path.read_text(encoding="utf-8"))
        before = existing_data(db)
        if db.execute("SELECT 1 FROM wta_snapshots WHERE kind IN (?,?,?) LIMIT 1", tuple(PUBLISHED)).fetchone():
            raise ValueError("Production import staging cannot run against an accepted WTARG release.")
        state = _snapshot(db, CONTROL, "global")
        if state is None:
            occupied = any(db.execute(f'SELECT 1 FROM "{table}" LIMIT 1').fetchone() for table in TABLE_ORDER[:-1])
            if occupied or db.execute("SELECT 1 FROM wta_snapshots WHERE kind LIKE 'wtarg:%' LIMIT 1").fetchone():
                raise ValueError("A new production import requires empty WTARG staging tables.")
            state = {"schemaVersion": 1, "importId": plan["importId"], "nextBatch": 0, "writesByDay": {}}
            with db:
                insert(db, "wta_snapshots", snapshot_row(CONTROL, "global", state, plan["preparedAt"]))
        if state.get("importId") != plan["importId"]:
            raise ValueError("This staging database belongs to a different production import.")
        cursor, usage = state.get("nextBatch"), state.get("writesByDay")
        if (state.get("schemaVersion") != 1 or type(cursor) is not int or not 0 <= cursor <= len(plan["batches"])
                or not isinstance(usage, dict) or any(
                    not isinstance(key, str) or type(value) is not int or not 0 <= value <= plan["dailyWriteAllowance"]
                    for key, value in usage.items())):
            raise ValueError("Production import progress or daily accounting is damaged.")
        if (any(date.fromisoformat(key).isoformat() != key for key in usage)
                or sum(usage.values()) != sum(item["estimatedWrites"] for item in plan["batches"][:cursor])):
            raise ValueError("Production import progress lost its durable write accounting.")
        applied = 0
        status = "staged"
        for descriptor in plan["batches"]:
            records = _read_batch(package, descriptor, plan)
            columns, keys = _validate_rows(db, descriptor, records)
            scope = f"{plan['importId']}:{descriptor['index']}"
            saved = _snapshot(db, JOURNAL, scope)
            if saved is not None:
                if saved != descriptor or descriptor["index"] >= state["nextBatch"]:
                    raise ValueError("Production import journal does not match its plan.")
                _verify_rows(db, descriptor["table"], columns, keys, records)
                continue
            if descriptor["index"] != state["nextBatch"]:
                raise ValueError("Production import has a missing batch receipt.")
            spent = state["writesByDay"].get(day, 0)
            if spent + descriptor["estimatedWrites"] > plan["dailyWriteAllowance"]:
                status = "daily_budget"
                break
            updated = {**state, "nextBatch": state["nextBatch"] + 1,
                       "writesByDay": {**state["writesByDay"], day: spent + descriptor["estimatedWrites"]}}
            selections = ",".join(f"json_extract(value,'$.row.{column}')" for column in columns)
            names = ",".join(f'"{column}"' for column in columns)
            statement = f'INSERT INTO "{descriptor["table"]}"({names}) SELECT {selections} FROM json_each(?)'
            with db:
                guard = db.execute("UPDATE wta_snapshots SET payload_json=? WHERE kind=? AND scope='global' "
                                   "AND payload_json=?", (json_text(updated), CONTROL, json_text(state)))
                if guard.rowcount != 1:
                    raise ValueError("Production staging progress changed concurrently.")
                db.execute(statement, (json_text(records),))
                insert(db, "wta_snapshots", snapshot_row(JOURNAL, scope, descriptor, plan["preparedAt"]))
            state = updated
            applied += 1
            if stop_after_batches and applied >= stop_after_batches and state["nextBatch"] < len(plan["batches"]):
                status = "paused"
                break
        if status == "staged":
            for table, expected in plan["tableCounts"].items():
                query = f'SELECT count(*) FROM "{table}"'
                args = ()
                if table == "wta_snapshots":
                    query += " WHERE kind IN (?,?,?,?,?)"
                    args = tuple(STAGED)
                if db.execute(query, args).fetchone()[0] != expected:
                    raise ValueError("Staged production table count differs from the import plan.")
            foreign_keys = db.execute("PRAGMA foreign_key_check").fetchall()
            integrity = db.execute("PRAGMA integrity_check").fetchone()[0]
            if foreign_keys or integrity != "ok":
                raise ValueError("Staged production database failed its integrity checks.")
        if existing_data(db) != before:
            raise ValueError("Production rehearsal changed another website's data.")
        return {"schemaVersion": 1, "localOnly": True, "importId": plan["importId"], "database": str(target),
                "status": status, "nextBatch": state["nextBatch"], "totalBatches": len(plan["batches"]),
                "appliedBatches": applied, "utcDay": day, "dailyWrites": state["writesByDay"],
                "otherSitesUnchanged": True, "publicationAllowed": False, "requiresFreshCatchUp": True}


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--package", type=Path, required=True)
    parser.add_argument("--database", type=Path)
    parser.add_argument("--utc-day", help="Simulated UTC date for this local rehearsal only.")
    parser.add_argument("--stop-after-batches", type=int)
    parser.add_argument("--simulate-days", type=int, default=1)
    args = parser.parse_args()
    if not 1 <= args.simulate_days <= 30:
        parser.error("simulate-days must be between 1 and 30")
    first = date.fromisoformat(args.utc_day) if args.utc_day else utc_now().date()
    for offset in range(args.simulate_days):
        result = rehearse(args.package, args.database, utc_day=(first + timedelta(days=offset)).isoformat(),
                          stop_after_batches=args.stop_after_batches)
        if result["status"] != "daily_budget":
            break
    result["simulatedDays"] = offset + 1
    path = local_path(Path(result["database"]).with_suffix(".json"))
    path.write_bytes(encoded(result))
    print(json.dumps(result, indent=2))


if __name__ == "__main__":
    main()
