"""
Incremental update for tournament draw sizes.
- Scans a weekday-specific draw window: Monday includes last and current week,
  Tuesday-Saturday current week only, and Sunday includes current and next week
- Reuses every valid draw size already saved instead of polling it again
- Adds newly published sizes and resolves earlier zero-size placeholders
- Removes entries older than 55 weeks
"""

import json
import os
import re
import signal
import sys
import time
import unicodedata
from contextlib import contextmanager
from datetime import datetime, timedelta

from requests import RequestException
from selenium import webdriver
from selenium.common.exceptions import WebDriverException
from selenium.webdriver.chrome.options import Options
from selenium.webdriver.chrome.service import Service
from urllib3.exceptions import HTTPError
from webdriver_manager.chrome import ChromeDriverManager

BASE_DIR = os.path.dirname(os.path.abspath(__file__))
_REPO_ROOT = os.path.dirname(BASE_DIR)
if _REPO_ROOT not in sys.path:
    sys.path.insert(0, _REPO_ROOT)

from cloudflare.collector_client import CollectorClient, CollectorError
from cloudflare.itf_request_audit import audit_itf_browser, enable_itf_browser_audit
from config import ITF_CALENDAR_CACHE_FILE
from draws import (
    _parse_itf_draw,
    fetch_cloudflare_wta_draw,
    fetch_draw_pdf_bytes,
    parse_draw_pdf,
    record_wta_draw_source,
    wta_draw_polling_open,
)
from http_client import get_with_retry
from itf import ITF_BASE_URL, ITF_CALENDAR_PAGE_URL, _is_cancelled_itf_calendar_item, get_itf_level
from itf_drawsheet_cache import cloudflare_drawsheet, get_cached_drawsheet, save_drawsheet
from lazy_browser import LazyBrowserSession
from pipeline_errors import DataValidationError
from run_state import report_run_issue
from runtime_logging import get_logger
from runtime_paths import DATA_DIR as RUNTIME_DATA_DIR
from time_utils import madrid_today

DATA_DIR = str(RUNTIME_DATA_DIR)
from utils import (
    compress_tournament_draw_sizes,
    expand_draws_store_cache,
    expand_itf_calendar_cache,
    expand_points_distribution,
    expand_tournament_draw_sizes,
    load_cache,
    save_json_array_one_line_per_item,
)
from wta_calendar_cache import get_shared_wta_calendar

logger = get_logger("draw-sizes")
POINTS_DIST_PATH = os.path.join(DATA_DIR, "points_distribution.json")
OUTPUT_PATH = os.path.join(DATA_DIR, "tournament_draw_sizes.json")


class DrawSizeLookupDeferred(Exception):
    pass


def _stop_lookups(*_signal_args):
    raise DrawSizeLookupDeferred("Draw-size lookup budget reached. Pending editions will be retried on later runs.")


def _check_lookup_deadline(deadline):
    if time.monotonic() >= deadline:
        _stop_lookups()


@contextmanager
def _lookup_budget(seconds):
    deadline = time.monotonic() + seconds
    _check_lookup_deadline(deadline)
    if not hasattr(signal, "setitimer"):
        yield deadline
        return

    # On the Linux runner, interrupt a pacing sleep or network call before the parent kills the subprocess.
    previous = signal.signal(signal.SIGALRM, _stop_lookups)
    try:
        signal.setitimer(signal.ITIMER_REAL, seconds)
        yield deadline
    finally:
        signal.setitimer(signal.ITIMER_REAL, 0)
        signal.signal(signal.SIGALRM, previous)

# ── Shared ─────────────────────────────────────────────────────────────────────


def get_monday(date_str):
    if not date_str:
        return None
    if "T" in date_str:
        date_str = date_str.split("T")[0]
    dt = datetime.strptime(date_str, "%Y-%m-%d")
    monday = dt - timedelta(days=dt.weekday())
    return monday.strftime("%Y-%m-%d")


def get_draw_lookup_range(today=None):
    """Return the draw lookup window for the current Madrid weekday.

    Monday keeps the previous week in scope for late results. Tuesday through
    Saturday only need the current week. Sunday also looks ahead one week so
    newly published draws are available before Monday's run.
    """
    today = today or madrid_today()
    week_start = today - timedelta(days=today.weekday())
    if today.weekday() == 0:  # Monday: last + current week
        start = week_start - timedelta(days=7)
        end = week_start + timedelta(days=6)
    elif today.weekday() == 6:  # Sunday: current + next week
        start = week_start
        end = week_start + timedelta(days=13)
    else:  # Tuesday-Saturday: current week
        start = week_start
        end = week_start + timedelta(days=6)
    return start.strftime("%Y-%m-%d"), end.strftime("%Y-%m-%d")


