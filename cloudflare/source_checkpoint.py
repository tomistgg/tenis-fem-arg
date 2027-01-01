"""Lossless, bounded source checkpoints for the authenticated WTARG collector."""

from __future__ import annotations

import base64
import gzip
import hashlib
import io
import re
import zlib
from pathlib import Path
from urllib.parse import urlsplit

from canonical_data import RANKING_FILENAMES
from cloudflare.assess_import import ROOT, fingerprints, json_text, read_json
from cloudflare.tournament_history import validate_tournament_history
from time_utils import parse_utc_timestamp

CHUNK_BYTES = 192 * 1024
MAX_FILE_BYTES = 128 * 1024 * 1024
MAX_TOTAL_BYTES = 256 * 1024 * 1024
MAX_GZIP_BYTES = 96 * 1024 * 1024
MAX_STABLE_ENTRY_LISTS = 10000
ITF_ENTRY_LIST_KEY = re.compile(r"w-itf-[a-z]{3}-[0-9]{4}-[0-9]{1,6}", re.IGNORECASE | re.ASCII)
HASH = re.compile(r"^[a-f0-9]{64}$")
AO_FILES = frozenset({"ao27_md_race.json", "ao27_q_race.json"})
ITF_RANKING_FILE = "itf_rankings_cache.json"
RETIRED_FILES = AO_FILES | {ITF_RANKING_FILE}


def validate_ranking_reference(value: dict, project: str | None = None) -> dict:
    if (not isinstance(value, dict) or set(value) != {"schemaVersion", "bundleId", "origin"}
            or type(value.get("schemaVersion")) is not int or value["schemaVersion"] != 1
            or not isinstance(value.get("bundleId"), str) or not HASH.fullmatch(value["bundleId"])
            or not isinstance(value.get("origin"), str)):
        raise ValueError("Invalid immutable ranking asset reference.")
    origin = urlsplit(value["origin"])
    match = re.fullmatch(r"([a-f0-9]{8,40})\.([a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?)\.pages\.dev", origin.netloc)
    if (origin.scheme != "https" or origin.path or origin.query or origin.fragment or not match
            or project is not None and match[2] != project):
        raise ValueError("Rankings require an immutable deployment on the configured Pages project.")
    return value


def packed_source(raw: bytes) -> bytes:
    packed = gzip.compress(raw, compresslevel=6, mtime=0)
    # Python 3.11's zlib fast path writes an OS byte; normalize it across Windows/Linux runners.
    return packed[:9] + b"\xff" + packed[10:]


def digest(raw: bytes) -> str:
    return hashlib.sha256(raw).hexdigest()


def source_names() -> set[str]:
    return set(read_json(ROOT / "cloudflare/import-map.json")["sources"])


def inventory_names(version: int, *, active: set[str] | None = None) -> set[str]:
    if type(version) is not int or version not in (1, 2, 3):
        raise ValueError("Unknown source inventory version.")
    active = source_names() if active is None else active
    if version == 1:
        return active | RETIRED_FILES
    if version == 2:
        return active | {ITF_RANKING_FILE}
    return active


