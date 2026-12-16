import csv
import json
import os
import re
import sys
import time
from datetime import timedelta
from pathlib import Path

from requests import RequestException

# Allow imports from the project root when invoked as `python populate_data/wta_load_new.py`.
_REPO_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if _REPO_ROOT not in sys.path:
    sys.path.insert(0, _REPO_ROOT)

from canonical_data import source_match_key, sync_itf_players, sync_wta_match_players
from cloudflare.tournament_result_retries import (
    RETRIES_ENV,
    defer_tournament_result,
    load_result_retries,
    resolve_tournament_result,
)
from http_client import get_with_retry
from pipeline_errors import PipelineError
from run_state import report_run_issue
from runtime_logging import get_logger
from runtime_paths import DATA_DIR as RUNTIME_DATA_DIR
from time_utils import madrid_today
from transactional_io import atomic_write_csv
from wta_calendar_cache import get_shared_wta_calendar

logger = get_logger("wta-loader")

MATCHES_URL = "https://api.wtatennis.com/tennis/tournaments/{tournament_id}/{year}/matches?states=C"

HEADERS = {
    "accept": "*/*",
    "accept-language": "es-ES,es;q=0.9,en;q=0.8",
    "account": "wta",
    "origin": "https://www.wtatennis.com",
    "referer": "https://www.wtatennis.com/",
    "user-agent": (
        "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
        "AppleWebKit/537.36 (KHTML, like Gecko) Chrome/145.0.0.0 Safari/537.36"
    ),
}

DATA_DIR = str(RUNTIME_DATA_DIR)
OUTPUT_FILE = os.path.join(DATA_DIR, "wta_matches_arg.csv")


CSV_COLUMNS = [
    "matchType",
    "matchId",
    "date",
    "tournamentId",
    "tournamentName",
    "tournamentCategory",
    "surface",
    "inOrOutdoor",
    "tournamentCountry",
    "roundName",
    "draw",
    "result",
    "resultStatusDesc",
    "winnerId",
    "winnerEntry",
    "winnerSeed",
    "winnerName",
    "winnerCountry",
    "loserId",
    "loserEntry",
    "loserSeed",
    "loserName",
    "loserCountry",
]


MAIN_DRAW_ROUND_MAP = {
    "1": "1st Round",
    "2": "2nd Round",
    "3": "3rd Round",
    "4": "4th Round",
    "5": "5th Round",
    "Q": "Quarter-finals",
    "S": "Semi-finals",
    "F": "Final",
}


def _q_round_key(rnd):
    rnd = str(rnd)
    if rnd.isdigit():
        return int(rnd)
    m = re.match(r"^QR?(\d+)$", rnd)
    if m:
        return int(m.group(1))
    text = {"1st Round": 1, "2nd Round": 2, "3rd Round": 3, "4th Round": 4}
    return text.get(rnd, 99)


def build_q_round_map(raw_matches):
    """Map qualifying RoundID values → QR1/QR2/.../QRF using ALL qualifying singles matches."""
    q_rounds = {
        str(m.get("RoundID", ""))
        for m in raw_matches
        if m.get("DrawLevelType") == "Q" and m.get("DrawMatchType") == "S" and m.get("RoundID", "")
    }
    sorted_rounds = sorted(q_rounds, key=_q_round_key)
    return {rnd: f"QR{i + 1}" for i, rnd in enumerate(sorted_rounds)}


def _map_round(raw_round, draw_level, q_map):
    raw_round = str(raw_round)
    if draw_level == "Q":
        return q_map.get(raw_round, raw_round) if q_map else raw_round
    return MAIN_DRAW_ROUND_MAP.get(raw_round, raw_round)


def get_week_boundaries(today=None):
    if today is None:
        today = madrid_today()
    week_start = today - timedelta(days=today.weekday())  # Monday
    prev_week_start = week_start - timedelta(days=7)
    next_week_end = week_start + timedelta(days=13)  # Sunday of next week
    return prev_week_start, next_week_end


