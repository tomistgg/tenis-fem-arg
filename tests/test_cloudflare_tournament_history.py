"""Tournament renames and region labels must preserve completed history across collector runs."""

import json
import sqlite3
from contextlib import closing

import pytest

from canonical_data import PlayerIdentityIndex
from cloudflare.assess_import import ROOT, insert
from cloudflare.collector_delta import delta_operations
from cloudflare.import_catalog import ImportCatalog
from cloudflare.tournament_history import (
    itf_fallback_sources,
    reconcile_tournament_history,
    restore_itf_tournament_keys,
)

OLD = "wta:1176:2026:angola-ladies-open-luanda-ang"
NEW = "wta:1176:2026:angola-ladies-open-luanda"
LATER = "wta:1176:2026:luanda"
EDITION = "wta:1176:2026:2026-11-09"
STAMP = "2026-11-14T02:22:42+00:00"
ITF_LIST = "w-itf-usa-2026-054"
ITF_ID = "1100204815"


def itf_model(path, *, calendar=False, event_id=ITF_ID):
    catalog = ImportCatalog(PlayerIdentityIndex([]), STAMP)
    catalog._itf_ids[ITF_LIST] = event_id
    if calendar:
        catalog.event_key(ITF_LIST, {"tournamentName": "W35 Norman, OK", "startDate": "2026-10-26",
                                    "endDate": "2026-11-01", "country": "USA", "surface": "Hard"})
    catalog.event_key(ITF_LIST, {"tournamentKey": ITF_LIST, "eventId": event_id, "source": "itf"})
    key = catalog.event_key(ITF_LIST)
    with closing(sqlite3.connect(path)) as db, db:
        db.execute("PRAGMA foreign_keys=ON")
        db.executescript((ROOT / "cloudflare/schema.sql").read_text(encoding="utf-8"))
        for table, rows in catalog.tables.items():
            for row in rows:
                insert(db, table, row)
        db.execute(
            "INSERT INTO wtarg_entry_changes(change_key,tournament_key,list_key,source,action,list_type,name) "
            "VALUES('existing',?,?,'itf','withdrawn','ALT','Player')", (key, ITF_LIST),
        )
    return path


def itf_baseline(path):
    with closing(sqlite3.connect(path)) as db:
        db.row_factory = sqlite3.Row
        alias = dict(db.execute("SELECT * FROM wtarg_tournament_sources").fetchone())
        tournament = dict(db.execute("SELECT * FROM wtarg_tournaments").fetchone())
    return [(alias, tournament)]


def test_itf_calendar_rollover_keeps_withdrawals_and_the_saved_edition_on_later_runs(tmp_path):
    before = itf_model(tmp_path / "before.sqlite", calendar=True)
    after = itf_model(tmp_path / "rollover.sqlite")
    saved = itf_baseline(before)
    assert itf_fallback_sources(before, after) == [("itf", ITF_LIST)]
    assert itf_baseline(after)[0][1]["tournament_key"].startswith("legacy:")
    restore_itf_tournament_keys(after, saved)
    assert list(delta_operations(before, after)) == []

    # The next run reconstructs both sides from calendars that omit the tournament.
    previous = itf_model(tmp_path / "previous.sqlite")
    later = itf_model(tmp_path / "later.sqlite")
    for path in (previous, later):
        restore_itf_tournament_keys(path, saved)
        assert itf_baseline(path) == saved
    with closing(sqlite3.connect(later)) as db, db:
        db.execute("UPDATE wtarg_entry_changes SET list_type='MAIN' WHERE change_key='existing'")
    changes = list(delta_operations(previous, later))
    assert [row["table"] for row in changes] == ["wtarg_entry_changes"]
    assert changes[0]["after"]["list_type"] == "MAIN"
    assert changes[0]["after"]["tournament_key"] == saved[0][1]["tournament_key"]