def validate_manifest(manifest: dict) -> dict:
    if not isinstance(manifest, dict) or manifest.get("schemaVersion") != 1 or not HASH.fullmatch(
        str(manifest.get("sourceVersion", "")),
    ) or not re.fullmatch(r"[a-f0-9]{40}", str(manifest.get("sourceRevision", ""))):
        raise ValueError("Invalid source-checkpoint identity.")
    expected_names = inventory_names(manifest.get("inventoryVersion", 1))
    files = manifest.get("files")
    if "rankingAssets" in manifest:
        validate_ranking_reference(manifest["rankingAssets"])
    if "tournamentHistory" in manifest:
        validate_tournament_history(manifest["tournamentHistory"])
    if "catalogRowKeys" in manifest:
        from cloudflare.import_catalog import validate_catalog_row_keys

        validate_catalog_row_keys(manifest["catalogRowKeys"])
    positions = manifest.get("calendarPositions", {})
    if not isinstance(positions, dict) or len(positions) > 10000 or any(
        not isinstance(key, str)
        or not re.fullmatch(r"(?:wta:[0-9]{1,15}:[0-9]{4}|w-itf-[a-z]{3}-[0-9]{4}-[0-9]{3})(?::[0-9]{1,4})?", key)
        or type(index) is not int or not 0 <= index < 10000 for key, index in positions.items()
    ):
        raise ValueError("Invalid calendar positions in the source checkpoint.")
    stable_lists = manifest.get("stableEntryLists", [])
    if (not isinstance(stable_lists, list) or len(stable_lists) > MAX_STABLE_ENTRY_LISTS
            or any(not isinstance(key, str) or not re.fullmatch(r"[^\x00-\x1f]{1,300}", key) for key in stable_lists)
            or len(set(stable_lists)) != len(stable_lists)):
        raise ValueError("Invalid stable entry-list keys in the source checkpoint.")
    summarized_lists = manifest.get("summarizedItfEntryLists", [])
    if (not isinstance(summarized_lists, list) or len(summarized_lists) > MAX_STABLE_ENTRY_LISTS
            or any(not isinstance(key, str) or not ITF_ENTRY_LIST_KEY.fullmatch(key) for key in summarized_lists)
            or len(set(summarized_lists)) != len(summarized_lists)):
        raise ValueError("Invalid summarized ITF entry-list keys in the source checkpoint.")
    for key in ("normalizedAt", "capturedAt", "matchHistorySince"):
        if key in manifest:
            if not isinstance(manifest[key], str):
                raise ValueError("Source checkpoint times must be real timezone-aware instants.")
            parse_utc_timestamp(manifest[key])
    if "matchHistorySince" in manifest and (
        "capturedAt" not in manifest
        or parse_utc_timestamp(manifest["matchHistorySince"]) > parse_utc_timestamp(manifest["capturedAt"])
    ):
        raise ValueError("Match-history collection cannot start after source capture.")
    weeks = manifest.get("rankingCheckpointWeeks", {})
    if not isinstance(weeks, dict) or len(weeks) > 10000 or any(
        not re.fullmatch(r"\d{4}-\d{2}-\d{2}", week) or not HASH.fullmatch(str(checksum))
        for week, checksum in weeks.items()
    ):
        raise ValueError("Invalid ranking checkpoint archive metadata.")
    if not isinstance(files, list) or len(files) != len(expected_names):
        raise ValueError("The source checkpoint must contain the complete mapped inventory.")
    names, raw_total, packed_total, original = set(), 0, 0, []
    for item in files:
        if not isinstance(item, dict) or item.get("name") not in expected_names or item["name"] in names:
            raise ValueError("Unknown, duplicate, or unsafe source filename.")
        names.add(item["name"])
        if "storage" in item and (item["storage"] != "ranking-assets" or item["name"] not in RANKING_FILENAMES):
            raise ValueError("Only complete WTA ranking sources may use external ranking assets.")
        for key in ("rawSha256", "gzipSha256"):
            if not HASH.fullmatch(str(item.get(key, ""))):
                raise ValueError("A source checksum is invalid.")
        for key, maximum in (("rawBytes", MAX_FILE_BYTES), ("gzipBytes", MAX_GZIP_BYTES)):
            if type(item.get(key)) is not int or not 0 < item[key] <= maximum:
                raise ValueError("A source size exceeds the checkpoint limit.")
        parts = item.get("parts")
        if not isinstance(parts, list) or not parts or len(parts) > 1024:
            raise ValueError("A source has an invalid part inventory.")
        total = 0
        for part in parts:
            if (not isinstance(part, dict) or not HASH.fullmatch(str(part.get("sha256", "")))
                    or type(part.get("bytes")) is not int or not 0 < part["bytes"] <= CHUNK_BYTES):
                raise ValueError("Invalid compressed source part.")
            total += part["bytes"]
        if total != item["gzipBytes"]:
            raise ValueError("Compressed source part sizes do not add up.")
        raw_total += item["rawBytes"]
        packed_total += item["gzipBytes"]
        original.append({"name": item["name"], "bytes": item["rawBytes"], "sha256": item["rawSha256"]})
    if (names != expected_names or raw_total > MAX_TOTAL_BYTES or packed_total > MAX_GZIP_BYTES
            or manifest.get("totalRawBytes") != raw_total or manifest.get("totalGzipBytes") != packed_total):
        raise ValueError("The source inventory or total sizes are invalid.")
    if original != sorted(original, key=lambda item: item["name"]):
        raise ValueError("Source descriptors must retain deterministic filename order.")
    if digest(json_text(original).encode("utf-8")) != manifest["sourceVersion"]:
        raise ValueError("Source fingerprint does not match the checkpoint inventory.")
    return manifest


