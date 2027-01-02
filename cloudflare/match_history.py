"""Build compact, searchable singles histories from saved draws and local season files."""
from __future__ import annotations

import argparse
import csv
import gzip
import hashlib
import json
import re
from collections import Counter, defaultdict
from datetime import datetime
from pathlib import Path

from canonical_data import PlayerIdentityIndex, load_player_rows, normalized_name
from cloudflare.draw_archive import ROOT, compact, read_archive, read_index, write_bytes

VERSION = 1
HISTORY = "history"
INDEX = "index.json.gz"
WTA_ROUNDS = {"1": "QR1", "2": "QR2", "3": "QR3", "8": "Round Robin",
              "9": "QF", "10": "SF", "12": "F"}
LEGACY_WTA = "wta-legacy"


def season(key, event):
    parts = key.split("-")
    if key.startswith(("itf-", "wta-")):
        return int(parts[1])
    if key.startswith("w-sl-"):
        return int(parts[4] if parts[3] == "01a" else parts[3])
    if key.startswith("w-itf-") and key != "w-itf-ken-2025-003":
        # Older ITF page keys use the edition before the year (w-itf-tha-01a-2024).
        return int(parts[3] if parts[3].isdigit() and len(parts[3]) == 4 else parts[4])
    return int(event["end"][:4])


def round_name(code, size, number):
    if code == "QS":
        return f"QR{number}"
    remaining = size >> (number - 1)
    return {2: "F", 4: "SF", 8: "QF"}.get(remaining, f"R{remaining}")


def results(draw, code):
    """Follow both sides through the bracket, including walkovers but excluding byes."""
    players, rounds = draw[:2]
    held = players
    for number, row in enumerate(rounds, 1):
        advanced = []
        for slot, result in enumerate(row):
            pair = held[2 * slot:2 * slot + 2]
            if result:
                side, score = result
                yield round_name(code, len(players), number), pair[side], pair[1 - side], score
                advanced.append(pair[side])
            else:
                advanced.append((pair[0] or pair[1]) if result is None else None)
        held = advanced
    for label, winner, loser, score in (draw[2] if len(draw) > 2 else []):
        yield label, players[winner - 1], players[loser - 1], score


def provider(key):
    if key.startswith("wta-"):
        return "wta"
    if key.startswith("legacy-wta-"):
        return LEGACY_WTA
    return "itf"


def player_key(source, identifier):
    if str(identifier).startswith("crt-"):
        return f"archive:{identifier}"
    return f"{source}:{identifier}"


class Season:
    """A match is stored once. Each player indexes it by its position in matches."""

    def __init__(self, identities):
        self.identities = identities
        self.events = []
        self.players = []
        self.matches = []
        self.by_player = defaultdict(list)
        self.event_ids = {}
        self.player_ids = {}

    def event(self, row):
        key = row[0]
        if key not in self.event_ids:
            self.event_ids[key] = len(self.events)
            self.events.append(row)
        return self.event_ids[key]

    def player(self, source, player):
        pid, name, country = player[:3]
        key = player_key(source, pid)
        if key not in self.player_ids:
            identity = None
            if source == LEGACY_WTA:
                candidate = self.identities.resolve("wta", name=name)
                if candidate and country and candidate.country == country:
                    identity = candidate
            elif not key.startswith("archive:"):
                identity = self.identities.resolve(source, player_id=pid)
            label = identity.presentation_name if identity else name
            canonical = identity.player_key if identity else key
            self.player_ids[key] = len(self.players)
            self.players.append([key, label, country, canonical])
        return self.player_ids[key]

    def add(self, event, code, rnd, winner, loser, score, day="", match_id=""):
        source = provider(self.events[event][0])
        winner_pos, loser_pos = self.player(source, winner), self.player(source, loser)
        if winner_pos == loser_pos or not score:
            raise ValueError(f"Unresolved singles result in {self.events[event][0]}")
        details = []
        for player in (winner, loser):
            seed = player[3] if len(player) > 3 else ""
            entry = player[4] if len(player) > 4 else ""
            details.extend([seed, entry])
        row = [event, code, rnd, winner_pos, loser_pos, score, day, match_id, *details]
        while not row[-1]:
            row.pop()
        for pos in (winner_pos, loser_pos):
            key, _, _, canonical = self.players[pos]
            self.by_player[key].append(len(self.matches))
            if canonical != key:
                self.by_player[canonical].append(len(self.matches))
        self.matches.append(row)

    def payload(self):
        return [VERSION, self.events, self.players, self.matches, dict(self.by_player)]


