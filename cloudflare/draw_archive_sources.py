"""Download historical singles draw sources, independently of live collection."""
from __future__ import annotations

import argparse
import json
import re
import time
from datetime import date, datetime, timedelta
from pathlib import Path

import requests

from time_utils import madrid_today, utc_now
from utils import write_text_if_changed

CACHE = Path(".run_state/draw-archive")
WTA = "https://api.wtatennis.com/tennis/tournaments/"
ITF = "https://www.world.tennis/tennis/api/TournamentApi/"
HEADERS = {"Accept": "application/json", "account": "wta", "Referer": "https://www.wtatennis.com/"}
FIRST_YEAR = 2016
MATCH_KEYS = ("MatchID", "EventID", "EventYear", "MatchState", "MatchTimeStamp", "Winner", "ScoreString",
              "ResultString", "RoundID", "DrawMatchType", "DrawLevelType", "Message")
PLAYER_KEYS = ("PlayerID", "PlayerNameFirst", "PlayerNameLast", "PlayerCountry", "Seed", "EntryType")
FIELDS = frozenset(MATCH_KEYS) | {k + side for k in PLAYER_KEYS for side in "AB"}


def save(path, data):
    write_text_if_changed(path, json.dumps(data, ensure_ascii=False, separators=(",", ":")) + "\n")


def load(path):
    return json.loads(path.read_bytes())


class PublisherUnavailable(Exception):
    """The provider returned an explicit block or cooling-off response."""


class Source:
    def __init__(self, provider, interval, *, retry=False):
        self.provider = provider
        self.interval = interval
        self.retry = retry
        self.session = requests.Session()
        self.session.headers.update(HEADERS if provider == "wta" else {"Accept": "application/json"})
        self.next_request = time.monotonic()
        self.pause_file = CACHE / f"{provider}-cooldown.json"

    def pause(self, status, retry_after=""):
        attempts = load(self.pause_file).get("attempts", 1) + 1 if self.pause_file.exists() else 1
        wait = max(30, self.interval) if self.provider == "itf" else min(86400, 3600 * 2 ** min(attempts - 1, 5))
        if retry_after.isdecimal():
            wait = max(wait, int(retry_after))
        now = utc_now()
        until = now + timedelta(seconds=wait)
        save(self.pause_file, {"until": until.isoformat(), "status": status, "attempts": attempts})
        raise PublisherUnavailable(f"{now.isoformat()} {self.provider} request failed ({status}), retry in {wait}s")

    def get(self, url, params=None, *, content_type="json"):
        while True:
            try:
                return self._request(url, params, content_type)
            except PublisherUnavailable as exc:
                if not self.retry:
                    raise
                print(str(exc), flush=True)
                wait_for_retry(self.pause_file)

    def _request(self, url, params, content_type):
        if self.pause_file.is_file():
            until = datetime.fromisoformat(load(self.pause_file)["until"])
            if utc_now() < until:
                raise PublisherUnavailable(f"{self.provider} paused until {until.isoformat()}")
        time.sleep(max(0, self.next_request - time.monotonic()))
        self.next_request = time.monotonic() + self.interval
        try:
            response = self.session.get(url, params=params, timeout=(10, 30))
        except (requests.Timeout, requests.ConnectionError) as exc:
            if self.provider != "itf":
                raise
            self.pause(type(exc).__name__)
        body = response.content.lstrip()
        blocked = (response.status_code in (403, 429) or (content_type == "json" and body.startswith(b"<"))
                   or b"Incapsula incident" in body[:3000])
        temporary = self.provider == "itf" and response.status_code in (408, 500, 502, 503, 504)
        if blocked or temporary:
            self.pause(response.status_code, response.headers.get("Retry-After", ""))
        response.raise_for_status()
        try:
            result = response.json() if content_type == "json" else response.content
        except requests.exceptions.JSONDecodeError:
            if self.provider != "itf":
                raise
            self.pause("invalid JSON")
        if self.pause_file.exists():
            self.pause_file.unlink()
        return result


