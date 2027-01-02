"""Compare normalized source models locally, sending only bounded changed rows to D1."""

from __future__ import annotations

import gc
import json
import sqlite3
from collections import Counter
from contextlib import closing
from pathlib import Path

from canonical_data import PlayerIdentityIndex
from cloudflare.assess_import import ARCHIVE_FIELDS, ROOT, insert, json_text, ranking_weeks, read_json
from cloudflare.import_rankings import _raw_weeks, ranking_archive_reference
from cloudflare.rehearse_import import TABLE_ORDER, prepare_records, schema_keys
from cloudflare.source_checkpoint import ITF_ENTRY_LIST_KEY, MAX_STABLE_ENTRY_LISTS, digest

TABLES = tuple(name for name in TABLE_ORDER if name != "wta_snapshots")
DELETABLE = {"wtarg_rankings", "wtarg_entry_lists", "wtarg_entries", "wtarg_calendar_changes", "wtarg_source_state"}
MAX_BATCH_ROWS = 8
MAX_BATCH_BYTES = 850000
DEFAULT_PLANNING_WRITES = 60_000
PAID_PUBLICATION_PLANNING_WRITES = 80_000


class DeltaBudgetExceeded(ValueError):
    """The local normalized plan exceeded the write allowance."""

    def __init__(self, plan: dict):
        super().__init__(f"Normalized changes exceed the local {plan['planningAllowance']:,}-write planning limit.")
        self.plan = plan


def _readonly(path: Path) -> sqlite3.Connection:
    return sqlite3.connect(path.resolve().as_uri() + "?mode=ro", uri=True)


def normalized_model(directory: Path, output: Path, stamp: str, checkpoint_weeks: dict | None = None,
                     *, calendar_positions: dict[str, int] | None = None, catalog_row_keys: dict | None = None) -> Path:
    output.mkdir(parents=True, exist_ok=True)
    path = output / "model.sqlite"
    if path.exists():
        raise ValueError("Normalized collector models require a fresh run directory.")
    prepared = prepare_records(directory, output, "collector-model", stamp, 8, calendar_positions=calendar_positions,
                               catalog_row_keys=catalog_row_keys)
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


def _assign_stable_entry_keys(db: sqlite3.Connection, keys: list[str]) -> None:
    occurrences = Counter()
    rows = db.execute(
        "SELECT list_key,list_version,row_key,source_player_id FROM wtarg_entries "
        "WHERE source_player_id IS NOT NULL AND source_player_id <> '' "
        "AND list_key IN (SELECT value FROM json_each(?)) "
        "ORDER BY list_key,list_version,length(row_key),row_key",
        (json_text(keys),),
    ).fetchall()
    for key, version, slot, identifier in rows:
        identity = (key, version, identifier)
        occurrences[identity] += 1
        stable = "player:" + digest(json_text([identifier, occurrences[identity]]).encode("utf-8"))
        db.execute("UPDATE wtarg_entries SET row_key=? WHERE list_key=? AND list_version=? AND row_key=?",
                   (stable, key, version, slot))


def stabilize_entry_keys(before_path: Path, after_path: Path, saved_lists: list[str]) -> list[str]:
    """Keep accepted positional keys for legacy lists and assign stable IDs to new lists."""
    with (closing(sqlite3.connect(before_path.resolve().as_uri() + "?mode=rw", uri=True)) as before,
          closing(sqlite3.connect(after_path.resolve().as_uri() + "?mode=rw", uri=True)) as after,
          before, after):
        existing = {key for (key,) in before.execute("SELECT DISTINCT list_key FROM wtarg_entries")}
        following = {key for (key,) in after.execute("SELECT DISTINCT list_key FROM wtarg_entries")}
        saved = set(saved_lists)
        retained = saved & following
        available = MAX_STABLE_ENTRY_LISTS - len(retained)
        next_lists = retained | set(sorted(following - existing - retained)[:available])
        _assign_stable_entry_keys(before, sorted(saved))
        _assign_stable_entry_keys(after, sorted(next_lists))
    return sorted(next_lists)


