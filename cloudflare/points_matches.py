"""Refresh the rolling singles archive from completed official tournaments."""

import json
import os
import sqlite3
import time
from contextlib import closing
from datetime import timedelta
from urllib.parse import urlencode

import requests

from cloudflare.itf_request_audit import audit_itf_browser, enable_itf_browser_audit
from itf_drawsheet_cache import drawsheet_is_complete

WTA_LEVELS = {"WTA 125", "WTA 250", "WTA 500", "WTA 1000", "Finals", "WTA Finals", "Grand Slam"}
WTA_HEADERS = {"Accept": "application/json", "Referer": "https://www.wtatennis.com/", "account": "wta"}
ITF_API = "https://www.world.tennis/tennis/api/TournamentApi/"
SINGLES = {"M": "MDS", "Q": "QS"}


def provider_pages(read, items_key, total_for, page_size):
    rows = []
    total = None
    while True:
        page = read(len(rows), page_size)
        expected = int(total_for(page))
        items = page[items_key]
        if (total is not None and total != expected) or not isinstance(items, list):
            raise ValueError("The official calendar changed during pagination.")
        if len(rows) + len(items) > expected or (not items and len(rows) < expected):
            raise ValueError("The official calendar omitted a page.")
        rows.extend(items)
        if len(rows) == expected:
            return rows
        total = expected


def text(value):
    return str(value or "").strip()


def player(identifier, given, family, country, entry, seed):
    return [text(identifier) if text(identifier) != "0" else "", f"{text(given)} {text(family)}".strip(),
            text(country), text(entry), text(seed)]


def record(edition, draw, identifier, played, rnd, winner, status, sides):
    if not identifier or any(not side[0] for side in sides) or winner not in {1, 2}:
        raise ValueError("An official result is missing a participant or winner.")
    source, key, start, end, number, name, category, surface = edition
    participants = json.dumps([[side] for side in sides], ensure_ascii=False, separators=(",", ":"))
    return (source, key, draw, text(identifier), start, end, played, number, name, category, surface, text(rnd),
            winner, status, "", sides[0][0] or None, sides[1][0] or None, participants, "official")


def wta_edition(event):
    group = event["tournamentGroup"]
    number, start = str(group["id"]), event["startDate"][:10]
    return ("wta", f"{number}:{event['year']}:{start}", start, event["endDate"][:10], number,
            group["name"], text(event.get("level")), text(event.get("surface")))


def wta_singles(event, document):
    edition = wta_edition(event)
    if document.get("tournament", {}).get("startDate", edition[2])[:10] != edition[2]:
        raise ValueError("The WTA returned a different tournament edition.")
    result = []
    matches = [m for m in document["matches"] if m.get("DrawMatchType") == "S"
               and m.get("DrawLevelType") in SINGLES]
    for match in matches:
        draw = SINGLES[match["DrawLevelType"]]
        sides = [player(*(match.get(field + side) for field in ("PlayerID", "PlayerNameFirst", "PlayerNameLast",
                                                                "PlayerCountry", "EntryType", "Seed")))
                 for side in ("A", "B")]
        if any(side[1].casefold() == "bye" for side in sides):
            continue
        code = text(match.get("Winner"))
        score = text(match.get("ScoreString")).upper()
        if match.get("MatchState") != "F":
            if all(side[0] for side in sides):
                raise ValueError("The WTA draw has unfinished singles matches.")
            continue
        winner = {"2": 1, "3": 2, "4": 1, "5": 2, "6": 1, "7": 2}.get(code)
        status = "walkover" if "W/O" in score or code in {"6", "7"} else "completed"
        result.append(record(edition, draw, match.get("MatchID"), text(match.get("MatchTimeStamp"))[:10] or None,
                             match.get("RoundID"), winner, status, sides))
    if not any(row[2] == "MDS" and row[11] == "F" for row in result):
        raise ValueError("The WTA singles final is missing.")
    if any(match["DrawLevelType"] == "Q" for match in matches) and not any(row[2] == "QS" for row in result):
        raise ValueError("The WTA singles qualifying draw is missing.")
    return result


