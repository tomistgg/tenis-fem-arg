"""Prepare, verify and accept one cutover release under the administrative mutation fence."""

from __future__ import annotations

import argparse
import base64
import json
import re
import shutil
import tempfile
import time
import uuid
from pathlib import Path
from urllib.parse import urlsplit

import requests

from cloudflare.assess_import import ROOT, fingerprints, read_json
from cloudflare.build_website import _render
from cloudflare.catchup_package import load_package
from cloudflare.collector_runner import make_read_release
from cloudflare.prepare_read_release import digest, encoded, resources_from_site
from cloudflare.ranking_assets import _checked_package, build_ranking_assets
from cloudflare.rehearse_import import local_path, snapshot_row
from cloudflare.source_checkpoint import unpack_sources, validate_manifest, validate_ranking_reference

LOCAL = ROOT / "cloudflare/.local"
KINDS = {"wtarg:source_blob", "wtarg:read_part", "wtarg:read_part_meta", "wtarg:source_manifest", "wtarg:read_manifest"}
POINTERS = ("wtarg:read_current", "wtarg:source_current", "wtarg:read_previous", "wtarg:source_previous")
HASH = re.compile(r"[a-f0-9]{64}")


def _file(root: Path, relative: str) -> Path:
    path = root / relative
    if (not isinstance(relative, str) or path.is_symlink() or not path.resolve().is_relative_to(root.resolve())
            or not path.is_file()):
        raise ValueError("A release artifact is missing or escapes its immutable package.")
    return path


def _identity(value: dict, field: str) -> str:
    return digest(encoded({key: item for key, item in value.items() if key != field}))


def _release_contracts() -> dict:
    directory = Path(__file__).parent
    return {name: digest((directory / name).read_bytes()) for name in
            ("cutover_release.py", "collector_runner.py", "build_website.py", "prepare_read_release.py",
             "ranking_assets.py", "source_checkpoint.py")}


def _source(package: Path, plan: dict) -> dict:
    source = validate_manifest(read_json(_file(package, "source-manifest.json")))
    if (source["sourceVersion"] != plan["afterSourceVersion"]
            or source["sourceRevision"] != plan["sourceRevision"] or source.get("inventoryVersion") != 2):
        raise ValueError("Release sources differ from the reviewed cutover generation.")
    return source


def _raw_sources(source: dict) -> list[dict]:
    return [{"name": item["name"], "bytes": item["rawBytes"], "sha256": item["rawSha256"]}
            for item in source["files"]]


def _ranking_proof(reference: dict, mirror: dict, proof_path: Path) -> dict:
    validate_ranking_reference(reference)
    if urlsplit(reference["origin"]).hostname.split(".", 1)[0] == "00000000":
        raise ValueError("A simulated ranking origin cannot enter a cutover release.")
    proof = read_json(proof_path)
    directory = Path(mirror["assets"])
    files = [path for path in directory.rglob("*") if path.is_file()]
    if (mirror["bundle_id"] != reference["bundleId"] or proof.get("verified") is not True
            or proof.get("reference") != reference or proof.get("filesVerified") != len(files)
            or proof.get("filesExpected") != len(files)
            or proof.get("bytesVerified") != sum(path.stat().st_size for path in files)
            or proof.get("bytesExpected") != proof.get("bytesVerified")):
        raise ValueError("Publish and verify the matching immutable ranking files before preparing this release.")
    return proof


