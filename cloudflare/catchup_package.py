"""Freeze a multi-allowance canonical catch-up into bounded immutable local artifacts."""

from __future__ import annotations

import base64
import hashlib
import math
import re
import sqlite3
import zlib
from contextlib import closing
from pathlib import Path

from cloudflare.assess_import import ROOT, fingerprints, read_json
from cloudflare.collector_delta import DELETABLE, TABLES, delta_operations
from cloudflare.prepare_production_import import SOURCE_STATE
from cloudflare.prepare_read_release import digest, encoded
from cloudflare.rehearse_import import local_path
from cloudflare.rehearse_production_import import load_plan
from cloudflare.source_checkpoint import CHUNK_BYTES, packed_source, validate_manifest

MAX_UNDO_BYTES = 20 * 1024 * 1024
MAX_BATCHES = 10000
MAX_BATCH_ROWS = 30
BATCH_BYTES = 256 * 1024
DAILY_ALLOWANCE = 40000
BATCH_RESERVE = 24
HASH = re.compile(r"[a-f0-9]{64}")
_DATE_SCOPE = "write-budget:[0-9][0-9][0-9][0-9]-[0-9][0-9]-[0-9][0-9]"


def pack_undo(body: bytes) -> str:
    return base64.b64encode(packed_source(body)).decode("ascii")


def verify_undo(value: str, descriptor: dict) -> bytes:
    """Bound gzip output by the immutable raw size before trusting a recovered journal."""
    limit = descriptor["bytes"]
    if not isinstance(value, str) or len(value) > 2 * (limit + 1024):
        raise ValueError("The stored undo batch has an invalid packed size.")
    decoder = zlib.decompressobj(wbits=31)
    try:
        raw = decoder.decompress(base64.b64decode(value, validate=True), limit + 1)
    except (ValueError, zlib.error) as error:
        raise ValueError("The stored undo batch could not be unpacked.") from error
    if (not decoder.eof or decoder.unused_data or decoder.unconsumed_tail
            or len(raw) != limit or digest(raw) != descriptor["sha256"]):
        raise ValueError("The stored undo batch failed its immutable checksum or size.")
    return raw


def canonical_filter(table: str) -> str:
    """Exclude only known runtime coordination, which has its own independent mutations."""
    if table not in TABLES:
        raise ValueError("Unknown canonical catch-up table.")
    if table == "wtarg_jobs":
        return "job_key != 'wtarg:collector:global'"
    if table == "wtarg_source_state":
        return ("NOT (source='wtarg:collector' AND (scope='global' OR scope GLOB '" + _DATE_SCOPE + "') "
                "OR source='wtarg:pace' AND scope IN ('wta','itf'))")
    return "1"


def row_bytes(row: dict, columns: list[str]) -> bytes:
    values = [row[column] for column in columns]
    # D1 JSON serializes SQLite REAL 32.0 as 32; those are the same canonical numeric value.
    return encoded([int(value) if isinstance(value, float) and value.is_integer() else value for value in values])


def hash_rows(table: str, columns: list[str], rows) -> str:
    """Hash full rows in caller-supplied primary-key order using unambiguous length framing."""
    result = hashlib.sha256(encoded({"table": table, "columns": columns}) + b"\n")
    for row in rows:
        body = row_bytes(row, columns)
        result.update(len(body).to_bytes(8, "big"))
        result.update(body)
    return result.hexdigest()


def _sha(path: Path) -> str:
    with path.open("rb") as handle:
        return hashlib.file_digest(handle, "sha256").hexdigest()


def _readonly(path: Path) -> sqlite3.Connection:
    return sqlite3.connect(path.resolve().as_uri() + "?mode=ro", uri=True)


def _layout(db: sqlite3.Connection, table: str) -> dict:
    fields = db.execute(f'PRAGMA table_info("{table}")').fetchall()
    return {"columns": [row[1] for row in fields],
            "keys": [row[1] for row in sorted(fields, key=lambda item: item[5]) if row[5]],
            "indexCost": 1 + len(db.execute(f'PRAGMA index_list("{table}")').fetchall())}


