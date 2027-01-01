"""Reproduce accepted tournament keys and frozen metric payloads from legacy source files."""

from __future__ import annotations

import hashlib
import json
import re
import sqlite3
from collections import defaultdict
from contextlib import closing
from datetime import date
from pathlib import Path

from cloudflare.assess_import import insert
from cloudflare.canonical_keys import remap_model_keys

EDITION = re.compile(r"(wta:[0-9]+:[0-9]{4}):([0-9]{4}-[0-9]{2}-[0-9]{2})")
WTA_ID = re.compile(r"[0-9]+")
ITF_EDITION = re.compile(r"w-itf-[a-z]{3}-([0-9]{4})-[0-9]{3}")
SLUG = re.compile(r"[a-z0-9-]+")
CHECKSUM = re.compile(r"[a-f0-9]{64}")
CONTROL = re.compile(r"[\x00-\x1f\x7f]")
LIMIT = 1000


def validate_tournament_history(history: dict) -> dict:
    if (not isinstance(history, dict) or set(history) != {"keys", "regions"}
            or any(not isinstance(items, dict) or len(items) > LIMIT for items in history.values())):
        raise ValueError("Invalid tournament history checkpoint metadata.")
    for identity, stable in history["keys"].items():
        match = EDITION.fullmatch(identity) if isinstance(identity, str) else None
        if (not match or not isinstance(stable, str) or len(stable) > 250
                or not stable.startswith(match[1] + ":") or not SLUG.fullmatch(stable[len(match[1]) + 1:])):
            raise ValueError("Invalid WTA tournament edition mapping.")
        date.fromisoformat(match[2])
    for checksum, region in history["regions"].items():
        if (not isinstance(checksum, str) or not CHECKSUM.fullmatch(checksum) or not isinstance(region, str)
                or CONTROL.search(region) or len(region.encode("utf-8")) > 128):
            raise ValueError("Invalid frozen metric region metadata.")
    return history


def _read_editions(db: sqlite3.Connection) -> dict[str, list[tuple[str, str | None]]]:
    editions = defaultdict(list)
    for source_id, season, start, key in db.execute(
        "SELECT source_id,season,start_date,tournament_key FROM wtarg_tournaments WHERE source='wta'",
    ):
        if source_id and WTA_ID.fullmatch(source_id) and season is not None:
            editions[f"wta:{source_id}:{season}"].append((key, start))
    return editions


def _metric_regions(db: sqlite3.Connection):
    for record in db.execute(
        "SELECT * FROM wtarg_tournament_metrics WHERE frozen=1 AND metric='ranking_strength'",
    ):
        row = dict(record)
        payload = json.loads(row["payload_json"])
        region = payload.pop("region", None)
        if isinstance(region, str):
            fingerprint = {**row, "payload_json": payload}
            checksum = hashlib.sha256(_json(fingerprint).encode("utf-8")).hexdigest()
            yield checksum, region, row, payload


def _json(value: object) -> str:
    return json.dumps(value, sort_keys=True, ensure_ascii=False, separators=(",", ":"), allow_nan=False)


def itf_fallback_sources(*models: Path) -> list[tuple[str, str]]:
    """Find provider-backed ITF aliases that lost their calendar row in either model."""
    keys = set()
    for model in models:
        with closing(sqlite3.connect(model.resolve().as_uri() + "?mode=ro", uri=True)) as db:
            keys.update(db.execute(
                "SELECT s.source,s.source_event_key FROM wtarg_tournament_sources s "
                "JOIN wtarg_tournaments t USING(tournament_key) "
                "WHERE t.source='itf' AND s.source='itf' AND t.tournament_key LIKE 'legacy:%' "
                "AND s.event_id=t.source_id AND s.source_event_key LIKE 'w-itf-%'",
            ))
    return sorted(keys)


def _retained_evidence(saved: str, current: str, field: str) -> str:
    """Keep retired calendar evidence while accepting new observations for the same edition."""
    previous, latest = json.loads(saved), json.loads(current)
    records = previous.get(field, [])
    for record in latest.get(field, []):
        if record not in records:
            records.append(record)
    if records:
        latest[field] = records
    return _json({**previous, **latest})


