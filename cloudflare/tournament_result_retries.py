"""Track individual result gaps in the private collector checkpoint."""

import json
import os
import re
from datetime import date
from pathlib import Path

from run_state import _atomic_json

RETRIES_ENV = "WTARG_TOURNAMENT_RESULT_RETRIES_PATH"
RETRIES_FILENAME = "tournament-result-retries.json"
RETRIES_CHECKPOINT_KEY = "pendingTournamentResults"

_FIELDS = {
    "itf": ("startDate", "endDate", "tournamentName", "hostNation", "category", "surfaceDesc", "indoorOrOutDoor",
            "tournamentId"),
    "wta": ("startDate", "endDate", "title", "country", "level", "surface", "inOutdoor"),
}
_KEYS = {"itf": re.compile(r"w-itf-[a-z]{3}-[0-9]{4}-[0-9]{1,6}"), "wta": re.compile(r"[1-9][0-9]{0,14}/[0-9]{4}")}


def validate_result_retries(retries):
    if not isinstance(retries, dict) or set(retries) - _FIELDS.keys():
        raise ValueError("Invalid pending tournament results.")
    for circuit, events in retries.items():
        if not isinstance(events, dict) or len(events) > 500:
            raise ValueError("Pending tournament results exceed their checkpoint limit.")
        for key, event in events.items():
            if not isinstance(key, str) or not _KEYS[circuit].fullmatch(key) or not isinstance(event, dict):
                raise ValueError("Invalid tournament identity in pending results.")
            if set(event) != set(_FIELDS[circuit]) or any(
                not isinstance(value, str) or len(value) > 512 for value in event.values()
            ):
                raise ValueError("Invalid tournament metadata in pending results.")
            date.fromisoformat(event["startDate"][:10])
            tournament_id = event.get("tournamentId")
            if tournament_id and not re.fullmatch(r"[1-9][0-9]{0,14}", tournament_id):
                raise ValueError("Invalid ITF tournament ID in pending results.")
    return retries


def load_result_retries(path=None):
    path = path or os.environ.get(RETRIES_ENV)
    if not path:
        return {}
    return validate_result_retries(json.loads(Path(path).read_text(encoding="utf-8")))


def defer_tournament_result(circuit, key, event) -> bool:
    path = os.environ.get(RETRIES_ENV)
    if not path:
        return False
    retries = load_result_retries(path)
    saved = retries.setdefault(circuit, {})
    record = {field: str(event.get(field) or "") for field in _FIELDS[circuit]}
    if circuit == "itf" and not record["tournamentId"]:
        record["tournamentId"] = saved.get(key, {}).get("tournamentId", "")
    if record != saved.get(key):
        saved[key] = record
        _atomic_json(Path(path), validate_result_retries(retries))
    return True


def resolve_tournament_result(circuit, key) -> None:
    path = os.environ.get(RETRIES_ENV)
    if not path:
        return
    retries = load_result_retries(path)
    events = retries.get(circuit)
    if events and key in events:
        del events[key]
        if not events:
            del retries[circuit]
        _atomic_json(Path(path), retries)