def load_existing():
    if os.path.exists(OUTPUT_PATH):
        with open(OUTPUT_PATH, encoding="utf-8") as f:
            return expand_tournament_draw_sizes(json.load(f))
    return []


def save_results(data):
    save_json_array_one_line_per_item(
        OUTPUT_PATH,
        compress_tournament_draw_sizes(data),
    )


def _normalized_tournament_name(value):
    normalized = unicodedata.normalize("NFKD", str(value or ""))
    ascii_name = "".join(char for char in normalized if not unicodedata.combining(char))
    return re.sub(r"[^a-z0-9]+", " ", ascii_name.casefold()).strip()


def _has_valid_draw_size(entry):
    """Return whether an entry contains a published main-draw size."""
    try:
        return int(entry.get("mainDrawSize") or 0) > 0
    except (AttributeError, TypeError, ValueError):
        return False


def _tournament_aliases(entry):
    """Return durable identities for old and new compact draw-size rows."""
    source = str(entry.get("source") or "").upper()
    date = str(entry.get("date") or "")
    aliases = set()

    if source == "WTA":
        tournament_id = str(entry.get("tournamentId") or "").strip()
        if tournament_id:
            aliases.add(("WTA_ID", tournament_id, date))
    elif source == "ITF":
        # Older compact rows did not retain tournamentKey. New rows also store
        # it in the shared tournamentId slot, while the name alias keeps those
        # legacy rows cacheable without a data migration.
        tournament_key = str(entry.get("tournamentKey") or entry.get("tournamentId") or "").strip().casefold()
        if tournament_key:
            aliases.add(("ITF_KEY", tournament_key, date))

    name = _normalized_tournament_name(entry.get("tournamentName"))
    if name and (source != "WTA" or not aliases):
        aliases.add((f"{source}_NAME", name, date))
    return aliases


def _valid_draw_size_aliases(entries):
    aliases = set()
    for entry in entries:
        if _has_valid_draw_size(entry):
            aliases.update(_tournament_aliases(entry))
    return aliases


def _draw_size_is_saved(entry, saved_aliases):
    return bool(saved_aliases and _tournament_aliases(entry) & saved_aliases)


def _merge_draw_size_updates(existing, updates):
    """Append missing sizes and replace matching unresolved legacy rows."""
    added = 0
    updated = 0
    for candidate in updates:
        if not _has_valid_draw_size(candidate):
            continue

        aliases = _tournament_aliases(candidate)
        matching_indexes = [
            index
            for index, entry in enumerate(existing)
            if aliases & _tournament_aliases(entry)
        ]
        if any(_has_valid_draw_size(existing[index]) for index in matching_indexes):
            continue
        if matching_indexes:
            existing[matching_indexes[0]] = candidate
            updated += 1
        else:
            existing.append(candidate)
            added += 1
    return added, updated


def _note_unverified_size(identity, draw):
    report_run_issue(
        "draw-sizes", "defer draw size", DrawSizeLookupDeferred("Draw size is awaiting verification."),
        severity="notice", context={**identity, "draw": draw},
    )


# ── WTA ────────────────────────────────────────────────────────────────────────


def _wta_qualifying_bracket_size(draw) -> int | None:
    if not draw or draw.get("qualifiers"):
        return None
    size = draw.get("draw_size")
    players = draw.get("players")
    if type(size) is not int or size not in {8, 16, 24, 32} or not isinstance(players, list) or not players:
        return None
    try:
        slots = [player["pos"] for player in players] + list(draw.get("byes") or [])
        if sorted(slots) == list(range(1, size + 1)):
            return size
    except (KeyError, TypeError):
        pass
    return None


