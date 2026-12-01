"""Tournament renames and region labels must preserve completed history across collector runs."""

import json
import sqlite3
from contextlib import closing

import pytest

from cloudflare.assess_import import ROOT
from cloudflare.collector_delta import delta_operations
from cloudflare.tournament_history import reconcile_tournament_history

OLD = "wta:1176:2026:angola-ladies-open-luanda-ang"
NEW = "wta:1176:2026:angola-ladies-open-luanda"
LATER = "wta:1176:2026:luanda"
EDITION = "wta:1176:2026:2026-11-09"
STAMP = "2026-11-14T02:22:42+00:00"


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
