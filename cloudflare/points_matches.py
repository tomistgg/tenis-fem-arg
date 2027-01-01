"""Refresh the rolling singles archive from completed official tournaments."""

import json
import logging
import os
import sqlite3
import time
from collections import Counter
from contextlib import closing
from datetime import date, timedelta
from urllib.parse import urlencode

import requests

from cloudflare.collector_client import CollectorClient, read_match_history
from cloudflare.itf_request_audit import audit_itf_browser, enable_itf_browser_audit
from itf_drawsheet_cache import drawsheet_is_complete, itf_set_scores
from points_archive import ITF_PROFILE_DATES_FROM

WTA_LEVELS = {"WTA 125", "WTA 250", "WTA 500", "WTA 1000", "Finals", "WTA Finals", "Grand Slam"}
WTA_HEADERS = {"Accept": "application/json", "Referer": "https://www.wtatennis.com/", "account": "wta"}
ITF_API = "https://www.world.tennis/tennis/api/TournamentApi/"
SINGLES = {"M": "MDS", "Q": "QS"}
ORDER_OF_PLAY_SINGLES = {"WS": "MDS", "WSQ": "QS"}


def saved_calendar(client, path, version, start, cutoff):
    snapshot = client.call("GET", path, public=True)["snapshot"] or {}
    if (snapshot.get("schema_version") != version or snapshot.get("from", "") > start.isoformat()
            or snapshot.get("to", "") < cutoff.isoformat() or not isinstance(snapshot.get("items"), list)
            or not snapshot["items"]):
        raise ValueError("The saved Cloudflare calendar does not cover the points verification window.")
    return snapshot["items"]


def text(value):
    return str(value or "").strip()


def player(identifier, given, family, country, entry, seed):
    return [text(identifier) if text(identifier) != "0" else "", f"{text(given)} {text(family)}".strip(),
            text(country), text(entry), text(seed)]


def record(edition, draw, identifier, played, rnd, winner, status, sides, score):
    if not identifier or any(not side[0] for side in sides) or winner not in {1, 2}:
        raise ValueError("An official result is missing a participant or winner.")
    source, key, start, end, number, name, category, surface = edition
    participants = json.dumps([[side] for side in sides], ensure_ascii=False, separators=(",", ":"))
    return (source, key, draw, text(identifier), start, end, played, number, name, category, surface, text(rnd),
            winner, status, score, sides[0][0] or None, sides[1][0] or None, participants, "official")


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
        score = text(match.get("ScoreString"))
        if match.get("MatchState") != "F":
            if all(side[0] for side in sides):
                raise ValueError("The WTA draw has unfinished singles matches.")
            continue
        winner = {"2": 1, "3": 2, "4": 1, "5": 2, "6": 1, "7": 2}.get(code)
        status = "walkover" if "W/O" in score.upper() or code in {"6", "7"} else "completed"
        result.append(record(edition, draw, match.get("MatchID"), text(match.get("MatchTimeStamp"))[:10] or None,
                             match.get("RoundID"), winner, status, sides, score))
    if not any(row[2] == "MDS" and row[11] == "F" for row in result):
        raise ValueError("The WTA singles final is missing.")
    if any(match["DrawLevelType"] == "Q" for match in matches) and not any(row[2] == "QS" for row in result):
        raise ValueError("The WTA singles qualifying draw is missing.")
    return result


def united_cup_singles(event: dict, client: CollectorClient) -> list[tuple]:
    """Use the verified standings already collected by the Worker when the edition closes."""
    edition = wta_edition(event)
    start, end = edition[2:4]
    feed = read_match_history(client, f"{start}T00:00:00.000Z")
    rows = [row for item in feed["events"] if item["scope"] == f"{start}:wta:2084" for row in item["rows"]]
    rounds = {"Round Robin": "RR", "Quarter-finals": "Q", "Semi-finals": "S", "Final": "F"}
    results = []
    for row in rows:
        played = row["DATE"]
        if (row["MATCH_TYPE"] != "WTA" or row["DRAW"] != "M" or row["TOURNAMENT_ID"] != "2084"
                or row["_eventStartDate"] != start or row["_eventEndDate"] != end
                or not start <= played <= end or not row["SCORE"]):
            raise ValueError("Invalid United Cup result.")
        sides = [[row[side + "Id"], row[side + "Name"], row[side + "Country"], "", ""]
                 for side in ("_winner", "_loser")]
        if any(not side[0].isdecimal() or not side[1] for side in sides) or sides[0][0] == sides[1][0]:
            raise ValueError("Invalid United Cup players.")
        status = {"Walkover": "walkover", "Retired": "retired", "Default": "defaulted"}.get(
            row["_resultStatusDesc"], "completed")
        results.append(record(edition, "MDS", row["_matchId"], played, rounds[row["ROUND"]], 1, status,
                              sides, row["SCORE"]))
    if (Counter(row[11] for row in results) != {"RR": 18, "Q": 4, "S": 2, "F": 1}
            or len({row[3] for row in results}) != len(results)):
        raise ValueError("Incomplete or repeated United Cup singles results.")
    return results


