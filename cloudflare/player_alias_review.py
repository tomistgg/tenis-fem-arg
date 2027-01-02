"""Local reviewer for ITF players missing a WTA ID. Save decisions separately from the registry."""
from __future__ import annotations

import argparse
import csv
import hashlib
import json
import re
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import quote

from canonical_data import (
    IGNORED_ITF_IDENTITY_IDS,
    MATCH_SOURCES,
    PlayerIdentityIndex,
    PlayerRecord,
    load_player_rows,
    normalized_name,
)
from cloudflare.draw_aliases import country_key, display_order, player_id
from cloudflare.draw_archive import write_bytes
from cloudflare.draw_archive_wta import slug
from cloudflare.match_history import LEGACY_WTA, provider, read_history, read_history_index
from html_generator import IOC_TO_ISO2

ROOT = Path(__file__).resolve().parents[1]
REGISTRY = ROOT / "data/player_aliases_wta_itf.json"
PAGE = Path(__file__).with_name("player-alias-review.html")
DECISIONS = ROOT / ".run_state/itf-wta-review/decisions.json"
ITF_PROFILES = {
    # The 2026 Blumenau singles schedule links this ID to the Brazilian Masters Tour profile.
    "800202799": "https://www.world.tennis/en/players/silvia-carina-mazzeo/800202799/bra/vt/s/",
    # These ITF profiles use a different country from their WTA records.
    "800652877": "https://www.world.tennis/en/players/silvia-garcia/800652877/irl/wt/s/overview/",
    "800306730": "https://www.world.tennis/en/players/maria-jose-chartier/800306730/usa/wt/s/overview/",
}


def encoded(value):
    return json.dumps(value, ensure_ascii=False, separators=(",", ":")).encode("utf-8")


def country(code):
    code = country_key(code)
    return IOC_TO_ISO2.get(code, code)


def saved_registry(directory):
    """Choose the latest verified release by source date, even if an older file was copied later."""
    manifests = {path: json.loads(path.read_bytes()) for path in directory.glob("published-*.manifest.json")}
    if not manifests:
        return []
    latest = max(manifests, key=lambda path: manifests[path]["sourceFrozenAt"])
    resource = manifests[latest]["resources"]["identities"]
    content = latest.with_name(latest.name.replace(".manifest.json", ".json")).read_bytes()
    if len(content) != resource["bytes"] or hashlib.sha256(content).hexdigest() != resource["sha256"]:
        raise ValueError("The saved WTARG player registry failed its checksum.")
    return json.loads(content)


def singles_evidence(root, wanted):
    """Keep the latest played main draw or WTA singles result, even if a later ITF result was qualifying."""
    evidence = {}
    if not root:
        return evidence
    for year in sorted(read_history_index(root), reverse=True):
        # The local archive collector can replace a season while its index is being updated.
        for attempt in range(3):
            try:
                events, players, matches, lookup = read_history(root, year)
                break
            except ValueError:
                if attempt == 2:
                    raise
                time.sleep(1)
        for key in wanted.intersection(lookup):
            if key in evidence:
                continue
            results = (matches[i] for i in lookup[key])
            rows = [
                match for match in results if re.search(r"[1-9]", match[5])
                and (match[1] == "MDS" or provider(events[match[0]][0]) in {"wta", LEGACY_WTA})
            ]
            if not rows:
                continue
            row = max(rows, key=lambda match: (events[match[0]][2], match[6] if len(match) > 6 else ""))
            event = events[row[0]]
            won = players[row[3]][0] == key
            opponent = players[row[4 if won else 3]][1]
            evidence[key] = {"event": event[1], "week": event[2], "round": row[2],
                             "opponent": opponent, "result": "Won" if won else "Lost", "score": row[5]}
    return evidence


def historical_singles(index, directories, missing):
    """Find played singles outside the draw archive, including older national team ties."""
    evidence = {}
    for filename in MATCH_SOURCES:
        path = next((folder / filename for folder in directories if (folder / filename).is_file()), None)
        if not path:
            continue
        with path.open(encoding="utf-8-sig", newline="") as stream:
            for row in csv.DictReader(stream):
                team = row["matchType"] == "Fed/BJK Cup"
                if team:
                    if row.get("matchOrder") in {"3", "5"} or "/" in row["winnerName"] + row["loserName"]:
                        continue
                elif not (
                    (row["draw"] == "M" and row["matchType"] in {"ITF", "WTA", "GS", "OG"})
                    or (row["draw"] == "Q" and row["matchType"] == "WTA")
                ):
                    continue
                if (not re.search(r"[1-9]", row["result"]) or
                        normalized_name(row.get("resultStatusDesc")) in {"bye", "walkover", "not played"}):
                    continue
                for side, opponent, result in (("winner", "loser", "Won"), ("loser", "winner", "Lost")):
                    identifier = row[side + "Id"]
                    if team:
                        player = index.resolve("bjkc", name=row[side + "Name"])
                        identifier = player.itf_id if player else ""
                    if identifier not in missing or row["date"] <= evidence.get(identifier, {}).get("date", ""):
                        continue
                    evidence[identifier] = {
                        "event": row["tournamentName"], "date": row["date"], "round": row["roundName"],
                        "opponent": row[opponent + "Name"], "result": result, "score": row["result"],
                    }
    return evidence


