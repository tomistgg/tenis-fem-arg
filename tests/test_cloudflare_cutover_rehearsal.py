"""The rehearsal stages real guarded batches locally without publishing or replacing its input."""

import sqlite3
from contextlib import closing

import pytest
from test_cloudflare_production_import import local as local
from test_cloudflare_production_import import package_rows, player

from cloudflare.prepare_read_release import digest
from cloudflare.rehearse_cutover import stage_baseline


def test_baseline_rehearsal_preserves_package_and_other_sites(local):
    package = package_rows(local, [("wtarg_players", [player(1)]), ("wtarg_players", [player(2)])])
    original = {path.relative_to(package): digest(path.read_bytes()) for path in package.rglob("*") if path.is_file()}
    result = stage_baseline(package, local / "rehearsal")
    assert result["localOnly"] and not result["remoteDataChanged"]
    assert result["completed"] and result["nextBatch"] == result["totalBatches"] == 2
    assert result["otherSitesUnchanged"] and result["foreignKeysValid"] and result["publicationPointers"] == 0
    assert all(value <= 60000 for value in result["writesByDay"].values())
    assert original == {path.relative_to(package): digest(path.read_bytes())
                        for path in package.rglob("*") if path.is_file()}
    with closing(sqlite3.connect(result["database"])) as db:
        assert db.execute("SELECT COUNT(*) FROM wtarg_players").fetchone()[0] == 2
        receipts = db.execute("SELECT COUNT(*) FROM wta_snapshots "
                              "WHERE kind='wtarg:production_import_remote_batch'").fetchone()[0]
        assert receipts == 2


def test_rehearsal_refuses_to_replace_an_existing_database(local):
    package = package_rows(local, [("wtarg_players", [player(1)])])
    work = local / "rehearsal"
    stage_baseline(package, work)
    before = digest((work / "database.sqlite").read_bytes())
    with pytest.raises(ValueError, match="fresh directory"):
        stage_baseline(package, work)
    assert digest((work / "database.sqlite").read_bytes()) == before