def itf_singles(event, details, read_draw):
    key = event["key"].removeprefix("itf:")
    number = str(details["tournamentId"])
    edition = ("itf", key, event["startDate"][:10], event["endDate"][:10], number,
               event["name"], text(event.get("category") or event.get("level")), text(event.get("surface")))
    draws = {draw["valueCode"] for kind in details["filters"] if kind.get("valueCode") == "S"
             for draw in kind.get("subFilter", ()) if draw.get("valueCode") in SINGLES}
    if "M" not in draws:
        raise ValueError("The ITF singles main draw is missing.")
    weeks = (1, 2) if event.get("multiweek") else (0,)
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
                        score = itf_set_scores(teams[winner - 1], teams[2 - winner])
                        if code in {"RET", "DEF"}:
                            score = f"{score} {code.lower()}.".strip()
                        rows.append(record(edition, SINGLES[classification], f"{week}:{match['matchId']}",
                                           None, rnd["roundDesc"], winner, status, sides, score))
    return rows


def _refresh_wta(db, start, cutoff, errors, client):
    events = saved_calendar(client, "/data/wta-calendar", 2, start - timedelta(days=14), cutoff)
    with requests.Session() as session:
        def read(path):
            client.pace("wta", "api")
            response = session.get("https://api.wtatennis.com/tennis/" + path,
                                   headers=WTA_HEADERS, timeout=(8, 24))
            response.raise_for_status()
            return response.json()

        for event in events:
            edition = wta_edition(event)
            group = event["tournamentGroup"]
            if (edition[3] < start.isoformat() or edition[3] >= cutoff.isoformat()
                    or (event["level"] not in WTA_LEVELS and edition[4] != "2084")
                    or text(event.get("status")).casefold() in {"cancelled", "canceled"}
                    or str(event["year"]) in text((group.get("metadata") or {}).get("cancelledSeasons"))):
                continue
            try:
                if edition[4] == "2084":
                    _replace(db, united_cup_singles(event, client))
                    continue
                _replace(db, wta_singles(event, read(f"tournaments/{edition[4]}/{event['year']}/matches")))
            except (requests.RequestException, ValueError, KeyError, TypeError, IndexError):
                errors.append(edition[1])
            time.sleep(1)


def _replace(db, rows):
    if not rows:
        raise ValueError("The official edition contains no verified results.")
    if rows[0][0] == "itf":
        # A retry of the same weekly refresh may have a draw but no daily schedule.
        saved = dict(db.execute("""
            SELECT match_id, played_on FROM wtarg_match_archive
            WHERE source='itf' AND edition_key=? AND played_on IS NOT NULL
        """, (rows[0][1],)))
        if saved:
            rows = [(*row[:6], saved.get(row[3]), *row[7:]) for row in rows]
    with db:
        db.execute("DELETE FROM wtarg_match_archive WHERE source=? AND edition_key=?", rows[0][:2])
        db.executemany(f"INSERT INTO wtarg_match_archive VALUES ({','.join('?' for _ in range(19))})", rows)


def _confirmed_result(match, row):
    """The schedule can include placeholders, abandoned matches and changed opponents."""
    code = match.get("resultStatusCode")
    if code not in {None, "", "RET", "DEF"} or row["status"] == "walkover":
        return False
    if match.get("playStatusCode") != "PC" and code not in {"RET", "DEF"}:
        return False
    teams = match.get("teams") or []
    if len(teams) != 2:
        return False
    players = []
    for team in teams:
        members = [player for player in team.get("players", []) if player]
        if len(members) != 1:
            return False
        players.append(text(members[0].get("playerId")))
    expected = [row["player_a_id"], row["player_b_id"]]
    if len(set(players)) != 2 or set(players) != set(expected):
        return False
    winner = players.index(expected[row["winner_side"] - 1])
    if teams[winner].get("isWinner") is not True or teams[1 - winner].get("isWinner") is True:
        return False
    score = itf_set_scores(teams[winner], teams[1 - winner])
    archived = row["score"].removesuffix(" ret.").removesuffix(" def.")
    return bool(score) and (not archived or archived == score)