def build_meta(t):
    title = t.get("title", "")
    country = t.get("country", "")
    name = title[: -len(f", {country}")] if country and title.endswith(f", {country}") else title
    return {
        "tournamentName": name,
        "tournamentCategory": t.get("level", ""),
        "surface": t.get("surface", ""),
        "inOrOutdoor": t.get("inOutdoor", ""),
        "tournamentCountry": country,
    }


def format_score(score_string):
    if not score_string:
        return ""
    stripped = score_string.strip()
    if stripped == "W/O":
        return "W/O"
    normalized = score_string.replace(",", " ").replace("Ret'd", "ret.").replace("ret'd", "ret.")
    # Convert compact set notation like "60" to "6-0".
    return re.sub(r"(?<!\S)(\d{2})(?!\S)", lambda m: f"{m.group(1)[0]}-{m.group(1)[1]}", normalized)


def get_status_desc(result):
    if result == "W/O":
        return "Walkover"
    if result.endswith("ret."):
        return "Retired"
    if result.endswith("def."):
        return "Default"
    return ""


def _player_fields(match, side):
    first_name = match.get(f"PlayerNameFirst{side}", "")
    last_name = match.get(f"PlayerNameLast{side}", "")
    return (
        match.get(f"PlayerID{side}", ""),
        match.get(f"EntryType{side}", "").upper(),
        match.get(f"Seed{side}", ""),
        f"{first_name} {last_name}".strip(),
        match.get(f"PlayerCountry{side}", ""),
    )


def parse_match(m, meta, q_map=None):
    winner = str(m.get("Winner", ""))
    winner_side, loser_side = ("A", "B") if winner in ("2", "4", "6") else ("B", "A")
    w_id, w_entry, w_seed, w_name, w_country = _player_fields(m, winner_side)
    l_id, l_entry, l_seed, l_name, l_country = _player_fields(m, loser_side)

    timestamp = m.get("MatchTimeStamp", "")
    date = timestamp[:10] if timestamp else ""

    result = format_score(m.get("ScoreString", ""))
    status_desc = get_status_desc(result)

    if winner in ("6", "7"):
        result = "W/O"
        status_desc = "Walkover"

    return {
        "matchType": "WTA",
        "matchId": m.get("MatchID", ""),
        "date": date,
        "tournamentId": m.get("EventID", ""),
        "tournamentName": meta["tournamentName"],
        "tournamentCategory": meta["tournamentCategory"],
        "surface": meta["surface"],
        "inOrOutdoor": meta["inOrOutdoor"],
        "tournamentCountry": meta["tournamentCountry"],
        "roundName": _map_round(m.get("RoundID", ""), m.get("DrawLevelType", ""), q_map),
        "draw": m.get("DrawLevelType", ""),
        "result": result,
        "resultStatusDesc": status_desc,
        "winnerId": w_id,
        "winnerEntry": w_entry,
        "winnerSeed": w_seed,
        "winnerName": w_name,
        "winnerCountry": w_country,
        "loserId": l_id,
        "loserEntry": l_entry,
        "loserSeed": l_seed,
        "loserName": l_name,
        "loserCountry": l_country,
    }


def fetch_matches(tournament_id, year):
    url = MATCHES_URL.format(tournament_id=tournament_id, year=year)
    matches = fetch_json(url)["matches"]
    if not isinstance(matches, list) or not all(isinstance(match, dict) for match in matches):
        raise ValueError("Expected a list of completed WTA matches.")
    return matches


def fetch_json(url):
    response = get_with_retry(
        url, component="wta-tournament-results", headers=HEADERS,
        failure_status="degraded" if os.environ.get(RETRIES_ENV) else "partial",
    )
    raw = response.content
    try:
        text = raw.decode("utf-8")
    except UnicodeDecodeError:
        text = raw.decode("latin-1")
    return json.loads(text)


