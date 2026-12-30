"""Export the women's rosters from the official United Cup teams pages."""

import argparse
import re
import time
from collections.abc import Callable
from pathlib import Path
from urllib.parse import urljoin, urlsplit

import requests
from bs4 import BeautifulSoup

from canonical_data import PlayerIdentityIndex
from http_client import get_with_retry
from pipeline_errors import SourceRequestError
from transactional_io import atomic_write_csv

TEAMS_URL = "https://www.unitedcup.com/en/scores/teams"
CSV_FIELDS = ("year", "group", "country", "player", "wta_id", "team_url", "profile_url")
FetchPage = Callable[[str], BeautifulSoup]


def edition(page: BeautifulSoup) -> int:
    years = {
        int(match[1])
        for link in page.select("a[href]")
        if (match := re.fullmatch(r"/en/scores/(\d{4})-schedule/?", urlsplit(link["href"]).path))
    }
    if len(years) != 1:
        raise ValueError("Cannot identify a single United Cup edition from the schedule link")
    return years.pop()


def team_links(page: BeautifulSoup, expected_teams: int) -> list[tuple[str, str, str]]:
    teams = []
    for link in page.select("a.country-link[href]"):
        country = link.select_one(".country-name")
        group = link.select_one(".country-group")
        url = urljoin(TEAMS_URL, link["href"])
        if not country or not group or not re.fullmatch(rf"{TEAMS_URL}/[a-z0-9-]+/?", url):
            raise ValueError(f"Unrecognized team link: {url}")
        teams.append((group.get_text(strip=True), country.get_text(strip=True), url))
    if len(teams) != expected_teams or len({url for _, _, url in teams}) != expected_teams:
        raise ValueError(f"Expected {expected_teams} distinct teams, found {len(teams)}")
    return sorted(teams)


def women_on_team(page: BeautifulSoup, team_url: str, fetch: FetchPage) -> list[dict[str, str]]:
    players = []
    for link in page.select("a.player-link[href]"):
        url = urljoin(team_url, link["href"])
        match = re.fullmatch(r"https://www\.unitedcup\.com/en/players/[^/]+/([A-Za-z0-9]+)/?", url)
        name = link.get_text(" ", strip=True)
        if not match or not name:
            raise ValueError(f"Unrecognized player on {team_url}: {url}")
        player_id = match[1]
        photo = link.select_one("object[data], img[src]")
        host = urlsplit(photo.get("data") or photo.get("src", "")).hostname if photo else None
        is_wta = host == "wtafiles.blob.core.windows.net"
        # Current ATP profile codes have four characters, including at least one letter.
        if len(player_id) == 4 and not player_id.isdigit() and not is_wta:
            continue
        if not player_id.isdigit():
            raise ValueError(f"Unexpected player ID for {name}: {player_id}")
        # A missing headshot should not silently remove a player from the roster.
        if not is_wta and "WTA Singles Ranking" not in fetch(url).get_text(" ", strip=True):
            raise ValueError(f"Cannot confirm the tour for {name}: {url}")
        players.append({"player": name, "wta_id": player_id, "profile_url": url})
    if not players:
        raise ValueError(f"No women's roster found on {team_url}")
    return players


def collect_roster(
    fetch: FetchPage, *, expected_year: int | None = None, expected_teams: int = 18
) -> tuple[int, list[dict[str, str]]]:
    index = fetch(TEAMS_URL)
    year = edition(index)
    if expected_year is not None and year != expected_year:
        raise ValueError(f"Expected the {expected_year} United Cup, found {year}")
    rows = []
    for group, country, url in team_links(index, expected_teams):
        page = fetch(url)
        if edition(page) != year:
            raise ValueError(f"Wrong edition on {url}")
        for player in women_on_team(page, url, fetch):
            rows.append({"year": str(year), "group": group, "country": country, "team_url": url, **player})
    if len({row["wta_id"] for row in rows}) != len(rows):
        raise ValueError("Duplicate WTA player IDs in the United Cup roster")
    return year, rows


def schedule_players(rows: list[dict[str, str]], directory: PlayerIdentityIndex) -> list[dict[str, str]]:
    """Resolve the official WTA IDs through the same directory used by player profiles."""
    players = []
    for row in rows:
        record = directory.by_wta_id.get(row["wta_id"])
        if not record or not record.itf_id or not record.country:
            raise ValueError(f"Incomplete player mapping for {row['player']} (WTA {row['wta_id']})")
        players.append({
            "wta_id": record.wta_id, "name": record.presentation_name, "country": record.country,
            "team": row["country"], "group": row["group"],
        })
    if len({player["wta_id"] for player in players}) != len(rows):
        raise ValueError("Multiple roster entries resolve to the same player")
    return players


def write_schedule_roster(year: int, rows: list[dict[str, str]]) -> Path:
    from config import PLAYER_IDENTITY_INDEX
    from utils import save_json_file

    players = schedule_players(rows, PLAYER_IDENTITY_INDEX)
    path = Path(__file__).with_name("web") / f"united-cup-{year}.json"
    save_json_file(path, players)
    return path


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--year", type=int, help="Require a particular edition instead of accepting the current one")
    parser.add_argument("--teams", type=int, default=18, help="Expected number of countries (default: 18)")
    parser.add_argument("--output", type=Path, help="CSV destination (default: .run_state/united-cup-YYYY.csv)")
    parser.add_argument("--schedule", action="store_true", help="Also write the verified roster for Schedule")
    args = parser.parse_args()
    with requests.Session() as session:
        def fetch(url: str) -> BeautifulSoup:
            if url != TEAMS_URL:
                time.sleep(0.35)
            response = get_with_retry(url, requester=session.request, component="united_cup", failure_status=None)
            return BeautifulSoup(response.content, "html.parser")

        try:
            year, rows = collect_roster(fetch, expected_year=args.year, expected_teams=args.teams)
            if args.schedule:
                print(f"Saved {write_schedule_roster(year, rows)}")
        except (ValueError, SourceRequestError) as error:
            parser.exit(1, f"United Cup roster unavailable: {error}\n")
    output = args.output or Path(".run_state") / f"united-cup-{year}.csv"
    atomic_write_csv(output, CSV_FIELDS, rows)
    print(f"{year} United Cup: {len(rows)} women from {args.teams} countries. Saved {output}")


if __name__ == "__main__":
    main()
