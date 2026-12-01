"""Prepare immutable WTARG read projections from a reconciled local import, without publishing."""

from __future__ import annotations

import argparse
import hashlib
import json
import re
import shutil
import uuid
from pathlib import Path

from cloudflare.assess_import import ROOT, fingerprints, json_text, read_json
from cloudflare.import_rankings import write_immutable
from cloudflare.rehearse_import import LOCAL, compare_sources, local_path, snapshot_row
from cloudflare.verify_import_views import verify_views
from time_utils import utc_now
from utils import dumps_wta_rankings_bundle

PART_BYTES = 256 * 1024
MAX_RESOURCE_BYTES = 32 * 1024 * 1024
RESOURCE_NAME = re.compile(r"^(bootstrap|identities|history|rankings-latest|rankings-\d{4})$")
BUNDLE = re.compile(r"\Awindow\.(\w+) = (.*);\s*\Z", re.DOTALL)


def encoded(value: object) -> bytes:
    # Object insertion order controls several existing menus and must survive the read adapter.
    return json_text(value).encode("utf-8")


def digest(value: bytes) -> str:
    return hashlib.sha256(value).hexdigest()


def text_parts(text: str):
    """Split on Unicode boundaries while bounding both D1 rows and individual responses."""
    raw = text.encode("utf-8")
    if not raw or len(raw) > MAX_RESOURCE_BYTES:
        raise ValueError("Read resources must be nonempty and at most 32 MiB.")
    start = 0
    while start < len(raw):
        end = min(start + PART_BYTES, len(raw))
        while end < len(raw) and raw[end] & 0xC0 == 0x80:
            end -= 1
        yield raw[start:end].decode("utf-8")
        start = end


def bundle_value(path: Path, expected_global: str):
    match = BUNDLE.fullmatch(path.read_text(encoding="utf-8-sig"))
    if not match or match[1] != expected_global:
        raise ValueError(f"Unexpected browser bundle contract: {path.name}")
    expression = match[2]
    if expected_global.startswith("__WTA_RANKINGS_"):
        prefix = "(function() {\n  const b = "
        if not expression.startswith(prefix):
            raise ValueError(f"Unexpected ranking codec: {path.name}")
        value, _ = json.JSONDecoder().raw_decode(expression, len(prefix))
        # Reject any executable suffix except the existing, developer-owned decoder.
        if dumps_wta_rankings_bundle(value) != expression:
            raise ValueError(f"Ranking codec differs from its existing formatter: {path.name}")
        return value
    return json.loads(expression)


def resources_from_site(site: Path) -> dict:
    """Convert only the existing public projections; never expose raw import/config/job records."""
    bootstrap = read_json(site / "data/read-bootstrap.json")
    if (bootstrap.get("schemaVersion") != 1
            or not re.fullmatch(r"[a-f0-9]{64}", bootstrap.get("applicationVersion", ""))):
        raise ValueError("The generated read bootstrap is missing its frontend contract.")
    generated = bundle_value(site / "assets/js/generated-data.js", "__WTARG_GENERATED_DATA__")
    if bootstrap["data"] != generated:
        raise ValueError("Read bootstrap data differs from the existing static data projection.")
    resources = {
        "bootstrap": bootstrap,
        "identities": bundle_value(site / "data/player_aliases_wta_itf_bundle.js", "__WTA_PLAYER_MAPPING__"),
        "history": bundle_value(site / "data/history_data_bundle.js", "__WTA_HISTORY_DATA__"),
    }
    for path in sorted((site / "data").glob("wta_rankings_*_bundle.js")):
        suffix = path.name.removeprefix("wta_rankings_").removesuffix("_bundle.js")
        if suffix != "latest" and not re.fullmatch(r"\d{4}", suffix):
            raise ValueError(f"Unexpected ranking bundle: {path.name}")
        global_name = "__WTA_RANKINGS_LATEST__" if suffix == "latest" else f"__WTA_RANKINGS_{suffix}__"
        resources[f"rankings-{suffix}"] = bundle_value(path, global_name)
    if "rankings-latest" not in resources:
        raise ValueError("The read release needs the same latest ranking bundle as the static website.")
    return resources