def _validate_support_rows(rows: list[dict], manifest: dict, source: dict, blobs: list[dict]) -> None:
    allowed = {("wtarg:source_blob", blob["sha256"]): encoded(blob).decode() for blob in blobs}
    release_id = manifest["releaseId"]
    allowed.update({("wtarg:read_manifest", release_id): encoded(manifest).decode(),
                    ("wtarg:source_manifest", release_id): encoded(source).decode()})
    resources = manifest["resources"]
    if len(resources) > 64:
        raise ValueError("A first release has too many public resources.")
    for name, resource in resources.items():
        if (not re.fullmatch(r"bootstrap|identities|history|rankings-latest|rankings-\d{4}", name)
                or resource.get("storage") not in {"d1", "asset"}
                or not HASH.fullmatch(str(resource.get("sha256", "")))
                or type(resource.get("bytes")) is not int or not 0 < resource["bytes"] <= 32 * 1024 * 1024
                or not isinstance(resource.get("parts"), list) or not 1 <= len(resource["parts"]) <= 256):
            raise ValueError("An unsupported public resource entered the release plan.")
        if "d1ReleaseId" in resource or resource.get("assetStore", "rankings") != "rankings":
            raise ValueError("A first release cannot reference an unrelated accepted generation.")
        total = 0
        for index, part in enumerate(resource["parts"]):
            if (not isinstance(part, dict) or not HASH.fullmatch(str(part.get("sha256", "")))
                    or type(part.get("bytes")) is not int or not 0 < part["bytes"] <= 1_000_000):
                raise ValueError("A public resource part has an invalid descriptor.")
            total += part["bytes"]
            if resource["storage"] == "d1":
                scope = f"{release_id}:{name}:{index}"
                allowed[("wtarg:read_part", scope)] = None
                allowed[("wtarg:read_part_meta", scope)] = encoded(part).decode()
        if total != resource["bytes"]:
            raise ValueError("Public resource part sizes do not add up.")
    if {(row["kind"], row["scope"]) for row in rows} != set(allowed):
        raise ValueError("Release support rows differ from the complete approved inventory.")
    for row in rows:
        key = row["kind"], row["scope"]
        if allowed[key] is not None and row["payload_json"] != allowed[key]:
            raise ValueError("Release support row content differs from its approved descriptor.")
        if row["kind"] == "wtarg:read_part":
            _, name, index = row["scope"].split(":")
            envelope = json.loads(row["payload_json"])
            part = resources[name]["parts"][int(index)]
            if not isinstance(envelope, dict) or set(envelope) != {"text"} or not isinstance(envelope["text"], str):
                raise ValueError("A public resource part has an invalid envelope.")
            raw = envelope["text"].encode("utf-8")
            if (len(raw) != part["bytes"] or digest(raw) != part["sha256"]
                    or part.get("storedBytes") != len(encoded(envelope))):
                raise ValueError("A public resource row differs from its approved descriptor.")


def _render_inputs(package: Path, *, renderer=None,
                   api: str = "https://tennis-wta-api.schiter-tomas.workers.dev") -> tuple:
    """Share the exact frozen, offline rendering path between dataset and release preparation."""
    from html_generator import frontend_application_version

    package, plan = load_package(package)
    source = _source(package, plan)
    data = local_path(Path(plan["sourceSnapshot"]))
    if fingerprints(data) != _raw_sources(source):
        raise ValueError("The frozen cutover sources changed before release preparation.")
    version = frontend_application_version()
    if version != plan["applicationVersion"]:
        raise ValueError("Website code differs from the cutover package.")
    work = local_path(LOCAL / "cutover-releases" / uuid.uuid4().hex)
    work.mkdir(parents=True, exist_ok=False)
    copied, site = work / "data", work / "site"
    shutil.copytree(data, copied)
    flags = ROOT / "data/flags"
    if flags.is_dir():
        shutil.copytree(flags, copied / "flags")
    result = (renderer or _render)(copied, site, source["capturedAt"], api)
    if (not isinstance(result, dict) or result.get("success") is not True
            or result.get("sources_unchanged") is not True or result.get("network_attempts") != 0
            or fingerprints(copied) != _raw_sources(source) or fingerprints(data) != _raw_sources(source)):
        raise ValueError("The release renderer changed sources or attempted network collection.")
    resources = resources_from_site(site)
    if resources["bootstrap"]["applicationVersion"] != version or frontend_application_version() != version:
        raise ValueError("The rendered website and cutover application versions differ.")
    return work, package, plan, source, resources, version


