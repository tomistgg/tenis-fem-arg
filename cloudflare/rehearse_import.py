"""Build and reconcile an isolated WTARG baseline; never connects to Cloudflare or providers."""

from __future__ import annotations

import argparse
import base64
import csv
import hashlib
import json
import shutil
import sqlite3
import subprocess
from contextlib import closing
from itertools import zip_longest
from pathlib import Path

from canonical_data import MATCH_SOURCES, RANKING_FILENAMES, PlayerIdentityIndex, source_match_key
from cloudflare.assess_import import ROOT, fingerprints, insert, json_text, populate_core, read_json, save_report
from time_utils import utc_now

LOCAL = ROOT / "cloudflare" / ".local"
BACKEND = ROOT / "cloudflare" / "worker"
TABLE_ORDER = (
    "wtarg_players", "wtarg_player_ids", "wtarg_player_aliases", "wtarg_tournaments",
    "wtarg_tournament_sources", "wtarg_ranking_weeks", "wtarg_rankings", "wtarg_matches",
    "wtarg_match_participants", "wtarg_entry_lists", "wtarg_entries", "wtarg_entry_changes",
    "wtarg_draws", "wtarg_player_wtn", "wtarg_draw_wtn", "wtarg_tournament_metrics",
    "wtarg_calendar_changes", "wtarg_jobs", "wtarg_source_state", "wta_snapshots",
)
MAX_PAYLOAD = 1_900_000
BATCH_ROWS = 250
BATCH_BYTES = 1_000_000


class RehearsalInterrupted(RuntimeError):
    """A deliberate stop after a durable batch; rerun to resume."""


def sha(value: bytes) -> str:
    return hashlib.sha256(value).hexdigest()


def local_path(path: Path) -> Path:
    path = path.resolve()
    if not path.is_relative_to(LOCAL.resolve()) or path == LOCAL.resolve():
        raise ValueError("Rehearsal artifacts must remain below cloudflare/.local.")
    return path


def freeze_sources(source_dir: Path, *, destination: Path | None = None) -> Path:
    source_dir = source_dir.resolve()
    before = fingerprints(source_dir)
    source_hash = sha(json_text(before).encode("utf-8"))
    base = local_path(destination or LOCAL / "step3-sources" / source_hash)
    target = base / "data"
    target.mkdir(parents=True, exist_ok=True)
    for item in before:
        destination = target / item["name"]
        if not destination.exists():
            shutil.copy2(source_dir / item["name"], destination)
    if fingerprints(target) != before or fingerprints(source_dir) != before:
        raise ValueError("Source data changed during snapshot creation; no import is accepted.")
    manifest_path = base / "manifest.json"
    if not manifest_path.exists():
        revision = subprocess.run(["git", "rev-parse", "HEAD"], cwd=ROOT, capture_output=True,
                                  text=True, check=True).stdout.strip()
        save_report({"frozen_at": utc_now().isoformat(), "source_sha256": source_hash,
                     "source_git_head": revision, "sources": before}, manifest_path, source_dir)
    else:
        manifest = read_json(manifest_path)
        if manifest["sources"] != before or manifest["source_sha256"] != source_hash:
            raise ValueError("Existing immutable snapshot manifest does not match its sources.")
    return base


def contracts() -> dict[str, str]:
    paths = [ROOT / "cloudflare" / name for name in (
        "schema.sql", "import-map.json", "rehearse_import.py", "assess_import.py",
        "import_catalog.py", "import_operational.py", "import_rankings.py", "verify_import_views.py",
    )]
    paths += sorted(ROOT.glob("*.py"))
    paths += [path for path in sorted((ROOT / "web").rglob("*")) if path.is_file()]
    paths += [ROOT / name for name in ("requirements.lock", "pyproject.toml")]
    paths += [BACKEND / "shared-schema.sql", BACKEND / "schema.sql"]
    return {str(path.relative_to(ROOT.parent)): sha(path.read_bytes()) for path in paths}


