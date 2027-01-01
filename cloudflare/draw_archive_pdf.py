"""Read the older WTA PDF layout when the published HTML draw is empty."""
from __future__ import annotations

import re
import unicodedata
from collections import defaultdict
from functools import lru_cache
from pathlib import Path

from cloudflare.build_draw_archive import wta_player, wta_result
from cloudflare.draw_archive import bracket
from cloudflare.draw_archive_sources import CACHE, load
from draws import _is_completed_score, fitz


def normalized(text):
    return "".join(c for c in unicodedata.normalize("NFKD", text.upper()) if c.isalnum())


@lru_cache(maxsize=1)
def registered_names():
    """Only use an existing WTA identity for an exact, unambiguous printed name and country."""
    names = defaultdict(set)
    for row in load(Path("data/player_aliases_wta_itf.json")):
        if not row.get("wta_id") or not row.get("country"):
            continue
        name = row.get("wta_name") or row["display_name"]
        names[(normalized(name), row["country"])].add(str(row["wta_id"]))
    for path in CACHE.glob("matches-*.json"):
        for match in load(path)["matches"]:
            for side in "AB":
                player = wta_player(match, side)
                if not player["wta_id"] or not player["wta_id"].isdecimal():
                    continue
                family, _, given = player["name"].partition(", ")
                names[(normalized(f"{given} {family}"), player["country"])].add(player["wta_id"])
    return names


def printed_player(row):
    line = " ".join(w[4] for w in row)
    match = re.match(r"^([^,]+),\s*(.+?)\s+([A-Z]{3})(?:\s|$)", line)
    if not match:
        return []
    family, given, country = match.groups()
    ids = registered_names().get((normalized(f"{given} {family}"), country), [])
    return [{"wta_id": pid, "name": f"{family}, {given}", "country": country} for pid in ids]


def position_columns(doc):
    positions = []
    for page in doc:
        words = page.get_text("words")
        candidates = defaultdict(list)
        for word in words:
            if (word[0] < 140 or word[0] > page.rect.width * 0.8) and word[4].isdecimal():
                candidates[round((word[0] + 1) / 8)].append(word)
        for numbers in candidates.values():
            numbers.sort(key=lambda word: word[1])
            for i, word in enumerate(numbers):
                if int(word[4]) != len(positions) + 1:
                    continue
                run = [word]
                for next_word in numbers[i + 1:]:
                    if int(next_word[4]) != int(run[-1][4]) + 1:
                        break
                    run.append(next_word)
                if len(run) < 4:
                    continue
                step = (run[-1][1] - run[0][1]) / (len(run) - 1)
                if len(run) < 16 and any(abs(w[1] - run[0][1] - j * step) > 1.5 for j, w in enumerate(run)):
                    continue
                positions.extend((words, w, step) for w in run)
                break
    if len(positions) < 4 or len(positions) % 2:
        raise ValueError("No complete WTA PDF position column")
    return positions


