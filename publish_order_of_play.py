"""Refresh Order of Play from official schedules and publish the saved catalogue."""

from __future__ import annotations

import argparse
import json
import os
import re
from collections import defaultdict
from contextlib import ExitStack
from datetime import date, datetime, timedelta
from pathlib import Path
from urllib.parse import parse_qs, urlencode, urlsplit
from zoneinfo import ZoneInfo

import pymupdf
import requests
from selenium import webdriver
from selenium.common.exceptions import WebDriverException
from selenium.webdriver.chrome.service import Service
from selenium.webdriver.support.ui import WebDriverWait

from canonical_data import PlayerIdentityIndex, load_player_rows, normalized_name
from cloudflare.collector_client import CollectorClient
from cloudflare.itf_request_audit import BrowserAudit, install_itf_http_audit
from cloudflare.shared_wta import shared_wta_snapshot
from config import player_name_only
from html_generator import IOC_TO_ISO2
from ranking_publication import ranking_is_valid
from time_utils import now_in

ROOT = Path(__file__).resolve().parent
SITE = "https://wtarg.com"
ITF = "https://www.world.tennis"
WTA = "https://wtafiles.wtatennis.com"
WTA_KEY = re.compile(r"https://www\.wtatennis\.com/tournaments/(\d+)/[\w-]+/(\d{4})/player-list")
ITF_PATH = re.compile(r"/en/tournament/[\w-]+/[a-z]{3}/\d{4}/(w-itf-[\w-]+)/?")
TIME_ZONES = {"BRA": "America/Sao_Paulo", "FRA": "Europe/Paris", "PER": "America/Lima", "SGP": "Asia/Singapore"}
ROUND_CODES = {"QF", "SF", "F"}
CURRENT_TOURNAMENTS = {
    "lima": ("w-itf-per-2026-003", "W35 Lima", "PER", "/en/tournament/w35-lima/per/2026/w-itf-per-2026-003/"),
    "mogi": (
        "w-itf-bra-2026-018", "W15 Mogi das Cruzes", "BRA",
        "/en/tournament/w15-mogi-das-cruzes/bra/2026/w-itf-bra-2026-018/",
    ),
    "singapore": (
        "w-itf-sgp-2026-006", "W15 Singapore", "SGP", "/en/tournament/w15-singapore/sgp/2026/w-itf-sgp-2026-006/",
    ),
    "limoges": (
        "https://www.wtatennis.com/tournaments/1072/limoges-125/2026/player-list", "WTA 125 Limoges", "FRA", "",
    ),
}


def compact(value):
    return " ".join(str(value or "").split())


def name_key(value):
    return normalized_name(value.replace("-", " ").replace("’", "'"))


def get_pdf(session, url):
    response = session.get(url, timeout=25)
    response.raise_for_status()
    if not response.content.startswith(b"%PDF-"):
        raise ValueError(f"Expected a PDF from {url}")
    return response.content


def wta_pdf(key):
    edition = WTA_KEY.fullmatch(key)
    if not edition:
        raise ValueError(f"Unsupported WTA tournament key: {key}")
    tournament_id, year = edition.groups()
    return f"{WTA}/pdf/draws/{year}/{tournament_id}/OP.pdf"


def ranking_index(pdf):
    ranks = defaultdict(set)
    with pymupdf.open(stream=pdf, filetype="pdf") as document:
        text = "\n".join(page.get_text(sort=True) for page in document)
    for rank, family, given, tail in re.findall(
        r"^ *([0-9]+) +\([^)]+\) +([^,\n]+), +(.+?) {2,}([^\n]+)$", text, flags=re.M,
    ):
        country = re.match(r"[A-Z]{3}\b", tail)
        ranks[name_key(f"{given} {family}")].add((int(rank), country[0] if country else ""))
    if not ranks:
        raise ValueError("WTA ranking list contained no recognized ranking rows")
    return ranks