def wta_qualifying_draw_size(tournament_id, year, start_date, *, shared_only=False) -> int | None:
    draw = fetch_cloudflare_wta_draw(tournament_id, year, start_date, "QS")
    if (size := _wta_qualifying_bracket_size(draw)) is not None:
        record_wta_draw_source(tournament_id, year, start_date, "QS", "cloudflare", purpose="draw-size")
        return size
    if shared_only:
        # The separate WTA draw collector can already have an accepted PDF bracket.
        key_pattern = rf"https://www\.wtatennis\.com/tournaments/{tournament_id}/[^/]+/{year}/player-list"
        for filename in ("draws_store_cache.json", "wtn_singles_draw_history.json"):
            events = expand_draws_store_cache(load_cache(os.path.join(DATA_DIR, filename)))
            for key, event in events.items():
                if not re.fullmatch(key_pattern, key) or (event.get("meta") or {}).get("startDate") != start_date:
                    continue
                if (size := _wta_qualifying_bracket_size((event.get("draws") or {}).get("QS"))) is not None:
                    return size
        return None
    if not wta_draw_polling_open(start_date):
        return None
    pdf = fetch_draw_pdf_bytes(tournament_id, year, "QS")
    if pdf is None:
        return None
    try:
        draw = parse_draw_pdf(pdf)
    except (RuntimeError, OSError, ValueError, TypeError, IndexError) as exc:
        logger.debug("WTA qualifying draw PDF could not be parsed for %s/%s: %s", tournament_id, year, exc)
        return None
    if "QUALIFYING" not in draw.get("draw_type", "").upper():
        return None
    size = _wta_qualifying_bracket_size(draw)
    if size is not None:
        record_wta_draw_source(tournament_id, year, start_date, "QS", "pdf", purpose="draw-size")
    return size


def wta_get_description(level, main_draw_size, qual_size):
    if level == "WTA 1000":
        if main_draw_size > 64:
            return "WTA 1000 (96M, 48Q)"
        return "WTA 1000 (56M, 32Q)"
    if level == "WTA 500":
        if main_draw_size >= 48:
            return "WTA 500 (48M, 24Q)"
        if main_draw_size == 0:
            return None
        return "WTA 500 (30/28M, 24/16Q)"
    if level == "WTA 250":
        return "WTA 250 (32M, 24/16Q)"
    if level == "WTA 125":
        if qual_size <= 8:
            return "WTA 125 (32M, 8Q)"
        return "WTA 125 (32M, 16Q)"
    return None


def wta_build_tournament_name(tournament):
    title = tournament.get("title", "")
    country = tournament.get("country", "")
    if country and title.endswith(f", {country}"):
        return title[: -len(f", {country}")]
    return title


def _load_wta_calendar_cache(from_date, to_date):
    """Read the calendar already accepted for publication."""
    try:
        return get_shared_wta_calendar(
            from_date, to_date, exclude_levels={"Grand Slam"}, component="draw-sizes-wta-calendar", cached_only=True,
        )
    except DataValidationError as exc:
        report_run_issue("draw-sizes", "read WTA calendar for draw sizes", exc, severity="notice")
        return []


def fetch_wta_updates(from_date, to_date, desc_set, saved_size_aliases=None, *,
                      deadline=float("inf"), shared_only=False):
    logger.info("Fetching WTA tournaments...")
    saved_size_aliases = saved_size_aliases or set()
    tournaments = _load_wta_calendar_cache(from_date, to_date)
    logger.debug(f"  Using shared WTA calendar ({len(tournaments)} tournaments).")
    logger.info(f"  Found {len(tournaments)} WTA tournaments in range")

    today = madrid_today()
    for t in tournaments:
        _check_lookup_deadline(deadline)
        t_id = t.get("tournamentGroup", {}).get("id")
        level = t.get("level", "")
        start_date = t.get("startDate", "")
        year = int(start_date[:4]) if start_date else today.year
        main_draw_size = t.get("singlesDrawSize", 0)

        name = wta_build_tournament_name(t)
        date = get_monday(start_date)

        identity = {
            "source": "WTA",
            "date": date,
            "tournamentName": name,
            "tournamentId": str(t_id) if t_id else "",
        }
        if _draw_size_is_saved(identity, saved_size_aliases):
            logger.debug(f"  {name}: using permanently saved draw size")
            continue

        if type(main_draw_size) is not int or not 2 <= main_draw_size <= 128:
            _note_unverified_size(identity, "main")
            continue
        qual_size = 0
        if level == "WTA 125":
            if not t_id:
                qual_size = None
            elif shared_only:
                qual_size = wta_qualifying_draw_size(t_id, year, start_date, shared_only=True)
            else:
                qual_size = wta_qualifying_draw_size(t_id, year, start_date)
            if qual_size is None:
                if start_date[:10] <= today.isoformat():
                    _note_unverified_size(identity, "qualifying")
                continue

        desc = wta_get_description(level, main_draw_size, qual_size)
        if desc and desc not in desc_set:
            desc = None

        yield {
            "source": "WTA",
            "date": date,
            "tournamentName": name,
            "tournamentId": str(t_id) if t_id else "",
            "category": level,
            "mainDrawSize": main_draw_size,
            "qualifyingSize": qual_size,
            "description": desc,
        }

        q_info = f", {qual_size}Q" if qual_size else ""
        logger.debug(f"  {name}: {level}, {main_draw_size}M{q_info} -> {desc or 'NO MATCH'}")