def snapshot_row(kind: str, scope: str, payload: object, stamp: str) -> dict:
    encoded = json_text(payload)
    if len(encoded.encode("utf-8")) > MAX_PAYLOAD:
        raise ValueError(f"Oversized snapshot payload: {kind}/{scope}")
    return {"kind": kind, "scope": scope, "payload_json": encoded, "fetched_at": stamp, "expires_at": None}


def source_snapshots(data_dir: Path, import_id: str, stamp: str, ranking: dict) -> list[dict]:
    """Raw small inputs plus order indexes; large CSV contents use normalized rows/archives."""
    result = []
    for item in fingerprints(data_dir):
        name = item["name"]
        descriptor = dict(item)
        if name in RANKING_FILENAMES:
            descriptor.update(kind="rankings", **ranking["csv_sources"][name])
        elif name in MATCH_SOURCES:
            source = MATCH_SOURCES[name]
            with (data_dir / name).open(encoding="utf-8-sig", newline="") as handle:
                reader = csv.DictReader(handle)
                fields = reader.fieldnames
                keys = [source_match_key(row, source) for row in reader]
            chunks = [keys[start:start + BATCH_ROWS] for start in range(0, len(keys), BATCH_ROWS)]
            for index, chunk in enumerate(chunks):
                result.append(snapshot_row("wtarg:source_order", f"{import_id}:{name}:{index}", chunk, stamp))
            descriptor.update(kind="matches", source=source, fields=fields, parts=len(chunks), rows=len(keys))
        else:
            raw = (data_dir / name).read_bytes()
            chunks = [raw[start:start + 65536] for start in range(0, len(raw), 65536)]
            for index, chunk in enumerate(chunks):
                result.append(snapshot_row("wtarg:source_bytes", f"{import_id}:{name}:{index}",
                                           {"base64": base64.b64encode(chunk).decode("ascii")}, stamp))
            descriptor.update(kind="bytes", parts=len(chunks))
        result.append(snapshot_row("wtarg:source_file", f"{import_id}:{name}", descriptor, stamp))
    for start in range(0, len(ranking["archive_index"]), BATCH_ROWS):
        result.append(snapshot_row("wtarg:ranking_index", f"{import_id}:{start // BATCH_ROWS}",
                                   ranking["archive_index"][start:start + BATCH_ROWS], stamp))
    return result


def prepare_records(data_dir: Path, output: Path, import_id: str, stamp: str, recent_weeks: int,
                    *, calendar_positions: dict[str, int] | None = None, catalog_row_keys: dict | None = None) -> dict:
    from cloudflare.import_catalog import ImportCatalog
    from cloudflare.import_operational import normalize_operational
    from cloudflare.import_rankings import prepare_rankings

    raw_players = read_json(data_dir / "player_aliases_wta_itf.json")
    identities = PlayerIdentityIndex(raw_players)
    tables = {name: [] for name in TABLE_ORDER}
    with closing(sqlite3.connect(":memory:")) as core:
        core.row_factory = sqlite3.Row
        core.execute("PRAGMA foreign_keys = ON")
        core.executescript((ROOT / "cloudflare/schema.sql").read_text(encoding="utf-8"))
        history = populate_core(core, identities, raw_players, data_dir, stamp)
        for table in TABLE_ORDER:
            if table != "wta_snapshots":
                tables[table] = [dict(row) for row in core.execute(f'SELECT * FROM "{table}"')]
    catalog = ImportCatalog(identities, stamp, tables["wtarg_tournaments"]).load(
        data_dir, calendar_positions, catalog_row_keys,
    )
    operational = normalize_operational(data_dir, identities, catalog.event_key, stamp)
    ranking = prepare_rankings(data_dir, identities, output, stamp, recent_weeks=recent_weeks)
    for group in (catalog.tables, operational["tables"], ranking["tables"]):
        for name, rows in group.items():
            if name not in tables:
                raise ValueError(f"Unexpected normalization table: {name}")
            if name == "wtarg_tournaments":
                tables[name] = rows
            else:
                tables[name].extend(rows)
    tables["wta_snapshots"] = source_snapshots(data_dir, import_id, stamp, ranking)
    return {"tables": tables, "ranking": ranking,
            "counts": {"history": history, "catalog": dict(catalog.counts),
                       "operational": operational["counts"], "rankings": ranking["counts"]},
            "warnings": [*catalog.warnings, *operational["warnings"], *ranking["warnings"]]}


