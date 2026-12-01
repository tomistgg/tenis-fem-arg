"""The public read release preserves projections without leaking arbitrary imported records."""

import json
from pathlib import Path

import pytest

from cloudflare import prepare_read_release as release
from cloudflare import rehearse_import as rehearsal
from utils import dumps_wta_rankings_bundle


def test_ranking_codec_is_read_without_executing_javascript(tmp_path):
    value = {"p": [["Name", "ARG", "2000-01-01"]], "d": {"2026-11-09": [[1, 100, 0]]}}
    path = tmp_path / "bundle.js"
    path.write_text(f"window.__WTA_RANKINGS_2026__ = {dumps_wta_rankings_bundle(value)};\n", encoding="utf-8")
    assert release.bundle_value(path, "__WTA_RANKINGS_2026__") == value
    path.write_text(path.read_text(encoding="utf-8").replace("return o;", "fetch('/secret'); return o;"),
                    encoding="utf-8")
    with pytest.raises(ValueError, match="codec differs"):
        release.bundle_value(path, "__WTA_RANKINGS_2026__")
    with pytest.raises(ValueError, match="browser bundle"):
        release.bundle_value(path, "__WTA_RANKINGS_LATEST__")


def test_unicode_parts_preserve_bytes_and_bounds():
    text = "abé🇦🇷\n\"" * 50000
    parts = list(release.text_parts(text))
    assert "".join(parts) == text
    assert all(len(part.encode("utf-8")) <= release.PART_BYTES for part in parts)
    with pytest.raises(ValueError, match="nonempty"):
        list(release.text_parts(""))


def fixture_resources():
    return {"bootstrap": {"schemaVersion": 1, "applicationVersion": "a" * 64, "data": {}, "fragments": {}},
            "history": [{"result": "6-2"}], "identities": [{"name": "Player"}],
            "rankings-latest": {"p": [], "d": {}}}


def test_projection_plan_is_immutable_and_keeps_only_bootstrap_in_d1(tmp_path, monkeypatch):
    monkeypatch.setattr(rehearsal, "LOCAL", tmp_path)
    resources = fixture_resources()
    source = {"source_sha256": "b" * 64, "frozen_at": "2026-11-14T00:00:00Z"}
    result = release.package_resources(resources, source, tmp_path / "releases", "2026-11-14T01:00:00Z")
    assert result == release.package_resources(resources, source, tmp_path / "releases", "2026-11-14T01:00:00Z")
    base = Path(result["output"])
    plan = json.loads((base / "preview-plan.json").read_bytes())
    assert plan["localPreviewOnly"] is True
    manifest = plan["manifest"]
    rows = {(row["kind"], row["scope"]): row for row in plan["snapshots"]}
    manifest_row = rows[("wtarg:read_manifest", result["release_id"])]
    accepted = json.loads(rows[("wtarg:read_accepted", result["release_id"])]["payload_json"])
    assert accepted["manifestSha256"] == release.digest(manifest_row["payload_json"].encode("utf-8"))
    assert all(":bootstrap:" in scope for kind, scope in rows if kind == "wtarg:read_part")
    for name, descriptor in manifest["resources"].items():
        reconstructed = []
        for index, part in enumerate(descriptor["parts"]):
            if name == "bootstrap":
                body = json.loads(rows[("wtarg:read_part", f"{result['release_id']}:{name}:{index}")]["payload_json"])
            else:
                asset_path = base / f"assets/wtarg-assets/{result['release_id']}/{name}/{index}.json"
                body = json.loads(asset_path.read_bytes())
            assert release.digest(body["text"].encode("utf-8")) == part["sha256"]
            reconstructed.append(body["text"])
        assert json.loads("".join(reconstructed)) == resources[name]
    asset = next((base / "assets").rglob("*.json"))
    asset.write_text("corrupt", encoding="utf-8")
    with pytest.raises(ValueError, match="Immutable"):
        release.package_resources(resources, source, tmp_path / "releases", "2026-11-14T01:00:00Z")


def test_projection_inventory_rejects_private_names_and_output_escape(tmp_path, monkeypatch):
    monkeypatch.setattr(rehearsal, "LOCAL", tmp_path)
    resources = {**fixture_resources(), "wtarg:source_state": {"private": True}}
    with pytest.raises(ValueError, match="inventory"):
        release.package_resources(resources, {}, tmp_path / "releases", "now")
    with pytest.raises(ValueError, match="below"):
        release.package_resources(fixture_resources(), {}, tmp_path.parent / "escape", "now")


def test_frontend_edit_during_render_cannot_accept_a_preview(tmp_path, monkeypatch):
    import html_generator

    versions = iter(("a" * 64, "b" * 64))
    monkeypatch.setattr(html_generator, "frontend_application_version", lambda: next(versions))
    monkeypatch.setattr(rehearsal, "LOCAL", tmp_path)
    monkeypatch.setattr(release, "LOCAL", tmp_path)
    monkeypatch.setattr(release, "validate_baseline", lambda path: (
        {"source_snapshot": str(tmp_path / "source"), "restored_data": str(tmp_path / "restored"), "frozen_at": "now"},
        {},
    ))
    views = {"success": True, "output_root": str(tmp_path / "views")}
    monkeypatch.setattr(release, "verify_views", lambda *args: views)
    monkeypatch.setattr(release, "resources_from_site", lambda path: fixture_resources())
    with pytest.raises(ValueError, match="code changed during rendering"):
        release.prepare(tmp_path / "baseline")
    assert not (tmp_path / "step4-latest.json").exists()