def checkpoint_sources(directory: Path, source_revision: str, *, previous: dict | None = None,
                       normalized_at: str, captured_at: str,
                       external_rankings: bool = False) -> tuple[dict, dict[str, dict]]:
    """Reuse unchanged file blobs and encode changed files without altering one source byte."""
    if type(external_rankings) is not bool:
        raise ValueError("External ranking storage must be explicitly enabled or disabled.")
    before = fingerprints(directory)
    names = {item["name"] for item in before}
    inventory_version = next((version for version in (3, 2, 1) if names == inventory_names(version)), None)
    if inventory_version is None:
        raise ValueError("Collector sources differ from the reviewed import map.")
    old = {item["name"]: item for item in validate_manifest(previous)["files"]} if previous else {}
    if previous and inventory_version < previous.get("inventoryVersion", 1):
        raise ValueError("Retired source documents cannot return to an active collector checkpoint.")
    files, blobs = [], {}
    for item in before:
        name = item["name"]
        external = external_rankings and name in RANKING_FILENAMES
        if (name in old and old[name]["rawSha256"] == item["sha256"]
                and old[name]["rawBytes"] == item["bytes"]
                and (external or old[name].get("storage") != "ranking-assets")):
            files.append({**old[name], **({"storage": "ranking-assets"} if external else {})})
            continue
        raw = (directory / name).read_bytes()
        if not raw or len(raw) > MAX_FILE_BYTES:
            raise ValueError(f"Source size exceeds its checkpoint limit: {name}")
        packed = packed_source(raw)
        parts = []
        for offset in range(0, len(packed), CHUNK_BYTES):
            chunk = packed[offset:offset + CHUNK_BYTES]
            checksum = digest(chunk)
            parts.append({"sha256": checksum, "bytes": len(chunk)})
            if not external:
                blobs[checksum] = {"sha256": checksum, "bytes": len(chunk),
                                   "base64": base64.b64encode(chunk).decode("ascii")}
        files.append({"name": name, "rawSha256": digest(raw), "rawBytes": len(raw),
                      "gzipSha256": digest(packed), "gzipBytes": len(packed), "parts": parts,
                      **({"storage": "ranking-assets"} if external else {})})
    if fingerprints(directory) != before:
        raise ValueError("Collector sources changed while preparing the checkpoint.")
    manifest = {
        "schemaVersion": 1, "sourceVersion": digest(json_text(before).encode("utf-8")),
        "sourceRevision": source_revision, "normalizedAt": normalized_at, "capturedAt": captured_at,
        "files": files, "totalRawBytes": sum(item["rawBytes"] for item in files),
        "totalGzipBytes": sum(item["gzipBytes"] for item in files),
    }
    if inventory_version != 1:
        manifest["inventoryVersion"] = inventory_version
    external_files = [item for item in files if item.get("storage") == "ranking-assets"]
    if (external_files and previous and previous.get("rankingAssets")
            and all(old.get(item["name"]) == item for item in external_files)):
        manifest["rankingAssets"] = previous["rankingAssets"]
    return validate_manifest(manifest), blobs


