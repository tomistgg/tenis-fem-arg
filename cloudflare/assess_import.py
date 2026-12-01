"""Measure a local WTARG import without changing sources or contacting Cloudflare."""

from __future__ import annotations

import argparse
import csv
import hashlib
import json
import math
import sqlite3
import tempfile
from collections import Counter
from datetime import UTC, date, datetime
from pathlib import Path

from canonical_data import (
    MATCH_SOURCES,
    RANKING_FILENAMES,
    PlayerIdentityIndex,
    canonical_match,
    canonical_tournament,
    normalized_name,
)
from time_utils import utc_now

ROOT = Path(__file__).resolve().parents[1]
ARCHIVE_FIELDS = ["id", "rank", "points", "player", "country", "dob"]
DEFAULT_RECENT_WEEKS = 8
QUOTA_ASSUMPTIONS = {
    "checked_on": "2026-11-13",
    "d1_free_daily_rows_written": 100000,
    "d1_free_database_bytes": 500000000,
    "d1_max_row_bytes": 2000000,
    "static_asset_max_bytes": 25 * 1024 * 1024,
    "static_asset_free_max_files": 20000,
    "references": [
        "https://developers.cloudflare.com/d1/platform/pricing/",
        "https://developers.cloudflare.com/d1/platform/limits/",
        "https://developers.cloudflare.com/workers/platform/limits/",
    ],
    "note": "Offline assumptions, not account usage or a live quote. Recheck before a remote import.",
}


def json_text(value: object) -> str:
    return json.dumps(value, ensure_ascii=False, separators=(",", ":"), allow_nan=False)


def read_json(path: Path):
    return json.loads(path.read_text(encoding="utf-8-sig"))


def fingerprints(directory: Path) -> list[dict]:
    result = []
    for path in sorted(directory.iterdir()):
        if path.is_file():
            with path.open("rb") as handle:
                digest = hashlib.file_digest(handle, "sha256").hexdigest()
            result.append({"name": path.name, "bytes": path.stat().st_size, "sha256": digest})
    return result


def inventory(directory: Path, manifest: dict, sources: list[dict]) -> tuple[list[dict], list[str]]:
    mapping = manifest["sources"]
    known = {**manifest.get("retired_sources", {}), **mapping}
    names = {source["name"] for source in sources}
    findings = [f"Mapped source is missing: {name}" for name in sorted(set(mapping) - names)]
    result = []
    for source in sources:
        path = directory / source["name"]
        item = {**source, "mapping": known.get(path.name)}
        if item["mapping"] is None:
            findings.append(f"Source needs an import mapping: {path.name}")
        if path.suffix == ".csv":
            with path.open(encoding="utf-8-sig", newline="") as handle:
                reader = csv.reader(handle)
                item.update(kind="csv", fields=next(reader), rows=sum(1 for _ in reader))
        elif path.suffix == ".json":
            payload = read_json(path)
            item.update(kind="json", container=type(payload).__name__)
            if isinstance(payload, (list, dict)):
                item["top_level_items"] = len(payload)
            if isinstance(payload, dict):
                item["keys_sample"] = list(payload)[:12]
                item["nested_array_lengths"] = {
                    key: len(value) for key, value in payload.items() if isinstance(value, list)
                }
        else:
            item["kind"] = "opaque"
        result.append(item)
    return result, findings


def ranking_weeks(directory: Path, identities: PlayerIdentityIndex):
    """Yield complete source weeks; reject collisions instead of merging identities."""
    previous = ""
    rows = []
    ids, players = set(), set()
    for filename in RANKING_FILENAMES:
        with (directory / filename).open(encoding="utf-8-sig", newline="") as handle:
            for row in csv.DictReader(handle):
                week = row["week_date"]
                if date.fromisoformat(week).isoformat() != week or week < previous:
                    raise ValueError(f"Invalid or unordered ranking date in {filename}: {week}")
                if week != previous:
                    if rows:
                        yield previous, rows
                    rows, ids, players = [], set(), set()
                    previous = week
                identifier = row["id"]
                player = identities.by_wta_id.get(identifier)
                if player is None:
                    raise ValueError(f"Ranking WTA ID has no canonical identity: {identifier}")
                if identifier in ids or player.player_key in players:
                    raise ValueError(f"Repeated ranking identity in {week}: {identifier}")
                rank = int(row["rank"])
                points = int(row["points"]) if row["points"].strip() else None
                if rank <= 0 or points is not None and points < 0:
                    raise ValueError(f"Invalid ranking values in {week}: {identifier}")
                ids.add(identifier)
                players.add(player.player_key)
                rows.append([identifier, rank, points, row["player"], row["country"], row["dob"], player.player_key])
    if rows:
        yield previous, rows
    else:
        raise ValueError("No ranking rows were found.")