def prepare_ranking_package(package: Path, *, renderer=None,
                            api: str = "https://tennis-wta-api.schiter-tomas.workers.dev") -> dict:
    """Build changed ranking files before their separately approved publication and production sealing."""
    work, package, plan, source, resources, _ = _render_inputs(package, renderer=renderer, api=api)
    ranking = build_ranking_assets(work / "data", resources, source,
                                  Path(plan["afterModel"]).parent, work / "rankings")
    _checked_package(ranking)
    load_package(package)
    report = {**ranking, "cutoverPlanId": plan["planId"], "sourceVersion": source["sourceVersion"],
              "sourceRevision": source["sourceRevision"], "localOnly": plan["localOnly"],
              "providersFetched": False, "published": False, "report": str(work / "ranking-assets.json")}
    Path(report["report"]).write_bytes(encoded(report))
    return report


def prepare_release(package: Path, *, renderer=None, ranking_reference: Path | None = None,
                    ranking_proof: Path | None = None,
                    api: str = "https://tennis-wta-api.schiter-tomas.workers.dev") -> dict:
    """Render an exact frozen generation offline; this function never publishes or writes D1."""
    work, package, plan, source, resources, version = _render_inputs(package, renderer=renderer, api=api)
    copied = work / "data"
    ranking = None
    if any(item.get("storage") == "ranking-assets" for item in source["files"]):
        if not source.get("rankingAssets"):
            raise ValueError("Changed ranking files require a verified publication before release preparation.")
        reference_path = ranking_reference or LOCAL / "ranking-production-reference.json"
        reference = validate_ranking_reference(read_json(reference_path))
        if reference != source["rankingAssets"]:
            raise ValueError("Ranking reference differs from the cutover source generation.")
        ranking = build_ranking_assets(copied, resources, source, Path(plan["afterModel"]).parent, work / "rankings")
        proof_path = ranking_proof or reference_path.parent / "ranking-deployment-verification.json"
        _ranking_proof(reference, ranking, proof_path)
        _checked_package(ranking)
        (work / "ranking-proof.json").write_bytes(encoded(read_json(proof_path)))
    manifest, uploads = make_read_release(resources, source, {})
    release_id, stamp = manifest["releaseId"], manifest["preparedAt"]
    rows = []
    blobs = read_json(_file(package, "source-blobs.json"))
    for blob in blobs:
        rows.append(snapshot_row("wtarg:source_blob", blob["sha256"], blob, stamp))
    for upload in uploads:
        scope = f"{release_id}:{upload['resource']}:{upload['index']}"
        part = manifest["resources"][upload["resource"]]["parts"][upload["index"]]
        rows.extend([snapshot_row("wtarg:read_part", scope, {"text": upload["text"]}, stamp),
                     snapshot_row("wtarg:read_part_meta", scope, part, stamp)])
    rows.extend([snapshot_row("wtarg:source_manifest", release_id, source, stamp),
                 snapshot_row("wtarg:read_manifest", release_id, manifest, stamp)])
    descriptors = []
    for index, row in enumerate(rows):
        raw = encoded(row)
        relative = f"rows/{index:06d}.json"
        target = work / relative
        target.parent.mkdir(exist_ok=True)
        target.write_bytes(raw)
        descriptors.append({"index": index, "path": relative, "sha256": digest(raw), "bytes": len(raw)})
    core = {"schemaVersion": 1, "cutoverPlanId": plan["planId"], "cutoverPackage": str(package),
            "manifest": manifest, "sourceManifest": source, "rows": descriptors,
            "applicationVersion": version, "sourceVersion": source["sourceVersion"],
            "localOnly": plan["localOnly"], "reviewedProductionRevision": plan["reviewedProductionRevision"],
            "rankingMirror": ranking,
            "rankingProofSha256": digest((work / "ranking-proof.json").read_bytes()) if ranking else None,
            "rendererContracts": _release_contracts(), "providersFetched": False, "published": False}
    release = {**core, "releasePlanId": digest(encoded(core))}
    (work / "release-plan.json").write_bytes(encoded(release))
    load_release(work, package)
    return {"output": str(work), "release_plan_id": release["releasePlanId"], "release_id": release_id,
            "rows": len(rows), "localOnly": plan["localOnly"], "published": False, "providersFetched": False}


