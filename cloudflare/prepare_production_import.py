"""Prepare an immutable, bounded WTARG production import without connecting to D1."""

from __future__ import annotations

import argparse
import base64
import json
import math
import re
import sqlite3
import tempfile
from collections import Counter
from contextlib import closing
from pathlib import Path

from cloudflare.assess_import import ROOT, fingerprints, read_json
from cloudflare.import_rankings import write_immutable
from cloudflare.prepare_read_release import RESOURCE_NAME, digest, encoded
from cloudflare.ranking_assets import DEFAULT_PROJECT, _checked_package
from cloudflare.rehearse_import import LOCAL, TABLE_ORDER, local_path, snapshot_row
from cloudflare.source_checkpoint import unpack_sources, validate_manifest, validate_ranking_reference

TABLES = tuple(table for table in TABLE_ORDER if table != "wta_snapshots")
SOURCE_STATE = re.compile(
    r"^(?:wtarg:(?:acceptance|wtn_publication|withdrawal_header|legacy_cache_file|legacy_cache_entry:[a-z0-9_.]+"
    r"|main_draw_observation|profile_entry_checks|legacy_diagnostic:[a-z0-9_.]+)|itf_player_details"
    r"|wta_full_calendar_cache|itf_calendar_cache|wta_calendar_history|cache_state)$"
)


def _file(root: Path, relative: str) -> Path:
    path = root / relative
    if path.is_symlink() or not path.resolve().is_relative_to(root.resolve()) or not path.is_file():
        raise ValueError("Production inputs must remain inside their immutable package.")
    return path


def _layouts() -> tuple[dict, dict]:
    layouts, costs = {}, {}
    with closing(sqlite3.connect(":memory:")) as db:
        db.executescript((ROOT.parent / "wta-tracker/cloudflare/shared-schema.sql").read_text(encoding="utf-8"))
        db.executescript((ROOT / "cloudflare/schema.sql").read_text(encoding="utf-8"))
        for table in (*TABLES, "wta_snapshots"):
            fields = db.execute(f'PRAGMA table_info("{table}")').fetchall()
            layouts[table] = {field[1]: (field[2], bool(field[3]), field[5]) for field in fields}
            sql = db.execute("SELECT sql FROM sqlite_schema WHERE name=?", (table,)).fetchone()[0]
            indexes = db.execute(f'PRAGMA index_list("{table}")').fetchall()
            costs[table] = 1 + sum(not (index[3] == "pk" and "WITHOUT ROWID" in sql.upper()) for index in indexes)
    return layouts, costs


def _row(table: str, row: dict, layout: dict) -> tuple:
    if not isinstance(row, dict) or set(row) != set(layout):
        raise ValueError("Normalized import columns differ from the reviewed schema.")
    for name, (kind, required, primary) in layout.items():
        value = row[name]
        if value is None:
            if required or primary:
                raise ValueError("A required normalized value is missing.")
        elif kind == "TEXT" and not isinstance(value, str):
            raise ValueError("A normalized text value has the wrong type.")
        elif kind == "INTEGER" and type(value) is not int:
            raise ValueError("A normalized integer value has the wrong type.")
        elif kind == "REAL" and (type(value) not in (int, float) or not math.isfinite(value)):
            raise ValueError("A normalized numeric value has the wrong type.")
    if table == "wtarg_rankings" and row["series"] == "wta_singles":
        raise ValueError("WTA player rankings must stay in their immutable files.")
    if table == "wtarg_jobs" and (
        not row["job_key"].startswith("wtarg:wtn_gm:") or row["kind"] != "wtn_gm"
        or row["status"] == "running" or row["discipline"] != "S" or row["draw_code"] not in ("MDS", "QS")
        or row["lease_token"] is not None or row["lease_until"] != 0 or row["job_expires_at"] != 0
    ):
        raise ValueError("Old jobs and collector coordination cannot enter the production baseline.")
    if table == "wtarg_source_state" and (
        not SOURCE_STATE.fullmatch(row["source"]) or row["lease_token"] is not None or row["lease_until"] != 0
    ):
        raise ValueError("Provider leases and pacing cannot enter the production baseline.")
    return tuple(row[name] for name in sorted(layout, key=lambda name: layout[name][2]) if layout[name][2])