def saved_singles_snapshot(site, inputs):
    path = None
    if inputs:
        path = inputs / "singles-ranking.json"
    elif site:
        path = site / "data/live/data/rankings.json"
    snapshots = [] if inputs else [shared_wta_snapshot("rankings")]
    if path:
        try:
            envelope = read_json(path, {})
            if isinstance(envelope, dict):
                snapshots.append(envelope.get("snapshot"))
        except (OSError, ValueError):
            pass
    today = now_in(ZoneInfo("Europe/Madrid")).date()
    accepted = {}
    for snapshot in snapshots:
        if not isinstance(snapshot, dict):
            continue
        try:
            week = date.fromisoformat(snapshot["date"])
        except (KeyError, TypeError, ValueError):
            continue
        rows = snapshot.get("rows")
        if (week > today or week.weekday() != 0 or not isinstance(rows, list) or not all(
            isinstance(row, dict) and compact(row.get("id")).isdecimal()
            and isinstance(row.get("name"), str) and row["name"].strip()
            and type(row.get("rank")) is int and row["rank"] > 0 for row in rows
        ) or not ranking_is_valid(rows)):
            continue
        accepted.setdefault(week, rows)
    if accepted:
        week = max(accepted)
        print(f"Using saved WTA singles ranking for {week.isoformat()}")
        return accepted[week]
    return []


class PlayerNames:
    def __init__(self, aliases, session, inputs, *, site=None):
        self.index = PlayerIdentityIndex(load_player_rows(aliases))
        self.ranks = {}
        self.singles_by_id = {}
        self.session = session
        self.inputs = inputs
        self.site = site

    def load_singles(self):
        lookup = defaultdict(set)
        for row in saved_singles_snapshot(self.site, self.inputs):
            rank = row["rank"], compact(row.get("country")).upper()
            self.singles_by_id[compact(row["id"])] = rank
            lookup[name_key(row["name"])].add(rank)
        self.ranks["Singles"] = lookup

    def player(self, name, country, tag, event, itf_id=""):
        record = self.index.resolve("itf", player_id=itf_id) if itf_id else None
        record = record or self.index.resolve("wta", name=name)
        short_name = re.fullmatch(r"([^\W\d_])\. (.+)", name_key(name))
        if not record and short_name:
            initial, surname = short_name.groups()
            matches = {
                candidate for alias, records in self.index.name_candidates.items()
                if alias.startswith(initial) and name_key(alias.partition(" ")[2]) == surname
                for candidate in records if not country or not candidate.country or country == candidate.country
            }
            if len(matches) == 1:
                record = next(iter(matches))
        if record and country and record.country and country != record.country:
            record = None
        discipline = "Doubles" if event == "WD" else "Singles"
        if discipline not in self.ranks:
            if discipline == "Singles":
                self.load_singles()
            else:
                pdf = ((self.inputs / "doubles-ranking.pdf").read_bytes() if self.inputs
                       else get_pdf(self.session, f"{WTA}/pdf/rankings/Doubles_Numeric.pdf"))
                self.ranks[discipline] = ranking_index(pdf)
        if discipline == "Singles" and not self.ranks[discipline]:
            raise ValueError("No complete saved WTA singles ranking is available")
        wta_ids = record.source_ids("wta") if record and discipline == "Singles" else ()
        if wta_ids:
            ranked = [self.singles_by_id[player_id] for player_id in wta_ids if player_id in self.singles_by_id]
        else:
            candidates = [name, *(record.names() if record else ())]
            ranked = [item for candidate in candidates
                      for item in self.ranks[discipline].get(name_key(player_name_only(candidate)), ())]
        ranks = {
            rank for rank, nation in ranked
            if not nation or nation in (country, record.country if record else country)
        }
        player = {"name": player_name_only(record.presentation_name) if record else name}
        iso = IOC_TO_ISO2.get(country or (record.country if record else ""))
        if iso:
            player["flag"] = iso.lower()
        if tag:
            player["tag"] = tag
        if len(ranks) == 1:
            player["rank"] = next(iter(ranks))
        return player


