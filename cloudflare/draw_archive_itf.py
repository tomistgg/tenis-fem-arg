"""Discover ITF women's singles editions and preserve their original draw sheets."""
from __future__ import annotations

import csv
import re
from collections import defaultdict
from datetime import datetime, timedelta
from pathlib import Path

import requests

from cloudflare.draw_archive import read_archive
from cloudflare.draw_archive_sources import CACHE, FIRST_YEAR, ITF, Source, load, save
from utils import expand_gs_calendar_cache

SOURCE = CACHE / "source"
FIRST_SLAM_YEAR = 1884
KEY = re.compile(r"w-(?:itf|witf|sl|ol)-[a-z0-9-]+$")
TYPES = {"M": "MDS", "Q": "QS"}
ITF_REQUEST_INTERVAL_SECONDS = 30

# Keep each reviewed sheet independently of the other draw at the same event.
RETAINED_DRAWS = {
    # The 1980 sheet omits Latham's opponent. The 1981 sheet ends two matches at 6-6.
    "w-sl-usa-01a-1980": ("MDS",),
    "w-sl-usa-01a-1981": ("MDS",),
    # The Australian Open qualifying printout records defaults for Pleming and Seemann.
    "w-sl-aus-01a-1991": ("QS",),
    # The archived bracket order takes precedence over the ITF match slots.
    "w-sl-gbr-01a-1991": ("MDS",),
    "w-sl-aus-01a-1992": ("QS",),
    "w-sl-aus-01a-1993": ("QS",),
    "w-sl-gbr-01a-1993": ("MDS",),
    "w-sl-usa-01a-1993": ("MDS", "QS"),
    "w-sl-aus-01a-1994": ("MDS",),
    "w-sl-gbr-01a-1994": ("MDS", "QS"),
    "w-sl-usa-01a-1994": ("MDS", "QS"),
    "w-sl-aus-01a-1995": ("QS",),
    "w-sl-gbr-01a-1995": ("MDS",),
    "w-sl-gbr-01a-1997": ("MDS", "QS"),
    "w-sl-usa-01a-1999": ("MDS", "QS"),
    "w-sl-aus-01a-2000": ("MDS", "QS"),
    "w-sl-gbr-01a-2000": ("QS",),
    "w-sl-usa-01a-2000": ("MDS", "QS"),
    # Huamantla's sheet omits Holmberg in QR1 but records her QR2 walkover.
    "w-itf-mex-2024-005": ("QS",),
    # Australian Open retirements and Sakatsume's tiebreak, and Zhu's Wimbledon score.
    "w-sl-aus-2026-001": ("QS",),
    "w-sl-gbr-2026-001": ("QS",),
}


def keep_archived_draw(archived, key, code):
    return code in RETAINED_DRAWS.get(key, ()) and code in archived.get(key, {}).get("draws", {})


def event_key(item):
    return str(item.get("tournamentKey") or item.get("tournamentLink", "")).strip("/").split("/")[-1].lower()