def package_resources(resources: dict, source: dict, output_root: Path, prepared_at: str,
                      *, ranking_assets: dict | None = None) -> dict:
    """Build a bounded import plan plus static assets; acceptance is local-preview-only."""
    output_root = local_path(output_root)
    if not 4 <= len(resources) <= 64 or any(not RESOURCE_NAME.fullmatch(key) for key in resources):
        raise ValueError("Invalid public resource inventory.")
    descriptions, parts = {}, {}
    for name, value in resources.items():
        raw = encoded(value)
        chunks = list(text_parts(raw.decode("utf-8")))
        parts[name] = chunks
        descriptions[name] = {
            "storage": "d1" if name == "bootstrap" else "asset", "sha256": digest(raw), "bytes": len(raw),
            "parts": [{"sha256": digest(part.encode("utf-8")), "bytes": len(part.encode("utf-8"))} for part in chunks],
        }
        if ranking_assets and name.startswith("rankings-"):
            descriptions[name].update(assetStore="rankings", assetReleaseId=ranking_assets["bundleId"])
        if len(chunks) > 256 or json.loads("".join(chunks)) != value:
            raise ValueError(f"Resource round-trip failed: {name}")
    core = {
        "schemaVersion": 1, "applicationVersion": resources["bootstrap"]["applicationVersion"],
        "sourceVersion": source["source_sha256"], "sourceFrozenAt": source["frozen_at"],
        "preparedAt": prepared_at, "resources": descriptions,
    }
    if ranking_assets:
        core["rankingAssets"] = ranking_assets
    release_id = digest(encoded(core))
    manifest = {**core, "releaseId": release_id}
    manifest_text = encoded(manifest).decode("utf-8")
    output = local_path(output_root / release_id)
    rows = []
    for name, chunks in parts.items():
        if ranking_assets and name.startswith("rankings-"):
            continue
        for index, part in enumerate(chunks):
            payload = {"text": part}
            if name == "bootstrap":
                rows.append(snapshot_row("wtarg:read_part", f"{release_id}:{name}:{index}", payload, prepared_at))
            else:
                path = output / "assets/wtarg-assets" / release_id / name / f"{index}.json"
                write_immutable(path, encoded(payload))
    # The accepted hash identifies the exact stored manifest bytes, not a reserialization in the Worker.
    rows.append({"kind": "wtarg:read_manifest", "scope": release_id, "payload_json": manifest_text,
                 "fetched_at": prepared_at, "expires_at": None})
    rows.append(snapshot_row("wtarg:read_accepted", release_id,
                             {"schemaVersion": 1, "releaseId": release_id,
                              "manifestSha256": digest(manifest_text.encode("utf-8"))}, prepared_at))
    rows.append(snapshot_row("wtarg:read_current", "global",
                             {"schemaVersion": 1, "releaseId": release_id}, prepared_at))
    for row in rows:
        if len(row["payload_json"].encode("utf-8")) > 1_900_000:
            raise ValueError("Oversized read-release snapshot.")
    plan = {"schemaVersion": 1, "localPreviewOnly": True, "manifest": manifest, "snapshots": rows}
    write_immutable(output / "manifest.json", encoded(manifest))
    write_immutable(output / "preview-plan.json", encoded(plan))
    return {"output": str(output), "release_id": release_id, "resources": len(resources),
            "d1_rows": len(rows), "d1_payload_bytes": sum(len(row["payload_json"].encode("utf-8")) for row in rows),
            "asset_parts": sum(len(parts[name]) for name in parts if name != "bootstrap"),
            "asset_payload_bytes": sum(len(encoded({"text": part})) for name in parts if name != "bootstrap"
                                       for part in parts[name]), "manifest": manifest}


