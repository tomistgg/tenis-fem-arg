"""Convert saved tournament responses to the public singles archive without live side effects."""
from __future__ import annotations

import argparse
import re
from collections import Counter
from pathlib import Path

from cloudflare.draw_archive import ROOT, bracket, check_draw, player_tuple, read_archive, read_index, write_archive
from cloudflare.draw_archive_itf import SOURCE, keep_archived_draw
from cloudflare.draw_archive_sources import CACHE, load, save
from cloudflare.match_history import add_references, itf_references, save_history, saved_references
from draws import _ITF_ENTRY_MAP, _build_itf_match_entry, _is_completed_score
from html_generator import _country_code

COUNTRIES = {"CHINESE TAIPEI": "TPE", "KAZAKHSTAN": "KAZ", "ANDORRA": "AND", "BUDAPEST": "HUN"}
WTA_TYPES = {"LS": "MDS", "RS": "QS"}


def itf_player(team):
    players = [player for player in team.get("players", []) if player]
    if not players:
        return None
    if len(players) > 1:
        raise ValueError("Unexpected doubles entry")
    p = players[0]
    name = ", ".join(part for part in ((p.get("familyName") or "").upper(), p.get("givenName")) if part)
    entry = team.get("entryStatus") or ""
    return {"itf_id": p.get("playerId"), "name": name, "country": p.get("nationality"),
            "seed": team.get("seeding"), "entry": _ITF_ENTRY_MAP.get(entry, entry)}


def itf_rounds(data):
    groups = data.get("koGroups", [])
    if not groups or data.get("rrGroups"):
        raise ValueError("Unsupported ITF tournament format")
    rounds = [[] for _ in groups[0]["rounds"]]
    for group in groups:
        if len(group["rounds"]) != len(rounds):
            raise ValueError("Different ITF group depths")
        for i, row in enumerate(group["rounds"]):
            for match in row["matches"]:
                teams = match["teams"]
                players = [itf_player(team) for team in teams]
                winners = [j for j, t in enumerate(teams) if t.get("isWinner") is True]
                winner = winners[0] if len(winners) == 1 else None
                status = match.get("resultStatusCode")
                # ITF can leave a qualifying section empty or mark a scheduled match as not played.
                empty = (not any(players) and winner is None and not status
                         and match.get("playStatusCode") in (None, "TP", "NP"))
                vacant = match.get("playStatusCode") == "NP" and winner is None and not status and not empty
                bye = empty or status == "BYE" or (None in players and winner is not None)
                result = _build_itf_match_entry(match, teams, i + 1, len(rounds[i])) if winner is not None else None
                rounds[i].append([match.get("matchId"), players, winner, result["score"] if result else "",
                                  "vacant" if vacant else bye])
    return rounds


def itf_draw(data, code):
    draw = bracket("itf", itf_rounds(data), code)
    if not any(draw[0]):
        raise ValueError("Empty ITF singles draw")
    return draw


def itf_edition(info):
    key = info["key"]
    if info.get("week_number"):
        key += f"-week-{info['week_number']}"
    return key, {"start": info["start_date"], "end": info["end_date"], "name": info["name"],
                 "country": info["country"], "surface": info.get("surface") or "", "draws": {}}


def wta_edition(item):
    group = item["tournamentGroup"]
    city = (item.get("city") or group["name"]).strip()
    level = item["level"]
    if level.startswith("WTA "):
        city = city.removesuffix(" " + level.removeprefix("WTA ")).rstrip()
    country = item.get("countryCode") or _country_code(item["country"]) or COUNTRIES[item["country"]]
    name = f"{level} {city.title()}"
    if level == "Finals":
        name = f"WTA Finals · {city.title()}" if group["id"] == 808 else f"WTA Elite Trophy · {city.title()}"
    return {"start": item["startDate"][:10], "end": item["endDate"][:10], "name": name,
            "country": country, "surface": item.get("surface") or "", "draws": {}}


def wta_player(row, side):
    name = ", ".join(part for part in (row.get("PlayerNameLast" + side), row.get("PlayerNameFirst" + side)) if part)
    return {"wta_id": row["PlayerID" + side], "name": name, "country": row.get("PlayerCountry" + side),
            "seed": row.get("Seed" + side), "entry": row.get("EntryType" + side)}