def saved_events(today):
    """Use saved tournament references for discovery, never to infer bracket positions."""
    seed = {}
    for row in load(Path("data/wta_missing_tournaments.json")):
        name, link, category, dates, _, surface, _ = row
        if category not in ("SL", "OL"):
            continue
        key = event_key({"tournamentLink": link})
        start, end = dates.split(" to ")
        finish = datetime.strptime(end, "%d %b %Y").date()
        start_day = datetime.strptime(f"{start} {finish.year}", "%d %b %Y").date()
        if start_day > finish:
            start_day = start_day.replace(year=start_day.year - 1)
        seed[key] = {"tournamentName": name, "tournamentKey": key, "startDate": start_day.isoformat(),
                     "endDate": finish.isoformat(), "surfaceDesc": surface, "hostNationCode": key.split("-")[2].upper()}
    for file in ("olympic_games.json", "current_gs.json"):
        for row in expand_gs_calendar_cache(load(Path("data") / file)):
            key = event_key(row)
            if key not in seed:
                seed[key] = {**row, "tournamentKey": key, "hostNationCode": key.split("-")[2].upper()}
    # The WTA calendar provides dates for identifying the corresponding ITF edition.
    # Only an ITF response can supply the draw.
    slams = {901: "aus", 903: "fra", 904: "gbr", 905: "usa"}
    for year in range(FIRST_YEAR, today.year + 1):
        for path in CACHE.glob(f"wta-{year}-[0-9]*.json"):
            for row in load(path)["content"]:
                group = row["tournamentGroup"]
                if row["level"] != "Grand Slam" or group["id"] not in slams:
                    continue
                if str(year) in str(group.get("metadata", {}).get("cancelledSeasons", "")):
                    continue
                country = slams[group["id"]]
                key = f"w-sl-{country}-{year}-001"
                seed[key] = {"tournamentName": group["name"].title(), "tournamentKey": key,
                             "startDate": row["startDate"], "endDate": row["endDate"],
                             "surfaceDesc": row["surface"], "hostNationCode": country.upper()}
    calendar = SOURCE / "itf_calendar_cache.json"
    if calendar.exists():
        for row in load(calendar)["items"]:
            seed[event_key(row)] = row
    return {key: item for key, item in seed.items() if eligible(item, today)}


def eligible(item, today):
    key = event_key(item)
    return bool(KEY.fullmatch(key) and (key.startswith(("w-sl-", "w-ol-")) or item["startDate"][:4] >= "2016")
                and key != "w-sl-gbr-2020-001"
                and item.get("status", "").lower() not in ("cancelled", "canceled")
                and item.get("endDate", item["startDate"])[:10] < (today - timedelta(days=1)).isoformat())


def calendar(source, year):
    events = []
    total = None
    while total is None or len(events) < total:
        path = CACHE / f"itf-calendar-{year}-{len(events)}.json"
        data = load(path) if path.is_file() else source.get(ITF + "GetCalendar", {
            "circuitCode": "WT", "searchString": "", "skip": len(events), "take": 125,
            "dateFrom": f"{year}-01-01", "dateTo": f"{year}-12-31", "isOrderAscending": "true",
            "orderField": "startDate",
        })
        page = data["items"]
        count = data["totalItems"]
        if not isinstance(page, list) or not isinstance(count, int) or count < len(events) + len(page):
            raise ValueError(f"Invalid ITF calendar for {year}")
        if (total is not None and count != total) or (not page and count > len(events)):
            raise ValueError(f"Incomplete ITF calendar for {year}")
        if not path.exists():
            save(path, data)
        total = count
        events.extend(page)
    return events


def filters(source, key):
    path = CACHE / f"filters-{key}.json"
    data = load(path) if path.is_file() else source.get(ITF + "GetEventFilters", {"tournamentKey": key})
    tid = str(data["tournamentId"])
    if not tid.isdecimal() or data.get("circuitCode", "WT") != "WT":
        raise ValueError(f"Wrong ITF tournament for {key}")
    singles = next((f for f in data["filters"] if f["valueCode"] == "S"), {})
    codes = {f["valueCode"] for f in singles.get("subFilter", [])} & TYPES.keys()
    if not codes:
        raise ValueError(f"No women's singles draw listed for {key}")
    if not path.exists():
        save(path, {"tournamentId": tid, "filters": [singles]})
    return tid, sorted(codes)


def known_slam_ids(archived, path):
    """Reuse an unambiguous ITF ID from a match in the tournament or its qualifying week."""
    if not path.is_file():
        return {}
    candidates = defaultdict(set)
    with path.open(encoding="utf-8-sig", newline="") as stream:
        for row in csv.DictReader(stream):
            tid = row["tournamentId"]
            if tid.isdecimal():
                candidates[row["tournamentName"].casefold(), row["date"][:4]].add((row["date"], tid))
    result = {}
    for key, event in archived.items():
        if not key.startswith("w-sl-"):
            continue
        start = datetime.fromisoformat(event["start"])
        earliest = (start - timedelta(days=7)).date().isoformat()
        matches = candidates[event["name"].casefold(), event["start"][:4]]
        ids = {tid for day, tid in matches if earliest <= day <= event["end"]}
        if len(ids) == 1:
            result[key] = ids.pop()
    return result


