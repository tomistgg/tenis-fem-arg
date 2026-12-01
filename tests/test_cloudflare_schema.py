"""Safety contracts for the local WTARG D1 schema draft; never calls Cloudflare."""

from __future__ import annotations

import json
import sqlite3
import unittest
from pathlib import Path

SCHEMA = (Path(__file__).resolve().parents[1] / "cloudflare" / "schema.sql").read_text(encoding="utf-8")
STAMP = "2026-11-13T12:00:00Z"


class CloudflareSchemaTest(unittest.TestCase):
    def setUp(self):
        self.db = sqlite3.connect(":memory:")
        self.addCleanup(self.db.close)
        self.db.execute("PRAGMA foreign_keys = ON")
        self.db.executescript(SCHEMA)

    def insert(self, table, **values):
        columns = ", ".join(values)
        placeholders = ", ".join("?" for _ in values)
        self.db.execute(f"INSERT INTO {table} ({columns}) VALUES ({placeholders})", tuple(values.values()))

    def player(self, key="wta:1", name="Player One"):
        self.insert("wtarg_players", player_key=key, display_name=name, name_key=name.casefold(), updated_at=STAMP)

    def event(self, key="wta:10:2026:example"):
        self.insert("wtarg_tournaments", tournament_key=key, source="wta", source_id="10", season=2026,
                    name="Example", updated_at=STAMP)
        return key

    def test_schema_is_additive_and_repeatable_without_modifying_shared_data(self):
        self.db.execute("CREATE TABLE wta_players (player_id TEXT PRIMARY KEY, profile_json TEXT)")
        self.db.execute("INSERT INTO wta_players VALUES ('999', '{\"keep\":true}')")
        self.db.executescript(SCHEMA)
        self.db.executescript(SCHEMA)
        self.assertEqual(self.db.execute("SELECT * FROM wta_players").fetchall(), [("999", '{"keep":true}')])
        count = self.db.execute("SELECT count(*) FROM sqlite_schema WHERE type = 'table' AND name LIKE 'wtarg_%'")
        self.assertEqual(count.fetchone()[0], 19)

    def test_source_ids_have_one_owner_while_ambiguous_aliases_remain_distinct(self):
        self.player()
        self.player("itf:8002", "Player Two")
        self.insert("wtarg_player_ids", source="itf", source_id="800123", player_key="wta:1", is_primary=1)
        self.insert("wtarg_player_ids", source="itf", source_id="800124", player_key="wta:1", is_primary=0)
        for player in ("wta:1", "itf:8002"):
            self.insert("wtarg_player_aliases", player_key=player, alias="Shared Name", normalized_alias="shared name")
        self.assertEqual(self.db.execute("SELECT count(*) FROM wtarg_player_aliases").fetchone()[0], 2)
        for values in (
            {"source": "itf", "source_id": "800123", "player_key": "itf:8002"},
            {"source": "itf", "source_id": "800125", "player_key": "wta:1", "is_primary": 1},
            {"source": "wta", "source_id": "unknown", "player_key": "wta:1"},
            {"source": "itf", "source_id": "800126", "player_key": "missing"},
        ):
            with self.subTest(values=values), self.assertRaises(sqlite3.IntegrityError):
                self.insert("wtarg_player_ids", **values)

    def test_rankings_preserve_unknown_points_and_unresolved_itf_names_without_guessing(self):
        self.player()
        for series in ("wta_singles", "itf_singles"):
            self.insert("wtarg_ranking_weeks", series=series, week_date="2026-11-09", status="imported", row_count=2)
        self.insert("wtarg_rankings", series="wta_singles", week_date="2026-11-09", row_key="1",
                    player_key="wta:1", source_player_id="1", rank=5, points=None)
        self.insert("wtarg_rankings", series="itf_singles", week_date="2026-11-09", row_key="row:1",
                    rank_label="ITF 72", name="Unresolved Name", points=None)
        self.assertIsNone(self.db.execute("SELECT points FROM wtarg_rankings WHERE series='wta_singles'").fetchone()[0])
        unresolved = self.db.execute("SELECT player_key FROM wtarg_rankings WHERE series='itf_singles'").fetchone()
        self.assertIsNone(unresolved[0])
        for values in (
            {"row_key": "2", "player_key": None, "source_player_id": "2", "rank": 6},
            {"row_key": "3", "player_key": "wta:1", "source_player_id": "3", "rank": 5},
            {"row_key": "4", "player_key": "wta:1", "source_player_id": "4", "rank": 0},
        ):
            with self.subTest(values=values), self.assertRaises(sqlite3.IntegrityError):
                self.insert("wtarg_rankings", series="wta_singles", week_date="2026-11-09", **values)
        for date, status, archive in (("2026-02-30", "imported", None), ("2026-11-02", "archived", None)):
            with self.subTest(date=date), self.assertRaises(sqlite3.IntegrityError):
                self.insert("wtarg_ranking_weeks", series="wta_singles", week_date=date, status=status,
                            archive_path=archive)

    def test_source_match_keys_and_doubles_sides_do_not_collapse(self):
        key = self.event()
        for source in ("wta", "bjkc"):
            self.insert("wtarg_matches", source=source, source_match_key="same", tournament_key=key,
                        discipline="D", draw_code="MDD", updated_at=STAMP)
        for side in (0, 1):
            for position in (1, 2):
                self.insert("wtarg_match_participants", source="bjkc", source_match_key="same", side=side,
                            position=position, name=f"Team {side} Player {position}", source_player_id="raw-team-uuid")
        self.assertEqual(self.db.execute("SELECT count(*) FROM wtarg_match_participants").fetchone()[0], 4)
        self.assertEqual(self.db.execute("SELECT count(*) FROM wtarg_matches").fetchone()[0], 2)
        with self.assertRaises(sqlite3.IntegrityError):
            self.insert("wtarg_match_participants", source="bjkc", source_match_key="missing", side=0,
                        position=1, name="Orphan")

    def test_entry_versions_preserve_placeholder_rows_and_durable_wtn_consumption(self):
        key = self.event()
        self.insert("wtarg_source_state", source="itf_acceptance", scope="edition:list", first_seen_at=STAMP,
                    wtn_observed_on="2026-10-26", wtn_consumed_at=STAMP)
        for version in (1, 2):
            self.insert("wtarg_entry_lists", list_key="edition:list", version=version, tournament_key=key,
                        source="itf")
            for position in (1, 2):
                self.insert("wtarg_entries", list_key="edition:list", list_version=version, row_key=str(position),
                            list_type="MAIN", name="Special Exempt")
        self.assertEqual(self.db.execute("SELECT count(*) FROM wtarg_entries").fetchone()[0], 4)
        self.db.execute("DELETE FROM wtarg_entries WHERE list_version=1")
        self.db.execute("DELETE FROM wtarg_entry_lists WHERE version=1")
        self.assertEqual(self.db.execute("SELECT wtn_observed_on FROM wtarg_source_state").fetchone()[0], "2026-10-26")
        self.assertEqual(self.db.execute("SELECT count(*) FROM wtarg_entries").fetchone()[0], 2)

    def test_wtn_is_singles_only_and_partial_gm_cannot_freeze_as_complete(self):
        key = self.event()
        self.insert("wtarg_player_wtn", source="itf", source_player_id="800999", value=12.5,
                    observed_on="2026-11-09")
        self.assertIsNone(self.db.execute("SELECT player_key FROM wtarg_player_wtn").fetchone()[0])
        with self.assertRaises(sqlite3.IntegrityError):
            self.insert("wtarg_player_wtn", source="itf", source_player_id="800998", discipline="D", value=12.5,
                        observed_on="2026-11-09")
        for discipline, draw in (("D", "MDD"), (None, None), ("S", "MDD")):
            with self.subTest(discipline=discipline, draw=draw), self.assertRaises(sqlite3.IntegrityError):
                self.insert("wtarg_jobs", job_key="bad-wtn", source="itf", kind="wtn_profile", scope="800999",
                            discipline=discipline, draw_code=draw)
        self.insert("wtarg_tournament_metrics", tournament_key=key, draw_code="MDS", metric="wtn_gm", version=1,
                    status="pending", value=25, expected_count=32, covered_count=25, formula_version="legacy")
        for status, frozen in (("pending", 1), ("complete", 1)):
            with self.subTest(status=status), self.assertRaises(sqlite3.IntegrityError):
                self.db.execute("UPDATE wtarg_tournament_metrics SET status=?, frozen=?", (status, frozen))
        self.db.execute("UPDATE wtarg_tournament_metrics SET covered_count=32, roster_hash='roster', "
                        "status='complete', frozen=1")
        self.assertEqual(self.db.execute("SELECT frozen FROM wtarg_tournament_metrics").fetchone()[0], 1)

    def test_multiweek_draw_identity_and_historic_wtn_survive_active_draw_cleanup(self):
        key = self.event()
        for week in (0, 1):
            self.insert("wtarg_draws", tournament_key=key, draw_code="MDS", week_number=week,
                        version=1, status="complete", payload_json='{"players":[]}')
            self.insert("wtarg_draw_wtn", tournament_key=key, draw_code="MDS", week_number=week,
                        roster_hash="roster", row_key="1", name="Unmapped Player", value=12.5,
                        observed_on="2026-11-09", status="observed")
        self.assertEqual(self.db.execute("SELECT count(*) FROM wtarg_draws").fetchone()[0], 2)
        self.db.execute("DELETE FROM wtarg_draws")
        self.assertEqual(self.db.execute("SELECT count(*) FROM wtarg_draw_wtn").fetchone()[0], 2)
        with self.assertRaises(sqlite3.IntegrityError):
            self.insert("wtarg_draw_wtn", tournament_key=key, draw_code="MDD", roster_hash="roster",
                        row_key="2", name="Doubles Player")

    def test_json_and_leases_reject_unsafe_payloads_before_storage(self):
        self.player()
        for payload in ("not json", "[]", json.dumps({"large": "é" * 950000}, ensure_ascii=False)):
            with self.subTest(payload_size=len(payload)), self.assertRaises(sqlite3.IntegrityError):
                self.db.execute("UPDATE wtarg_players SET profile_json=?", (payload,))
        for token, until in ((None, 50), ("owner", 0), ("owner", -1)):
            with self.subTest(token=token, until=until), self.assertRaises(sqlite3.IntegrityError):
                self.insert("wtarg_source_state", source="itf", scope="budget", lease_token=token, lease_until=until)


if __name__ == "__main__":
    unittest.main()