def model_summary(path: Path) -> tuple[dict, dict, dict]:
    counts, hashes, layouts = {}, {}, {}
    with closing(_readonly(path)) as db:
        db.row_factory = sqlite3.Row
        for table in TABLES:
            layout = layouts[table] = _layout(db, table)
            if not layout["columns"] or not layout["keys"]:
                raise ValueError("A canonical catch-up table has no reviewed schema.")
            order = ",".join(f'"{key}"' for key in layout["keys"])
            condition = canonical_filter(table)
            counts[table] = db.execute(f'SELECT COUNT(*) FROM "{table}" WHERE {condition}').fetchone()[0]
            hashes[table] = hash_rows(table, layout["columns"], db.execute(
                f'SELECT * FROM "{table}" WHERE {condition} ORDER BY {order}',
            ))
    return counts, hashes, layouts


def validate_operation(operation: dict, layouts: dict) -> None:
    if (not isinstance(operation, dict) or set(operation) != {"table", "key", "before", "after"}
            or operation["table"] not in TABLES):
        raise ValueError("Unknown canonical catch-up operation.")
    table, key = operation["table"], operation["key"]
    schema = layouts[table]
    if not isinstance(key, dict) or set(key) != set(schema["keys"]):
        raise ValueError("A catch-up operation has an invalid primary key.")
    before, after = operation["before"], operation["after"]
    if before == after:
        raise ValueError("A catch-up operation must change a canonical row.")
    for row in (before, after):
        if row is None:
            continue
        if (not isinstance(row, dict) or set(row) != set(schema["columns"])
                or any(row[column] != key[column] for column in schema["keys"])
                or any(type(value) not in (str, int, float, type(None))
                       or isinstance(value, float) and not math.isfinite(value) for value in row.values())):
            raise ValueError("A catch-up row differs from its reviewed schema.")
        if table == "wtarg_jobs" and (
            not str(row["job_key"]).startswith("wtarg:wtn_gm:") or row["kind"] != "wtn_gm"
            or row["discipline"] != "S" or row["draw_code"] not in ("MDS", "QS")
            or row["lease_token"] is not None or row["lease_until"] != 0 or row["job_expires_at"] != 0
        ):
            raise ValueError("A catch-up cannot replace runtime collector jobs.")
        if table == "wtarg_source_state" and (
            not SOURCE_STATE.fullmatch(row["source"]) or row["lease_token"] is not None or row["lease_until"] != 0
        ):
            raise ValueError("A catch-up cannot replace runtime provider coordination.")
        if table == "wtarg_rankings" and row["series"] == "wta_singles":
            raise ValueError("WTA player rankings must remain in immutable files.")
    if after is None and table not in DELETABLE:
        raise ValueError("A catch-up cannot delete permanent tennis history.")
    if table == "wtarg_tournament_metrics" and before and before["frozen"]:
        raise ValueError("A catch-up cannot change a frozen tournament metric.")


def _apply(db: sqlite3.Connection, operation: dict, layouts: dict) -> None:
    schema = layouts[operation["table"]]
    table = operation["table"]
    where = " AND ".join(f'"{key}" IS ?' for key in schema["keys"])
    row = db.execute(f'SELECT * FROM "{table}" WHERE {where}',
                     [operation["key"][key] for key in schema["keys"]]).fetchone()
    if (dict(row) if row else None) != operation["before"]:
        raise ValueError("The effective-after model encountered a conflicting before-image.")
    if operation["after"] is None:
        db.execute(f'DELETE FROM "{table}" WHERE {where}', [operation["key"][key] for key in schema["keys"]])
        return
    columns = schema["columns"]
    names = ",".join(f'"{column}"' for column in columns)
    keys = ",".join(f'"{column}"' for column in schema["keys"])
    updates = ",".join(f'"{column}"=excluded."{column}"' for column in columns if column not in schema["keys"])
    conflict = "DO UPDATE SET " + updates if updates else "DO NOTHING"
    db.execute(f'INSERT INTO "{table}" ({names}) VALUES ({",".join("?" for _ in columns)}) '
               f'ON CONFLICT ({keys}) {conflict}', [operation["after"][column] for column in columns])


