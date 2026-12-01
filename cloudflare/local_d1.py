"""Exercise the administrative D1 protocol with isolated SQLite files and a simulated UTC day."""

from __future__ import annotations

import math
import sqlite3
from datetime import date
from pathlib import Path

from cloudflare.prepare_read_release import encoded
from cloudflare.rehearse_import import BACKEND, local_path


class LocalD1:
    """Local transaction semantics and transport bounds; metadata is not Cloudflare billing evidence."""

    is_remote = False

    def __init__(self, path: Path, *, day: str, initialize: bool = False):
        self.path = local_path(path)
        if date.fromisoformat(day).isoformat() != day:
            raise ValueError("The simulated server day must be an ISO date.")
        if initialize:
            if self.path.exists():
                raise ValueError("A new local rehearsal cannot replace an existing database.")
            self.path.parent.mkdir(parents=True, exist_ok=True)
        elif not self.path.is_file():
            raise ValueError("The local rehearsal database does not exist.")
        self.day = day
        self.db = sqlite3.connect(self.path)
        self.db.row_factory = sqlite3.Row
        self.db.execute("PRAGMA foreign_keys=ON")
        self.clock = sqlite3.connect(":memory:")
        self.db.create_function("date", -1, self._date)
        self.requests = self.mutation_writes = 0
        if initialize:
            self.db.executescript((BACKEND / "shared-schema.sql").read_text(encoding="utf-8"))
            self.db.executescript((BACKEND / "schema.sql").read_text(encoding="utf-8"))
            self.db.execute("INSERT INTO wta_snapshots VALUES('calendar','global',?, ?,NULL)",
                            ('{"sentinel":"haute_cadence"}', day + "T00:00:00Z"))
            self.db.execute("UPDATE entry_list_state SET snapshot=? WHERE id=1", ('{"sentinel":"tracker"}',))
            self.db.commit()

    def _date(self, *arguments):
        if date.fromisoformat(self.day).isoformat() != self.day:
            raise ValueError("The simulated server day is invalid.")
        values = [self.day + "T12:00:00Z" if value == "now" else value for value in arguments]
        sql = "SELECT date(" + ",".join("?" for _ in values) + ")"
        return self.clock.execute(sql, values).fetchone()[0]

    @staticmethod
    def _statement(sql, params):
        if not isinstance(sql, str) or not sql.strip() or len(sql.encode("utf-8")) > 100_000:
            raise ValueError("The local statement exceeds the administrative SQL boundary.")
        if not isinstance(params, list) or len(params) > 100:
            raise ValueError("The local statement exceeds the bound-parameter limit.")
        if any(not (value is None or type(value) in (str, bool, int)
                    or type(value) is float and math.isfinite(value))
               or isinstance(value, str) and len(value.encode("utf-8")) > 1_900_000 for value in params):
            raise ValueError("The local statement contains an invalid bound value.")

    def _execute(self, sql, params):
        before = self.db.total_changes
        cursor = self.db.execute(sql, params)
        rows = [dict(row) for row in cursor.fetchall()] if cursor.description else []
        changed = self.db.total_changes - before
        size = self.db.execute("PRAGMA page_count").fetchone()[0] * self.db.execute("PRAGMA page_size").fetchone()[0]
        return {"success": True, "results": rows,
                "meta": {"rows_written": changed, "rows_read": len(rows), "changes": changed, "size_after": size}}

    def query(self, sql, params=None):
        params = [] if params is None else params
        self._statement(sql, params)
        if len(encoded({"op": "query", "sql": sql, "params": params})) > 1_100_000:
            raise ValueError("The local request exceeds the administrative transport limit.")
        self.requests += 1
        with self.db:
            result = self._execute(sql, params)
            if len(encoded(result)) > 5_000_000:
                raise ValueError("The local response exceeds the administrative transport limit.")
        self.mutation_writes += result["meta"]["rows_written"]
        return result

    def batch(self, statements):
        if not isinstance(statements, list) or not 1 <= len(statements) <= 35:
            raise ValueError("Local atomic batches must contain between one and 35 statements.")
        for item in statements:
            if not isinstance(item, dict) or set(item) != {"sql", "params"}:
                raise ValueError("Invalid local administrative statement.")
            self._statement(item["sql"], item["params"])
        if len(encoded({"op": "batch", "statements": statements})) > 1_100_000:
            raise ValueError("The local request exceeds the administrative transport limit.")
        self.requests += 1
        with self.db:
            results = [self._execute(item["sql"], item["params"]) for item in statements]
            if len(encoded(results)) > 5_000_000:
                raise ValueError("The local response exceeds the administrative transport limit.")
        self.mutation_writes += sum(item["meta"]["rows_written"] for item in results)
        return results

    def close(self):
        self.db.close()
        self.clock.close()

    def __enter__(self):
        return self

    def __exit__(self, *_):
        self.close()
