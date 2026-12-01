"""Production-import staging must preserve data, resumability and the shared write allowance."""

import json
import sqlite3
from contextlib import closing
from pathlib import Path

import pytest
from test_cloudflare_ranking_assets import prepared as prepared

from cloudflare import prepare_production_import as preparation
from cloudflare import prepare_read_release as release
from cloudflare import rehearse_import as legacy
from cloudflare import rehearse_production_import as staging
from cloudflare.prepare_read_release import digest, encoded

STAMP = "2026-11-14T20:00:00+00:00"
DAY = "2026-11-14"
CONTROL = "wtarg:production_import"
JOURNAL = "wtarg:production_import_batch"


@pytest.fixture
def local(tmp_path, monkeypatch):
    monkeypatch.setattr(legacy, "LOCAL", tmp_path)
    monkeypatch.setattr(preparation, "LOCAL", tmp_path)
    return tmp_path


def player(number):
    return {"player_key": f"player-{number}", "display_name": f"Player {number}",
            "name_key": f"player-{number}", "presentation_name": "", "country": "ARG", "dob": None,
            "profile_json": "{}", "updated_at": STAMP}


def seal_plan(package, plan):
    core = {key: value for key, value in plan.items() if key != "importId"}
    plan = {**core, "importId": digest(encoded(core))}
    (package / "import-plan.json").write_bytes(encoded(plan))
    return plan


def package_rows(base, groups, *, allowance=60000, release_id="a" * 64):
    package = base / "package"
    (package / "batches").mkdir(parents=True)
    artifacts = {"schema.sql": (legacy.ROOT / "cloudflare/schema.sql").read_bytes(),
                 "manifest.json": b"{}", "source-manifest.json": b"{}", "acceptance-plan.json": b"{}"}
    for name, raw in artifacts.items():
        (package / name).write_bytes(raw)
    counts = dict.fromkeys(legacy.TABLE_ORDER, 0)
    _, costs = preparation._layouts()
    descriptors = []
    for index, (table, rows) in enumerate(groups):
        body = {"schemaVersion": 1, "index": index, "table": table,
                "rows": [{"table": table, "row": row} for row in rows]}
        raw = encoded(body)
        relative = f"batches/{index:06d}.json"
        (package / relative).write_bytes(raw)
        multiplier = costs[table]
        descriptors.append({"index": index, "path": relative, "sha256": digest(raw),
                            "rows": len(rows), "table": table, "estimatedWrites": len(rows) * multiplier + 6})
        counts[table] += len(rows)
    plan = {"schemaVersion": 1, "releaseId": release_id, "sourceVersion": "b" * 64,
            "preparedAt": STAMP, "dailyWriteAllowance": allowance, "activationBlocked": True,
            "requiresFreshCatchUp": True, "artifactHashes": {name: digest(raw) for name, raw in artifacts.items()},
            "tableCounts": counts, "batches": descriptors}
    seal_plan(package, plan)
    return package


def scalar(database, sql, params=()):
    with closing(sqlite3.connect(database)) as db:
        return db.execute(sql, params).fetchone()[0]


@pytest.mark.parametrize("target", ["plan", "batch", "artifact"])
def test_tampering_is_rejected_before_any_imported_rows(local, target):
    package = package_rows(local, [("wtarg_players", [player(1)])])
    if target == "plan":
        path = package / "import-plan.json"
        value = json.loads(path.read_bytes())
        value["dailyWriteAllowance"] -= 1
        path.write_bytes(encoded(value))
    elif target == "batch":
        path = package / "batches/000000.json"
        path.write_bytes(path.read_bytes().replace(b"Player 1", b"Player 9"))
    else:
        (package / "manifest.json").write_bytes(b'{"tampered":true}')
    database = local / "import.sqlite"
    with pytest.raises(ValueError):
        staging.rehearse(package, database, utc_day=DAY)
    if database.exists():
        assert scalar(database, "SELECT COUNT(*) FROM wtarg_players") == 0


