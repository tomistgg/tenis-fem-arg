"""Apply explicitly reviewed canonical identity changes in isolated collector data.

An identity patch adds or replaces at most 100 full records against the accepted registry/source
hashes. ``canonicalName`` identifies the exact current ``display_name`` for a replacement, and
``record_sha256`` computes each sorted-key compact JSON before hash.
The patch pins its reviewed Git revision. Backend WTARG_AUTHORED_REVISION approval remains required;
this helper never authorizes a deployment, deletes an identity, or replaces discovered records.
Existing normalized aliases and provider IDs must remain represented. Their removal requires a
separately reviewed identity migration; it is never silently accepted by this correction path.
"""

from __future__ import annotations

import copy
import hashlib
import json
import os
import re
import subprocess
import tempfile
from datetime import date
from pathlib import Path

from jsonschema import Draft202012Validator

from canonical_data import PlayerIdentityIndex, PlayerRecord, normalized_name, validate_matches, validate_rankings

ROOT = Path(__file__).resolve().parents[1]
SCHEMA = ROOT / "schemas/player_aliases.schema.json"
HASH = re.compile(r"[a-f0-9]{64}")
REVISION = re.compile(r"[a-f0-9]{40}")
MAX_PATCH_BYTES = 1_800_000
REGISTRY = "player_aliases_wta_itf.json"


def record_sha256(record: dict) -> str:
    canonical = json.dumps(record, ensure_ascii=False, sort_keys=True, separators=(",", ":"), allow_nan=False)
    return hashlib.sha256(canonical.encode("utf-8")).hexdigest()


def git_identity_hash(revision: str) -> str:
    if not isinstance(revision, str) or not REVISION.fullmatch(revision):
        raise ValueError("Identity review requires an exact Git commit revision.")
    result = subprocess.run(["git", "show", f"{revision}:data/{REGISTRY}"], cwd=ROOT,
                            capture_output=True, timeout=30, check=False)
    if result.returncode:
        raise ValueError("The reviewed Git revision has no canonical identity registry.")
    return hashlib.sha256(result.stdout).hexdigest()