# ── ITF ────────────────────────────────────────────────────────────────────────


def itf_count_draw_size(data) -> int | None:
    """Count verified entrants in the opening draw, including all qualifying groups."""
    groups = data.get("koGroups") if isinstance(data, dict) else None
    if not isinstance(groups, list):
        return None
    entrants = set()
    try:
        for group in groups:
            draw = _parse_itf_draw({"koGroups": [group]}, include_all_players=True)
            if not draw or not draw["players"]:
                return None
            players = draw["players"]
            slots = [player["pos"] for player in players] + draw["byes"]
            if sorted(slots) != list(range(1, draw["draw_size"] + 1)):
                return None
            for player in players:
                player_id = player["itf_id"]
                if not player_id.isdigit() or player_id in entrants:
                    return None
                entrants.add(player_id)
    except (AttributeError, KeyError, TypeError, ValueError):
        return None
    return len(entrants)


def itf_fetch_drawsheet(t_id, classification, week_number=0):
    t_id = _normalize_itf_tournament_id(t_id)
    if t_id is None:
        logger.debug("  Skipping ITF drawsheet fetch with no valid tournament ID")
        return None

    cached = get_cached_drawsheet(t_id, classification, week_number)
    if itf_count_draw_size(cached):
        return cached
    shared, _ = cloudflare_drawsheet(t_id, classification, week_number, accepted_only=True)
    if itf_count_draw_size(shared):
        return shared
    stale_cached = get_cached_drawsheet(
        t_id,
        classification,
        week_number,
        allow_stale=True,
    )

    url = f"{ITF_BASE_URL}/tennis/api/TournamentApi/GetDrawsheet"
    headers = {
        "User-Agent": (
            "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
            "AppleWebKit/537.36 (KHTML, like Gecko) Chrome/114.0.0.0 Safari/537.36"
        ),
        "Referer": f"{ITF_BASE_URL}/en/tournament/draws-and-results/print/?tournamentId={t_id}&circuitCode=WT",
        "Origin": ITF_BASE_URL,
        "Accept": "application/json, text/plain, */*",
    }
    params = {
        "eventClassificationCode": classification,
        "matchTypeCode": "S",
        "tourType": "N",
        "tournamentId": str(t_id),
        "weekNumber": week_number,
    }
    data = None
    try:
        r = get_with_retry(
            url,
            component="draw-sizes-itf",
            attempts=1,
            failure_status=None,
            params=params,
            headers=headers,
        )
        data = r.json()
    except (RuntimeError, RequestException, TypeError, ValueError) as exc:
        logger.debug(f"  ITF drawsheet fetch failed for {t_id}: {exc}")
    size = itf_count_draw_size(data)
    if not size and itf_count_draw_size(stale_cached):
        return stale_cached
    if size is not None:
        save_drawsheet(t_id, classification, week_number, data)
        return data
    return None


def itf_parse_descriptions(points_dist):
    descs = []
    for entry in points_dist:
        d = entry.get("Description", "")
        if not any(d.startswith(cat) for cat in ["W15", "W25", "W35", "W50", "W60", "W75", "W100"]):
            continue
        if "(" not in d:
            continue
        inner = d.split("(")[1].rstrip(")")
        parts = inner.split(",")
        if len(parts) != 2:
            continue
        m_str = parts[0].strip().replace("M", "")
        q_str = parts[1].strip().replace("Q", "")
        descs.append(
            {
                "description": d,
                "category": d.split(" ")[0],
                "main_size": int(m_str),
                "qual_sizes": [int(x) for x in q_str.split("/")],
            }
        )
    return descs


def itf_round_to_draw_size(actual, valid_sizes):
    return next((size for size in sorted(valid_sizes) if actual <= size), None)


