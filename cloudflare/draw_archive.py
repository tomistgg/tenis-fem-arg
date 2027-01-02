"""Deterministic, month-sharded singles archive. No live tables or WTN lookups."""
from __future__ import annotations

import gzip
import hashlib
import json
import os
import re
from collections import defaultdict
from datetime import date
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1] / "draw_archive"
INDEX = "index.json.gz"
VERSION = 1
TYPES = ("MDS", "QS")


def compact(data):
    raw = json.dumps(data, ensure_ascii=False, allow_nan=False, separators=(",", ":")).encode()
    return gzip.compress(raw, compresslevel=9, mtime=0)


def write_bytes(path, body):
    if path.exists() and path.read_bytes() == body:
        return
    path.parent.mkdir(parents=True, exist_ok=True)
    temp = path.with_suffix(".tmp")
    temp.write_bytes(body)
    temp.replace(path)


def player_tuple(player, source):
    if not player:
        return None
    pid = str(player.get(f"{source}_id", "")).strip()
    name = str(player.get("name") or "").strip()
    if not name or not (pid.isdecimal() or (source == "wta" and re.fullmatch(r"crt-[a-f0-9]+", pid))):
        raise ValueError(f"Unidentified {source} entrant")
    identifier = int(pid) if pid.isdecimal() else pid
    values = [identifier, name, player.get("country") or "", player.get("seed") or "", player.get("entry") or ""]
    while len(values) > 3 and not values[-1]:
        values.pop()
    return values


def bracket(source, rounds, draw_type):
    """Check advancement against both source sides before dropping redundant round rosters."""
    if not rounds or not rounds[0]:
        raise ValueError("Empty draw")
    size = 2 * len(rounds[0])
    if size > 512 or size % 2 ** len(rounds) or (draw_type == "MDS" and size != 2 ** len(rounds)):
        raise ValueError(f"Invalid {draw_type} round shape {size}/{len(rounds)}")
    players, results = [], []
    previous = []
    identities = set()
    for index, row in enumerate(rounds):
        if len(row) != size >> (index + 1):
            raise ValueError("Missing or repeated match slot")
        scores, advanced = [], []
        for slot, (_, sides, winner, score, bye) in enumerate(row):
            if len(sides) != 2:
                raise ValueError("Expected two singles sides")
            pair = [player_tuple(side, source) for side in sides]
            ids = [p[0] if p else None for p in pair]
            if index == 0:
                for pid in ids:
                    if pid is not None and pid in identities:
                        raise ValueError(f"Duplicate player {pid}")
                    identities.add(pid)
                players.extend(pair)
            elif ids != previous[slot * 2:slot * 2 + 2]:
                raise ValueError(f"Players do not advance to round {index + 1}, match {slot + 1}")
            if bye == "vacant":
                scores.append([])
                advanced.append(None)
                continue
            if bye and None in ids:
                # The official bracket can discharge a player before the next
                # round even when their original opponent was already a bye.
                withdrawn = ids.count(None) == 1 and winner in (0, 1) and ids[winner] is None
                scores.append([] if withdrawn else None)
                advanced.append(None if withdrawn else ids[0] or ids[1])
                continue
            if None in ids or winner not in (0, 1) or not score:
                raise ValueError(f"Unresolved match in round {index + 1}, slot {slot + 1}")
            scores.append([winner, score])
            advanced.append(ids[winner])
        previous = advanced
        results.append(scores)
    return [players, results]


def pack_draw(draw, people):
    def pack_player(p):
        if p is None:
            return None
        index = people.setdefault(tuple(p[:3]), len(people))
        return [index, *p[3:]] if len(p) > 3 else index

    return [[pack_player(p) for p in draw[0]], *draw[1:]]


def unpack_draw(draw, people):
    def unpack_player(p):
        if p is None:
            return None
        if isinstance(p, int):
            return people[p]
        return [*people[p[0]], *p[1:]]

    return [[unpack_player(p) for p in draw[0]], *draw[1:]]


def check_draw(draw, draw_type):
    players, rounds = draw[:2]
    ids = [p[0] for p in players if p]
    if len(set(ids)) != len(ids) or not all(
        p[1] and (isinstance(p[0], int) and p[0] > 0 or isinstance(p[0], str) and re.fullmatch(r"crt-[a-f0-9]+", p[0]))
        for p in players if p
    ):
        raise ValueError("Invalid archive roster")
    if len(draw) > 3 and (len(draw) != 4 or draw[3] != "reconstructed"):
        raise ValueError("Invalid archive draw source")
    if len(draw) >= 3:
        # A results feed can also supply qualifying matches without the original slot order.
        for label, winner, loser, score in draw[2]:
            if not label or not score or winner == loser or any(
                not isinstance(pos, int) or not 1 <= pos <= len(players) or not players[pos - 1]
                for pos in (winner, loser)
            ):
                raise ValueError("Invalid additional singles match")
        if not rounds and draw[2] and (draw_type == "MDS" or len(draw) == 4):
            return
    if not players or not rounds or len(players) > 512 or len(players) % 2 ** len(rounds):
        raise ValueError("Invalid archive draw size")
    if draw_type == "MDS" and len(players) != 2 ** len(rounds):
        raise ValueError("Main draw does not end in a final")
    held = players
    for i, row in enumerate(rounds):
        if len(row) * 2 != len(held):
            raise ValueError("Invalid archive round size")
        next_round = []
        for j, result in enumerate(row):
            pair = held[2 * j:2 * j + 2]
            if result is None and None in pair:
                next_round.append(pair[0] or pair[1])
            elif result == [] and (i < len(rounds) - 1 or any(pair)):
                next_round.append(None)
            elif (None not in pair and isinstance(result, list) and len(result) == 2 and result[0] in (0, 1)
                  and isinstance(result[1], str) and result[1]):
                next_round.append(pair[result[0]])
            else:
                raise ValueError("Invalid result or bye")
        held = next_round