def validate_baseline(rehearsal: Path) -> tuple[dict, dict]:
    rehearsal = local_path(rehearsal)
    report = read_json(rehearsal / "reconciliation.json")
    if not all(report.get(key) for key in ("verified", "views_verified", "publication_and_rollback_rehearsed")):
        raise ValueError("Step 4 requires a fully verified Step 3 baseline.")
    source_dir = local_path(Path(report["source_snapshot"]))
    source = read_json(source_dir / "manifest.json")
    if (fingerprints(source_dir / "data") != source["sources"]
            or digest(encoded(source["sources"])) != source["source_sha256"]
            or source["source_sha256"] != report["source_sha256"]):
        raise ValueError("The frozen baseline has changed.")
    # Frontend changes are expected in Step 4; normalization/schema changes need a new Step 3 rehearsal.
    for name, expected in report["contracts"].items():
        path = ROOT.parent / name
        is_frontend = path.is_relative_to(ROOT / "web") or path in (
            ROOT / "html_generator.py", ROOT / "build_deploy_site.py", ROOT / "generated_artifacts.py",
        )
        if not is_frontend and digest(path.read_bytes()) != expected:
            raise ValueError(f"Import contract changed; repeat Step 3 before using it: {name}")
    compare_sources(source_dir / "data", local_path(Path(report["restored_data"])))
    return report, source


def copy_missing_static_assets(site: Path) -> None:
    """Add photos/fonts/flags without overwriting the freshly rendered application files."""
    for source, destination in ((ROOT / "assets", site / "assets"), (ROOT / "data/flags", site / "data/flags")):
        if source.is_dir():
            for path in source.rglob("*"):
                if path.is_file():
                    target = destination / path.relative_to(source)
                    if not target.exists():
                        target.parent.mkdir(parents=True, exist_ok=True)
                        shutil.copy2(path, target)
    for name in ("site.webmanifest", "CNAME"):
        if (ROOT / name).is_file():
            shutil.copy2(ROOT / name, site / name)


def prepare(rehearsal: Path) -> dict:
    from html_generator import frontend_application_version

    application_version = frontend_application_version()
    report, source = validate_baseline(rehearsal)
    render_root = local_path(LOCAL / "step4-renders" / uuid.uuid4().hex)
    views = verify_views(Path(report["source_snapshot"]) / "data", Path(report["restored_data"]),
                         render_root, report["frozen_at"])
    if not views["success"]:
        raise ValueError(f"Read projection views differ; inspect {views['output_root']}")
    site = Path(views["output_root"]) / "restored"
    resources = resources_from_site(site)
    if (frontend_application_version() != application_version
            or resources["bootstrap"]["applicationVersion"] != application_version):
        raise ValueError("Website code changed during rendering; retry with stable frontend sources.")
    prepared_at = utc_now().isoformat()
    result = package_resources(resources, source, LOCAL / "step4-releases", prepared_at)
    validate_baseline(rehearsal)
    copy_missing_static_assets(site)
    # Only this ignored preview is opted in; production builds retain their static behavior.
    from build_deploy_site import configure_read_api

    configure_read_api(site, "/")
    if frontend_application_version() != application_version:
        raise ValueError("Website code changed during preview preparation; the preview pointer was not changed.")
    summary = {**result, "site": str(site), "rehearsal": str(rehearsal.resolve()),
               "source_version": source["source_sha256"], "sources_unchanged": True,
               "views": views, "published": False}
    (Path(result["output"]) / "verification.json").write_bytes(encoded(summary))
    (LOCAL / "step4-latest.json").write_bytes(encoded({"output": result["output"], "site": str(site),
                                                     "release_id": result["release_id"]}))
    return summary


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--rehearsal", type=Path)
    args = parser.parse_args()
    rehearsal = args.rehearsal or Path(read_json(LOCAL / "step3-latest.json")["output"])
    result = prepare(rehearsal)
    print(f"Prepared {result['resources']} public resources; {result['d1_rows']} local D1 snapshot rows "
          f"and {result['asset_parts']} static parts. Nothing was published.")
    print(f"Read-release preview plan: {result['output']}")


if __name__ == "__main__":
    main()
