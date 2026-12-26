"""Build lossless ranking files and, only when enabled, publish an immutable Pages deployment."""

from __future__ import annotations

import csv
import io
import json
import os
import re
import signal
import subprocess
import tempfile
import time
from collections import Counter
from datetime import date
from pathlib import Path

import requests

from canonical_data import RANKING_FILENAMES
from cloudflare.assess_import import ARCHIVE_FIELDS, fingerprints, read_json
from cloudflare.import_rankings import write_immutable
from cloudflare.prepare_read_release import encoded, text_parts
from cloudflare.source_checkpoint import (
    CHUNK_BYTES,
    HASH,
    MAX_FILE_BYTES,
    MAX_GZIP_BYTES,
    MAX_TOTAL_BYTES,
    digest,
    packed_source,
    validate_manifest,
    validate_ranking_reference,
)

MAX_ASSET_BYTES = 25 * 1024 * 1024
MAX_ASSET_FILES = 20000
MAX_MANIFEST_BYTES = 1_900_000
MAX_DEPLOY_OUTPUT = 4 * 1024 * 1024
RANKING_RESOURCE = re.compile(r"rankings-(?:latest|\d{4})")
PUBLIC_ASSET_RESOURCE = re.compile(r"(?:rankings-(?:latest|\d{4})|history)")
PROJECT = re.compile(r"[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?")
DEFAULT_PROJECT = "wtarg-ranking-files"
POINTS_FILES = {"points-archive.json", "points-matches.bin", "points-state.json"}
ENTRY_SPECIAL_RANKINGS = "entry-special-rankings.json"
ENTRY_SPECIAL_HISTORY = "entry-special-history.bin"
POINTS_CORS = (b"/manifest.json\n  Access-Control-Allow-Origin: *\n"
               b"/points-archive.json\n  Access-Control-Allow-Origin: *\n")


def _safe_file(root: Path, relative: str) -> Path:
    path = root / relative
    if not path.resolve().is_relative_to(root.resolve()) or path.is_symlink():
        raise ValueError("Ranking files must remain inside their package directory.")
    return path


def _read_asset(root: Path, relative: str) -> bytes:
    path = _safe_file(root, relative)
    if not 0 < path.stat().st_size <= MAX_ASSET_BYTES:
        raise ValueError("A ranking asset exceeds the static-file size limit.")
    return path.read_bytes()


def _csv_weeks(raw: bytes, filename: str) -> Counter:
    counts = Counter()
    reader = csv.DictReader(io.StringIO(raw.decode("utf-8-sig"), newline=""))
    if reader.fieldnames != ["week_date", *ARCHIVE_FIELDS]:
        raise ValueError(f"Unexpected ranking CSV fields: {filename}")
    previous = ""
    for row in reader:
        week = row.get("week_date", "")
        if (None in row or any(value is None for value in row.values()) or week < previous
                or date.fromisoformat(week).isoformat() != week):
            raise ValueError(f"Malformed or unordered ranking source: {filename}")
        counts[(filename, week)] += 1
        previous = week
    return counts


def _valid_parts(parts: object, total: int, limit: int) -> bool:
    return (isinstance(parts, list) and 0 < len(parts) <= 1024
            and all(isinstance(part, dict) and set(part) == {"sha256", "bytes"}
                    and isinstance(part["sha256"], str) and HASH.fullmatch(part["sha256"])
                    and type(part["bytes"]) is int and 0 < part["bytes"] <= limit for part in parts)
            and sum(part["bytes"] for part in parts) == total)