def load_release(path: Path, package: Path | None = None) -> tuple[Path, dict, Path, dict]:
    path = local_path(path)
    release = read_json(_file(path, "release-plan.json"))
    if (release.get("schemaVersion") != 1 or not HASH.fullmatch(str(release.get("releasePlanId", "")))
            or _identity(release, "releasePlanId") != release["releasePlanId"]):
        raise ValueError("The immutable release plan changed.")
    package, plan = load_package(package or Path(release["cutoverPackage"]))
    source = _source(package, plan)
    manifest = release.get("manifest", {})
    if (release.get("cutoverPlanId") != plan["planId"] or release.get("sourceManifest") != source
            or release.get("applicationVersion") != plan["applicationVersion"]
            or release.get("sourceVersion") != plan["afterSourceVersion"]
            or manifest.get("sourceVersion") != source["sourceVersion"]
            or manifest.get("applicationVersion") != plan["applicationVersion"]
            or _identity(manifest, "releaseId") != manifest.get("releaseId")
            or manifest.get("sourceFrozenAt") != source["capturedAt"]
            or release.get("rendererContracts") != _release_contracts()):
        raise ValueError("Release identity, source or application version differs from its cutover plan.")
    if not {"bootstrap", "identities", "history", "rankings-latest"}.issubset(manifest.get("resources", {})):
        raise ValueError("The first release is missing a required public resource.")
    rows = list(_rows(path, release))
    _validate_support_rows(rows, manifest, source, read_json(_file(package, "source-blobs.json")))
    expected = {(row["kind"], row["scope"]) for row in rows}
    if len(expected) != len(rows):
        raise ValueError("Release support rows contain a duplicate immutable identity.")
    for kind, payload in (("wtarg:read_manifest", manifest), ("wtarg:source_manifest", source)):
        matches = [row for row in rows if row["kind"] == kind and row["scope"] == manifest["releaseId"]]
        if len(matches) != 1 or matches[0]["payload_json"] != encoded(payload).decode():
            raise ValueError("Release support manifests do not match the exact approved bytes.")
    ranking = release.get("rankingMirror")
    if ranking:
        if digest(_file(path, "ranking-proof.json").read_bytes()) != release.get("rankingProofSha256"):
            raise ValueError("Ranking publication evidence changed.")
        core = _checked_package(ranking)
        _ranking_proof(source["rankingAssets"], ranking, path / "ranking-proof.json")
        for name, descriptor in manifest["resources"].items():
            if descriptor["storage"] == "asset":
                published = {key: descriptor[key] for key in ("sha256", "bytes", "parts")}
                if (descriptor.get("assetStore") != "rankings"
                        or descriptor.get("assetReleaseId") != source["rankingAssets"]["bundleId"]
                        or core["resources"].get(name) != published):
                    raise ValueError("Public ranking resources differ from their verified immutable dataset.")
    elif source.get("rankingAssets") or any(item["storage"] != "d1" for item in manifest["resources"].values()):
        raise ValueError("The release requires a verified ranking mirror.")
    return path, release, package, plan


def _rows(path: Path, release: dict):
    descriptors = release.get("rows")
    if not isinstance(descriptors, list) or not 2 <= len(descriptors) <= 10000:
        raise ValueError("Release support rows are missing or unbounded.")
    for index, descriptor in enumerate(descriptors):
        if descriptor.get("index") != index or descriptor.get("path") != f"rows/{index:06d}.json":
            raise ValueError("Release support row order changed.")
        raw = _file(path, descriptor["path"]).read_bytes()
        if len(raw) != descriptor.get("bytes") or len(raw) > 1_100_000 or digest(raw) != descriptor.get("sha256"):
            raise ValueError("A release support row failed its checksum or size bound.")
        row = json.loads(raw)
        if (set(row) != {"kind", "scope", "payload_json", "fetched_at", "expires_at"}
                or row["kind"] not in KINDS or not isinstance(row["scope"], str) or row["expires_at"] is not None
                or not isinstance(row["payload_json"], str) or not isinstance(json.loads(row["payload_json"]), dict)):
            raise ValueError("A release support row targets an unsupported snapshot.")
        yield row