def patched_registry(rows: list[dict], patch: dict, *, accepted_source_version: str,
                     registry_sha256: str, source_revision: str) -> list[dict]:
    """Return a validated correction without mutating the input or merging by an approximate name."""
    if not all(isinstance(value, str) and HASH.fullmatch(value)
               for value in (accepted_source_version, registry_sha256)):
        raise ValueError("Identity review requires accepted source and registry hashes.")
    required = {"schemaVersion", "expectedSourceVersion", "registrySha256", "sourceRevision", "updates"}
    if (not isinstance(patch, dict) or set(patch) - {"additions"} != required
            or type(patch.get("schemaVersion")) is not int or patch.get("schemaVersion") != 1
            or patch.get("expectedSourceVersion") != accepted_source_version
            or patch.get("registrySha256") != registry_sha256 or patch.get("sourceRevision") != source_revision
            or not isinstance(source_revision, str) or not REVISION.fullmatch(source_revision)):
        raise ValueError("The reviewed identity patch differs from its accepted source or Git revision.")
    updates = patch["updates"]
    additions = patch.get("additions", [])
    if (not isinstance(updates, list) or not isinstance(additions, list)
            or not 1 <= len(updates) + len(additions) <= 100):
        raise ValueError("The reviewed identity patch must contain 1 to 100 updates and additions in total.")
    if len(json.dumps(patch, ensure_ascii=False, allow_nan=False).encode("utf-8")) > MAX_PATCH_BYTES:
        raise ValueError("The reviewed identity patch exceeds its bounded size.")
    schema = Draft202012Validator(json.loads(SCHEMA.read_text(encoding="utf-8")))
    if not isinstance(rows, list) or next(schema.iter_errors(rows), None) is not None:
        raise ValueError("The accepted identity registry fails its canonical schema.")
    PlayerIdentityIndex(rows)
    positions = {row["display_name"]: position for position, row in enumerate(rows)}
    result, seen = copy.deepcopy(rows), set()
    for update in updates:
        if not isinstance(update, dict) or set(update) != {"canonicalName", "beforeSha256", "record"}:
            raise ValueError("Identity updates must be complete, explicit record replacements.")
        name = update["canonicalName"]
        if not isinstance(name, str) or name not in positions or name in seen:
            raise ValueError("An identity update is duplicated or does not name an exact existing canonical record.")
        seen.add(name)
        position = positions[name]
        original, replacement = rows[position], update["record"]
        if (not isinstance(update["beforeSha256"], str) or not HASH.fullmatch(update["beforeSha256"])
                or record_sha256(original) != update["beforeSha256"]):
            raise ValueError("An identity changed after review; regenerate the exact-before patch.")
        if (not isinstance(replacement, dict) or replacement.get("player_key") != original["player_key"]
                or next(schema.iter_errors([replacement]), None) is not None):
            raise ValueError("Reviewed identity corrections must preserve the canonical key and full schema.")
        before, after = PlayerRecord.from_mapping(original), PlayerRecord.from_mapping(replacement)
        old_names = {normalized_name(alias) for alias in before.names()}
        new_names = {normalized_name(alias) for alias in after.names()}
        if not old_names <= new_names:
            raise ValueError("Removing a normalized alias requires a separately reviewed identity migration.")
        if any(not set(before.source_ids(source)) <= set(after.source_ids(source))
               for source in ("wta", "itf", "bjkc")):
            raise ValueError("Removing a provider ID requires a separately reviewed identity migration.")
        if replacement["dob"]:
            date.fromisoformat(replacement["dob"])
        result[position] = copy.deepcopy(replacement)
    if next(schema.iter_errors(additions), None) is not None:
        raise ValueError("Added identities must be complete canonical records.")
    for addition in additions:
        if addition["dob"]:
            date.fromisoformat(addition["dob"])
    result.extend(copy.deepcopy(additions))
    PlayerIdentityIndex(result)
    return result


def apply_identity_patch(target_data_dir: Path, patch: dict, *, accepted_source_version: str,
                         registry_sha256: str, source_revision: str) -> dict:
    target = Path(target_data_dir).resolve()
    isolated = (ROOT / "cloudflare/.local/collector-runs").resolve()
    path = (target / REGISTRY).resolve()
    if target == isolated or not target.is_relative_to(isolated) or path.parent != target:
        raise ValueError("Reviewed identities may only be patched in an isolated collector run.")
    original = path.read_bytes()
    if hashlib.sha256(original).hexdigest() != registry_sha256:
        raise ValueError("The isolated identity registry differs from the accepted raw registry.")
    rows = json.loads(original.decode("utf-8-sig"))
    corrected = patched_registry(rows, patch, accepted_source_version=accepted_source_version,
                                 registry_sha256=registry_sha256, source_revision=source_revision)
    index = PlayerIdentityIndex(corrected)
    validate_rankings(target, index)
    validate_matches(target, index)
    body = (json.dumps(corrected, ensure_ascii=False, indent=2, allow_nan=False) + "\n").encode("utf-8")
    temporary = None
    try:
        with tempfile.NamedTemporaryFile(dir=target, delete=False) as handle:
            temporary = Path(handle.name)
            handle.write(body)
            handle.flush()
            os.fsync(handle.fileno())
        if path.read_bytes() != original:
            raise ValueError("The isolated identity registry changed during validation; the patch was not applied.")
        os.replace(temporary, path)
    finally:
        if temporary is not None:
            temporary.unlink(missing_ok=True)
    return {"updated": len(patch["updates"]), "added": len(patch.get("additions", [])),
            "registrySha256": hashlib.sha256(body).hexdigest(), "sourceRevision": source_revision}
