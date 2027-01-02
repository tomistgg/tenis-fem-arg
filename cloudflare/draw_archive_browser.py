"""Verify archived women's singles draws using responses from public World Tennis pages."""
from __future__ import annotations

import argparse
import json
import re
import time
from collections import Counter
from functools import lru_cache
from pathlib import Path
from urllib.parse import parse_qs, urlsplit

from selenium import webdriver
from selenium.common.exceptions import TimeoutException, WebDriverException
from selenium.webdriver.chrome.service import Service
from selenium.webdriver.common.by import By
from selenium.webdriver.common.keys import Keys
from selenium.webdriver.support.ui import WebDriverWait

from canonical_data import PlayerIdentityIndex, load_player_rows, normalized_name
from cloudflare.build_draw_archive import itf_draw, itf_rounds
from cloudflare.draw_archive import bracket, check_draw, install_archive, read_archive, write_archive
from cloudflare.draw_archive_itf import RETAINED_DRAWS, SOURCE, TYPES, keep_archived_draw, known_slam_ids, slam_checks
from cloudflare.draw_archive_sources import CACHE, ITF, PublisherUnavailable, load, save
from cloudflare.draw_archive_wta import slug
from cloudflare.match_history import add_references, itf_references, results, season
from time_utils import utc_now

REPORT = CACHE / "itf-browser-review.json"
INTERVAL = 30


def targets(archive, *, slams_only=False):
    """Recheck disputed majors first, then reconstructed ITF brackets and remaining majors."""
    priority = {key for key, _ in slam_checks(archive, {})}
    for key, event in archive.items():
        if key.startswith("w-sl-"):
            yield (0 if key in priority else 2), key
        elif (not slams_only and key.startswith(("itf-", "w-itf-")) and season(key, event) == 2025
              and any(len(draw) == 4 for draw in event["draws"].values())):
            yield 1, key


def tournament_ids(archive, *, slams_only=False):
    ids = known_slam_ids(archive, Path("data/gs_matches_arg.csv"))
    if slams_only:
        return ids
    for line in (CACHE / "itf-2025-edition-keys.txt").read_text(encoding="utf-8").splitlines():
        tid, key = line.split("|")
        if key in archive:
            ids[key] = tid
        elif key == "itf-2025-1100200879":
            # The calendar lists Orlando by ID, the archive by its public key.
            ids["w-itf-usa-2025-052"] = tid
    return ids


def page_key(key):
    # ITF's older tournament pages use the edition before the year.
    historical = re.fullmatch(r"w-sl-(aus|fra|gbr|usa)-(20(?:1[6-9]|2[0-3]))-001", key)
    if historical:
        return f"w-sl-{historical[1]}-01a-{historical[2]}"
    # The archive distinguishes the January and December editions by date.
    # ITF calls them the first and second Australian Open of 1977.
    return {
        "w-sl-aus-01a-1977-january": "w-sl-aus-01a-1977",
        "w-sl-aus-01a-1977": "w-sl-aus-02a-1977",
    }.get(key, key)


def page_url(key, event):
    year = season(key, event)
    if key.startswith("w-itf-") and event.get("tournamentLink"):
        # The calendar supplies the exact slug, including the ITF spelling of +H.
        path = event["tournamentLink"].rstrip("/")
        if not re.fullmatch(rf"/en/tournament/[^/?#\\]+/[a-z]{{3}}/{year}/{re.escape(key)}", path):
            raise ValueError(f"Unexpected ITF calendar link for {key}")
        return f"https://www.world.tennis{path}/draws-and-results/"
    name = "French Open" if key.startswith("w-sl-fra-") else event["name"]
    if key == "w-sl-aus-01a-1968":
        name = "Australian Championships"
    return (f"https://www.world.tennis/en/tournament/{slug(name)}/{event['country'].lower()}/"
            f"{year}/{page_key(key)}/draws-and-results/")