def migrate_legacy_entry_keys(before_path: Path, after_path: Path, plan: dict, stable_lists: list[str],
                              daily_remaining: int | None = None) -> str | None:
    """Move one affected list to player keys when its full replacement fits the remaining plan."""
    limit = plan["planningAllowance"]
    if daily_remaining is not None:
        limit = min(limit, daily_remaining)
    headroom = limit - plan["estimatedWrites"]
    if headroom <= 0 or len(stable_lists) >= MAX_STABLE_ENTRY_LISTS:
        return None
    saved = set(stable_lists)
    candidates = Counter()
    for batch in read_json(Path(plan["path"])):
        for operation in batch:
            if operation["table"] != "wtarg_entries" or not operation["before"] or not operation["after"]:
                continue
            old, new = operation["before"], operation["after"]
            if (old["list_key"] not in saved and old["source_player_id"] and new["source_player_id"]
                    and old["source_player_id"] != new["source_player_id"]):
                candidates[old["list_key"]] += 1
    if not candidates:
        return None
    with closing(_readonly(before_path)) as before, closing(sqlite3.connect(after_path)) as after, after:
        cost = _row_write_cost(before, "wtarg_entries")
        for key, _ in sorted(candidates.items(), key=lambda item: (-item[1], item[0])):
            rows = sum(db.execute("SELECT count(*) FROM wtarg_entries WHERE list_key=?", (key,)).fetchone()[0]
                       for db in (before, after))
            if rows * cost <= headroom:
                _assign_stable_entry_keys(after, [key])
                return key
    return None


def summarize_itf_entry_lists(before_path: Path, after_path: Path, saved_lists: list[str]) -> list[str]:
    """Keep new ITF rosters in the source checkpoint and publish only their draw-queue summary."""
    with (closing(sqlite3.connect(before_path.resolve().as_uri() + "?mode=rw", uri=True)) as before,
          closing(sqlite3.connect(after_path.resolve().as_uri() + "?mode=rw", uri=True)) as after,
          before, after):
        existing = {key for (key,) in before.execute("SELECT list_key FROM wtarg_entry_lists WHERE source='itf'")}
        following = {key for (key,) in after.execute("SELECT list_key FROM wtarg_entry_lists WHERE source='itf'")}
        saved = set(saved_lists)
        if not saved <= existing:
            raise ValueError("Summarized ITF lists are missing from the accepted entry checkpoint.")
        retained = saved & following
        available = MAX_STABLE_ENTRY_LISTS - len(retained)
        newcomers = sorted(key for key in following - existing if ITF_ENTRY_LIST_KEY.fullmatch(key))
        next_lists = retained | set(newcomers[:available])
        # Existing lists keep their player rows until retirement, so activation creates no mass deletions.
        for db, keys in ((before, saved), (after, next_lists)):
            if not keys:
                continue
            selected = (json_text(sorted(keys)),)
            db.execute("""
                UPDATE wtarg_entry_lists AS l
                SET payload_json = json_set(payload_json, '$.entrySummary', json_object(
                    'entryCount', (SELECT count(*) FROM wtarg_entries e
                        WHERE e.list_key=l.list_key AND e.list_version=l.version),
                    'hasArgOrUnknown', EXISTS (SELECT 1 FROM wtarg_entries e
                        WHERE e.list_key=l.list_key AND e.list_version=l.version AND upper(e.country) IN ('ARG',''))
                ))
                WHERE l.list_key IN (SELECT value FROM json_each(?))
            """, selected)
            db.execute("DELETE FROM wtarg_entries WHERE list_key IN (SELECT value FROM json_each(?))", selected)
    return sorted(next_lists)


def resolve_checkpoint_ranking(directory: Path, week: str, checksum: str) -> bytes:
    """Reconstruct the exact nullable-points archive from accepted, lossless historical CSVs."""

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