def wait_for_retry(path):
    until = datetime.fromisoformat(load(path)["until"])
    while (remaining := (until - utc_now()).total_seconds()) > 0:
        time.sleep(min(60, remaining))


def wta_calendar(source, year, today):
    events = []
    page = 0
    while True:
        path = CACHE / f"wta-{year}-{page}.json"
        data = load(path) if path.exists() else source.get(WTA, {
            "page": page, "pageSize": 500, "excludeLevels": "ITF", "from": f"{year}-01-01",
            "to": f"{year}-12-31",
        })
        items, info = data["content"], data["pageInfo"]
        if not items or int(info["page"]) != page:
            raise ValueError(f"WTA {year} returned an invalid calendar page {page}")
        if not path.exists():
            save(path, data)
        events.extend(items)
        if len(events) >= int(info["numEntries"]) and data.get("last") is not False:
            break
        page += 1
    result = []
    for item in events:
        group = item["tournamentGroup"]
        # A December start can appear in the results of both adjacent calendar years.
        if int(item["year"]) != year:
            continue
        if not group.get("id") or not item.get("startDate") or not item.get("endDate"):
            continue
        if item.get("status", "").lower() in {"cancelled", "canceled", "upcoming"}:
            continue
        if str(item["year"]) in str(group.get("metadata", {}).get("cancelledSeasons", "")):
            continue
        if date.fromisoformat(item["endDate"][:10]) >= today - timedelta(days=1):
            continue
        if item.get("level") in {"ITF", "Grand Slam", "Olympics"} or group.get("name") == "UNITED CUP":
            continue
        result.append(item)
    return result


def wta_matches(source, item):
    tid, year = item["tournamentGroup"]["id"], item["year"]
    path = CACHE / f"matches-{year}-{tid}.json"
    sample = CACHE / f"sample-{year}-{tid}.json"
    if path.exists() or sample.exists():
        data = load(path if path.exists() else sample)
    else:
        data = source.get(f"{WTA}{tid}/{year}/matches?states=C")
    if not isinstance(data, dict) or not isinstance(data.get("matches"), list):
        raise ValueError("Invalid WTA match response")
    matches = [
        {k: v for k, v in row.items() if k in FIELDS}
        for row in data["matches"] if re.fullmatch(r"(?:LS|RS)\d+", str(row.get("MatchID", "")))
    ]
    if any(str(row.get("EventID")).lstrip("0") != str(tid) or str(row.get("EventYear")) != str(year)
           for row in matches):
        raise ValueError("Wrong WTA edition in match response")
    if not path.exists() or len(data["matches"]) != len(matches):
        save(path, {"matches": matches})
    return matches


def collect_wta(today):
    source = Source("wta", 8)
    events = []
    for year in range(FIRST_YEAR, today.year + 1):
        try:
            items = wta_calendar(source, year, today)
        except (requests.RequestException, ValueError, KeyError) as exc:
            print("calendar unavailable", year, type(exc).__name__, str(exc)[:120], flush=True)
            continue
        events.extend(item for item in items if item["year"] != 2020 or item.get("winners"))
        print("calendar", year, len(items), flush=True)
    save(CACHE / "wta-events.json", events)
    failures = {}
    for number, item in enumerate(events, 1):
        key = f"{item['year']}-{item['tournamentGroup']['id']}"
        try:
            matches = wta_matches(source, item)
            if not matches:
                failures[key] = "no singles results"
        except (requests.RequestException, ValueError, KeyError) as exc:
            failures[key] = type(exc).__name__ + ": " + str(exc)[:120]
        if number % 20 == 0 or number == len(events):
            save(CACHE / "wta-problems.json", failures)
            print("matches", number, "of", len(events), "exceptions", len(failures), flush=True)


