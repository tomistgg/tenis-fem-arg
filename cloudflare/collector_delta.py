"""Compare normalized source models locally, sending only bounded changed rows to D1."""

from __future__ import annotations

import gc
import json
import sqlite3
from contextlib import closing
from pathlib import Path

from canonical_data import PlayerIdentityIndex
from cloudflare.assess_import import ARCHIVE_FIELDS, ROOT, insert, json_text, ranking_weeks, read_json
from cloudflare.import_rankings import _raw_weeks, ranking_archive_reference
from cloudflare.rehearse_import import TABLE_ORDER, prepare_records, schema_keys

TABLES = tuple(name for name in TABLE_ORDER if name != "wta_snapshots")
DELETABLE = {"wtarg_rankings", "wtarg_entry_lists", "wtarg_entries", "wtarg_calendar_changes", "wtarg_source_state"}
MAX_BATCH_ROWS = 8
MAX_BATCH_BYTES = 850000


def _readonly(path: Path) -> sqlite3.Connection:
    return sqlite3.connect(path.resolve().as_uri() + "?mode=ro", uri=True)


def normalized_model(directory: Path, output: Path, stamp: str, checkpoint_weeks: dict | None = None) -> Path:
    output.mkdir(parents=True, exist_ok=True)
    path = output / "model.sqlite"
    if path.exists():
        raise ValueError("Normalized collector models require a fresh run directory.")
    prepared = prepare_records(directory, output, "collector-model", stamp, 8)
    with closing(sqlite3.connect(path)) as db:
        db.execute("PRAGMA foreign_keys=ON")
        db.executescript((ROOT / "cloudflare/schema.sql").read_text(encoding="utf-8"))
        with db:
            for table in TABLES:
                for row in prepared["tables"][table]:
                    insert(db, table, row)
        if db.execute("PRAGMA foreign_key_check").fetchall():
            raise ValueError("Normalized collector model contains foreign-key violations.")
        for week, checksum in (checkpoint_weeks or {}).items():
            row = db.execute("SELECT content_hash FROM wtarg_ranking_weeks "
                             "WHERE series='wta_singles' AND week_date=?", (week,)).fetchone()
            if row is None or row[0] != checksum:
                raise ValueError("Accepted ranking checkpoint metadata differs from its original CSV.")
        db.commit()
    del prepared
    gc.collect()
    return path


def runtime_ranking_archives(before_path: Path, after_path: Path, previous: dict) -> dict:
    """Preserve checksum compatibility while every WTA week resolves through immutable ranking files."""
    result = dict(previous)
    with closing(_readonly(before_path)) as before, closing(sqlite3.connect(after_path)) as after:
        old = dict(before.execute("SELECT week_date,content_hash FROM wtarg_ranking_weeks WHERE series='wta_singles'"))
        following_weeks = dict(after.execute(
            "SELECT week_date,content_hash FROM wtarg_ranking_weeks WHERE series='wta_singles'",
        ))
        if set(old) - following_weeks.keys():
            raise ValueError("Historical ranking weeks were removed from the source checkpoint.")
        for week, checksum in after.execute(
            "SELECT week_date,content_hash FROM wtarg_ranking_weeks WHERE series='wta_singles'",
        ).fetchall():
            if week in previous or old.get(week) != checksum:
                result[week] = checksum
                after.execute("UPDATE wtarg_ranking_weeks SET archive_path=? "
                              "WHERE series='wta_singles' AND week_date=?",
                              (ranking_archive_reference(week, checksum), week))
        after.commit()
    return result


def resolve_checkpoint_ranking(directory: Path, week: str, checksum: str) -> bytes:
    """Reconstruct the exact nullable-points archive from accepted, lossless historical CSVs."""
    from cloudflare.source_checkpoint import digest

    identities = PlayerIdentityIndex(read_json(directory / "player_aliases_wta_itf.json"))
    raw_sources = {}
    for (typed_week, rows), (_, raw_week, raw_rows) in zip(
        ranking_weeks(directory, identities), _raw_weeks(directory, raw_sources), strict=True,
    ):
        if typed_week != raw_week or len(rows) != len(raw_rows):
            raise ValueError("Ranking archive source streams differ.")
        if typed_week != week:
            continue
        payload = {"schema_version": 1, "series": "wta_singles", "week_date": week,
                   "fields": ARCHIVE_FIELDS, "rows": [row[:6] for row in rows]}
        overrides = {}
        for position, (row, raw) in enumerate(zip(rows, raw_rows, strict=True)):
            changed = {field: raw[field] for field, value in (("rank", row[1]), ("points", row[2]))
                       if raw[field] != ("" if value is None else str(value))}
            if changed:
                overrides[str(position)] = changed
        if overrides:
            payload["raw_overrides"] = overrides
        body = json_text(payload).encode("utf-8")
        if digest(body) != checksum:
            raise ValueError("The recovered weekly ranking archive failed its accepted checksum.")
        return body
    raise ValueError("The ranking week is missing from the accepted source checkpoint.")