def test_interrupted_run_resumes_without_rewriting_rows_or_resetting_daily_usage(local):
    package = package_rows(local, [("wtarg_players", [player(1)]), ("wtarg_players", [player(2)])], allowance=18)
    database = local / "import.sqlite"
    paused = staging.rehearse(package, database, utc_day=DAY, stop_after_batches=1)
    assert paused["status"] == "paused" and paused["nextBatch"] == 1 and paused["dailyWrites"] == {DAY: 9}
    assert scalar(database, "SELECT COUNT(*) FROM wtarg_players") == 1
    result = staging.rehearse(package, database, utc_day=DAY)
    assert result["status"] == "staged" and result["nextBatch"] == 2 and result["dailyWrites"] == {DAY: 18}
    repeated = staging.rehearse(package, database, utc_day=DAY)
    assert repeated["status"] == "staged" and repeated["dailyWrites"] == {DAY: 18}
    assert scalar(database, "SELECT COUNT(*) FROM wtarg_players") == 2
    assert scalar(database, "SELECT COUNT(*) FROM wta_snapshots WHERE kind=?", (JOURNAL,)) == 2


def test_daily_budget_is_durable_and_only_a_new_utc_day_allows_more_imports(local):
    package = package_rows(local, [("wtarg_players", [player(1)]), ("wtarg_players", [player(2)])], allowance=9)
    database = local / "import.sqlite"
    first = staging.rehearse(package, database, utc_day=DAY)
    assert first["status"] == "daily_budget" and first["nextBatch"] == 1 and first["dailyWrites"] == {DAY: 9}
    same_day = staging.rehearse(package, database, utc_day=DAY)
    assert same_day["status"] == "daily_budget" and same_day["nextBatch"] == 1 and same_day["dailyWrites"] == {DAY: 9}
    assert scalar(database, "SELECT COUNT(*) FROM wtarg_players") == 1
    next_day = staging.rehearse(package, database, utc_day="2026-11-15")
    assert next_day["status"] == "staged" and next_day["nextBatch"] == 2
    assert next_day["dailyWrites"] == {DAY: 9, "2026-11-15": 9}


def test_damaged_quota_accounting_cannot_reset_the_allowance_on_resume(local):
    package = package_rows(local, [("wtarg_players", [player(1)]), ("wtarg_players", [player(2)])], allowance=9)
    database = local / "import.sqlite"
    staging.rehearse(package, database, utc_day=DAY)
    with closing(sqlite3.connect(database)) as db, db:
        state = json.loads(db.execute("SELECT payload_json FROM wta_snapshots WHERE kind=?", (CONTROL,)).fetchone()[0])
        state["writesByDay"] = {}
        db.execute("UPDATE wta_snapshots SET payload_json=? WHERE kind=?", (json.dumps(state), CONTROL))
    with pytest.raises(ValueError, match="accounting"):
        staging.rehearse(package, database, utc_day=DAY)
    assert scalar(database, "SELECT COUNT(*) FROM wtarg_players") == 1


@pytest.mark.parametrize(("field", "limit"), [("batchRows", 1), ("batchBytes", 200)])
def test_rehearsal_enforces_the_packages_declared_batch_bounds(local, field, limit):
    package = package_rows(local, [("wtarg_players", [player(1), player(2)])])
    plan = json.loads((package / "import-plan.json").read_bytes())
    seal_plan(package, {**plan, field: limit})
    with pytest.raises(ValueError):
        staging.rehearse(package, local / "import.sqlite", utc_day=DAY)


def test_conflicting_keys_roll_back_the_entire_batch_and_its_journal(local):
    row = player(1)
    # Distinct primary keys pass row validation, then violate the unique name constraint inside the transaction.
    package = package_rows(local, [("wtarg_players", [row, {**player(2), "name_key": row["name_key"]}])])
    database = local / "import.sqlite"
    with pytest.raises((ValueError, sqlite3.IntegrityError)):
        staging.rehearse(package, database, utc_day=DAY)
    assert scalar(database, "SELECT COUNT(*) FROM wtarg_players") == 0
    assert scalar(database, "SELECT COUNT(*) FROM wta_snapshots WHERE kind=?", (JOURNAL,)) == 0
    progress = json.loads(scalar(database, "SELECT payload_json FROM wta_snapshots WHERE kind=?", (CONTROL,)))
    assert progress["nextBatch"] == 0 and progress["writesByDay"] == {}