def load_existing_match_ids(output_file):
    if not os.path.exists(output_file):
        return set()
    with open(output_file, encoding="utf-8-sig") as f:
        return {source_match_key(row, "wta") for row in csv.DictReader(f)}


def append_to_csv(new_rows, output_file):
    """Merge WTA rows by natural key and replace the whole CSV atomically."""
    rows = []
    if os.path.exists(output_file):
        with open(output_file, newline="", encoding="utf-8-sig") as handle:
            reader = csv.DictReader(handle)
            if reader.fieldnames is None:
                raise ValueError(f"WTA match CSV has no header: {output_file}")
            rows.extend(reader)
    keyed_rows = {source_match_key(row, "wta"): row for row in rows}
    keyed_rows.update((source_match_key(row, "wta"), row) for row in new_rows)
    atomic_write_csv(output_file, CSV_COLUMNS, keyed_rows.values())


def main():
    today = madrid_today()
    range_start, range_end = get_week_boundaries(today)
    tournaments = {}
    if os.getenv("WTARG_WTA_RESULTS_RETRY_ONLY") != "1":
        calendar = get_shared_wta_calendar(
            range_start.isoformat(), range_end.isoformat(), exclude_levels={"Grand Slam"}, component="wta-loader",
            cached_only=os.getenv("WTARG_WTA_MATCH_CALENDAR_SAVED") == "1",
        )
        for event in calendar:
            tournament_id = event.get("tournamentGroup", {}).get("id")
            if tournament_id:
                year = (event.get("startDate") or today.isoformat())[:4]
                tournaments[f"{tournament_id}/{year}"] = event
    pending = load_result_retries().get("wta", {})
    for key, event in pending.items():
        tournaments.setdefault(key, event)
    logger.debug(f"  Collecting completed WTA matches for {len(tournaments)} tournaments.")

    existing_ids = load_existing_match_ids(OUTPUT_FILE)
    new_rows = []

    for key, event in tournaments.items():
        t_id, t_year = key.split("/")
        try:
            raw_matches = fetch_matches(t_id, t_year)
        except PipelineError as e:
            defer_tournament_result("wta", key, event)
            logger.warning(f"  [!] Failed to fetch matches for {event.get('title', '')} ({key}): {e}")
            continue
        except (KeyError, TypeError, ValueError, RequestException) as exc:
            deferred = defer_tournament_result("wta", key, event)
            report_run_issue("wta-tournament-results", "read completed matches", exc,
                             severity="degraded" if deferred else "partial", context={"tournament": key})
            continue

        arg_matches = [
            m
            for m in raw_matches
            if m.get("MatchState") == "F"
            and m.get("DrawMatchType") == "S"
            and (m.get("PlayerCountryA") == "ARG" or m.get("PlayerCountryB") == "ARG")
        ]

        if arg_matches:
            meta = build_meta(event)
            q_map = build_q_round_map(raw_matches)
            for m in arg_matches:
                row = parse_match(m, meta, q_map)
                match_key = source_match_key(row, "wta")
                if match_key not in existing_ids:
                    new_rows.append(row)
                    existing_ids.add(match_key)

        if key in pending and raw_matches:
            resolve_tournament_result("wta", key)
        time.sleep(0.3)

    if new_rows:
        player_table = Path(DATA_DIR) / "player_aliases_wta_itf.json"
        added_players = sync_itf_players(player_table, new_rows)
        added_players += sync_wta_match_players(player_table, new_rows)
        if added_players:
            logger.info(f"Added {added_players} new ITF identities to the canonical player table.")
        append_to_csv(new_rows, OUTPUT_FILE)


if __name__ == "__main__":
    from pipeline_transaction import run_current_script_transaction, transaction_is_active

    if not transaction_is_active():
        raise SystemExit(run_current_script_transaction(__file__))
    main()