def parse_response(url, payload, expected_id):
    """Keep the original parameters, including the tour type chosen by the official page."""
    parts = urlsplit(url)
    if (parts.scheme != "https" or parts.netloc != "www.world.tennis"
            or parts.path != urlsplit(ITF).path + "GetDrawsheet"):
        raise ValueError("Unexpected draw source")
    params = {name: values[0] for name, values in parse_qs(parts.query).items() if len(values) == 1}
    tid = params["tournamentId"]
    if not tid.isdecimal() or (expected_id and tid != expected_id):
        raise ValueError("Unexpected tournament ID")
    if params.get("matchTypeCode") != "S" or params.get("weekNumber") != "0":
        raise ValueError("Unexpected draw classification")
    code = TYPES[params["eventClassificationCode"]]
    if not payload.get("koGroups") and not payload.get("rrGroups"):
        raise ValueError("Empty draw sheet")
    return code, tid, params


def sheet_info(key, event, url, data, expected_id):
    code, tid, params = parse_response(url, data, expected_id)
    return {"info": {"key": key, "event_id": tid, "type": code, "name": event["name"],
                     "start_date": event["start"], "end_date": event["end"], "country": event["country"],
                     "surface": event["surface"], "week_number": 0, "source": ITF + "GetDrawsheet",
                     "params": params}, "data": data}


def response_body(browser, event):
    response = event["response"]
    if response["status"] in (403, 408, 429, 500, 502, 503, 504) or response["mimeType"] == "text/html":
        raise PublisherUnavailable(f"ITF returned {response['status']} {response['mimeType']}")
    if response["status"] != 200 or response["mimeType"] != "application/json":
        raise ValueError(f"Unexpected draw response {response['status']}")
    return json.loads(browser.execute_cdp_cmd("Network.getResponseBody", {"requestId": event["requestId"]})["body"])


def capture(browser, key, event, tid, pending):
    """Read the actual singles responses from the page, including its qualifying selector."""
    browser.get_log("performance")
    if key.startswith("itf-"):
        # Two older editions are indexed by numeric ID only.
        for code in pending:
            classification = "M" if code == "MDS" else "Q"
            url = (f"{ITF}GetDrawsheet?eventClassificationCode={classification}&matchTypeCode=S"
                   f"&tourType=N&tournamentId={tid}&weekNumber=0")
            browser.get(url)
            body = browser.find_element(By.TAG_NAME, "body").text
            if not body.lstrip().startswith("{"):
                raise PublisherUnavailable("ITF did not return a singles sheet")
            yield sheet_info(key, event, url, json.loads(body), tid)
        return
    browser.get(page_url(key, event))
    if any(text in browser.page_source for text in ("Incapsula incident", "Request unsuccessful", "Access Denied")):
        raise PublisherUnavailable("ITF blocked the tournament page")
    if f"/{page_key(key)}/" not in urlsplit(browser.current_url).path:
        raise ValueError("Tournament page redirected to another event")
    wait = WebDriverWait(browser, 12)
    responses = {}

    def receive(driver, code):
        for item in driver.get_log("performance"):
            message = json.loads(item["message"])["message"]
            params = message.get("params", {})
            if message["method"] == "Network.responseReceived":
                url = params["response"]["url"]
                if url.startswith(ITF + "GetDrawsheet?"):
                    responses[params["requestId"]] = params
            if message["method"] != "Network.loadingFinished" or params["requestId"] not in responses:
                continue
            response = responses.pop(params["requestId"])
            data = response_body(driver, response)
            sheet = sheet_info(key, event, response["response"]["url"], data, tid)
            if sheet["info"]["type"] == code:
                return sheet
        return None

    main = wait.until(lambda driver: receive(driver, "MDS"))
    if "MDS" in pending:
        yield main
    if "QS" in pending:
        for button in browser.find_elements(By.TAG_NAME, "button"):
            if button.is_displayed() and button.text.strip() in {"Rechazar", "Reject", "Reject all", "Decline"}:
                button.click()
                break
        field = wait.until(lambda driver: driver.find_element(
            By.XPATH, "//div[normalize-space(.)='Main Draw' and not(*)]/../descendant::input"))
        field.send_keys("Qualifying", Keys.ENTER)
        yield wait.until(lambda driver: receive(driver, "QS"))


def full_name(player):
    name = player[1]
    if ", " in name:
        family, given = name.split(", ", 1)
        name = f"{given} {family}"
    return normalized_name(name), player[2]