def itf_find_description(category, actual_main, actual_qual, descriptions):
    cat_descs = [d for d in descriptions if d["category"] == category]
    if not cat_descs:
        return None
    valid_m_sizes = sorted(set(d["main_size"] for d in cat_descs))
    rounded_m = itf_round_to_draw_size(actual_main, valid_m_sizes)
    if rounded_m is None:
        return None
    m_descs = [d for d in cat_descs if d["main_size"] == rounded_m]
    if not m_descs:
        return None
    all_q_sizes = set()
    for d in m_descs:
        all_q_sizes.update(d["qual_sizes"])
    rounded_q = itf_round_to_draw_size(actual_qual, sorted(all_q_sizes))
    if rounded_q is None:
        return None
    for d in m_descs:
        if rounded_q in d["qual_sizes"]:
            return d["description"]
    return None


ITF_EVENT_FILTERS_CACHE_FILE = os.path.join(DATA_DIR, "itf_event_filters_cache.json")
ITF_BROWSER_ERRORS = (WebDriverException, HTTPError, OSError, RequestException)


def _load_itf_calendar_cache(from_date, to_date):
    """Return filtered items from the persistent year-wide calendar cache."""
    try:
        with open(ITF_CALENDAR_CACHE_FILE, encoding="utf-8") as f:
            data = expand_itf_calendar_cache(json.load(f))
        items = data.get("items", []) if isinstance(data, dict) else (data or [])
    except (OSError, UnicodeError, json.JSONDecodeError, KeyError, TypeError, ValueError):
        return None
    lo = datetime.strptime(from_date, "%Y-%m-%d").date()
    hi = datetime.strptime(to_date, "%Y-%m-%d").date()
    results = []
    for item in items:
        s = str(item.get("startDate") or "")[:10]
        try:
            sd = datetime.strptime(s, "%Y-%m-%d").date()
        except ValueError:
            continue
        if lo <= sd <= hi:
            results.append(item)
    return results if results else None


def _load_itf_id_cache():
    """Return dict of tournamentKey (lower) -> tournamentId from persistent cache."""
    try:
        with open(ITF_EVENT_FILTERS_CACHE_FILE, encoding="utf-8") as f:
            data = json.load(f)
        if not isinstance(data, dict):
            return {}
        normalized = {}
        for key, value in data.items():
            tournament_id = _normalize_itf_tournament_id(value)
            if tournament_id is not None:
                normalized[str(key).lower()] = tournament_id
        return normalized
    except (OSError, UnicodeError, json.JSONDecodeError, AttributeError, TypeError, ValueError):
        return {}


def _normalize_itf_tournament_id(value):
    """Return a positive numeric ITF ID, rejecting legacy ``"None"`` values."""
    try:
        tournament_id = int(str(value).strip())
    except (TypeError, ValueError):
        return None
    return str(tournament_id) if tournament_id > 0 else None


def _make_itf_driver():
    chrome_options = Options()
    enable_itf_browser_audit(chrome_options)
    chrome_options.add_argument("--headless=new")
    chrome_options.add_argument("--no-sandbox")
    chrome_options.add_argument("--disable-dev-shm-usage")
    chrome_options.add_argument("--disable-gpu")
    chrome_options.add_argument("--disable-blink-features=AutomationControlled")
    chrome_options.add_argument("window-size=1920,1080")
    chrome_options.add_argument(
        "user-agent=Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
        "AppleWebKit/537.36 (KHTML, like Gecko) Chrome/114.0.0.0 Safari/537.36"
    )
    if chrome_binary := os.getenv("CHROME_BINARY"):
        chrome_options.binary_location = chrome_binary
    service = Service(os.getenv("CHROMEDRIVER") or ChromeDriverManager().install())
    driver = webdriver.Chrome(service=service, options=chrome_options)
    if hasattr(driver.command_executor, "client_config"):
        driver.command_executor.client_config.timeout = 45
    driver.set_page_load_timeout(30)
    return audit_itf_browser(driver)


def _read_itf_ids(driver, tournaments, deadline):
    for tournament in tournaments:
        _check_lookup_deadline(deadline)
        key = tournament["tournamentKey"]
        url = f"{ITF_BASE_URL}/tennis/api/TournamentApi/GetEventFilters?tournamentKey={key}"
        try:
            driver.get(url)
            time.sleep(1)
            raw = driver.find_element("tag name", "body").text.strip()
            tournament["tournamentId"] = _normalize_itf_tournament_id(json.loads(raw).get("tournamentId"))
        except (*ITF_BROWSER_ERRORS, AttributeError, KeyError, TypeError, ValueError) as exc:
            tournament["tournamentId"] = None
            logger.debug("ITF draw-size ID lookup failed for %s: %s", key, exc)