def itf_singles(event, details, read_draw):
    key = event["tournamentKey"].lower()
    number = str(details["tournamentId"])
    edition = ("itf", key, event["startDate"][:10], event["endDate"][:10], number,
               event["tournamentName"], text(event.get("category")), text(event.get("surfaceDesc")))
    draws = {draw["valueCode"] for kind in details["filters"] if kind.get("valueCode") == "S"
             for draw in kind.get("subFilter", ()) if draw.get("valueCode") in SINGLES}
    if "M" not in draws:
        raise ValueError("The ITF singles main draw is missing.")
    weeks = (1, 2) if "multi" in edition[6].casefold() else (0,)
    rows = []
    for classification in sorted(draws):
        for week in weeks:
            sheet = read_draw(number, classification, week)
            if not isinstance(sheet, dict) or not drawsheet_is_complete(sheet):
                raise ValueError("An ITF singles draw is incomplete.")
            for group in (sheet.get("koGroups") or []) + (sheet.get("rrGroups") or []):
                for rnd in group["rounds"]:
                    for match in rnd["matches"]:
                        code = match.get("resultStatusCode")
                        if code == "BYE":
                            continue
                        teams = match["teams"]
                        if match.get("playStatusCode") == "NP" and code is None:
                            continue
                        if match.get("playStatusCode") != "PC" and code not in {"WO", "RET", "DEF"}:
                            raise ValueError("The ITF draw has an unfinished singles match.")
                        first, second = [next((person for person in team.get("players", ()) if person), None)
                                         for team in teams]
                        if (first is None or second is None) and not any(
                                score for team in teams for score in team.get("scores") or ()):
                            continue
                        if first is None or second is None:
                            raise ValueError("An ITF result is missing a participant.")
                        sides = [player(person.get("playerId"), person.get("givenName"), person.get("familyName"),
                                        person.get("nationality"), team.get("entryStatus"), team.get("seeding"))
                                 for person, team in zip((first, second), teams, strict=True)]
                        winner, = (i for i, team in enumerate(teams, 1) if team.get("isWinner") is True)
                        status = "walkover" if code == "WO" else "completed"
                        rows.append(record(edition, SINGLES[classification], f"{week}:{match['matchId']}",
                                           None, rnd["roundDesc"], winner, status, sides))
    return rows


def _refresh_wta(db, start, cutoff, errors, client=None):
    with requests.Session() as session:
        def read(path, params=None):
            if client:
                client.pace("wta", "api")
            response = session.get("https://api.wtatennis.com/tennis/" + path, params=params,
                                   headers=WTA_HEADERS, timeout=(8, 24))
            response.raise_for_status()
            return response.json()

        events = provider_pages(lambda offset, size: read("tournaments/", {
            "from": (start - timedelta(days=14)).isoformat(), "to": cutoff.isoformat(), "excludeLevels": "ITF",
            "page": offset // size, "pageSize": size,
        }), "content", lambda page: page["pageInfo"]["numEntries"], 100)
        for event in events:
            edition = wta_edition(event)
            group = event["tournamentGroup"]
            if (edition[3] < start.isoformat() or edition[3] >= cutoff.isoformat()
                    or (event["level"] not in WTA_LEVELS and edition[4] != "2084")
                    or text(event.get("status")).casefold() in {"cancelled", "canceled"}
                    or str(event["year"]) in text((group.get("metadata") or {}).get("cancelledSeasons"))):
                continue
            try:
                _replace(db, wta_singles(event, read(f"tournaments/{edition[4]}/{event['year']}/matches")))
            except (requests.RequestException, ValueError, KeyError, TypeError, IndexError):
                errors.append(edition[1])
            time.sleep(1)