def match_time(value):
    value = compact(value).lower().removesuffix(", court tba")
    clock = re.search(r"\b(\d{1,2}:\d{2})(?:\s*([ap]m))?\b", value)
    time = ""
    if clock:
        time = (
            datetime.strptime(" ".join(clock.groups()), "%I:%M %p").strftime("%H:%M")
            if clock[2] else clock[1].zfill(5)
        )
    if "after rest" in value and "not before" in value:
        return "after_before", time
    if "after rest" in value:
        return ("after_tba" if "tba" in value else "after"), time
    if "not before" in value:
        return "before", time
    if "followed by" in value:
        return "followed", time
    return ("tba" if "tba" in value else ""), time


def itf_day(date, tournament_id, day_id, schedule, identities):
    courts = defaultdict(list)
    for court in schedule:
        for raw in court["matches"]:
            event = raw["matchDescription"]
            if event not in {"WS", "WD", "WSQ", "MS", "MD", "MSQ"}:
                continue
            timing, time = match_time(raw["schedule"])
            name = compact(court["courtName"])
            if "court tba" in raw["schedule"].lower() or not name:
                name = "Court to be announced"
            elif re.fullmatch(r"Quadra \d+", name, re.I):
                name = "Court " + name.split()[-1]
            elif name.casefold() == "quadra central":
                name = "Centre Court"
            code = compact(raw.get("roundCode")).upper()
            qualifying = re.match(r"(\d+)", raw.get("roundGroupDesc", ""))
            round_name = "QR" + qualifying[1] if event.endswith("Q") and qualifying else code
            if round_name.isdigit():
                round_name = "R" + round_name
            match = {"event": event, "round": round_name, "timing": timing, "time": time}
            if event.startswith("W"):
                teams = []
                for team in raw["teams"]:
                    tag = team.get("entryStatus")
                    tag = tag if tag in {"Q", "WC", "LL"} else str(team.get("seeding") or "")
                    teams.append([
                        identities.player(
                            compact(f"{p['givenName']} {p['familyName']}"),
                            p.get("nationality"), tag, event, p["playerId"],
                        )
                        for p in team["players"] if p
                    ] or [{"name": "TBA"}])
                if len(teams) != 2:
                    raise ValueError(f"Expected two teams in ITF match {raw.get('matchId')}")
                match["teams"] = teams
            courts[name].append(match)
    query = urlencode({"tournamentid": tournament_id, "orderOfPlayDayId": day_id})
    published = [{"name": name, "matches": matches} for name, matches in sorted(
        courts.items(), key=lambda item: int(item[0][6:]) if re.fullmatch(r"Court \d+", item[0]) else (
            999 if item[0] == "Court to be announced" else 0
        ),
    )]
    return {"date": date, "pdf": f"{ITF}/en/tournament/order-of-play/print/?{query}", "courts": published}


def wta_player(line, event, identities):
    label = compact(line)
    prefix = re.match(r"^\[([\w]+)\]\s*", label)
    if prefix:
        label = label[prefix.end():]
    words = label.split()
    country = words.pop() if words and words[-1] in IOC_TO_ISO2 else ""
    name = " ".join(words)
    if name.isupper():
        name = name.title()
    else:
        name = " ".join(word.title() if word.isupper() and word != "OR" else word for word in name.split())
    return identities.player(name, country, prefix[1] if prefix else "", event)


def wta_side(lines):
    alternatives = [[]]
    for line in lines:
        for index, name in enumerate(re.split(r"(?<!\S)OR(?!\S| [A-Z]{3}$)", line)):
            if index:
                alternatives.append([])
            if name.strip():
                alternatives[-1].append(name.strip())
    if not all(alternatives):
        raise ValueError("WTA match alternative is missing a player")
    return alternatives