def schema_keys(db: sqlite3.Connection, table: str) -> list[str]:
    fields = db.execute(f'PRAGMA table_info("{table}")').fetchall()
    return [field[1] for field in sorted(fields, key=lambda field: field[5]) if field[5]]


def batches(db: sqlite3.Connection, table: str, records: list[dict]):
    keys = schema_keys(db, table)
    ordered = sorted(records, key=lambda row: json_text([row[key] for key in keys]))
    seen, batch, size = set(), [], 0
    for row in ordered:
        key = tuple(row[column] for column in keys)
        if key in seen:
            raise ValueError(f"Duplicate normalized key in {table}: {key}")
        seen.add(key)
        for column, value in row.items():
            if column.endswith("_json") and len(value.encode("utf-8")) > MAX_PAYLOAD:
                raise ValueError(f"Oversized normalized JSON in {table}: {key}")
        length = len(json_text(row).encode("utf-8"))
        if batch and (len(batch) >= BATCH_ROWS or size + length > BATCH_BYTES):
            yield batch
            batch, size = [], 0
        batch.append(row)
        size += length
    if batch:
        yield batch


def apply_batch(db: sqlite3.Connection, import_id: str, sequence: int, table: str,
                records: list[dict], stamp: str) -> bool:
    if table not in TABLE_ORDER:
        raise ValueError("Only explicit WTARG import destinations are allowed.")
    summary = {"table": table, "rows": len(records), "sha256": sha(json_text(records).encode("utf-8"))}
    scope = f"{import_id}:{sequence}"
    saved = db.execute("SELECT payload_json FROM wta_snapshots WHERE kind='wtarg:import_batch' AND scope=?",
                       (scope,)).fetchone()
    if saved:
        if json.loads(saved[0]) != summary:
            raise ValueError("Completed import batch has different content; refusing to resume.")
        return False
    with db:
        for row in records:
            insert(db, table, row)
        insert(db, "wta_snapshots", snapshot_row("wtarg:import_batch", scope, summary, stamp))
    return True


def existing_data(db: sqlite3.Connection) -> dict:
    result = {}
    for name in ("wta_players", "wta_titles", "wta_refresh_state", "entry_list_state",
                 "entry_ranking_cache", "entry_legacy_history"):
        result[name] = sorted(db.execute(f'SELECT * FROM "{name}"').fetchall(), key=repr)
    result["wta_snapshots"] = db.execute(
        "SELECT * FROM wta_snapshots WHERE kind NOT LIKE 'wtarg:%' ORDER BY kind,scope",
    ).fetchall()
    return result


def initialize(db: sqlite3.Connection) -> None:
    db.execute("PRAGMA foreign_keys = ON")
    db.executescript((BACKEND / "shared-schema.sql").read_text(encoding="utf-8"))
    db.executescript((BACKEND / "schema.sql").read_text(encoding="utf-8"))
    db.executescript((ROOT / "cloudflare/schema.sql").read_text(encoding="utf-8"))
    if db.execute("SELECT count(*) FROM wta_snapshots").fetchone()[0] == 0:
        insert(db, "wta_snapshots", snapshot_row("calendar", "global", {"sentinel": "haute_cadence"},
                                               "2026-01-01T00:00:00+00:00"))
        db.execute("UPDATE entry_list_state SET snapshot=? WHERE id=1", ('{"sentinel":"tracker"}',))
        db.commit()


