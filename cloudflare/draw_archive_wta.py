"""Read the WTA's published singles brackets, including byes and qualifying sections."""
from __future__ import annotations

import re
import unicodedata

from bs4 import BeautifulSoup, SoupStrainer

from cloudflare.draw_archive_sources import CACHE, load, save


def slug(name):
    name = unicodedata.normalize("NFKD", name).encode("ascii", "ignore").decode()
    return re.sub(r"[^a-z0-9]+", "-", name.lower()).strip("-")


def field(tag, selector):
    element = tag.select_one(selector)
    return element.get_text(" ", strip=True).strip("()") if element else ""


def player(row):
    link = row.select_one("a[data-player-id]")
    if not link:
        return None
    flag = link.select_one(".match-table__player-flag img")
    name = field(link, ".match-table__player-fullname")
    parts = re.match(r"^((?:[\w-]+\.\s*)+)\s+(.+)$", name)
    if parts:
        name = f"{parts[2]}, {parts[1]}"
    return {
        "wta_id": link["data-player-id"], "name": name, "country": flag.get("alt", "") if flag else "",
        "seed": field(row, ".match-table__player-seed"), "entry": field(row, ".match-table__player-entry"),
    }


def sets(row):
    result = []
    for cell in row.select(".match-table__score-cell"):
        if not any(c.startswith("js-score-set-") for c in cell["class"]):
            continue
        tb = field(cell, ".match-table__tie-break")
        games = "".join(t.strip() for t in cell.find_all(string=True, recursive=False))
        if games.isdecimal():
            result.append((int(games), tb))
    return result


def score(winner, loser, match):
    if match.select_one(".match-table__wo"):
        return "W/O"
    result = []
    for (a, ta), (b, tb) in zip(sets(winner), sets(loser), strict=False):
        suffix = tb if a > b else ta
        games = f"{a}-{b}" if max(a, b) >= 10 else f"{a}{b}"
        result.append(games + (f"({suffix})" if suffix.isdecimal() else ""))
    status = field(match, ".match-table__result-status")
    if status:
        result.append(status)
    return " ".join(result)


def parse_page(html, tid, year):
    # The WTA publishes separate live and legacy tabs for some editions. The live
    # tabs contain the player identifiers and the legacy tabs may omit them.
    controller = re.search(rb'data-widget="tournament-draw/draw-controller"[^>]+', html)
    if controller and (f'data-event-id="{tid}"'.encode() not in controller[0]
                       or f'data-event-year="{year}"'.encode() not in controller[0]):
        raise ValueError("Wrong WTA draw edition")
    sections = SoupStrainer("div", attrs={"data-event-type": ["LS", "RS"]})
    soup = BeautifulSoup(html, "html.parser", parse_only=sections, from_encoding="utf-8")
    draws = {}
    for section in soup.select("[data-event-type]"):
        code = section["data-event-type"]
        rounds = section.select(".js-draw-round")
        if not rounds:
            continue
        rows = []
        for rnd in rounds:
            matches = []
            for match in rnd.select(".js-match-status"):
                match_id = next((c for c in match["class"] if re.match(r"js-match-\d", c)), "")
                if match_id and not re.fullmatch(rf"js-match-0*{tid}-{year}-{code}\d+", match_id):
                    raise ValueError(f"Unexpected match identifier {match_id}")
                if not match_id and not controller:
                    raise ValueError("Missing WTA match identifier")
                teams = match.select(".match-table__row")
                if len(teams) != 2:
                    raise ValueError(f"Expected two sides in {match_id}")
                players = [player(team) for team in teams]
                winner_id = match.get("data-winner-id")
                winners = [i for i, p in enumerate(players) if p and p["wta_id"] == winner_id]
                if not winners:
                    winners = [i for i, team in enumerate(teams) if "is-winner" in team["class"]]
                winner = winners[0] if len(winners) == 1 else None
                bye = any(team.select_one(".match-table__player-name--bye") for team in teams)
                result = score(teams[winner], teams[1 - winner], match) if winner is not None else ""
                label = match_id.rsplit("-", 1)[-1] if match_id else f"page-{len(rows)}-{len(matches)}"
                matches.append([label, players, winner, result, bye])
            rows.append(matches)
        draws[code] = {"rounds": rows, "labels": [
            tag.get_text(" ", strip=True) for tag in section.select(".tournament-draw__round-title")
        ]}
    return draws


def page(source, item, *, refresh=False):
    group, year = item["tournamentGroup"], item["year"]
    tid = group["id"]
    key = f"{year}-{tid}"
    path = CACHE / f"brackets-{key}.json"
    if path.exists() and not refresh:
        return load(path)
    local = CACHE / f"page-{key}.html"
    url = f"https://www.wtatennis.com/tournaments/{tid}/{slug(group['name'])}/{year}/draws/"
    html = local.read_bytes() if local.is_file() else source.get(url, content_type="html")
    draws = parse_page(html, tid, year)
    if not draws:
        raise ValueError("No published singles brackets")
    save(path, draws)
    return draws
