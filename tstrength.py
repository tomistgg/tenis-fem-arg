"""Compute tournament strength for WTA tournaments."""

import csv
import json
import math
import os
import re
import time
from datetime import date, datetime, timedelta

from calendar_builder import get_previous_monday
from cloudflare.collector_client import CollectorError
from http_client import get_with_retry
from pipeline_errors import DataValidationError, PipelineError
from ranking_publication import accepted_ranking_dates, load_ranking_status
from run_state import report_run_issue
from runtime_logging import get_logger
from runtime_paths import DATA_DIR as RUNTIME_DATA_DIR
from time_utils import madrid_today, new_york_now
from utils import (
    compress_tstrength_cache,
    expand_entry_lists_cache,
    expand_tstrength_cache,
    load_cache,
    normalize_player_name,
    save_json_file,
    tstrength_cache_key,
)
from wta import _load_wta_csv
from wta_calendar_cache import get_shared_wta_calendar

logger = get_logger("tstrength")
BASE_DIR = os.path.dirname(os.path.abspath(__file__))
DATA_DIR = str(RUNTIME_DATA_DIR)
RANKINGS_CSV = os.path.join(DATA_DIR, "wta_rankings_20_29.csv")
TSTRENGTH_CACHE = os.path.join(DATA_DIR, "tstrength_cache.json")
ENTRY_LISTS_CACHE = os.path.join(DATA_DIR, "entry_lists_cache.json")

_WTA_API_HEADERS = {
    "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36",
    "accept": "application/json",
    "referer": "https://www.wtatennis.com/",
    "account": "wta",
}

DEFAULT_RANK = 2000
MIN_MAIN_DRAW_PLAYERS = 20
SINGLES_LEVELS = {"WTA 125", "WTA 250", "WTA 500", "WTA 1000", "Grand Slam", "WTA Finals", "Finals"}

_IGNORE_TOURNAMENT_NAMES = {
    "UNITED CUP",
}


def _is_ignored_tournament(name):
    if not name:
        return False
    norm = str(name).strip().upper()
    return norm in _IGNORE_TOURNAMENT_NAMES


# Map country codes to regions
_REGION_MAP = {
    # North America
    "USA": "North America",
    "CAN": "North America",
    "MEX": "North America",
    # Central America & Caribbean
    "CRC": "Central America",
    "PAN": "Central America",
    "DOM": "Caribbean",
    "PUR": "Caribbean",
    "JAM": "Caribbean",
    "CUB": "Caribbean",
    # South America
    "ARG": "South America",
    "BRA": "South America",
    "CHI": "South America",
    "COL": "South America",
    "PER": "South America",
    "ECU": "South America",
    "URU": "South America",
    "VEN": "South America",
    "PAR": "South America",
    "BOL": "South America",
    # Europe
    "GBR": "Europe",
    "FRA": "Europe",
    "GER": "Europe",
    "ESP": "Europe",
    "ITA": "Europe",
    "NED": "Europe",
    "BEL": "Europe",
    "SUI": "Europe",
    "AUT": "Europe",
    "CZE": "Europe",
    "POL": "Europe",
    "ROU": "Europe",
    "HUN": "Europe",
    "SVK": "Europe",
    "CRO": "Europe",
    "SRB": "Europe",
    "SLO": "Europe",
    "BUL": "Europe",
    "GRE": "Europe",
    "POR": "Europe",
    "SWE": "Europe",
    "NOR": "Europe",
    "DEN": "Europe",
    "FIN": "Europe",
    "IRL": "Europe",
    "RUS": "Europe",
    "UKR": "Europe",
    "BLR": "Europe",
    "LTU": "Europe",
    "LAT": "Europe",
    "EST": "Europe",
    "LUX": "Europe",
    "MON": "Europe",
    "MNE": "Europe",
    "BIH": "Europe",
    "MKD": "Europe",
    "ALB": "Europe",
    "GEO": "Europe",
    "ARM": "Europe",
    "CYP": "Europe",
    "MLT": "Europe",
    "ISR": "Europe",
    "TUR": "Europe",
    # Asia
    "CHN": "Asia",
    "JPN": "Asia",
    "KOR": "Asia",
    "TPE": "Asia",
    "HKG": "Asia",
    "THA": "Asia",
    "IND": "Asia",
    "KAZ": "Asia",
    "UZB": "Asia",
    "MAS": "Asia",
    "SGP": "Asia",
    "SIN": "Asia",
    "INA": "Asia",
    "PHI": "Asia",
    "VIE": "Asia",
    "MYA": "Asia",
    # Middle East
    "UAE": "Middle East",
    "QAT": "Middle East",
    "KSA": "Middle East",
    "BRN": "Middle East",
    "KUW": "Middle East",
    "OMA": "Middle East",
    # Oceania
    "AUS": "Oceania",
    "NZL": "Oceania",
    # Africa
    "ANG": "Africa",
    "RSA": "Africa",
    "MAR": "Africa",
    "TUN": "Africa",
    "EGY": "Africa",
    "NGR": "Africa",
    "KEN": "Africa",
}