def restore_itf_tournament_keys(model: Path, retained: list[tuple[dict, dict]]) -> None:
    """Restore the accepted ITF edition before diffing, even after both calendars have rolled over."""
    if not retained:
        return
    with closing(sqlite3.connect(model.resolve().as_uri() + "?mode=rw", uri=True)) as db:
        db.row_factory = sqlite3.Row
        db.execute("PRAGMA foreign_keys=ON")
        with db:
            db.execute("BEGIN IMMEDIATE")
            db.execute("PRAGMA defer_foreign_keys=ON")
            mappings = {}
            for alias, saved in retained:
                raw = alias["source_event_key"]
                match = ITF_EDITION.fullmatch(raw)
                identifier = alias["event_id"]
                stable = saved["tournament_key"]
                if (alias["source"] != "itf" or not match or not identifier or not identifier.isdigit()
                        or saved["source"] != "itf" or alias["tournament_key"] != stable
                        or saved["source_id"] != identifier or saved["season"] != int(match[1])
                        or not stable.startswith(f"itf:{identifier}:{match[1]}:")):
                    continue
                current = db.execute(
                    "SELECT t.*,s.event_id,s.payload_json AS evidence FROM wtarg_tournaments t "
                    "JOIN wtarg_tournament_sources s USING(tournament_key) "
                    "WHERE s.source='itf' AND s.source_event_key=? AND t.source='itf' "
                    "AND t.tournament_key LIKE 'legacy:%'", (raw,),
                ).fetchone()
                if (current is None or current["event_id"] != identifier or current["source_id"] != identifier
                        or current["season"] != saved["season"]
                        or (current["start_date"] and current["start_date"] != saved["start_date"])):
                    continue
                key = current["tournament_key"]
                if key in mappings and mappings[key] != stable:
                    raise ValueError("An ITF edition has conflicting saved tournament keys.")
                mappings[key] = stable
                # The fallback name is the raw list key. Retain the last known
                # tournament details when the rolling calendar no longer supplies them.
                name = saved["name"] if current["name"] == raw else current["name"]
                db.execute(
                    "UPDATE wtarg_tournaments SET name=?,start_date=?,end_date=?,category=?,surface=?,country=?,"
                    "payload_json=? WHERE tournament_key=?",
                    (name, current["start_date"] or saved["start_date"], current["end_date"] or saved["end_date"],
                     current["category"] or saved["category"], current["surface"] or saved["surface"],
                     current["country"] or saved["country"],
                     _retained_evidence(saved["payload_json"], current["payload_json"], "catalog_records"), key),
                )
                evidence = _retained_evidence(alias["payload_json"], current["evidence"], "records")
                db.execute(
                    "UPDATE wtarg_tournament_sources SET source_url=COALESCE(source_url,?),payload_json=? "
                    "WHERE source='itf' AND source_event_key=?",
                    (alias["source_url"], evidence, raw),
                )
            if mappings:
                remap_model_keys(db, "wtarg_tournaments", "tournament_key", mappings, "tournaments")


def restore_tournament_source_baselines(
    before_model: Path, after_model: Path, retained: list[tuple[dict, dict]], previous: dict | None,
) -> dict:
    """Restore the live starting rows and keep the established key of a reappearing WTA edition."""
    history = {"keys": {}, "regions": {}} if previous is None else {
        kind: dict(items) for kind, items in validate_tournament_history(previous).items()
    }
    with (closing(sqlite3.connect(before_model.resolve().as_uri() + "?mode=rw", uri=True)) as before,
          closing(sqlite3.connect(after_model.resolve().as_uri() + "?mode=ro", uri=True)) as after):
        before.row_factory = after.row_factory = sqlite3.Row
        before.execute("PRAGMA foreign_keys=ON")
        columns = {
            table: {column[0] for column in before.execute(f"SELECT * FROM {table} LIMIT 0").description}
            for table in ("wtarg_tournament_sources", "wtarg_tournaments")
        }
        with before:
            for alias, tournament in retained:
                if (alias.keys() != columns["wtarg_tournament_sources"]
                        or tournament.keys() != columns["wtarg_tournaments"]):
                    raise ValueError("Invalid retained tournament source baseline columns.")
                key = alias["source"], alias["source_event_key"]
                stable = alias["tournament_key"]
                candidate = after.execute(
                    "SELECT t.* FROM wtarg_tournaments t JOIN wtarg_tournament_sources s USING (tournament_key) "
                    "WHERE s.source=? AND s.source_event_key=?", key,
                ).fetchone()
                if candidate is None or tournament["tournament_key"] != stable:
                    raise ValueError(f"Retained tournament source {key} has no matching edition.")
                if candidate["tournament_key"] != stable:
                    provider = f"wta:{tournament['source_id']}:{tournament['season']}"
                    old_start, start = tournament["start_date"], candidate["start_date"]
                    # A saved draw size can use the Monday of the tournament's official start week.
                    same_week = (old_start and start
                                 and date.fromisoformat(old_start).isocalendar()[:2]
                                 == date.fromisoformat(start).isocalendar()[:2])
                    if (key != ("wta", provider) or candidate["source"] != "wta" or tournament["source"] != "wta"
                            or (candidate["source_id"], candidate["season"])
                            != (tournament["source_id"], tournament["season"]) or not same_week):
                        raise ValueError(f"Retained tournament source {key} conflicts with its planned edition.")
                    if history["keys"].setdefault(f"{provider}:{start}", stable) != stable:
                        raise ValueError(f"Retained tournament source {key} conflicts with its saved key.")
                current = before.execute(
                    "SELECT * FROM wtarg_tournaments WHERE tournament_key=?", (stable,),
                ).fetchone()
                if current is None:
                    insert(before, "wtarg_tournaments", tournament)
                elif dict(current) != tournament:
                    raise ValueError(f"Retained tournament source {key} has a different starting tournament row.")
                insert(before, "wtarg_tournament_sources", alias)
            validate_tournament_history(history)
    return history


