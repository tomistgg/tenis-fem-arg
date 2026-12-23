"""Keep accepted SQL player keys stable when the legacy registry acquires a first WTA ID.

Only exact provider IDs link the before and after models. The legacy JSON registry and its
key-promotion behavior are unchanged; source-checkpoint overrides reproduce the SQL mapping.
"""

from __future__ import annotations

import sqlite3
from contextlib import closing
from pathlib import Path


def _overrides(value: dict) -> dict[str, str]:
    if not isinstance(value, dict) or len(value) > 10000:
        raise ValueError("Canonical key overrides must be a bounded object.")
    for old, new in value.items():
        if any(not isinstance(key, str) or not 1 <= len(key) <= 250 or key.strip() != key
               or any(ord(character) < 32 or ord(character) == 127 for character in key) for key in (old, new)):
            raise ValueError("Canonical key overrides contain an invalid player key.")
    result: dict[str, str] = {}
    for start in value:
        path, seen, following = [], set(), start
        while following in value and following not in result:
            if following in seen:
                raise ValueError("Canonical key overrides contain a cycle.")
            path.append(following)
            seen.add(following)
            following = value[following]
        target = result.get(following, following)
        result.update((key, target) for key in path)
    return result


def _connect(path: Path, *, readonly: bool = False) -> sqlite3.Connection:
    return sqlite3.connect(Path(path).resolve().as_uri() + ("?mode=ro" if readonly else "?mode=rw"), uri=True)


def _quote(identifier: str) -> str:
    return '"' + identifier.replace('"', '""') + '"'


def remap_model_keys(db: sqlite3.Connection, table: str, column: str, mapping: dict[str, str], entity: str) -> None:
    """Apply a one-to-one key change and update actual references in the caller's deferred transaction."""
    parent, primary = _quote(table), _quote(column)
    keys = {row[0] for row in db.execute(f"SELECT {primary} FROM {parent}")}
    active = {key: target for key, target in mapping.items() if key in keys and key != target}
    if not active:
        return
    if keys.intersection(active.values()) or len(set(active.values())) != len(active):
        raise ValueError(f"Canonical key overrides would merge distinct {entity}.")
    references = []
    for (child,) in db.execute("SELECT name FROM sqlite_schema WHERE type='table'"):
        for foreign_key in db.execute(f"PRAGMA foreign_key_list({_quote(child)})"):
            if foreign_key[2] == table and foreign_key[4] in (column, None):
                references.append((_quote(child), _quote(foreign_key[3])))
    for old, new in active.items():
        for child, reference in references:
            db.execute(f"UPDATE {child} SET {reference}=? WHERE {reference}=?", (new, old))
        db.execute(f"UPDATE {parent} SET {primary}=? WHERE {primary}=?", (new, old))


def apply_key_overrides(model_path: Path, overrides: dict) -> None:
    """Remap the player PK and every actual player FK in one deferred-FK transaction.

    Historical raw keys may be absent from this model. Two present identities may never
    merge, even if an override or a newly discovered provider link suggests that they should.
    """
    mapping = _overrides(overrides)
    with closing(_connect(model_path)) as db:
        db.execute("PRAGMA foreign_keys=ON")
        with db:
            db.execute("BEGIN IMMEDIATE")
            db.execute("PRAGMA defer_foreign_keys=ON")
            if db.execute("PRAGMA foreign_key_check").fetchone():
                raise ValueError("Canonical model already contains a foreign-key violation.")
            remap_model_keys(db, "wtarg_players", "player_key", mapping, "players")
            if db.execute("PRAGMA foreign_key_check").fetchone():
                raise ValueError("Canonical player remapping left a foreign-key violation.")


def reconcile_canonical_keys(before_model: Path, after_model: Path, previous_overrides: dict,
                             reviewed_merges: dict[str, str] | None = None,
                             reviewed_wta_transfers: dict[str, tuple[str, str]] | None = None) -> dict[str, str]:
    """Match raw after-model identities to accepted stable keys using known source IDs only."""
    mapping = _overrides(previous_overrides)
    merged_keys: dict[str, set[str]] = {}
    for duplicate, target in (reviewed_merges or {}).items():
        merged_keys.setdefault(target, set()).add(mapping.get(duplicate, duplicate))
    transfers = dict(reviewed_wta_transfers or {})
    with (closing(_connect(before_model, readonly=True)) as before,
          closing(_connect(after_model, readonly=True)) as after):
        unlinked = after.execute("""
            SELECT player_key FROM wtarg_player_id_coverage
            WHERE has_wta=0 AND has_itf=0
                AND (player_key GLOB 'itf:800[0-9]*' OR player_key GLOB 'wta:[0-9]*')
            ORDER BY player_key LIMIT 1
        """).fetchone()
        if unlinked:
            raise ValueError(f"Normalized player {unlinked[0]} has no WTA or ITF ID link.")
        known = {(source, identifier): key for source, identifier, key in before.execute(
            "SELECT source,source_id,player_key FROM wtarg_player_ids",
        )}
        matches: dict[str, set[str]] = {
            row[0]: set() for row in after.execute("SELECT player_key FROM wtarg_players")
        }
        for source, identifier, key in after.execute("SELECT source,source_id,player_key FROM wtarg_player_ids"):
            owner = known.get((source, identifier))
            transfer = transfers.pop(identifier, None) if source == "wta" else None
            if transfer:
                donor, recipient = transfer
                if donor == recipient or owner != mapping.get(donor, donor) or key != recipient:
                    raise ValueError("The normalized provider IDs differ from the reviewed WTA transfer.")
            elif owner is not None:
                matches[key].add(owner)
        if transfers:
            raise ValueError("A reviewed WTA transfer is missing its provider ID in the normalized model.")
        if not merged_keys.keys() <= matches.keys():
            raise ValueError("A reviewed identity merge target is missing from the normalized model.")
        for raw_key, old_keys in matches.items():
            if raw_key in merged_keys:
                target_key = mapping.get(raw_key, raw_key)
                if old_keys != merged_keys[raw_key] | {target_key}:
                    raise ValueError("The normalized provider IDs differ from the reviewed identity merge.")
                old_keys = {target_key}
            if len(old_keys) > 1:
                raise ValueError("Provider IDs ambiguously merge multiple accepted players.")
            stable_key = next(iter(old_keys), raw_key)
            if raw_key in mapping and mapping[raw_key] != stable_key:
                raise ValueError("A canonical key override conflicts with its accepted provider IDs.")
            if raw_key != stable_key:
                mapping[raw_key] = stable_key
    mapping = _overrides(mapping)
    apply_key_overrides(after_model, mapping)
    return mapping