def ranking_summary(directory: Path, identities: PlayerIdentityIndex) -> dict:
    catalog = []
    players = set()
    missing_points = arg_rows = 0
    for week, rows in ranking_weeks(directory, identities):
        payload = {"schema_version": 1, "series": "wta_singles", "week_date": week,
                   "fields": ARCHIVE_FIELDS, "rows": [row[:6] for row in rows]}
        body = json_text(payload).encode("utf-8")
        catalog.append({"week_date": week, "rows": len(rows), "bytes": len(body),
                        "sha256": hashlib.sha256(body).hexdigest()})
        players.update(row[0] for row in rows)
        missing_points += sum(row[2] is None for row in rows)
        arg_rows += sum(row[4] == "ARG" for row in rows)
    return {
        "rows": sum(week["rows"] for week in catalog), "weeks": len(catalog), "wta_ids": len(players),
        "first_week": catalog[0]["week_date"], "latest_week": catalog[-1]["week_date"],
        "missing_points_preserved_as_null": missing_points, "arg_rows": arg_rows,
        "archive": {"format": "UTF-8 compact JSON; one object per published week; original labels retained",
                    "fields": ARCHIVE_FIELDS, "files": len(catalog),
                    "total_bytes": sum(week["bytes"] for week in catalog),
                    "largest_bytes": max(week["bytes"] for week in catalog), "catalog": catalog},
    }


def insert(db: sqlite3.Connection, table: str, values: dict) -> None:
    columns = ",".join(values)
    placeholders = ",".join("?" for _ in values)
    db.execute(f"INSERT INTO {table} ({columns}) VALUES ({placeholders})", tuple(values.values()))


def populate_core(db: sqlite3.Connection, identities: PlayerIdentityIndex, raw_players: list,
                  directory: Path, stamp: str) -> dict:
    counts = Counter()
    for record, raw in zip(identities.records, raw_players, strict=True):
        insert(db, "wtarg_players", {"player_key": record.player_key, "display_name": record.display_name,
               "name_key": normalized_name(record.display_name), "presentation_name": record.presentation_name,
               "country": record.country, "dob": record.dob or None, "profile_json": json_text(raw),
               "updated_at": stamp})
        for source in ("wta", "itf", "bjkc"):
            source_ids = record.source_ids(source)
            for position, identifier in enumerate(source_ids):
                insert(db, "wtarg_player_ids", {"source": source, "source_id": identifier,
                       "player_key": record.player_key, "is_primary": int(position == 0),
                       "source_name": getattr(record, source + "_name"), "updated_at": stamp})
        for alias in record.names():
            insert(db, "wtarg_player_aliases", {"player_key": record.player_key, "alias": alias,
                   "normalized_alias": normalized_name(alias)})
    tournaments = set()
    for filename, source in MATCH_SOURCES.items():
        with (directory / filename).open(encoding="utf-8-sig", newline="") as handle:
            for row in csv.DictReader(handle):
                match = canonical_match(row, source, identities)
                if match.tournament_key not in tournaments:
                    event = canonical_tournament(row, source)
                    insert(db, "wtarg_tournaments", {"tournament_key": event.tournament_key, "source": source,
                           "source_id": event.source_id or None, "season": event.season or None, "name": event.name,
                           "category": row.get("tournamentCategory", ""), "surface": row.get("surface", ""),
                           "country": row.get("tournamentCountry", ""), "updated_at": stamp})
                    tournaments.add(match.tournament_key)
                draw = row.get("draw", "").upper()
                doubles = draw in {"D", "MDD", "QD", "QDD"} or any(
                    " / " in row.get(side + "Name", "") for side in ("winner", "loser")
                )
                if doubles:
                    draw_code = "QD" if draw.startswith("Q") else "MDD"
                else:
                    draw_code = "QS" if draw.startswith("Q") else "MDS"
                insert(db, "wtarg_matches", {"source": source, "source_match_key": match.source_match_key,
                       "tournament_key": match.tournament_key, "played_on": match.date or None,
                       "draw_code": draw_code, "discipline": "D" if doubles else "S",
                       "round_name": row.get("roundName", ""), "winner_side": 0,
                       "score_text": row.get("result", ""), "payload_json": json_text(row), "updated_at": stamp})
                counts[filename] += 1
                counts["doubles"] += doubles
                for side, label in enumerate(("winner", "loser")):
                    name = row.get(label + "Name", "")
                    raw_id = row.get(label + "Id", "")
                    names = name.split(" / ") if doubles and " / " in name else [name]
                    for position, part in enumerate(names, 1):
                        if doubles:
                            player = identities.by_unique_name.get(normalized_name(part)) if len(names) == 2 else None
                        else:
                            key = match.winner_key if side == 0 else match.loser_key
                            player = identities.by_key.get(key)
                        insert(db, "wtarg_match_participants", {"source": source,
                               "source_match_key": match.source_match_key, "side": side, "position": position,
                               "player_key": player.player_key if player else None,
                               "source_player_id": None if doubles else raw_id or None, "name": part,
                               "country": row.get(label + "Country", ""),
                               "payload_json": json_text({"source_side_id": raw_id, "source_side_name": name})})
                        counts["unresolved_participants"] += player is None
    return dict(counts)