def retire_sources(target: Path, source: dict) -> list[str]:
    """Remove retired documents only from the collector's isolated working copy."""
    validate_manifest(source)
    if not RETIRED_FILES.intersection(item["name"] for item in source["files"]):
        return []
    root = ROOT.resolve()
    work_root = (root / "cloudflare/.local/collector-runs").resolve()
    resolved = target.resolve()
    if (target.is_symlink() or not work_root.is_relative_to(root) or not resolved.is_relative_to(work_root)
            or len(resolved.relative_to(work_root).parts) != 2 or resolved.name != "data"
            or not re.fullmatch(r"[a-f0-9]{32}", resolved.parent.name)):
        raise ValueError("Source retirement requires an isolated collector working-data directory.")
    expected = {item["name"]: {"name": item["name"], "bytes": item["rawBytes"], "sha256": item["rawSha256"]}
                for item in source["files"]}
    actual = fingerprints(resolved)
    names = {item["name"] for item in actual}
    if names not in (set(expected), set(expected) - RETIRED_FILES) or any(
        item != expected.get(item["name"]) for item in actual
    ):
        raise ValueError("Source retirement cannot alter an unverified working checkpoint.")
    paths = [resolved / name for name in sorted(names & RETIRED_FILES)]
    if any(path.is_symlink() or not path.is_file() or path.resolve().parent != resolved for path in paths):
        raise ValueError("Retired sources must be ordinary files inside the working checkpoint.")
    for path in paths:
        path.unlink()
    return [path.name for path in paths]


def unpack_sources(manifest: dict, target: Path, fetch_blob) -> None:
    """Validate every layer before installing each file into a fresh isolated directory."""
    validate_manifest(manifest)
    if target.exists():
        raise ValueError("Checkpoint restoration requires a new isolated directory.")
    target.mkdir(parents=True)
    for item in manifest["files"]:
        packed = io.BytesIO()
        for descriptor in item["parts"]:
            part = fetch_blob(descriptor["sha256"])
            if not isinstance(part, dict) or part.get("sha256") != descriptor["sha256"]:
                raise ValueError("The source service returned the wrong blob.")
            try:
                raw = base64.b64decode(part["base64"], validate=True)
            except (KeyError, TypeError, ValueError) as error:
                raise ValueError("Invalid source blob encoding.") from error
            if (len(raw) != descriptor["bytes"] or part.get("bytes") != len(raw)
                    or digest(raw) != descriptor["sha256"]):
                raise ValueError("Source blob checksum/size mismatch.")
            packed.write(raw)
        compressed = packed.getvalue()
        if len(compressed) != item["gzipBytes"] or digest(compressed) != item["gzipSha256"]:
            raise ValueError("Compressed source checksum mismatch.")
        decoder = zlib.decompressobj(wbits=31)
        body = decoder.decompress(compressed, item["rawBytes"] + 1)
        if (not decoder.eof or decoder.unused_data or decoder.unconsumed_tail
                or len(body) != item["rawBytes"] or digest(body) != item["rawSha256"]):
            raise ValueError("Source decompression exceeded its size or checksum contract.")
        path = target / item["name"]
        path.write_bytes(body)


def authored_names() -> set[str]:
    mapping = read_json(ROOT / "cloudflare/import-map.json")["sources"]
    return {name for name, description in mapping.items()
            if description["mode"] == "config" or name in {"manually_added_matches.csv", "united_cup_matches_arg.csv"}}


def overlay_authored(checkout_data: Path, target: Path) -> list[str]:
    """Reviewed Git-authored files override recovered collector state; discovered identities do not."""
    changed = []
    for name in sorted(authored_names()):
        source = checkout_data / name
        if not source.is_file():
            raise ValueError(f"Reviewed authored source is missing: {name}")
        raw = source.read_bytes()
        destination = target / name
        if destination.read_bytes() != raw:
            destination.write_bytes(raw)
            changed.append(name)
    return changed
