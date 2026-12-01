"""Lossless ranking-archive and working-set checks on temporary local source fixtures."""

import csv
import hashlib
import json
import sqlite3
import unittest
from pathlib import Path
from tempfile import TemporaryDirectory

from canonical_data import RANKING_FILENAMES, PlayerIdentityIndex
from cloudflare.import_rankings import prepare_rankings, ranking_archive_reference, write_immutable

ROOT = Path(__file__).resolve().parents[1]
STAMP = "2026-11-13T20:00:00Z"
FIELDS = ["week_date", "id", "rank", "points", "player", "country", "dob"]


class ImportRankingsTests(unittest.TestCase):
    def setUp(self):
        temporary = TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name)
        self.data, self.output = self.root / "data", self.root / "output"
        self.data.mkdir()
        self.identities = PlayerIdentityIndex([
            {"player_key": "wta:1", "display_name": "Alice", "wta_id": "1", "itf_id": "800111",
             "aliases": ["Shared"]},
            {"player_key": "wta:2", "display_name": "Beth", "wta_id": "2", "aliases": ["Shared"]},
        ])
        self.source_rows = {}
        for filename, week, rank, points in zip(
            RANKING_FILENAMES, ("2026-09-21", "2026-10-26", "2026-11-02", "2026-11-09"),
            ("001", "1", "1", "1"), ("  ", "0", "50", "100"), strict=True,
        ):
            rows = [[week, "1", rank, points, "Alice original label", "ARG", ""]]
            self.source_rows[filename] = rows
            with (self.data / filename).open("w", encoding="utf-8", newline="") as handle:
                writer = csv.writer(handle)
                writer.writerow(FIELDS)
                writer.writerows(rows)
        self.save("tournament_snapshot.json", {
            "w-itf-bra-2026-019": {"name": "W15 Example", "level": "W15", "surface": "Clay", "country": "BRA",
                                    "startDate": "2026-11-23", "endDate": "2026-11-29", "week": "Week of November 23"},
        })
        self.save("wta_ranking_refresh_status.json", {
            "requested_date": "2026-11-09", "previous_date": "2026-11-02", "status": "confirmed_changed",
            "last_checked_at": "2026-11-13T12:51:38+01:00",
        })
        self.save("itf_rankings_cache.json", {"2026-11-09": [
            ["Alice", "ITF 72", "ARG", "Alice"], ["Shared", "ITF 76", "ARG", "Shared"],
            ["Unknown", "Unranked", "ARG", "Unknown"],
        ]})

    def save(self, filename, value):
        (self.data / filename).write_text(json.dumps(value), encoding="utf-8")

    def prepare(self, **kwargs):
        return prepare_rankings(self.data, self.identities, self.output, STAMP, recent_weeks=1, **kwargs)

    def test_archives_restore_every_csv_field_including_original_blank_and_numeric_spelling(self):
        before = {path.name: path.read_bytes() for path in self.data.iterdir()}
        result = self.prepare()
        restored = {filename: [] for filename in RANKING_FILENAMES}
        for item in result["archive_index"]:
            body = (self.output / item["path"]).read_bytes()
            self.assertEqual(hashlib.sha256(body).hexdigest(), item["sha256"])
            self.assertEqual(len(body), item["bytes"])
            payload = json.loads(body)
            for index, values in enumerate(payload["rows"]):
                row = {field: "" if value is None else str(value)
                       for field, value in zip(payload["fields"], values, strict=True)}
                row.update(payload.get("raw_overrides", {}).get(str(index), {}))
                restored[item["source_file"]].append([payload["week_date"], *[row[field] for field in FIELDS[1:]]])
        self.assertEqual(restored, self.source_rows)
        self.assertEqual(before, {path.name: path.read_bytes() for path in self.data.iterdir()})
        self.assertEqual(result["counts"]["missing_points"], 1)
        self.assertEqual(result["counts"]["raw_override_rows"], 1)
        self.assertTrue(all(value["fields"] == FIELDS for value in result["csv_sources"].values()))
        self.assertEqual(result["counts"]["wta_ranking_rows"], sum(item["rows"] for item in result["archive_index"]))
        self.assertEqual(result["counts"]["wta_working_rows"], 0)
        self.assertEqual(result["counts"]["wta_working_weeks"], 0)
        self.assertFalse(any(row["series"] == "wta_singles" for row in result["tables"]["wtarg_rankings"]))

    def test_deadline_and_publication_weeks_survive_a_smaller_recent_window(self):
        result = self.prepare()
        self.assertEqual(result["working_week_dates"], ["2026-10-26", "2026-11-02", "2026-11-09"])
        self.assertEqual(result["requested_week_selection"], {
            "2026-10-26": "2026-10-26", "2026-11-02": "2026-11-02", "2026-11-09": "2026-11-09",
        })
        weeks = {row["week_date"]: row for row in result["tables"]["wtarg_ranking_weeks"]
                 if row["series"] == "wta_singles"}
        self.assertEqual(weeks["2026-09-21"]["status"], "archived")
        self.assertEqual(weeks["2026-11-09"]["status"], "confirmed_changed")
        self.assertEqual(weeks["2026-11-09"]["checked_at"], "2026-11-13T11:51:38+00:00")
        self.assertTrue(all(row["archive_path"] for row in weeks.values()))
        self.assertTrue(all(row["content_hash"] for row in weeks.values()))
        self.assertEqual(result["counts"]["wta_reference_weeks"], 3)
        for week, metadata in weeks.items():
            self.assertEqual(metadata["archive_path"], ranking_archive_reference(week, metadata["content_hash"]))

    def test_name_only_itf_rankings_retain_ambiguous_and_unknown_rows_without_guessed_ids(self):
        result = self.prepare()
        rows = [row for row in result["tables"]["wtarg_rankings"] if row["series"] == "itf_singles"]
        self.assertEqual([row["rank_label"] for row in rows], ["ITF 72", "ITF 76", "Unranked"])
        self.assertEqual(rows[0]["source_player_id"], "800111")
        self.assertTrue(all(row["player_key"] is None and row["source_player_id"] is None for row in rows[1:]))
        self.assertTrue(all(row["points"] is None for row in rows))
        self.assertEqual(len({row["row_key"] for row in rows}), len(rows))
        with sqlite3.connect(":memory:") as db:
            db.execute("PRAGMA foreign_keys=ON")
            db.executescript((ROOT / "cloudflare/schema.sql").read_text(encoding="utf-8"))
            for record in self.identities.records:
                db.execute("INSERT INTO wtarg_players(player_key,display_name,name_key,updated_at) VALUES(?,?,?,?)",
                           (record.player_key, record.display_name, record.display_name.lower(), STAMP))
            for table, values in result["tables"].items():
                for row in values:
                    db.execute(f"INSERT INTO {table} ({','.join(row)}) VALUES ({','.join('?' for _ in row)})",
                               tuple(row.values()))
            self.assertEqual(db.execute("PRAGMA foreign_key_check").fetchall(), [])

    def test_missing_deadline_uses_explicit_previous_published_week_and_no_invented_publication(self):
        self.save("tournament_snapshot.json", {})
        self.save("wta_ranking_refresh_status.json", {"requested_date": "2026-11-16",
                                                      "previous_date": "2026-11-02", "status": "pending"})
        result = self.prepare()
        self.assertEqual(result["requested_week_selection"]["2026-11-16"], "2026-11-09")
        self.assertTrue(result["warnings"])
        self.assertNotIn("2026-11-16", [row["week_date"] for row in result["tables"]["wtarg_ranking_weeks"]])

    def test_resuming_verifies_existing_archive_bytes_and_refuses_conflicts(self):
        first = self.prepare()
        index = self.output / "ranking-index.json"
        old_index = index.read_bytes()
        second = self.prepare()
        self.assertEqual(first, second)
        self.assertEqual(index.read_bytes(), old_index)
        target = self.output / first["archive_index"][0]["path"]
        target.write_bytes(b"corrupt previous artifact")
        with self.assertRaisesRegex(ValueError, "Immutable ranking artifact differs"):
            self.prepare()
        self.assertEqual(target.read_bytes(), b"corrupt previous artifact")
        self.assertEqual(index.read_bytes(), old_index)
        self.assertEqual(list(self.output.glob("tmp*")), [])
        with self.assertRaisesRegex(ValueError, "Immutable ranking artifact differs"):
            write_immutable(index, b"replacement")


if __name__ == "__main__":
    unittest.main()