@lru_cache(maxsize=1)
def player_identities():
    return PlayerIdentityIndex(load_player_rows(Path("data/player_aliases_wta_itf.json")))


def match_players(original, official):
    """Resolve archive-only IDs by full name, registered alias or a confirmed first-round opponent."""
    ids = {player[0] for player in official[0] if player}
    names = {}
    for player in official[0]:
        if player:
            name = full_name(player)
            names[name] = player[0] if name not in names else None
    resolved = {}
    for player in original[0]:
        if not player:
            continue
        pid = player[0]
        if pid in ids:
            resolved[pid] = pid
        elif isinstance(pid, str) and pid.startswith("crt-"):
            name, country = full_name(player)
            resolved[pid] = names.get((name, country))
            if resolved[pid] is None:
                identity = player_identities().by_unique_name.get(name)
                if identity and identity.country == country:
                    candidates = [int(value) for value in identity.source_ids("itf") if int(value) in ids]
                    if len(candidates) == 1:
                        resolved[pid] = candidates[0]
    opponents = {}
    for left, right in zip(official[0][::2], official[0][1::2], strict=True):
        if left and right:
            opponents[left[0]] = right
            opponents[right[0]] = left
    for left, right in zip(original[0][::2], original[0][1::2], strict=True):
        for player, other in ((left, right), (right, left)):
            if not player or not other or resolved.get(player[0]) or not isinstance(player[0], str):
                continue
            candidate = opponents.get(resolved.get(other[0]))
            if not candidate or candidate[0] in resolved.values():
                continue
            old_name, country = full_name(player)
            new_name, new_country = full_name(candidate)
            old_parts, new_parts = old_name.split(), new_name.split()
            if (country and country == new_country and len(old_parts) > 1 and len(new_parts) > 1
                    and old_parts[0][0] == new_parts[0][0]
                    and (old_parts[0] == new_parts[0] or old_parts[-1] in new_parts[-1].split("-"))):
                resolved[player[0]] = candidate[0]
    for player in original[0]:
        if player and not resolved.get(player[0]):
            raise ValueError(f"Unmatched entrant {player[1]}")
    if len(set(resolved.values())) != len(resolved):
        raise ValueError("Ambiguous player identity")
    return resolved


def aligned_draw(data, code, original):
    """Some historic sheets list matches by ID. Use the existing bracket only to anchor their order."""
    rounds = itf_rounds(data)
    if not original[1] or len(original[1]) != len(rounds):
        raise ValueError("No matching bracket for an unordered sheet")
    roster = [([p["itf_id"], p["name"], p["country"]] if p else None) for match in rounds[0] for p in match[1]]
    resolved = match_players(original, [roster])
    expected = [resolved[p[0]] if p else None for p in original[0]]
    aligned = []
    for row in rounds:
        pairs = {}
        for match in row:
            sides = tuple(p["itf_id"] if p else None for p in match[1])
            if sides in pairs or sides[::-1] in pairs:
                raise ValueError("Ambiguous match in unordered sheet")
            pairs[sides] = match
        ordered = []
        advanced = []
        for pair in zip(expected[::2], expected[1::2], strict=True):
            match = pairs.pop(pair, None)
            if match is None:
                reverse = pairs.pop(pair[::-1], None)
                if reverse is None:
                    raise ValueError("Unconfirmed match order in historical sheet")
                mid, players, winner, score, bye = reverse
                match = [mid, players[::-1], None if winner is None else 1 - winner, score, bye]
            ordered.append(match)
            winner = match[2]
            advanced.append(pair[winner] if winner is not None else pair[0] or pair[1])
        if pairs:
            raise ValueError("Unmatched entries in historical sheet")
        aligned.append(ordered)
        expected = advanced
    return bracket("itf", aligned, code)


def compare(original, official, code):
    """Allow position changes and additional results, but flag any lost match or score."""
    resolved = match_players(original, official)
    before = Counter((rnd, resolved[winner[0]], resolved[loser[0]], score)
                     for rnd, winner, loser, score in results(original, code))
    after = Counter((rnd, winner[0], loser[0], score) for rnd, winner, loser, score in results(official, code))
    if before - after:
        raise ValueError(f"{sum((before - after).values())} existing results differ from the official sheet")
    return sum(after.values()) - sum(before.values())


