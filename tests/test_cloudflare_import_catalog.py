"""Catalog import safety checks; all inputs and SQLite state are local temporary fixtures."""

import json
import shutil
import sqlite3
import unittest
from pathlib import Path
from tempfile import TemporaryDirectory

from canonical_data import PlayerIdentityIndex, canonical_tournament
from cloudflare.import_catalog import ImportCatalog, legacy_calendar_positions, reconcile_catalog_row_keys

ROOT = Path(__file__).resolve().parents[1]
STAMP = "2026-11-13T20:00:00Z"


class ImportCatalogTests(unittest.TestCase):
    def setUp(self):
        temporary = TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.data = Path(temporary.name)
        self.identities = PlayerIdentityIndex([
            {"player_key": "itf:800111", "display_name": "Existing Player", "itf_id": "800111"},
        ])
        for filename, value in {
            "wta_full_calendar_cache.json": {"items": []}, "itf_calendar_cache.json": {"items": []},
            "wta_pre_2016.json": [], "wta_missing_tournaments.json": [], "current_gs.json": {},
            "olympic_games.json": {}, "manual_calendar_entries.json": [], "calendar_snapshot.json": [],
            "tournament_draw_sizes.json": [], "tournament_snapshot.json": {}, "itf_event_filters_cache.json": {},
            "itf_player_details.json": [], "calendar_change_history.json": [],
        }.items():
            self.save(filename, value)

    def save(self, filename, value):
        (self.data / filename).write_text(json.dumps(value), encoding="utf-8")

    def test_calendar_changes_keep_their_keys_when_older_groups_expire(self):
        older = {"date": "2026-11-12", "changes": [{"name": "Earlier event", "actions": ["Added"]}]}
        change = {"name": "Upcoming event", "startDate": "2027-02-22", "actions": ["Added"]}
        legacy = {"date": "2026-11-13", "changes": [change]}

        def keys(history):
            self.save("calendar_change_history.json", history)
            rows = ImportCatalog(self.identities, STAMP).load(self.data).tables["wtarg_calendar_changes"]
            return [(row["change_key"], row["tournament_key"]) for row in rows]

        legacy_key = keys([legacy])[0]
        stable = {**legacy, "keyVersion": 2, "changes": [change, change]}
        stable_key = keys([older, stable])[1]
        self.assertNotEqual(stable_key, legacy_key)
        self.assertEqual(keys([stable]), [stable_key])
        self.assertNotEqual(keys([{**stable, "date": "2026-11-14"}]), [stable_key])

    @staticmethod
    def event(source, identifier, year, name):
        key = canonical_tournament({"tournamentId": identifier, "date": f"{year}-01-01",
                                    "tournamentName": name}, source).tournament_key
        return {"tournament_key": key, "source": source, "source_id": identifier,
                "season": year, "name": name, "updated_at": STAMP}

    def test_provider_id_and_season_reuse_authoritative_match_edition(self):
        old = self.event("wta", "1181", 2025, "Old Official Name")
        current = self.event("wta", "1181", 2026, "Full Official Event Name")
        catalog = ImportCatalog(self.identities, STAMP, [old, current])
        url = "https://www.wtatennis.com/tournaments/1181/renamed-slug/2026/player-list"
        key = catalog.event_key(url, {"name": "Short display name", "startDate": "2026-11-09"})
        self.assertEqual(key, current["tournament_key"])
        self.assertNotEqual(key, old["tournament_key"])
        row = next(row for row in catalog.tables["wtarg_tournaments"] if row["tournament_key"] == key)
        self.assertEqual(row["name"], "Full Official Event Name")
        self.assertIn("Short display name", row["payload_json"])
        self.assertEqual(catalog.tables["wtarg_tournament_sources"][0]["source_url"], url)

    def test_reused_ambiguous_provider_ids_do_not_merge_unverified_names(self):
        first = self.event("wta", "20", 2026, "First Edition")
        second = self.event("wta", "20", 2026, "Second Edition")
        catalog = ImportCatalog(self.identities, STAMP, [first, second])
        key = catalog.event_key("wta:20:2026", {"name": "Unknown rename"})
        self.assertTrue(key.startswith("legacy:"))
        self.assertNotIn(key, {first["tournament_key"], second["tournament_key"]})
        self.assertEqual(catalog.event_key("wta:20:2026"), key)
        self.assertEqual(catalog.counts["unresolved_editions"], 1)
        self.assertTrue(catalog.warnings)
        exact = catalog.event_key("https://www.wtatennis.com/tournaments/20/a/2026/player-list",
                                  {"name": "First Edition"})
        self.assertEqual(exact, first["tournament_key"])

    def test_itf_numeric_crosswalk_links_calendar_key_without_inventing_numeric_id(self):
        self.save("itf_event_filters_cache.json", {"w-itf-bra-2026-019": 1100205596})
        self.save("itf_calendar_cache.json", {"year": 2026, "items": [{
            "tournamentKey": "W-ITF-BRA-2026-019", "name": "W15 Sao Carlos", "category": "W15",
            "startDate": "2026-11-09T00:00:00", "endDate": "2026-11-15T00:00:00",
        }]})
        known = self.event("itf", "1100205596", 2026, "W15 São Carlos")
        catalog = ImportCatalog(self.identities, STAMP, [known]).load(self.data)
        self.assertEqual(catalog.event_key("w-itf-bra-2026-019"), known["tournament_key"])
        aliases = catalog.tables["wtarg_tournament_sources"]
        self.assertTrue(all(row["event_id"] == "1100205596" for row in aliases))
        unknown = catalog.event_key("w-itf-arg-2026-999", {"name": "Unknown Numeric ID"})
        row = next(row for row in catalog.tables["wtarg_tournaments"] if row["tournament_key"] == unknown)
        self.assertEqual(row["source_id"], "w-itf-arg-2026-999")

    def test_calendar_reordering_preserves_published_evidence_and_updates_real_changes(self):
        def edition(number, is_itf):
            return {"name": f"Event {number}", "category": "W15", "startDate": "2026-11-09",
                    "tournamentKey": f"w-itf-arg-2026-{number:03d}"} if is_itf else {
                "year": 2026, "tournamentGroup": {"id": number, "name": f"Event {number}"},
                "startDate": "2026-11-09", "endDate": "2026-11-15", "level": "WTA 250",
            }

        names = ("wta_full_calendar_cache.json", "itf_calendar_cache.json")
        for name in names:
            is_itf = name.startswith("itf")
            first, second, new = (edition(number, is_itf) for number in (100, 101, 102))
            duplicate = {**first, "surface": "Hard"}
            self.save(name, {"items": [first, second, duplicate]})
            original = ImportCatalog(self.identities, STAMP).load(self.data).tables
            positions = legacy_calendar_positions(self.data)
            self.assertEqual(ImportCatalog(self.identities, STAMP).load(self.data, positions).tables, original)
            self.save(name, {"items": [new, second, first, duplicate]})
            reordered = ImportCatalog(self.identities, STAMP).load(self.data, positions).tables
            for table in ("wtarg_tournaments", "wtarg_tournament_sources"):
                self.assertEqual(len(reordered[table]), len(original[table]) + 1)
                self.assertTrue(all(row in reordered[table] for row in original[table]))
            self.save(name, {"items": [new, {**second, "surface": "Clay"}, first, duplicate]})
            changed = ImportCatalog(self.identities, STAMP).load(self.data, positions).tables
            for table in ("wtarg_tournaments", "wtarg_tournament_sources"):
                delta = [row for row in changed[table] if row not in reordered[table]]
                self.assertEqual(len(delta), 1)
                self.assertIn("Clay", delta[0]["payload_json"])

    def test_draw_size_prune_keeps_existing_source_keys_and_real_edits(self):
        filename = "tournament_draw_sizes.json"
        rows = [{"source": "ITF", "date": "2026-11-09", "tournamentName": name, "mainDrawSize": 32}
                for name in ("Expired", "Unchanged", "Corrected", "Added")]
        before, after = self.data / "before", self.data / "after"
        self.save(filename, rows[:3])
        shutil.copytree(self.data, before, ignore=shutil.ignore_patterns("before", "after"))
        self.save(filename, [{**rows[2], "mainDrawSize": 48}, rows[1], rows[3]])
        shutil.copytree(self.data, after, ignore=shutil.ignore_patterns("before", "after"))
        keys = reconcile_catalog_row_keys(before, after, None)

        def source_rows(path, row_keys=None):
            tables = ImportCatalog(self.identities, STAMP).load(path, catalog_row_keys=row_keys).tables
            return {row["source_event_key"]: row for row in tables["wtarg_tournament_sources"]}

        original, candidate = source_rows(before), source_rows(after, keys)
        self.assertEqual(candidate[f"{filename}:1"], original[f"{filename}:1"])
        self.assertEqual(candidate[f"{filename}:2"]["tournament_key"], original[f"{filename}:2"]["tournament_key"])
        self.assertIn('"mainDrawSize":48', candidate[f"{filename}:2"]["payload_json"])
        self.assertNotIn(f"{filename}:0", candidate)
        self.assertIn(f"{filename}:stable:1", candidate)

        self.save(filename, [rows[1], rows[0]])
        next_keys = reconcile_catalog_row_keys(after, self.data, keys)
        following = source_rows(self.data, next_keys)
        self.assertEqual(following[f"{filename}:1"], candidate[f"{filename}:1"])
        self.assertIn(f"{filename}:stable:2", following)
        self.assertNotIn(f"{filename}:stable:1", following)

    def test_compact_catalogs_preserve_mixed_sources_draw_sizes_manual_and_profile_evidence(self):
        self.save("wta_missing_tournaments.json", [
            ["Legacy ITF", "/en/tournament/old/arg/2000/w-witf-arg-01a-2000/", "WITF",
             "18 Sep to 24 Sep 2000", "Buenos Aires", "Clay", "C"],
            ["Legacy Slam", "/en/tournament/slam/aus/2000/w-sl-aus-01a-2000/", "SL", "17 Jan to 30 Jan 2000",
             "Melbourne", "Hard", "H"],
        ])
        self.save("current_gs.json", {"year": 2026, "startDate": "2026-06-29", "tournamentName": "Wimbledon",
                                      "tournamentLink": "wimbledon/gbr/2026/w-sl-gbr-2026-001/"})
        self.save("manual_calendar_entries.json", [{"name": "Manual Cup", "startDate": "2026-11-16",
                                                    "country": "JPN", "correction": "must survive"}])
        self.save("calendar_snapshot.json", {
            "fields": ["name", "source", "tournamentId", "startDate", "mainDrawSize"],
            "weeks": {"Week of November 16": [["Upcoming", "WTA", 2076, "2026-11-16", 32]]},
        })
        self.save("tournament_draw_sizes.json", [["WTA", "2026-11-16", "Upcoming", "2076", "WTA 125", 32, 16,
                                                  "Exact point-rule context"]])
        profiles = [{"playerId": "800111", "birthYear": 2006, "playHand": "Unknown"},
                    {"playerId": "800999", "birthYear": 2008, "backHandStyle": "Two Handed"}]
        self.save("itf_player_details.json", profiles)
        self.save("calendar_change_history.json", [{"date": "2026-11-13", "changes": [
            {"name": "Changed Event", "startDate": "2027-01-25", "actions": ["Added"]},
        ]}])
        catalog = ImportCatalog(self.identities, STAMP).load(self.data)
        rows = catalog.tables
        self.assertEqual(catalog.counts["wta_missing_tournaments.json"], 2)
        self.assertEqual(catalog.counts["unresolved_player_details"], 1)
        sources = {row["name"]: row["source"] for row in rows["wtarg_tournaments"]}
        self.assertEqual(sources["Legacy ITF"], "itf")
        self.assertEqual(sources["Legacy Slam"], "grand_slam")
        self.assertEqual(sources["Wimbledon"], "grand_slam")
        self.assertIn("must survive", packed_rows(rows["wtarg_tournaments"]))
        self.assertIn("Exact point-rule context", packed_rows(rows["wtarg_tournaments"]))
        profile_states = [row for row in rows["wtarg_source_state"] if row["source"] == "itf_player_details"]
        self.assertEqual([json.loads(row["payload_json"])["profile"] for row in profile_states], profiles)
        self.assertNotIn("dob", json.loads(profile_states[0]["payload_json"])["profile"])
        self.assertIsNone(json.loads(profile_states[1]["payload_json"])["player_key"])
        self.assertEqual(rows["wtarg_calendar_changes"][0]["detected_at"], "2026-11-13")
        with sqlite3.connect(":memory:") as db:
            db.execute("PRAGMA foreign_keys=ON")
            db.executescript((ROOT / "cloudflare/schema.sql").read_text(encoding="utf-8"))
            for table, values in rows.items():
                for row in values:
                    db.execute(f"INSERT INTO {table} ({','.join(row)}) VALUES ({','.join('?' for _ in row)})",
                               tuple(row.values()))
            self.assertEqual(db.execute("PRAGMA foreign_key_check").fetchall(), [])


def packed_rows(rows):
    return json.dumps(rows, ensure_ascii=False)


if __name__ == "__main__":
    unittest.main()