def get_sheet(source, event, tid, code, week):
    key = event_key(event)
    scope = f"{tid}_{code}_{week}"
    path = SOURCE / f"itf-{scope}.json"
    if path.is_file():
        if load(path)["info"]["key"] != key:
            raise ValueError(f"Conflicting ITF tournament {scope}")
        return path
    major = key.startswith(("w-ol-", "w-sl-"))
    params = {"eventClassificationCode": code, "matchTypeCode": "S", "tourType": "WT" if major else "N",
              "tournamentId": tid, "weekNumber": week}
    if major:
        params["circuitCode"] = "WT"
    data = source.get(ITF + "GetDrawsheet", params)
    if not data.get("koGroups") and not data.get("rrGroups"):
        raise ValueError(f"Empty ITF draw {scope}")
    info = {"key": key, "event_id": tid, "type": TYPES[code], "name": event["tournamentName"],
            "source": ITF + "GetDrawsheet", "params": params,
            "start_date": event["startDate"][:10], "end_date": event.get("endDate", event["startDate"])[:10],
            "country": event.get("hostNationCode", ""), "surface": event.get("surfaceDesc", ""),
            "level": event.get("category", ""), "week_number": week}
    save(path, {"info": info, "data": data})
    return path


def compare_slam_sheet(path, archived, key, code):
    """Keep the original ITF response and record the result of its comparison immediately."""
    from cloudflare.build_draw_archive import itf_draw

    report_path = CACHE / "itf-slam-review.json"
    report = load(report_path) if report_path.exists() else {}
    previous = archived.get(key, {}).get("draws", {}).get(code)
    review = {"sheet": path.name}
    if keep_archived_draw(archived, key, code):
        report[f"{key}:{code}"] = {**review, "status": "archive_retained"}
        save(report_path, report)
        return
    try:
        draw = itf_draw(load(path)["data"], code)
    except (ValueError, KeyError) as exc:
        review.update(status="invalid", error=str(exc))
    else:
        if previous is None:
            review["status"] = "new"
        elif draw == previous:
            review["status"] = "matched"
        else:
            review["status"] = "different"
            review["roster_differs"] = draw[0] != previous[0]
            review["rounds_differ"] = draw[1] != previous[1]
    report[f"{key}:{code}"] = review
    save(report_path, report)


def slam_checks(archived, events):
    """Keep archived editions eligible for an ITF check until their singles sheets match."""
    verified = set()
    for path in CACHE.glob("majors-itf-*.json"):
        for key, entry in load(path).items():
            saved = archived.get(key, {}).get("draws", {})
            verified.update((key, code) for code, draw in entry["draws"].items() if saved.get(code) == draw)

    checks = set()
    for key, entry in archived.items():
        if not key.startswith("w-sl-"):
            continue
        # Older editions may only have a reference in the archive itself.
        if key not in events:
            events[key] = {
                "tournamentKey": key, "tournamentName": entry["name"], "startDate": entry["start"],
                "endDate": entry["end"], "hostNationCode": entry["country"], "surfaceDesc": entry["surface"],
            }
        checks.update((key, code) for code in entry["draws"]
                      if (key, code) not in verified and not keep_archived_draw(archived, key, code))
    return checks


