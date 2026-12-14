"""Normalize local catalog evidence without fetching providers or changing canonical identities."""

from __future__ import annotations

import hashlib
import json
import re
from collections import Counter, defaultdict, deque
from datetime import UTC, date, datetime, timedelta
from pathlib import Path
from urllib.parse import urlsplit
from zoneinfo import ZoneInfo

from canonical_data import PlayerIdentityIndex, canonical_tournament
from cloudflare.tournament_keys import WTA_TOURNAMENT_KEY_ALIASES
from tournament_snapshot import expand_tournament_snapshot
from utils import (
    expand_calendar_snapshot,
    expand_gs_calendar_cache,
    expand_itf_calendar_cache,
    expand_tournament_draw_sizes,
    expand_wta_calendar_cache,
)

WTA_URL = re.compile(r"^https://www\.wtatennis\.com/tournaments/(\d+)/[^/]+/(\d{4})/player-list/?$")
WTA_KEY = re.compile(r"^wta:(\d+):(\d{4})$", re.I)
ITF_KEY = re.compile(r"^(w-itf-[a-z]{3}-(\d{4})-\d{3})$", re.I)
PROVIDER_KEY = re.compile(r"^w-[a-z0-9-]+-(\d{4})(?:-\d{3})?$", re.I)
SOURCE_NAMES = {"wta": "wta", "itf": "itf", "gs": "grand_slam", "grand slam": "grand_slam",
                "grand_slam": "grand_slam", "og": "olympics", "ol": "olympics", "olympics": "olympics",
                "bjkc": "bjkc", "manual": "manual"}
PROVIDER_CALENDARS = (
    ("wta_full_calendar_cache.json", expand_wta_calendar_cache, "wta"),
    ("itf_calendar_cache.json", expand_itf_calendar_cache, "itf"),
)
POSITIONAL_CATALOGS = {
    "calendar_snapshot.json": expand_calendar_snapshot,
    "tournament_draw_sizes.json": expand_tournament_draw_sizes,
}
MAX_CATALOG_ROWS = 10000


def text(value: object) -> str:
    return str(value).strip() if value is not None else ""


def packed(value: object) -> str:
    return json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(",", ":"), allow_nan=False)


def date_only(value: object) -> str | None:
    candidate = text(value)[:10]
    if not candidate:
        return None
    try:
        parsed = date.fromisoformat(candidate)
    except ValueError:
        return None
    return parsed.isoformat() if parsed.isoformat() == candidate else None


def season(value: object) -> int | None:
    candidate = text(value)
    return int(candidate) if re.fullmatch(r"\d{4}", candidate) and 1800 <= int(candidate) <= 9999 else None


def calendar_identity(source: str, item: dict) -> str:
    key = text(item.get("tournamentKey") or item.get("calendarKey") or item.get("tournamentLink"))
    if source == "itf":
        return key.lower() if ITF_KEY.fullmatch(key) else ""
    identifier = text(item.get("tournamentId") or (item.get("tournamentGroup") or {}).get("id"))
    start = date_only(item.get("startDate") or item.get("date"))
    year = season(item.get("year")) or (int(start[:4]) if start else None)
    if match := WTA_URL.fullmatch(key) or WTA_KEY.fullmatch(key):
        identifier, year = match.groups()
    return f"wta:{identifier}:{year}" if re.fullmatch(r"[0-9]{1,15}", identifier) and year else ""


def calendar_evidence_keys(source: str, items: list[dict]):
    occurrences = Counter()
    for item in items:
        identity = calendar_identity(source, item)
        occurrence = occurrences[identity]
        occurrences[identity] += 1
        yield f"{identity}:{occurrence}" if identity and occurrence else identity


def legacy_calendar_positions(data_dir: Path) -> dict[str, int]:
    """Anchor old provenance to each edition so existing D1 before-images stay exact."""
    positions = {}
    for filename, decoder, source in PROVIDER_CALENDARS:
        payload = decoder(json.loads((data_dir / filename).read_text(encoding="utf-8-sig")))
        identities = calendar_evidence_keys(source, payload.get("items", []))
        positions.update({key: index for index, key in enumerate(identities) if key})
    return positions