def _close_itf_driver(driver):
    try:
        driver.quit()
    except ITF_BROWSER_ERRORS as exc:
        logger.debug("Could not close the draw-size browser: %s", exc)


def _fill_ids_via_selenium(tournaments, deadline):
    """Fill missing tournamentId fields in-place using a short-lived Selenium session."""
    driver = LazyBrowserSession(_make_itf_driver)
    try:
        driver.get(ITF_CALENDAR_PAGE_URL)
        time.sleep(5)
        _read_itf_ids(driver, tournaments, deadline)
    except ITF_BROWSER_ERRORS as exc:
        logger.debug("Could not open the calendar for ITF draw-size IDs: %s", exc)
    finally:
        _close_itf_driver(driver)


def _fetch_itf_via_selenium(from_date, to_date, deadline):
    """Full Selenium fallback: GetCalendar + GetEventFilters. Returns tournament list or None."""
    driver = LazyBrowserSession(_make_itf_driver)
    try:
        driver.get(ITF_CALENDAR_PAGE_URL)
        time.sleep(5)
        api_url = (
            f"{ITF_BASE_URL}/tennis/api/TournamentApi/GetCalendar?"
            f"circuitCode=WT&searchString=&skip=0&take=500"
            f"&dateFrom={from_date}&dateTo={to_date}"
            f"&isOrderAscending=true&orderField=startDate"
        )
        driver.get(api_url)
        time.sleep(2)
        raw = driver.find_element("tag name", "body").text.strip()
        items = json.loads(raw).get("items", [])
        logger.info(f"  Found {len(items)} ITF tournaments in range")

        seen_keys = set()
        tournaments = []
        for item in items:
            name = item.get("tournamentName", "")
            if _is_cancelled_itf_calendar_item(item):
                continue
            category = item.get("category", "")
            if category and category.strip().startswith("Tier"):
                continue
            link = item.get("tournamentLink", "")
            key = item.get("tournamentKey") or link.rstrip("/").split("/")[-1]
            if not key or key in seen_keys:
                continue
            seen_keys.add(key)
            tournaments.append(
                {
                    "startDate": item.get("startDate"),
                    "tournamentName": name,
                    "tournamentKey": key,
                    "isMultiweek": category == "ITF Womens Multi-Week Circuit",
                    "tournamentId": None,
                }
            )

        _read_itf_ids(driver, tournaments, deadline)
        return tournaments
    except (*ITF_BROWSER_ERRORS, AttributeError, KeyError, TypeError, ValueError) as exc:
        report_run_issue("draw-sizes", "read ITF calendar for draw sizes", exc, severity="notice")
        return None
    finally:
        _close_itf_driver(driver)