def legacy_rows(directory, year, source):
    """Older ITF dates identify the tournament week. The 2002 export uses commas."""
    path = directory / f"{source}_matches_{year}.csv"
    with path.open(encoding="utf-8-sig", newline="") as stream:
        reader = csv.DictReader(stream, delimiter="," if source == "itf" and year == 2002 else ";")
        for row in reader:
            if not all(row[f"{side}Name"] and row[f"{side}Id"] not in ("", "Unknown")
                       for side in ("winner", "loser")):
                continue
            if source == "wta" and re.search(
                r"Australian Open|U\.S\. Open|Wimbledon|French Open|Roland Garros|Olympic|Fed Cup|United Cup",
                row["tournamentName"], re.I,
            ):
                continue
            yield row


def legacy_date(value):
    value = value[:10]
    return datetime.strptime(value, "%d/%m/%Y").date().isoformat() if "/" in value else value


def import_legacy(season_data, directory, year, source, covered):
    rows = defaultdict(list)
    for row in legacy_rows(directory, year, source):
        # Early ITF circuits reused a tournament ID for several consecutive weeks.
        week = legacy_date(row["date"]) if source == "itf" else ""
        rows[row["tournamentId"], week].append(row)
    for (tid, week), matches in rows.items():
        first = matches[0]
        days = {legacy_date(row["date"]) for row in matches}
        last_pre_quarter = max((int(row["roundId"]) for row in matches if row["roundId"] in ("4", "5", "6", "7")),
                               default=0)
        key = f"legacy-{source}-{year}-{tid}"
        if week:
            key += f"-{week}"
        event = [key, first["tournamentName"], min(days), max(days), first["tournamentCountry"],
                 first["surface"], tid, first.get("tournamentCategory") or "WTA"]
        for row in matches:
            rnd = row["roundId"]
            if source == "itf":
                code = "QS" if row["draw"] == "Q" else "MDS"
                label = f"QR{rnd}" if code == "QS" else row["roundDesc"]
            else:
                code = "QS" if rnd in ("1", "2", "3") else "MDS"
                label = WTA_ROUNDS.get(rnd) or f"R{16 << (last_pre_quarter - int(rnd))}"
            if (source, tid, code) in covered:
                continue
            players = [[row[side + "Id"], row[side + "Name"], row[side + "Country"],
                        row.get(side + "Seed", ""), row.get(side + "Entry", "")]
                       for side in ("winner", "loser")]
            score = row["result"]
            status = row.get("resultStatusDesc")
            if status == "Walkover":
                score = "W/O"
            elif status in ("Retired", "Default") and not re.search(r"ret|def", score, re.I):
                score += " RET" if status == "Retired" else " DEF"
            day = legacy_date(row["date"]) if source == "wta" and len(days) > 1 else ""
            season_data.add(season_data.event(event), code, label, *players, score, day, row["matchId"])


def read_history_index(root):
    path = root / HISTORY / INDEX
    if not path.is_file():
        return {}
    version, years = json.loads(gzip.decompress(path.read_bytes()))
    if version != VERSION:
        raise ValueError("Unsupported match history version")
    return years


def read_history(root, year, index=None):
    if not re.fullmatch(r"\d{4}", str(year)):
        raise ValueError("Invalid history season")
    entry = (index if index is not None else read_history_index(root))[str(year)]
    body = (root / HISTORY / f"{year}.json.gz").read_bytes()
    if hashlib.sha256(body).hexdigest() != entry[0]:
        raise ValueError(f"Match history hash mismatch for {year}")
    version, events, players, matches, lookup = json.loads(gzip.decompress(body))
    if version != VERSION or len(matches) != entry[1]:
        raise ValueError(f"Match history index mismatch for {year}")
    return events, players, matches, lookup


def match_lookup(root, key, year):
    """Return one player's match rows and their tournament and opponent records."""
    events, players, matches, lookup = read_history(root, year)
    for pos in lookup.get(key, ()):
        row = matches[pos]
        yield events[row[0]], players[row[3]], players[row[4]], row


def itf_references(sheet):
    """Use only the original response, with no schedule or player requests."""
    info, data = sheet["info"], sheet["data"]
    details = {}
    for group in data.get("koGroups", []):
        for rnd in group["rounds"]:
            for match in rnd["matches"]:
                teams = match["teams"]
                winners = [team for team in teams if team.get("isWinner") is True]
                if len(teams) != 2 or len(winners) != 1:
                    continue
                # ITF singles teams may reserve a second, empty slot for doubles.
                sides = [[player for player in team.get("players", []) if player] for team in teams]
                if any(len(side) != 1 for side in sides):
                    continue
                first, second = sides[0][0], sides[1][0]
                winner, loser = (first, second) if teams[0] is winners[0] else (second, first)
                pair = (info["type"], str(winner["playerId"]), str(loser["playerId"]))
                day = str(match.get("playedOn") or match.get("matchDate") or "")[:10]
                details[pair] = (day, str(match.get("matchId") or ""))
    return str(info.get("event_id") or ""), details


