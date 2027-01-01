"""Retired AO inputs remain recoverable while active collection uses an explicit smaller inventory."""

import copy
import shutil
from pathlib import Path

import pytest

from cloudflare import source_checkpoint as checkpoint

STAMP = "2026-11-15T00:00:00+00:00"
REVISION = "a" * 40
ACTIVE = {"history.csv", "settings.json"}


@pytest.fixture
def inventories(tmp_path, monkeypatch):
    monkeypatch.setattr(checkpoint, "ROOT", tmp_path)
    monkeypatch.setattr(checkpoint, "source_names", lambda: ACTIVE.copy())
    original = tmp_path / "legacy"
    original.mkdir()
    raw = {"history.csv": b"id,name\r\n1,Original\r\n", "settings.json": b'{"points":null}\r\n',
           "ao27_md_race.json": b'\xef\xbb\xbf{"players":["Original MD"]}\r\n',
           "ao27_q_race.json": b'{"players":["Original Q"]}\n',
           checkpoint.ITF_RANKING_FILE: b'{"2026-11-09":[]}\n'}
    for name, value in raw.items():
        (original / name).write_bytes(value)
    manifest, blobs = checkpoint.checkpoint_sources(original, REVISION, normalized_at=STAMP, captured_at=STAMP)
    return original, manifest, blobs, raw


def bytes_in(directory):
    return {path.name: path.read_bytes() for path in directory.iterdir() if path.is_file()}


def test_legacy_checkpoint_keeps_exact_ao_bytes_and_unchanged_manifest_contract(inventories, tmp_path):
    original, manifest, blobs, raw = inventories
    assert "inventoryVersion" not in manifest
    assert checkpoint.validate_manifest(manifest) is manifest
    checkpoint.unpack_sources(manifest, tmp_path / "restored", blobs.__getitem__)
    assert bytes_in(tmp_path / "restored") == raw == bytes_in(original)
    repeated, changes = checkpoint.checkpoint_sources(original, REVISION, previous=manifest,
                                                      normalized_at=STAMP, captured_at=STAMP)
    assert repeated == manifest and changes == {}
    explicit = {**manifest, "inventoryVersion": 1}
    assert checkpoint.validate_manifest(explicit) is explicit


def test_active_checkpoint_retires_only_listed_files_and_reuses_remaining_blobs(inventories, tmp_path):
    original, legacy, blobs, raw = inventories
    work = tmp_path / "cloudflare/.local/collector-runs" / ("b" * 32)
    shutil.copytree(original, work / "before")
    shutil.copytree(work / "before", work / "data")
    assert set(checkpoint.retire_sources(work / "data", legacy)) == checkpoint.RETIRED_FILES
    assert checkpoint.retire_sources(work / "data", legacy) == []
    active, changes = checkpoint.checkpoint_sources(work / "data", REVISION, previous=legacy,
                                                   normalized_at=STAMP, captured_at=STAMP)
    assert active["inventoryVersion"] == 3 and changes == {}
    assert {item["name"] for item in active["files"]} == ACTIVE
    checkpoint.unpack_sources(active, tmp_path / "active-restored", blobs.__getitem__)
    assert bytes_in(tmp_path / "active-restored") == {name: raw[name] for name in ACTIVE}
    assert bytes_in(original) == bytes_in(work / "before") == raw
    assert checkpoint.validate_manifest(legacy) is legacy
    with pytest.raises(ValueError, match="cannot return"):
        checkpoint.checkpoint_sources(original, REVISION, previous=active,
                                      normalized_at=STAMP, captured_at=STAMP)


@pytest.mark.parametrize("version", [0, 4, "2", True, None])
def test_unknown_inventory_versions_are_not_interpreted_as_current(inventories, version):
    _, manifest, _, _ = inventories
    with pytest.raises(ValueError, match="inventory version"):
        checkpoint.validate_manifest({**manifest, "inventoryVersion": version})