def collect_pages(*, refresh=False):
    from cloudflare.draw_archive_wta import page

    source = Source("wta", 8)
    failures = {}
    pending = load(CACHE / "build-problems.json")
    events = [item for item in load(CACHE / "wta-events.json")
              if any(f"wta-{item['year']}-{item['tournamentGroup']['id']}:{code}" in pending
                     for code in ("MDS", "QS"))]
    for number, item in enumerate(events, 1):
        group = item["tournamentGroup"]
        key = f"{item['year']}-{group['id']}"
        if group["name"] == "UNITED CUP" or (item["year"] == 2020 and not item.get("winners")):
            continue
        if refresh and not (CACHE / f"brackets-{key}.json").exists():
            continue
        try:
            page(source, item, refresh=refresh)
        except (requests.RequestException, ValueError, KeyError) as exc:
            failures[key] = type(exc).__name__ + ": " + str(exc)[:120]
        if number % 10 == 0 or number == len(events):
            save(CACHE / "page-problems.json", failures)
            print("pages", number, "of", len(events), "exceptions", len(failures), flush=True)


def collect_pdfs():
    from cloudflare.draw_archive_pdf import read_pdf

    pending = load(CACHE / "build-problems.json")
    source = Source("wta", 8)
    failures = {}
    seen = set()
    for item in load(CACHE / "wta-events.json"):
        tid, year = item["tournamentGroup"]["id"], item["year"]
        key = f"{year}-{tid}"
        if key in seen or item["level"] == "Finals":
            continue
        seen.add(key)
        path = CACHE / f"matches-{key}.json"
        if not path.is_file():
            continue
        for prefix, code in (("LS", "MDS"), ("RS", "QS")):
            if f"wta-{key}:{code}" not in pending:
                continue
            matches = [r for r in load(path)["matches"] if r["MatchID"].startswith(prefix)]
            if not matches:
                continue
            pdf = CACHE / f"pdf-{key}-{code}.pdf"
            try:
                if not pdf.exists():
                    url = f"https://wtafiles.wtatennis.com/pdf/draws/{year}/{tid}/{code}.pdf"
                    body = source.get(url, content_type="pdf")
                    if not body.startswith(b"%PDF"):
                        raise ValueError("No published WTA PDF")
                    pdf.write_bytes(body)
                draw = read_pdf(pdf.read_bytes(), matches, code, year)
                save(CACHE / f"verified-{key}-{code}.json", draw)
            except (requests.RequestException, ValueError, KeyError, RuntimeError) as exc:
                failures[f"{key}:{code}"] = str(exc)[:120]
            save(CACHE / "pdf-problems.json", failures)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("provider", choices=("wta", "wta-pages", "wta-pdfs", "wta-refresh", "itf"))
    parser.add_argument("--wait", action="store_true", help="Resume at the saved publisher retry time.")
    parser.add_argument("--fill-archive", action="store_true", help="Write verified ITF sheets into draw_archive/.")
    args = parser.parse_args()
    if args.fill_archive and args.provider != "itf":
        parser.error("--fill-archive requires the ITF provider")
    CACHE.mkdir(parents=True, exist_ok=True)
    while True:
        try:
            if args.provider in ("wta-pages", "wta-refresh"):
                collect_pages(refresh=args.provider == "wta-refresh")
            elif args.provider == "wta-pdfs":
                collect_pdfs()
            elif args.provider == "itf":
                from cloudflare.draw_archive_itf import collect_itf

                collect_itf(madrid_today(), verify_sources=args.wait, fill_archive=args.fill_archive, retry=args.wait)
            else:
                collect_wta(madrid_today())
            return 0
        except PublisherUnavailable as exc:
            print(str(exc), flush=True)
            if not args.wait:
                return 2
            wait_for_retry(CACHE / f"{args.provider.split('-')[0]}-cooldown.json")


if __name__ == "__main__":
    # Keep one shared exception class when the provider modules import this module.
    from cloudflare.draw_archive_sources import main as run

    raise SystemExit(run())
