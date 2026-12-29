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
        return date(through.year - 3, 2, 28)
    return through.replace(year=through.year - 3)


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
    prior_events = {}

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

    def remember(player, event):
        # Keep one event per player outside the rolling window to date a break crossing its edge.
        if player not in prior_events or event["end"] > prior_events[player]["end"]:
            prior_events[player] = event

    # A verified link can join two single-provider records in a newer snapshot.
    # Register linked profiles first so neither half gets its own player number.
    for snapshot in (current, previous):
        for player in snapshot["players"]:
            if player.get("itfIds") and player.get("wtaIds"):
                player_number(player)

    for snapshot in (current, previous):
        events = {}
        players = [player_number(player) for player in snapshot["players"]]
        for event_no, side in snapshot.get("prior", ()):
            event = snapshot["events"][event_no]
            if event["end"] < first:
                remember(players[side], event)
        for event_no, draw, played, rnd, winner, loser, walkover in snapshot["matches"]:
            if walkover or played > last:
                continue
            event = snapshot["events"][event_no]
            if snapshot is previous and event["end"] >= start.isoformat():
                continue
            if players[winner] == players[loser]:
                raise ValueError("A Special Ranking match has the same player on both sides.")
            if event["end"] < first:
                remember(players[winner], event)
                remember(players[loser], event)
                continue
            if event_no not in events:
                events[event_no] = len(history["events"])
                history["events"].append({key: event[key] for key in ("key", "type", "category", "end")})
            history["matches"].append([events[event_no], draw, played, rnd, players[winner], players[loser], False])
    history["prior"] = []
    older = {}
    for player, event in sorted(prior_events.items()):
        if event["key"] not in older:
            older[event["key"]] = len(history["events"])
            history["events"].append({key: event[key] for key in ("key", "type", "category", "end")})
        history["prior"].append([older[event["key"]], player])
    return history


def special_ranking_history(work: Path, current: dict) -> tuple[dict, bytes]:
    saved = work / ENTRY_SPECIAL_HISTORY
    previous = json.loads(gzip.decompress((saved if saved.exists() else SEED).read_bytes()))
    # Upgrade an accepted two-year snapshot without displacing its newer verified results.
    needed = history_start(date.fromisoformat(current["coverage"]["verifiedThrough"])).isoformat()
    if saved.exists() and previous["coverage"]["from"] > needed:
        seed = json.loads(gzip.decompress(SEED.read_bytes()))
        if seed["coverage"]["from"] < previous["coverage"]["from"]:
            previous = merge_history(seed, previous)
    history = merge_history(previous, current)
    packed = gzip.compress(json.dumps(history, separators=(",", ":"), sort_keys=True).encode(), mtime=0)
    return history, packed
