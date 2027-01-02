"""Import one season of women's ITF singles from the public tournament pages into a local archive."""
from __future__ import annotations

import argparse
import re
import time
from collections import Counter, defaultdict
from pathlib import Path

from selenium import webdriver
from selenium.common.exceptions import TimeoutException, WebDriverException
from selenium.webdriver.chrome.service import Service

from canonical_data import PlayerIdentityIndex, load_player_rows
from cloudflare.build_draw_archive import itf_draw, itf_edition, itf_rounds, score_is_enrichment
from cloudflare.draw_archive import ROOT, bracket, check_draw, read_archive, write_archive
from cloudflare.draw_archive_browser import INTERVAL, capture
from cloudflare.draw_archive_itf import SOURCE, event_key
from cloudflare.draw_archive_sources import CACHE, PublisherUnavailable, load, save
from cloudflare.match_history import add_references, itf_references, read_history, results, season
from time_utils import utc_now

# These sheets record a retirement or a default without any games. The earlier results feed used W/O.
REVIEWED_STATUSES = {
    "1174660764": "RET",  # Monastir, Cadar / Salden
    "1176470782": "RET",  # Santa Margherita di Pula, Benoit / Lew Yan Foon
    "1179770580": "DEF",  # Hong Kong, Cheung / Ji
    "1180351971": "DEF",  # Tianjin, Wang / Sun
    "1180344537": "RET",  # Grodzisk Mazowiecki, Brune Olsen / Waliszewska
    "1181548132": "DEF",  # Huntsville, Crump / Webster
    "1181548134": "DEF",  # Huntsville, Iyengar / Atway
    "1182864856": "RET",  # Caldas da Rainha, Korneeva / Martic
    "1182939616": "DEF",  # Santa Margherita di Pula, Mariani / Caramelli
}


def calendar_events(directory, year):
    """Monthly ITF calendars overlap when a tournament spans two months."""
    events = {}
    for month in range(1, 13):
        page = load(directory / f"calendar-{year}-{month:02}.json")
        if len(page["items"]) != page["totalItems"]:
            raise ValueError(f"Incomplete ITF calendar for {year}-{month:02}")
        for item in page["items"]:
            key = event_key(item)
            # December can include the first week of the next ITF season.
            if not key.startswith("w-itf-") or item.get("tourStatusCode") == "CN" or item["year"] != year:
                continue
            if season(key, item) != year or item.get("tennisCategoryCode") != "WT":
                raise ValueError(f"Unexpected edition {key}")
            event = {"name": item["tournamentName"], "country": item["hostNationCode"],
                     "surface": item["surfaceDesc"], "start": item["startDate"][:10],
                     "end": item["endDate"][:10], "tournamentLink": item["tournamentLink"]}
            if events.setdefault(key, event) != event:
                raise ValueError(f"Conflicting calendar rows for {key}")
    return events


def previous_results(root, year):
    """Index the earlier results by tournament and match ID, independent of display names."""
    events, players, matches, _ = read_history(root, year)
    ids = {}
    results_by_draw = defaultdict(dict)
    for row in matches:
        event = events[row[0]]
        if not event[0].startswith(("legacy-itf-", "w-itf-", "itf-")):
            continue
        tid = event[6]
        identity = (event[1], event[2])
        if ids.setdefault(identity, tid) != tid:
            raise ValueError(f"Ambiguous ITF edition {identity}")
        winner, loser = (players[i][0].split(":", 1)[1] for i in row[3:5])
        records = results_by_draw[tid, row[1]]
        if row[7] in records:
            raise ValueError(f"Duplicate archived ITF match {row[7]}")
        records[row[7]] = (winner, loser, row[5])
    return ids, results_by_draw


def score_key(score):
    compact = re.sub(r"(?<!\d)(\d)-(\d)(?!\d)", r"\1\2", score.upper()).rstrip(".")
    return " ".join(compact.split())


def huamantla_qualifying(data):
    """Holmberg appears only in QR2. The preceding double bye leaves her exact slot unknown."""
    rounds = itf_rounds(data)
    if len(rounds) != 2 or len(rounds[0]) != 16 or len(rounds[1]) != 8:
        raise ValueError("Unexpected Huamantla qualifying structure")
    first, second = rounds[0][12], rounds[1][6]
    if (first[0] != 1182978655 or first[1] != [None, None] or first[4] is not True
            or second[0] != 1182978641 or second[2:4] != [1, "W/O"]
            or [p and p["itf_id"] for p in second[1]] != [800660458, 800694423]):
        raise ValueError("Unexpected Huamantla walkover")
    first[1][0] = second[1][0]
    first[2] = 0
    return [*bracket("itf", rounds, "QS"), [], "reconstructed"]