def test_completed_batch_cannot_hide_a_later_independent_row_change(local):
    package = package_rows(local, [("wtarg_players", [player(1)]), ("wtarg_players", [player(2)])])
    database = local / "import.sqlite"
    staging.rehearse(package, database, utc_day=DAY, stop_after_batches=1)
    with closing(sqlite3.connect(database)) as db, db:
        db.execute("UPDATE wtarg_players SET display_name='Independent edit' WHERE player_key='player-1'")
    with pytest.raises(ValueError):
        staging.rehearse(package, database, utc_day=DAY)
    assert scalar(database, "SELECT COUNT(*) FROM wtarg_players") == 1
    assert scalar(database, "SELECT COUNT(*) FROM wta_snapshots WHERE kind=?", (JOURNAL,)) == 1


def test_a_different_import_cannot_take_over_an_interrupted_database(local):
    groups = [("wtarg_players", [player(1)]), ("wtarg_players", [player(2)])]
    first = package_rows(local / "first", groups)
    second = package_rows(local / "second", groups, release_id="c" * 64)
    database = local / "import.sqlite"
    staging.rehearse(first, database, utc_day=DAY, stop_after_batches=1)
    with pytest.raises(ValueError):
        staging.rehearse(second, database, utc_day=DAY)
    assert scalar(database, "SELECT COUNT(*) FROM wtarg_players") == 1


def test_staging_preserves_live_shared_records_and_never_publishes_a_pointer(local):
    package = package_rows(local, [("wtarg_players", [player(1), player(2)])])
    database = local / "import.sqlite"
    with closing(sqlite3.connect(database)) as db:
        legacy.initialize(db)
        with db:
            db.execute("UPDATE wta_snapshots SET payload_json=? WHERE kind='calendar'", ('{"live":"HC"}',))
            db.execute("UPDATE entry_list_state SET snapshot=? WHERE id=1", ('{"live":"Tracker"}',))
        before = legacy.existing_data(db)
    assert staging.rehearse(package, database, utc_day=DAY)["status"] == "staged"
    with closing(sqlite3.connect(database)) as db:
        assert legacy.existing_data(db) == before
        kinds = {row[0] for row in db.execute("SELECT DISTINCT kind FROM wta_snapshots WHERE kind LIKE 'wtarg:%'")}
        assert kinds == {CONTROL, JOURNAL}


@pytest.mark.parametrize("kind", ["wtarg:read_current", "wtarg:source_current", "wtarg:read_accepted", "calendar"])
def test_import_batches_cannot_activate_a_release_or_write_another_sites_snapshots(local, kind):
    row = {"kind": kind, "scope": "global", "payload_json": "{}", "fetched_at": STAMP, "expires_at": None}
    package = package_rows(local, [("wta_snapshots", [row])])
    with pytest.raises(ValueError):
        staging.rehearse(package, local / "import.sqlite", utc_day=DAY)


@pytest.fixture
def preparation_input(prepared, local, monkeypatch):
    import html_generator

    application = "d" * 64
    monkeypatch.setattr(html_generator, "frontend_application_version", lambda: application)
    bundle = prepared["package"]
    ranking_ref = {"schemaVersion": 1, "bundleId": bundle["bundle_id"],
                   "origin": "https://abcd1234.wtarg-ranking-files.pages.dev"}
    preview_ref = {**ranking_ref, "origin": "https://00000000.wtarg-ranking-files.pages.dev"}
    resources = {**prepared["resources"], "bootstrap": {"schemaVersion": 1, "applicationVersion": application,
                                                       "data": {}, "fragments": {}}, "history": []}
    source = prepared["source"]
    packaged = release.package_resources(resources, {"source_sha256": source["sourceVersion"], "frozen_at": STAMP},
                                         local / "preview", STAMP, ranking_assets=preview_ref)
    output = Path(packaged["output"])
    seed = encoded({"sourceManifest": source, "blobs": list(prepared["blobs"].values())})
    (output / "collector-seed.json").write_bytes(seed)
    rows = [{"table": "wtarg_players", "row": player(number)} for number in (1, 2)]
    normalized = b"".join(encoded(row) + b"\n" for row in rows)
    (output / "normalized.ndjson").write_bytes(normalized)
    counts = dict.fromkeys(preparation.TABLES, 0)
    counts["wtarg_players"] = 2
    verification = {"source_seed_sha256": digest(seed), "normalized_sha256": digest(normalized),
                    "release_id": packaged["release_id"], "sources_unchanged": True, "normalized_rows": counts}
    (output / "collector-preview-verification.json").write_bytes(encoded(verification))
    (output / "ranking-assets.json").write_bytes(encoded({"localPreviewOnly": True, **preview_ref,
                                                         "directory": bundle["assets"]}))
    reference = local / "ranking-production-reference.json"
    reference.write_bytes(encoded(ranking_ref))
    files = [path for path in Path(bundle["assets"]).rglob("*") if path.is_file()]
    proof = {"verified": True, "reference": ranking_ref, "filesVerified": len(files), "filesExpected": len(files),
             "bytesVerified": sum(path.stat().st_size for path in files),
             "bytesExpected": sum(path.stat().st_size for path in files)}
    proof_path = local / "ranking-deployment-verification.json"
    proof_path.write_bytes(encoded(proof))
    return {"release": output, "reference": reference, "proof": proof_path,
            "ranking": ranking_ref, "old_manifest": packaged["manifest"]}