def _validate_core(core: dict) -> dict:
    if (not isinstance(core, dict) or set(core) - {"points"} != {"schemaVersion", "sources", "resources", "weeks"}
            or type(core.get("schemaVersion")) is not int or core["schemaVersion"] != 1
            or not isinstance(core.get("sources"), dict) or set(core["sources"]) != set(RANKING_FILENAMES)
            or not isinstance(core.get("resources"), dict) or not 2 <= len(core["resources"]) <= 64
            or "rankings-latest" not in core["resources"] or not isinstance(core.get("weeks"), list)
            or not 0 < len(core["weeks"]) <= 10000):
        raise ValueError("Incomplete ranking asset inventory.")
    if "points" in core and (
        not isinstance(core["points"], dict)
        or set(core["points"]) - {ENTRY_SPECIAL_RANKINGS, ENTRY_SPECIAL_HISTORY} != POINTS_FILES
        or any(not isinstance(item, dict) or set(item) != {"sha256", "bytes"}
               or not isinstance(item["sha256"], str) or not HASH.fullmatch(item["sha256"])
               or type(item["bytes"]) is not int or not 0 < item["bytes"] <= MAX_ASSET_BYTES
               for item in core["points"].values())
    ):
        raise ValueError("Invalid Points Breakdown archive inventory.")
    for source in core["sources"].values():
        if (not isinstance(source, dict)
                or set(source) != {"rawSha256", "rawBytes", "gzipSha256", "gzipBytes", "parts"}
                or any(not isinstance(source[key], str) or not HASH.fullmatch(source[key])
                       for key in ("rawSha256", "gzipSha256"))
                or type(source["rawBytes"]) is not int or not 0 < source["rawBytes"] <= MAX_FILE_BYTES
                or type(source["gzipBytes"]) is not int or not 0 < source["gzipBytes"] <= MAX_GZIP_BYTES
                or not _valid_parts(source["parts"], source["gzipBytes"], CHUNK_BYTES)):
            raise ValueError("Invalid lossless ranking source descriptor.")
    if (sum(source["rawBytes"] for source in core["sources"].values()) > MAX_TOTAL_BYTES
            or sum(source["gzipBytes"] for source in core["sources"].values()) > MAX_GZIP_BYTES):
        raise ValueError("Ranking source totals exceed their lossless recovery limits.")
    for name, resource in core["resources"].items():
        if (not PUBLIC_ASSET_RESOURCE.fullmatch(name) or not isinstance(resource, dict)
                or set(resource) != {"sha256", "bytes", "parts"}
                or not isinstance(resource["sha256"], str) or not HASH.fullmatch(resource["sha256"])
                or type(resource["bytes"]) is not int or not 0 < resource["bytes"] <= 32 * 1024 * 1024
                or not _valid_parts(resource["parts"], resource["bytes"], 1_000_000)
                or len(resource["parts"]) > 256):
            raise ValueError("Invalid public ranking resource descriptor.")
    previous = ""
    for week in core["weeks"]:
        if (not isinstance(week, dict)
                or set(week) != {"week_date", "path", "sha256", "bytes", "rows", "source_file"}
                or not isinstance(week["week_date"], str) or week["week_date"] <= previous
                or date.fromisoformat(week["week_date"]).isoformat() != week["week_date"]
                or not isinstance(week["sha256"], str) or not HASH.fullmatch(week["sha256"])
                or week["path"] != f"history/{week['week_date']}-{week['sha256']}.json"
                or type(week["bytes"]) is not int or not 0 < week["bytes"] <= MAX_ASSET_BYTES
                or type(week["rows"]) is not int or week["rows"] < 1
                or week["source_file"] not in RANKING_FILENAMES):
            raise ValueError("Invalid lossless weekly ranking archive.")
        previous = week["week_date"]
    return core


