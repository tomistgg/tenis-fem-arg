"""Stable SQL identities must survive routine legacy ITF-to-WTA key promotion."""

import csv
import json
import sqlite3
from contextlib import closing

import pytest

from canonical_data import MATCH_SOURCES, RANKING_FILENAMES, PlayerIdentityIndex, sync_wta_players, write_player_rows
from cloudflare.assess_import import ROOT, insert, populate_core, ranking_weeks
from cloudflare.canonical_keys import apply_key_overrides, reconcile_canonical_keys
from cloudflare.collector_delta import delta_operations

STAMP = "2026-11-14T02:22:42+00:00"
OLD_KEY = "itf:800000001"
NEW_KEY = "wta:123"


def player(key, name, **identifiers):
    return {"player_key": key, "display_name": name, "country": "ARG", "dob": "2000-01-01", **identifiers}


def model(path, players):
    with closing(sqlite3.connect(path)) as db:
        db.execute("PRAGMA foreign_keys=ON")
        db.executescript((ROOT / "cloudflare/schema.sql").read_text(encoding="utf-8"))
        for record in PlayerIdentityIndex(players).records:
            insert(db, "wtarg_players", {"player_key": record.player_key, "display_name": record.display_name,
                                         "name_key": record.display_name.casefold(), "updated_at": STAMP})
            for source in ("wta", "itf", "bjkc"):
                for position, identifier in enumerate(record.source_ids(source)):
                    insert(db, "wtarg_player_ids", {"source": source, "source_id": identifier,
                                                    "player_key": record.player_key, "is_primary": int(position == 0)})
        db.commit()
    return path


def core_model(path, directory):
    rows = json.loads((directory / "player_aliases_wta_itf.json").read_text(encoding="utf-8"))
    identities = PlayerIdentityIndex(rows)
    with closing(sqlite3.connect(path)) as db:
        db.execute("PRAGMA foreign_keys=ON")
        db.executescript((ROOT / "cloudflare/schema.sql").read_text(encoding="utf-8"))
        populate_core(db, identities, rows, directory, STAMP)
        for week, ranked in ranking_weeks(directory, identities):
            insert(db, "wtarg_ranking_weeks", {"series": "wta_singles", "week_date": week, "status": "imported"})
            for identifier, rank, points, name, country, dob, key in ranked:
                insert(db, "wtarg_rankings", {"series": "wta_singles", "week_date": week, "row_key": identifier,
                                            "player_key": key, "source_player_id": identifier, "rank": rank,
                                            "points": points, "name": name, "country": country, "dob": dob})
        db.commit()
    return path


def test_real_registry_promotion_preserves_sql_identity_and_next_cycle_has_zero_delta(tmp_path):
    directory = tmp_path / "data"
    directory.mkdir()
    registry = directory / "player_aliases_wta_itf.json"
    write_player_rows(registry, [player(OLD_KEY, "Same Name", itf_id="800000001", itf_name="Same Name"),
                                 player("wta:999", "Other Player", wta_id="999")])
    for filename in MATCH_SOURCES:
        (directory / filename).write_text("matchId\n", encoding="utf-8")
    for filename in RANKING_FILENAMES:
        (directory / filename).write_text("week_date,id,rank,points,player,country,dob\n", encoding="utf-8")
    rankings = directory / RANKING_FILENAMES[-1]
    with rankings.open("a", encoding="utf-8", newline="") as handle:
        csv.writer(handle).writerow(["2026-11-09", "999", "1", "100", "Other Player", "ARG", "2000-01-01"])
    before = core_model(tmp_path / "before.sqlite", directory)
    assert sync_wta_players(registry, [{"id": "123", "player": "Same Name", "country": "ARG",
                                        "dob": "2000-01-01"}]) == 1
    promoted = PlayerIdentityIndex(json.loads(registry.read_text(encoding="utf-8"))).by_wta_id["123"]
    assert promoted.player_key == NEW_KEY  # Legacy behavior remains intact.
    with rankings.open("a", encoding="utf-8", newline="") as handle:
        csv.writer(handle).writerow(["2026-11-09", "123", "2", "90", "Same Name", "ARG", "2000-01-01"])
    after = core_model(tmp_path / "after.sqlite", directory)

    overrides = reconcile_canonical_keys(before, after, {})
    assert overrides == {NEW_KEY: OLD_KEY}
    with closing(sqlite3.connect(after)) as db:
        assert db.execute("SELECT player_key FROM wtarg_players "
                          "WHERE display_name='Same Name'").fetchone() == (OLD_KEY,)
        assert db.execute("SELECT player_key,is_primary FROM wtarg_player_ids "
                          "WHERE source='wta' AND source_id='123'").fetchone() == (OLD_KEY, 1)
        assert db.execute("SELECT player_key FROM wtarg_rankings WHERE source_player_id='123'").fetchone() == (OLD_KEY,)
        assert db.execute("SELECT DISTINCT player_key FROM wtarg_player_aliases "
                          "WHERE alias='Same Name'").fetchall() == [(OLD_KEY,)]
        assert db.execute("PRAGMA foreign_key_check").fetchall() == []
    operations = list(delta_operations(before, after))
    assert all(operation["key"] != {"player_key": NEW_KEY} for operation in operations)
    assert not any(operation["table"] == "wtarg_players" and operation["before"] is None for operation in operations)

    rebuilt = core_model(tmp_path / "rebuilt.sqlite", directory)
    apply_key_overrides(rebuilt, overrides)
    assert list(delta_operations(after, rebuilt)) == []
    next_after = core_model(tmp_path / "next.sqlite", directory)
    assert reconcile_canonical_keys(rebuilt, next_after, overrides) == overrides
    assert list(delta_operations(rebuilt, next_after)) == []