def read_index(root=ROOT):
    path = root / INDEX
    if not path.exists():
        return {}
    version, months = json.loads(gzip.decompress(path.read_bytes()))
    if version != VERSION:
        raise ValueError("Unsupported archive version")
    return months


def read_month(root, month, entry):
    if not re.fullmatch(r"\d{4}-\d{2}", month):
        raise ValueError("Invalid archive month")
    return decode_month((root / f"{month}.json.gz").read_bytes(), month, entry)


def decode_month(body, month, entry):
    digest, metadata = entry
    if hashlib.sha256(body).hexdigest() != digest:
        raise ValueError(f"Archive hash mismatch for {month}")
    version, people, blocks = json.loads(gzip.decompress(body))
    if version != VERSION or len(blocks) != len(metadata):
        raise ValueError(f"Archive index mismatch for {month}")
    events = {}
    for meta, block in zip(metadata, blocks, strict=True):
        key, start, end, name, country, surface, types = meta
        if key in events or start[:7] != month or date.fromisoformat(end) < date.fromisoformat(start):
            raise ValueError(f"Invalid or duplicate edition {key}")
        if not types or len(block) != len(types) or set(types) - set(TYPES):
            raise ValueError(f"Invalid draw codes for {key}")
        draws = {}
        for code, data in zip(types, block, strict=True):
            draws[code] = unpack_draw(data, people)
            check_draw(draws[code], code)
        events[key] = {"start": start, "end": end, "name": name, "country": country, "surface": surface,
                       "draws": draws}
    return events


def read_archive(root=ROOT):
    events = {}
    for month, entry in read_index(root).items():
        editions = read_month(root, month, entry)
        if events.keys() & editions.keys():
            raise ValueError("Duplicate archive edition across months")
        events.update(editions)
    return events


def write_archive(events, root=ROOT, *, history_refs=None, history_seed=None):
    """Write verified draw months and the corresponding searchable singles history."""
    from cloudflare.match_history import save_history

    groups = defaultdict(list)
    for key, event in sorted(events.items(), key=lambda item: (item[1]["start"], item[0])):
        groups[event["start"][:7]].append((key, event))
    months = {}
    for month, editions in groups.items():
        people, metadata, blocks = {}, [], []
        for key, event in editions:
            types = [t for t in TYPES if t in event["draws"]]
            if not types or len(types) != len(event["draws"]):
                raise ValueError(f"Invalid archive draw types for {key}")
            metadata.append([key, event["start"], event["end"], event["name"], event["country"],
                             event["surface"], types])
            blocks.append([pack_draw(event["draws"][t], people) for t in types])
        body = compact([VERSION, list(people), blocks])
        months[month] = [hashlib.sha256(body).hexdigest(), metadata]
        if decode_month(body, month, months[month]) != dict(editions):
            raise ValueError(f"Archive round-trip failure for {month}")
        write_bytes(root / f"{month}.json.gz", body)
    save_history(events, root, months, refs=history_refs, seed=history_seed)
    write_bytes(root / INDEX, compact([VERSION, months]))


def install_archive(site_root):
    from cloudflare.match_history import HISTORY, read_history_index

    root = Path(os.environ.get("WTARG_DRAW_ARCHIVE", ROOT))
    index = read_index(root)
    if not index and root != ROOT:
        raise ValueError("The published archive branch has no index")
    if not index:
        return
    for month in index:
        if not re.fullmatch(r"\d{4}-\d{2}", month):
            raise ValueError("Invalid archive month")
    dest = Path(site_root) / "data" / "draw-archive"
    for month, (digest, _) in index.items():
        path = root / f"{month}.json.gz"
        body = path.read_bytes()
        if hashlib.sha256(body).hexdigest() != digest:
            raise ValueError(f"Corrupt archive month {month}")
        write_bytes(dest / path.name, body)
    write_bytes(dest / INDEX, (root / INDEX).read_bytes())
    history = read_history_index(root)
    for year, entry in history.items():
        if not re.fullmatch(r"\d{4}", year):
            raise ValueError("Invalid history season")
        filename = f"{year}.json.gz"
        body = (root / HISTORY / filename).read_bytes()
        if hashlib.sha256(body).hexdigest() != entry[0]:
            raise ValueError(f"Corrupt match history season {year}")
        write_bytes(dest / HISTORY / filename, body)
    if history:
        write_bytes(dest / HISTORY / INDEX, (root / HISTORY / INDEX).read_bytes())