def _resolve_ranking_week(start_date, draw, rankings_index, available_weeks):
    """Resolve the ranking week to use for a tournament draw.

    Qualifying often starts on Sunday, so using the tournament's Monday start date
    can point to a ranking week that isn't published yet. For Q draw we anchor on
    Sunday (start date - 1 day), then fall back to the latest available ranking
    week <= desired week.
    """
    try:
        dt = datetime.strptime((start_date or "")[:10], "%Y-%m-%d")
    except ValueError:
        return get_previous_monday(start_date)

    if draw == "Q":
        dt = dt - timedelta(days=1)

    desired_week = (dt - timedelta(days=dt.weekday())).strftime("%Y-%m-%d")
    if rankings_index.get(desired_week):
        return desired_week

    for week in reversed(available_weeks):
        if week <= desired_week and rankings_index.get(week):
            return week

    return desired_week


def _load_rankings_index(data_dir=None):
    """Load all rankings into a dict: {week_date: {normalized_name: rank}}.

    Also builds partial-name entries (first name + first last name) as fallback
    for players with multiple last names (e.g. "Irene Burillo" for "Irene Burillo Escorihuela").
    """
    rankings_csv = os.path.join(data_dir, "wta_rankings_20_29.csv") if data_dir else RANKINGS_CSV
    data_dir = os.path.dirname(rankings_csv)
    accepted_weeks = set(accepted_ranking_dates(_load_wta_csv(data_dir), new_york_now(), load_ranking_status(data_dir)))
    index = {}
    with open(rankings_csv, encoding="utf-8") as f:
        reader = csv.DictReader(f)
        for row in reader:
            week = row["week_date"]
            if week not in accepted_weeks:
                continue
            if week not in index:
                index[week] = {}
            norm = normalize_player_name(row["player"])
            rank = int(row["rank"])
            index[week][norm] = rank
            if row.get("id"):
                index[week][f"id:{row['id']}"] = rank
            # Add partial name (first + first-last) as fallback if 3+ words
            parts = norm.split()
            if len(parts) >= 3:
                partial = parts[0] + " " + parts[1]
                if partial not in index[week]:
                    index[week][partial] = rank
    return index


def _fetch_tournaments_range(year, from_date, to_date):
    tournaments = get_shared_wta_calendar(from_date, to_date, component="tstrength")
    return _strength_editions(tournaments, year, to_date)