def source_reconciliation(directory: Path, identities: PlayerIdentityIndex) -> dict:
    entries = read_json(directory / "entry_lists_cache.json")
    fields = entries.get("fields", [])
    totals = Counter()
    for key, value in entries.items():
        if key == "fields":
            continue
        source = "wta" if key.startswith("https://www.wtatennis.com/") else "itf"
        sections = value.items() if isinstance(value, dict) else [("legacy", value)]
        for section, rows in sections:
            if section not in {"MAIN", "QUAL", "ALT", "legacy"} or not isinstance(rows, list):
                continue
            for raw in rows:
                row = raw if isinstance(raw, dict) else dict(zip(fields, raw, strict=False))
                totals["entry_rows"] += 1
                totals["entries_without_provider_id"] += not bool(row.get("player_id"))
                totals["unresolved_entry_rows"] += identities.resolve(
                    source, player_id=row.get("player_id"), name=row.get("name"),
                ) is None
    wtn = read_json(directory / "itf_wtn_cache.json")
    totals["wtn_records"] = len(wtn)
    totals["wtn_unknown_canonical_ids"] = sum(identifier not in identities.by_itf_id for identifier in wtn)
    totals["wtn_draw_observations"] = sum(len(record.get("main_draw_observations", {})) for record in wtn.values())
    totals["wtn_explicit_negative_observations"] = sum(bool(record.get("no_wtn_checked_at")) for record in wtn.values())
    withdrawals = read_json(directory / "entry_withdrawals.json")
    totals["withdrawal_editions"] = len(withdrawals)
    totals["withdrawal_records"] = sum(len(record.get("withdrawals", [])) for record in withdrawals.values())
    totals["withdrawal_last_seen_records"] = sum(len(record.get("last_seen", {})) for record in withdrawals.values())
    itf_rankings = read_json(directory / "itf_rankings_cache.json")
    totals["itf_ranking_weeks"] = len(itf_rankings)
    for rows in itf_rankings.values():
        for row in rows:
            totals["itf_ranking_rows"] += 1
            totals["unresolved_itf_ranking_names"] += identities.resolve("itf", name=row[0]) is None
    return dict(totals)


