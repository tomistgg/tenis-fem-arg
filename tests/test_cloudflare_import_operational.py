"""Operational import integrity checks use temporary source trees and local SQLite only."""

import json
import sqlite3
import unittest
from pathlib import Path
from tempfile import TemporaryDirectory

from canonical_data import PlayerIdentityIndex
from cloudflare.import_operational import normalize_operational

ROOT = Path(__file__).resolve().parents[1]
STAMP = "2026-11-13T12:00:00Z"
EVENT = "w-itf-arg-2026-010"


class OperationalImportTests(unittest.TestCase):
    def setUp(self):
        temporary = TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.directory = Path(temporary.name)
        self.identities = PlayerIdentityIndex([
            {"player_key": "itf:8001", "display_name": "Alice One", "itf_id": "8001", "country": "ARG"},
        ])
        self.events = {}
        for name in (
            "entry_lists_cache", "entry_withdrawals", "itf_acceptance_state", "itf_wtn_entry_lists_seen",
            "itf_wtn_cache", "wtn_singles_draw_history", "draws_store_cache", "main_draw_wtn_gm", "cache_state",
        ):
            self.save(name, {})
        for name in ("tstrength_cache", "draw_fetch_errors", "itf_blocked_responses", "main_draw_wtn_errors"):
            self.save(name, [])

    def save(self, name, value):
        (self.directory / f"{name}.json").write_text(json.dumps(value), encoding="utf-8")

    def event_key(self, key, metadata=None):
        self.events[key] = metadata
        return key

    def normalize(self):
        return normalize_operational(self.directory, self.identities, self.event_key, STAMP)

    def database(self, result):
        database = sqlite3.connect(":memory:")
        self.addCleanup(database.close)
        database.execute("PRAGMA foreign_keys=ON")
        database.executescript((ROOT / "cloudflare/schema.sql").read_text(encoding="utf-8"))
        database.execute("INSERT INTO wtarg_players(player_key,display_name,name_key,updated_at) VALUES (?,?,?,?)",
                         ("itf:8001", "Alice One", "alice one", STAMP))
        for event in self.events:
            database.execute("INSERT INTO wtarg_tournaments(tournament_key,source,name,updated_at) VALUES (?,?,?,?)",
                             (event, "itf", event, STAMP))
        for table, rows in result["tables"].items():
            for row in rows:
                columns = ",".join(row)
                parameters = ",".join("?" for _ in row)
                database.execute(f"INSERT INTO {table} ({columns}) VALUES ({parameters})", tuple(row.values()))
        self.assertEqual(database.execute("PRAGMA foreign_key_check").fetchall(), [])
        return database

    def test_entry_placeholders_source_only_players_and_consumption_markers_survive(self):
        rows = [
            {"name": "Special Exempt", "type": "MAIN", "player_id": "", "pos": "1"},
            {"name": "Special Exempt", "type": "MAIN", "player_id": "", "pos": "2"},
            {"name": "Alice One", "type": "QUAL", "player_id": "8009", "rank": "ITF 72", "priority": "2"},
        ]
        self.save("entry_lists_cache", {EVENT: rows})
        self.save("itf_wtn_entry_lists_seen", {EVENT: {"first_seen": "2026-10-30", "observed_on": "2026-10-23"}})
        self.save("itf_acceptance_state", {EVENT: {
            "last_fetched_date": "2026-11-13", "last_fetched_midday_date": "2026-11-12",
        }})
        result = self.normalize()
        entries = result["tables"]["wtarg_entries"]
        self.assertEqual(len({row["row_key"] for row in entries}), 3)
        self.assertIsNone(entries[2]["player_key"])
        self.assertIsNone(entries[2]["entry_rank"])
        self.assertEqual(json.loads(entries[2]["payload_json"]), rows[2])
        self.assertFalse(result["tables"]["wtarg_entry_lists"][0]["is_complete"])
        database = self.database(result)
        database.execute("DELETE FROM wtarg_entries")
        database.execute("DELETE FROM wtarg_entry_lists")
        self.assertEqual(database.execute(
            "SELECT wtn_observed_on,wtn_consumed_at FROM wtarg_source_state WHERE source='wtarg:wtn_publication'",
        ).fetchone(), ("2026-10-23", "2026-10-30"))

    def test_withdrawal_dates_stay_date_only_and_baselines_do_not_become_current_entries(self):
        player = {"name": "Alice One", "player_id": "8001", "type": "QUAL", "date": "2026-11-01"}
        self.save("entry_withdrawals", {EVENT: {"withdrawals": [player], "last_seen": {"id:8001": player}}})
        result = self.normalize()
        changes = result["tables"]["wtarg_entry_changes"]
        self.assertEqual([row["action"] for row in changes], ["withdrawn", "baseline"])
        self.assertTrue(all(row["detected_at"] is None for row in changes))
        self.assertEqual(changes[0]["provider_date"], "2026-11-01")
        self.assertEqual(result["counts"]["withdrawal_baselines"], 1)
        self.assertFalse(result["tables"].get("wtarg_entries"))
        self.database(result)

    def test_draw_publication_closes_lists_with_the_existing_itf_no_arg_exception(self):
        wta_key = "https://www.wtatennis.com/tournaments/1181/sopo-125/2026/player-list"
        for marker in ("main_draw_available_date", "qualifying_draw_available_date"):
            for key, country, expected in (
                (wta_key, "ARG", 0), (wta_key, "BRA", 0),
                (EVENT, "ARG", 0), (EVENT, "BRA", 1), (EVENT.upper(), "ARG", 0),
            ):
                with self.subTest(marker=marker, key=key, country=country):
                    self.save("entry_lists_cache", {key: [
                        {"name": "Observed Player", "country": country, "type": "ALT"},
                    ]})
                    self.save("itf_acceptance_state", {key.lower() if key.startswith("W-ITF-") else key: {
                        marker: "2026-11-12",
                    }})
                    row = self.normalize()["tables"]["wtarg_entry_lists"][0]
                    self.assertEqual(row["is_open"], expected)
                    self.assertEqual(json.loads(row["payload_json"])["acceptance"][marker], "2026-11-12")
        self.save("entry_lists_cache", {EVENT: []})
        self.save("itf_acceptance_state", {EVENT: {"qualifying_draw_available_date": "2026-11-12"}})
        self.assertEqual(self.normalize()["tables"]["wtarg_entry_lists"][0]["is_open"], 0)
        self.save("itf_acceptance_state", {EVENT: {}})
        self.assertEqual(self.normalize()["tables"]["wtarg_entry_lists"][0]["is_open"], 1)

    def test_legacy_profile_dates_are_normalized_but_entry_fetch_dates_are_not_observations(self):
        self.save("itf_wtn_cache", {
            "8001": {"name": "Alice One", "wtn": 12.5, "source": "profile", "retrieved_at": "2026-11-01"},
            "8009": {"name": "Unknown", "wtn": 15, "source": "entry_list", "retrieved_at": "2026-11-02"},
            "8008": {"name": "Negative", "no_wtn_checked_at": "2026-11-02"},
        })
        result = self.normalize()
        rows = result["tables"]["wtarg_player_wtn"]
        self.assertEqual((rows[0]["value"], rows[0]["observed_on"]), (12.5, "2026-11-01"))
        self.assertEqual((rows[1]["value"], rows[1]["observed_on"]), (None, None))
        self.assertEqual(json.loads(rows[1]["payload_json"])["wtn"], 15)
        self.assertIsNone(rows[1]["player_key"])
        self.assertEqual(result["counts"]["negative_wtn_observations"], 1)
        self.assertEqual(result["counts"]["legacy_profile_dates_normalized"], 1)
        self.database(result)

    def test_multweek_draws_and_orphan_observations_do_not_invent_roster_dates(self):
        player = {"pos": 1, "name": "ONE, Alice", "itf_id": "8001", "wtn": "11.1"}
        main = {"players": [player], "draw_size": 2, "matches": [], "num_rounds": 1}
        self.save("wtn_singles_draw_history", {EVENT: {"meta": {"startDate": "2026-11-09"}, "draws": {"MDS": main}}})
        self.save("draws_store_cache", {EVENT: {"draws": {"MDS": main, "MDS_W1": main,
                                                       "MDD": {"players": [{"pos": 1, "name": "A / B", "wtn": 99}]}}}})
        self.save("itf_wtn_cache", {"8001": {
            "name": "Alice One", "main_draw_observations": {
                EVENT: {"wtn": 11.5, "source": "profile", "retrieved_at": "2026-11-10"},
                "w-itf-old-2026-001": {"wtn": 11, "source": "entry_list", "observed_on": "2026-09-01"},
            },
        }})
        result = self.normalize()
        evidence = result["tables"]["wtarg_draw_wtn"]
        self.assertEqual(len(evidence), 2)
        first = next(row for row in evidence if row["week_number"] == 0)
        second = next(row for row in evidence if row["week_number"] == 1)
        self.assertEqual(first["value"], 11.5)
        self.assertEqual(len(json.loads(first["payload_json"])["evidence"]), 2)
        self.assertIsNone(second["value"])
        self.assertEqual(second["status"], "unresolved")
        self.assertTrue(all(row["draw_code"] in {"MDS", "QS"} for row in evidence))
        self.assertEqual(result["counts"]["nested_wtn_observations"], 2)
        draws = result["tables"]["wtarg_draws"]
        versions = [row["version"] for row in draws if row["draw_code"] == "MDS" and not row["week_number"]]
        self.assertEqual(versions, [1, 2])
        self.database(result)

    def test_complete_metrics_freeze_and_partial_metrics_remain_waiting_without_leases(self):
        complete = {"name": "Example", "wtn_gm": 13, "playerCount": 2, "wtnPlayerCount": 2,
                    "status": "complete", "rosterHash": "saved-roster", "observedOn": "2026-11-12"}
        pending = {**complete, "wtnPlayerCount": 1, "status": "pending"}
        self.save("main_draw_wtn_gm", {EVENT: complete, "w-itf-old-2026-001": pending})
        result = self.normalize()
        metrics = result["tables"]["wtarg_tournament_metrics"]
        self.assertEqual([row["frozen"] for row in metrics], [1, 0])
        job = result["tables"]["wtarg_jobs"][0]
        self.assertEqual((job["discipline"], job["draw_code"], job["status"]), ("S", "MDS", "waiting"))
        self.assertNotIn("lease_token", job)
        database = self.database(result)
        self.assertEqual(database.execute("SELECT lease_token,lease_until FROM wtarg_jobs").fetchone(), (None, 0))
        self.save("main_draw_wtn_gm", {EVENT: {**pending, "status": "complete"}})
        with self.assertRaisesRegex(ValueError, "full roster coverage"):
            self.normalize()

    def test_missing_names_invalid_observations_and_oversize_rows_fail_before_publication(self):
        self.save("entry_lists_cache", {EVENT: [{"name": "", "type": "MAIN"}]})
        with self.assertRaisesRegex(ValueError, "observed name"):
            self.normalize()
        self.save("entry_lists_cache", {})
        self.save("itf_wtn_cache", {"8001": {"wtn": 41, "source": "profile", "retrieved_at": "2026-11-01"}})
        with self.assertRaisesRegex(ValueError, "WTN"):
            self.normalize()
        self.save("itf_wtn_cache", {})
        self.save("cache_state", {"files": {"large.json": {"legacy": "é" * 950000}}})
        with self.assertRaisesRegex(ValueError, "payload guard"):
            self.normalize()


if __name__ == "__main__":
    unittest.main()