def directory_players(index, directory):
    """Include the saved WTA directory and all registry IDs, including additional IDs."""
    players = {}
    for row in directory:
        identifier = player_id("wta", row.get("id"))
        name = (row.get("fullName") or "").strip()
        if not identifier or not name:
            continue
        dob = (row.get("dateOfBirth") or "")[:10]
        players[identifier] = {"id": identifier, "name": name, "country": country_key(row.get("countryCode")),
                               "dob": dob if dob != "1753-01-01" else ""}
    for identifier, record in index.by_wta_id.items():
        player = players.setdefault(identifier, {"id": identifier, "name": record.wta_name or record.presentation_name,
                                                  "country": record.country, "dob": record.dob})
        if record.itf_id:
            player["linked"] = record.itf_id
        if record.presentation_name != player["name"]:
            player["alias"] = record.presentation_name
    return players


def review_data(index, directory, history=None, published=(), *, match_dirs=(), decisions=None):
    decisions = decisions or {}
    pending = {record.itf_id: record for record in index.records if record.itf_id and not record.source_ids("wta")}
    wta = directory_players(index, directory)
    # Public display names can repeat. Match by provider ID, preserving reviewed local links and aliases.
    for row in published:
        if not row.get("itf_id"):
            continue
        record = PlayerRecord.from_mapping(row)
        if not record.source_ids("wta"):
            if record.itf_id not in index.by_itf_id:
                pending[record.itf_id] = record
            continue
        # A reviewed correction can move a WTA ID away from the ITF player in an older release.
        if any(identifier in index.by_wta_id and index.by_wta_id[identifier].source_ids("itf")
               and record.itf_id not in index.by_wta_id[identifier].source_ids("itf")
               for identifier in record.source_ids("wta")):
            continue
        for identifier in record.source_ids("itf"):
            pending.pop(identifier, None)
        for identifier in record.source_ids("wta"):
            player = wta.setdefault(identifier, {"id": identifier, "name": record.wta_name or record.presentation_name,
                                                 "country": record.country, "dob": record.dob})
            player.setdefault("linked", record.itf_id)
    for identifier in IGNORED_ITF_IDENTITY_IDS:
        pending.pop(identifier, None)
    # Keep completed reviews visible after their links have been applied to the registry.
    for identifier, wta_id in decisions.items():
        record = index.by_itf_id.get(identifier)
        if wta_id and record and wta_id in record.source_ids("wta"):
            pending[identifier] = record
    by_name = {}
    for player in wta.values():
        for name in (player["name"], player.get("alias", "")):
            if name:
                by_name.setdefault(normalized_name(name), set()).add(player["id"])
    archived = singles_evidence(history, {f"itf:{identifier}" for identifier in pending})
    evidence = {key[4:]: match for key, match in archived.items()}
    evidence.update(historical_singles(index, match_dirs, pending.keys() - evidence.keys()))
    players = []
    for record in pending.values():
        if record.itf_id not in evidence and record.itf_id not in decisions:
            continue
        names = list(dict.fromkeys(display_order(name) for name in record.names()))
        matches = {identifier for name in names for identifier in by_name.get(normalized_name(name), ())}
        candidates = sorted(matches, key=lambda i: (bool(wta[i].get("linked")),
                                                    country(wta[i]["country"]) != country(record.country), i))
        identifier = record.itf_id
        name = display_order(record.itf_name or record.presentation_name)
        url = ITF_PROFILES.get(identifier)
        if not url:
            url = "https://www.world.tennis/en/players/"
            if record.country:
                url += f"{slug(name)}/{identifier}/{record.country.lower()}/wt/s/overview/"
            else:
                url += "?q=" + quote(name)
        players.append({"id": identifier, "name": record.presentation_name, "names": names, "country": record.country,
                        "url": url, "candidates": candidates, "singles": evidence.get(identifier),
                        "applied": bool(record.wta_id)})
    players.sort(key=lambda p: (not p["candidates"], normalized_name(p["name"]), p["id"]))
    codes = {p["country"] for p in players} | {p["country"] for p in wta.values()}
    return {"players": players, "wta": list(wta.values()), "countries": {code: country(code) for code in codes}}