def wta_day(pdf, url, identities):
    courts = defaultdict(list)
    with pymupdf.open(stream=pdf, filetype="pdf") as document:
        title = re.search(r"ORDER OF PLAY\s*[-–]\s*\w+,\s*(\d{1,2} \w+ \d{4})", document[0].get_text())
        if not title:
            raise ValueError("WTA order of play date could not be read")
        date = datetime.strptime(title[1], "%d %B %Y").date().isoformat()
        for page in document:
            blocks = [block for block in page.get_text("blocks") if block[6] == 0]
            boxes = [path["rect"] for path in page.get_drawings() if path["type"] == "s"]
            columns = {}
            for x0, y0, x1, y1, text, *_ in blocks:
                if not re.match(r"(Starting at|Followed by|Not before|After rest|Time TBA)", text, re.I):
                    continue
                strip = next((box for box in boxes if box.x0 <= x0 and box.x1 >= x1
                              and box.y0 <= y0 and box.y1 >= y1 and box.height < 30), None)
                if strip is None:
                    raise ValueError("WTA match time was outside its court column")
                columns.setdefault((strip.x0, strip.x1), []).append((strip, compact(text)))
            for (left, right), times in columns.items():
                times.sort(key=lambda slot: slot[0].y0)
                first = times[0][0]
                names = [(block[3], compact(block[4])) for block in blocks
                         if left <= block[0] and block[2] <= right and 0 <= first.y0 - block[3] <= 24]
                name = max(names, default=(0, "Court to be announced"))[1]
                if name.upper() in {"CENTRE", "CENTER", "CENTRE COURT", "CENTER COURT"}:
                    name = "Centre Court"
                for strip, schedule in times:
                    body = next((box for box in boxes if abs(box.x0 - left) < 1 and abs(box.x1 - right) < 1
                                 and 0 <= box.y0 - strip.y1 < 3 and box.height > 25), None)
                    if body is None:
                        raise ValueError("WTA match body was outside its time slot")
                    lines = list(filter(None, map(compact, page.get_text(clip=body, sort=True).splitlines())))
                    round_name = next(
                        (line for line in lines if line in ROUND_CODES or re.fullmatch(r"Q?R\d+", line)), "",
                    )
                    lines = [line for line in lines if line != round_name]
                    split = next((index for index, line in enumerate(lines) if line.lower() == "vs"), -1)
                    if split <= 0 or split == len(lines) - 1:
                        raise ValueError("WTA match did not contain two sides")
                    sides = [wta_side(lines[:split]), wta_side(lines[split + 1:])]
                    event = "WD" if all(len(players) == 2 for side in sides for players in side) else (
                        "WSQ" if round_name.startswith("Q") and round_name != "QF" else "WS"
                    )
                    timing, time = match_time(schedule)
                    courts[name].append({
                        "event": event, "round": round_name, "timing": timing, "time": time,
                        "teams": [[
                            wta_player(line, event, identities)
                            | ({"alternative": True} if option and index == 0 else {})
                            for option, players in enumerate(side) for index, line in enumerate(players)
                        ] for side in sides],
                    })
    if not courts:
        raise ValueError("No courts found in WTA order of play")
    results = [{"name": name, "matches": matches} for name, matches in courts.items()]
    return {"date": date, "pdf": url, "courts": results}


def tournament_spec(key, name, country, path="", start="2026-12-14", end="2026-12-20"):
    match = ITF_PATH.fullmatch(path)
    source = f"{ITF}{path.rstrip('/')}/order-of-play/" if match and match[1] == key else wta_pdf(key)
    return {
        "name": name, "flag": IOC_TO_ISO2.get(country, "").lower(), "timeZone": TIME_ZONES.get(country, "UTC"),
        "source": source, "start": start, "end": end, "days": [],
    }