def pdf_result(columns, round_index, slot, pair):
    """The winner is printed directly above the score on older WTA sheets."""
    pos = slot * (2 ** (round_index + 1)) + 2 ** round_index
    words, marker, step = columns[pos]
    final = 2 ** (round_index + 1) == len(columns)
    if final:
        # A separate champion box has a different baseline from the earlier winning names.
        center = (columns[len(columns) // 2 - 1][1][1] + marker[1]) / 2
        candidates = [w for w in words if w[0] > 430 and abs(w[1] - center) < step * 1.5
                      and re.fullmatch(r"\d{2}(?:\(\d+\))?|W/O|WO", w[4])]
        if not candidates:
            raise ValueError("Missing WTA PDF final")
        y = max(candidates, key=lambda w: w[0])[1]
    else:
        y = marker[1]
    right = marker[0] > 400
    bounds = (400, marker[0] - 95) if right else (155, 400 if len(columns) == 48 else 1100)
    same_line = sorted((w for w in words if bounds[0] < w[0] < bounds[1] and abs(w[1] - y) < 1.8),
                       key=lambda w: w[0])
    if not any(w[4].isdigit() or w[4].casefold().startswith("wo") for w in same_line):
        nearby = [w for w in words if bounds[0] < w[0] < bounds[1] and abs(w[1] - y) < step / 2
                  and re.fullmatch(r"\d{2}(?:\(\d+\))?|W/?O\.?", w[4], re.I)]
        if nearby:
            y = min(nearby, key=lambda w: abs(w[1] - y))[1]
            same_line = sorted((w for w in words if bounds[0] < w[0] < bounds[1] and abs(w[1] - y) < 1.8),
                               key=lambda w: w[0])
    score = next((w for w in same_line if re.fullmatch(r"\d{2}(?:\(\d+\))?|W/?O\.?", w[4], re.I)), None)
    if not score:
        raise ValueError("Missing WTA PDF result")
    tokens = []
    for word in same_line[same_line.index(score):]:
        if not re.fullmatch(r"\d{2}(?:\(\d+\))?|W/?O\.?|Ret'd|Def'd|RET|DEF", word[4], re.I):
            break
        tokens.append(word[4])
    text = " ".join(tokens)
    text = text.replace("Ret'd", "RET").replace("Def'd", "DEF")
    text = re.sub(r"\bW/?O\.?$", "W/O", text, flags=re.I)
    if not re.fullmatch(r"(?:\d{2}(?:\(\d+\))? ?)+(?:RET|DEF)?|W/O", text):
        raise ValueError("Ambiguous WTA PDF score")
    offset = step if step < 10 else step / 2
    above = sorted((w for w in words if score[0] - (100 if final or right else 45) <= w[0] < score[0] + 105
                    and (5 < y - w[1] < 25 if final else abs(w[1] - y + offset) < 3.5)), key=lambda w: w[0])
    label = normalized(" ".join(w[4] for w in above))
    winners = [i for i, p in enumerate(pair) if normalized(p["name"].split(",")[0]) in label]
    if len(winners) > 1:
        winners = [i for i in winners if "," in pair[i]["name"] and
                   normalized(pair[i]["name"].split(",")[1].strip()[:1] + pair[i]["name"].split(",")[0]) in label]
    if len(winners) != 1:
        raise ValueError("Ambiguous WTA PDF winner")
    return winners[0], text


def read_pdf(body, matches, code, year, *, cancelled_final=False):
    players, results = {}, {}
    for match in matches:
        sides = [wta_player(match, side) for side in "AB"]
        for p in sides:
            if p["wta_id"]:
                players[p["wta_id"]] = p
        results[frozenset(p["wta_id"] for p in sides)] = match
    with fitz.open(stream=body, filetype="pdf") as doc:
        header = doc[0].get_text().upper()
        if str(year) not in header or "DOUBLES" in header or "SINGLES" not in header:
            raise ValueError("Invalid WTA singles PDF heading")
        columns = position_columns(doc)
    roster = []
    for words, pos, step in columns:
        bounds = (pos[0] - 170, pos[0]) if pos[0] > 400 else (pos[2], max(245, pos[0] + 170))
        row = sorted((word for word in words if abs(word[1] - pos[1]) < min(4.5, step * 0.48)
                      and bounds[0] <= word[0] < bounds[1]), key=lambda word: word[0])
        label = " ".join(w[4] for w in row)
        if re.search(r"\b(?:BYE|ALTERNATE)\b", label, re.I):
            roster.append(None)
            continue
        label = normalized(label)
        candidates = [p for p in players.values() if len(normalized(p["name"])) > 3
                      and normalized(p["name"]) in label]
        if not candidates:
            candidates = printed_player(row)
        if not candidates and pos[0] > 400:
            country = next((w[4] for w in row if re.fullmatch(r"[A-Z]{3}", w[4])), "")
            names = [w for w in row if w[0] > pos[0] - 100]
            if country:
                candidates = printed_player([*names, (0, 0, 0, 0, country)])
        if len(candidates) != 1:
            raise ValueError(f"Unmatched WTA PDF position {pos[4]}")
        roster.append(candidates[0])
    rounds, sides, used = [], roster, set()
    while len(sides) > 1:
        if cancelled_final and len(sides) == 2:
            break
        row, advanced = [], []
        for slot in range(len(sides) // 2):
            pair = sides[slot * 2:slot * 2 + 2]
            if None in pair:
                if rounds or pair.count(None) != 1:
                    raise ValueError("Invalid WTA PDF bye")
                row.append(["bye", pair, None, "", True])
                advanced.append(pair[0] or pair[1])
                continue
            match = results.get(frozenset(p["wta_id"] for p in pair))
            side, score = wta_result(match) if match else (None, "")
            if side is None or not _is_completed_score(score):
                index, score = pdf_result(columns, len(rounds), slot, pair)
            else:
                winner = match["PlayerID" + "AB"[side]]
                index = next(i for i, p in enumerate(pair) if p["wta_id"] == winner)
            advanced.append(pair[index])
            if match:
                used.add(match["MatchID"])
            row.append([match["MatchID"] if match else "pdf", pair, index, score, False])
        rounds.append(row)
        sides = advanced
        if code == "QS" and len(used) == len(matches):
            break
    if len(used) != len(matches):
        raise ValueError("Incomplete WTA PDF score coverage")
    if cancelled_final:
        if len(sides) != 2 or not all(sides) or code != "MDS" or len(roster) != 2 ** (len(rounds) + 1):
            raise ValueError("Invalid cancelled final")
        # Validate all played matches as two sections before recording the unplayed final.
        draw = bracket("wta", rounds, "QS")
        draw[1].append([[]])
        return draw
    return bracket("wta", rounds, code)