def verify_tables(db: sqlite3.Connection, tables: dict) -> dict:
    counts = {}
    for name, records in tables.items():
        keys = schema_keys(db, name)
        expected = {tuple(row[key] for key in keys): row for row in records}
        query = f'SELECT * FROM "{name}"'
        if name == "wta_snapshots":
            query += (" WHERE kind IN ('wtarg:source_file','wtarg:source_bytes',"
                      "'wtarg:source_order','wtarg:ranking_index')")
        cursor = db.execute(query)
        columns = [item[0] for item in cursor.description]
        count = 0
        for values in cursor:
            actual = dict(zip(columns, values, strict=True))
            key = tuple(actual[column] for column in keys)
            wanted = expected.get(key)
            if wanted is None or any(actual[column] != value for column, value in wanted.items()):
                raise ValueError(f"Stored normalization mismatch in {name}: {key}")
            count += 1
        if count != len(records):
            raise ValueError(f"Imported row count mismatch in {name}: {count} != {len(records)}")
        counts[name] = count
    if db.execute("PRAGMA foreign_key_check").fetchall():
        raise ValueError("Imported database contains foreign-key violations.")
    if db.execute("PRAGMA quick_check").fetchall() != [("ok",)]:
        raise ValueError("Imported database failed SQLite integrity check.")
    return counts


def get_snapshot(db: sqlite3.Connection, kind: str, scope: str):
    row = db.execute("SELECT payload_json FROM wta_snapshots WHERE kind=? AND scope=?", (kind, scope)).fetchone()
    if row is None:
        raise ValueError(f"Missing imported snapshot: {kind}/{scope}")
    return json.loads(row[0])


def restore_sources(db: sqlite3.Connection, import_id: str, output: Path, descriptors: list[dict]) -> Path:
    target = local_path(output / "restored-data")
    target.mkdir(parents=True, exist_ok=True)
    for item in descriptors:
        name = item["name"]
        if Path(name).name != name:
            raise ValueError("Unsafe source filename in import descriptor.")
        scope = f"{import_id}:{name}"
        descriptor = get_snapshot(db, "wtarg:source_file", scope)
        path = target / name
        if descriptor["kind"] == "bytes":
            body = b"".join(base64.b64decode(get_snapshot(db, "wtarg:source_bytes", f"{scope}:{index}")["base64"],
                                           validate=True) for index in range(descriptor["parts"]))
            if sha(body) != item["sha256"]:
                raise ValueError(f"Imported source bytes failed checksum: {name}")
            path.write_bytes(body)
            continue
        with path.open("w", encoding="utf-8", newline="") as handle:
            writer = csv.DictWriter(handle, fieldnames=descriptor["fields"], lineterminator="\n")
            writer.writeheader()
            if descriptor["kind"] == "matches":
                for index in range(descriptor["parts"]):
                    for key in get_snapshot(db, "wtarg:source_order", f"{scope}:{index}"):
                        row = db.execute("SELECT payload_json FROM wtarg_matches WHERE source=? AND source_match_key=?",
                                         (descriptor["source"], key)).fetchone()
                        if row is None:
                            raise ValueError(f"Missing source-keyed match during restoration: {name}/{key}")
                        writer.writerow(json.loads(row[0]))
            else:
                for week in descriptor["weeks"]:
                    meta = db.execute("SELECT archive_path,content_hash FROM wtarg_ranking_weeks "
                                      "WHERE series='wta_singles' AND week_date=?", (week,)).fetchone()
                    from cloudflare.import_rankings import ARCHIVE_PREFIX, ranking_archive_reference

                    relative = meta[0]
                    if relative.startswith(ARCHIVE_PREFIX):
                        if relative != ranking_archive_reference(week, meta[1]):
                            raise ValueError("Invalid immutable ranking archive reference.")
                        relative = f"rankings/{week}-{meta[1]}.json"
                    archive = (output / relative).resolve()
                    if not archive.is_relative_to(output.resolve()):
                        raise ValueError("Unsafe ranking archive reference.")
                    raw = archive.read_bytes()
                    if sha(raw) != meta[1]:
                        raise ValueError(f"Ranking archive failed checksum: {week}")
                    payload = json.loads(raw)
                    for position, row in enumerate(payload["rows"]):
                        fields = dict(zip(payload["fields"], row, strict=True))
                        fields["week_date"] = week
                        values = {key: "" if value is None else str(value) for key, value in fields.items()}
                        values.update(payload.get("raw_overrides", {}).get(str(position), {}))
                        writer.writerow(values)
    return target


