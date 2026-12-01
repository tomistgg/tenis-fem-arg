"""Private durable recovery of verified singles profile observations, never refreshed dates."""

from __future__ import annotations

import json
import math
import re
from datetime import date
from pathlib import Path
from urllib.parse import urlsplit

from cloudflare.collector_client import CollectorError, LeaseLost
from run_state import _atomic_json

FIELDS = {"name", "country", "wtn", "source", "profile_url", "retrieved_at", "source_key", "observed_on",
          "no_wtn_checked_at", "last_profile_url"}
OBSERVATION_FIELDS = ("wtn", "source", "source_key", "profile_url", "retrieved_at", "observed_on")


def _valid_value(value) -> bool:
    try:
        return not isinstance(value, bool) and math.isfinite(float(value)) and 0 < float(value) <= 40
    except (TypeError, ValueError):
        return False


def _priority(record: dict) -> tuple[str, bool]:
    return (str(record.get("observed_on") or ("" if record.get("source") == "entry_list"
                                             else record.get("retrieved_at")) or ""),
            record.get("source") == "profile")


def validate_observations(values: dict, *, max_records: int = 100000) -> dict:
    if not isinstance(values, dict) or len(values) > max_records:
        raise ValueError("Invalid private singles WTN checkpoint.")
    for player_id, observation in values.items():
        if (not isinstance(player_id, str) or not player_id.isdigit() or not player_id.startswith("800")
                or not isinstance(observation, dict) or set(observation) - FIELDS):
            raise ValueError("Invalid singles WTN checkpoint identity or fields.")
        negative = observation.get("no_wtn_checked_at")
        url = observation.get("last_profile_url") if negative else observation.get("profile_url")
        parsed = urlsplit(url) if isinstance(url, str) else None
        if (not parsed or parsed.scheme != "https"
                or parsed.hostname not in {"www.itftennis.com", "www.world.tennis", "world.tennis"}
                or parsed.username or parsed.password or parsed.query or parsed.fragment or len(url) > 500
                or not re.fullmatch(fr"/en/players/[a-z0-9-]+/{player_id}/[a-z]{{2,3}}/(?:wt/s/overview|jt/s)/?",
                                    parsed.path, re.IGNORECASE)):
            raise ValueError("A verified singles WTN checkpoint has an invalid profile link.")
        if negative:
            if not isinstance(negative, str):
                raise ValueError("A negative singles WTN check has an invalid date.")
            date.fromisoformat(negative)
            if observation.get("wtn") not in (None, "") and not _valid_value(observation["wtn"]):
                raise ValueError("A negative singles WTN check contains an invalid retained observation.")
        else:
            value = observation.get("wtn")
            if observation.get("source") != "profile" or not _valid_value(value):
                raise ValueError("A verified singles WTN checkpoint has an invalid profile observation.")
            date.fromisoformat(str(observation.get("observed_on") or observation.get("retrieved_at"))[:10])
    return values


def observation_date(observation: dict) -> str:
    return str(observation.get("no_wtn_checked_at") or observation.get("observed_on")
               or observation.get("retrieved_at") or "")[:10]


def merge_observations(*groups: dict) -> dict:
    result = {}
    for group in groups:
        for player_id, observation in validate_observations(group).items():
            previous = result.get(player_id, {})
            merged = dict(previous)
            for field in ("name", "country"):
                if observation.get(field):
                    merged[field] = observation[field]
            if _valid_value(observation.get("wtn")) and (
                not _valid_value(previous.get("wtn")) or _priority(observation) >= _priority(previous)
            ):
                for field in OBSERVATION_FIELDS:
                    merged.pop(field, None)
                merged.update({field: observation[field] for field in OBSERVATION_FIELDS if field in observation})
            if observation.get("no_wtn_checked_at") and (
                observation["no_wtn_checked_at"] >= previous.get("no_wtn_checked_at", "")
            ):
                merged["no_wtn_checked_at"] = observation["no_wtn_checked_at"]
                merged["last_profile_url"] = observation["last_profile_url"]
            elif observation.get("source") == "profile" and (
                str(observation.get("observed_on") or observation.get("retrieved_at") or "")[:10]
                >= previous.get("no_wtn_checked_at", "")
            ):
                merged.pop("no_wtn_checked_at", None)
                merged["last_profile_url"] = observation["profile_url"]
            result[player_id] = merged
    return result


def load_pending(path: Path) -> dict:
    if not path.exists():
        return {}
    if path.stat().st_size > 1_800_000:
        raise ValueError("Private WTN recovery exceeds its size limit.")
    data = json.loads(path.read_text(encoding="utf-8-sig"))
    if not isinstance(data, dict):
        raise ValueError("Private WTN recovery must be an object.")
    return validate_observations(data.get("pending_wtn_observations", {}), max_records=5000)


def save_pending(path: Path, values: dict) -> None:
    _atomic_json(path, {"schemaVersion": 1,
                        "pending_wtn_observations": validate_observations(values, max_records=5000)})


def upload_pending(client, path: Path) -> dict:
    pending = load_pending(path)
    failure = None
    # Keep each observation independently recoverable if a later request fails.
    for player_id, observation in sorted(pending.items(), key=lambda item: observation_date(item[1]), reverse=True):
        try:
            client.call("POST", "/wtn", {"observations": [{"playerId": player_id, "observation": observation}]})
        except CollectorError as error:
            failure = error
            if isinstance(error, LeaseLost) or error.status is None or error.status >= 429:
                break
            continue
        pending.pop(player_id)
        save_pending(path, pending)
    if failure:
        raise failure
    return pending
