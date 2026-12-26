"""Keep a rolling singles history for entry-list inference, independent of the scoring ledger."""

import gzip
import json
from datetime import date, timedelta
from pathlib import Path

from cloudflare.ranking_assets import ENTRY_SPECIAL_HISTORY
from runtime_paths import PROJECT_ROOT

SEED = PROJECT_ROOT / "cloudflare/entry-special-history.seed.json.gz"


def history_start(through: date) -> date:
    """Use calendar years, including the leap day when it falls inside the window."""
    if through.month == 2 and through.day == 29:
        return date(through.year - 2, 2, 28)
    return through.replace(year=through.year - 2)


def merge_history(previous: dict, current: dict) -> dict:
    """Replace overlapping editions from the latest verified ledger and retain older singles."""
    start = date.fromisoformat(current["coverage"]["from"])
    through = date.fromisoformat(current["coverage"]["verifiedThrough"])
    prior = previous["coverage"]
    if start > through or date.fromisoformat(prior["verifiedThrough"]) + timedelta(days=1) < start:
        raise ValueError("The Special Ranking archive has a coverage gap.")
    first = max(history_start(through), date.fromisoformat(prior["from"])).isoformat()
    last = through.isoformat()
    history = {"coverage": {"from": first, "verifiedThrough": last}, "events": [], "players": [], "matches": []}
    player_numbers = {}

    def player_number(player):
        # A player can acquire a WTA link after their first ITF results were archived.
        ids = [(source, value) for source in ("wtaIds", "itfIds") for value in player.get(source, ())]
        existing = {player_numbers[key] for key in ids if key in player_numbers}
        if len(existing) > 1:
            raise ValueError("Conflicting player links in the Special Ranking archive.")
        if existing:
            number = existing.pop()
        else:
            number = len(history["players"])
            history["players"].append({"wtaIds": [], "itfIds": []})
        for source, value in ids:
            if (source, value) not in player_numbers:
                history["players"][number][source].append(value)
                player_numbers[source, value] = number
        return number

    for snapshot in (current, previous):
        events = {}
        players = {}
        for event_no, draw, played, rnd, winner, loser, walkover in snapshot["matches"]:
            if walkover or not first <= played <= last:
                continue
            event = snapshot["events"][event_no]
            if snapshot is previous and event["end"] >= start.isoformat():
                continue
            if event_no not in events:
                events[event_no] = len(history["events"])
                history["events"].append({key: event[key] for key in ("key", "type", "category", "end")})
            for side in (winner, loser):
                if side not in players:
                    players[side] = player_number(snapshot["players"][side])
            history["matches"].append([events[event_no], draw, played, rnd, players[winner], players[loser], False])
    return history


def special_ranking_history(work: Path, current: dict) -> tuple[dict, bytes]:
    saved = work / ENTRY_SPECIAL_HISTORY
    raw = (saved if saved.exists() else SEED).read_bytes()
    history = merge_history(json.loads(gzip.decompress(raw)), current)
    packed = gzip.compress(json.dumps(history, separators=(",", ":"), sort_keys=True).encode(), mtime=0)
    return history, packed