def compare_sources(original: Path, restored: Path) -> list[dict]:
    results = []
    for source in fingerprints(original):
        name = source["name"]
        left, right = original / name, restored / name
        exact = left.read_bytes() == right.read_bytes()
        if name in RANKING_FILENAMES or name in MATCH_SOURCES:
            with left.open(encoding="utf-8-sig", newline="") as source_file, right.open(
                encoding="utf-8-sig", newline="",
            ) as target_file:
                for number, (a, b) in enumerate(zip_longest(csv.reader(source_file), csv.reader(target_file)), 1):
                    if a != b:
                        raise ValueError(f"Restored CSV differs at {name}:{number}")
        elif not exact:
            raise ValueError(f"Restored raw source differs: {name}")
        results.append({"name": name, "byte_exact": exact, "content_and_order_equal": True})
    if {path.name for path in restored.iterdir() if path.is_file()} != {row["name"] for row in results}:
        raise ValueError("Restored source inventory differs from its baseline.")
    return results


def publish(db: sqlite3.Connection, manifest: dict, stamp: str) -> None:
    if not manifest.get("verified"):
        raise ValueError("An unverified baseline cannot be published.")
    row = snapshot_row("wtarg:manifest", "global", manifest, stamp)
    with db:
        db.execute("INSERT INTO wta_snapshots(kind,scope,payload_json,fetched_at,expires_at) VALUES(?,?,?,?,?) "
                   "ON CONFLICT(kind,scope) DO UPDATE SET payload_json=excluded.payload_json, "
                   "fetched_at=excluded.fetched_at,expires_at=excluded.expires_at", tuple(row.values()))