def fetch_itf_updates(from_date, to_date, itf_descs, saved_size_aliases=None, *, deadline=float("inf")):
    """Fetch ITF tournaments for the given date range, preferring persistent caches."""
    logger.info("Fetching ITF tournaments...")
    saved_size_aliases = saved_size_aliases or set()

    # Try calendar cache first — year-wide cache written by main.py is authoritative.
    cached_items = _load_itf_calendar_cache(from_date, to_date)
    id_cache = _load_itf_id_cache()

    if cached_items is not None:
        logger.debug(f"  Using calendar cache ({len(cached_items)} items in range).")
        seen_keys = set()
        tournaments = []
        for item in cached_items:
            name = item.get("tournamentName", "")
            if _is_cancelled_itf_calendar_item(item):
                continue
            category = item.get("category", "")
            if category and category.strip().startswith("Tier"):
                continue
            link = item.get("tournamentLink", "")
            key = item.get("tournamentKey") or link.rstrip("/").split("/")[-1]
            if not key or key in seen_keys:
                continue
            seen_keys.add(key)
            is_multiweek = category == "ITF Womens Multi-Week Circuit"
            t_id = id_cache.get(key.lower())
            tournaments.append(
                {
                    "startDate": item.get("startDate"),
                    "tournamentName": name,
                    "tournamentKey": key,
                    "isMultiweek": is_multiweek,
                    "tournamentId": t_id,
                }
            )
    elif os.getenv("WTARG_SHARED_CALENDARS_ONLY") == "1":
        return
    else:
        logger.warning("  No calendar cache found; falling back to live Selenium fetch.")
        tournaments = _fetch_itf_via_selenium(from_date, to_date, deadline)
        if tournaments is None:
            return

    pending_tournaments = []
    saved_count = 0
    for tournament in tournaments:
        if tournament.get("isMultiweek"):
            pending_tournaments.append(tournament)
            continue
        identity = {
            "source": "ITF",
            "date": get_monday(tournament.get("startDate")),
            "tournamentName": tournament.get("tournamentName"),
            "tournamentId": tournament.get("tournamentKey"),
            "tournamentKey": tournament.get("tournamentKey"),
        }
        if _draw_size_is_saved(identity, saved_size_aliases):
            saved_count += 1
            continue
        pending_tournaments.append(tournament)
    tournaments = pending_tournaments
    if saved_count:
        logger.info(f"  Reusing {saved_count} permanently saved ITF draw size(s).")

    # The cache path may still need IDs for newly discovered tournaments. The
    # full Selenium fallback has already attempted those lookups itself.
    if cached_items is not None:
        missing_ids = [t for t in tournaments if not t["tournamentId"]]
        if missing_ids:
            logger.warning(f"  {len(missing_ids)} tournament(s) missing IDs from cache; fetching via Selenium.")
            _fill_ids_via_selenium(missing_ids, deadline)

    # Fetch drawsheets for each tournament
    today = madrid_today().isoformat()
    for t in tournaments:
        t_id = t.get("tournamentId")
        name = t["tournamentName"]
        key = t["tournamentKey"]
        start = str(t.get("startDate") or "")[:10]
        monday = get_monday(start)
        identity = {"source": "ITF", "date": monday, "tournamentName": name, "tournamentId": key, "tournamentKey": key}
        if not t_id:
            if start and start <= today:
                _note_unverified_size(identity, "tournament ID")
            continue

        cat = get_itf_level(name)
        weeks = range(1, 11) if t.get("isMultiweek") else (0,)
        for week in weeks:
            _check_lookup_deadline(deadline)
            week_start = start
            if week:
                if start:
                    week_start = (datetime.strptime(start, "%Y-%m-%d") + timedelta(weeks=week - 1)).date().isoformat()
                identity = {**identity, "date": get_monday(week_start), "tournamentName": f"{name} (Week {week})"}
                if _draw_size_is_saved(identity, saved_size_aliases):
                    continue

            m_data = itf_fetch_drawsheet(t_id, "M", week_number=week)
            main_size = itf_count_draw_size(m_data)
            if not main_size:
                if week_start and week_start <= today:
                    _note_unverified_size(identity, "main")
                break
            time.sleep(0.2)
            q_data = itf_fetch_drawsheet(t_id, "Q", week_number=week)
            qual_size = itf_count_draw_size(q_data)
            if qual_size == 0:
                main = _parse_itf_draw(m_data, include_all_players=True)
                if not main["matches"] or any(player["entry"] in {"Q", "LL"} for player in main["players"]):
                    qual_size = None
            if qual_size is None:
                if week_start and week_start <= today:
                    _note_unverified_size(identity, "qualifying")
                continue

            desc = itf_find_description(cat, main_size, qual_size, itf_descs)
            yield {
                **identity,
                "category": cat,
                "mainDrawSize": main_size,
                "qualifyingSize": qual_size,
                "description": desc,
            }
            logger.debug(f"  {identity['tournamentName']}: {main_size}M, {qual_size}Q -> {desc or 'NO MATCH'}")
            time.sleep(0.2)

# ── Main ───────────────────────────────────────────────────────────────────────


def cloudflare_itf_sizes(rosters, descriptions, saved_size_aliases=None):
    """Convert verified entrant counts to archive rows without fetching providers."""
    events = {}
    for roster in rosters:
        key, event_id, week = (roster.get(field) for field in ("key", "event_id", "week_number"))
        start, name = roster.get("start_date"), roster.get("name")
        kind, entrants = roster.get("type"), roster.get("entrant_count")
        if not (isinstance(key, str) and re.fullmatch(r"w-itf-[a-z]{3}-\d{4}-\d{1,6}", key)
                and str(event_id).isdigit() and type(week) is int and 0 <= week <= 10
                and isinstance(name, str) and name and kind in {"MDS", "QS"} and isinstance(start, str)):
            continue
        try:
            day = datetime.strptime(start, "%Y-%m-%d") + timedelta(weeks=max(0, week - 1))
        except ValueError:
            continue
        monday = get_monday(day.date().isoformat())
        name = f"{name} (Week {week})" if week else name
        identity = {"source": "ITF", "date": monday, "tournamentKey": key, "tournamentName": name}
        if _draw_size_is_saved(identity, saved_size_aliases):
            continue
        if entrants is None:
            data, _ = cloudflare_drawsheet(str(event_id), "M" if kind == "MDS" else "Q", week, accepted_only=True)
            entrants = itf_count_draw_size(data)
        if type(entrants) is int and 1 <= entrants <= 256:
            draws = events.setdefault((key, str(event_id), week, monday), {})
            draws[kind] = (name, entrants)
    for (key, _, _week, monday), draws in events.items():
        if "MDS" not in draws or "QS" not in draws:
            continue
        name, main_size = draws["MDS"]
        qual_size = draws["QS"][1]
        category = get_itf_level(name)
        yield {
            "source": "ITF", "date": monday, "tournamentKey": key, "tournamentId": key,
            "tournamentName": name,
            "category": category, "mainDrawSize": main_size, "qualifyingSize": qual_size,
            "description": itf_find_description(category, main_size, qual_size, descriptions),
        }