def _source(seed: dict, ranking: dict, directory: Path, source: dict) -> dict:
    blobs = {}
    for blob in seed.get("blobs", []):
        if not isinstance(blob, dict) or set(blob) != {"sha256", "bytes", "base64"}:
            raise ValueError("A source recovery blob has an invalid shape.")
        raw = base64.b64decode(blob["base64"], validate=True)
        if (len(raw) != blob["bytes"] or not 0 < len(raw) <= 192 * 1024
                or digest(raw) != blob["sha256"] or base64.b64encode(raw).decode() != blob["base64"]
                or blob["sha256"] in blobs):
            raise ValueError("A source recovery blob is corrupt or repeated.")
        blobs[blob["sha256"]] = blob
    expected = {part["sha256"] for file in source["files"] if file.get("storage") != "ranking-assets"
                for part in file["parts"]}
    if set(blobs) != expected:
        raise ValueError("The source checkpoint has missing or undeclared recovery blobs.")
    external = {part["sha256"]: part for file in source["files"] if file.get("storage") == "ranking-assets"
                for part in file["parts"]}

    def fetch_blob(checksum):
        if checksum in external:
            raw = _file(directory, f"source/{checksum}.bin").read_bytes()
            return {"sha256": checksum, "bytes": len(raw), "base64": base64.b64encode(raw).decode()}
        return blobs[checksum]

    for file in source["files"]:
        if file.get("storage") == "ranking-assets":
            descriptor = {key: file[key] for key in ("rawSha256", "rawBytes", "gzipSha256", "gzipBytes", "parts")}
            if ranking["sources"].get(file["name"]) != descriptor:
                raise ValueError("Published ranking recovery sources differ from the accepted source checkpoint.")
    with tempfile.TemporaryDirectory(prefix="production-source-check-", dir=LOCAL) as temporary:
        restored = local_path(Path(temporary) / "data")
        unpack_sources(source, restored, fetch_blob)
        if digest(encoded(fingerprints(restored))) != source["sourceVersion"]:
            raise ValueError("The complete restored source fingerprint differs from the import baseline.")
    return blobs