def _replace(db, rows):
    if not rows:
        raise ValueError("The official edition contains no verified results.")
    with db:
        db.execute("DELETE FROM wtarg_match_archive WHERE source=? AND edition_key=?", rows[0][:2])
        db.executemany(f"INSERT INTO wtarg_match_archive VALUES ({','.join('?' for _ in range(19))})", rows)


def _refresh_itf(db, start, cutoff, client, errors):
    from selenium import webdriver
    from selenium.webdriver.chrome.service import Service

    from itf import _ensure_itf_session, _fetch_itf_json

    options = webdriver.ChromeOptions()
    enable_itf_browser_audit(options)
    options.add_argument("--headless=new")
    options.add_argument("--no-sandbox")
    options.add_argument("--disable-dev-shm-usage")
    if os.environ.get("CHROME_BINARY"):
        options.binary_location = os.environ["CHROME_BINARY"]
    service = Service(os.environ.get("CHROMEDRIVER"))
    with audit_itf_browser(webdriver.Chrome(service=service, options=options)) as browser:
        browser.set_page_load_timeout(30)
        browser.set_script_timeout(20)
        client.pace("itf", "browser")
        _ensure_itf_session(browser)

        def read(endpoint, params):
            client.pace("itf", "api")
            result = _fetch_itf_json(browser, ITF_API + endpoint + "?" + urlencode(params),
                                     retries=1, report_failure=False)
            if not isinstance(result, dict):
                raise ConnectionError("The ITF did not return a usable response.")
            return result

        def read_draw(number, classification, week):
            from cloudflare.collector_client import CollectorError

            try:
                cached = client.call("GET", f"/itf-drawsheet/{number}_{classification}_{week}").get("data")
            except CollectorError:
                cached = None
            if drawsheet_is_complete(cached):
                return cached
            return read("GetDrawsheet", {"eventClassificationCode": classification, "matchTypeCode": "S",
                                         "tourType": "N", "tournamentId": number, "weekNumber": week})

        events = provider_pages(lambda offset, size: read("GetCalendar", {
            "circuitCode": "WT", "searchString": "", "skip": offset, "take": size,
            "dateFrom": (start - timedelta(days=14)).isoformat(), "dateTo": cutoff.isoformat(),
            "isOrderAscending": "true", "orderField": "startDate",
        }), "items", lambda page: page["totalItems"], 125)
        for event in events:
            key = event["tournamentKey"].lower()
            status = " ".join(text(event.get(field)) for field in ("tournamentName", "status", "tourStatusCode",
                                                                  "tournamentStatusDesc", "statusDesc"))
            if (not key.startswith("w-itf-") or event["endDate"][:10] < start.isoformat()
                    or event["endDate"][:10] >= cutoff.isoformat() or "cancel" in status.casefold()
                    or "CN" in status.split()):
                continue
            try:
                details = read("GetEventFilters", {"tournamentKey": key})
                _replace(db, itf_singles(event, details, read_draw))
            except (ValueError, KeyError, TypeError, IndexError):
                errors.append(key)


def refresh_matches(archive, verified_through, cutoff, client, *, retain_from):
    """Keep finalized editions and advance the coverage date only after both calendars pass."""
    from selenium.common.exceptions import WebDriverException

    from cloudflare.collector_client import CollectorError

    errors = []
    with closing(sqlite3.connect(archive)) as db:
        for provider, refresh in (
            ("WTA", lambda start: _refresh_wta(db, start, cutoff, errors, client)),
            ("ITF", lambda start: _refresh_itf(db, start, cutoff, client, errors)),
        ):
            try:
                refresh(verified_through)
            except (OSError, requests.RequestException, WebDriverException, CollectorError,
                    ValueError, TypeError, KeyError, AttributeError):
                errors.append(provider + " calendar/draw feed")
        if not errors:
            with db:
                db.execute("DELETE FROM wtarg_match_archive WHERE end_date < ?", (retain_from.isoformat(),))
            db.execute("VACUUM")
    return errors