def read_cloudflare_itf_sizes(descriptions, saved_size_aliases):
    try:
        client = CollectorClient.from_environment()
        response = client.call("GET", "/wtarg/v1/itf-schedule", public=True, params={"coverage": "1"})
    except (CollectorError, ValueError) as exc:
        report_run_issue("draw-sizes", "read saved Cloudflare draw sizes", exc, severity="notice")
        return []
    snapshot = response.get("snapshot") or {}
    return list(cloudflare_itf_sizes(snapshot.get("rosters") or [], descriptions, saved_size_aliases))


def main():
    with open(POINTS_DIST_PATH, encoding="utf-8") as f:
        points_dist = expand_points_distribution(json.load(f))

    desc_set = {entry["Description"] for entry in points_dist if isinstance(entry, dict)}
    itf_descs = itf_parse_descriptions(points_dist)

    today = madrid_today()
    cutoff = (today - timedelta(weeks=55)).strftime("%Y-%m-%d")

    # Load existing data
    existing = load_existing()
    logger.debug(f"Existing entries: {len(existing)}")

    # Prune old entries
    before_prune = len(existing)
    existing = [t for t in existing if (t.get("date") or "") >= cutoff]
    pruned = before_prune - len(existing)
    if pruned:
        logger.info(f"Pruned {pruned} entries older than {cutoff}")

    from_date, to_date = get_draw_lookup_range(today)
    logger.info(f"Fetching tournaments from {from_date} to {to_date}")

    # A published draw size is immutable. Keep its aliases independently from
    # the short-lived response caches so later runs only poll missing events.
    saved_size_aliases = _valid_draw_size_aliases(existing)

    updates = []
    deferred = None
    lookup_seconds = int(os.getenv("WTARG_DRAW_SIZE_LOOKUP_SECONDS", "210"))
    shared_only = os.getenv("WTARG_DRAW_SIZES_FROM_CLOUDFLARE") == "true"
    try:
        with _lookup_budget(lookup_seconds) as deadline:
            if shared_only:
                updates.extend(fetch_wta_updates(from_date, to_date, desc_set, saved_size_aliases,
                                                 deadline=deadline, shared_only=True))
            else:
                updates.extend(fetch_wta_updates(from_date, to_date, desc_set, saved_size_aliases, deadline=deadline))
            _check_lookup_deadline(deadline)
            if shared_only:
                updates.extend(read_cloudflare_itf_sizes(itf_descs, saved_size_aliases))
            else:
                updates.extend(fetch_itf_updates(from_date, to_date, itf_descs, saved_size_aliases, deadline=deadline))
            _check_lookup_deadline(deadline)
    except DrawSizeLookupDeferred as exc:
        deferred = exc

    # Merge only valid sizes. A newly published size replaces an unresolved
    # zero-size row instead of creating another entry for the same tournament.
    added, updated = _merge_draw_size_updates(existing, updates)

    # Save
    save_results(existing)
    if deferred is not None:
        report_run_issue(
            "draw-sizes", "refresh draw sizes", deferred,
            severity="notice", context={"lookup_budget_seconds": lookup_seconds, "saved_sizes": added + updated},
        )

    logger.info(f"Added {added} new entries")
    if updated:
        logger.info(f"Resolved {updated} previously missing draw size(s)")
    logger.info(f"Total: {len(existing)} entries saved")


if __name__ == "__main__":
    from pipeline_transaction import run_current_script_transaction, transaction_is_active

    if transaction_is_active():
        main()
    else:
        raise SystemExit(run_current_script_transaction(__file__))