def measure_capacity(schema: str, directory: Path, identities: PlayerIdentityIndex, raw_players: list,
                     stamp: str, selected_weeks: set[str] | None, daily_budget: int) -> dict:
    with sqlite3.connect(":memory:") as db:
        db.execute("PRAGMA foreign_keys = ON")
        db.executescript(schema)
        history = populate_core(db, identities, raw_players, directory, stamp)
        for week, rows in ranking_weeks(directory, identities):
            if selected_weeks is not None and week not in selected_weeks:
                continue
            insert(db, "wtarg_ranking_weeks", {"series": "wta_singles", "week_date": week,
                   "status": "imported", "row_count": len(rows)})
            db.executemany(
                "INSERT INTO wtarg_rankings (series,week_date,row_key,player_key,source_player_id,rank,points,"
                "name,country,dob) VALUES ('wta_singles',?,?,?,?,?,?,?,?,?)",
                ((week, row[0], row[6], row[0], row[1], row[2], row[3], row[4], row[5] or None) for row in rows),
            )
        db.commit()
        violations = db.execute("PRAGMA foreign_key_check").fetchall()
        if violations:
            raise ValueError(f"Rehearsal contains foreign-key violations: {violations[:3]}")
        tables = {}
        index_upper = 0
        for table, sql in db.execute("SELECT name, sql FROM sqlite_schema WHERE type = 'table' ORDER BY name"):
            if not table.startswith("wtarg_"):
                raise ValueError(f"Draft schema unexpectedly creates a non-WTARG table: {table}")
            rows = db.execute(f'SELECT count(*) FROM "{table}"').fetchone()[0]
            indexes = db.execute(f'PRAGMA index_list("{table}")').fetchall()
            extra_indexes = sum(not (index[3] == "pk" and "WITHOUT ROWID" in sql.upper()) for index in indexes)
            tables[table] = {"rows": rows, "secondary_indexes": extra_indexes}
            index_upper += rows * extra_indexes
        data_rows = sum(table["rows"] for table in tables.values())
        return {
            "model": "Actual draft SQLite schema; canonical identity/history and selected WTA ranks only",
            "not_measured": ["Existing shared/Tracker data", "ITF rankings and operational/cache/curated rows",
                             "Publication staging/rollback copies", "D1 system overhead and actual account usage"],
            "tables": tables, "history": history,
            "bytes": db.execute("PRAGMA page_size").fetchone()[0] * db.execute("PRAGMA page_count").fetchone()[0],
            "data_rows": data_rows, "index_entry_upper_model": index_upper,
            "write_budget": {
                "daily_import_allowance": daily_budget,
                "minimum_data_row_writes": data_rows,
                "model_with_index_entries": data_rows + index_upper,
                "minimum_daily_allowances": math.ceil(data_rows / daily_budget),
                "minimum_full_free_daily_allowances": math.ceil(
                    data_rows / QUOTA_ASSUMPTIONS["d1_free_daily_rows_written"],
                ),
                "modeled_daily_allowances_with_indexes": math.ceil((data_rows + index_upper) / daily_budget),
                "note": "Sizing estimate, not a billing quote. Index/DDL accounting, retries and other apps add usage.",
            },
        }


def assess(data_dir: Path, schema_path: Path, mapping_path: Path, *, recent_weeks: int = DEFAULT_RECENT_WEEKS,
           daily_budget: int = 60000, now: datetime | None = None) -> dict:
    if recent_weeks <= 0 or not 0 < daily_budget <= QUOTA_ASSUMPTIONS["d1_free_daily_rows_written"]:
        raise ValueError("Recent weeks must be positive; the daily budget must fit the assumed Free allowance.")
    data_dir = data_dir.resolve()
    before = fingerprints(data_dir)
    schema = schema_path.read_text(encoding="utf-8-sig")
    mapping_text = mapping_path.read_text(encoding="utf-8-sig")
    manifest = json.loads(mapping_text)
    if manifest.get("schema_version") != 1 or not isinstance(manifest.get("sources"), dict):
        raise ValueError("Invalid source import mapping.")
    stamp = now or utc_now()
    if stamp.tzinfo is None or stamp.utcoffset() is None:
        raise ValueError("The assessment timestamp must include a timezone.")
    inventory_rows, findings = inventory(data_dir, manifest, before)
    raw_players = read_json(data_dir / "player_aliases_wta_itf.json")
    identities = PlayerIdentityIndex(raw_players)
    ranks = ranking_summary(data_dir, identities)
    selected = {week["week_date"] for week in ranks["archive"]["catalog"][-recent_weeks:]}
    report = {
        "schema_version": 1, "prepared_at": stamp.astimezone(UTC).isoformat(),
        "scope": "Offline Step 1 assessment. No provider fetching, remote imports or deployment.",
        "preferences": {"itf_active_interval_seconds": 7200, "cost_policy": "free-first; discuss paid services first"},
        "assumptions": QUOTA_ASSUMPTIONS,
        "source_files": inventory_rows, "source_bytes": sum(source["bytes"] for source in before),
        "schema_sha256": hashlib.sha256(schema.encode("utf-8")).hexdigest(),
        "mapping_sha256": hashlib.sha256(mapping_text.encode("utf-8")).hexdigest(),
        "identities": {"players": len(identities.records), "ambiguous_names": len(identities.ambiguous_names),
                       "source_ids": {source: sum(len(record.source_ids(source)) for record in identities.records)
                                      for source in ("wta", "itf", "bjkc")}},
        "rankings": ranks, "reconciliation": source_reconciliation(data_dir, identities),
        "scenarios": {}, "findings": findings,
    }
    for label, weeks in (("recent_weeks", selected), ("all_ranking_history", None)):
        report["scenarios"][label] = measure_capacity(
            schema, data_dir, identities, raw_players, report["prepared_at"], weeks, daily_budget,
        )
    report["scenarios"]["recent_weeks"]["ranking_week_dates"] = sorted(selected)
    report["scenarios"]["recent_weeks"]["note"] = (
        f"Last {recent_weeks} published weeks are a sizing scenario, not an approved retention rule. "
        "Older global rankings remain in the archival source and are not deleted."
    )
    modeled_files = {*RANKING_FILENAMES, *MATCH_SOURCES, "player_aliases_wta_itf.json"}
    remaining = [source for source in before if source["name"] not in modeled_files]
    remaining_bytes = sum(source["bytes"] for source in remaining)
    allowance = remaining_bytes * 3 + 16 * 1024 * 1024
    report["remaining_input_budget"] = {
        "files": [source["name"] for source in remaining], "source_bytes": remaining_bytes,
        "planning_storage_multiplier": 3, "planning_fixed_headroom_bytes": 16 * 1024 * 1024,
        "planning_allowance_bytes": allowance,
        "note": "Unverified planning allowance for remaining normalized/config/cache data and staging. "
                "It is not measured D1 storage; source records can overlap or expand. "
                "Their import/index writes are NOT included in the measured-core write budget.",
    }
    for label, scenario in report["scenarios"].items():
        scenario["planning_total_bytes_excluding_existing_shared_database"] = scenario["bytes"] + allowance
        if scenario["bytes"] + allowance > QUOTA_ASSUMPTIONS["d1_free_database_bytes"]:
            findings.append(f"{label} exceeds the assumed Free database size in this planning model.")
    findings.extend([
        "Unresolved entry/WTN/ranking references require explicit import reconciliation; do not invent identities.",
        "The source cache_state.json metadata and negative WTN observations must survive later normalization.",
        "Measured write allowances exclude unpopulated tables, publication copies and existing sites' usage.",
    ])
    if ranks["archive"]["largest_bytes"] > QUOTA_ASSUMPTIONS["static_asset_max_bytes"]:
        findings.append("A proposed weekly ranking archive object exceeds the assumed static-asset limit.")
    if ranks["archive"]["files"] > QUOTA_ASSUMPTIONS["static_asset_free_max_files"]:
        findings.append("The ranking archive exceeds the assumed Free static-asset file count.")
    if fingerprints(data_dir) != before or schema_path.read_text(encoding="utf-8-sig") != schema or (
        mapping_path.read_text(encoding="utf-8-sig") != mapping_text
    ):
        raise ValueError("Source data or the import contract changed during assessment; retry from a stable snapshot.")
    report["sources_unchanged"] = True
    return report