def verify_release(report: dict) -> dict:
    """Re-render restored inputs and exercise publication/rollback only in this local database."""
    from cloudflare.verify_import_views import verify_views

    output = local_path(Path(report["output"]))
    if not report.get("verified") or contracts() != report["contracts"]:
        raise ValueError("The baseline must be reconciled against the unchanged import contract first.")
    views = verify_views(Path(report["source_snapshot"]) / "data", Path(report["restored_data"]),
                         output / "view-renders", report["frozen_at"])
    save_report(views, output / "views.json", Path(report["source_snapshot"]) / "data")
    if not views["success"]:
        raise ValueError(f"Restored website output differs; inspect {output / 'views.json'}")
    source_manifest = read_json(Path(report["source_snapshot"]) / "manifest.json")
    if contracts() != report["contracts"]:
        raise ValueError("The import contract changed during view verification; publication is refused.")
    if fingerprints(Path(report["source_snapshot"]) / "data") != source_manifest["sources"]:
        raise ValueError("The frozen source snapshot changed during view verification; publication is refused.")
    if sha(json_text(source_manifest["sources"]).encode("utf-8")) != report["source_sha256"]:
        raise ValueError("The snapshot identity changed during view verification; publication is refused.")
    manifest = {"verified": True, "import_id": report["import_id"], "status": "accepted",
                "source_sha256": report["source_sha256"], "archive_index": "ranking-index.json",
                "view_report_sha256": sha(json_text(views).encode("utf-8"))}
    with closing(sqlite3.connect(output / "baseline.sqlite")) as db:
        initialize(db)
        shared = existing_data(db)
        prior = db.execute("SELECT * FROM wta_snapshots WHERE kind='wtarg:manifest' AND scope='global'").fetchone()
        try:
            for _ in range(2):
                publish(db, manifest, report["frozen_at"])
                if get_snapshot(db, "wtarg:manifest", "global") != manifest:
                    raise ValueError("Local publication did not select the accepted baseline.")
                with db:
                    db.execute("DELETE FROM wta_snapshots WHERE kind='wtarg:manifest' AND scope='global'")
                    if prior is not None:
                        db.execute("INSERT INTO wta_snapshots VALUES (?,?,?,?,?)", prior)
                actual = db.execute("SELECT * FROM wta_snapshots WHERE kind='wtarg:manifest' AND scope='global'")
                if actual.fetchone() != prior:
                    raise ValueError("Local rollback did not restore its previous publication pointer.")
        finally:
            with db:
                db.execute("DELETE FROM wta_snapshots WHERE kind='wtarg:manifest' AND scope='global'")
                if prior is not None:
                    db.execute("INSERT INTO wta_snapshots VALUES (?,?,?,?,?)", prior)
        if existing_data(db) != shared:
            raise ValueError("Publication/rollback changed another application's records.")
        data_rows, modeled_indexes = 0, 0
        for table in TABLE_ORDER:
            query = f'SELECT count(*) FROM "{table}"'
            if table == "wta_snapshots":
                query += " WHERE kind LIKE 'wtarg:%'"
            rows = db.execute(query).fetchone()[0]
            sql = db.execute("SELECT sql FROM sqlite_schema WHERE name=?", (table,)).fetchone()[0]
            indexes = db.execute(f'PRAGMA index_list("{table}")').fetchall()
            extra = sum(not (index[3] == "pk" and "WITHOUT ROWID" in sql.upper()) for index in indexes)
            data_rows += rows
            modeled_indexes += rows * extra
        report["write_budget"] = {
            "rows_including_import_journal": data_rows, "modeled_additional_index_entries": modeled_indexes,
            "model_with_indexes": data_rows + modeled_indexes, "daily_reserve_assumption": 60000,
            "modeled_daily_allowances": (data_rows + modeled_indexes + 59999) // 60000,
            "note": "Local planning model, not D1 billing; excludes existing-site usage, retries and remote staging.",
        }
        report["sqlite_bytes"] = (db.execute("PRAGMA page_count").fetchone()[0] *
                                  db.execute("PRAGMA page_size").fetchone()[0])
    report.update(publication_and_rollback_rehearsed=True, views_verified=True,
                  generated_files=views["baseline_files"], published=False)
    save_report(report, output / "reconciliation.json", Path(report["source_snapshot"]) / "data")
    return report