def validate_catalog_row_keys(keys: dict) -> None:
    if not isinstance(keys, dict) or set(keys) != set(POSITIONAL_CATALOGS):
        raise ValueError("Invalid catalog row keys in the source checkpoint.")
    for data in keys.values():
        if not isinstance(data, dict) or set(data) != {"slots", "next"}:
            raise ValueError("Invalid catalog row keys in the source checkpoint.")
        slots, next_slot = data["slots"], data["next"]
        if (type(next_slot) is not int or not 1 <= next_slot <= 2**31
                or not isinstance(slots, list) or len(slots) > MAX_CATALOG_ROWS
                or any(type(slot) is not int or not -next_slot < slot < MAX_CATALOG_ROWS for slot in slots)
                or len(slots) != len(set(slots))):
            raise ValueError("Invalid catalog row keys in the source checkpoint.")


def _catalog_rows(data_dir: Path, filename: str) -> list[dict]:
    return POSITIONAL_CATALOGS[filename](json.loads((data_dir / filename).read_text(encoding="utf-8-sig")))


def _catalog_edition(row: dict) -> tuple | None:
    for field in ("tournamentKey", "calendarKey", "tournamentLink"):
        if key := text(row.get(field)):
            return (field, key)
    source = text(row.get("source")).casefold()
    day = date_only(row.get("startDate") or row.get("date"))
    year = season(row.get("year")) or (int(day[:4]) if day else None)
    identifier = text(row.get("tournamentId"))
    if source and identifier and year:
        return ("provider", source, identifier, year)
    name = text(row.get("tournamentName") or row.get("name"))
    if source and day and name:
        return ("dated", source, day, name, text(row.get("category") or row.get("level")))
    return None


def reconcile_catalog_row_keys(before: Path, after: Path, accepted: dict | None) -> dict:
    """Keep accepted provenance and reserve a separate, never-reused namespace for new records."""
    result = {}
    for filename in POSITIONAL_CATALOGS:
        old, new = _catalog_rows(before, filename), _catalog_rows(after, filename)
        previous = accepted[filename] if accepted is not None else {"slots": list(range(len(old))), "next": 1}
        unmatched = dict(zip(previous["slots"], old, strict=True))
        exact = defaultdict(deque)
        for slot, row in unmatched.items():
            exact[packed(row)].append(slot)
        slots = [None] * len(new)
        pending = defaultdict(list)
        for index, row in enumerate(new):
            if matches := exact.get(packed(row)):
                slot = matches.popleft()
                slots[index] = slot
                del unmatched[slot]
            else:
                pending[_catalog_edition(row)].append(index)
        previous_editions = defaultdict(list)
        for slot, row in unmatched.items():
            previous_editions[_catalog_edition(row)].append(slot)
        for identity, indexes in pending.items():
            candidates = previous_editions.get(identity, [])
            if identity is not None and len(candidates) == len(indexes) == 1:
                slots[indexes[0]] = candidates[0]
        next_slot = previous["next"]
        for index, slot in enumerate(slots):
            if slot is None:
                slots[index] = -next_slot
                next_slot += 1
        result[filename] = {"slots": slots, "next": next_slot}
    validate_catalog_row_keys(result)
    return result


