"""Normalize frozen WTARG operational inputs without fetching or writing source data."""

from __future__ import annotations

import hashlib
import json
import math
import re
from collections import Counter, defaultdict
from collections.abc import Callable
from datetime import date
from pathlib import Path

from canonical_data import PlayerIdentityIndex
from draws import _draw_is_complete
from main_draw_wtn import _roster
from utils import expand_draws_store_cache, expand_entry_lists_cache, expand_tstrength_cache


def _json(value: object) -> str:
    text = json.dumps(value, ensure_ascii=False, separators=(",", ":"), sort_keys=True, allow_nan=False)
    if len(text.encode("utf-8")) > 1_900_000:
        raise ValueError("Operational record exceeds the shared payload guard.")
    return text


def _digest(value: object) -> str:
    return hashlib.sha256(_json(value).encode("utf-8")).hexdigest()


def _date(value: object) -> str | None:
    if value in (None, ""):
        return None
    text = str(value)[:10]
    if date.fromisoformat(text).isoformat() != text:
        raise ValueError(f"Invalid observation date: {value!r}")
    return text


def _number(value: object, *, wtn: bool = False) -> float | None:
    if value in (None, "", "-"):
        return None
    number = float(value)
    if not math.isfinite(number) or (wtn and not 0 < number <= 40):
        raise ValueError(f"Invalid {'WTN' if wtn else 'metric'} value: {value!r}")
    return number


def _source(raw_key: str) -> str:
    return "itf" if raw_key.lower().startswith("w-itf-") else "wta"


def _person_name(row: dict) -> str:
    name = str(row.get("name") or "").strip()
    if "," in name:
        family, given = name.split(",", 1)
        return f"{given.strip()} {family.strip()}"
    return name


def _draw_identity(code: str, draw: dict) -> tuple[str, int]:
    match = re.fullmatch(r"(MDS|QS|MDD|QD)(?:[_:#-](?:W(?:EEK)?)?(\d+))?", code.upper())
    if not match:
        raise ValueError(f"Unknown draw identity: {code}")
    week = int(draw.get("week_number", draw.get("weekNumber", match[2] or 0)))
    if week < 0:
        raise ValueError("Draw week offset cannot be negative.")
    return match[1], week