def reconcile_tournament_history(
    model: Path, previous: dict | None, *, before_model: Path | None = None,
) -> dict:
    """Restore saved overrides, or extend them by comparing two exact normalized models."""
    previous = validate_tournament_history(previous) if previous is not None else {"keys": {}, "regions": {}}
    history = {kind: dict(items) for kind, items in previous.items()}
    old_editions, old_regions = {}, {}
    if before_model is not None:
        with closing(sqlite3.connect(before_model.resolve().as_uri() + "?mode=ro", uri=True)) as before:
            before.row_factory = sqlite3.Row
            old_editions = _read_editions(before)
            old_regions = {checksum: region for checksum, region, _, _ in _metric_regions(before)}
    elif not any(history.values()):
        return history

    uri = model.resolve().as_uri() + "?mode=rw"
    with closing(sqlite3.connect(uri, uri=True)) as db:
        db.row_factory = sqlite3.Row
        db.execute("PRAGMA foreign_keys=ON")
        with db:
            db.execute("BEGIN IMMEDIATE")
            db.execute("PRAGMA defer_foreign_keys=ON")
            mappings, regions = history["keys"], history["regions"]
            editions = _read_editions(db)
            for provider, matches in editions.items():
                earlier = old_editions.get(provider, [])
                if len(matches) == len(earlier) == 1:
                    (key, start), (stable, old_start) = matches[0], earlier[0]
                    if key != stable and start and start == old_start:
                        identity = f"{provider}:{start}"
                        if mappings.setdefault(identity, stable) != stable:
                            raise ValueError("A WTA edition conflicts with its saved tournament key.")
            validate_tournament_history(history)

            active = {}
            for identity, stable in mappings.items():
                provider, start = identity.rsplit(":", 1)
                candidates = editions.get(provider, [])
                matches = [key for key, candidate_start in candidates if start == candidate_start]
                if matches:
                    if len(candidates) != 1:
                        raise ValueError("A saved WTA edition has ambiguous tournament keys.")
                    active[matches[0]] = stable
            remap_model_keys(db, "wtarg_tournaments", "tournament_key", active, "tournaments")

            for checksum, region, row, payload in list(_metric_regions(db)):
                # Only the display region can be restored, and only for the exact same frozen record.
                if (checksum in old_regions and old_regions[checksum] != region
                        and regions.setdefault(checksum, old_regions[checksum]) != old_regions[checksum]):
                    raise ValueError("A frozen metric conflicts with its saved region.")
                original = regions.get(checksum, region)
                if original != region:
                    payload["region"] = original
                    db.execute(
                        "UPDATE wtarg_tournament_metrics SET payload_json=? WHERE "
                        "(tournament_key,draw_code,week_number,metric,version)=(?,?,?,?,?)",
                        (_json(payload), row["tournament_key"], row["draw_code"],
                         row["week_number"], row["metric"], row["version"]),
                    )
            validate_tournament_history(history)
            if db.execute("PRAGMA foreign_key_check").fetchone():
                raise ValueError("Tournament history reconciliation left a foreign-key violation.")
    return history