class ImportCatalog:
    """Accumulate editions and explicit crosswalks; never merge ambiguous provider editions by name."""

    def __init__(self, identities: PlayerIdentityIndex, stamp: str, existing_events=None):
        self.identities, self.stamp = identities, stamp
        self.counts = Counter()
        self.warnings: list[str] = []
        self._events: dict[str, dict] = {}
        self._evidence: dict[str, dict[str, object]] = defaultdict(dict)
        self._sources: dict[tuple[str, str], dict] = {}
        self._by_provider: dict[tuple[str, str, int], set[str]] = defaultdict(set)
        self._aliases: dict[str, set[str]] = defaultdict(set)
        self._itf_ids: dict[str, str] = {}
        self._changes: list[dict] = []
        self._states: list[dict] = []
        self._sequence = Counter()
        for event in existing_events or []:
            row = dict(event)
            key = row["tournament_key"]
            self._events[key] = row
            self._index(row)

    def _index(self, row: dict) -> None:
        if row.get("source_id") and row.get("season"):
            self._by_provider[(row["source"], str(row["source_id"]), int(row["season"]))].add(row["tournament_key"])

    @staticmethod
    def _base_key(raw_key: str) -> str:
        base = raw_key.strip()
        for suffix in ("|QUALIFYING", "|MAIN", "|QUAL", "|ALT", "|MDS", "|MDD", "|QS", "|QD"):
            if base.upper().endswith(suffix):
                base = base[:-len(suffix)]
                break
        return base.lower() if ITF_KEY.fullmatch(base) else base

    def _identity(self, raw_key: str, metadata: dict) -> tuple[str, str | None, int | None]:
        base = self._base_key(raw_key)
        source = SOURCE_NAMES.get(text(metadata.get("source")).casefold(), "")
        group = metadata.get("tournamentGroup") or {}
        identifier = text(metadata.get("tournamentId") or group.get("id")) or None
        start = date_only(metadata.get("startDate") or metadata.get("date"))
        year = season(metadata.get("year")) or (int(start[:4]) if start else None)
        if match := WTA_URL.fullmatch(base):
            return "wta", match[1], int(match[2])
        if match := WTA_KEY.fullmatch(base):
            return "wta", match[1], int(match[2])
        if match := ITF_KEY.fullmatch(base):
            return "itf", self._itf_ids.get(base, base), year or int(match[2])
        link = text(metadata.get("tournamentLink"))
        provider_key = urlsplit(link).path.rstrip("/").split("/")[-1] if link else base
        if match := PROVIDER_KEY.fullmatch(provider_key):
            if not source:
                lowered = provider_key.lower()
                source = "itf" if "witf" in lowered or "-itf-" in lowered else "wta"
            return source, identifier or provider_key.lower(), year or int(match[1])
        return source or "legacy", identifier, year

    def _remember_source(self, raw_key: str, key: str, metadata: dict) -> None:
        row = self._events[key]
        identity = (row["source"], raw_key)
        existing = self._sources.get(identity)
        if existing and existing["tournament_key"] != key:
            raise ValueError(f"A source edition maps to two canonical tournaments: {identity}")
        evidence = json.loads(existing["payload_json"]) if existing else {"records": []}
        if metadata and metadata not in evidence["records"]:
            evidence["records"].append(metadata)
        event_id = self._itf_ids.get(self._base_key(raw_key)) if row["source"] == "itf" else None
        url = raw_key if raw_key.startswith("https://") else text(metadata.get("tournamentLink")) or None
        self._sources[identity] = {
            "source": row["source"], "source_event_key": raw_key, "tournament_key": key,
            "event_id": event_id, "source_url": url, "payload_json": packed(evidence), "updated_at": self.stamp,
        }
        self._aliases[raw_key].add(key)

    def event_key(self, raw_key: str, metadata: dict | None = None) -> str:
        """Resolve only explicit source keys or an unambiguous provider ID/season crosswalk."""
        raw_key = text(raw_key)
        if not raw_key:
            raise ValueError("A catalog source key must not be blank.")
        metadata = dict(metadata or {})
        base = self._base_key(raw_key)
        source, identifier, year = self._identity(raw_key, metadata)
        name = text(metadata.get("name") or metadata.get("tournamentName") or metadata.get("title") or
                    (metadata.get("tournamentGroup") or {}).get("name"))
        explicit = self._aliases.get(raw_key) or self._aliases.get(base) or set()
        published_key = WTA_TOURNAMENT_KEY_ALIASES.get(raw_key, raw_key)
        if published_key in self._events:
            explicit = {published_key}
        candidates = self._by_provider.get((source, identifier, year), set()) if identifier and year else set()
        key = next(iter(explicit)) if len(explicit) == 1 else None
        if key is None and len(candidates) == 1:
            key = next(iter(candidates))
        candidate = None
        if identifier and year and name:
            candidate = canonical_tournament(
                {"tournamentId": identifier, "date": f"{year}-01-01", "tournamentName": name}, source,
            ).tournament_key
            candidate = WTA_TOURNAMENT_KEY_ALIASES.get(candidate, candidate)
        if key is None and candidate in candidates:
            key = candidate
        if key is None:
            if candidate and not explicit and len(candidates) <= 1:
                key = candidate
            else:
                key = "legacy:" + hashlib.sha256(packed([source, raw_key]).encode("utf-8")).hexdigest()
                self.counts["unresolved_editions"] += 1
                self.warnings.append(f"Retained edition without an unambiguous canonical crosswalk: {raw_key}")
            self._events[key] = {
                "tournament_key": key, "source": source, "source_id": identifier, "season": year,
                "name": name or raw_key, "category": "", "surface": "", "country": "",
                "payload_json": "{}", "updated_at": self.stamp,
            }
            self._index(self._events[key])
        event = self._events[key]
        for target, fields in {
            "category": ("level", "category", "tournamentCategory"),
            "surface": ("surface", "surfaceDesc"),
            "country": ("country", "hostNationCode", "hostNation", "tournamentCountry"),
            "start_date": ("startDate", "date"), "end_date": ("endDate",),
        }.items():
            value = next((metadata[field] for field in fields if metadata.get(field) not in (None, "")), None)
            if value is not None:
                value = date_only(value) if target.endswith("_date") else text(value)
                if value is not None and not event.get(target):
                    event[target] = value
        self._sequence[key] += 1
        if metadata:
            digest = hashlib.sha256(packed(metadata).encode("utf-8")).hexdigest()
            self._evidence[key][digest] = metadata
        self._remember_source(raw_key, key, metadata)
        return key

    def _record(self, filename: str, row_key: str, row: dict, raw_key: str | None = None,
                *, evidence_key: str | None = None) -> str:
        self.counts[filename] += 1
        evidence = {**row, "_import_source": filename, "_import_row": evidence_key or row_key}
        key = raw_key or text(row.get("tournamentKey") or row.get("calendarKey") or row.get("tournamentLink"))
        if not key:
            source = SOURCE_NAMES.get(text(row.get("source")).casefold(), "legacy")
            start = date_only(row.get("startDate") or row.get("date"))
            year = season(row.get("year")) or (int(start[:4]) if start else None)
            identifier = text(row.get("tournamentId") or (row.get("tournamentGroup") or {}).get("id"))
            key = f"wta:{identifier}:{year}" if source == "wta" and identifier and year else f"{filename}:{row_key}"
        return self.event_key(key, evidence)

    @property
    def tables(self) -> dict[str, list[dict]]:
        events = []
        for key, original in sorted(self._events.items()):
            event = dict(original)
            payload = json.loads(event.get("payload_json") or "{}")
            if self._evidence[key]:
                payload["catalog_records"] = list(self._evidence[key].values())
            event["payload_json"] = packed(payload)
            events.append(event)
        return {
            "wtarg_tournaments": events,
            "wtarg_tournament_sources": [self._sources[key] for key in sorted(self._sources)],
            "wtarg_calendar_changes": list(self._changes), "wtarg_source_state": list(self._states),
        }

    def load(self, data_dir: Path, calendar_positions: dict[str, int] | None = None,
             catalog_row_keys: dict | None = None) -> ImportCatalog:
        def read(filename):
            return json.loads((data_dir / filename).read_text(encoding="utf-8-sig"))

        mappings = read("itf_event_filters_cache.json")
        self._itf_ids = {text(key).lower(): text(value) for key, value in mappings.items()}
        for filename, decoder, source in PROVIDER_CALENDARS:
            payload = decoder(read(filename))
            items = payload.get("items", [])
            identities = calendar_evidence_keys(source, items) if calendar_positions is not None else [""] * len(items)
            for index, (item, identity) in enumerate(zip(items, identities, strict=True)):
                evidence_key = None
                if calendar_positions is not None and identity:
                    evidence_key = str(calendar_positions.get(identity, identity))
                self._record(filename, str(index), {**item, "source": source}, evidence_key=evidence_key)
            outer = {key: value for key, value in payload.items() if key != "items"}
            self._states.append({"source": filename.removesuffix(".json"), "scope": "cache_metadata",
                                 "payload_json": packed(outer), "last_checked_at": payload.get("lastAttemptAt"),
                                 "last_success_at": payload.get("fetchedAt")})
        for index, row in enumerate(read("wta_pre_2016.json")):
            if not isinstance(row, list) or len(row) != 8:
                raise ValueError("Historical WTA catalog rows must contain eight fields.")
            start, year, name, country, level, surface, indoor, link = row
            self._record("wta_pre_2016.json", str(index), {
                "startDate": start, "year": year, "name": name, "country": country, "level": level,
                "surface": surface, "indoorOrOutdoor": indoor, "tournamentLink": link, "source": "wta",
            })
        for index, row in enumerate(read("wta_missing_tournaments.json")):
            if not isinstance(row, list) or len(row) != 7:
                raise ValueError("Missing-tournament catalog rows must contain seven fields.")
            name, link, level, dates, location, surface, surface_code = row
            source = "itf" if str(level).startswith("WITF") else {
                "SL": "grand_slam", "OL": "olympics", "FC": "bjkc",
            }.get(level, "wta")
            self._record("wta_missing_tournaments.json", str(index), {
                "name": name, "tournamentLink": link, "level": level, "dates": dates, "location": location,
                "surface": surface, "surfaceCode": surface_code, "source": source,
            })
        for filename, source in (("current_gs.json", "grand_slam"), ("olympic_games.json", "olympics")):
            for index, row in enumerate(expand_gs_calendar_cache(read(filename))):
                self._record(filename, str(index), {**row, "source": source})
        for index, row in enumerate(read("manual_calendar_entries.json")):
            self._record("manual_calendar_entries.json", str(index), row)
        for filename in POSITIONAL_CATALOGS:
            rows = _catalog_rows(data_dir, filename)
            slots = range(len(rows)) if catalog_row_keys is None else catalog_row_keys[filename]["slots"]
            # Keep evidence precedence for accepted records even when the input rows change order.
            for slot, row in sorted(zip(slots, rows, strict=True), key=lambda pair: (pair[0] < 0, abs(pair[0]))):
                self._record(filename, str(slot) if slot >= 0 else f"stable:{-slot}", row)
        for raw_key, row in expand_tournament_snapshot(read("tournament_snapshot.json")).items():
            self._record("tournament_snapshot.json", raw_key, row, raw_key)
        for raw_key, identifier in mappings.items():
            key = self._record("itf_event_filters_cache.json", raw_key,
                               {"tournamentKey": raw_key, "eventId": identifier, "source": "itf"}, raw_key)
            self._sources[(self._events[key]["source"], raw_key)]["event_id"] = text(identifier)
        for index, profile in enumerate(read("itf_player_details.json")):
            identifier = text(profile.get("playerId"))
            player = self.identities.by_itf_id.get(identifier)
            self.counts["itf_player_details.json"] += 1
            self.counts["unresolved_player_details"] += player is None
            self._states.append({
                "source": "itf_player_details", "scope": identifier or f"row:{index}",
                "payload_json": packed({"profile": profile, "player_key": player.player_key if player else None}),
            })
        seen_changes = set()
        for group_index, group in enumerate(read("calendar_change_history.json")):
            detected = date_only(group.get("date"))
            if not detected:
                raise ValueError("Calendar change history must retain a valid date-only detection date.")
            expiry_date = date.fromisoformat(detected) + timedelta(days=3)
            expires = datetime.combine(expiry_date, datetime.min.time(), ZoneInfo("Europe/Madrid")).astimezone(UTC)
            for index, change in enumerate(group.get("changes", [])):
                payload = {"date": group["date"], "change": change}
                # Legacy checkpoints need their original positional keys for exact before-images.
                row_key = f"{group_index}:{index}"
                if group.get("keyVersion") == 2:
                    row_key = hashlib.sha256(packed(payload).encode("utf-8")).hexdigest()
                    if row_key in seen_changes:
                        continue
                    seen_changes.add(row_key)
                raw_key = f"calendar_change_history.json:{row_key}"
                key = self._record("calendar_change_history.json", row_key, change, raw_key)
                self._changes.append({
                    "change_key": hashlib.sha256(packed([raw_key, payload]).encode("utf-8")).hexdigest(),
                    "tournament_key": key, "detected_at": detected, "expires_at": int(expires.timestamp()),
                    "payload_json": packed(payload),
                })
        return self