def _saved(client, kind: str, scope: str) -> str | None:
    from cloudflare.stage_production_import import query

    rows = query(client, "SELECT payload_json FROM wta_snapshots WHERE kind=? AND scope=?", (kind, scope))
    return rows[0]["payload_json"] if rows else None


def validate_release(client, release_path: Path, package: Path | None = None) -> dict:
    """Verify staged exact bytes, complete public resources and lossless source restoration."""
    path, release, _, plan = load_release(release_path, package)
    manifest, source = release["manifest"], release["sourceManifest"]
    for index, row in enumerate(_rows(path, release)):
        if _saved(client, row["kind"], row["scope"]) != row["payload_json"]:
            raise ValueError("A staged immutable release row is missing or changed.")
        receipt = encoded({"index": index, "rowSha256": release["rows"][index]["sha256"]}).decode()
        if _saved(client, "wtarg:cutover_release_row", f"{plan['planId']}:{index:06d}") != receipt:
            raise ValueError("A staged release receipt is missing or changed.")
    ranking = release.get("rankingMirror")
    assets = Path(ranking["assets"]) if ranking else None
    external = {part["sha256"] for file in source["files"] if file.get("storage") == "ranking-assets"
                for part in file["parts"]}

    def blob(checksum):
        if checksum in external:
            raw = _file(assets, f"source/{checksum}.bin").read_bytes()
            return {"sha256": checksum, "bytes": len(raw), "base64": base64.b64encode(raw).decode("ascii")}
        raw = _saved(client, "wtarg:source_blob", checksum)
        if raw is None:
            raise ValueError("An original or new recovery source chunk is missing.")
        return json.loads(raw)

    LOCAL.mkdir(parents=True, exist_ok=True)
    with tempfile.TemporaryDirectory(prefix="cutover-verify-", dir=LOCAL) as directory:
        target = Path(directory).resolve()
        if not target.is_relative_to(LOCAL.resolve()):
            raise ValueError("Source verification must remain within the isolated local directory.")
        unpack_sources(source, target / "data", blob)
    for name, resource in manifest["resources"].items():
        body = bytearray()
        for index, part in enumerate(resource["parts"]):
            if resource["storage"] == "asset":
                envelope = read_json(_file(assets, f"public/{name}/{index}.json"))
            else:
                scope = f"{manifest['releaseId']}:{name}:{index}"
                envelope = json.loads(_saved(client, "wtarg:read_part", scope) or "null")
                if json.loads(_saved(client, "wtarg:read_part_meta", scope) or "null") != part:
                    raise ValueError("A public resource receipt is missing or changed.")
            if not isinstance(envelope, dict) or set(envelope) != {"text"} or not isinstance(envelope["text"], str):
                raise ValueError("A public resource part has an invalid envelope.")
            raw = envelope["text"].encode("utf-8")
            if len(raw) != part["bytes"] or digest(raw) != part["sha256"]:
                raise ValueError("A public resource part failed its checksum.")
            body.extend(raw)
        if len(body) != resource["bytes"] or digest(body) != resource["sha256"]:
            raise ValueError("A complete public resource failed its checksum.")
        value = json.loads(body)
        if name == "bootstrap" and (value.get("schemaVersion") != 1
                                    or value.get("applicationVersion") != manifest["applicationVersion"]):
            raise ValueError("The public bootstrap belongs to different website code.")
    return release