def _strength_editions(tournaments, year, through):
    result = []
    for t in tournaments:
        try:
            level = t.get("level", "")
            if level not in SINGLES_LEVELS or str(t.get("year")) != str(year):
                continue
            tid = t["tournamentGroup"]["id"]
            raw_name = t["tournamentGroup"]["name"]
            if (_is_ignored_tournament(raw_name) or str(tid) == "2084"
                    or str(year) in str((t["tournamentGroup"].get("metadata") or {}).get("cancelledSeasons") or "")):
                continue
            city = t.get("city", "")
            start_date = t.get("startDate", "")[:10]
            end_date = (t.get("endDate") or "")[:10]
            if end_date and end_date >= through:
                continue
            surface = t.get("surface") or t.get("surfaceType") or t.get("surfaceCode") or ""
            country = t.get("countryCode") or t.get("country") or t.get("hostCountryCode") or ""
            result.append(
                {
                    "id": str(tid),
                    "name": raw_name,
                    "city": city,
                    "level": level,
                    "startDate": start_date,
                    "endDate": end_date,
                    "drawSize": t.get("singlesDrawSize"),
                    "surface": surface,
                    "country": country,
                    "year": str(year),
                }
            )
        except (AttributeError, KeyError, TypeError, ValueError) as exc:
            report_run_issue(
                "tstrength",
                "parse shared calendar tournament",
                exc,
                severity="degraded",
                context={"year": str(year), "through": through},
            )
    result.sort(key=lambda x: x["startDate"])
    return result


def _fetch_tournament_matches(tournament_id, year="2025"):
    """Fetch completed tournament matches from WTA API (main draw + qualifying)."""
    url = f"https://api.wtatennis.com/tennis/tournaments/{tournament_id}/{year}/matches?states=C"
    try:
        r = get_with_retry(
            url,
            component="tstrength",
            attempts=3,
            headers=_WTA_API_HEADERS,
            timeout=(10, 20),
            failure_status="degraded",
        )
        data = r.json()
        return data.get("matches", []) or []
    except PipelineError as e:
        logger.error(f"  Error fetching matches for {tournament_id}: {e}")
        return None
    except Exception as e:
        report_run_issue(
            "tstrength",
            "parse tournament matches",
            e,
            severity="degraded",
            context={"tournament_id": str(tournament_id), "year": str(year)},
        )
        return None


def _extract_draw_players(matches, draw_level_type):
    """Extract singles players for a given draw level (e.g., 'M' for MD, 'Q' for qualy).

    Returns (players, participants_locked).
    participants_locked is True when every known participant in this draw has at least
    one played match recorded (i.e., they cannot be replaced anymore).
    """
    draw_matches = [m for m in matches if m.get("DrawLevelType") == draw_level_type and m.get("DrawMatchType") == "S"]
    all_players = set()
    played_players = set()
    for m in draw_matches:
        match_state = str(m.get("MatchState", "") or "").strip().upper()
        result_string = str(m.get("ResultString", "") or "").strip()
        is_played = bool(result_string) or match_state in {"F", "L"}
        for suffix in ("A", "B"):
            first = m.get(f"PlayerNameFirst{suffix}", "")
            last = m.get(f"PlayerNameLast{suffix}", "")
            if last:
                name = f"{first} {last}".strip()
                all_players.add(name)
                if is_played:
                    played_players.add(name)

    participants_locked = bool(all_players) and all_players.issubset(played_players)
    return sorted(all_players), participants_locked


def _load_entry_wtn_index():
    """Load cached WTN values by WTA tournament id and draw section."""
    try:
        entries = expand_entry_lists_cache(load_cache(ENTRY_LISTS_CACHE))
    except (OSError, ValueError, TypeError):
        return {}
    index = {}
    for key, players in entries.items():
        match = re.search(r"/tournaments/(\d+)/", str(key))
        if not match or not isinstance(players, list):
            continue
        tournament_id = match.group(1)
        for player in players:
            if not isinstance(player, dict):
                continue
            try:
                wtn = float(str(player.get("wtn", "")).strip())
            except (TypeError, ValueError):
                continue
            if wtn <= 0:
                continue
            draw = "Q" if player.get("type") == "QUAL" else "MD"
            index.setdefault((tournament_id, draw), {})[
                normalize_player_name(player.get("name", ""))
            ] = wtn
    return index