def _file(package: Path, relative: str) -> Path:
    if not isinstance(relative, str) or not relative or "\\" in relative:
        raise ValueError("Invalid catch-up artifact path.")
    raw = package / relative
    resolved = raw.resolve()
    if (raw.is_symlink() or not resolved.is_relative_to(package.resolve()) or not resolved.is_file()
            or Path(relative).is_absolute() or ".." in Path(relative).parts):
        raise ValueError("A catch-up artifact escapes its immutable package.")
    return resolved


def _local_file(path: str | Path) -> Path:
    raw = Path(path)
    if raw.is_symlink():
        raise ValueError("Catch-up model inputs must be ordinary local files.")
    resolved = local_path(raw)
    if not resolved.is_file():
        raise ValueError("A catch-up model input is missing.")
    return resolved


def _snapshot(directory: str | Path, source: dict) -> Path:
    raw = Path(directory)
    resolved = local_path(raw)
    if raw.is_symlink() or not resolved.is_dir():
        raise ValueError("A catch-up requires an isolated local frozen source directory.")
    expected = [{"name": item["name"], "bytes": item["rawBytes"], "sha256": item["rawSha256"]}
                for item in source["files"]]
    if fingerprints(resolved) != expected or any(
        (resolved / item["name"]).is_symlink() or (resolved / item["name"]).resolve().parent != resolved
        for item in expected
    ):
        raise ValueError("The frozen catch-up sources changed.")
    return resolved


def _blobs(source: dict, blobs: list[dict]) -> None:
    allowed = {part["sha256"]: part["bytes"] for item in source["files"]
               if item.get("storage") != "ranking-assets" for part in item["parts"]}
    seen = set()
    if not isinstance(blobs, list):
        raise ValueError("Catch-up source blobs must have a bounded explicit inventory.")
    for blob in blobs:
        if (not isinstance(blob, dict) or set(blob) != {"sha256", "bytes", "base64"}
                or blob["sha256"] in seen or blob["sha256"] not in allowed):
            raise ValueError("An unknown or repeated catch-up source blob was supplied.")
        body = base64.b64decode(blob["base64"], validate=True)
        if (not 0 < len(body) <= CHUNK_BYTES or blob["bytes"] != allowed[blob["sha256"]]
                or blob["bytes"] != len(body) or digest(body) != blob["sha256"]):
            raise ValueError("A catch-up source blob failed its content checksum.")
        seen.add(blob["sha256"])