def verify_published_ranking(release: dict, *, fetcher=None) -> dict:
    """Recheck the pinned public dataset without forwarding collector or Cloudflare credentials."""
    ranking = release.get("rankingMirror")
    if not ranking:
        return {"filesVerified": 0, "bytesVerified": 0}
    reference = validate_ranking_reference(release["sourceManifest"]["rankingAssets"])
    if (ranking.get("bundle_id") != reference["bundleId"]
            or urlsplit(reference["origin"]).hostname.split(".", 1)[0] == "00000000"):
        raise ValueError("Ranking publication reference differs from its immutable bundle.")
    directory = Path(ranking["assets"])
    _checked_package(ranking)
    deadline = time.monotonic() + 1200
    files, size = 0, 0
    with requests.Session() as session:
        session.trust_env = False

        def request_bytes(url, maximum):
            with session.get(url, timeout=(5, 20), stream=True, allow_redirects=False) as response:
                if response.status_code != 200:
                    raise ValueError("An immutable ranking publication is unavailable.")
                chunks, observed = [], 0
                for chunk in response.iter_content(65536):
                    observed += len(chunk)
                    if observed > maximum:
                        raise ValueError("A published ranking file exceeded its expected size.")
                    chunks.append(chunk)
                return b"".join(chunks)

        try:
            for path in sorted(directory.rglob("*")):
                if not path.is_file():
                    continue
                if time.monotonic() > deadline:
                    raise ValueError("Ranking publication verification exceeded its bounded time.")
                expected = path.read_bytes()
                url = reference["origin"] + "/" + path.relative_to(directory).as_posix()
                raw = (fetcher or request_bytes)(url, len(expected))
                if not isinstance(raw, bytes) or len(raw) != len(expected) or digest(raw) != digest(expected):
                    raise ValueError("A published ranking file differs from its immutable mirror.")
                files += 1
                size += len(raw)
        except requests.RequestException:
            raise ValueError("The immutable ranking publication could not be verified.") from None
    return {"filesVerified": files, "bytesVerified": size}


def _pointer_guard(expected: dict, scope: str) -> list[dict]:
    from cloudflare.stage_production_import import statement

    condition = " AND ".join("(SELECT payload_json FROM wta_snapshots WHERE kind=? AND scope='global') IS ?"
                             for _ in expected)
    values = [value for name, raw in expected.items() for value in (name, raw)]
    return [statement("INSERT INTO wta_snapshots(kind,scope,payload_json,fetched_at,expires_at) VALUES("
                      "'wtarg:cutover_release_guard',?,CASE WHEN " + condition + " THEN '{}' ELSE '[' END,?,NULL)",
                      (scope, *values, "1970-01-01T00:00:00Z"))]


def rollback_statements(plan: dict, state: dict) -> list[dict]:
    """Restore paired pointer bytes only; the engine must first restore canonical SQL and hold its fence."""
    from cloudflare.stage_production_import import statement

    pointers = state.get("basePointers")
    if not isinstance(pointers, dict) or set(pointers) != set(POINTERS):
        raise ValueError("Exact base pointer bytes are required for cutover rollback.")
    expected = dict(pointers)
    publication = state.get("publication")
    if publication:
        expected.update({"wtarg:read_current": publication["readPointer"],
                         "wtarg:source_current": publication["sourcePointer"]})
    statements = _pointer_guard(expected, plan["planId"])
    marker = publication.get("acceptedMarker") if publication else None
    if marker is not None and pointers["wtarg:read_current"] is None:
        statements.extend([
            statement("UPDATE wta_snapshots SET payload_json=CASE WHEN (SELECT payload_json FROM wta_snapshots "
                      "WHERE kind='wtarg:read_accepted' AND scope=?) IS ? THEN '{}' ELSE '[' END "
                      "WHERE kind='wtarg:cutover_release_guard' AND scope=?",
                      (publication["releaseId"], marker, plan["planId"])),
            statement("DELETE FROM wta_snapshots WHERE kind='wtarg:read_accepted' AND scope=?",
                      (publication["releaseId"],)),
        ])
    for name, raw in pointers.items():
        if raw is None:
            statements.append(statement("DELETE FROM wta_snapshots WHERE kind=? AND scope='global'",
                                         (name,)))
        else:
            if not isinstance(raw, str) or not isinstance(json.loads(raw), dict):
                raise ValueError("A rollback pointer is not an exact valid saved object.")
            statements.append(statement("INSERT INTO wta_snapshots(kind,scope,payload_json,fetched_at,expires_at) "
                                         "VALUES(?,'global',?,'1970-01-01T00:00:00Z',NULL) ON CONFLICT(kind,scope) "
                                         "DO UPDATE SET payload_json=excluded.payload_json", (name, raw)))
    statements.append(statement("DELETE FROM wta_snapshots WHERE kind='wtarg:cutover_release_guard' AND scope=?",
                                (plan["planId"],)))
    return statements