def wta_references(rows):
    details = {}
    repeated = set()
    for row in rows:
        if row.get("MatchState") != "F":
            continue
        side = {"2": "A", "3": "B", "4": "A", "5": "B", "6": "A", "7": "B"}.get(str(row.get("Winner")))
        if side is None:
            continue
        code = "QS" if row["MatchID"].startswith("RS") else "MDS"
        winner = str(row.get("PlayerID" + side))
        loser = str(row.get("PlayerID" + ("B" if side == "A" else "A")))
        pair = (code, winner, loser)
        if pair in details:
            repeated.add(pair)
        details[pair] = (str(row.get("MatchTimeStamp") or "")[:10], row["MatchID"])
    for pair in repeated:
        del details[pair]
    return "", details


def add_references(refs, key, source_id, matches):
    previous_id, previous = refs.setdefault(key, (source_id, {}))
    if source_id and previous_id and source_id != previous_id:
        raise ValueError(f"Conflicting source tournament IDs for {key}")
    refs[key] = (source_id or previous_id, previous)
    for pair, (day, match_id) in matches.items():
        old_day, old_id = previous.get(pair, ("", ""))
        previous[pair] = (day or old_day, match_id or old_id)


def saved_references(directory):
    refs = {}
    for path in (directory / "source").glob("itf-*.json"):
        sheet = json.loads(path.read_bytes())
        info = sheet["info"]
        key = info["key"]
        if info.get("week_number"):
            key += f"-week-{info['week_number']}"
        add_references(refs, key, *itf_references(sheet))
    for prefix in ("matches-", "sample-"):
        for path in directory.glob(f"{prefix}*.json"):
            key = "wta-" + path.stem.removeprefix(prefix)
            if key == "wta-2021-2030":
                key = "wta-2021-2014"
            add_references(refs, key, *wta_references(json.loads(path.read_bytes())["matches"]))
    return refs


def saved_dates(archive, refs, path):
    """Reuse exact days already in the points data. The draw remains the source of the result."""
    data = json.loads(path.read_bytes())
    players = data["players"]
    slams = {"901": "aus", "903": "fra", "904": "gbr", "905": "usa"}
    for row, details in zip(data["matches"], data["matchDetails"], strict=True):
        if not details or not details[0]:
            continue
        event = data["events"][row[0]]
        year = event["start"][:4]
        if event["type"] == "GS":
            key = f"w-sl-{slams[event['id']]}-{year}-001"
        elif event["type"] == "WTA":
            key = f"wta-{event['key'].split(':')[2]}-{event['id']}"
        else:
            key = event["key"].removeprefix("itf:")
        if key not in archive:
            continue
        code = {"M": "MDS", "Q": "QS"}.get(row[1])
        field = "wtaIds" if provider(key) == "wta" else "itfIds"
        for winner in players[row[4]].get(field, []):
            for loser in players[row[5]].get(field, []):
                add_references(refs, key, "", {(code, winner, loser): (details[0], "")})


def wta_dates(archive, refs, directory):
    """Older WTA exports have different player IDs. Match both full names and countries within the event."""
    def entrant(name, country):
        if ", " in name:
            last, first = name.split(", ", 1)
            name = f"{first} {last}"
        return normalized_name(name), country

    for year in range(2016, 2026):
        candidates = defaultdict(list)
        for key, event in archive.items():
            if not key.startswith(f"wta-{year}-"):
                continue
            for code, draw in event["draws"].items():
                for _, winner, loser, _ in results(draw, code):
                    pair = (code, entrant(*winner[1:3]), entrant(*loser[1:3]))
                    candidates[pair].append((key, code, str(winner[0]), str(loser[0])))
        for row in legacy_rows(directory, year, "wta"):
            day = legacy_date(row["date"])
            code = "QS" if row["roundId"] in ("1", "2", "3") else "MDS"
            pair = (code, entrant(row["winnerName"], row["winnerCountry"]),
                    entrant(row["loserName"], row["loserCountry"]))
            matches = [(key, *ids) for key, *ids in candidates.get(pair, ())
                       if archive[key]["start"] <= day <= archive[key]["end"]]
            if len(matches) == 1:
                key, *ids = matches[0]
                add_references(refs, key, "", {tuple(ids): (day, "")})