def apply_wta_entries(draw, entries):
    for pos, player in enumerate(draw[0]):
        if player and len(player) < 5 and (entry := entries.get(str(player[0]))):
            # Unseeded players can share the same identity list across archived draws.
            seed = player[3] if len(player) > 3 else ""
            draw[0][pos] = [*player[:3], seed, entry]
    return draw


def fill_wta_entries(draw, rows, code):
    """Fill blanks from this draw's match records, even when the first match was a bye."""
    prefix = "LS" if code == "MDS" else "RS"
    entries = {}
    for row in rows:
        if not row["MatchID"].startswith(prefix):
            continue
        for side in "AB":
            pid = str(row.get("PlayerID" + side) or "")
            entry = (row.get("EntryType" + side) or "").strip()
            if pid and entry and entries.setdefault(pid, entry).upper() != entry.upper():
                # Conflicting codes cannot establish how the player entered the draw.
                entries[pid] = ""
    return apply_wta_entries(draw, entries)


def wta_result(row):
    winner = str(row.get("Winner"))
    side = {"2": 0, "4": 0, "6": 0, "3": 1, "5": 1, "7": 1}.get(winner)
    score = str(row.get("ScoreString") or "").strip().replace(",", " ")
    score = re.sub(r"\b1-0\((\d+)\)", lambda m: f"{max(10, int(m[1]) + 2)}-{m[1]}", score)
    score = re.sub(r"\b(\d)-(\d)\b", r"\1\2", score)
    score = score.replace("Ret'd", "RET").replace("Def'd", "DEF").replace("W.O.", "W/O")
    if winner in ("4", "5") and score and not score.endswith(("RET", "DEF", "W/O")):
        score += " RET"
    return side, score


def wta_finals(rows):
    """Keep the group games in their source order, followed by semifinals and the final."""
    stages = {"0": "Round Robin", "1": "Round Robin", "2": "Round Robin", "-": "Round Robin",
              "G": "Round Robin", "6": "Semifinals", "S": "Semifinals",
              "7": "Final", "F": "Final"}
    players = {}
    results = []
    for row in sorted(rows, key=lambda match: match["MatchID"], reverse=True):
        winner, score = wta_result(row)
        if winner is None or not score:
            raise ValueError("Unresolved round-robin result")
        sides = []
        for side in "AB":
            entrant = player_tuple(wta_player(row, side), "wta")
            players.setdefault(entrant[0], entrant)
            sides.append(entrant[0])
        results.append([stages[row["RoundID"]], sides[winner], sides[1 - winner], score])
    if Counter(match[0] for match in results) != {"Round Robin": 12, "Semifinals": 2, "Final": 1}:
        raise ValueError("Incomplete WTA Finals")
    positions = {pid: pos for pos, pid in enumerate(players, 1)}
    return [list(players.values()), [], [
        [stage, positions[winner], positions[loser], score] for stage, winner, loser, score in results
    ]]


def zhuhai_finals(rows, path):
    """The official 2016 group sheet includes a game omitted by the WTA match feed."""
    from draws import fitz

    players = {}
    for row in rows:
        for side in "AB":
            player = player_tuple(wta_player(row, side), "wta")
            players[player[1].split(",")[0].casefold()] = player
    positions = {family: i for i, family in enumerate(players, 1)}
    games = []
    with fitz.open(stream=path.read_bytes(), filetype="pdf") as doc:
        for page in doc:
            for line in page.get_text().splitlines():
                match = re.fullmatch(r"[A-Z]\. (.+?)\s+d\s+[A-Z]\. (.+?)\s+(\d\d.*)", line)
                if match:
                    first, second, score = match.groups()
                    games.append(["Round Robin", positions[first.casefold()], positions[second.casefold()], score])
    if len(games) != 12:
        raise ValueError("Incomplete WTA Elite Trophy group sheet")
    for row in sorted(rows, key=lambda match: match["MatchID"], reverse=True):
        if row["RoundID"] not in ("6", "7"):
            continue
        winner, score = wta_result(row)
        sides = [positions[row["PlayerNameLast" + side].casefold()] for side in "AB"]
        games.append(["Final" if row["RoundID"] == "7" else "Semifinals", sides[winner], sides[1 - winner], score])
    if len(games) != 15:
        raise ValueError("Incomplete WTA Elite Trophy knockout stages")
    return [list(players.values()), [], games]


