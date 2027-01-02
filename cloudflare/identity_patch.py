"""Apply explicitly reviewed canonical identity changes in isolated collector data.

Each group of changes affects at most 256 records, including at most 100 existing records, against the
accepted registry/source hashes. ``canonicalName`` identifies the exact current ``display_name`` for a
replacement, and ``record_sha256`` computes each sorted-key compact JSON before hash.
The patch pins its reviewed Git revision. Backend WTARG_AUTHORED_REVISION approval remains required.
An explicit merge can retire a one-provider duplicate after preserving all of its aliases and provider
IDs on the reviewed WTA record. An explicit transfer can move a misassigned WTA ID between two
existing ITF identities. Other identities and discoveries are retained.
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


def staged_identity_patch(git_hash: str) -> bool:
    for path in (ROOT / "cloudflare/identity-patches").glob("*.json"):
        patch = json.loads(path.read_bytes())
        if patch.get("schemaVersion") in (2, 3) and patch.get("gitRegistrySha256") == git_hash:
            return True
    return False


def _detach_wta_id(donor: dict, reference: dict, before: PlayerRecord, after: PlayerRecord) -> dict:
    old = PlayerRecord.from_mapping(donor)
    wta_name = normalized_name(old.wta_name)
    # A mislinked WTA profile can also supply the donor's display name and birth date.
    # Only restore the existing ITF name when the reviewed transfer explicitly identifies it.
    restore_itf_name = "restoreItfName" in reference
    if restore_itf_name and (
        not old.itf_name or reference["restoreItfName"] != old.itf_name
        or old.display_name != f"{old.wta_name} (WTA {old.wta_id})"
        or old.presentation_name != old.wta_name or old.dob != after.dob
        or old.source_ids("bjkc") or old.bjkc_name
    ):
        raise ValueError("A WTA transfer must preserve the donor's exact ITF identity.")
    if (reference["beforeSha256"] != record_sha256(donor) or not old.itf_id or not before.itf_id
            or old.itf_id == before.itf_id or not old.wta_id or old.additional_wta_ids or before.source_ids("wta")
            or after.source_ids("wta") != (old.wta_id,) or not wta_name
            or normalized_name(after.wta_name) != wta_name
            or not any(normalized_name(name) == wta_name for name in before.names())
            or any(normalized_name(name) == wta_name for name in (old.itf_name, old.bjkc_name))
            or not restore_itf_name and any(normalized_name(name) == wta_name
                                            for name in (old.display_name, old.presentation_name))):
        raise ValueError("A WTA ID transfer must match the exact existing donor and recipient identities.")
    detached = {**donor, "wta_id": "", "wta_name": "",
                "aliases": [alias for alias in donor["aliases"] if normalized_name(alias) != wta_name]}
    if restore_itf_name:
        detached.update(display_name=old.itf_name, presentation_name=old.itf_name, dob="")
    return detached


def _patch_changes(patch: dict) -> tuple[list[dict], list[dict]]:
    if patch["schemaVersion"] == 3:
        batches = patch["batches"]
        if not isinstance(batches, list) or not 1 <= len(batches) <= 10:
            raise ValueError("A grouped identity patch must include between 1 and 10 batches.")
    else:
        batches = [{"updates": patch["updates"], "additions": patch.get("additions", [])}]
    updates, additions = [], []
    for batch in batches:
        if not isinstance(batch, dict) or set(batch) - {"additions"} != {"updates"}:
            raise ValueError("An identity patch batch must list updates and optionally additions.")
        changed, added = batch["updates"], batch.get("additions", [])
        if not isinstance(changed, list) or not isinstance(added, list):
            raise ValueError("The reviewed identity patch must list updates and additions.")
        existing = len(changed) + sum(
            isinstance(update, dict) and bool({"mergeFrom", "transferWtaFrom"} & update.keys())
            for update in changed
        )
        if existing > 100 or not 1 <= existing + len(added) <= 256:
            raise ValueError("A reviewed identity batch must affect between 1 and 256 records, at most 100 existing.")
        updates.extend(changed)
        additions.extend(added)
    return updates, additions


def patched_registry(rows: list[dict], patch: dict, *, accepted_source_version: str,
                     registry_sha256: str, source_revision: str, git_registry_sha256: str | None = None) -> list[dict]:
    """Return a validated correction without mutating the input or merging by an approximate name."""
    if not all(isinstance(value, str) and HASH.fullmatch(value)
               for value in (accepted_source_version, registry_sha256)):
        raise ValueError("Identity review requires accepted source and registry hashes.")
    required = {"schemaVersion", "expectedSourceVersion", "registrySha256", "sourceRevision", "updates"}
    version = patch.get("schemaVersion") if isinstance(patch, dict) else None
    if version in (2, 3):
        required = required - {"expectedSourceVersion"} | {"gitRegistrySha256"}
    allowed = {"additions"}
    if version == 3:
        required = required - {"updates"} | {"batches"}
        allowed = set()
    if (type(version) is not int or version not in (1, 2, 3) or set(patch) - allowed != required
            or (version == 1 and patch.get("expectedSourceVersion") != accepted_source_version)
            or (version in (2, 3) and (not git_registry_sha256 or not HASH.fullmatch(git_registry_sha256)
                                      or patch.get("gitRegistrySha256") != git_registry_sha256))
            or patch.get("registrySha256") != registry_sha256 or patch.get("sourceRevision") != source_revision
            or not isinstance(source_revision, str) or not REVISION.fullmatch(source_revision)):
        raise ValueError("The reviewed identity patch differs from its accepted source or Git revision.")
    if len(json.dumps(patch, ensure_ascii=False, allow_nan=False).encode("utf-8")) > MAX_PATCH_BYTES:
        raise ValueError("The reviewed identity patch exceeds its bounded size.")
    updates, additions = _patch_changes(patch)
    schema = Draft202012Validator(json.loads(SCHEMA.read_text(encoding="utf-8")))
    if not isinstance(rows, list) or next(schema.iter_errors(rows), None) is not None:
        raise ValueError("The accepted identity registry fails its canonical schema.")
    PlayerIdentityIndex(rows)
    positions = {row["display_name"]: position for position, row in enumerate(rows)}
    result, seen, retired = copy.deepcopy(rows), set(), set()
    for update in updates:
        optional = {"mergeFrom", "transferWtaFrom"} if version in (2, 3) else set()
        if (not isinstance(update, dict) or set(update) - optional != {"canonicalName", "beforeSha256", "record"}
                or len(optional & update.keys()) > 1):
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
        duplicate = update.get("mergeFrom")
        if "mergeFrom" in update:
            if not isinstance(duplicate, dict) or set(duplicate) - {"previousCountry"} != {
                "canonicalName", "beforeSha256"
            }:
                raise ValueError("A merge requires an exact duplicate record.")
            duplicate_name = duplicate["canonicalName"]
            if not isinstance(duplicate_name, str) or duplicate_name not in positions or duplicate_name in seen:
                raise ValueError("A reviewed merge must name a distinct existing record once.")
            old = rows[positions[duplicate_name]]
            old_identity = PlayerRecord.from_mapping(old)
            itf_duplicate = (old_identity.itf_id and old_identity.player_key == f"itf:{old_identity.itf_id}"
                             and not old_identity.source_ids("wta"))
            wta_duplicate = (old_identity.wta_id and old_identity.player_key == f"wta:{old_identity.wta_id}"
                             and not old_identity.source_ids("itf") and not old_identity.additional_wta_ids
                             and before.dob and before.dob == old_identity.dob == after.dob
                             and before.country and before.country == old_identity.country == after.country
                             and after.wta_id == before.wta_id)
            same_country = old["country"] == replacement["country"]
            if "previousCountry" in duplicate:
                same_country = (itf_duplicate and duplicate["previousCountry"] == old["country"]
                                and before.country and before.country == after.country
                                and before.wta_id == after.wta_id)
            if (duplicate["beforeSha256"] != record_sha256(old) or not before.wta_id
                    or not (itf_duplicate or wta_duplicate) or old_identity.source_ids("bjkc")
                    or not same_country or old["dob"] not in ("", replacement["dob"])
                    or any(not set(old_identity.source_ids(source)) <= set(after.source_ids(source))
                           for source in ("wta", "itf"))
                    or not {normalized_name(alias) for alias in old_identity.names()} <= new_names):
                raise ValueError("A reviewed merge must preserve the exact duplicate's identity.")
            seen.add(duplicate_name)
            retired.add(positions[duplicate_name])
        if replacement["dob"]:
            date.fromisoformat(replacement["dob"])
        result[position] = copy.deepcopy(replacement)
        if "transferWtaFrom" in update:
            reference = update["transferWtaFrom"]
            if not isinstance(reference, dict) or set(reference) - {"restoreItfName"} != {
                "canonicalName", "beforeSha256"
            }:
                raise ValueError("A WTA ID transfer requires an exact existing donor record.")
            donor_name = reference["canonicalName"]
            if not isinstance(donor_name, str) or donor_name not in positions or donor_name in seen:
                raise ValueError("A WTA ID transfer must name a distinct existing donor once.")
            donor_position = positions[donor_name]
            result[donor_position] = _detach_wta_id(rows[donor_position], reference, before, after)
            seen.add(donor_name)
    if next(schema.iter_errors(additions), None) is not None:
        raise ValueError("Added identities must be complete canonical records.")
    for addition in additions:
        if addition["dob"]:
            date.fromisoformat(addition["dob"])
    result = [row for position, row in enumerate(result) if position not in retired] + copy.deepcopy(additions)
    PlayerIdentityIndex(result)
    return result


def apply_identity_patch(target_data_dir: Path, patch: dict, *, accepted_source_version: str,
                         registry_sha256: str, source_revision: str, git_registry_sha256: str | None = None) -> dict:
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
                                 registry_sha256=registry_sha256, source_revision=source_revision,
                                 git_registry_sha256=git_registry_sha256)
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
    updates, additions = _patch_changes(patch)
    keys = {row["display_name"]: row["player_key"] for row in rows}
    merges = {keys[update["mergeFrom"]["canonicalName"]]: update["record"]["player_key"]
              for update in updates if "mergeFrom" in update}
    transfers = {update["record"]["wta_id"]: (
        keys[update["transferWtaFrom"]["canonicalName"]], update["record"]["player_key"],
    ) for update in updates if "transferWtaFrom" in update}
    return {"updated": len(updates), "added": len(additions), "merges": merges,
            "wtaTransfers": transfers, "registrySha256": hashlib.sha256(body).hexdigest(),
            "sourceRevision": source_revision}