def _row_write_cost(db: sqlite3.Connection, table: str) -> int:
    return 5 + len(db.execute(f'PRAGMA index_list("{table}")').fetchall())


def new_tournament_source_keys(before_path: Path, after_path: Path) -> list[tuple[str, str]]:
    query = "SELECT source,source_event_key FROM wtarg_tournament_sources"
    with closing(_readonly(before_path)) as before, closing(_readonly(after_path)) as after:
        return sorted(set(after.execute(query)) - set(before.execute(query)))


def changed_tournament_keys(before_path: Path, after_path: Path) -> list[str]:
    with closing(_readonly(before_path)) as before, closing(_readonly(after_path)) as after:
        before.row_factory = after.row_factory = sqlite3.Row
        return [operation["key"]["tournament_key"] for operation in _changes(before, after, "wtarg_tournaments")]


def write_delta_plan(before_path: Path, after_path: Path, target: Path, *, max_writes: int = DEFAULT_PLANNING_WRITES,
                     checkpoint_entry_baselines: bool = False,
                     tournament_baselines: dict[str, dict | None] | None = None) -> dict:
    """The planning ceiling includes indexes and journal overhead; actual billing is still measured separately."""
    if not 1 <= max_writes <= PAID_PUBLICATION_PLANNING_WRITES:
        raise ValueError(f"Planning allowance must be between 1 and {PAID_PUBLICATION_PLANNING_WRITES} writes.")
    batches, batch, size, estimated = [], [], 0, 0
    changes = Counter()
    with closing(_readonly(before_path)) as db:
        write_cost = {table: _row_write_cost(db, table) for table in TABLES}
    for operation in delta_operations(before_path, after_path):
        if (checkpoint_entry_baselines and operation["table"] == "wtarg_entry_changes"
                and operation["after"] is not None and operation["after"]["action"] == "baseline"):
            # The lossless source checkpoint already keeps every last-seen entry.
            continue
        table = operation["table"]
        if table == "wtarg_tournaments" and tournament_baselines is not None:
            key = operation["key"]["tournament_key"]
            saved = tournament_baselines[key]
            wanted = operation["after"]
            if saved is not None:
                expected = operation["before"] or wanted
                if saved.keys() != wanted.keys() or not any(
                    all(saved[field] == row[field] for field in ("source", "source_id", "season"))
                    for row in (expected, wanted)
                ):
                    raise ValueError(f"Saved tournament {key} conflicts with its planned edition.")
                if all(saved[field] == value for field, value in wanted.items() if field != "updated_at"):
                    continue
            # The journal must be able to restore the exact live row on rollback.
            operation["before"] = saved
        changes[table] += 1
        estimated += write_cost[table]
        if estimated > max_writes:
            # Finish counting the proposal without holding an oversized batch plan in memory.
            continue
        body = json_text(operation)
        encoded_size = len(body.encode("utf-8"))
        if encoded_size > MAX_BATCH_BYTES:
            raise ValueError("A normalized row is too large for bounded ingestion.")
        if batch and (len(batch) >= MAX_BATCH_ROWS or size + encoded_size > MAX_BATCH_BYTES):
            batches.append(batch)
            batch, size = [], 0
        batch.append(operation)
        size += encoded_size
    plan = {"operations": changes.total(), "operationsByTable": dict(changes),
            "estimatedWrites": estimated, "planningAllowance": max_writes,
            "estimatedWritesByTable": {table: count * write_cost[table] for table, count in changes.items()}}
    if estimated > max_writes:
        raise DeltaBudgetExceeded(plan)
    if batch:
        batches.append(batch)
    with target.open("x", encoding="utf-8") as handle:
        json.dump(batches, handle, ensure_ascii=False, separators=(",", ":"), allow_nan=False)
    return {**plan, "batches": len(batches), "path": str(target)}