def wta_api_draw(rows, code):
    """Use a match feed alone only when every draw position and winner is confirmed."""
    nodes = {int(r["MatchID"][2:]): r for r in rows}
    if not nodes or len(nodes) != len(rows) or 0 in nodes:
        raise ValueError("Missing or repeated WTA match number")
    first = 1 << (max(nodes).bit_length() - 1)
    final = 1 << (min(nodes).bit_length() - 1)
    if code == "MDS" and final != 1:
        raise ValueError("Missing final")
    rounds = []
    for depth in range(first.bit_length() - 1, final.bit_length() - 2, -1):
        start = 1 << depth
        level = sorted(n for n in nodes if start <= n < 2 * start)
        if not level or level != list(range(start, start + len(level))):
            raise ValueError("Missing bracket positions, need WTA draw page")
        result = []
        for n in level:
            row = nodes[n]
            players = [wta_player(row, side) for side in "AB"]
            winner, score = wta_result(row)
            result.append([row["MatchID"], players, winner, score, False])
        rounds.append(result)
    return fill_wta_entries(bracket("wta", rounds, code), rows, code)


def wta_page_draw(page, rows, code):
    details = {r["MatchID"]: r for r in rows}
    pairs = {frozenset((r["PlayerIDA"], r["PlayerIDB"])): r["MatchID"] for r in rows}
    names = {p["wta_id"]: p for r in rows for p in (wta_player(r, "A"), wta_player(r, "B"))}
    rounds = page["rounds"]
    seen = set()
    for level, rnd in enumerate(rounds):
        for slot, record in enumerate(rnd):
            mid, sides, winner, score, bye = record
            if bye and level + 1 < len(rounds) and sum(bool(p) for p in sides) == 1:
                advancing = rounds[level + 1][slot // 2][1][slot % 2]
                if advancing and any(p and p["wta_id"] == advancing["wta_id"] for p in sides):
                    record[2] = int(bool(sides[1]))
            if mid.startswith("page-") and all(sides):
                mid = pairs.get(frozenset(p["wta_id"] for p in sides), mid)
            elif mid.startswith("page-") and score == "W/O" and sum(bool(p) for p in sides) == 1:
                present = next(p["wta_id"] for p in sides if p)
                candidates = [m for m in rows if present in (m["PlayerIDA"], m["PlayerIDB"])
                              and m["MatchID"] not in seen and wta_result(m)[1] in ("W/O", "RET")]
                if len(candidates) == 1:
                    mid = candidates[0]["MatchID"]
                    record[4] = bye = False
            if (mid not in details and not score and sum(bool(p) for p in sides) == 1
                    and winner is not None and sides[winner]):
                record[4] = True
            if mid in seen:
                raise ValueError("Duplicate published match")
            seen.add(mid)
            for p in sides:
                if p and p["wta_id"] in names:
                    full = names[p["wta_id"]]
                    if full["name"]:
                        p["name"] = full["name"]
                    p["country"] = p["country"] or full["country"]
            if mid not in details or bye:
                continue
            row = details[mid]
            if all(sides) and {p["wta_id"] for p in sides} != {row["PlayerIDA"], row["PlayerIDB"]}:
                if winner is not None and score:
                    continue
                raise ValueError(f"WTA player conflict {mid}")
            api_winner, api_score = wta_result(row)
            if api_winner is None:
                continue
            if not all(sides):
                supplied = [wta_player(row, side) for side in "AB"]
                if any(p and p["wta_id"] != supplied[i]["wta_id"] for i, p in enumerate(sides)):
                    raise ValueError(f"WTA player conflict {mid}")
                sides[:] = supplied
            expected = row["PlayerID" + "AB"[api_winner]]
            if winner is not None and sides[winner] and sides[winner]["wta_id"] != expected:
                raise ValueError(f"WTA winner conflict {mid}")
            if winner is None:
                record[2] = next((i for i, p in enumerate(sides) if p and p["wta_id"] == expected), None)
            # The feed supplies the outcome, but a draw page can have more sets than the feed.
            if api_score.endswith(("RET", "DEF")) and score and not score.endswith(("RET", "DEF", "W/O")):
                status = api_score.split()[-1]
                record[3] = api_score if len(api_score.split()) > len(score.split()) else f"{score} {status}"
            elif not score or (api_score not in ("RET", "DEF") and _is_completed_score(api_score)):
                record[3] = api_score
    if any(details[mid].get("RoundID") != "?" for mid in details.keys() - seen):
        raise ValueError("Draw page omits results listed by WTA")
    return fill_wta_entries(bracket("wta", rounds, code), rows, code)


def build_wta(events, problems):
    for item in load(CACHE / "wta-events.json"):
        tid, year = item["tournamentGroup"]["id"], item["year"]
        number = f"{year}-{tid}"
        key = f"wta-{number}"
        # The WTA calendar uses 2014 for Adelaide, but its original 2021 draw and
        # match feed are filed under 2030. Keep the calendar key for the archive.
        source_id = "2021-2030" if number == "2021-2014" else number
        path = CACHE / f"matches-{source_id}.json"
        page_path = CACHE / f"brackets-{number}.json"
        if not path.is_file() and not page_path.is_file():
            problems[key] = "Awaiting official source"
            continue
        rows = load(path)["matches"] if path.is_file() else []
        pages = load(page_path) if page_path.is_file() else {}
        entry = wta_edition(item)
        for prefix, code in WTA_TYPES.items():
            pdf = CACHE / f"verified-{source_id}-{code}.json"
            matches = [r for r in rows if r["MatchID"].startswith(prefix)]
            if not matches and prefix not in pages:
                if code == "MDS" or not path.is_file():
                    problems[f"{key}:{code}"] = "No matching results"
                continue
            try:
                if number == "2016-1081" and (CACHE / "pdf-2016-1081-MDS.pdf").exists():
                    draw = zhuhai_finals(matches, CACHE / "pdf-2016-1081-MDS.pdf")
                elif item["level"] == "Finals":
                    draw = wta_finals(matches)
                elif pdf.is_file():
                    draw = fill_wta_entries(load(pdf), matches, code)
                elif prefix in pages:
                    draw = wta_page_draw(pages[prefix], matches, code)
                else:
                    draw = wta_api_draw(matches, code)
                if any(result and not _is_completed_score(result[1]) for level in draw[1] for result in level):
                    raise ValueError("Incomplete WTA score, need the published draw sheet")
                if code == "MDS" and item.get("winners"):
                    singles = item["winners"][0].get("singles") or {}
                    known = (singles.get("player") or {}).get("id")
                    if known and draw[1] and draw[1][-1][0]:
                        winner = 0
                        for level in reversed(draw[1]):
                            result = level[winner]
                            winner = winner * 2 + (result[0] if result else int(draw[0][winner * 2] is None))
                        if draw[0][winner][0] != int(known):
                            raise ValueError("Winner conflicts with WTA calendar")
                entry["draws"][code] = draw
            except (ValueError, KeyError) as exc:
                problems[f"{key}:{code}"] = str(exc)
        if entry["draws"]:
            events[key] = entry


def score_is_enrichment(old, new):
    if old == "?":
        return True
    before, after = old.split(), new.split()
    return len(before) == len(after) and all(
        a == b or a == re.sub(r"\(\d+\)$", "", b) for a, b in zip(before, after, strict=True)
    )


def merge_itf_draw(original, official):
    """Use complete ITF sheets and fill missing tiebreaks without losing known results."""
    if original is None or original == official:
        return official
    if len(original) == 4:
        # A reconstructed bracket can have a different slot order from the original sheet.
        old_count = sum(bool(result) for row in original[1] for result in row) + len(original[2])
        new_count = sum(bool(result) for row in official[1] for result in row)
        return official if new_count >= old_count else original
    if [p and p[0] for p in original[0]] != [p and p[0] for p in official[0]]:
        return original
    if [len(row) for row in original[1]] != [len(row) for row in official[1]]:
        return original
    merged = []
    for old_round, new_round in zip(original[1], official[1], strict=True):
        row = []
        for old, new in zip(old_round, new_round, strict=True):
            if old == new:
                row.append(old)
            elif old and new and old[0] == new[0] and score_is_enrichment(old[1], new[1]):
                row.append(new)
            else:
                row.append(old)
        merged.append(row)
    if merged == official[1]:
        return official
    return [original[0], merged, *original[2:]]


def build_itf(events, problems, previous, paths=None, *, history_refs=None):
    for path in sorted(SOURCE.glob("itf-*.json") if paths is None else paths):
        sheet = load(path)
        info = sheet["info"]
        key, entry = itf_edition(info)
        # A results file may identify an edition by its ITF ID before its public key is known.
        numeric_key = f"itf-{entry['start'][:4]}-{info.get('event_id')}"
        if numeric_key in previous:
            key = numeric_key
        code = info["type"]
        if keep_archived_draw(previous, key, code):
            continue
        try:
            draw = itf_draw(sheet["data"], code)
            check_draw(draw, code)
        except (ValueError, KeyError) as exc:
            problems[f"{key}:{code}"] = str(exc)
            continue
        if history_refs is not None:
            add_references(history_refs, key, *itf_references(sheet))
        original = previous.get(key, {}).get("draws", {}).get(code)
        merged = merge_itf_draw(original, draw)
        if merged != draw:
            problems[f"{key}:{code}"] = f"ITF sheet differs from archived draw ({path.name})"
            if merged == original:
                continue
        draw = merged
        edition = events.setdefault(key, entry)
        if code in edition["draws"] and edition["draws"][code] != draw:
            raise ValueError(f"Different source sheets for {key} {code}")
        edition["draws"][code] = draw


def fill_itf_archive(archived, paths, root=ROOT):
    """Apply just the supplied ITF sheets to the local GitHub archive."""
    incoming, problems = {}, {}
    refs = {}
    build_itf(incoming, problems, archived, paths, history_refs=refs)
    changed = []
    for key, entry in incoming.items():
        if key not in archived:
            archived[key] = {**entry, "draws": {}}
        draws = archived[key]["draws"]
        for code, draw in entry["draws"].items():
            if draws.get(code) != draw:
                draws[code] = draw
                changed.append((key, code))
    if changed:
        write_archive(archived, root, history_refs=refs)
        if read_archive(root) != archived:
            raise ValueError("ITF archive verification failed")
    elif refs:
        save_history(archived, root, read_index(root), refs=refs)
    return changed, problems


def merge_published(events, problems):
    """Include checked public snapshot backups when the original sheet is unavailable."""
    path = CACHE / "public-draws.json"
    if not path.exists():
        return
    for key, event in load(path).items():
        edition = events.setdefault(key, event)
        for code, draw in event["draws"].items():
            edition["draws"].setdefault(code, draw)
            problems.pop(f"{key}:{code}", None)


def build(root=ROOT):
    events, problems = {}, {}
    previous = read_archive(root)
    build_wta(events, problems)
    build_itf(events, problems, previous)
    merge_published(events, problems)
    for key, entry in previous.items():
        updated = events.setdefault(key, entry)
        for code, draw in entry["draws"].items():
            current = updated["draws"].setdefault(code, draw)
            if key.startswith("wta-") and current is not draw:
                # A later rebuild may have fewer entry codes than the verified archive.
                apply_wta_entries(current, {str(p[0]): p[4] for p in draw[0] if p and len(p) > 4})
    write_archive(events, root, history_refs=saved_references(CACHE))
    save(CACHE / "build-problems.json", problems)
    counts = Counter((key.split("-")[0], code) for key, entry in events.items() for code in entry["draws"])
    print("Editions", len(events), "draws", dict(counts), "unresolved", len(problems))
    print("Bytes", sum(f.stat().st_size for f in root.glob("*.json.gz")))
    print("Review", Counter(problems.values()).most_common(8))


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--root", type=Path, default=ROOT)
    args = parser.parse_args()
    build(args.root)


if __name__ == "__main__":
    main()