class Review:
    """Store explicit decisions only. A second tab cannot overwrite a newer choice."""

    def __init__(self, data, path):
        self.itf = {row["id"] for row in data["players"] if not row.get("applied")}
        self.wta = {row["id"]: row for row in data["wta"]}
        self.path = path
        self.lock = threading.Lock()
        self.decisions = json.loads(path.read_bytes()) if path.exists() else {}

    def save(self, request):
        if not isinstance(request, dict) or set(request) != {"itf_id", "wta_id", "previous"}:
            raise ValueError("Invalid decision.")
        itf, wta = request["itf_id"], request["wta_id"]
        if not isinstance(itf, str) or itf not in self.itf:
            raise ValueError("Unknown ITF player.")
        # An empty string records a reviewed player without a match. Null undoes the decision.
        if wta is not None and (not isinstance(wta, str) or wta and not player_id("wta", wta)):
            raise ValueError("Enter a numeric WTA ID.")
        with self.lock:
            if self.decisions.get(itf) != request["previous"]:
                raise ValueError("This decision changed in another tab. Reload the page.")
            if wta:
                if self.wta.get(wta, {}).get("linked"):
                    raise ValueError("This WTA ID already belongs to another ITF player.")
                if any(value == wta for key, value in self.decisions.items() if key != itf):
                    raise ValueError("This WTA ID was already selected for another player.")
            updated = self.decisions.copy()
            if wta is None:
                updated.pop(itf, None)
            else:
                updated[itf] = wta
            write_bytes(self.path, encoded(updated) + b"\n")
            self.decisions = updated
            return updated


def serve(data, path, port):
    review = Review(data, path)
    files = {
        "/": ("text/html; charset=utf-8", PAGE.read_bytes()),
        "/players": ("application/json", encoded(data)),
        "/icon.png": ("image/png", (ROOT / "assets/wtarg-app-icon.png").read_bytes()),
        "/regular.woff2": ("font/woff2", (ROOT / "assets/Montserrat-SemiBold.woff2").read_bytes()),
        "/bold.woff2": ("font/woff2", (ROOT / "assets/Montserrat-ExtraBold.woff2").read_bytes()),
    }
    origin = f"http://127.0.0.1:{port}"

    class Handler(BaseHTTPRequestHandler):
        def send(self, content_type, body, status=200):
            self.send_response(status)
            self.send_header("Content-Type", content_type)
            self.send_header("Content-Length", str(len(body)))
            self.send_header("Cache-Control", "no-store")
            self.send_header("X-Content-Type-Options", "nosniff")
            self.send_header("X-Frame-Options", "DENY")
            self.end_headers()
            self.wfile.write(body)

        def do_GET(self):
            if self.headers.get("Host") != f"127.0.0.1:{port}":
                self.send_error(403)
            elif self.path == "/decisions":
                self.send("application/json", encoded(review.decisions))
            elif self.path in files:
                self.send(*files[self.path])
            else:
                self.send_error(404)

        def do_POST(self):
            if (self.path != "/decisions" or self.headers.get("Origin") != origin
                    or self.headers.get("Host") != f"127.0.0.1:{port}"
                    or self.headers.get_content_type() != "application/json"):
                self.send_error(403)
                return
            try:
                length = int(self.headers.get("Content-Length", "0"))
                if not 0 < length <= 1024:
                    raise ValueError("Invalid decision size.")
                result = review.save(json.loads(self.rfile.read(length)))
            except ValueError as exc:
                self.send("application/json", encoded({"error": str(exc)}), 400)
            except OSError:
                self.send("application/json", encoded({"error": "Could not save your decision locally."}), 500)
            else:
                self.send("application/json", encoded(result))

    with ThreadingHTTPServer(("127.0.0.1", port), Handler) as server:
        print(f"{origin}/ — {len(data['players'])} players, {len(data['wta'])} WTA IDs", flush=True)
        server.serve_forever()


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--directory", type=Path, help="Local copy of the WTA player directory")
    parser.add_argument("--history", type=Path, help="Local draw archive for singles match evidence")
    parser.add_argument("--port", type=int, default=8797)
    args = parser.parse_args()
    index = PlayerIdentityIndex(load_player_rows(REGISTRY))
    directory = load_player_rows(args.directory) if args.directory else []
    published = saved_registry(DECISIONS.parent)
    reviewed = json.loads(DECISIONS.read_bytes()) if DECISIONS.exists() else {}
    data = review_data(index, directory, args.history, published,
                       match_dirs=(REGISTRY.parent, ROOT / ".quality-data/data"), decisions=reviewed)
    serve(data, DECISIONS, args.port)


if __name__ == "__main__":
    main()