def verify_sheet(sheet, previous):
    """Reject missing results or changed opponents before replacing any legacy rows."""
    info = sheet["info"]
    code = info["type"]
    if info["key"] == "w-itf-mex-2024-005" and code == "QS":
        draw = huamantla_qualifying(sheet["data"])
    else:
        draw = itf_draw(sheet["data"], code)
    check_draw(draw, code)
    tid, refs = itf_references(sheet)
    matches = {}
    for _, winner, loser, score in results(draw, code):
        pair = (code, str(winner[0]), str(loser[0]))
        _, match_id = refs[pair]
        if not match_id or match_id in matches:
            raise ValueError("Missing or repeated ITF match ID")
        matches[match_id] = (*pair[1:], score)
    identities = None
    for match_id, old in previous.get((tid, code), {}).items():
        new = matches.get(match_id)
        if not new:
            raise ValueError(f"Missing or conflicting players for match {match_id}")
        if new[:2] != old[:2]:
            if identities is None:
                identities = PlayerIdentityIndex(load_player_rows(ROOT.parent / "data/player_aliases_wta_itf.json"))
            for earlier, current in zip(old[:2], new[:2], strict=True):
                if earlier == current:
                    continue
                owner = identities.by_itf_id.get(current)
                if not owner or owner.itf_id != current or earlier not in owner.additional_itf_ids:
                    raise ValueError(f"Missing or conflicting players for match {match_id}")
        if old[2] == "W/O" and new[2] == REVIEWED_STATUSES.get(match_id):
            continue
        if not score_is_enrichment(score_key(old[2]), score_key(new[2])):
            raise ValueError(f"Score differs for match {match_id}: {old[2]} / {new[2]}")
    return draw, (tid, refs), len(matches)


def cache_sheet(sheet):
    info = sheet["info"]
    path = SOURCE / f"itf-{info['event_id']}_{info['type'][0]}_0.json"
    if path.exists() and load(path)["info"]["key"] != info["key"]:
        raise ValueError("ITF tournament ID already belongs to a different edition")
    save(path, sheet)
    return path


def apply_event(root, archive, key, sheets, previous, report):
    refs = {}
    updates = {}
    for sheet in sheets:
        code = sheet["info"]["type"]
        label = f"{key}:{code}"
        try:
            draw, reference, count = verify_sheet(sheet, previous)
            add_references(refs, key, *reference)
            updates[code] = draw
            report[label] = {"status": "verified", "matches": count, "id": reference[0]}
        except (ValueError, KeyError, TypeError) as exc:
            report[label] = {"status": "review", "error": str(exc)}
    if not updates:
        return
    # Use the archive schema, which excludes the calendar's browser navigation link.
    edition_key, edition = itf_edition(sheets[0]["info"])
    if edition_key != key:
        raise ValueError(f"Unexpected edition {edition_key} for {key}")
    entry = archive.setdefault(key, edition)
    entry["draws"].update(updates)
    write_archive(archive, root, history_refs=refs)


def collect(browser, root, year, directory):
    archive = read_archive(root)
    ids, previous = previous_results(root, year)
    events = calendar_events(directory, year)
    report_path = directory / "progress.json"
    report = load(report_path) if report_path.exists() else {}
    print(f"{year}: {len(events)} ITF tournaments, {len(ids)} with earlier results", flush=True)
    next_request = 0.0
    for key, event in sorted(events.items(), key=lambda item: (item[1]["start"], item[0])):
        tid = ids.get((event["name"], event["start"]))
        pending = [code for code in ("MDS", "QS") if code not in archive.get(key, {}).get("draws", {})]
        if not pending:
            continue
        sheets = []
        if tid:
            for code in pending[:]:
                path = SOURCE / f"itf-{tid}_{code[0]}_0.json"
                if path.exists():
                    sheet = load(path)
                    if sheet["info"]["key"] != key:
                        raise ValueError(f"Wrong saved tournament for {key}")
                    sheets.append(sheet)
                    pending.remove(code)
        pending = [code for code in pending if report.get(f"{key}:{code}", {}).get("status") != "review"]
        timeouts = 0
        while pending:
            time.sleep(max(0, next_request - time.monotonic()))
            print(utc_now().isoformat(), key, event["name"], *pending, flush=True)
            next_request = time.monotonic() + INTERVAL
            try:
                for sheet in capture(browser, key, event, tid, pending):
                    cache_sheet(sheet)
                    sheets.append(sheet)
                    tid = sheet["info"]["event_id"]
                    pending.remove(sheet["info"]["type"])
            except (PublisherUnavailable, WebDriverException) as exc:
                if isinstance(exc, TimeoutException):
                    timeouts += 1
                    if timeouts >= 2:
                        for code in pending:
                            report[f"{key}:{code}"] = {"status": "unavailable", "error": "No draw response"}
                        break
                print(f"{type(exc).__name__}: retrying in {INTERVAL}s", flush=True)
                next_request = time.monotonic() + INTERVAL
            except (ValueError, KeyError) as exc:
                for code in pending:
                    report[f"{key}:{code}"] = {"status": "review", "error": str(exc)}
                break
        apply_event(root, archive, key, sheets, previous, report)
        save(report_path, report)
        print(Counter(item["status"] for item in report.values()), flush=True)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("year", type=int)
    parser.add_argument("--root", type=Path, required=True)
    parser.add_argument("--driver", type=Path, required=True)
    args = parser.parse_args()
    directory = CACHE / f"itf-{args.year}"
    options = webdriver.ChromeOptions()
    options.add_argument("--headless=new")
    options.set_capability("goog:loggingPrefs", {"performance": "ALL"})
    with webdriver.Chrome(service=Service(str(args.driver)), options=options) as browser:
        browser.set_page_load_timeout(25)
        collect(browser, args.root, args.year, directory)


if __name__ == "__main__":
    main()