def collect_pending(source, events, archived, failures, checks=(), *, fill_archive=False, slam_ids=None):
    """Fetch missing and reconstructed draws, and recheck Grand Slam sheets from other sources."""
    for key, row in events.items():
        weeks = (1, 2) if "multi-week" in row.get("category", "").lower() else (0,)
        # The 2020 US Open had no qualifying tournament.
        main_only = key.startswith("w-ol-") or key == "w-sl-usa-2020-001"
        expected = ("M",) if main_only else ("M", "Q")
        pending = []
        for week in weeks:
            edition = f"{key}-week-{week}" if week else key
            draws = archived.get(edition, {}).get("draws", {})
            pending.extend((code, week) for code in expected
                           if not keep_archived_draw(archived, edition, TYPES[code])
                           and (TYPES[code] not in draws or len(draws[TYPES[code]]) == 4
                                or (edition, TYPES[code]) in checks))
        if not pending:
            continue
        try:
            if slam_ids and key in slam_ids and all(TYPES[code] in archived[key]["draws"] for code, _ in pending):
                tid, codes = slam_ids[key], expected
            else:
                tid, codes = filters(source, key)
        except (requests.RequestException, ValueError, KeyError) as exc:
            failures[key] = str(exc)[:160]
            save(CACHE / "itf-problems.json", failures)
            continue
        for code, week in pending:
            if code not in codes:
                if (key, TYPES[code]) in checks:
                    failures[f"{key}:{code}:{week}"] = "ITF did not list this singles draw"
                continue
            try:
                path = get_sheet(source, row, tid, code, week)
                if key.startswith("w-sl-"):
                    compare_slam_sheet(path, archived, key, TYPES[code])
                if fill_archive:
                    from cloudflare.build_draw_archive import fill_itf_archive

                    changed, problems = fill_itf_archive(archived, [path])
                    failures.update(problems)
                    if changed:
                        print("Archived", key, TYPES[code], flush=True)
                    elif key.startswith("w-sl-"):
                        print("Checked", key, TYPES[code], flush=True)
            except (requests.RequestException, ValueError, KeyError) as exc:
                failures[f"{key}:{code}:{week}"] = str(exc)[:160]
        save(CACHE / "itf-problems.json", failures)


def collect_itf(today, *, verify_sources=False, fill_archive=False, retry=False):
    source = Source("itf", ITF_REQUEST_INTERVAL_SECONDS, retry=retry)
    SOURCE.mkdir(parents=True, exist_ok=True)
    events = saved_events(today)
    saved = CACHE / "itf-events.json"
    if saved.is_file():
        events.update({key: row for key, row in load(saved).items() if eligible(row, today)})
    archived = read_archive()
    checks = slam_checks(archived, events)
    slam_ids = known_slam_ids(archived, Path("data/gs_matches_arg.csv"))
    save(saved, events)
    failures = {}
    # Known editions can be collected even when calendar discovery is unavailable.
    ordered = sorted(events.items(), key=lambda item: (
        item[0].startswith("w-sl-"), item[0].startswith("w-itf-arg-"),
        item[0].startswith("w-ol-"), item[1]["startDate"]
    ), reverse=True)
    collect_pending(source, dict(ordered), archived, failures, checks, fill_archive=fill_archive, slam_ids=slam_ids)
    if verify_sources:
        # A match with a historical export only proves equality. Retrieve the ITF
        # sheet itself after checking the disputed or missing records first.
        remaining = {(key, code) for key, entry in archived.items() if key.startswith("w-sl-")
                     for code in entry["draws"] if (key, code) not in checks}
        slams = {key: event for key, event in ordered if key.startswith("w-sl-")}
        collect_pending(source, slams, archived, failures, remaining, fill_archive=fill_archive, slam_ids=slam_ids)
    for year in range(today.year, FIRST_SLAM_YEAR - 1, -1):
        try:
            rows = calendar(source, year)
            discovered = {event_key(row): row for row in rows if eligible(row, today)}
            new = {key: row for key, row in discovered.items() if key not in events}
            events.update(discovered)
            save(saved, events)
        except (requests.RequestException, ValueError, KeyError) as exc:
            failures[str(year)] = str(exc)[:160]
            save(CACHE / "itf-problems.json", failures)
            continue
        collect_pending(source, new, archived, failures, fill_archive=fill_archive)
        print("ITF season", year, len(new), "new events", len(failures), "exceptions", flush=True)