def itf_match_dates(rows, read):
    """Resolve a single edition by the official singles match ID, including qualifying days."""
    edition = rows[0]["edition_key"]
    matches = {(row["draw"], row["match_id"].split(":")[-1]): row for row in rows}
    if len(matches) != len(rows) or any(row["edition_key"] != edition for row in rows):
        raise ValueError("The ITF schedule needs unique match IDs from a single edition.")
    days = read("GetOrderOfPlayDays", {"tournamentKey": edition})
    # Qualifying can start before the published week, and rain can delay the final.
    earliest = max(ITF_PROFILE_DATES_FROM, date.fromisoformat(rows[0]["start_date"]) - timedelta(days=7))
    latest = date.fromisoformat(rows[0]["end_date"]) + timedelta(days=7)
    dates = {}
    ambiguous = set()
    for day in days:
        played = date.fromisoformat(day["playDate"][:10])
        if not earliest <= played <= latest:
            continue
        courts = read("GetOrderOfPlay", {"orderOfPlayDayId": day["orderOfPlayDayId"]})
        for court in courts:
            for match in court["matches"]:
                draw = ORDER_OF_PLAY_SINGLES.get(match.get("matchDescription"))
                row = matches.get((draw, text(match.get("matchId"))))
                if not row or not _confirmed_result(match, row):
                    continue
                match_id = row["match_id"]
                if dates.setdefault(match_id, played) != played:
                    ambiguous.add(match_id)
    return {match_id: day.isoformat() for match_id, day in dates.items() if match_id not in ambiguous}


def _refresh_itf(db, start, cutoff, client, errors):
    from selenium import webdriver
    from selenium.common.exceptions import WebDriverException
    from selenium.webdriver.chrome.service import Service

    from cloudflare.collector_client import CollectorError
    from itf import _ensure_itf_session, _fetch_itf_json

    events = saved_calendar(client, "/wtarg/v1/itf-calendar", 1, start - timedelta(days=14), cutoff)
    finished = [event for event in events
                if not event.get("cancelled") and start.isoformat() <= event["endDate"] < cutoff.isoformat()]
    if not finished:
        return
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
            expected = list if endpoint in {"GetOrderOfPlayDays", "GetOrderOfPlay"} else dict
            if not isinstance(result, expected):
                raise ConnectionError("The ITF did not return a usable response.")
            return result

        def read_draw(number, classification, week):
            try:
                cached = client.call("GET", f"/itf-drawsheet/{number}_{classification}_{week}").get("data")
            except CollectorError:
                cached = None
            if drawsheet_is_complete(cached):
                return cached
            return read("GetDrawsheet", {"eventClassificationCode": classification, "matchTypeCode": "S",
                                         "tourType": "N", "tournamentId": number, "weekNumber": week})

        new_editions = []
        for event in finished:
            key = event["key"].removeprefix("itf:")
            try:
                details = read("GetEventFilters", {"tournamentKey": key})
                _replace(db, itf_singles(event, details, read_draw))
                if event["endDate"] >= ITF_PROFILE_DATES_FROM.isoformat():
                    new_editions.append(key)
            except (ValueError, KeyError, TypeError, IndexError):
                errors.append(key)

        # Only use schedules for editions just imported. Missing schedules must not block scoring.
        for key in new_editions:
            rows = db.execute("""
                SELECT * FROM wtarg_match_archive WHERE source='itf' AND edition_key=?
            """, (key,)).fetchall()
            try:
                dates = itf_match_dates(rows, read)
            except (OSError, CollectorError, WebDriverException, ValueError, TypeError, KeyError, AttributeError):
                logging.warning("ITF match dates unavailable for %s", key)
                continue
            with db:
                db.executemany("""
                    UPDATE wtarg_match_archive SET played_on=?
                    WHERE source='itf' AND edition_key=? AND match_id=?
                """, [(day, key, match_id) for match_id, day in dates.items()])


def refresh_matches(archive, verified_through, cutoff, client, *, retain_from):
    """Keep finalized editions and advance the coverage date only after both calendars pass."""
    from selenium.common.exceptions import WebDriverException

    from cloudflare.collector_client import CollectorError

    errors = []
    with closing(sqlite3.connect(archive)) as db:
        db.row_factory = sqlite3.Row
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