def build_ranking_assets(data_dir: Path, resources: dict, source_manifest: dict,
                         archive_dir: Path, output: Path, *, include_history: bool = False,
                         points: dict | None = None) -> dict:
    """Build verified public JSON and exact CSV recovery chunks without altering collector inputs."""
    data_dir, archive_dir, output = Path(data_dir).resolve(), Path(archive_dir).resolve(), Path(output).resolve()
    if output.is_relative_to(data_dir) or data_dir.is_relative_to(output):
        raise ValueError("Ranking package output must be separate from source data.")
    validate_manifest(source_manifest)
    before = fingerprints(data_dir)
    if before != [{"name": item["name"], "bytes": item["rawBytes"], "sha256": item["rawSha256"]}
                  for item in source_manifest["files"]]:
        raise ValueError("Ranking package sources differ from the complete source checkpoint.")
    descriptors = {item["name"]: item for item in source_manifest["files"]}
    payloads, source_files, expected_weeks = {}, {}, Counter()
    for name in sorted(RANKING_FILENAMES):
        descriptor = descriptors.get(name)
        if not descriptor or descriptor.get("storage") != "ranking-assets":
            raise ValueError("All four ranking sources must use external recovery files.")
        raw = _safe_file(data_dir, name).read_bytes()
        if len(raw) != descriptor["rawBytes"] or digest(raw) != descriptor["rawSha256"]:
            raise ValueError("A ranking source changed during packaging.")
        expected_weeks.update(_csv_weeks(raw, name))
        packed = packed_source(raw)
        parts = []
        for offset in range(0, len(packed), CHUNK_BYTES):
            chunk = packed[offset:offset + CHUNK_BYTES]
            checksum = digest(chunk)
            payloads[f"source/{checksum}.bin"] = chunk
            parts.append({"sha256": checksum, "bytes": len(chunk)})
        source = {key: descriptor[key] for key in ("rawSha256", "rawBytes", "gzipSha256", "gzipBytes", "parts")}
        if len(packed) != source["gzipBytes"] or digest(packed) != source["gzipSha256"] or parts != source["parts"]:
            raise ValueError("Ranking recovery compression differs from its source checkpoint.")
        source_files[name] = source
    public = {}
    for name in sorted(resources):
        if not RANKING_RESOURCE.fullmatch(name) and not (include_history and name == "history"):
            continue
        raw = encoded(resources[name])
        parts = []
        for index, text in enumerate(text_parts(raw.decode("utf-8"))):
            body = text.encode("utf-8")
            parts.append({"sha256": digest(body), "bytes": len(body)})
            payloads[f"public/{name}/{index}.json"] = encoded({"text": text})
        public[name] = {"sha256": digest(raw), "bytes": len(raw), "parts": parts}
    weeks, observed = [], set()
    for item in read_json(archive_dir / "ranking-index.json")["archives"]:
        week, checksum, name = item["week_date"], item["sha256"], item["source_file"]
        relative = f"rankings/{week}-{checksum}.json"
        if item["path"] != relative or (name, week) in observed or expected_weeks[(name, week)] != item["rows"]:
            raise ValueError("Weekly archive inventory differs from the original CSV rows.")
        observed.add((name, week))
        path = _safe_file(archive_dir, relative)
        body = path.read_bytes()
        decoded = json.loads(body)
        if (len(body) != item["bytes"] or digest(body) != checksum or not isinstance(decoded, dict)
                or decoded.get("schema_version") != 1 or decoded.get("series") != "wta_singles"
                or decoded.get("week_date") != week or not isinstance(decoded.get("rows"), list)
                or len(decoded["rows"]) != item["rows"]):
            raise ValueError("A lossless weekly ranking archive failed verification.")
        target = f"history/{week}-{checksum}.json"
        payloads[target] = path
        weeks.append({"week_date": week, "path": target, "sha256": checksum,
                      "bytes": len(body), "rows": item["rows"], "source_file": name})
    if observed != set(expected_weeks):
        raise ValueError("The ranking asset package omits historical ranking weeks.")
    core = {"schemaVersion": 1, "sources": source_files, "resources": public,
            "weeks": sorted(weeks, key=lambda item: item["week_date"])}
    if points is not None:
        core["points"] = {name: {"sha256": digest(body), "bytes": len(body)} for name, body in points.items()}
        payloads.update(points, _headers=POINTS_CORS)
    _validate_core(core)
    manifest_bytes = encoded(core)
    if len(manifest_bytes) > MAX_MANIFEST_BYTES:
        raise ValueError("The ranking asset manifest exceeds its verification limit.")
    bundle_id = digest(manifest_bytes)
    assets = _safe_file(output, f"{bundle_id}/assets")
    payloads["manifest.json"] = manifest_bytes
    if len(payloads) > MAX_ASSET_FILES:
        raise ValueError("The ranking package exceeds the free static-file count.")
    size = 0
    for relative, value in payloads.items():
        body = value.read_bytes() if isinstance(value, Path) else value
        if not 0 < len(body) <= MAX_ASSET_BYTES:
            raise ValueError("A ranking asset exceeds the static-file size limit.")
        write_immutable(_safe_file(assets, relative), body)
        size += len(body)
    if fingerprints(data_dir) != before:
        raise ValueError("Collector source data changed while packaging ranking files.")
    package = {"bundle_id": bundle_id, "output": str(assets.parent), "assets": str(assets),
               "manifest": core, "files": len(payloads), "bytes": size}
    _checked_package(package)
    return package