def test_all_actual_player_foreign_keys_are_remapped_without_rewriting_plain_text(tmp_path):
    path = model(tmp_path / "model.sqlite", [player(NEW_KEY, "Example", wta_id="123")])
    with closing(sqlite3.connect(path)) as db:
        db.executescript("CREATE TABLE custom_refs(first_ref TEXT REFERENCES wtarg_players(player_key), "
                         "second_ref TEXT REFERENCES wtarg_players, player_key TEXT); ")
        db.execute("INSERT INTO custom_refs VALUES(?,?,?)", (NEW_KEY, NEW_KEY, NEW_KEY))
        db.commit()
    apply_key_overrides(path, {NEW_KEY: OLD_KEY, "wta:missing": "itf:800000099"})
    with closing(sqlite3.connect(path)) as db:
        assert db.execute("SELECT * FROM custom_refs").fetchone() == (OLD_KEY, OLD_KEY, NEW_KEY)
        assert db.execute("SELECT player_key FROM wtarg_player_ids").fetchone() == (OLD_KEY,)
        assert db.execute("PRAGMA foreign_key_check").fetchall() == []
    apply_key_overrides(path, {NEW_KEY: OLD_KEY})  # Reapplying does not reverse or duplicate the remap.


@pytest.mark.parametrize("overrides", [[], {"a": "a"}, {"a": "b", "b": "a"}, {"": "b"},
                                       {"a": " bad"}, {"a": "bad\x00key"}, {"a": 3}, {"x" * 251: "b"}])
def test_invalid_overrides_never_change_the_model(tmp_path, overrides):
    path = model(tmp_path / "model.sqlite", [player(NEW_KEY, "Example", wta_id="123")])
    unchanged = path.read_bytes()
    with pytest.raises(ValueError, match="Canonical key overrides"):
        apply_key_overrides(path, overrides)
    assert path.read_bytes() == unchanged


@pytest.mark.parametrize("overrides", [{NEW_KEY: OLD_KEY}, {NEW_KEY: "stable", OLD_KEY: "stable"},
                                       {NEW_KEY: OLD_KEY, OLD_KEY: "stable"}])
def test_two_present_identities_cannot_merge_through_an_override(tmp_path, overrides):
    path = model(tmp_path / "model.sqlite", [player(NEW_KEY, "First", wta_id="123"),
                                             player(OLD_KEY, "Second", itf_id="800000001")])
    unchanged = path.read_bytes()
    with pytest.raises(ValueError, match="merge distinct"):
        apply_key_overrides(path, overrides)
    assert path.read_bytes() == unchanged


def test_remap_failure_rolls_back_already_updated_child_rows(tmp_path):
    path = model(tmp_path / "model.sqlite", [player(NEW_KEY, "Example", wta_id="123")])
    with closing(sqlite3.connect(path)) as db:
        db.executescript("CREATE TRIGGER reject_parent BEFORE UPDATE ON wtarg_players "
                         "BEGIN SELECT RAISE(ABORT,'injected parent failure'); END;")
    with pytest.raises(sqlite3.IntegrityError, match="injected parent failure"):
        apply_key_overrides(path, {NEW_KEY: OLD_KEY})
    with closing(sqlite3.connect(path)) as db:
        assert db.execute("SELECT player_key FROM wtarg_players").fetchall() == [(NEW_KEY,)]
        assert db.execute("SELECT player_key FROM wtarg_player_ids").fetchall() == [(NEW_KEY,)]
        assert db.execute("PRAGMA foreign_key_check").fetchall() == []


def test_merged_provider_ids_fail_without_changing_after_model(tmp_path):
    before = model(tmp_path / "before.sqlite", [player("wta:123", "First", wta_id="123"),
                                                player(OLD_KEY, "Second", itf_id="800000001")])
    after = model(tmp_path / "after.sqlite", [player(NEW_KEY, "Merged", wta_id="123", itf_id="800000001")])
    unchanged = after.read_bytes()
    with pytest.raises(ValueError, match="ambiguously merge"):
        reconcile_canonical_keys(before, after, {})
    assert after.read_bytes() == unchanged