def accept(package: Path, client, release_path: Path, *, apply: bool = False, max_rows: int | None = None,
           asset_fetcher=None) -> dict:
    """Stage and accept a release using the same durable fence and daily budget as canonical catch-up."""
    from cloudflare import cutover_store as store
    from cloudflare.stage_production_import import server_info, statement

    path, release, package, plan = load_release(release_path, package)
    if max_rows is not None and (type(max_rows) is not int or max_rows < 1):
        raise ValueError("The release row limit must be a positive integer.")
    if apply and getattr(client, "is_remote", True):
        store._production(package, plan)
    store._import_state(client, plan)
    state = store.read_state(client, plan["planId"])
    if not state or state.get("phase") not in {"staged", "accepted"}:
        raise ValueError("Complete canonical catch-up before preparing first acceptance.")
    if state.get("releasePlanId") not in (None, release["releasePlanId"]):
        raise ValueError("The cutover release plan changed after staging began.")
    manifest = release["manifest"]
    if state["phase"] == "accepted":
        publication = state["publication"]
        if (_saved(client, "wtarg:read_current", "global") != publication["readPointer"]
                or _saved(client, "wtarg:source_current", "global") != publication["sourcePointer"]):
            raise ValueError("A newer accepted generation prevents retrying old cutover acceptance.")
        return {"status": "accepted", "applied": False, "releaseId": manifest["releaseId"]}
    if not apply:
        return {"status": "ready", "releaseId": manifest["releaseId"], "releaseNext": state.get("releaseNext", 0),
                "totalRows": len(release["rows"]), "appliedRows": 0, "published": False}
    store._validate_state(client, plan, state)
    recovered = store.recover_pending(client, plan, state)
    if recovered is None:
        return {"status": "daily_budget", "releaseNext": state.get("releaseNext", 0),
                "appliedRows": 0, "published": False}
    state = recovered
    applied = 0
    for index, row in enumerate(_rows(path, release)):
        if index < state.get("releaseNext", 0):
            if _saved(client, row["kind"], row["scope"]) != row["payload_json"]:
                raise ValueError("Previously staged release bytes changed.")
            receipt = encoded({"index": index, "rowSha256": release["rows"][index]["sha256"]}).decode()
            if _saved(client, "wtarg:cutover_release_row", f"{plan['planId']}:{index:06d}") != receipt:
                raise ValueError("A previously staged release receipt changed.")
            continue
        old = _saved(client, row["kind"], row["scope"])
        if old is not None and old != row["payload_json"]:
            raise ValueError("Immutable release content already has different bytes.")
        server_info(client, len(encoded(row)) * 2 + 32768)
        charged, day = store.reserve(client, plan, state, 40, "release", index)
        if charged is None:
            return {"status": "daily_budget", "releaseNext": index, "appliedRows": applied, "published": False}
        scope = f"{plan['planId']}:{index:06d}"
        guard = statement("INSERT INTO wta_snapshots(kind,scope,payload_json,fetched_at,expires_at) VALUES("
                          "'wtarg:cutover_release_guard',?,CASE WHEN (SELECT payload_json FROM wta_snapshots "
                          "WHERE kind=? AND scope=?) IS ? THEN '{}' ELSE '[' END,?,NULL)",
                          (scope, row["kind"], row["scope"], old, row["fetched_at"]))
        statements = [guard]
        if old is None:
            statements.append(statement("INSERT INTO wta_snapshots(kind,scope,payload_json,fetched_at,expires_at) "
                                         "VALUES(?,?,?,?,NULL)",
                                         (row["kind"], row["scope"], row["payload_json"], row["fetched_at"])))
        statements.append(statement("INSERT INTO wta_snapshots(kind,scope,payload_json,fetched_at,expires_at) "
                                     "VALUES('wtarg:cutover_release_row',?,?,?,NULL)",
                                     (scope, encoded({"index": index,
                                                      "rowSha256": release["rows"][index]["sha256"]}).decode(),
                                      row["fetched_at"])))
        statements.append(statement("DELETE FROM wta_snapshots "
                                     "WHERE kind='wtarg:cutover_release_guard' AND scope=?", (scope,)))
        updated = {**charged, "releasePlanId": release["releasePlanId"], "releaseNext": index + 1, "pending": None}
        state, _ = store.commit(client, plan, charged, updated, statements, day)
        applied += 1
        if max_rows is not None and applied >= max_rows:
            return {"status": "paused", "releaseNext": index + 1, "appliedRows": applied, "published": False}
    validate_release(client, path, package)
    if getattr(client, "is_remote", True):
        verify_published_ranking(release, fetcher=asset_fetcher)
    store.validate_canonical_state(client, plan, after=True)
    pointers = state["basePointers"]
    if set(pointers) != set(POINTERS):
        raise ValueError("Exact base pointer bytes are required before first acceptance.")
    release_id = manifest["releaseId"]
    read_pointer = encoded({"schemaVersion": 1, "releaseId": release_id}).decode()
    source_pointer = encoded({"schemaVersion": 1, "sourceVersion": manifest["sourceVersion"],
                              "checkpointId": release_id}).decode()
    marker = {"schemaVersion": 1, "releaseId": release_id, "manifestSha256": digest(encoded(manifest))}
    publication = {"releaseId": release_id, "sourceVersion": manifest["sourceVersion"],
                   "applicationVersion": manifest["applicationVersion"], "readPointer": read_pointer,
                   "sourcePointer": source_pointer, "releasePlanId": release["releasePlanId"],
                   "acceptedMarker": encoded(marker).decode()}
    server_info(client, 65536)
    charged, day = store.reserve(client, plan, state, 64, "accept")
    if charged is None:
        return {"status": "daily_budget", "releaseNext": len(release["rows"]),
                "appliedRows": applied, "published": False}
    statements = _pointer_guard(pointers, plan["planId"])
    for kind, scope, raw in (("wtarg:read_accepted", release_id, encoded(marker).decode()),
                             ("wtarg:read_current", "global", read_pointer),
                             ("wtarg:source_current", "global", source_pointer)):
        statements.append(statement("INSERT INTO wta_snapshots(kind,scope,payload_json,fetched_at,expires_at) "
                                     "VALUES(?,?,?,?,NULL)",
                                     (kind, scope, raw, manifest["preparedAt"])))
    statements.append(statement("DELETE FROM wta_snapshots WHERE kind='wtarg:cutover_release_guard' AND scope=?",
                                (plan["planId"],)))
    updated = {**charged, "pending": None, "phase": "accepted", "publication": publication}
    store.commit(client, plan, charged, updated, statements, day, release_lock=True)
    return {"status": "accepted", "applied": True, "appliedRows": applied, "releaseId": release_id}


def main() -> None:
    from cloudflare.d1_client import D1Client

    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--package", type=Path, required=True)
    parser.add_argument("--prepare-ranking", action="store_true",
                        help="Build an offline immutable ranking dataset before publication/sealing.")
    parser.add_argument("--release", type=Path, help="Inspect an existing prepared first release through private D1.")
    parser.add_argument("--apply", action="store_true", help="Stage and accept only an approved production generation.")
    parser.add_argument("--max-rows", type=int, help="Pause support uploads after this many rows.")
    arguments = parser.parse_args()
    if arguments.apply and arguments.release is None or arguments.max_rows is not None and not arguments.apply:
        parser.error("--apply requires --release; --max-rows requires --apply")
    if arguments.prepare_ranking and (arguments.release is not None or arguments.apply):
        parser.error("--prepare-ranking cannot inspect or activate a release")
    if arguments.prepare_ranking:
        result = prepare_ranking_package(arguments.package)
    elif arguments.release is None:
        result = prepare_release(arguments.package)
    else:
        with D1Client() as client:
            result = accept(arguments.package, client, arguments.release,
                            apply=arguments.apply, max_rows=arguments.max_rows)
    print(json.dumps(result, indent=2))


if __name__ == "__main__":
    main()