def _checked_package(package: dict) -> dict:
    assets = Path(package["assets"]).resolve()
    body = _read_asset(assets, "manifest.json")
    if len(body) > MAX_MANIFEST_BYTES or digest(body) != package["bundle_id"]:
        raise ValueError("The prepared ranking asset manifest changed.")
    core = _validate_core(json.loads(body))
    expected = {"manifest.json"}
    if "points" in core:
        if _read_asset(assets, "_headers") != POINTS_CORS:
            raise ValueError("The Points Breakdown CORS headers changed after preparation.")
        expected.add("_headers")
        for name, item in core["points"].items():
            raw = _read_asset(assets, name)
            if len(raw) != item["bytes"] or digest(raw) != item["sha256"]:
                raise ValueError("A Points Breakdown asset changed after preparation.")
            expected.add(name)
    for source in core["sources"].values():
        compressed = bytearray()
        for part in source["parts"]:
            relative = f"source/{part['sha256']}.bin"
            raw = _read_asset(assets, relative)
            if len(raw) != part["bytes"] or digest(raw) != part["sha256"]:
                raise ValueError("A ranking recovery asset changed after preparation.")
            expected.add(relative)
            compressed.extend(raw)
        if len(compressed) != source["gzipBytes"] or digest(compressed) != source["gzipSha256"]:
            raise ValueError("A complete compressed ranking source failed verification.")
    for name, resource in core["resources"].items():
        raw = bytearray()
        for index, part in enumerate(resource["parts"]):
            relative = f"public/{name}/{index}.json"
            envelope = json.loads(_read_asset(assets, relative))
            if not isinstance(envelope, dict) or set(envelope) != {"text"} or not isinstance(envelope["text"], str):
                raise ValueError("A public ranking asset is invalid.")
            data = envelope["text"].encode("utf-8")
            if len(data) != part["bytes"] or digest(data) != part["sha256"]:
                raise ValueError("A public ranking asset changed after preparation.")
            raw.extend(data)
            expected.add(relative)
        if len(raw) != resource["bytes"] or digest(raw) != resource["sha256"]:
            raise ValueError("A complete public ranking resource failed verification.")
    for week in core["weeks"]:
        raw = _read_asset(assets, week["path"])
        if len(raw) != week["bytes"] or digest(raw) != week["sha256"]:
            raise ValueError("A historical ranking asset changed after preparation.")
        expected.add(week["path"])
    actual = set()
    for path in assets.rglob("*"):
        if path.is_symlink():
            raise ValueError("Ranking packages cannot contain linked files or directories.")
        if path.is_file():
            if not 0 < path.stat().st_size <= MAX_ASSET_BYTES:
                raise ValueError("A ranking asset exceeds the static-file size limit.")
            actual.add(path.relative_to(assets).as_posix())
    if actual != expected or len(actual) > MAX_ASSET_FILES:
        raise ValueError("Ranking packages may contain only their declared static data files.")
    return core