def apply_sheets(archive, key, sheets, report, preview=None):
    event = archive[key]
    refs = {}
    changes = {}
    for sheet in sheets:
        info = sheet["info"]
        code = info["type"]
        classification = "M" if code == "MDS" else "Q"
        path = SOURCE / f"itf-{info['event_id']}_{classification}_0.json"
        if path.exists() and load(path)["info"]["key"] != key:
            raise ValueError("Tournament ID belongs to another event")
        save(path, sheet)
        review = {"sheet": path.name}
        if keep_archived_draw(archive, key, code):
            report[f"{key}:{code}"] = {**review, "status": "archive_retained"}
            continue
        try:
            original = event["draws"][code]
            try:
                official = itf_draw(sheet["data"], code)
            except ValueError as exc:
                if not str(exc).startswith("Players do not advance"):
                    raise
                official = aligned_draw(sheet["data"], code, original)
                review["order"] = "matched against archived bracket"
            check_draw(official, code)
            added = compare(original, official, code)
            changes[code] = official
            add_references(refs, key, *itf_references(sheet))
            review.update(status="verified", added_matches=added)
        except (ValueError, KeyError) as exc:
            review.update(status="review", error=str(exc))
        report[f"{key}:{code}"] = review
    if changes:
        event["draws"].update(changes)
        write_archive(archive, history_refs=refs)
    save(REPORT, report)
    if changes and preview:
        try:
            install_archive(preview)
        except OSError as exc:
            print("Local preview refresh failed:", exc, flush=True)


def record_archive_decisions(archive, report):
    """Keep the original diagnostic and distinguish a retained draw from an ITF verification."""
    for key, codes in RETAINED_DRAWS.items():
        for code in codes:
            if keep_archived_draw(archive, key, code):
                report.setdefault(f"{key}:{code}", {})["status"] = "archive_retained"


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--driver", type=Path, required=True)
    parser.add_argument("--preview", type=Path)
    parser.add_argument("--slams-only", action="store_true", help="Check only Grand Slam singles and qualifying.")
    args = parser.parse_args()
    archive = read_archive()
    ids = tournament_ids(archive, slams_only=args.slams_only)
    report = load(REPORT) if REPORT.exists() else {}
    record_archive_decisions(archive, report)
    queue = sorted(targets(archive, slams_only=args.slams_only),
                   key=lambda row: (-row[0], archive[row[1]]["start"]), reverse=True)
    options = webdriver.ChromeOptions()
    options.add_argument("--headless=new")
    options.set_capability("goog:loggingPrefs", {"performance": "ALL"})
    started = 0.0
    with webdriver.Chrome(service=Service(str(args.driver)), options=options) as browser:
        browser.set_page_load_timeout(25)
        for _, key in queue:
            event = archive[key]
            pending = [code for code in event["draws"] if not report.get(f"{key}:{code}", {}).get("sheet")]
            if not pending:
                continue
            time.sleep(max(0, started + INTERVAL - time.monotonic()))
            started = time.monotonic()
            print(utc_now().isoformat(), key, event["name"], flush=True)
            received = []
            try:
                received.extend(capture(browser, key, event, ids.get(key), pending))
            except PublisherUnavailable as exc:
                if received:
                    apply_sheets(archive, key, received, report, args.preview)
                print("Stopped:", exc, flush=True)
                return 2
            except (TimeoutException, ValueError, KeyError, WebDriverException) as exc:
                message = ("Tournament draw did not load within 12 seconds" if isinstance(exc, TimeoutException)
                           else str(exc).splitlines()[0][:140] or type(exc).__name__)
                for code in set(pending) - {sheet["info"]["type"] for sheet in received}:
                    report[f"{key}:{code}"] = {"status": "unavailable", "error": message}
            apply_sheets(archive, key, received, report, args.preview)
            print("Checked", Counter(row["status"] for row in report.values()), flush=True)
    print("Finished", Counter(row["status"] for row in report.values()), flush=True)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