def build_package(before: Path, after: Path, output: Path, *, import_package: Path, source: dict,
                  source_blobs: dict[str, dict], provenance: dict) -> tuple[Path, dict]:
    """Package all real changes; the daily execution limit remains a per-allowance boundary."""
    from cloudflare.prepare_catchup import _protect_history

    before, after = _local_file(before), _local_file(after)
    output = local_path(output)
    if output.exists() or before == after or before.is_relative_to(output) or after.is_relative_to(output):
        raise ValueError("Catch-up packaging requires a fresh isolated output and distinct immutable models.")
    import_package, original = load_plan(import_package)
    old_source = validate_manifest(read_json(import_package / "source-manifest.json"))
    validate_manifest(source)
    if source.get("inventoryVersion") != 2 or source.get("normalizedAt") != old_source.get("normalizedAt"):
        raise ValueError("A catch-up must use the active inventory and original normalization instant.")
    snapshot = _snapshot(provenance["sourceSnapshot"], source)
    _protect_history(before, after)
    blobs = [source_blobs[key] for key in sorted(source_blobs)]
    _blobs(source, blobs)
    before_sha, after_sha = _sha(before), _sha(after)
    counts_before, hashes_before, layouts = model_summary(before)
    if model_summary(after)[2] != layouts:
        raise ValueError("Catch-up before and after models have different schemas.")
    output.mkdir(parents=True, exist_ok=False)
    (output / "batches").mkdir()
    effective = output / "effective-after.sqlite"
    descriptors, batch, total_operations, estimated, undo_bytes = [], [], 0, 0, 0

    def save_batch(db):
        nonlocal batch, estimated, undo_bytes
        if not batch:
            return
        body = encoded(batch)
        index = len(descriptors)
        if index >= MAX_BATCHES or len(body) > BATCH_BYTES:
            raise ValueError("Catch-up batches exceed their reviewed row/byte bounds.")
        cost = len(batch) * layouts[batch[0]["table"]]["indexCost"]
        if cost + BATCH_RESERVE > DAILY_ALLOWANCE:
            raise ValueError("A catch-up batch exceeds one daily allowance.")
        path = f"batches/{index:06d}.json"
        with (output / path).open("xb") as handle:
            handle.write(body)
        descriptors.append({"index": index, "path": path, "sha256": digest(body), "operations": len(batch),
                            "estimatedWrites": cost, "bytes": len(body)})
        estimated += cost
        undo_bytes += len(pack_undo(body)) + 1024
        if undo_bytes > MAX_UNDO_BYTES:
            raise ValueError("Catch-up recovery exceeds the reserved undo storage.")
        with db:
            for operation in batch:
                _apply(db, operation, layouts)
        batch = []

    with closing(_readonly(before)) as baseline, closing(sqlite3.connect(effective)) as db:
        baseline.backup(db)
        db.row_factory = sqlite3.Row
        db.execute("PRAGMA foreign_keys=ON")
        for operation in delta_operations(before, after):
            validate_operation(operation, layouts)
            if batch and (batch[0]["table"] != operation["table"] or len(batch) >= MAX_BATCH_ROWS
                          or len(encoded([*batch, operation])) > BATCH_BYTES):
                save_batch(db)
            batch.append(operation)
            total_operations += 1
        save_batch(db)
        if db.execute("PRAGMA foreign_key_check").fetchone():
            raise ValueError("The effective catch-up model violates a foreign key.")
    counts_after, hashes_after, following_layouts = model_summary(effective)
    if following_layouts != layouts or before_sha != _sha(before) or after_sha != _sha(after):
        raise ValueError("Catch-up model inputs changed while packaging.")
    _snapshot(snapshot, source)
    artifacts = {"schema.sql": (ROOT / "cloudflare/schema.sql").read_bytes(),
                 "source-manifest.json": encoded(source), "source-blobs.json": encoded(blobs)}
    for name, body in artifacts.items():
        with (output / name).open("xb") as handle:
            handle.write(body)
    core = {
        "schemaVersion": 2, "importId": original["importId"], "importPackage": str(import_package),
        "beforeSourceVersion": old_source["sourceVersion"], "afterSourceVersion": source["sourceVersion"],
        "sourceRevision": source["sourceRevision"], "applicationVersion": provenance["frontendHash"],
        "normalizedAt": source["normalizedAt"], "capturedAt": source["capturedAt"],
        "gitHead": provenance["gitHead"], "contractHashes": provenance["contractHashes"],
        "dirtyGitStatus": provenance["dirtyGitStatus"], "sourceSnapshot": str(snapshot),
        "beforeModel": str(before), "beforeModelSha256": before_sha,
        "afterModel": str(after), "afterModelSha256": after_sha,
        "effectiveAfterModelSha256": _sha(effective),
        "tableCountsBefore": counts_before, "tableCountsAfter": counts_after,
        "tableHashesBefore": hashes_before, "tableHashesAfter": hashes_after, "layouts": layouts,
        "dailyWriteAllowance": DAILY_ALLOWANCE, "batchRows": MAX_BATCH_ROWS, "batchBytes": BATCH_BYTES,
        "totalOperations": total_operations, "estimatedWrites": estimated, "undoBytes": undo_bytes,
        "batches": descriptors, "artifactHashes": {name: digest(body) for name, body in artifacts.items()},
        "localOnly": True, "activationBlocked": True, "reviewedProductionRevision": False,
        "requiresFinalDataStateProof": True, "expectedPointers": {"read": None, "source": None},
    }
    plan = {**core, "planId": digest(encoded(core))}
    with (output / "cutover-plan.json").open("xb") as handle:
        handle.write(encoded(plan))
    return load_package(output)


