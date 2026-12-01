"""Create lossless WTA ranking files and retain only their publication metadata in D1."""

from __future__ import annotations

import csv
import hashlib
import os
import tempfile
from bisect import bisect_right
from collections import Counter
from datetime import UTC, date, datetime, timedelta
from pathlib import Path
from zoneinfo import ZoneInfo

from canonical_data import RANKING_FILENAMES, PlayerIdentityIndex
from cloudflare.assess_import import ARCHIVE_FIELDS, json_text, ranking_weeks, read_json
from tournament_snapshot import expand_tournament_snapshot
from utils import expand_itf_rankings_cache

ARCHIVE_PREFIX = "ranking-assets:wta_singles:"


def ranking_archive_reference(week: str, checksum: str) -> str:
    return f"{ARCHIVE_PREFIX}{week}:{checksum}"


def write_immutable(path: Path, body: bytes) -> bool:
    """Publish a complete file atomically, never replacing different bytes at an existing path."""
    path.parent.mkdir(parents=True, exist_ok=True)
    if path.exists():
        if path.read_bytes() != body:
            raise ValueError(f"Immutable ranking artifact differs: {path.name}")
        return False
    temporary = None
    try:
        with tempfile.NamedTemporaryFile(dir=path.parent, delete=False) as handle:
            temporary = Path(handle.name)
            handle.write(body)
        try:
            os.link(temporary, path)
        except FileExistsError:
            if path.read_bytes() != body:
                raise ValueError(f"Immutable ranking artifact differs: {path.name}") from None
        return True
    finally:
        if temporary is not None:
            temporary.unlink(missing_ok=True)


def _raw_weeks(data_dir: Path, sources: dict):
    for filename in RANKING_FILENAMES:
        with (data_dir / filename).open(encoding="utf-8-sig", newline="") as handle:
            reader = csv.DictReader(handle)
            if reader.fieldnames != ["week_date", *ARCHIVE_FIELDS]:
                raise ValueError(f"Unexpected ranking source fields: {filename}")
            sources[filename] = {"fields": reader.fieldnames, "weeks": []}
            week, rows = None, []
            for row in reader:
                if None in row or any(value is None for value in row.values()):
                    raise ValueError(f"Malformed ranking CSV row: {filename}")
                if week is not None and row["week_date"] != week:
                    sources[filename]["weeks"].append(week)
                    yield filename, week, rows
                    rows = []
                week = row["week_date"]
                rows.append(row)
            if rows:
                sources[filename]["weeks"].append(week)
                yield filename, week, rows


def _requested_dates(data_dir: Path, stamp: datetime) -> tuple[set[str], dict]:
    today = stamp.astimezone(ZoneInfo("Europe/Madrid")).date()
    monday = today - timedelta(days=today.weekday())
    required = set()
    for metadata in expand_tournament_snapshot(read_json(data_dir / "tournament_snapshot.json")).values():
        start = date.fromisoformat(metadata["startDate"])
        start -= timedelta(days=start.weekday())
        required.update(min(start - timedelta(weeks=offset), monday).isoformat() for offset in (4, 3))
    publication = read_json(data_dir / "wta_ranking_refresh_status.json")
    for field in ("requested_date", "previous_date"):
        if value := publication.get(field):
            parsed = date.fromisoformat(value)
            if parsed.isoformat() != value:
                raise ValueError(f"Invalid WTA publication date: {value}")
            required.add(value)
    return required, publication


def _utc_instant(value) -> str | None:
    if value in (None, ""):
        return None
    parsed = datetime.fromisoformat(value)
    if parsed.tzinfo is None or parsed.utcoffset() is None:
        raise ValueError("WTA publication checks must contain a real timezone-aware instant.")
    return parsed.astimezone(UTC).isoformat()