def match_days(tournament, data, identities):
    tournament_id = parse_qs(urlsplit(data["print"]).query)["tournamentid"][0]
    if not tournament_id.isdigit():
        raise ValueError("Invalid ITF print tournament ID")
    return [
        itf_day(day["playDate"][:10], tournament_id, day["orderOfPlayDayId"], schedule, identities)
        for day in data["days"]
        if tournament["start"] <= day["playDate"][:10] <= tournament["end"]
        and (schedule := data.get(str(day["orderOfPlayDayId"])))
    ]


def browser(exit_stack):
    options = webdriver.ChromeOptions()
    options.add_argument("--headless=new")
    options.add_argument("--no-sandbox")
    options.add_argument("--disable-dev-shm-usage")
    options.binary_location = os.environ.get("CHROME_BINARY", "")
    options.set_capability("goog:loggingPrefs", {"performance": "ALL"})
    driver = webdriver.Chrome(service=Service(os.environ.get("CHROMEDRIVER")), options=options)
    exit_stack.callback(driver.quit)
    driver.set_page_load_timeout(30)
    driver.set_script_timeout(20)
    driver.execute_cdp_cmd("Network.enable", {})
    audit = BrowserAudit(driver)
    exit_stack.callback(audit.finish)
    return audit


def live_itf(audit, url, today):
    driver = audit.driver
    audit.drain()
    driver.get(url)
    payloads = {}
    pending = {}

    def loaded(active):
        for item in audit.drain():
            message = json.loads(item["message"])["message"]
            if message["method"] != "Network.responseReceived":
                continue
            params = message["params"]
            endpoint = urlsplit(params["response"]["url"])
            if endpoint.netloc != "www.world.tennis" or "/TournamentApi/GetOrderOfPlay" not in endpoint.path:
                continue
            key = "days" if endpoint.path.endswith("Days") else parse_qs(endpoint.query)["orderOfPlayDayId"][0]
            pending[key] = params["requestId"]
        for key, request_id in tuple(pending.items()):
            try:
                data = json.loads(active.execute_cdp_cmd("Network.getResponseBody", {"requestId": request_id})["body"])
            except (ValueError, WebDriverException):
                continue
            payloads[key] = data
            del pending[key]
        return "days" in payloads and active.find_elements("css selector", 'a[href*="/order-of-play/print/"]')

    links = WebDriverWait(driver, 15).until(loaded)
    payloads["print"] = links[0].get_attribute("href")
    tomorrow = (date.fromisoformat(today) + timedelta(days=1)).isoformat()
    for day in payloads["days"]:
        day_id = str(int(day["orderOfPlayDayId"]))
        if not today <= day["playDate"][:10] <= tomorrow or day_id in payloads:
            continue
        payloads[day_id] = driver.execute_async_script(
            """fetch('/tennis/api/TournamentApi/GetOrderOfPlay?orderOfPlayDayId=' + arguments[0])
                .then(r => r.ok ? r.json() : null).then(arguments[1], () => arguments[1](null));""", day_id,
        )
    return payloads


def read_json(path, default):
    return json.loads(path.read_text(encoding="utf-8-sig")) if path.is_file() else default


def public_site_json(session, path):
    response = session.get(f"{SITE}/{path}", timeout=15)
    response.raise_for_status()
    return response.json()


def current_tournaments(client, session, saved):
    paths = None
    targets = {}
    for kind in ("wta", "itf"):
        feed = client.call("GET", f"/wtarg/v1/{kind}-draws", public=True)
        for edition in (feed.get("snapshot") or {}).get("tournaments", []):
            key = edition["key"]
            path = ""
            if kind == "itf":
                previous = urlsplit(saved.get(key, {}).get("source", "")).path.removesuffix("/order-of-play/")
                match = ITF_PATH.fullmatch(previous)
                if match and match[1] == key:
                    path = previous
                else:
                    if paths is None:
                        paths = public_site_json(session, "data/read-bootstrap.json")["data"]["itfTournamentLinks"]
                    path = paths.get(key, "")
                    match = ITF_PATH.fullmatch(path)
                    if not match or match[1] != key:
                        print(f"::warning::{key}: official ITF schedule path unavailable")
                        continue
            targets[key] = tournament_spec(
                key, edition["name"], edition["country"], path, edition["start_date"], edition["end_date"],
            )
    return targets