def rehearse(snapshot: Path, recent_weeks: int = 8, stop_after_batches: int | None = None) -> dict:
    snapshot = local_path(snapshot)
    source_manifest = read_json(snapshot / "manifest.json")
    data = snapshot / "data"
    if fingerprints(data) != source_manifest["sources"]:
        raise ValueError("Immutable source snapshot no longer matches its manifest.")
    if sha(json_text(source_manifest["sources"]).encode("utf-8")) != source_manifest["source_sha256"]:
        raise ValueError("The source snapshot content identity does not match its manifest.")
    from cloudflare.source_checkpoint import inventory_names

    active = set(read_json(ROOT / "cloudflare/import-map.json")["sources"])
    names = {item["name"] for item in source_manifest["sources"]}
    if all(names != inventory_names(version, active=active) for version in (1, 2, 3)):
        raise ValueError("The complete current source inventory must have an explicit import mapping.")
    contract_hashes = contracts()
    identity = {"source_sha256": source_manifest["source_sha256"], "contracts": contract_hashes,
                "recent_weeks": recent_weeks, "version": 1}
    import_id = sha(json_text(identity).encode("utf-8"))
    output = local_path(LOCAL / "step3-imports" / import_id)
    output.mkdir(parents=True, exist_ok=True)
    stamp = source_manifest["frozen_at"]
    prepared = prepare_records(data, output, import_id, stamp, recent_weeks)
    if contracts() != contract_hashes:
        raise ValueError("Import code/schema changed while preparing records; retry with stable contracts.")
    save_report({**identity, "import_id": import_id, "source_revision": source_manifest["source_git_head"],
                 "source_manifest": str(snapshot / "manifest.json"), "counts": prepared["counts"]},
                output / "import-manifest.json", data)
    with closing(sqlite3.connect(output / "baseline.sqlite")) as db:
        initialize(db)
        shared_before = existing_data(db)
        sequence, inserted_batches, skipped_batches = 0, 0, 0
        for table in TABLE_ORDER:
            for batch in batches(db, table, prepared["tables"][table]):
                sequence += 1
                if apply_batch(db, import_id, sequence, table, batch, stamp):
                    inserted_batches += 1
                else:
                    skipped_batches += 1
                if stop_after_batches is not None and inserted_batches >= stop_after_batches:
                    raise RehearsalInterrupted(f"Stopped after {inserted_batches} committed batches; "
                                              f"the baseline is unpublished at {output}.")
        counts = verify_tables(db, prepared["tables"])
        if shared_before != existing_data(db):
            raise ValueError("The rehearsal modified existing shared application records.")
        restored = restore_sources(db, import_id, output, source_manifest["sources"])
        comparisons = compare_sources(data, restored)
        pages = db.execute("PRAGMA page_count").fetchone()[0]
        page_size = db.execute("PRAGMA page_size").fetchone()[0]
        report = {"import_id": import_id, "scope": "Local baseline only; no remote database or provider requests",
                  "source_sha256": source_manifest["source_sha256"],
                  "source_revision": source_manifest["source_git_head"],
                  "contracts": contract_hashes, "counts": prepared["counts"], "tables": counts,
                  "sqlite_bytes": pages * page_size, "source_comparisons": comparisons,
                  "archive_files": len(prepared["ranking"]["archive_index"]),
                  "archive_bytes": sum(item["bytes"] for item in prepared["ranking"]["archive_index"]),
                  "inserted_batches": inserted_batches, "skipped_batches": skipped_batches,
                  "shared_records_preserved": True, "warnings": prepared["warnings"],
                  "restored_data": str(restored), "source_snapshot": str(snapshot), "output": str(output),
                  "frozen_at": stamp, "verified": True, "published": False}
        save_report(report, output / "reconciliation.json", data)
    if fingerprints(data) != source_manifest["sources"] or contracts() != contract_hashes:
        raise ValueError("The import contract or immutable snapshot changed during reconciliation.")
    save_report({"output": str(output), "import_id": import_id}, LOCAL / "step3-latest.json", data)
    return report


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--snapshot", type=Path)
    parser.add_argument("--recent-weeks", type=int, default=8)
    parser.add_argument("--stop-after-batches", type=int)
    parser.add_argument("--verify-views", action="store_true")
    args = parser.parse_args()
    if args.recent_weeks < 1 or args.stop_after_batches is not None and args.stop_after_batches < 1:
        parser.error("Week and interruption limits must be positive.")
    snapshot = args.snapshot or freeze_sources(ROOT / "data")
    try:
        report = rehearse(snapshot, args.recent_weeks, args.stop_after_batches)
    except RehearsalInterrupted as error:
        parser.exit(2, str(error) + "\n")
    if args.verify_views:
        report = verify_release(report)
    print(f"Verified {sum(report['tables'].values()):,} imported data rows, "
          f"{report['archive_files']:,} ranking archives, {report['sqlite_bytes']:,} local SQLite bytes.")
    print(f"Batches inserted: {report['inserted_batches']}; already complete: {report['skipped_batches']}.")
    print(f"Unpublished local baseline: {report['output']}")


if __name__ == "__main__":
    main()