def prepare(release: Path, ranking_reference: Path, *, daily_writes: int = 60000,
            batch_rows: int = 250, batch_bytes: int = 500000, output_root: Path | None = None) -> dict:
    from html_generator import frontend_application_version

    if (type(daily_writes) is not int or not 1 <= daily_writes <= 60000
            or type(batch_rows) is not int or not 1 <= batch_rows <= 250
            or type(batch_bytes) is not int or not 1000 <= batch_bytes <= 500000):
        raise ValueError("Production import limits exceed their reviewed bounds.")
    release, ranking_reference = local_path(release), local_path(ranking_reference)
    output_root = local_path(output_root or LOCAL / "production-imports")
    reference = validate_ranking_reference(read_json(ranking_reference), DEFAULT_PROJECT)
    if reference["origin"].split("//", 1)[1].split(".", 1)[0] == "00000000":
        raise ValueError("A local preview origin cannot enter the production import.")
    proof_path = _file(ranking_reference.parent, "ranking-deployment-verification.json")
    proof = read_json(proof_path)
    info = read_json(_file(release, "ranking-assets.json"))
    directory = local_path(Path(info["directory"]))
    ranking = _checked_package({"assets": str(directory), "bundle_id": reference["bundleId"]})
    asset_files = [path for path in directory.rglob("*") if path.is_file()]
    if (proof.get("verified") is not True or proof.get("reference") != reference
            or proof.get("filesVerified") != proof.get("filesExpected") or proof["filesVerified"] != len(asset_files)
            or proof.get("bytesVerified") != proof.get("bytesExpected")
            or proof["bytesVerified"] != sum(path.stat().st_size for path in asset_files)
            or info.get("bundleId") != reference["bundleId"]):
        raise ValueError("A complete matching public ranking deployment verification is required.")
    input_paths = {name: _file(release, name) for name in
                   ("manifest.json", "preview-plan.json", "collector-seed.json", "normalized.ndjson",
                    "collector-preview-verification.json", "ranking-assets.json")}
    input_paths["ranking-reference.json"], input_paths["ranking-verification.json"] = ranking_reference, proof_path
    input_hashes = {name: digest(path.read_bytes()) for name, path in input_paths.items()}
    old, preview, seed, verified = (read_json(input_paths[name]) for name in
                                  ("manifest.json", "preview-plan.json", "collector-seed.json",
                                   "collector-preview-verification.json"))
    old_id = old.get("releaseId")
    if (not isinstance(old_id, str) or digest(encoded({k: v for k, v in old.items() if k != "releaseId"})) != old_id
            or preview.get("localPreviewOnly") is not True or preview.get("manifest") != old
            or verified.get("source_seed_sha256") != input_hashes["collector-seed.json"]
            or verified.get("normalized_sha256") != input_hashes["normalized.ndjson"]
            or verified.get("release_id") != old_id or verified.get("sources_unchanged") is not True
            or old.get("applicationVersion") != frontend_application_version()):
        raise ValueError("A current, fully verified collector preview is required for production preparation.")
    source = validate_manifest({**seed["sourceManifest"], "rankingAssets": reference})
    if source["sourceVersion"] != old.get("sourceVersion"):
        raise ValueError("The production baseline must retain the complete mapped 48-file source checkpoint.")
    blobs = _source(seed, ranking, directory, source)
    descriptions, public_rows = {}, []
    bootstrap_parts = {row["scope"]: row for row in preview["snapshots"] if row.get("kind") == "wtarg:read_part"}
    for name, original in old["resources"].items():
        if not RESOURCE_NAME.fullmatch(name):
            raise ValueError("An unknown public resource cannot enter the production import.")
        descriptor = json.loads(json.dumps(original))
        if name.startswith("rankings-"):
            published = {key: descriptor[key] for key in ("sha256", "bytes", "parts")}
            if (descriptor.get("assetStore") != "rankings" or descriptor.get("assetReleaseId") != reference["bundleId"]
                    or ranking["resources"].get(name) != published):
                raise ValueError("Public rankings differ from their verified immutable deployment.")
        else:
            descriptor = {key: descriptor[key] for key in ("sha256", "bytes", "parts")}
            descriptor["storage"] = "d1"
            body = bytearray()
            for index, part in enumerate(descriptor["parts"]):
                if name == "bootstrap":
                    envelope = json.loads(bootstrap_parts[f"{old_id}:bootstrap:{index}"]["payload_json"])
                else:
                    envelope = read_json(_file(release, f"assets/wtarg-assets/{old_id}/{name}/{index}.json"))
                if not isinstance(envelope, dict) or set(envelope) != {"text"} or not isinstance(envelope["text"], str):
                    raise ValueError("A public baseline part is invalid.")
                raw = envelope["text"].encode("utf-8")
                if len(raw) != part["bytes"] or digest(raw) != part["sha256"]:
                    raise ValueError("A public baseline part failed its complete checksum.")
                part["storedBytes"] = len(encoded(envelope))
                body.extend(raw)
                public_rows.append((name, index, envelope, part))
            if len(body) != descriptor["bytes"] or digest(body) != descriptor["sha256"]:
                raise ValueError("A complete public baseline resource failed its checksum.")
            json.loads(body)
        descriptions[name] = descriptor
    if set(descriptions) != {"bootstrap", "identities", "history", *ranking["resources"]}:
        raise ValueError("The production read release must retain every reviewed public resource.")
    core = {**{key: value for key, value in old.items() if key != "releaseId"},
            "resources": descriptions, "rankingAssets": reference}
    new_id = digest(encoded(core))
    manifest = {**core, "releaseId": new_id}
    stamp = manifest["preparedAt"]
    snapshots = [snapshot_row("wtarg:source_blob", checksum, blob, stamp) for checksum, blob in sorted(blobs.items())]
    for name, index, envelope, part in public_rows:
        scope = f"{new_id}:{name}:{index}"
        snapshots.extend([snapshot_row("wtarg:read_part", scope, envelope, stamp),
                          snapshot_row("wtarg:read_part_meta", scope, part, stamp)])
    snapshots.extend([snapshot_row("wtarg:read_manifest", new_id, manifest, stamp),
                      snapshot_row("wtarg:source_manifest", new_id, source, stamp)])
    acceptance = {"schemaVersion": 1, "releaseId": new_id, "sourceVersion": source["sourceVersion"],
                  "activationBlocked": True, "requiresFreshCatchUp": True,
                  "reason": "The existing updater continues during import; verify fresh catch-up before cutover.",
                  "snapshots": [snapshot_row("wtarg:read_accepted", new_id,
                                             {"schemaVersion": 1, "releaseId": new_id,
                                              "manifestSha256": digest(encoded(manifest))}, stamp),
                                snapshot_row("wtarg:read_current", "global",
                                             {"schemaVersion": 1, "releaseId": new_id}, stamp),
                                snapshot_row("wtarg:source_current", "global", {"schemaVersion": 1,
                                             "sourceVersion": source["sourceVersion"], "checkpointId": new_id}, stamp)]}
    artifacts = {"schema.sql": (ROOT / "cloudflare/schema.sql").read_bytes(), "manifest.json": encoded(manifest),
                 "source-manifest.json": encoded(source), "acceptance-plan.json": encoded(acceptance)}
    layouts, costs = _layouts()
    counts, batches = Counter({name: 0 for name in (*TABLES, "wta_snapshots")}), []

    def save_batch(table, rows):
        if not rows:
            return
        index = len(batches)
        raw = encoded({"schemaVersion": 1, "index": index, "table": table, "rows": rows})
        if len(raw) > batch_bytes:
            raise ValueError("A production batch exceeds its exact encoded size limit.")
        writes = len(rows) * costs[table] + 6
        if writes > daily_writes:
            raise ValueError("A production batch exceeds the daily write allowance.")
        path = f"batches/{index:06d}.json"
        artifacts[path] = raw
        batches.append({"index": index, "path": path, "sha256": digest(raw), "rows": len(rows),
                        "table": table, "estimatedWrites": writes})

    def records():
        with input_paths["normalized.ndjson"].open(encoding="utf-8") as handle:
            for line in handle:
                if len(line.encode()) > 1_900_000:
                    raise ValueError("An oversized normalized record cannot enter the production import.")
                record = json.loads(line)
                if not isinstance(record, dict) or set(record) != {"table", "row"} or record["table"] not in TABLES:
                    raise ValueError("Only the reviewed canonical tables can enter the production import.")
                yield record
        for row in snapshots:
            yield {"table": "wta_snapshots", "row": row}

    order = {name: index for index, name in enumerate((*TABLES, "wta_snapshots"))}
    active, pending, pending_bytes, seen = None, [], 0, set()
    for record in records():
        table = record["table"]
        if table != active:
            if active is not None and order[table] <= order[active]:
                raise ValueError("Normalized tables must retain their foreign-key import order.")
            save_batch(active, pending)
            active, pending, pending_bytes, seen = table, [], 0, set()
        key = _row(table, record["row"], layouts[table])
        if key in seen:
            raise ValueError("A normalized key occurs more than once in the production baseline.")
        seen.add(key)
        record_bytes = len(encoded(record))
        wrapper_bytes = len(encoded({"schemaVersion": 1, "index": len(batches), "table": table, "rows": []}))
        projected_bytes = wrapper_bytes + pending_bytes + record_bytes + len(pending)
        if pending and (len(pending) >= batch_rows or projected_bytes > batch_bytes
                        or (len(pending) + 1) * costs[table] + 6 > daily_writes):
            save_batch(table, pending)
            pending, pending_bytes = [], 0
        pending.append(record)
        pending_bytes += record_bytes
        counts[table] += 1
    save_batch(active, pending)
    if {table: counts[table] for table in TABLES} != verified["normalized_rows"]:
        raise ValueError("The complete canonical table inventory differs from its verified baseline.")
    groups = []
    for batch in batches:
        if not groups or groups[-1]["estimatedWrites"] + batch["estimatedWrites"] > daily_writes:
            groups.append({"day": len(groups) + 1, "batches": [], "estimatedWrites": 0})
        groups[-1]["batches"].append(batch["index"])
        groups[-1]["estimatedWrites"] += batch["estimatedWrites"]
    artifact_hashes = {name: digest(raw) for name, raw in artifacts.items() if not name.startswith("batches/")}
    plan_core = {"schemaVersion": 1, "releaseId": new_id, "sourceVersion": source["sourceVersion"],
                 "preparedAt": stamp, "rankingAssets": reference, "applicationVersion": manifest["applicationVersion"],
                 "sourceGitRevision": source["sourceRevision"], "batches": batches, "tableCounts": dict(counts),
                 "dayGroups": groups, "tableIndexCosts": costs, "artifactHashes": artifact_hashes,
                 "inputHashes": input_hashes, "dailyWriteAllowance": daily_writes,
                 "batchRows": batch_rows, "batchBytes": batch_bytes,
                 "activationBlocked": True, "requiresFreshCatchUp": True}
    import_id = digest(encoded(plan_core))
    plan = {**plan_core, "importId": import_id}
    output = local_path(output_root / import_id)
    artifacts["import-plan.json"] = encoded(plan)
    if input_hashes != {name: digest(path.read_bytes()) for name, path in input_paths.items()}:
        raise ValueError("The verified production inputs changed during preparation.")
    if output.exists() and any(path.is_symlink() for path in output.rglob("*")):
        raise ValueError("The immutable production package cannot contain linked files or directories.")
    existing = ({p.relative_to(output).as_posix() for p in output.rglob("*") if p.is_file()}
                if output.exists() else set())
    if existing - set(artifacts):
        raise ValueError("The immutable production package has undeclared files.")
    for name, raw in artifacts.items():
        write_immutable(output / name, raw)
    summary = {"output": str(output), "import_id": import_id, "release_id": new_id,
               "source_version": source["sourceVersion"], "normalized_rows": sum(counts[table] for table in TABLES),
               "snapshot_rows": counts["wta_snapshots"], "batches": len(batches), "daily_allowances": len(groups),
               "estimated_writes": sum(batch["estimatedWrites"] for batch in batches),
               "daily_write_allowance": daily_writes, "activation_blocked": True,
               "requires_fresh_catch_up": True, "published": False}
    (LOCAL / "production-import-latest.json").write_bytes(encoded(summary))
    return summary


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--release", type=Path)
    parser.add_argument("--ranking-reference", type=Path, default=LOCAL / "ranking-production-reference.json")
    parser.add_argument("--daily-writes", type=int, default=60000)
    args = parser.parse_args()
    release = args.release or Path(read_json(LOCAL / "step5-latest.json")["output"])
    print(json.dumps(prepare(release, args.ranking_reference, daily_writes=args.daily_writes), indent=2))


if __name__ == "__main__":
    main()