def _rows(db: sqlite3.Connection, table: str, keys: list[str]):
    order = ",".join(f'"{key}"' for key in keys)
    cursor = db.execute(f'SELECT * FROM "{table}" ORDER BY {order}')
    for row in cursor:
        item = dict(row)
        yield tuple(item[key] for key in keys), item


def _changes(before: sqlite3.Connection, after: sqlite3.Connection, table: str):
    keys = schema_keys(before, table)
    old, new = iter(_rows(before, table, keys)), iter(_rows(after, table, keys))
    left, right = next(old, None), next(new, None)
    while left is not None or right is not None:
        if right is None or left is not None and left[0] < right[0]:
            key, previous = left
            following = None
            left = next(old, None)
        elif left is None or right[0] < left[0]:
            key, following = right
            previous = None
            right = next(new, None)
        else:
            key, previous = left
            following = right[1]
            left, right = next(old, None), next(new, None)
        if previous == following:
            continue
        if table == "wtarg_jobs" and previous and following is None:
            metric = after.execute(
                "SELECT computed_at FROM wtarg_tournament_metrics WHERE tournament_key=? AND draw_code=? "
                "AND metric='wtn_gm' AND status='complete' ORDER BY version DESC LIMIT 1",
                (previous["tournament_key"], previous["draw_code"]),
            ).fetchone()
            if metric is not None:
                following = {**previous, "status": "complete", "lease_token": None, "lease_until": 0,
                             "job_expires_at": 0, "error": None, "last_success_at": metric[0]}
        if following is None and table not in DELETABLE:
            continue
        if table == "wtarg_jobs" and not str((following or previous)["job_key"]).startswith("wtarg:wtn_gm:"):
            raise ValueError("A normalization model cannot alter collector coordination jobs.")
        if table == "wtarg_tournament_metrics" and previous and previous["frozen"]:
            raise ValueError("A completed frozen tournament metric changed; publication was refused.")
        if previous and following:
            material_before = {key: value for key, value in previous.items() if key != "updated_at"}
            material_after = {key: value for key, value in following.items() if key != "updated_at"}
            if material_before == material_after:
                continue
        yield {"table": table, "key": dict(zip(keys, key, strict=True)), "before": previous, "after": following}


def delta_operations(before_path: Path, after_path: Path):
    with closing(_readonly(before_path)) as before, closing(_readonly(after_path)) as after:
        before.row_factory = after.row_factory = sqlite3.Row
        # Replace children before deleting their owning current list; permanent rows are never deleted.
        for table in reversed(TABLES):
            for operation in _changes(before, after, table):
                if operation["after"] is None:
                    yield operation
        for table in TABLES:
            if table == "wtarg_player_ids":
                for operation in _changes(before, after, table):
                    if (operation["before"] and operation["before"]["is_primary"]
                            and operation["after"] and not operation["after"]["is_primary"]):
                        yield operation
            for operation in _changes(before, after, table):
                if operation["after"] is not None:
                    if (table == "wtarg_player_ids" and operation["before"] and operation["before"]["is_primary"]
                            and not operation["after"]["is_primary"]):
                        continue
                    yield operation


def write_delta_plan(before_path: Path, after_path: Path, target: Path, *, max_writes: int = 40000) -> dict:
    """The planning ceiling includes indexes and journal overhead; actual billing is still measured separately."""
    if not 1 <= max_writes <= 60000:
        raise ValueError("The normalized-write planning allowance must be between 1 and 60000.")
    batches, batch, size, changes, estimated = [], [], 0, 0, 0
    with closing(_readonly(before_path)) as db:
        index_cost = {table: 1 + len(db.execute(f'PRAGMA index_list("{table}")').fetchall()) for table in TABLES}
    for operation in delta_operations(before_path, after_path):
        body = json_text(operation)
        encoded_size = len(body.encode("utf-8"))
        if encoded_size > MAX_BATCH_BYTES:
            raise ValueError("A normalized row is too large for bounded ingestion.")
        if batch and (len(batch) >= MAX_BATCH_ROWS or size + encoded_size > MAX_BATCH_BYTES):
            batches.append(batch)
            batch, size = [], 0
        batch.append(operation)
        size += encoded_size
        changes += 1
        estimated += index_cost[operation["table"]] + 4
        if estimated > max_writes:
            raise ValueError("Normalized changes exceed the reserved write budget; the update remains unpublished.")
    if batch:
        batches.append(batch)
    with target.open("x", encoding="utf-8") as handle:
        json.dump(batches, handle, ensure_ascii=False, separators=(",", ":"), allow_nan=False)
    return {"operations": changes, "batches": len(batches), "estimatedWrites": estimated,
            "planningAllowance": max_writes, "path": str(target)}