def test_reviewed_itf_merge_preserves_the_existing_wta_key(tmp_path):
    before = model(tmp_path / "before.sqlite", [player(NEW_KEY, "First", wta_id="123"),
                                                player(OLD_KEY, "Second", itf_id="800000001")])
    after = model(tmp_path / "after.sqlite", [player(NEW_KEY, "Merged", wta_id="123", itf_id="800000001")])
    assert reconcile_canonical_keys(before, after, {}, reviewed_merges={OLD_KEY: NEW_KEY}) == {}
    with closing(sqlite3.connect(after)) as db:
        assert db.execute("SELECT source_id,player_key FROM wtarg_player_ids ORDER BY source").fetchall() == [
            ("800000001", NEW_KEY), ("123", NEW_KEY),
        ]
        assert db.execute("PRAGMA foreign_key_check").fetchall() == []


def test_provider_coverage_tracks_retained_merge_rows_and_genuine_gaps(tmp_path):
    itf_id = OLD_KEY.split(":")[1]
    missing_key = "itf:800000002"
    path = model(tmp_path / "live.sqlite", [player(NEW_KEY, "WTA Profile", wta_id="123"),
                                            player(OLD_KEY, "ITF Profile", itf_id=itf_id),
                                            player(missing_key, "Missing Link")])
    coverage = "SELECT player_key,has_wta,has_itf FROM wtarg_player_id_coverage ORDER BY player_key"
    with closing(sqlite3.connect(path)) as db:
        assert db.execute(coverage).fetchall() == [(OLD_KEY, 0, 1), (missing_key, 0, 0), (NEW_KEY, 1, 0)]
        db.execute("UPDATE wtarg_player_ids SET player_key=? WHERE source='itf' AND source_id=?", (NEW_KEY, itf_id))
        db.commit()
        assert db.execute(coverage).fetchall() == [(missing_key, 0, 0), (NEW_KEY, 1, 1)]
        assert db.execute("SELECT 1 FROM wtarg_players WHERE player_key=?", (OLD_KEY,)).fetchone() == (1,)
    with pytest.raises(ValueError, match=f"{missing_key} has no WTA or ITF ID link"):
        reconcile_canonical_keys(path, path, {})


def test_reviewed_wta_transfer_moves_the_source_id_without_merging_players(tmp_path):
    donor = player(NEW_KEY, "First", wta_id="123", itf_id="800000002")
    recipient = player(OLD_KEY, "Second", itf_id="800000001")
    before = model(tmp_path / "before.sqlite", [donor, recipient])
    after = model(tmp_path / "after.sqlite", [{**donor, "wta_id": ""}, {**recipient, "wta_id": "123"}])
    with pytest.raises(ValueError, match="ambiguously merge"):
        reconcile_canonical_keys(before, after, {})
    with pytest.raises(ValueError, match="differ from the reviewed WTA transfer"):
        reconcile_canonical_keys(before, after, {}, reviewed_wta_transfers={"123": (OLD_KEY, NEW_KEY)})
    assert reconcile_canonical_keys(before, after, {}, reviewed_wta_transfers={"123": (NEW_KEY, OLD_KEY)}) == {}
    operations = list(delta_operations(before, after))
    assert len(operations) == 1
    assert operations[0]["key"] == {"source": "wta", "source_id": "123"}
    assert operations[0]["before"]["player_key"] == NEW_KEY
    assert operations[0]["after"]["player_key"] == OLD_KEY


def test_names_never_link_unrelated_source_identities(tmp_path):
    before = model(tmp_path / "before.sqlite", [player(OLD_KEY, "Same Name", itf_id="800000001")])
    after = model(tmp_path / "after.sqlite", [player(NEW_KEY, "Same Name", wta_id="123")])
    assert reconcile_canonical_keys(before, after, {}) == {}
    with closing(sqlite3.connect(after)) as db:
        assert db.execute("SELECT player_key FROM wtarg_players").fetchall() == [(NEW_KEY,)]


def test_conflicting_previous_override_fails_before_remapping(tmp_path):
    before = model(tmp_path / "before.sqlite", [player(OLD_KEY, "Example", itf_id="800000001")])
    after = model(tmp_path / "after.sqlite", [player(NEW_KEY, "Example", wta_id="123", itf_id="800000001")])
    unchanged = after.read_bytes()
    with pytest.raises(ValueError, match="conflicts with"):
        reconcile_canonical_keys(before, after, {NEW_KEY: "itf:800000099"})
    assert after.read_bytes() == unchanged


def test_missing_model_is_never_created(tmp_path):
    missing = tmp_path / "missing.sqlite"
    with pytest.raises(sqlite3.OperationalError):
        apply_key_overrides(missing, {})
    assert not missing.exists()