def save_report(report: dict, output: Path, data_dir: Path) -> None:
    output = output.resolve()
    local_root = (ROOT / "cloudflare" / ".local").resolve()
    if not output.is_relative_to(local_root) or output.is_relative_to(data_dir.resolve()) or output.suffix != ".json":
        raise ValueError("Assessment output must be a JSON file under cloudflare/.local, outside source data.")
    output.parent.mkdir(parents=True, exist_ok=True)
    temporary = None
    try:
        with tempfile.NamedTemporaryFile(mode="w", encoding="utf-8", dir=output.parent, delete=False) as handle:
            temporary = Path(handle.name)
            json.dump(report, handle, ensure_ascii=False, indent=2, allow_nan=False)
            handle.write("\n")
        temporary.replace(output)
    finally:
        if temporary and temporary.exists():
            temporary.unlink()


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--data-dir", type=Path, default=ROOT / "data")
    parser.add_argument("--output", type=Path, default=ROOT / "cloudflare" / ".local" / "assessment.json")
    parser.add_argument("--recent-weeks", type=int, default=DEFAULT_RECENT_WEEKS)
    parser.add_argument("--daily-write-budget", type=int, default=60000)
    args = parser.parse_args()
    try:
        report = assess(args.data_dir, ROOT / "cloudflare" / "schema.sql", ROOT / "cloudflare" / "import-map.json",
                        recent_weeks=args.recent_weeks, daily_budget=args.daily_write_budget)
        save_report(report, args.output, args.data_dir)
    except (OSError, ValueError, KeyError, sqlite3.Error) as error:
        parser.exit(1, str(error) + "\n")
    print(f"Assessed {len(report['source_files'])} source files and {report['rankings']['rows']:,} rankings.")
    for name, scenario in report["scenarios"].items():
        budget = scenario["write_budget"]
        print(f"{name}: {scenario['bytes']:,} modeled SQLite bytes; "
              f"{budget['model_with_index_entries']:,} planned writes including indexes; "
              f"{budget['modeled_daily_allowances_with_indexes']}+ daily import allowances "
              f"at {budget['daily_import_allowance']:,} writes/day.")
    print(f"Source files unchanged. Review {args.output}")


if __name__ == "__main__":
    main()