def read_batch(package: Path, descriptor: dict) -> list[dict]:
    path = _file(package, descriptor["path"])
    if (type(descriptor.get("bytes")) is not int or not 0 < descriptor["bytes"] <= BATCH_BYTES
            or path.stat().st_size != descriptor["bytes"]):
        raise ValueError("A catch-up batch exceeds its bounded size.")
    body = path.read_bytes()
    if len(body) != descriptor["bytes"] or len(body) > BATCH_BYTES or digest(body) != descriptor["sha256"]:
        raise ValueError("A catch-up batch failed its immutable checksum or size.")
    batch = read_json(path)
    if not isinstance(batch, list) or len(batch) != descriptor["operations"] or not 1 <= len(batch) <= MAX_BATCH_ROWS:
        raise ValueError("A catch-up batch has an invalid operation count.")
    return batch


def load_package(package: Path, *, recovery: bool = False) -> tuple[Path, dict]:
    package = local_path(package)
    plan_path = _file(package, "cutover-plan.json")
    if plan_path.stat().st_size > 5_000_000:
        raise ValueError("A catch-up plan exceeds its bounded metadata size.")
    plan = read_json(plan_path)
    core = {key: value for key, value in plan.items() if key != "planId"}
    local = (plan.get("localOnly") is True and plan.get("reviewedProductionRevision") is False
             and plan.get("requiresFinalDataStateProof") is True)
    production = (plan.get("localOnly") is False and plan.get("reviewedProductionRevision") is True
                  and plan.get("requiresFinalDataStateProof") is False)
    if (plan.get("schemaVersion") != 2 or digest(encoded(core)) != plan.get("planId")
            or plan.get("dailyWriteAllowance") != DAILY_ALLOWANCE or plan.get("batchRows") != MAX_BATCH_ROWS
            or plan.get("batchBytes") != BATCH_BYTES or plan.get("activationBlocked") is not True
            or not (local or production) or not HASH.fullmatch(str(plan.get("applicationVersion", "")))):
        raise ValueError("The immutable catch-up identity or preparation boundaries changed.")
    for name in ("tableCountsBefore", "tableCountsAfter", "tableHashesBefore", "tableHashesAfter", "layouts"):
        if not isinstance(plan.get(name), dict) or set(plan[name]) != set(TABLES):
            raise ValueError("Catch-up metadata must cover all nineteen canonical tables.")
    for side in ("Before", "After"):
        if (any(type(value) is not int or value < 0 for value in plan["tableCounts" + side].values())
                or any(not HASH.fullmatch(str(value)) for value in plan["tableHashes" + side].values())):
            raise ValueError("Catch-up counts or logical hashes are invalid.")
    if set(plan.get("artifactHashes", {})) != {"schema.sql", "source-manifest.json", "source-blobs.json"}:
        raise ValueError("Catch-up recovery artifacts have an incomplete inventory.")
    for name, checksum in plan["artifactHashes"].items():
        if not HASH.fullmatch(str(checksum)) or _sha(_file(package, name)) != checksum:
            raise ValueError("A catch-up recovery artifact changed.")
    if (package / "schema.sql").read_bytes() != (ROOT / "cloudflare/schema.sql").read_bytes():
        raise ValueError("The reviewed canonical schema changed.")
    source = validate_manifest(read_json(package / "source-manifest.json"))
    if (source.get("inventoryVersion") != 2 or source["sourceVersion"] != plan.get("afterSourceVersion")
            or source["sourceRevision"] != plan.get("sourceRevision")
            or source.get("normalizedAt") != plan.get("normalizedAt")
            or source.get("capturedAt") != plan.get("capturedAt")
            or plan.get("gitHead") != source["sourceRevision"]):
        raise ValueError("The catch-up source checkpoint differs from its plan.")
    _snapshot(plan["sourceSnapshot"], source)
    _blobs(source, read_json(package / "source-blobs.json"))
    original_package, original = load_plan(Path(plan["importPackage"]))
    if (original["importId"] != plan.get("importId") or original["sourceVersion"] != plan.get("beforeSourceVersion")
            or original_package == package):
        raise ValueError("A catch-up cannot replace its original immutable import.")
    for name in ("beforeModel", "afterModel"):
        if _sha(_local_file(plan[name])) != plan[name + "Sha256"]:
            raise ValueError("A catch-up model input changed.")
    if _sha(_file(package, "effective-after.sqlite")) != plan.get("effectiveAfterModelSha256"):
        raise ValueError("The effective-after recovery model changed.")
    before_counts, before_hashes, layouts = model_summary(Path(plan["beforeModel"]))
    after_counts, after_hashes, effective_layouts = model_summary(package / "effective-after.sqlite")
    if (before_counts != plan["tableCountsBefore"] or before_hashes != plan["tableHashesBefore"]
            or layouts != plan["layouts"] or effective_layouts != layouts
            or after_counts != plan["tableCountsAfter"] or after_hashes != plan["tableHashesAfter"]):
        raise ValueError("Catch-up logical metadata differs from its pinned models.")
    from cloudflare.prepare_catchup import _contracts, frontend_application_version

    if (plan.get("contractHashes") != _contracts()
            or plan["applicationVersion"] != frontend_application_version()):
        raise ValueError("A catch-up transform or frontend changed; prepare a fresh package.")
    for name, expected in plan.get("contractHashes", {}).items():
        path = ROOT.parent / name
        if not path.resolve().is_relative_to(ROOT.parent.resolve()) or not HASH.fullmatch(str(expected)):
            raise ValueError("A catch-up transform fingerprint has an unsafe path.")
        if not path.is_file() or _sha(path) != expected:
            raise ValueError("A catch-up transform changed; prepare a fresh package.")
    batches = plan.get("batches")
    if not isinstance(batches, list) or len(batches) > MAX_BATCHES:
        raise ValueError("A catch-up has an invalid bounded batch inventory.")
    operations, writes, undo_bytes = 0, 0, 0
    for index, descriptor in enumerate(batches):
        if (not isinstance(descriptor, dict)
                or set(descriptor) != {"index", "path", "sha256", "operations", "estimatedWrites", "bytes"}
                or type(descriptor["index"]) is not int or descriptor["index"] != index
                or descriptor["path"] != f"batches/{index:06d}.json"
                or not HASH.fullmatch(str(descriptor["sha256"]))):
            raise ValueError("Catch-up batches must retain their consecutive immutable identities.")
        batch = read_batch(package, descriptor)
        table = batch[0].get("table") if isinstance(batch[0], dict) else None
        identities = set()
        for operation in batch:
            validate_operation(operation, plan["layouts"])
            if operation["table"] != table:
                raise ValueError("A catch-up batch must contain operations for one table.")
            identity = encoded([operation["table"], operation["key"]])
            if identity in identities:
                raise ValueError("A catch-up batch repeats a canonical row.")
            identities.add(identity)
        cost = len(batch) * plan["layouts"][table]["indexCost"]
        if type(descriptor["estimatedWrites"]) is not int or descriptor["estimatedWrites"] != cost:
            raise ValueError("A catch-up write estimate differs from its canonical operations.")
        operations += len(batch)
        writes += cost
        undo_bytes += len(pack_undo(encoded(batch))) + 1024
    if (operations != plan.get("totalOperations") or writes != plan.get("estimatedWrites")
            or undo_bytes != plan.get("undoBytes") or undo_bytes > MAX_UNDO_BYTES):
        raise ValueError("A catch-up lost its bounded write or recovery accounting.")
    if production:
        from cloudflare.cutover_provenance import validate_production

        validate_production(package, plan, recovery=recovery)
    return package, plan