def prepare_rankings(data_dir: Path, identities: PlayerIdentityIndex, output_dir: Path,
                     stamp: str, recent_weeks: int = 8) -> dict:
    if recent_weeks <= 0:
        raise ValueError("The recent ranking window must be positive.")
    prepared = datetime.fromisoformat(stamp)
    if prepared.tzinfo is None or prepared.utcoffset() is None:
        raise ValueError("The ranking import timestamp must be timezone-aware.")
    required, publication = _requested_dates(data_dir, prepared)
    sources, index, counts, warnings = {}, [], Counter(), []
    raw_iterator = _raw_weeks(data_dir, sources)
    for (week, rows), (filename, raw_week, raw_rows) in zip(
        ranking_weeks(data_dir, identities), raw_iterator, strict=True,
    ):
        if week != raw_week or len(rows) != len(raw_rows):
            raise ValueError("Typed and original ranking streams disagree.")
        payload = {"schema_version": 1, "series": "wta_singles", "week_date": week,
                   "fields": ARCHIVE_FIELDS, "rows": [row[:6] for row in rows]}
        overrides = {}
        for position, (row, raw) in enumerate(zip(rows, raw_rows, strict=True)):
            if row[0] != raw["id"] or row[3:6] != [raw["player"], raw["country"], raw["dob"]]:
                raise ValueError("Typed and original ranking identities disagree.")
            changed = {field: raw[field] for field, typed in (("rank", row[1]), ("points", row[2]))
                       if raw[field] != ("" if typed is None else str(typed))}
            if changed:
                overrides[str(position)] = changed
            counts["missing_points"] += row[2] is None
        if overrides:
            payload["raw_overrides"] = overrides
        body = json_text(payload).encode("utf-8")
        digest = hashlib.sha256(body).hexdigest()
        relative = f"rankings/{week}-{digest}.json"
        write_immutable(output_dir / relative, body)
        index.append({"series": "wta_singles", "week_date": week, "path": relative, "sha256": digest,
                      "bytes": len(body), "rows": len(rows), "source_file": filename})
        counts["wta_ranking_rows"] += len(rows)
        counts["raw_override_rows"] += len(overrides)
    dates = [item["week_date"] for item in index]
    working = set(dates[-recent_weeks:])
    selected_dates = {}
    for requested in sorted(required):
        if requested in dates:
            selected = requested
        else:
            position = bisect_right(dates, requested) - 1
            selected = dates[position] if position >= 0 else None
            warnings.append(f"No published ranking at {requested}; retained preceding week {selected}.")
        selected_dates[requested] = selected
        if selected:
            working.add(selected)
    weeks, rankings = [], []
    checked_at = _utc_instant(publication.get("last_checked_at"))
    for item in index:
        week = item["week_date"]
        status = "archived"
        if week == publication.get("requested_date") and publication.get("status") in {
            "confirmed_changed", "confirmed_frozen",
        }:
            status = publication["status"]
        weeks.append({
            "series": "wta_singles", "week_date": week, "status": status, "row_count": item["rows"],
            "content_hash": item["sha256"], "archive_path": ranking_archive_reference(week, item["sha256"]),
            "checked_at": checked_at if week == publication.get("requested_date") else None,
        })
    if publication.get("requested_date") not in dates:
        warnings.append("The requested WTA publication week has no source rows; no accepted publication was invented.")
    counts["wta_ranking_weeks"] = len(index)
    counts["wta_working_weeks"] = 0
    counts["wta_working_rows"] = 0
    counts["wta_reference_weeks"] = len(working)
    itf = expand_itf_rankings_cache(read_json(data_dir / "itf_rankings_cache.json"))
    for week, rows in itf.items():
        if date.fromisoformat(week).isoformat() != week:
            raise ValueError(f"Invalid ITF ranking date: {week}")
        weeks.append({"series": "itf_singles", "week_date": week, "status": "imported", "row_count": len(rows)})
        resolved = set()
        for position, row in enumerate(rows):
            player = identities.resolve("itf", name=row.get("Player") or row.get("Key"))
            if player and player.player_key in resolved:
                raise ValueError(f"Repeated canonical ITF ranking identity: {week}, {player.player_key}")
            if player:
                resolved.add(player.player_key)
            label = str(row.get("Rank") or "")
            rankings.append({
                "series": "itf_singles", "week_date": week, "row_key": f"row:{position}",
                "player_key": player.player_key if player else None,
                "source_player_id": player.itf_id or None if player else None,
                "rank": int(label) if label.isdigit() and int(label) > 0 else None,
                "rank_label": label, "points": None, "name": row.get("Player") or "",
                "country": row.get("Country") or "", "payload_json": json_text(row),
            })
            counts["unresolved_itf_ranking_rows"] += player is None
        counts["itf_ranking_rows"] += len(rows)
    counts["itf_ranking_weeks"] = len(itf)
    archive = {"schema_version": 1, "series": "wta_singles", "archives": index,
               "working_week_dates": sorted(working), "requested_week_selection": selected_dates,
               "csv_sources": sources}
    write_immutable(output_dir / "ranking-index.json", json_text(archive).encode("utf-8"))
    return {"tables": {"wtarg_ranking_weeks": weeks, "wtarg_rankings": rankings}, "archive_index": index,
            "csv_sources": sources, "counts": dict(counts), "warnings": warnings,
            "working_week_dates": sorted(working), "requested_week_selection": selected_dates}