def _entry_wtn_values(index, tournament_id, draw, players):
    values = index.get((str(tournament_id), draw), {})
    return [values[name] for name in (normalize_player_name(p) for p in players) if name in values]


def _harmonic_mean(values):
    """Compute harmonic mean of a list of positive numbers."""
    if not values or any(v <= 0 for v in values):
        return 0
    return len(values) / sum(1.0 / v for v in values)


def _geometric_mean(values):
    """Compute geometric mean of a list of positive numbers."""
    if not values or any(v <= 0 for v in values):
        return 0
    log_sum = sum(math.log(v) for v in values)
    return math.exp(log_sum / len(values))


def _has_valid_draw_player_count(draw, player_count, level=None):
    try:
        count = int(player_count or 0)
    except (TypeError, ValueError):
        return False
    if count <= 0:
        return False
    normalized_draw = str(draw or "MD").strip().upper()
    return normalized_draw not in {"MD", "M", "MAIN"} or count >= (8 if level in {"Finals", "WTA Finals"}
                                                                  else MIN_MAIN_DRAW_PLAYERS)


def _draws_for_edition(edition):
    return ("MD",) if edition.get("level") in {"Finals", "WTA Finals"} else ("MD", "Q")


def verified_draw_players(edition, draw, matches):
    """Check finished singles results against their bracket before accepting its roster."""
    official = edition.get("officialRoster", {}).get(draw)
    if official:
        return sorted(player["name"] for player in official)
    relevant = [row for row in matches if row.get("DrawMatchType") == "S"
                and row.get("DrawLevelType") == ("Q" if draw == "Q" else "M")]
    pairs = [row for row in relevant if row.get("PlayerNameLastA") and row.get("PlayerNameLastB")]
    if (not pairs or any(row.get("MatchState") != "F" and not re.search(r"\d\s*-\s*\d", row.get("ScoreString") or "")
                         for row in pairs)
            or len({row.get("MatchID") for row in pairs if row.get("MatchID")}) != len(pairs)):
        return []
    identities = {}
    for row in pairs:
        for side in ("A", "B"):
            name = f"{row.get('PlayerNameFirst' + side) or ''} {row['PlayerNameLast' + side]}".strip()
            identifier = row.get("PlayerID" + side)
            identities.setdefault(str(identifier) if identifier and str(identifier) != "0" else name, name)
    players = sorted(identities.values())
    if not _has_valid_draw_player_count(draw, len(players), edition.get("level")):
        return []
    if draw == "Q":
        return players
    finals = [row for row in pairs if row.get("RoundID") == "F" and row.get("MatchState") == "F"]
    if len(finals) != 1:
        return []
    if edition.get("level") in {"Finals", "WTA Finals"}:
        return players if 8 <= len(players) <= 10 and len(pairs) >= 15 else []
    expected = int(edition.get("drawSize") or 0)
    # A recorded double withdrawal can leave a match absent without reducing the verified field.
    complete = len(players) >= expected if expected else len(pairs) == len(players) - 1
    return players if complete else []


def score_verified_draw(edition, draw, matches, rankings_index, entry_wtn_index, *, players=None):
    players = verified_draw_players(edition, draw, matches) if players is None else players
    week = _resolve_ranking_week(edition["startDate"], draw, rankings_index, sorted(rankings_index))
    week_rankings = rankings_index.get(week)
    if not players or not week_rankings:
        return None
    ranks = []
    ids = {player["name"]: player["id"] for player in edition.get("officialRoster", {}).get(draw, [])}
    for player in players:
        name = normalize_player_name(player)
        rank = week_rankings.get(f"id:{ids[player]}") if player in ids else None
        ranks.append(rank or week_rankings.get(name) or week_rankings.get(" ".join(name.split()[:2])) or DEFAULT_RANK)
    if all(rank == DEFAULT_RANK for rank in ranks):
        return None
    ranks.sort()
    wt_values = _entry_wtn_values(entry_wtn_index, edition["id"], draw, players)
    country = edition.get("country", "")
    fields = ("id", "name", "city", "level", "startDate", "surface", "country", "year")
    return {**{field: edition[field] for field in fields},
            "region": _REGION_MAP.get(str(country).strip().upper(), country), "draw": draw, "drawComplete": True,
            "participantsLocked": True, "rankings": ranks, "hm": round(_harmonic_mean(ranks), 1),
            "gm": round(_geometric_mean(ranks), 1), "playerCount": len(ranks),
            "wtn_hm": round(_harmonic_mean(wt_values), 1) if wt_values else 0,
            "wtn_gm": round(_geometric_mean(wt_values + [30.0] * (len(ranks) - len(wt_values))), 1) if wt_values else 0,
            "wtnPlayerCount": len(wt_values), "rankingWeek": week, "verifiedRoster": True}