def _remote_bytes(url: str, requester, headers: dict | None = None, *, limit=MAX_MANIFEST_BYTES,
                  content_type="application/json") -> bytes:
    try:
        with requester(url, headers=headers or {"Accept": "application/json"}, timeout=(10, 30),
                       allow_redirects=False, stream=True) as response:
            try:
                advertised = int(response.headers.get("Content-Length", "0"))
            except (TypeError, ValueError):
                raise ValueError("Ranking publication could not be verified.") from None
            if (response.status_code != 200 or content_type not in response.headers.get("Content-Type", "")
                    or advertised < 0 or advertised > limit):
                raise ValueError("Ranking publication could not be verified.")
            body, size = [], 0
            for chunk in response.iter_content(65536):
                size += len(chunk)
                if size > limit:
                    raise ValueError("Ranking publication metadata exceeds its verification limit.")
                body.append(chunk)
            return b"".join(body)
    except requests.RequestException:
        raise ValueError("Ranking publication could not be reached for verification.") from None


def read_points_assets(reference, names, requester=None):
    validate_ranking_reference(reference)
    origin = reference["origin"]
    requester = requester or requests.get
    manifest = _remote_bytes(origin + "/manifest.json", requester)
    if digest(manifest) != reference["bundleId"]:
        raise ValueError("The immutable ranking deployment failed its manifest checksum.")
    descriptors = _validate_core(json.loads(manifest)).get("points")
    if descriptors is None:
        return None
    files = {}
    for name in names:
        # Older accepted bundles predate the separate Special Ranking history.
        if name == ENTRY_SPECIAL_HISTORY and name not in descriptors:
            continue
        item = descriptors[name]
        body = _remote_bytes(origin + "/" + name, requester, limit=item["bytes"],
                             content_type="application/json" if name.endswith(".json") else "")
        if len(body) != item["bytes"] or digest(body) != item["sha256"]:
            raise ValueError("The immutable Points Breakdown asset failed its checksum.")
        files[name] = body
    return files


def _verify_reference(reference: dict, bundle_id: str, project: str, requester, *, check_history: bool = False) -> dict:
    validate_ranking_reference(reference, project)
    if reference["bundleId"] != bundle_id:
        raise ValueError("Ranking deployment and prepared bundle differ.")
    origin = reference["origin"]
    manifest = _remote_bytes(origin + "/manifest.json", requester)
    if digest(manifest) != bundle_id:
        raise ValueError("The immutable ranking deployment failed its manifest checksum.")
    if check_history:
        history = json.loads(manifest)["resources"].get("history")
        for index, part in enumerate(history["parts"] if history else ()):
            envelope = json.loads(_remote_bytes(f"{origin}/public/history/{index}.json", requester))
            text = envelope.get("text") if isinstance(envelope, dict) else None
            body = text.encode("utf-8") if isinstance(text, str) else b""
            if len(body) != part["bytes"] or digest(body) != part["sha256"]:
                raise ValueError("The immutable match history failed its published checksum.")
    return reference


def _run_wrangler(command: list[str], *, env: dict, heartbeat=None) -> subprocess.CompletedProcess:
    with tempfile.TemporaryFile() as output:
        process = subprocess.Popen(command, stdin=subprocess.DEVNULL, stdout=output, stderr=subprocess.STDOUT,
                                   env=env, start_new_session=os.name != "nt",
                                   creationflags=subprocess.CREATE_NO_WINDOW if os.name == "nt" else 0)
        deadline = time.monotonic() + 180
        try:
            while process.poll() is None:
                if heartbeat:
                    heartbeat.check()
                if time.monotonic() > deadline or os.fstat(output.fileno()).st_size > MAX_DEPLOY_OUTPUT:
                    raise ValueError("Ranking deployment exceeded its execution limit.")
                time.sleep(0.2)
        finally:
            if process.poll() is None:
                if os.name == "nt":
                    subprocess.run(["taskkill", "/PID", str(process.pid), "/T", "/F"],
                                   stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, timeout=15, check=False)
                else:
                    os.killpg(process.pid, signal.SIGKILL)
                process.wait(timeout=10)
        output.seek(0)
        raw = output.read(MAX_DEPLOY_OUTPUT + 1)
        if len(raw) > MAX_DEPLOY_OUTPUT:
            raise ValueError("Ranking deployment output exceeds its execution limit.")
        return subprocess.CompletedProcess(command, process.returncode, stdout=raw.decode("utf-8", errors="replace"))