@pytest.mark.parametrize("change", ["partial_retirement", "missing_active", "unknown_file"])
def test_checkpoint_inventory_cannot_drop_or_add_unreviewed_inputs(inventories, tmp_path, change):
    original, _, _, _ = inventories
    candidate = tmp_path / "candidate"
    shutil.copytree(original, candidate)
    if change == "partial_retirement":
        (candidate / "ao27_md_race.json").unlink()
    elif change == "missing_active":
        (candidate / "settings.json").unlink()
    else:
        (candidate / "unexpected.json").write_text("{}", encoding="utf-8")
    with pytest.raises(ValueError, match="import map"):
        checkpoint.checkpoint_sources(candidate, REVISION, normalized_at=STAMP, captured_at=STAMP)


def test_v2_manifest_cannot_silently_carry_retired_documents(inventories):
    _, manifest, _, _ = inventories
    with pytest.raises(ValueError, match="complete mapped inventory"):
        checkpoint.validate_manifest({**manifest, "inventoryVersion": 2})
    changed = copy.deepcopy(manifest)
    changed["files"][0]["name"] = "../private.json"
    with pytest.raises(ValueError, match="filename"):
        checkpoint.validate_manifest(changed)


@pytest.mark.parametrize("location", ["data", "cloudflare/.local/step3-sources/snapshot/data",
                                      "cloudflare/.local/collector-runs/" + "b" * 32 + "/before"])
def test_retirement_refuses_repository_sources_frozen_snapshots_and_before_models(inventories, tmp_path, location):
    original, manifest, _, raw = inventories
    destination = tmp_path / location
    shutil.copytree(original, destination)
    with pytest.raises(ValueError, match="isolated collector"):
        checkpoint.retire_sources(destination, manifest)
    assert bytes_in(destination) == raw


def test_retirement_checks_all_working_bytes_before_deleting_any_file(inventories, tmp_path):
    original, manifest, _, raw = inventories
    destination = tmp_path / "cloudflare/.local/collector-runs" / ("b" * 32) / "data"
    shutil.copytree(original, destination)
    (destination / "settings.json").write_text('{"unreviewed":true}', encoding="utf-8")
    with pytest.raises(ValueError, match="unverified working checkpoint"):
        checkpoint.retire_sources(destination, manifest)
    assert all((destination / name).read_bytes() == raw[name] for name in checkpoint.RETIRED_FILES)


def test_reviewed_import_map_keeps_retired_recovery_metadata_outside_current_authored_inputs():
    mapping = checkpoint.read_json(Path(__file__).resolve().parents[1] / "cloudflare/import-map.json")
    assert not checkpoint.RETIRED_FILES & mapping["sources"].keys()
    assert set(mapping["retired_sources"]) == checkpoint.RETIRED_FILES
    assert not checkpoint.RETIRED_FILES & checkpoint.authored_names()


def test_reviewed_united_cup_scores_replace_saved_results_without_overwriting_provider_history(tmp_path):
    authored, saved = tmp_path / "authored", tmp_path / "saved"
    authored.mkdir()
    saved.mkdir()
    for name in checkpoint.authored_names():
        (authored / name).write_bytes(b"same")
        (saved / name).write_bytes(b"same")
    cup = "united_cup_matches_arg.csv"
    (authored / cup).write_bytes(b"corrected")
    (saved / "wta_matches_arg.csv").write_bytes(b"collected")
    assert checkpoint.overlay_authored(authored, saved) == [cup]
    assert (saved / cup).read_bytes() == b"corrected"
    assert (saved / "wta_matches_arg.csv").read_bytes() == b"collected"


@pytest.mark.parametrize("boundary", [None, 123, "2026-11-14T23:00:00", "2026-02-30T00:00:00Z",
                                      "2026-11-15T24:00:00Z", "2026-11-15T00:00:01Z"])
def test_source_rejects_invalid_or_post_capture_match_history_boundary(inventories, boundary):
    _, manifest, _, _ = inventories
    manifest["matchHistorySince"] = boundary
    with pytest.raises(ValueError):
        checkpoint.validate_manifest(manifest)


def test_match_history_boundary_is_optional_for_recovery_and_compared_as_an_instant(inventories):
    _, manifest, _, _ = inventories
    assert checkpoint.validate_manifest(manifest) is manifest
    manifest["matchHistorySince"] = "2026-11-15T01:00:00+01:00"
    assert checkpoint.validate_manifest(manifest) is manifest
    del manifest["capturedAt"]
    with pytest.raises(ValueError, match="source capture"):
        checkpoint.validate_manifest(manifest)