def _needs_refresh(cached_entry):
    if not cached_entry:
        return True
    if not _has_valid_draw_player_count(
        cached_entry.get("draw"), cached_entry.get("playerCount"), cached_entry.get("level"),
    ):
        return True
    if cached_entry.get("gm", 0) <= 0 or cached_entry.get("hm", 0) <= 0:
        return True
    if cached_entry.get("participantsLocked") is False:
        return True
    if cached_entry.get("draw") == "Q" and cached_entry.get("drawComplete") is not True:
        return True
    rankings = cached_entry.get("rankings")
    if isinstance(rankings, list) and len(rankings) == 0:
        return True
    return bool(isinstance(rankings, list) and rankings and all(r == DEFAULT_RANK for r in rankings))


def merge_verified_strength(history, candidates):
    """Append corrections while leaving previously accepted metric payloads recoverable."""
    indexed = {}
    for row in history:
        key = tstrength_cache_key(row)
        version = int(row.get("metricVersion") or indexed.get(key, (0, None))[0] + 1)
        indexed[key] = (version, row)
    updates = []
    for candidate in candidates:
        if candidate.get("verifiedRoster") is not True:
            raise ValueError("A replacement Tournament Strength score requires a verified roster.")
        key = tstrength_cache_key(candidate)
        version, old = indexed.get(key, (0, {}))
        same_score = all(old.get(field) == candidate[field] for field in ("playerCount", "rankings", "hm", "gm"))
        if same_score and (old.get("wtnPlayerCount") or 0) >= candidate["wtnPlayerCount"]:
            continue
        record = {**candidate, "metricVersion": version + 1}
        updates.append(record)
        indexed[key] = (record["metricVersion"], record)
    return [*history, *updates], updates


def import_saved_ranking_strength(path, client, *, today):
    """Keep the versioned strength archive current from verified Worker scores."""
    history = expand_tstrength_cache(load_cache(path, strict=True), include_history=True)
    current = {tstrength_cache_key(row): row for row in history}
    candidates = []
    for year in sorted({(today - timedelta(days=28)).year, today.year}):
        try:
            response = client.call("GET", f"/wtarg/v1/ranking-strength/{year}", public=True)
        except CollectorError as exc:
            logger.warning("Keeping the saved Tournament Strength archive for %s: %s", year, exc)
            continue
        snapshot = response.get("snapshot") or {}
        for row in snapshot.get("rows", []):
            if not isinstance(row, dict) or row.get("verifiedRoster") is not True:
                continue
            start, week = row.get("startDate"), row.get("rankingWeek")
            level, draw = row.get("level"), row.get("draw")
            if not (str(row.get("year")) == str(year) and re.fullmatch(r"[1-9]\d{0,9}", str(row.get("id")))
                    and isinstance(row.get("name"), str) and row["name"].strip()
                    and level in SINGLES_LEVELS and draw in _draws_for_edition(row)
                    and all(isinstance(value, str) and re.fullmatch(r"\d{4}-\d{2}-\d{2}", value)
                            for value in (start, week)) and week <= start <= today.isoformat()):
                continue
            ranks = row.get("rankings")
            count = row.get("playerCount")
            if not (type(count) is int and _has_valid_draw_player_count(draw, count, level)
                    and isinstance(ranks, list) and len(ranks) == count <= 128
                    and all(type(rank) is int and rank > 0 for rank in ranks)
                    and any(rank != DEFAULT_RANK for rank in ranks)
                    and all(type(row.get(field)) in (int, float) and 0 < row[field] <= max(ranks)
                            for field in ("hm", "gm"))):
                continue
            if not _needs_refresh(current.get(tstrength_cache_key(row))):
                continue
            metadata = ("id", "name", "city", "surface", "country", "region")
            candidates.append({
                **{field: str(row.get(field) or "") for field in metadata},
                "year": str(year), "startDate": start, "rankingWeek": week, "level": level, "draw": draw,
                "rankings": ranks, "playerCount": count, "hm": row["hm"], "gm": row["gm"], "verifiedRoster": True,
                "participantsLocked": True, "drawComplete": True, "wtnPlayerCount": 0, "wtn_hm": 0, "wtn_gm": 0,
            })
    history, updates = merge_verified_strength(history, candidates)
    if updates:
        save_json_file(path, compress_tstrength_cache(history))
    return len(updates)