def publish_ranking_assets(package: dict, source_revision: str, *, previous: dict | None = None,
                           executor=None, requester=None, heartbeat=None) -> dict:
    """Publish only a prepared, reviewed package; ordinary imports and local preparation never deploy."""
    _checked_package(package)
    if not isinstance(source_revision, str) or not re.fullmatch(r"[a-f0-9]{40}", source_revision):
        raise ValueError("Ranking publication requires an exact reviewed Git revision.")
    project = os.environ.get("WTARG_RANKING_PAGES_PROJECT", DEFAULT_PROJECT)
    if not PROJECT.fullmatch(project):
        raise ValueError("The ranking Pages project is invalid.")
    requester = requester or requests.get
    bundle_id = package["bundle_id"]
    if heartbeat:
        heartbeat.check()
    if previous and previous.get("bundleId") == bundle_id:
        return _verify_reference(previous, bundle_id, project, requester)
    if os.environ.get("WTARG_RANKING_PUBLISH_ENABLED") != "1":
        raise ValueError("Ranking file publishing is disabled; the prepared package remains local.")
    account = os.environ.get("CLOUDFLARE_ACCOUNT_ID", "")
    token = os.environ.get("CLOUDFLARE_API_TOKEN", "")
    if not re.fullmatch(r"[a-f0-9]{32}", account) or not token or any(char.isspace() for char in token):
        raise ValueError("Ranking publishing credentials are missing or invalid.")
    project_data = json.loads(_remote_bytes(
        f"https://api.cloudflare.com/client/v4/accounts/{account}/pages/projects/{project}", requester,
        {"Authorization": "Bearer " + token, "Accept": "application/json"},
    ))
    details = project_data.get("result") if isinstance(project_data, dict) else None
    if (not isinstance(project_data, dict) or project_data.get("success") is not True
            or not isinstance(details, dict) or details.get("name") != project
            or details.get("subdomain") != project + ".pages.dev" or details.get("source")):
        raise ValueError("Create and review the dedicated Direct Upload ranking project before publishing.")
    environment = {key: value for key, value in os.environ.items()
                   if not key.startswith("WTARG_") and key not in {"GITHUB_TOKEN", "GH_TOKEN"}}
    # Wrangler emits the deployment URL at "log"; "info" suppresses it.
    environment.update(CI="true", NO_COLOR="1", FORCE_COLOR="0", WRANGLER_LOG="log")
    command = ["npx.cmd" if os.name == "nt" else "npx", "--yes", "wrangler@4.160.1", "pages", "deploy",
               str(Path(package["assets"]).resolve()), "--project-name", project, "--branch", "ranking-files",
               "--commit-hash", source_revision, "--commit-message", "WTARG rankings " + bundle_id,
               "--commit-dirty=true"]
    if heartbeat:
        heartbeat.check()
    try:
        result = (executor or _run_wrangler)(command, env=environment, heartbeat=heartbeat)
    except (OSError, subprocess.SubprocessError):
        raise ValueError("Ranking file deployment failed; the previous accepted files were kept.") from None
    output = result.stdout
    if result.returncode or not isinstance(output, str) or len(output.encode("utf-8")) > MAX_DEPLOY_OUTPUT:
        raise ValueError("Ranking file deployment failed; the previous accepted files were kept.")
    output = re.sub(r"\x1b\[[0-?]*[ -/]*[@-~]", "", output)
    origins = set(re.findall(r"https://[a-f0-9]{8,40}\." + re.escape(project) + r"\.pages\.dev(?=[\s/]|$)", output))
    if len(origins) != 1:
        raise ValueError("The ranking deployment did not identify one immutable project URL.")
    if heartbeat:
        heartbeat.check()
    _checked_package(package)
    reference = _verify_reference({"schemaVersion": 1, "bundleId": bundle_id, "origin": origins.pop()},
                                  bundle_id, project, requester, check_history=True)
    if "points" in package["manifest"]:
        read_points_assets(reference, sorted(package["manifest"]["points"]), requester)
    return reference
