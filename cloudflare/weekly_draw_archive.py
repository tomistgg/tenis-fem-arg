"""Copy retired Cloudflare singles draws into the checked-out GitHub archive."""
from __future__ import annotations

import argparse
import json
import re
from collections import Counter
from datetime import date
from pathlib import Path

from cloudflare.build_draw_archive import itf_draw, itf_edition
from cloudflare.collector_client import CollectorClient
from cloudflare.draw_archive import ROOT, TYPES, check_draw, player_tuple, read_archive, write_archive
from cloudflare.match_history import add_references, itf_references


def united_cup_draw(info: dict) -> tuple[list, dict]:
    """Keep the original group and knockout labels and the dates of the women's singles."""
    draw = info["draws"]["MDS"]
    roster = [player_tuple(player, "wta") for player in draw["players"]]
    positions = {str(player[0]): index for index, player in enumerate(roster, 1)}
    extra, dates = [], {}
    stages = {"Quarterfinals": "Q", "Semifinals": "S", "Final": "F"}
    for label, winner, loser, score, live, day in draw["extra"]:
        stage = "RR" if re.fullmatch("Group [A-F]", label) else stages[label]
        if live or not info["start_date"] <= day <= info["end_date"]:
            raise ValueError("Unfinished or undated United Cup match")
        pair = ("MDS", winner, loser, label)
        if pair in dates:
            raise ValueError("Repeated United Cup match")
        extra.append([label, positions[winner], positions[loser], score])
        countries = sorted(roster[positions[id_] - 1][2] for id_ in (winner, loser))
        dates[pair] = (day, "-".join(("UC", stage, *countries)))
    if Counter(row[0] for row in extra) != {
        **{f"Group {letter}": 3 for letter in "ABCDEF"}, "Quarterfinals": 4, "Semifinals": 2, "Final": 1,
    }:
        raise ValueError("Incomplete United Cup draw")
    result = [roster, [], extra]
    check_draw(result, "MDS")
    return result, dates


def worker_draw(draw, code, *, source="wta", results=None):
    size = draw["draw_size"]
    depth = draw["num_rounds"]
    if not 2 <= size <= 512 or not 1 <= depth <= 9 or (results is None and not draw.get("complete")):
        raise ValueError("Unfinished draw")
    roster = [None] * size
    for player in draw["players"]:
        pos = player["pos"]
        if not 1 <= pos <= size or roster[pos - 1] is not None:
            raise ValueError("Repeated or invalid player position")
        roster[pos - 1] = player_tuple(player, source)
    if set(draw.get("byes", [])) != {i for i, p in enumerate(roster, 1) if p is None}:
        raise ValueError("Missing roster positions")
    if results is None:
        matches = {(m["round"], m["match_num"]): m for m in draw["matches"]}
        count = len(draw["matches"])
    else:
        matches = {(m["round"], m["slot"]): m for m in results}
        count = len(results)
    if len(matches) != count:
        raise ValueError("Duplicate result")
    positions = [pos if p else None for pos, p in enumerate(roster, 1)]
    rounds = []
    for rnd in range(1, depth + 1):
        row, advanced = [], []
        for slot in range(len(positions) // 2):
            pair = positions[slot * 2:slot * 2 + 2]
            if rnd == 1 and pair.count(None) == 1:
                row.append(None)
                advanced.append(pair[0] or pair[1])
                continue
            match = matches.pop((rnd, slot), None)
            if not match or None in pair:
                raise ValueError(f"Missing result in round {rnd}, slot {slot + 1}")
            if results is None:
                winner = match["winner_pos"]
            else:
                ids = [str(roster[pos - 1][0]) for pos in pair]
                if set(ids) != {match["winner"], match["loser"]}:
                    raise ValueError(f"Different opponents in round {rnd}, slot {slot + 1}")
                winner = pair[ids.index(match["winner"])]
            if winner not in pair:
                raise ValueError("Invalid winning position")
            row.append([pair.index(winner), match["score"]])
            advanced.append(winner)
        positions = advanced
        rounds.append(row)
    if matches:
        raise ValueError("Extra match outside the bracket")
    result = [roster, rounds]
    check_draw(result, code)
    return result


def import_retired(client, root, seed=ROOT):
    data = client.call("GET", "/archive-draws", fenced=False)
    first, last = date.fromisoformat(data["from"]), date.fromisoformat(data["through"])
    if (last - first).days != 6:
        raise ValueError("Unexpected retirement window")
    events = read_archive(root)
    for key, event in read_archive(seed).items():
        existing = events.setdefault(key, event)
        for code, draw in event["draws"].items():
            existing["draws"].setdefault(code, draw)
    added, issues = [], []
    refs = {}
    for source in ("wta", "itf"):
        for record in data[source]:
            scope, info = record["scope"], record["event"]
            if not first <= date.fromisoformat(info["end_date"]) <= last:
                raise ValueError("Received a live or incorrectly dated tournament")
            if source == "wta":
                tid, year = scope.split(":")
                key = f"wta-{year}-{tid}"
                event = {"name": info["name"], "start": info["start_date"], "end": info["end_date"],
                         "country": info["country"], "surface": info.get("surface") or "", "draws": {}}
                codes = [code for code in TYPES if code in info["draws"]]
                if "MDS" not in codes:
                    issues.append(f"{key} MDS missing")
            else:
                if not re.fullmatch(r"\d{1,15}_[MQ]_[012]", scope) or info["type"] not in TYPES:
                    raise ValueError("Unexpected ITF draw identifier")
                key, event = itf_edition(info)
                codes = [info["type"]]
            for code in codes:
                if code in events.get(key, {}).get("draws", {}):
                    continue
                try:
                    if source == "wta" and tid == "2084":
                        draw, dates = united_cup_draw(info)
                        add_references(refs, key, tid, dates)
                    elif source == "wta":
                        draw = worker_draw(info["draws"][code], code)
                    else:
                        if not info.get("finished"):
                            raise ValueError("Unfinished ITF sheet")
                        sheet = client.call("GET", f"/itf-drawsheet/{scope}", fenced=False)
                        if not sheet.get("data"):
                            raise ValueError("ITF sheet no longer available")
                        draw = itf_draw(sheet["data"], code)
                        meta = {**info, "event_id": scope.split("_")[0]}
                        add_references(refs, key, *itf_references({"info": meta, "data": sheet["data"]}))
                except (KeyError, ValueError) as exc:
                    issues.append(f"{key} {code} {exc}")
                    continue
                events.setdefault(key, event)["draws"][code] = draw
                added.append(f"{event['start']} {event['name']} {code}")
    write_archive(events, root, history_refs=refs, history_seed=seed)
    if read_archive(root) != events:
        raise ValueError("Local archive verification failed")
    return {"from": first.isoformat(), "through": last.isoformat(), "added": added, "issues": issues}


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--root", type=Path, required=True)
    parser.add_argument("--report", type=Path, required=True)
    args = parser.parse_args()
    client = CollectorClient.from_environment()
    report = import_retired(client, args.root)
    args.report.write_text(json.dumps(report, ensure_ascii=False), encoding="utf-8")
    print("New draws", len(report["added"]), "unresolved", len(report["issues"]))
    for issue in report["issues"]:
        print("Unresolved", issue)


if __name__ == "__main__":
    main()