def test_itf_rollover_does_not_rekey_existing_fallbacks_or_conflicting_event_ids(tmp_path):
    legacy = itf_model(tmp_path / "legacy.sqlite")
    current = itf_model(tmp_path / "current.sqlite")
    restore_itf_tournament_keys(current, itf_baseline(legacy))
    assert list(delta_operations(legacy, current)) == []
    other = itf_model(tmp_path / "other.sqlite", calendar=True, event_id="1100204816")
    restore_itf_tournament_keys(current, itf_baseline(other))
    assert list(delta_operations(legacy, current)) == []


def model(path, key, region, *, value=180.0, secondary=False):
    with closing(sqlite3.connect(path)) as db, db:
        db.execute("PRAGMA foreign_keys=ON")
        db.executescript((ROOT / "cloudflare/schema.sql").read_text(encoding="utf-8"))
        db.execute(
            "INSERT INTO wtarg_tournaments(tournament_key,source,source_id,season,name,start_date,updated_at) "
            "VALUES(?,'wta','1176',2026,'Luanda','2026-11-09',?)", (key, STAMP),
        )
        db.execute(
            "INSERT INTO wtarg_tournament_sources(source,source_event_key,tournament_key) "
            "VALUES('wta','wta:1176:2026',?)", (key,),
        )
        db.execute(
            "INSERT INTO wtarg_matches(source,source_match_key,tournament_key,updated_at) VALUES('wta','match-1',?,?)",
            (key, STAMP),
        )
        db.execute(
            "INSERT INTO wtarg_tournament_metrics(tournament_key,draw_code,metric,version,status,value,"
            "frozen,formula_version,payload_json) VALUES(?,'QS','ranking_strength',1,'complete',?,1,'v1',?)",
            (key, value, json.dumps({"rankings": [100, 200], "region": region}, separators=(",", ":"))),
        )
        if secondary:
            db.execute(
                "INSERT INTO wtarg_tournaments(tournament_key,source,source_id,season,name,start_date,updated_at) "
                "VALUES(?,'wta','1176',2026,'Other Luanda','2026-11-16',?)", (LATER, STAMP),
            )
    return path


def test_rename_and_region_correction_round_trip_with_exact_frozen_rows(tmp_path):
    before = model(tmp_path / "before.sqlite", OLD, "ANG")
    following = model(tmp_path / "following.sqlite", NEW, "Africa")
    history = reconcile_tournament_history(following, None, before_model=before)
    assert history["keys"] == {EDITION: OLD}
    assert list(history["regions"].values()) == ["ANG"]
    assert list(delta_operations(before, following)) == []
    with closing(sqlite3.connect(following)) as db:
        assert db.execute("SELECT tournament_key FROM wtarg_matches").fetchone() == (OLD,)
        assert db.execute("SELECT tournament_key FROM wtarg_tournament_sources").fetchone() == (OLD,)
        assert db.execute("PRAGMA foreign_key_check").fetchall() == []

    restored = model(tmp_path / "restored.sqlite", NEW, "Africa")
    assert reconcile_tournament_history(restored, json.loads(json.dumps(history))) == history
    assert list(delta_operations(restored, following)) == []
    later = model(tmp_path / "later.sqlite", LATER, "AFR")
    assert reconcile_tournament_history(later, history, before_model=restored) == history
    assert list(delta_operations(restored, later)) == []


def test_region_override_cannot_hide_a_frozen_value_change(tmp_path):
    before = model(tmp_path / "before.sqlite", OLD, "ANG")
    following = model(tmp_path / "following.sqlite", NEW, "Africa")
    history = reconcile_tournament_history(following, None, before_model=before)
    changed = model(tmp_path / "changed.sqlite", LATER, "Africa", value=200.0)
    reconcile_tournament_history(changed, history, before_model=following)
    with pytest.raises(ValueError, match="frozen tournament metric changed"):
        list(delta_operations(following, changed))


def test_ambiguous_edition_reuse_refuses_saved_remap(tmp_path):
    following = model(tmp_path / "following.sqlite", NEW, "Africa", secondary=True)
    unchanged = following.read_bytes()
    with pytest.raises(ValueError, match="ambiguous tournament keys"):
        reconcile_tournament_history(following, {"keys": {EDITION: OLD}, "regions": {}})
    assert following.read_bytes() == unchanged