def stored_rows(seed, index, year, refs):
    """Keep earlier season imports and exact match dates when a draw is updated."""
    if str(year) not in index:
        return []
    events, players, matches, _ = read_history(seed, year, index)
    legacy = []
    for row in matches:
        event = events[row[0]]
        key = event[0]
        winner, loser = players[row[3]], players[row[4]]
        ids = [p[0].split(":", 1)[1] for p in (winner, loser)]
        if key.startswith("legacy-"):
            sides = [[ids[i], p[1], p[2], *row[8 + 2 * i:10 + 2 * i]] for i, p in enumerate((winner, loser))]
            legacy.append((event, row[1], row[2], *sides, *row[5:8]))
        else:
            pair = (row[1], *ids)
            if event[6] == "2084":
                pair = (*pair, row[2])
            day = row[6] if len(row) > 6 else ""
            match_id = row[7] if len(row) > 7 else ""
            add_references(refs, key, event[6], {pair: (day, match_id)})
    return legacy


def save_history(archive, root, months, *, refs=None, seed=None, legacy_dir=None):
    """Refresh only affected seasons. The GitHub archive contains its own historical inputs."""
    root = Path(root)
    seed = Path(seed) if seed is not None else root
    current = read_history_index(root)
    previous = read_history_index(seed)
    refs = refs or {}
    grouped = defaultdict(dict)
    for key, event in archive.items():
        grouped[season(key, event)][key] = event
    years = dict(current)
    identities = None
    for year, editions in sorted(grouped.items()):
        stamp = sorted({(event["start"][:7], months[event["start"][:7]][0]) for event in editions.values()})
        signature = hashlib.sha256(compact(stamp)).hexdigest()
        saved = current.get(str(year))
        if saved and saved[2] == signature and legacy_dir is None and not refs.keys() & editions.keys():
            continue
        if identities is None:
            identities = PlayerIdentityIndex(load_player_rows(ROOT.parent / "data/player_aliases_wta_itf.json"))
        history = Season(identities)
        old_refs = {}
        old = stored_rows(root, current, year, old_refs)
        if seed != root and str(year) not in current:
            old = stored_rows(seed, previous, year, old_refs)
        for key in refs.keys() & editions.keys():
            add_references(old_refs, key, *refs[key])
        covered = set()
        for key, event in sorted(editions.items(), key=lambda item: (item[1]["start"], item[0])):
            tid, details = old_refs.get(key, ("", {}))
            if not tid and key.startswith(("itf-", "wta-")):
                tid = key.rsplit("-", 1)[1]
            event_no = history.event([key, event["name"], event["start"], event["end"], event["country"],
                                      event["surface"], tid, provider(key).upper()])
            for code, draw in event["draws"].items():
                if tid:
                    covered.add((provider(key), tid, code))
                played = list(results(draw, code))
                pairs = [(code, str(winner[0]), str(loser[0])) for _, winner, loser, _ in played]
                counts = Counter(pairs)
                for (rnd, winner, loser, score), pair in zip(played, pairs, strict=True):
                    # United Cup opponents can meet again in the knockout stage.
                    day, mid = details.get(pair, ("", "")) if counts[pair] == 1 else ("", "")
                    if tid == "2084":
                        day, mid = details.get((*pair, rnd), (day, mid))
                    if day and not event["start"] <= day <= event["end"]:
                        day = ""
                    history.add(event_no, code, rnd, winner, loser, score, day, mid)
        if legacy_dir is not None and 2000 <= year < 2025:
            import_legacy(history, legacy_dir, year, "itf", covered)
            if year < 2016:
                import_legacy(history, legacy_dir, year, "wta", covered)
        else:
            for event, code, *match in old:
                source = "wta" if event[0].startswith("legacy-wta-") else "itf"
                if (source, event[6], code) not in covered:
                    history.add(history.event(event), code, *match)
        body = compact(history.payload())
        years[str(year)] = [hashlib.sha256(body).hexdigest(), len(history.matches), signature]
        write_bytes(root / HISTORY / f"{year}.json.gz", body)
    write_bytes(root / HISTORY / INDEX, compact([VERSION, years]))


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--seasons", type=Path, help="Local CSV files for older seasons and WTA dates")
    parser.add_argument("--points", type=Path, help="Existing points archive with recorded match dates")
    parser.add_argument("--root", type=Path, default=ROOT)
    args = parser.parse_args()
    archive = read_archive(args.root)
    refs = {}
    if args.seasons:
        wta_dates(archive, refs, args.seasons)
    if args.points:
        saved_dates(archive, refs, args.points)
    for key, details in saved_references(ROOT.parent / ".run_state/draw-archive").items():
        add_references(refs, key, *details)
    save_history(archive, args.root, read_index(args.root), refs=refs, legacy_dir=args.seasons)
    index = read_history_index(args.root)
    print("Seasons", len(index), "singles results", sum(item[1] for item in index.values()))


if __name__ == "__main__":
    main()
