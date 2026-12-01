"""Integrity and isolation checks for the local, resumable import rehearsal."""

import base64
import csv
import json
import shutil
import sqlite3
import unittest
from contextlib import closing
from pathlib import Path
from tempfile import TemporaryDirectory
from types import SimpleNamespace
from unittest.mock import patch

from cloudflare import assess_import
from cloudflare import rehearse_import as rehearsal
from cloudflare.import_rankings import ranking_archive_reference

REPO = Path(__file__).resolve().parents[1]
STAMP = "2026-11-13T23:30:00Z"


class RehearsalTests(unittest.TestCase):
    def setUp(self):
        temporary = TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name) / "project"
        self.local = self.root / "cloudflare" / ".local"
        self.backend = self.root.parent / "backend"
        self.local.mkdir(parents=True)
        self.backend.mkdir()
        shutil.copy2(REPO / "cloudflare/schema.sql", self.root / "cloudflare/schema.sql")
        for name in ("schema.sql", "shared-schema.sql"):
            shutil.copy2(REPO.parent / "wta-tracker/cloudflare" / name, self.backend / name)
        for module, attribute, value in (
            (rehearsal, "ROOT", self.root), (rehearsal, "LOCAL", self.local),
            (rehearsal, "BACKEND", self.backend), (assess_import, "ROOT", self.root),
        ):
            patcher = patch.object(module, attribute, value)
            patcher.start()
            self.addCleanup(patcher.stop)
        self.db = sqlite3.connect(":memory:")
        self.addCleanup(self.db.close)
        rehearsal.initialize(self.db)

    @staticmethod
    def player(key="wta:1"):
        return {"player_key": key, "display_name": f"Player {key}", "name_key": key, "updated_at": STAMP}

    def add_snapshot(self, kind, scope, payload):
        rehearsal.insert(self.db, "wta_snapshots", rehearsal.snapshot_row(kind, scope, payload, STAMP))

    def test_interrupted_batch_rolls_back_rows_and_completion_marker_then_resumes(self):
        records = [self.player(), self.player("wta:2")]
        original_insert = rehearsal.insert
        shared = rehearsal.existing_data(self.db)

        def interrupted(db, table, row):
            original_insert(db, table, row)
            if table == "wtarg_players" and row["player_key"] == "wta:2":
                raise sqlite3.OperationalError("injected interruption after a data write")

        with patch.object(rehearsal, "insert", side_effect=interrupted), self.assertRaises(sqlite3.OperationalError):
            rehearsal.apply_batch(self.db, "import", 1, "wtarg_players", records, STAMP)
        self.assertEqual(self.db.execute("SELECT count(*) FROM wtarg_players").fetchone()[0], 0)
        self.assertEqual(self.db.execute("SELECT count(*) FROM wta_snapshots WHERE kind='wtarg:import_batch'")
                         .fetchone()[0], 0)
        self.assertEqual(rehearsal.existing_data(self.db), shared)
        self.assertTrue(rehearsal.apply_batch(self.db, "import", 1, "wtarg_players", records, STAMP))
        self.assertEqual(self.db.execute("SELECT count(*) FROM wtarg_players").fetchone()[0], 2)

    def test_identical_completed_batch_performs_zero_writes_and_changed_batch_is_rejected(self):
        records = [self.player()]
        rehearsal.apply_batch(self.db, "import", 1, "wtarg_players", records, STAMP)
        writes = self.db.total_changes
        self.assertFalse(rehearsal.apply_batch(self.db, "import", 1, "wtarg_players", records, STAMP))
        self.assertEqual(self.db.total_changes, writes)
        with self.assertRaisesRegex(ValueError, "different content"):
            rehearsal.apply_batch(self.db, "import", 1, "wtarg_players", [self.player("wta:2")], STAMP)
        self.assertEqual(self.db.total_changes, writes)
        self.assertEqual(self.db.execute("SELECT player_key FROM wtarg_players").fetchall(), [("wta:1",)])

    def test_destination_and_path_guards_prevent_shared_or_external_writes(self):
        shared = rehearsal.existing_data(self.db)
        for table in ("wta_players", "unknown", 'wtarg_players; DROP TABLE wta_snapshots; --'):
            with self.subTest(table=table), self.assertRaises(ValueError):
                rehearsal.apply_batch(self.db, "import", 1, table, [self.player()], STAMP)
        for path in (self.root / "outside", self.local, self.local / ".." / "escape"):
            with self.subTest(path=path), self.assertRaises(ValueError):
                rehearsal.local_path(path)
        with self.assertRaisesRegex(ValueError, "Unsafe source filename"):
            rehearsal.restore_sources(self.db, "import", self.local / "restore", [{"name": "../outside.json"}])
        self.assertFalse((self.local / "outside.json").exists())
        self.assertEqual(rehearsal.existing_data(self.db), shared)

    def test_schema_failure_rolls_back_the_whole_batch_and_reconciliation_detects_tampering(self):
        records = [self.player(), {**self.player("wta:2"), "display_name": ""}]
        with self.assertRaises(sqlite3.IntegrityError):
            rehearsal.apply_batch(self.db, "import", 1, "wtarg_players", records, STAMP)
        self.assertEqual(self.db.execute("SELECT count(*) FROM wtarg_players").fetchone()[0], 0)
        records = [self.player()]
        rehearsal.apply_batch(self.db, "import", 1, "wtarg_players", records, STAMP)
        self.assertEqual(rehearsal.verify_tables(self.db, {"wtarg_players": records}), {"wtarg_players": 1})
        self.db.execute("UPDATE wtarg_players SET display_name='Tampered name'")
        self.db.commit()
        with self.assertRaisesRegex(ValueError, "normalization mismatch"):
            rehearsal.verify_tables(self.db, {"wtarg_players": records})

    def test_unverified_publication_never_changes_the_pointer_or_shared_snapshots(self):
        self.add_snapshot("wtarg:manifest", "global", {"verified": True, "import_id": "prior"})
        self.db.commit()
        before = self.db.execute("SELECT * FROM wta_snapshots ORDER BY kind,scope").fetchall()
        for manifest in ({}, {"verified": False, "import_id": "new"}):
            with self.assertRaisesRegex(ValueError, "unverified"):
                rehearsal.publish(self.db, manifest, STAMP)
        self.assertEqual(self.db.execute("SELECT * FROM wta_snapshots ORDER BY kind,scope").fetchall(), before)

    def release_fixture(self, prior):
        output = self.local / "release"
        output.mkdir()
        source = self.local / "snapshot"
        (source / "data").mkdir(parents=True)
        restored = output / "restored-data"
        restored.mkdir()
        body = b'{"keep":true}\n'
        (source / "data/source.json").write_bytes(body)
        (restored / "source.json").write_bytes(body)
        sources = rehearsal.fingerprints(source / "data")
        source_hash = rehearsal.sha(rehearsal.json_text(sources).encode("utf-8"))
        (source / "manifest.json").write_text(json.dumps({
            "sources": sources, "source_sha256": source_hash, "frozen_at": STAMP, "source_git_head": "abc123",
        }), encoding="utf-8")
        with closing(sqlite3.connect(output / "baseline.sqlite")) as db:
            rehearsal.initialize(db)
            rehearsal.insert(db, "wta_players", {"player_id": "999", "profile_json": '{"keep":true}',
                                                  "updated_at": STAMP})
            rehearsal.insert(db, "entry_legacy_history", {"tournament_id": "999", "week": "2026-11-09",
                                                           "rows_json": '[{"keep":true}]'})
            if prior:
                rehearsal.publish(db, prior, STAMP)
            db.commit()
            shared = rehearsal.existing_data(db)
        report = {"verified": True, "contracts": {}, "output": str(output), "source_snapshot": str(source),
                  "restored_data": str(restored), "frozen_at": STAMP, "import_id": "new",
                  "source_sha256": source_hash}
        return report, shared

    def test_publication_rehearsal_restores_the_prior_pointer_and_preserves_shared_records(self):
        prior = {"verified": True, "import_id": "prior"}
        report, shared = self.release_fixture(prior)
        with patch.object(rehearsal, "contracts", return_value={}), patch(
            "cloudflare.verify_import_views.verify_views", return_value={"success": True, "baseline_files": 7},
        ):
            result = rehearsal.verify_release(report)
        self.assertTrue(result["publication_and_rollback_rehearsed"])
        self.assertFalse(result["published"])
        with closing(sqlite3.connect(Path(report["output"]) / "baseline.sqlite")) as db:
            self.assertEqual(rehearsal.get_snapshot(db, "wtarg:manifest", "global"), prior)
            self.assertEqual(rehearsal.existing_data(db), shared)

    def test_publication_failure_also_restores_an_absent_pointer_and_shared_records(self):
        report, shared = self.release_fixture(None)
        original_publish = rehearsal.publish

        def fail_after_commit(db, manifest, stamp):
            original_publish(db, manifest, stamp)
            raise RuntimeError("injected failure after pointer change")

        with patch.object(rehearsal, "contracts", return_value={}), patch.object(
            rehearsal, "publish", side_effect=fail_after_commit,
        ), patch("cloudflare.verify_import_views.verify_views", return_value={"success": True, "baseline_files": 7}), \
                self.assertRaisesRegex(RuntimeError, "after pointer change"):
            rehearsal.verify_release(report)
        with closing(sqlite3.connect(Path(report["output"]) / "baseline.sqlite")) as db:
            self.assertIsNone(db.execute("SELECT * FROM wta_snapshots WHERE kind='wtarg:manifest'").fetchone())
            self.assertEqual(rehearsal.existing_data(db), shared)

    def test_contract_change_during_render_cannot_reach_publication(self):
        report, _ = self.release_fixture(None)
        current_contract = {}

        def changed_contract(*_args):
            current_contract["schema"] = "changed during rendering"
            return {"success": True, "baseline_files": 7}

        with patch.object(rehearsal, "contracts", side_effect=lambda: dict(current_contract)), patch(
            "cloudflare.verify_import_views.verify_views", side_effect=changed_contract,
        ), patch.object(rehearsal, "publish") as publish, self.assertRaises(ValueError):
            rehearsal.verify_release(report)
        publish.assert_not_called()

    def test_source_change_during_render_cannot_reach_publication(self):
        report, _ = self.release_fixture(None)

        def changed_source(*_args):
            (Path(report["source_snapshot"]) / "data/source.json").write_bytes(b"changed during rendering")
            return {"success": True, "baseline_files": 7}

        with patch.object(rehearsal, "contracts", return_value={}), patch(
            "cloudflare.verify_import_views.verify_views", side_effect=changed_source,
        ), patch.object(rehearsal, "publish") as publish, self.assertRaises(ValueError):
            rehearsal.verify_release(report)
        publish.assert_not_called()

    def test_csv_restoration_preserves_manual_order_independently_of_normalized_key_order(self):
        source = self.root / "data"
        source.mkdir()
        name = "manually_added_matches.csv"
        fields = ["matchId", "date", "tournamentId", "roundName", "winnerName", "loserName"]
        rows = [dict(zip(fields, [key, "2026-11-09", "10", "Final", "Winner", "Loser"], strict=True))
                for key in ("z", "a")]
        with (source / name).open("w", encoding="utf-8", newline="") as handle:
            writer = csv.DictWriter(handle, fields, lineterminator="\r\n", quoting=csv.QUOTE_ALL)
            writer.writeheader()
            writer.writerows(rows)
        raw = b'\xef\xbb\xbf{"label":"\xc3\xb1","keep":true}\r\n'
        (source / "manual.json").write_bytes(raw)
        rehearsal.insert(self.db, "wtarg_tournaments", {"tournament_key": "manual:10:2026", "source": "manual",
                                                        "name": "Example", "updated_at": STAMP})
        for row in reversed(rows):
            rehearsal.insert(self.db, "wtarg_matches", {
                "source": "manual", "source_match_key": rehearsal.source_match_key(row, "manual"),
                "tournament_key": "manual:10:2026", "payload_json": json.dumps(row), "updated_at": STAMP,
            })
        for snapshot in rehearsal.source_snapshots(source, "import", STAMP, {"archive_index": [], "csv_sources": {}}):
            rehearsal.insert(self.db, "wta_snapshots", snapshot)
        self.db.commit()
        descriptors = rehearsal.fingerprints(source)
        restored = rehearsal.restore_sources(self.db, "import", self.local / "restoration", descriptors)
        with (restored / name).open(encoding="utf-8", newline="") as handle:
            self.assertEqual(list(csv.DictReader(handle)), rows)
        self.assertEqual((restored / "manual.json").read_bytes(), raw)
        self.assertTrue(all(item["content_and_order_equal"] for item in rehearsal.compare_sources(source, restored)))
        payload = json.dumps({"base64": base64.b64encode(b"tampered").decode("ascii")})
        self.db.execute("UPDATE wta_snapshots SET payload_json=? WHERE kind='wtarg:source_bytes' AND scope=?",
                        (payload, "import:manual.json:0"))
        self.db.commit()
        with self.assertRaisesRegex(ValueError, "failed checksum"):
            rehearsal.restore_sources(self.db, "import", self.local / "corrupt-restoration", descriptors)
        self.assertFalse((self.local / "corrupt-restoration/restored-data/manual.json").exists())

    def test_frozen_snapshot_is_reusable_and_corruption_is_never_overwritten(self):
        source = self.root / "data"
        source.mkdir()
        (source / "source.json").write_bytes(b'{"keep":true}\n')
        with patch.object(rehearsal.subprocess, "run", return_value=SimpleNamespace(stdout="abc123\n")) as git:
            frozen = rehearsal.freeze_sources(source)
            before = (frozen / "manifest.json").read_bytes()
            self.assertEqual(rehearsal.freeze_sources(source), frozen)
            self.assertEqual((frozen / "manifest.json").read_bytes(), before)
            self.assertEqual(git.call_count, 1)
            (frozen / "data/source.json").write_bytes(b"corrupted existing snapshot")
            with self.assertRaisesRegex(ValueError, "changed during snapshot"):
                rehearsal.freeze_sources(source)
        self.assertEqual((frozen / "data/source.json").read_bytes(), b"corrupted existing snapshot")
        self.assertEqual((source / "source.json").read_bytes(), b'{"keep":true}\n')

    def test_ranking_source_restores_from_logical_file_reference_without_sql_player_rows(self):
        output = self.local / "ranking-restoration"
        name, week = "wta_rankings_20_29.csv", "2026-11-09"
        fields = ["week_date", "id", "rank", "points", "player", "country", "dob"]
        payload = {"schema_version": 1, "series": "wta_singles", "week_date": week,
                   "fields": fields[1:], "rows": [["1", 1, None, "Original label", "ARG", ""]],
                   "raw_overrides": {"0": {"rank": "001", "points": "  "}}}
        body = rehearsal.json_text(payload).encode("utf-8")
        checksum = rehearsal.sha(body)
        archive = output / f"rankings/{week}-{checksum}.json"
        archive.parent.mkdir(parents=True)
        archive.write_bytes(body)
        self.add_snapshot("wtarg:source_file", f"import:{name}",
                          {"kind": "rankings", "fields": fields, "weeks": [week]})
        rehearsal.insert(self.db, "wtarg_ranking_weeks", {"series": "wta_singles", "week_date": week,
                          "status": "archived", "row_count": 1, "content_hash": checksum,
                          "archive_path": ranking_archive_reference(week, checksum)})
        self.db.commit()
        restored = rehearsal.restore_sources(self.db, "import", output, [{"name": name}])
        with (restored / name).open(encoding="utf-8", newline="") as handle:
            self.assertEqual(list(csv.DictReader(handle)), [dict(zip(fields,
                             [week, "1", "001", "  ", "Original label", "ARG", ""], strict=True))])
        self.assertEqual(self.db.execute("SELECT count(*) FROM wtarg_rankings").fetchone()[0], 0)
        self.db.execute("UPDATE wtarg_ranking_weeks SET archive_path=?",
                        (ranking_archive_reference(week, "0" * 64),))
        self.db.commit()
        with self.assertRaisesRegex(ValueError, "Invalid immutable ranking archive"):
            rehearsal.restore_sources(self.db, "import", output / "invalid", [{"name": name}])

    def test_source_change_during_freeze_cannot_create_an_accepted_manifest(self):
        source = self.root / "data"
        source.mkdir()
        path = source / "source.json"
        path.write_bytes(b'{"before":true}\n')
        original_copy = shutil.copy2

        def changing_copy(src, dst):
            original_copy(src, dst)
            path.write_bytes(b'{"after":true}\n')

        with patch.object(rehearsal.shutil, "copy2", side_effect=changing_copy), self.assertRaisesRegex(
            ValueError, "changed during snapshot",
        ):
            rehearsal.freeze_sources(source)
        self.assertEqual(list((self.local / "step3-sources").glob("*/manifest.json")), [])

    def test_inventory_and_contract_changes_are_rejected_before_database_writes(self):
        source = self.root / "data"
        source.mkdir()
        (source / "source.json").write_bytes(b'{"keep":true}\n')
        with patch.object(rehearsal.subprocess, "run", return_value=SimpleNamespace(stdout="abc123\n")):
            frozen = rehearsal.freeze_sources(source)
        mapping = self.root / "cloudflare/import-map.json"
        mapping.write_text('{"sources":{"different.json":{}}}', encoding="utf-8")
        with patch.object(rehearsal, "prepare_records") as prepare, self.assertRaisesRegex(ValueError, "inventory"):
            rehearsal.rehearse(frozen)
        prepare.assert_not_called()
        mapping.write_text('{"sources":{"source.json":{}}}', encoding="utf-8")
        with patch.object(rehearsal, "contracts", side_effect=[{"schema": "before"}, {"schema": "after"}]), \
                patch.object(rehearsal, "prepare_records", return_value={}), self.assertRaisesRegex(
                    ValueError, "code/schema changed",
                ):
            rehearsal.rehearse(frozen)
        self.assertEqual(list(self.local.glob("step3-imports/*/baseline.sqlite")), [])
        (frozen / "data/source.json").write_bytes(b"tampered frozen source")
        with patch.object(rehearsal, "prepare_records") as prepare, self.assertRaisesRegex(ValueError, "snapshot"):
            rehearsal.rehearse(frozen)
        prepare.assert_not_called()

    def test_forged_source_hash_is_rejected_before_output_creation_or_preparation(self):
        source = self.root / "data"
        source.mkdir()
        (source / "source.json").write_bytes(b'{"keep":true}\n')
        with patch.object(rehearsal.subprocess, "run", return_value=SimpleNamespace(stdout="abc123\n")):
            frozen = rehearsal.freeze_sources(source)
        manifest_path = frozen / "manifest.json"
        manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
        manifest["source_sha256"] = "0" * 64
        manifest_path.write_text(json.dumps(manifest), encoding="utf-8")
        (self.root / "cloudflare/import-map.json").write_text('{"sources":{"source.json":{}}}', encoding="utf-8")
        with patch.object(rehearsal, "contracts", return_value={}), patch.object(
            rehearsal, "prepare_records", side_effect=AssertionError("forged hash reached preparation"),
        ) as prepare, self.assertRaises(ValueError):
            rehearsal.rehearse(frozen)
        prepare.assert_not_called()
        self.assertFalse((self.local / "step3-imports").exists())


if __name__ == "__main__":
    unittest.main()