def test_production_preparation_reidentifies_the_release_and_stages_nonranking_resources_in_d1(
    preparation_input, local,
):
    inputs = preparation_input
    result = preparation.prepare(inputs["release"], inputs["reference"], output_root=local / "production")
    output = Path(result["output"])
    manifest = json.loads((output / "manifest.json").read_bytes())
    assert manifest["releaseId"] != inputs["old_manifest"]["releaseId"]
    assert manifest["rankingAssets"] == inputs["ranking"]
    assert manifest["sourceVersion"] == inputs["old_manifest"]["sourceVersion"]
    for name in ("bootstrap", "history", "identities"):
        assert manifest["resources"][name]["storage"] == "d1"
    assert all(value["assetStore"] == "rankings" for name, value in manifest["resources"].items()
               if name.startswith("rankings-"))
    source = json.loads((output / "source-manifest.json").read_bytes())
    assert source["rankingAssets"] == inputs["ranking"]
    plan = json.loads((output / "import-plan.json").read_bytes())
    kinds = {item["row"]["kind"] for descriptor in plan["batches"] if descriptor["table"] == "wta_snapshots"
             for item in json.loads((output / descriptor["path"]).read_bytes())["rows"]}
    assert kinds == staging.STAGED
    acceptance = json.loads((output / "acceptance-plan.json").read_bytes())
    assert acceptance["activationBlocked"] is True and acceptance["requiresFreshCatchUp"] is True
    assert {row["kind"] for row in acceptance["snapshots"]} == staging.PUBLISHED
    assert staging.rehearse(output, local / "prepared-import.sqlite", utc_day=DAY)["status"] == "staged"


@pytest.mark.parametrize("failure", ["preview_origin", "missing_proof", "incomplete_proof"])
def test_production_preparation_requires_a_real_completely_verified_ranking_deployment(
    preparation_input, local, failure,
):
    inputs = preparation_input
    if failure == "preview_origin":
        inputs["reference"].write_bytes(encoded({**inputs["ranking"],
                                                "origin": "https://00000000.wtarg-ranking-files.pages.dev"}))
    elif failure == "missing_proof":
        inputs["proof"].unlink()
    else:
        proof = json.loads(inputs["proof"].read_bytes())
        proof["filesVerified"] -= 1
        inputs["proof"].write_bytes(encoded(proof))
    with pytest.raises(ValueError):
        preparation.prepare(inputs["release"], inputs["reference"], output_root=local / "production")
    assert not (local / "production").exists()


def test_interrupted_preparation_fills_missing_files_under_the_same_immutable_import_id(preparation_input, local):
    inputs = preparation_input
    first = preparation.prepare(inputs["release"], inputs["reference"], output_root=local / "production")
    missing = Path(first["output"]) / "batches/000000.json"
    expected = missing.read_bytes()
    missing.unlink()
    repeated = preparation.prepare(inputs["release"], inputs["reference"], output_root=local / "production")
    assert repeated == first and missing.read_bytes() == expected


@pytest.mark.parametrize("tamper", ["changed_batch", "undeclared_file"])
def test_preparation_never_overwrites_changed_or_undeclared_package_files(preparation_input, local, tamper):
    inputs = preparation_input
    first = preparation.prepare(inputs["release"], inputs["reference"], output_root=local / "production")
    changed = Path(first["output"]) / ("batches/000000.json" if tamper == "changed_batch" else "undeclared.json")
    changed.write_bytes(b'{"independent":"edit"}')
    with pytest.raises(ValueError):
        preparation.prepare(inputs["release"], inputs["reference"], output_root=local / "production")
    assert changed.read_bytes() == b'{"independent":"edit"}'