def publish_cloudflare(stack, session, identities):
    client = CollectorClient.from_environment()
    publication = client.call("GET", "/order-of-play", fenced=False)
    saved = publication["snapshot"]
    if saved is None:
        saved = public_site_json(session, "assets/order-of-play.json")
    targets = current_tournaments(client, session, saved)
    oldest = (now_in(ZoneInfo("Europe/Madrid")).date() - timedelta(days=14)).isoformat()
    data = {key: event for key, event in saved.items() if event["end"] >= oldest}
    audit = None
    for key, tournament in targets.items():
        now = now_in(ZoneInfo(tournament["timeZone"]))
        today = now.date().isoformat()
        if not tournament["start"] <= today <= tournament["end"] or not 7 <= now.hour <= 23:
            continue
        try:
            if WTA_KEY.fullmatch(key):
                url = tournament["source"]
                days = [wta_day(get_pdf(session, url), url, identities)]
            else:
                if audit is None:
                    audit = browser(stack)
                days = match_days(tournament, live_itf(audit, tournament["source"], today), identities)
        except (KeyError, ValueError, requests.RequestException, WebDriverException) as error:
            print(f"::warning::{key}: {type(error).__name__}; keeping the last published schedule")
            continue
        event_days = {day["date"]: day for day in data.get(key, {}).get("days", [])}
        event_days.update((day["date"], day) for day in days if day["courts"])
        tournament["days"] = [day for day in sorted(event_days.values(), key=lambda day: day["date"])
                              if tournament["start"] <= day["date"] <= tournament["end"]]
        if tournament["days"]:
            data[key] = tournament
        print(f"{key}: checked {len(days)} official schedule days")
    if data and data != publication["snapshot"]:
        result = client.call("POST", "/order-of-play", {"snapshot": data, "version": publication["version"]},
                             fenced=False)
        print(f"Order of Play saved to Cloudflare: {result['changed']}")
    print(f"{len(data)} tournaments in the Cloudflare Order of Play catalogue")


def write_schedule(path, data):
    content = json.dumps(data, ensure_ascii=False, separators=(",", ":"), sort_keys=True) + "\n"
    if path.is_file() and path.read_text(encoding="utf-8") == content:
        return False
    temp = path.with_suffix(".tmp")
    temp.write_text(content, encoding="utf-8", newline="\n")
    temp.replace(path)
    return True


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--inputs", type=Path)
    options = parser.parse_args()
    if not options.inputs:
        install_itf_http_audit()
    with ExitStack() as stack:
        session = stack.enter_context(requests.Session())
        identities = PlayerNames(ROOT / "data/player_aliases_wta_itf.json", session, options.inputs)
        if options.inputs:
            output = ROOT / "web/order-of-play.json"
            data = {}
            for slug, (key, name, country, path) in CURRENT_TOURNAMENTS.items():
                tournament = tournament_spec(key, name, country, path)
                if slug == "limoges":
                    days = [wta_day((options.inputs / "limoges.pdf").read_bytes(), tournament["source"], identities)]
                else:
                    days = match_days(tournament, read_json(options.inputs / f"{slug}.json", {}), identities)
                if not days:
                    raise ValueError(f"No published days for {name}")
                tournament["days"] = sorted(days, key=lambda day: day["date"])
                data[key] = tournament
            write_schedule(output, data)
            print(f"{len(data)} tournaments in {output}")
        else:
            publish_cloudflare(stack, session, identities)


if __name__ == "__main__":
    main()
