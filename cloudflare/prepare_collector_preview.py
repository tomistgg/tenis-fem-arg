"""Reconcile and package an isolated full-data collector preview; never deploys or fetches providers."""

from __future__ import annotations

import argparse
import json
import sqlite3
from contextlib import closing
from pathlib import Path

from cloudflare.assess_import import ROOT, fingerprints, json_text, read_json
from cloudflare.identity_patch import git_identity_hash
from cloudflare.prepare_read_release import (
    copy_missing_static_assets,
    digest,
    encoded,
    package_resources,
    resources_from_site,
)
from cloudflare.ranking_assets import build_ranking_assets
from cloudflare.rehearse_import import LOCAL, TABLE_ORDER, freeze_sources, local_path, rehearse, verify_release
from cloudflare.source_checkpoint import checkpoint_sources


def prepare(snapshot: Path | None = None) -> dict:
    from build_deploy_site import configure_read_api
    from html_generator import frontend_application_version

    snapshot = local_path(snapshot) if snapshot else freeze_sources(ROOT / "data")
    report = verify_release(rehearse(snapshot))
    views = read_json(Path(report["output"]) / "views.json")
    site = Path(views["output_root"]) / "restored"
    source = read_json(snapshot / "manifest.json")
    resources = resources_from_site(site)
    if resources["bootstrap"]["applicationVersion"] != frontend_application_version():
        raise ValueError("Frontend changed during the preview rehearsal; repeat with stable code.")
    manifest, blobs = checkpoint_sources(snapshot / "data", source["source_git_head"],
                                         normalized_at=source["frozen_at"], captured_at=source["frozen_at"],
                                         external_rankings=True)
    manifest["gitIdentityHash"] = git_identity_hash(source["source_git_head"])
    manifest["canonicalKeyOverrides"] = {}
    ranking_package = build_ranking_assets(snapshot / "data", resources, manifest, Path(report["output"]),
                                           LOCAL / "ranking-assets")
    ranking_ref = {"schemaVersion": 1, "bundleId": ranking_package["bundle_id"],
                   "origin": "https://00000000.wtarg-ranking-files.pages.dev"}
    manifest["rankingAssets"] = ranking_ref
    release = package_resources(resources, source, LOCAL / "step5-releases", source["frozen_at"],
                                ranking_assets=ranking_ref)
    output = local_path(Path(release["output"]))
    (output / "ranking-assets.json").write_bytes(encoded({"localPreviewOnly": True, **ranking_ref,
                                                         "directory": ranking_package["assets"]}))
    if manifest["sourceVersion"] != release["manifest"]["sourceVersion"]:
        raise ValueError("Read release and complete collector checkpoint have different inputs.")
    seed = output / "collector-seed.json"
    seed.write_bytes(encoded({"sourceManifest": manifest, "blobs": list(blobs.values())}))
    normalized = output / "normalized.ndjson"
    counts = {}
    with closing(sqlite3.connect(f"file:{Path(report['output']).as_posix()}/baseline.sqlite?mode=ro", uri=True)) as db:
        db.row_factory = sqlite3.Row
        with normalized.open("w", encoding="utf-8", newline="\n") as handle:
            for table in TABLE_ORDER:
                if table == "wta_snapshots":
                    continue
                count = 0
                for row in db.execute(f'SELECT * FROM "{table}"'):
                    handle.write(json_text({"table": table, "row": dict(row)}) + "\n")
                    count += 1
                counts[table] = count
    before = fingerprints(snapshot / "data")
    if before != source["sources"]:
        raise ValueError("The immutable source snapshot changed while preparing the collector preview.")
    copy_missing_static_assets(site)
    configure_read_api(site, "/")
    with normalized.open("rb") as handle:
        import hashlib

        normalized_hash = hashlib.file_digest(handle, "sha256").hexdigest()
    summary = {"scope": "Offline full-data collector preview; production and provider requests unchanged",
               "output": str(output), "site": str(site), "release_id": release["release_id"],
               "rehearsal": report["output"], "source_snapshot": str(snapshot),
               "source_sha256": source["source_sha256"], "application_version": frontend_application_version(),
               "source_files": len(manifest["files"]), "source_raw_bytes": manifest["totalRawBytes"],
               "source_gzip_bytes": manifest["totalGzipBytes"], "source_blobs": len(blobs),
               "source_seed_bytes": seed.stat().st_size, "source_seed_sha256": digest(seed.read_bytes()),
               "ranking_asset_bundle": ranking_package["bundle_id"], "ranking_asset_files": ranking_package["files"],
               "ranking_asset_bytes": ranking_package["bytes"],
               "normalized_rows": counts, "normalized_sha256": normalized_hash,
               "resources": release["resources"], "d1_rows": release["d1_rows"],
               "asset_parts": release["asset_parts"], "views": views,
               "sources_unchanged": True, "published": False}
    (output / "collector-preview-verification.json").write_bytes(encoded(summary))
    (LOCAL / "step5-latest.json").write_bytes(encoded({"output": str(output), "site": str(site),
                                                     "release_id": release["release_id"]}))
    return summary


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--snapshot", type=Path, help="Reuse an immutable ignored source snapshot.")
    args = parser.parse_args()
    result = prepare(args.snapshot)
    print(json.dumps({key: result[key] for key in ("output", "site", "release_id", "source_files", "source_blobs",
                                                  "source_raw_bytes", "source_gzip_bytes", "published")}, indent=2))


if __name__ == "__main__":
    main()
