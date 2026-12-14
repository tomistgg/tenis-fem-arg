import csv
import json
import sqlite3
import unittest
from datetime import UTC, datetime
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import patch

from canonical_data import MATCH_SOURCES, RANKING_FILENAMES, PlayerIdentityIndex
from cloudflare import assess_import
from cloudflare.import_catalog import ImportCatalog

ROOT = Path(__file__).resolve().parents[1]
STAMP = datetime(2026, 11, 13, 12, tzinfo=UTC)


class AssessmentTests(unittest.TestCase):
    def setUp(self):
        self.temporary = TemporaryDirectory()
        self.addCleanup(self.temporary.cleanup)
        self.root = Path(self.temporary.name)
        self.data = self.root / "data"
        self.data.mkdir()
        self.schema = ROOT / "cloudflare" / "schema.sql"
        self.mapping = self.root / "import-map.json"
        self.players = [
            {"player_key": "wta:1", "display_name": "Alice", "country": "ARG", "wta_id": "1",
             "itf_id": "800111111", "aliases": ["Shared Name"]},
            {"player_key": "wta:2", "display_name": "Beth", "country": "BRA", "wta_id": "2",
             "aliases": ["Shared Name"]},
            {"player_key": "wta:3", "display_name": "Carla", "wta_id": "3"},
            {"player_key": "wta:4", "display_name": "Dana", "wta_id": "4"},
        ]
        self.save("player_aliases_wta_itf.json", self.players)
        for filename, rows in zip(RANKING_FILENAMES, [
            [["2026-10-26", "1", "2", "", "Alice", "ARG", ""]],
            [["2026-11-02", "1", "1", "0", "Alice", "ARG", ""]],
            [["2026-11-09", "1", "1", "100", "Alice", "ARG", ""],
             ["2026-11-09", "2", "2", "50", "Beth", "BRA", ""]], [],
        ], strict=True):
            with (self.data / filename).open("w", encoding="utf-8", newline="") as handle:
                writer = csv.writer(handle)
                writer.writerow(["week_date", "id", "rank", "points", "player", "country", "dob"])
                writer.writerows(rows)
        fields = ["matchId", "date", "tournamentId", "tournamentName", "tournamentCategory", "surface", "draw",
                  "roundName", "result", "winnerId", "winnerName", "winnerCountry", "loserId", "loserName"]
        single = ["LS001", "2026-11-09", "100", "Example", "WTA 250", "Clay", "M", "Final", "6-2 6-3",
                  "1", "Alice", "ARG", "2", "Beth"]
        doubles = ["UUID1", "2026-11-09", "TIE1", "BJK Cup", "BJK Cup", "Clay", "Main Draw", "Final",
                   "6-3 6-4", "TEAM-UUID-A", "Alice / Beth", "ARG", "TEAM-UUID-B", "Carla / Dana"]
        for filename in MATCH_SOURCES:
            with (self.data / filename).open("w", encoding="utf-8", newline="") as handle:
                writer = csv.writer(handle)
                writer.writerow(fields)
                if filename == "wta_matches_arg.csv":
                    writer.writerow(single)
                if filename == "bjkc_matches_arg.csv":
                    writer.writerow(doubles)
        self.save("entry_lists_cache.json", {
            "fields": ["name", "player_id"],
            "w-itf-example": {"MAIN": [["Unlisted Player", "800999999"], ["(Special Exempt)", ""]]},
        })
        self.save("itf_wtn_cache.json", {
            "800111111": {"wtn": 10, "main_draw_observations": {"event": {"wtn": 9}}},
            "800999999": {"wtn": 11}, "800999998": {"no_wtn_checked_at": "2026-11-01"},
        })
        self.save("entry_withdrawals.json", {"event": {"withdrawals": [{}], "last_seen": {"1": {}}}})
        self.mapping.write_text(json.dumps({"schema_version": 1, "sources": {
            path.name: {"family": "test", "destinations": [], "mode": "normalize", "retention": "test"}
            for path in self.data.iterdir()
        }}), encoding="utf-8")

    def save(self, name, value):
        (self.data / name).write_text(json.dumps(value), encoding="utf-8")

    def run_assessment(self):
        return assess_import.assess(self.data, self.schema, self.mapping, recent_weeks=1, now=STAMP)

    def test_inventory_recognizes_optional_retired_sources_without_weakening_diagnostics(self):
        manifest = assess_import.read_json(self.mapping)
        retired, unknown, active = "ao27_md_race.json", "unknown.json", "player_aliases_wta_itf.json"
        description = {"family": "configuration", "retention": "legacy_checkpoint_recovery"}
        manifest["retired_sources"] = {retired: description}
        self.save(retired, {"original": True})
        self.save(unknown, {})
        sources = assess_import.fingerprints(self.data)
        for present in (False, True):
            with self.subTest(retired_present=present):
                selected = [item for item in sources
                            if item["name"] != unknown and (present or item["name"] != retired)]
                rows, findings = assess_import.inventory(self.data, manifest, selected)
                self.assertEqual(findings, [])
                mappings = {item["name"]: item["mapping"] for item in rows}
                self.assertEqual(mappings.get(retired), description if present else None)
                invalid = [item for item in selected if item["name"] != active]
                invalid.extend(item for item in sources if item["name"] == unknown)
                _, findings = assess_import.inventory(self.data, manifest, invalid)
                self.assertEqual(set(findings), {f"Mapped source is missing: {active}",
                                                 f"Source needs an import mapping: {unknown}"})

    def test_measurements_preserve_null_points_ambiguity_and_sources(self):
        before = assess_import.fingerprints(self.data)
        report = self.run_assessment()
        self.assertEqual(assess_import.fingerprints(self.data), before)
        self.assertTrue(report["sources_unchanged"])
        self.assertEqual(report["rankings"]["missing_points_preserved_as_null"], 1)
        self.assertEqual(report["rankings"]["archive"]["files"], 3)
        self.assertEqual(report["identities"]["ambiguous_names"], 1)
        recent = report["scenarios"]["recent_weeks"]
        self.assertEqual(recent["tables"]["wtarg_rankings"]["rows"], 2)
        self.assertEqual(report["scenarios"]["all_ranking_history"]["tables"]["wtarg_rankings"]["rows"], 4)
        self.assertEqual(recent["tables"]["wtarg_matches"]["rows"], 2)
        self.assertEqual(recent["tables"]["wtarg_match_participants"]["rows"], 6)
        self.assertEqual(recent["tables"]["wtarg_entries"]["rows"], 0)
        self.assertIn("operational", " ".join(recent["not_measured"]).lower())
        self.assertGreaterEqual(recent["write_budget"]["model_with_index_entries"], recent["data_rows"])
        self.assertGreater(report["remaining_input_budget"]["planning_allowance_bytes"], 0)

    def test_source_ids_remain_unresolved_and_doubles_team_ids_are_not_player_ids(self):
        report = self.run_assessment()
        reconciliation = report["reconciliation"]
        self.assertEqual(reconciliation["unresolved_entry_rows"], 2)
        self.assertEqual(reconciliation["wtn_unknown_canonical_ids"], 2)
        self.assertEqual(reconciliation["wtn_explicit_negative_observations"], 1)
        self.assertEqual(reconciliation["wtn_draw_observations"], 1)
        with sqlite3.connect(":memory:") as db:
            db.execute("PRAGMA foreign_keys = ON")
            db.executescript(self.schema.read_text(encoding="utf-8"))
            assess_import.populate_core(
                db, PlayerIdentityIndex(self.players), self.players, self.data, STAMP.isoformat(),
            )
            self.assertEqual(db.execute(
                "SELECT count(*) FROM wtarg_match_participants WHERE source = 'bjkc' AND player_key IS NOT NULL",
            ).fetchone()[0], 4)
            self.assertEqual(db.execute(
                "SELECT count(*) FROM wtarg_match_participants WHERE source_player_id LIKE 'TEAM-%'",
            ).fetchone()[0], 0)
            self.assertEqual(db.execute("SELECT count(*) FROM wtarg_player_ids").fetchone()[0], 5)

    def test_repeated_canonical_identity_in_a_week_is_rejected_without_dropping_a_row(self):
        self.players[0]["additional_wta_ids"] = ["5"]
        self.save("player_aliases_wta_itf.json", self.players)
        with (self.data / RANKING_FILENAMES[2]).open("a", encoding="utf-8", newline="") as handle:
            csv.writer(handle).writerow(["2026-11-09", "5", "3", "20", "Alice old ID", "ARG", ""])
        with self.assertRaisesRegex(ValueError, "Repeated ranking identity"):
            self.run_assessment()

    def test_published_wta_key_is_preserved_in_matches_and_catalog(self):
        path = self.data / "wta_matches_arg.csv"
        with path.open(encoding="utf-8", newline="") as handle:
            reader = csv.DictReader(handle)
            fields, match = reader.fieldnames, next(reader)
        match.update(tournamentId="1118", tournamentName="Quito Open - Quito")
        with path.open("w", encoding="utf-8", newline="") as handle:
            writer = csv.DictWriter(handle, fieldnames=fields)
            writer.writeheader()
            writer.writerow(match)

        published = "wta:1118:2026:quito-open-quito-ecu"
        identities = PlayerIdentityIndex(self.players)
        with sqlite3.connect(":memory:") as db:
            db.row_factory = sqlite3.Row
            db.execute("PRAGMA foreign_keys = ON")
            db.executescript(self.schema.read_text(encoding="utf-8"))
            assess_import.populate_core(db, identities, self.players, self.data, STAMP.isoformat())
            stored_match = db.execute("SELECT tournament_key FROM wtarg_matches WHERE source='wta'").fetchone()
            self.assertEqual(stored_match["tournament_key"], published)
            stored_event = db.execute("SELECT * FROM wtarg_tournaments WHERE tournament_key=?", (published,)).fetchone()

        url = "https://www.wtatennis.com/tournaments/1118/quito-125/2026/player-list"
        for existing in ([], [stored_event]):
            with self.subTest(has_matches=bool(existing)):
                catalog = ImportCatalog(identities, STAMP.isoformat(), existing)
                self.assertEqual(catalog.event_key(url, {"name": match["tournamentName"]}), published)
                source = catalog.tables["wtarg_tournament_sources"][0]
                self.assertEqual(source["tournament_key"], published)
                self.assertEqual(source["source_event_key"], url)

    def test_qualifying_doubles_preserve_their_draw_code(self):
        path = self.data / "bjkc_matches_arg.csv"
        with path.open(encoding="utf-8", newline="") as handle:
            reader = csv.DictReader(handle)
            fields, rows = reader.fieldnames, list(reader)
        rows[0]["draw"] = "QD"
        with path.open("w", encoding="utf-8", newline="") as handle:
            writer = csv.DictWriter(handle, fieldnames=fields)
            writer.writeheader()
            writer.writerows(rows)
        with sqlite3.connect(":memory:") as db:
            db.executescript(self.schema.read_text(encoding="utf-8"))
            assess_import.populate_core(
                db, PlayerIdentityIndex(self.players), self.players, self.data, STAMP.isoformat(),
            )
            self.assertEqual(db.execute(
                "SELECT draw_code, discipline FROM wtarg_matches WHERE source = 'bjkc'",
            ).fetchone(), ("QD", "D"))

    def test_source_changes_prevent_accepting_an_inconsistent_assessment(self):
        original = assess_import.measure_capacity
        calls = 0

        def changing_source(*args, **kwargs):
            nonlocal calls
            result = original(*args, **kwargs)
            calls += 1
            if calls == 2:
                path = self.data / "entry_withdrawals.json"
                path.write_text(path.read_text(encoding="utf-8") + "\n", encoding="utf-8")
            return result

        with (
            patch.object(assess_import, "measure_capacity", side_effect=changing_source),
            self.assertRaisesRegex(ValueError, "changed during assessment"),
        ):
            self.run_assessment()

    def test_output_cannot_overwrite_sources_and_failed_serialization_keeps_previous_report(self):
        with patch.object(assess_import, "ROOT", self.root):
            with self.assertRaisesRegex(ValueError, "cloudflare/.local"):
                assess_import.save_report({}, self.data / "entry_lists_cache.json", self.data)
            output = self.root / "cloudflare" / ".local" / "assessment.json"
            assess_import.save_report({"previous": True}, output, self.data)
            with self.assertRaises(ValueError):
                assess_import.save_report({"invalid": float("nan")}, output, self.data)
            self.assertEqual(json.loads(output.read_text(encoding="utf-8")), {"previous": True})
            self.assertEqual(list(output.parent.iterdir()), [output])


if __name__ == "__main__":
    unittest.main()