def build_tstrength_data(from_year=None, full_backfill=False):
    """Use confirmed singles fields for new scores and retain earlier metric versions."""
    history = []
    if os.path.exists(TSTRENGTH_CACHE):
        try:
            with open(TSTRENGTH_CACHE, encoding="utf-8") as source:
                history = expand_tstrength_cache(json.load(source), include_history=True)
        except (OSError, json.JSONDecodeError, KeyError, TypeError, ValueError) as exc:
            raise DataValidationError(
                component="tstrength",
                operation="load cache",
                message=f"cannot read existing tournament-strength cache: {TSTRENGTH_CACHE}",
                context={"path": TSTRENGTH_CACHE, "cause": str(exc)},
            ) from exc
    current = {tstrength_cache_key(row): row for row in history}
    today = madrid_today()
    today_str = today.isoformat()
    if full_backfill:
        start = today.year if from_year is None else int(from_year)
        editions = []
        for year in range(start, today.year + 1):
            until = today_str if year == today.year else f"{year + 1}-01-01"
            editions.extend(_fetch_tournaments_range(str(year), f"{year}-01-01", until))
    else:
        january = date(today.year, 1, 1)
        latest = max((row["startDate"] for row in current.values()
                      if str(row.get("year")) == str(today.year) and row.get("playerCount") and row.get("startDate")),
                     default=january.isoformat())
        since = max(january, date.fromisoformat(latest) - timedelta(days=21)).isoformat()
        editions = _fetch_tournaments_range(str(today.year), since, today_str)

    candidates, rankings_index = [], None
    for edition in editions:
        draws = [draw for draw in _draws_for_edition(edition)
                 if _needs_refresh(current.get(tstrength_cache_key({**edition, "draw": draw})))]
        if not draws:
            continue
        matches = _fetch_tournament_matches(edition["id"], edition["year"])
        time.sleep(0.3)
        if not matches:
            continue
        if rankings_index is None:
            rankings_index = _load_rankings_index()
            entry_wtn_index = _load_entry_wtn_index()
        for draw in draws:
            if draw == "Q" and today_str <= edition["startDate"]:
                continue
            score = score_verified_draw(edition, draw, matches, rankings_index, entry_wtn_index)
            if score:
                candidates.append(score)
    history, updates = merge_verified_strength(history, candidates)
    if updates:
        save_json_file(TSTRENGTH_CACHE, compress_tstrength_cache(history))
        current.update({tstrength_cache_key(row): row for row in updates})
    results = [row for row in current.values() if not _is_ignored_tournament(row.get("name"))
               and _has_valid_draw_player_count(row.get("draw"), row.get("playerCount"), row.get("level"))
               and row.get("participantsLocked") is not False]
    return sorted(results, key=lambda row: row["startDate"])