class _Import:
    def __init__(self, directory: Path, identities: PlayerIdentityIndex,
                 event_key: Callable[[str, dict | None], str], stamp: str):
        self.directory, self.identities, self.event_key, self.stamp = directory, identities, event_key, stamp
        self.tables = defaultdict(list)
        self.counts = Counter()
        self.warnings = []
        self.evidence = {}

    def read(self, filename: str):
        return json.loads((self.directory / filename).read_text(encoding="utf-8-sig"))

    def state(self, source: str, scope: str, payload: dict, **columns):
        self.tables["wtarg_source_state"].append({
            "source": f"wtarg:{source}", "scope": scope, "payload_json": _json(payload), **columns,
        })

    def player(self, source: str, row: dict):
        identifier = str(row.get("itf_id") or row.get("player_id") or row.get("wta_id") or "").strip()
        provider = "itf" if row.get("itf_id") else source
        record = self.identities.resolve(provider, player_id=identifier, name=_person_name(row))
        return (record.player_key if record else None), identifier or None, record

    def observation(self, row: dict, *, legacy_counter: str | None = None) -> tuple[float | None, str | None]:
        value = _number(row.get("wtn"), wtn=True)
        observed = _date(row.get("observed_on"))
        if value is not None and observed is None:
            if row.get("source") == "profile" and row.get("retrieved_at"):
                observed = _date(row["retrieved_at"])
                if legacy_counter:
                    self.counts[legacy_counter] += 1
            else:
                self.counts["undated_wtn_values_retained_in_payload"] += 1
                value = None
        return value, observed

    def entries(self):
        entries = expand_entry_lists_cache(self.read("entry_lists_cache.json"))
        acceptance = self.read("itf_acceptance_state.json")
        seen = self.read("itf_wtn_entry_lists_seen.json")
        cache = self.read("cache_state.json")
        entry_meta = cache.get("entries", {}).get("entry_lists_cache.json", {})
        for raw_key, data in acceptance.items():
            self.state("acceptance", raw_key, data, last_checked_at=data.get("last_fetched_date"),
                       last_success_at=data.get("last_changed_date"))
        for raw_key, data in seen.items():
            self.state("wtn_publication", raw_key, data, first_seen_at=data.get("first_seen"),
                       publication_date=_date(data.get("observed_on")),
                       wtn_observed_on=_date(data.get("observed_on")), wtn_consumed_at=data.get("first_seen"))
        for raw_key, players in entries.items():
            edition = self.event_key(raw_key, None)
            store_key = raw_key.lower() if raw_key.lower().startswith("w-itf-") else raw_key
            state, publication = acceptance.get(store_key, {}), seen.get(raw_key, {})
            meta = entry_meta.get(raw_key, {})
            sections = {row.get("type", "UNKNOWN") for row in players}
            complete = bool(meta.get("is_complete") or sections and sections <= set(meta.get("complete_sections", [])))
            has_arg = any(str(row.get("country") or "").upper() == "ARG"
                          and row.get("type") in {"MAIN", "QUAL", "ALT"} for row in players)
            published_draw = bool(state.get("main_draw_available_date") or state.get("qualifying_draw_available_date"))
            # ITF deliberately ignores stale draw markers on a non-empty confirmed no-ARG list.
            draw_closed = published_draw and (_source(raw_key) == "wta" or not players or has_arg)
            self.tables["wtarg_entry_lists"].append({
                "list_key": raw_key, "version": 1, "tournament_key": edition, "source": _source(raw_key),
                "publication_date": _date(publication.get("observed_on")),
                "first_seen_at": publication.get("first_seen"),
                "wtn_observed_on": _date(publication.get("observed_on")),
                "wtn_consumed_at": publication.get("first_seen"),
                "last_am_attempt_on": state.get("last_fetched_date"),
                "last_pm_attempt_on": state.get("last_fetched_midday_date") or state.get("last_fetched_evening_date"),
                "last_checked_at": state.get("last_fetched_date"), "is_complete": int(complete),
                "is_open": int(not (state.get("argless_entry_list_removed_date") or draw_closed)),
                "payload_json": _json({"acceptance": state, "publication": publication, "cache": meta,
                                       "completeness": "verified" if complete else "legacy coverage unknown"}),
            })
            self.counts["entry_editions"] += 1
            for position, row in enumerate(players):
                if not str(row.get("name") or "").strip():
                    raise ValueError(f"Entry row has no observed name: {raw_key} row {position}")
                player, identifier, _ = self.player(_source(raw_key), row)
                label = str(row.get("rank") or "")
                rank = int(label) if label.isdecimal() and int(label) > 0 else None
                section = row.get("type") if row.get("type") in {"MAIN", "QUAL", "ALT"} else "UNKNOWN"
                self.tables["wtarg_entries"].append({
                    "list_key": raw_key, "list_version": 1, "row_key": f"row:{position}", "list_type": section,
                    "player_key": player, "source_player_id": identifier, "name": row["name"],
                    "country": row.get("country", ""), "position_label": str(row.get("pos") or ""),
                    "entry_rank": rank, "rank_label": label, "priority_label": str(row.get("priority") or ""),
                    "payload_json": _json(row),
                })
                self.counts["entry_rows"] += 1
                self.counts["unresolved_entry_rows"] += player is None
        self.counts["entry_editions_without_coverage_evidence"] = sum(
            not row["is_complete"] for row in self.tables["wtarg_entry_lists"]
        )
        for raw_key, history in self.read("entry_withdrawals.json").items():
            edition = self.event_key(raw_key, None)
            self.state("withdrawal_header", raw_key,
                       {key: value for key, value in history.items() if key not in {"last_seen", "withdrawals"}})
            for action, records in (("withdrawn", enumerate(history.get("withdrawals", []))),
                                    ("baseline", history.get("last_seen", {}).items())):
                for source_row, row in records:
                    player, identifier, _ = self.player(_source(raw_key), row)
                    self.tables["wtarg_entry_changes"].append({
                        "change_key": _digest([raw_key, action, source_row, row]), "tournament_key": edition,
                        "list_key": raw_key, "source": _source(raw_key), "action": action,
                        "list_type": row.get("type") if row.get("type") in {"MAIN", "QUAL", "ALT"} else "UNKNOWN",
                        "player_key": player, "source_player_id": identifier, "name": row.get("name", ""),
                        "provider_date": _date(row.get("date")), "detected_at": None,
                        "payload_json": _json({"source_row_key": source_row, "row": row}),
                    })
                    self.counts["withdrawal_records" if action == "withdrawn" else "withdrawal_baselines"] += 1
        for filename, meta in cache.get("files", {}).items():
            self.state("legacy_cache_file", filename, meta, last_checked_at=meta.get("lastAttemptAt"),
                       last_success_at=meta.get("fetchedAt"))
        for filename, records in cache.get("entries", {}).items():
            for raw_key, meta in records.items():
                self.state(f"legacy_cache_entry:{filename}", raw_key, meta,
                           last_success_at=meta.get("fetchedAt"))

    def wtn(self):
        self.profiles = self.read("itf_wtn_cache.json")
        for identifier, row in self.profiles.items():
            player = self.identities.by_itf_id.get(identifier)
            value, observed = self.observation(row, legacy_counter="legacy_profile_dates_normalized")
            latest = {key: child for key, child in row.items()
                      if key not in {"main_draw_observations", "entry_lists_checked"}}
            self.tables["wtarg_player_wtn"].append({
                "source": "itf", "source_player_id": identifier, "player_key": player.player_key if player else None,
                "value": value, "observed_on": observed, "observation_source": row.get("source") or "import",
                "source_url": row.get("profile_url") or row.get("last_profile_url"),
                "checked_at": row.get("checked_at") or row.get("no_wtn_checked_at") or row.get("retrieved_at"),
                "payload_json": _json(latest),
            })
            self.counts["wtn_records"] += 1
            self.counts["source_only_wtn_records"] += player is None
            self.counts["negative_wtn_observations"] += bool(row.get("no_wtn_checked_at"))
            for raw_key, observation in row.get("main_draw_observations", {}).items():
                normalized, observed_on = self.observation(
                    observation, legacy_counter="legacy_nested_profile_dates_normalized",
                )
                self.state("main_draw_observation", _json([raw_key, identifier]),
                           {"event_key": raw_key, "source_player_id": identifier, "observation": observation,
                            "normalized_value": normalized, "normalized_observed_on": observed_on})
                self.counts["nested_wtn_observations"] += 1
            if row.get("entry_lists_checked"):
                self.state("profile_entry_checks", identifier, row["entry_lists_checked"])

    def draws(self):
        versions = Counter()
        cache = self.read("cache_state.json").get("entries", {}).get("draws_store_cache.json", {})
        for filename in ("wtn_singles_draw_history.json", "draws_store_cache.json"):
            history = filename == "wtn_singles_draw_history.json"
            payload = self.read(filename)
            # The existing compact decoder expects meta/draws and drops flat legacy draws otherwise.
            prepared = {
                key: value if "meta" in value else {
                    "meta": {field: item for field, item in value.items() if field != "draws"},
                    "draws": value.get("draws", {}),
                } for key, value in payload.items()
            }
            for raw_key, event in expand_draws_store_cache(prepared).items():
                meta = event.get("meta") or {key: value for key, value in event.items() if key != "draws"}
                edition = self.event_key(raw_key, meta)
                for raw_code, draw in event.get("draws", {}).items():
                    code, week = _draw_identity(raw_code, draw)
                    if history and code not in {"MDS", "QS"}:
                        raise ValueError("Singles eligibility history contains a doubles draw.")
                    identity = (edition, code, week)
                    versions[identity] += 1
                    roster = dict(draw)
                    if not roster.get("draw_size"):
                        roster["draw_size"] = max(
                            (int(row.get("pos") or 0) for row in draw.get("players", [])), default=0,
                        )
                    roster_hash = _roster(roster)[2] if code in {"MDS", "QS"} else _digest(roster.get("players", []))
                    finished = not history and _draw_is_complete(draw, is_qualifying=code in {"QS", "QD"})
                    self.tables["wtarg_draws"].append({
                        "tournament_key": edition, "draw_code": code, "week_number": week,
                        "version": versions[identity],
                        "status": "pending" if history else "complete" if finished else "active",
                        "roster_hash": roster_hash, "is_complete": int(finished),
                        "payload_json": _json({"source_file": filename, "meta": meta, "draw": draw,
                                               "role": "eligibility_roster" if history else "active_bracket"}),
                        "fetched_at": meta.get("fetchedAt") or cache.get(raw_key, {}).get("fetchedAt"),
                    })
                    self.counts["history_draws" if history else "active_draws"] += 1
                    if code not in {"MDS", "QS"}:
                        continue
                    for position, row in enumerate(draw.get("players", [])):
                        player, identifier, canonical = self.player(_source(raw_key), row)
                        itf_id = identifier if row.get("itf_id") or _source(raw_key) == "itf" else None
                        itf_id = itf_id or (canonical.itf_id if canonical else None)
                        observations = self.profiles.get(itf_id or "", {}).get("main_draw_observations", {})
                        observation = observations.get(raw_key, {})
                        observed_week = int(observation.get("week_number", observation.get("weekNumber", 0)))
                        if observed_week != week:
                            observation = {}
                        value, observed = self.observation(observation)
                        # Display values without dated event evidence are retained, never renewed.
                        status = "observed" if value is not None and observed else "unresolved"
                        if _person_name(row).casefold() in {"", "q", "qualifier", "tbd", "bye"}:
                            status = "qualifier"
                            value, observed = None, None
                        row_key = f"slot:{row.get('pos') or position}"
                        evidence_key = (*identity, roster_hash, row_key)
                        evidence = {"source_file": filename, "player": row, "event_observation": observation}
                        if evidence_key in self.evidence:
                            target = self.evidence[evidence_key]
                            payload = json.loads(target["payload_json"])
                            payload["evidence"].append(evidence)
                            target["payload_json"] = _json(payload)
                            continue
                        target = {
                            "tournament_key": edition, "draw_code": code, "week_number": week,
                            "roster_hash": roster_hash, "row_key": row_key, "player_key": player,
                            "source_player_id": itf_id or identifier, "name": str(row.get("name") or ""),
                            "value": value, "observed_on": observed,
                            "observation_source": observation.get("source") or "legacy_draw_display",
                            "status": status, "payload_json": _json({"evidence": [evidence]}),
                        }
                        self.evidence[evidence_key] = target
                        self.tables["wtarg_draw_wtn"].append(target)

    def metrics(self):
        for raw_key, row in self.read("main_draw_wtn_gm.json").items():
            edition = self.event_key(raw_key.removesuffix("#qualifying"), row)
            code, week = _draw_identity(row.get("draw") or "MDS", row)
            if code not in {"MDS", "QS"}:
                raise ValueError("WTN GM cannot concern a doubles draw.")
            expected = int(row.get("playerCount") or 0) + int(row.get("unfilledPositions") or 0)
            covered = int(row.get("wtnPlayerCount") or 0)
            complete = row.get("status") == "complete"
            value = _number(row.get("wtn_gm"), wtn=complete)
            if complete and (not value or not expected or covered != expected or not row.get("rosterHash")):
                raise ValueError(f"Complete WTN GM lacks full roster coverage: {raw_key}")
            if covered > expected:
                raise ValueError(f"WTN GM coverage exceeds its roster: {raw_key}")
            self.tables["wtarg_tournament_metrics"].append({
                "tournament_key": edition, "draw_code": code, "week_number": week, "metric": "wtn_gm", "version": 1,
                "status": "complete" if complete else "pending", "value": value, "expected_count": expected,
                "covered_count": covered, "frozen": int(complete), "roster_hash": row.get("rosterHash"),
                "formula_version": "legacy_wtn_gm_v1", "computed_at": row.get("observedOn"), "payload_json": _json(row),
            })
            self.counts["complete_wtn_gm" if complete else "pending_wtn_gm"] += 1
            if not complete:
                self.tables["wtarg_jobs"].append({
                    "job_key": f"wtarg:wtn_gm:{_digest([raw_key, code, week])}", "source": _source(raw_key),
                    "kind": "wtn_gm", "scope": raw_key, "tournament_key": edition, "discipline": "S",
                    "draw_code": code, "status": "waiting", "payload_json": _json({"legacy_metric": row}),
                })
        strength_versions = Counter()
        for row in expand_tstrength_cache(self.read("tstrength_cache.json"), include_history=True):
            raw_id = str(row.get("id") or "")
            year = row.get("year") or str(row.get("startDate", ""))[:4]
            raw_key = raw_id if raw_id.startswith("w-itf-") else f"wta:{raw_id}:{year}"
            edition = self.event_key(raw_key, {**row, "source": _source(raw_key), "tournamentId": raw_id})
            code = "QS" if row.get("draw") in {"Q", "QS", "QUAL"} else "MDS"
            identity = (edition, code)
            previous_version = strength_versions[identity]
            version = int(row.get("metricVersion") or previous_version + 1)
            if version <= previous_version:
                raise ValueError(f"Tournament Strength metric versions are not increasing: {identity}")
            strength_versions[identity] = version
            ranks = row.get("rankings") or []
            expected = int(row.get("playerCount") or len(ranks))
            complete = bool(row.get("participantsLocked") and ranks and len(ranks) == expected)
            formula = "verified_rank_strength_v1" if row.get("verifiedRoster") else "legacy_rank_strength_v1"
            self.tables["wtarg_tournament_metrics"].append({
                "tournament_key": edition, "draw_code": code, "week_number": 0, "metric": "ranking_strength",
                "version": version, "status": "complete" if complete else "pending",
                "value": _number(row.get("gm")), "expected_count": max(expected, len(ranks)),
                "covered_count": len(ranks), "frozen": int(complete),
                "formula_version": formula,
                "payload_json": _json(row),
            })
            self.counts["ranking_strength_metrics"] += 1
        for filename in ("draw_fetch_errors.json", "itf_blocked_responses.json", "main_draw_wtn_errors.json"):
            payload = self.read(filename)
            records = payload.items() if isinstance(payload, dict) else enumerate(payload)
            for key, row in records:
                self.state(f"legacy_diagnostic:{filename}", str(key), {"record": row})


def normalize_operational(data_dir: Path, identities: PlayerIdentityIndex,
                          event_key: Callable[[str, dict | None], str], stamp: str) -> dict:
    """Return deterministic schema rows plus reconciliation counts for a frozen input tree."""
    importer = _Import(data_dir, identities, event_key, stamp)
    importer.entries()
    importer.wtn()
    importer.draws()
    importer.metrics()
    if importer.counts["entry_editions_without_coverage_evidence"]:
        importer.warnings.append("Legacy entry lists retain unknown coverage; their absence cannot prove withdrawals.")
    return {"tables": dict(importer.tables), "counts": dict(importer.counts), "warnings": importer.warnings}
