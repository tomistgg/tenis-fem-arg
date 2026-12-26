# This script compares snapshots from a completed refresh.
# It imports from config and utils — keep those modules free of heavy
# runtime dependencies (Selenium, pandas, etc.) so this script stays lightweight.
import argparse
import csv
import json
import os
import re
from datetime import datetime, timedelta
from difflib import SequenceMatcher
from pathlib import Path

from calendar_changes import (
    _calendar_representative,
    _calendar_rows_by_identity,
)
from calendar_changes import (
    diff_calendar_tournaments as _diff_calendar_tournaments,
)
from canonical_data import (
    IGNORED_ITF_IDENTITY_IDS,
    MATCH_SOURCES,
    PlayerIdentityIndex,
    PlayerRecord,
    canonical_match_key,
    load_player_rows,
    normalized_name,
    sync_itf_players,
    sync_wta_match_players,
)
from config import CALENDAR_NAMES, repair_name_text
from execution_analysis import analyze_execution, effective_run_status, update_result_lines
from html_generator import country_flag_html
from run_state import run_madrid_date
from runtime_logging import get_logger
from time_utils import madrid_today, parse_utc_timestamp, utc_now
from utils import (
    compact_tournament_name,
    expand_calendar_snapshot,
    expand_draws_snapshot,
    expand_draws_store_cache,
    expand_entry_lists_cache,
    expand_tournament_snapshot,
    fix_encoding,
    get_cache_timestamp,
    write_text_if_changed,
)

logger = get_logger("run-report")
BASE_DIR = os.path.dirname(os.path.abspath(__file__))
MAX_MATCH_LINES_PER_FILE = 50
RANKINGS_CSV_FILES = [
    "wta_rankings_83_99.csv",
    "wta_rankings_00_09.csv",
    "wta_rankings_10_19.csv",
    "wta_rankings_20_29.csv",
]
ALIASES_JSON_FILE = "player_aliases_wta_itf.json"
TOURNAMENT_NAME_CHARACTER_LIMIT = CALENDAR_NAMES["nameLimit"]


def load_json(path):
    if not os.path.exists(path):
        return None
    try:
        # Use utf-8-sig to tolerate BOM-prefixed JSON files (common on Windows).
        with open(path, encoding="utf-8-sig") as f:
            data = json.load(f)
        if os.path.basename(path) == "calendar_snapshot.json":
            return expand_calendar_snapshot(data)
        if os.path.basename(path) == "tournament_snapshot.json":
            return expand_tournament_snapshot(data)
        if os.path.basename(path) == "draws_snapshot.json":
            return expand_draws_snapshot(data)
        if os.path.basename(path) == "draws_store_cache.json":
            return expand_draws_store_cache(data)
        if os.path.basename(path) == "entry_lists_cache.json":
            return expand_entry_lists_cache(data)
        return data
    except (OSError, UnicodeError, json.JSONDecodeError, KeyError, TypeError, ValueError):
        return None


def normalize_name(value):
    return repair_name_text(value).strip().upper()


def normalize_exact_name(value):
    return " ".join(repair_name_text(value).strip().upper().split())


_SOURCE_ID_PLAYER_SUFFIX_RE = re.compile(r"\s+\((?:ITF|WTA)\s+\d+\)$", re.IGNORECASE)
_REVIEWED_DISTINCT_PAIRS = (
    ("ITF 800628907", "ITF 800513391"),  # Eunji Lee and Ji Eun Lee
    ("ITF 800662016", "ITF 800419757"),  # Matilde Magrini and Matilde Mariani
    ("ITF 800712179", "ITF 800519877"),  # Maria Carol and Maria Charl
    ("WTA 321742", "WTA 313228"),  # Ying Zhang and Ling Zhang
)


def _player_source_ids(row):
    record = PlayerRecord.from_mapping(row)
    return {
        f"{source.upper()} {player_id}"
        for source in ("wta", "itf", "bjkc")
        for player_id in record.source_ids(source)
    }


def _player_alert_name(row):
    record = PlayerRecord.from_mapping(row)
    name = record.presentation_name or record.display_name
    return _SOURCE_ID_PLAYER_SUFFIX_RE.sub("", name).strip()


def _name_similarity(left, right):
    left_key = normalized_name(left)
    right_key = normalized_name(right)
    if not left_key or not right_key:
        return 0.0
    direct = SequenceMatcher(None, left_key, right_key).ratio()
    token_sorted_left = " ".join(sorted(left_key.split()))
    token_sorted_right = " ".join(sorted(right_key.split()))
    token_sorted = SequenceMatcher(None, token_sorted_left, token_sorted_right).ratio()
    return max(direct, token_sorted)


def find_player_identity_links(before_rows, after_rows):
    """Describe source IDs newly combined into one canonical identity."""
    before_owner = {}
    before_by_key = {}
    for row in before_rows or []:
        if not isinstance(row, dict):
            continue
        record = PlayerRecord.from_mapping(row)
        before_by_key[record.player_key] = row
        for source_id in _player_source_ids(row):
            before_owner[source_id] = record.player_key

    links = []
    for row in after_rows or []:
        if not isinstance(row, dict):
            continue
        source_ids = _player_source_ids(row)
        prior_keys = {before_owner[value] for value in source_ids if value in before_owner}
        new_ids = sorted(value for value in source_ids if value not in before_owner)
        if len(prior_keys) < 2 and not (prior_keys and new_ids):
            continue
        previous_names = sorted(
            {
                _player_alert_name(before_by_key[key])
                for key in prior_keys
                if key in before_by_key
            }
        )
        links.append({
            "name": _player_alert_name(row),
            "source_ids": sorted(source_ids),
            "new_source_ids": new_ids,
            "previous_names": previous_names,
        })
    links.sort(key=lambda item: (item["name"].casefold(), item["source_ids"]))
    return links


def _metadata_comparison(label, left, right):
    left_value = str(left or "").strip().upper()
    right_value = str(right or "").strip().upper()
    if not left_value or not right_value:
        return f"{label} missing"
    if left_value == right_value:
        return f"{label} matches ({left_value})"
    return f"{label} conflicts ({left_value} vs {right_value})"


def find_player_identity_review_candidates(before_rows, after_rows, *, similarity_threshold=0.90):
    """Find new exact/near-name identities that were not safe to auto-link."""
    before_ids = {
        source_id
        for row in before_rows or []
        if isinstance(row, dict)
        for source_id in _player_source_ids(row)
    }
    after = [row for row in after_rows or [] if isinstance(row, dict)]
    source_ids = [_player_source_ids(row) for row in after]
    ignored_ids = {f"ITF {identifier}" for identifier in IGNORED_ITF_IDENTITY_IDS}
    changed_indexes = {
        index
        for index, ids in enumerate(source_ids)
        if ids - before_ids and not ids & ignored_ids
    }
    candidates = []
    seen_pairs = set()
    for left_index in sorted(changed_indexes):
        left = after[left_index]
        left_ids = source_ids[left_index]
        left_name = _player_alert_name(left)
        left_record = PlayerRecord.from_mapping(left)
        for right_index, right in enumerate(after):
            if right_index == left_index:
                continue
            right_ids = source_ids[right_index]
            if left_ids & right_ids or right_ids & ignored_ids:
                continue
            if any((a in left_ids and b in right_ids) or (b in left_ids and a in right_ids)
                   for a, b in _REVIEWED_DISTINCT_PAIRS):
                continue
            pair_key = tuple(sorted((left_record.player_key, PlayerRecord.from_mapping(right).player_key)))
            if pair_key in seen_pairs:
                continue
            right_name = _player_alert_name(right)
            similarity = _name_similarity(left_name, right_name)
            if similarity < similarity_threshold:
                continue
            seen_pairs.add(pair_key)
            right_record = PlayerRecord.from_mapping(right)
            candidates.append({
                "left_name": left_name,
                "left_ids": sorted(left_ids),
                "right_name": right_name,
                "right_ids": sorted(right_ids),
                "name_match": "exact" if normalized_name(left_name) == normalized_name(right_name) else "similar",
                "similarity": round(similarity * 100),
                "country": _metadata_comparison("country", left_record.country, right_record.country),
                "dob": _metadata_comparison("DOB", left_record.dob, right_record.dob),
            })
    candidates.sort(
        key=lambda item: (
            -item["similarity"],
            item["left_name"].casefold(),
            item["right_name"].casefold(),
        )
    )
    return candidates


def diff_calendar_tournaments(before_rows, after_rows, *, today=None):
    """Report-facing wrapper that keeps the run date injectable in tests."""
    return _diff_calendar_tournaments(before_rows, after_rows, today=today or madrid_today())


def _tournament_name_without_category(row):
    """Return the compact displayed name with a leading category removed."""
    display_name = compact_tournament_name(repair_name_text(row.get("name") or ""))
    category = " ".join(repair_name_text(row.get("level") or "").strip().split())
    if not category:
        return display_name

    category_variants = {
        category,
        category.replace(" ", ""),
        re.sub(r"(?<=[A-Za-z])(?=\d)", " ", category),
    }
    for variant in sorted(category_variants, key=len, reverse=True):
        if not variant:
            continue
        flexible_prefix = re.escape(variant).replace(r"\ ", r"\s*")
        match = re.match(rf"^{flexible_prefix}(?:\s+|$)", display_name, flags=re.IGNORECASE)
        if match:
            return display_name[match.end() :].strip()
    return display_name


def find_long_tournament_name_alerts(before_rows, after_rows, *, worker_events=()):
    """Return tournaments whose compact, category-free name newly exceeds the limit."""
    notified = {
        (normalize_exact_name(event["key"]), event["startDate"], event["name_without_category"])
        for event in worker_events if event["action"] == "long-tournament-name"
    }
    before_by_id = _calendar_rows_by_identity(before_rows)
    after_by_id = _calendar_rows_by_identity(after_rows)
    before_names = {
        key: _tournament_name_without_category(_calendar_representative(rows))
        for key, rows in before_by_id.items()
    }

    alerts = []
    for key, rows in after_by_id.items():
        row = _calendar_representative(rows)
        name_without_category = _tournament_name_without_category(row)
        if len(name_without_category) <= TOURNAMENT_NAME_CHARACTER_LIMIT:
            continue
        if before_names.get(key) == name_without_category:
            continue
        if (normalize_exact_name(row.get("calendarKey")), row.get("startDate"), name_without_category) in notified:
            continue
        alerts.append(
            {
                "name": repair_name_text(row.get("name") or "").strip(),
                "name_without_category": name_without_category,
                "character_count": len(name_without_category),
                "level": repair_name_text(row.get("level") or "").strip(),
                "startDate": row.get("startDate") or "",
            }
        )

    alerts.sort(
        key=lambda item: (
            str(item.get("startDate") or ""),
            normalize_exact_name(item.get("name", "")),
        )
    )
    return alerts


def normalize_country(value):
    return (value or "").strip().upper()


def _has_country_flag(code):
    if not code or code == "-":
        return False
    return str(country_flag_html(code, show_code=False)).startswith("<img")


def _record_flagless_country(bucket, code, player_name):
    code = normalize_country(code)
    if not code or code == "-":
        return
    if _has_country_flag(code):
        return
    entry = bucket.setdefault(code, {"country": code, "players": []})
    if player_name and player_name not in entry["players"]:
        entry["players"].append(player_name)


def strip_accents(text):
    return fix_encoding(repair_name_text(text))


def normalize_rank_key(value):
    return " ".join(strip_accents(value).upper().split())


def monday_from_date_str(value):
    s = (value or "").strip()
    if not s:
        return ""
    if len(s) >= 10:
        s = s[:10]
    try:
        d = datetime.strptime(s, "%Y-%m-%d").date()
    except (TypeError, ValueError):
        return ""
    monday = d - timedelta(days=d.weekday())
    return monday.strftime("%Y-%m-%d")


def _safe_int(value, default=9999):
    try:
        return int(value)
    except (TypeError, ValueError):
        return default


def _has_wtn(value):
    try:
        return float(value) > 0
    except (TypeError, ValueError):
        return False


def _acceptance_list_fingerprint(players):
    """Return a stable fingerprint for acceptance-list changes.

    We intentionally ignore derived fields like seed_rank and seed so the
    fingerprint only changes when the list itself changes, not when ranking
    lookups get refreshed.
    """
    if not players:
        return ""
    key_fields = sorted(
        (
            normalize_exact_name((row or {}).get("name") or ""),
            str((row or {}).get("type") or "").strip().upper(),
            _safe_int((row or {}).get("pos_num"), 9999),
        )
        for row in players
        if isinstance(row, dict)
    )
    return json.dumps(key_fields, ensure_ascii=False)


def is_itf_id(value):
    s = (value or "").strip()
    return s.isdigit() and (len(s) >= 9 or s.startswith("800"))


def get_tournament_label(t_key, before_snapshot, after_snapshot):
    if isinstance(after_snapshot, dict) and t_key in after_snapshot:
        return after_snapshot[t_key].get("name") or t_key
    if isinstance(before_snapshot, dict) and t_key in before_snapshot:
        return before_snapshot[t_key].get("name") or t_key
    return t_key


def format_tournament_key_label(t_key, name):
    key = (t_key or "").strip()
    tournament_name = (name or "").strip()
    if key and tournament_name:
        return f"{key} ({tournament_name})"
    return tournament_name or key


def get_arg_players(entries, *, exclude_ids=()):
    players = set()
    for row in entries or []:
        if not isinstance(row, dict):
            continue
        country = normalize_country(row.get("country") or row.get("Country"))
        if country != "ARG":
            continue
        if str(row.get("player_id") or "") in exclude_ids:
            continue
        name = normalize_name(row.get("name") or row.get("player") or row.get("Player"))
        if name:
            players.add(name)
    return players


def notified_itf_removals(before_dir, after_dir, events):
    """Match the fetched roster interval so an older email cannot hide a second withdrawal."""
    removals = [event for event in events if event["action"] in {"withdrawal", "itf-removal"}
                and event.get("player_id")]
    if not removals:
        return {}
    before = load_json(os.path.join(before_dir, "itf_acceptance_state.json")) or {}
    after = load_json(os.path.join(after_dir, "itf_acceptance_state.json")) or {}
    notified = {}
    for event in removals:
        key = event["key"]
        start = before.get(key, {}).get("last_worker_fetch")
        end = after.get(key, {}).get("last_worker_fetch")
        try:
            observed = parse_utc_timestamp(event["observed_at"])
            if (start and observed <= parse_utc_timestamp(start)) or (end and observed > parse_utc_timestamp(end)):
                continue
        except (KeyError, ValueError):
            continue
        notified.setdefault(key, set()).add(str(event["player_id"]))
    return notified


def format_match_line(row):
    date = row.get("date") or row.get("DATE") or ""
    tournament = row.get("tournamentName") or row.get("TOURNAMENT") or row.get("tournament") or ""
    winner = row.get("winnerName") or row.get("_winnerName") or ""
    loser = row.get("loserName") or row.get("_loserName") or ""
    result = row.get("result") or row.get("SCORE") or ""
    round_name = row.get("roundName") or row.get("ROUND") or ""

    matchup = ""
    if winner or loser:
        matchup = f"{winner} def. {loser}".strip()

    parts = [p for p in [date, tournament, round_name, matchup, result] if p]
    return " | ".join(parts)


def iter_match_sides(row):
    """Yield (side, player_id, player_name) for winner+loser."""
    w_id = (row.get("winnerId") or row.get("WINNERID") or row.get("winner_id") or "").strip()
    w_name = (
        row.get("winnerName") or row.get("_winnerName") or row.get("WINNERNAME") or row.get("WINNER_NAME") or ""
    ).strip()
    l_id = (row.get("loserId") or row.get("LOSERID") or row.get("loser_id") or "").strip()
    l_name = (
        row.get("loserName") or row.get("_loserName") or row.get("LOSERNAME") or row.get("LOSER_NAME") or ""
    ).strip()
    if w_name:
        yield "winner", w_id, w_name
    if l_name:
        yield "loser", l_id, l_name


def load_csv_rows(path):
    if not os.path.exists(path):
        return [], []
    try:
        with open(path, encoding="utf-8-sig", newline="") as f:
            reader = csv.DictReader(f)
            return reader.fieldnames or [], list(reader)
    except (OSError, UnicodeError, csv.Error):
        return [], []


def build_row_key(row, headers, source=None):
    if "matchId" in headers:
        if source:
            try:
                return "|".join(canonical_match_key(row, source))
            except ValueError:
                pass
        mid = str(row.get("matchId", "")).strip()
        tid = str(row.get("tournamentId", "")).strip()
        return f"{tid}|{mid}" if tid else mid
    if "MATCHID" in headers:
        mid = str(row.get("MATCHID", "")).strip()
        tid = str(row.get("TOURNAMENT_ID", "") or row.get("tournamentId", "")).strip()
        return f"{tid}|{mid}" if tid else mid

    required = ["date", "tournamentName", "winnerName", "loserName", "roundName", "draw"]
    if all(k in row for k in required):
        return "||".join([(row.get(k) or "").strip() for k in required])
    return None


def compute_report(before_dir, after_dir, *, sync_identities=True, today=None, worker_events=()):
    from main_draw_wtn import _archive_key

    notified_matches = {event["key"] for event in worker_events if event["action"] == "match"}
    notified_bjkc = {
        (event["key"].casefold(), str(event["year"]), event["match_id"].casefold())
        for event in worker_events if event["action"] == "bjkc-result"
    }
    notified_draws = {(event["key"], event["type"]) for event in worker_events if event["action"] == "draw"}
    notified_rankings = {(event["key"], event["status"]) for event in worker_events if event["action"] == "ranking"}
    notified_seeds = {
        (event["key"], player["player_id"], player["pos_num"])
        for event in worker_events if event["action"] == "itf-seed"
        for player in event["players"]
    }
    report = {
        "withdrawals": [],
        "new_entry_lists": [],
        "itf_seed_missing_rankings": [],
        "wta_players_missing_wtn": [],
        "main_draw_players_missing_wtn": [],
        "added_matches": {},
        "added_calendar_tournaments": [],
        "changed_calendar_tournaments": [],
        "cancelled_calendar_tournaments": [],
        "long_tournament_name_alerts": [],
        "flagless_player_countries": [],
        "wta_ranking_status": {},
        "player_identity_links": [],
        "player_identity_review_candidates": [],
    }

    aliases_path = os.path.join(after_dir, ALIASES_JSON_FILE)

    # The collector writes current failures on every run, including events
    # hidden from the website and players without an ITF identity mapping.
    report["main_draw_players_missing_wtn"] = load_json(
        os.path.join(after_dir, "main_draw_wtn_errors.json")
    ) or []
    main_draw_archive = load_json(os.path.join(after_dir, "main_draw_wtn_gm.json")) or {}
    today = today or madrid_today()

    def tournament_is_current(group):
        key = str(group.get("tournament_key") or "")
        archived = main_draw_archive.get(_archive_key(key, group.get("draw")), {})
        end_date = str(archived.get("endDate") or "")[:10]
        try:
            return not end_date or datetime.fromisoformat(end_date).date() >= today
        except ValueError:
            return True

    report["main_draw_players_missing_wtn"] = [
        group for group in report["main_draw_players_missing_wtn"] if tournament_is_current(group)
    ]

    added_rows_by_csv = {}

    before_entry = load_json(os.path.join(before_dir, "entry_lists_cache.json")) or {}
    after_entry = load_json(os.path.join(after_dir, "entry_lists_cache.json")) or {}
    notified_removals = notified_itf_removals(before_dir, after_dir, worker_events)
    history = load_json(os.path.join(after_dir, "wtn_singles_draw_history.json"))
    wtn_eligibility = None
    if history is not None:
        from itf_wtn import SinglesRefreshEligibility, _resolver_with_entry_cache_fallback

        identities = PlayerIdentityIndex(load_json(aliases_path) or [])

        def resolve_wtn_player(player):
            identity = identities.resolve("wta", player_id=player.get("player_id"), name=player.get("name"))
            if identity and identity.itf_id:
                return {**player, "player_id": identity.itf_id}
            return None

        resolver = _resolver_with_entry_cache_fallback(
            after_entry, load_json(os.path.join(after_dir, "itf_wtn_cache.json")) or {}, resolve_wtn_player,
        )
        wtn_eligibility = SinglesRefreshEligibility(history.items(), today, resolver)
        report["main_draw_players_missing_wtn"] = [
            {**group, "players": players}
            for group in report["main_draw_players_missing_wtn"]
            if (players := [player for player in group.get("players", [])
                            if wtn_eligibility.allows(player, group.get("tournament_key", ""))])
        ]
    before_ranking_status = load_json(os.path.join(before_dir, "wta_ranking_refresh_status.json")) or {}
    ranking_status = load_json(os.path.join(after_dir, "wta_ranking_refresh_status.json")) or {}
    ranking_status_is_accepted = isinstance(ranking_status, dict) and ranking_status.get("status") in {
        "confirmed_changed",
        "confirmed_frozen",
    }
    ranking_was_already_accepted_this_week = (
        isinstance(ranking_status, dict)
        and isinstance(before_ranking_status, dict)
        and before_ranking_status.get("requested_date") == ranking_status.get("requested_date")
        and before_ranking_status.get("status") in {"confirmed_changed", "confirmed_frozen"}
    )
    if (ranking_status_is_accepted and not ranking_was_already_accepted_this_week
            and (ranking_status.get("requested_date"), ranking_status["status"]) not in notified_rankings):
        report["wta_ranking_status"] = ranking_status
    before_tourney = load_json(os.path.join(before_dir, "tournament_snapshot.json")) or {}
    after_tourney = load_json(os.path.join(after_dir, "tournament_snapshot.json")) or {}

    flagless_player_countries = {}
    for entries in after_entry.values():
        if not isinstance(entries, list):
            continue
        for row in entries:
            if not isinstance(row, dict):
                continue
            player_name = repair_name_text(row.get("name") or row.get("player") or "").strip()
            _record_flagless_country(
                flagless_player_countries, row.get("country") or row.get("Country") or "", player_name
            )

    for fname in RANKINGS_CSV_FILES:
        path = os.path.join(after_dir, fname)
        if not os.path.exists(path):
            continue
        try:
            with open(path, encoding="utf-8-sig", newline="") as f:
                reader = csv.DictReader(f)
                for row in reader:
                    player_name = repair_name_text(row.get("player") or row.get("Player") or "").strip()
                    _record_flagless_country(
                        flagless_player_countries,
                        row.get("country") or row.get("Country") or "",
                        player_name,
                    )
        except (OSError, UnicodeError, csv.Error):
            continue

    flagged = {
        (event["key"], normalize_exact_name(name))
        for event in worker_events if event["action"] == "missing-flag"
        for name in event["players"]
    }
    for country, entry in sorted(flagless_player_countries.items()):
        names = [name for name in sorted(entry["players"]) if (country, normalize_exact_name(name)) not in flagged]
        if names or not entry["players"] and (country, "") not in flagged:
            report["flagless_player_countries"].append({"country": country, "players": names})

    for t_key in sorted(before_entry.keys() | after_entry.keys()):
        old_entries = before_entry.get(t_key, [])
        new_entries = after_entry.get(t_key, [])

        if str(t_key).startswith("http"):
            missing_wtn_players = []
            for row in new_entries:
                if not isinstance(row, dict) or _has_wtn(row.get("wtn")):
                    continue
                name = repair_name_text(row.get("name") or "").strip()
                if not name or name.startswith("("):
                    continue
                if wtn_eligibility is not None and not wtn_eligibility.allows(row, str(t_key)):
                    continue
                missing_wtn_players.append(
                    {
                        "name": name,
                        "type": str(row.get("type") or "").strip().upper(),
                        "position": str(row.get("pos") or row.get("pos_num") or "").strip(),
                    }
                )
            if missing_wtn_players:
                report["wta_players_missing_wtn"].append(
                    {
                        "tournament_key": t_key,
                        "tournament_name": get_tournament_label(t_key, before_tourney, after_tourney),
                        "players": missing_wtn_players,
                    }
                )

        # Only report withdrawals for tournaments present in both snapshots.
        # If a tournament was pruned (no longer in the active week window),
        # its disappearance is not a withdrawal.
        if t_key in before_entry and t_key in after_entry:
            old_arg = get_arg_players(old_entries, exclude_ids=notified_removals.get(t_key, ()))
            new_arg = get_arg_players(new_entries)

            withdrew = sorted(old_arg - new_arg)
            if withdrew:
                report["withdrawals"].append(
                    {
                        "tournament_key": t_key,
                        "tournament_name": get_tournament_label(t_key, before_tourney, after_tourney),
                        "players": withdrew,
                    }
                )

        old_has = len(old_entries) > 0
        new_has = len(new_entries) > 0
        if (not old_has) and new_has:
            report["new_entry_lists"].append(
                {
                    "tournament_key": t_key,
                    "tournament_name": get_tournament_label(t_key, before_tourney, after_tourney),
                    "entries_count": len(new_entries),
                }
            )

        # Only alert on seed gaps when the acceptance list itself changed.
        # Seed_rank/seed can change later as rankings are refreshed, and we do
        # not want those follow-up updates to trigger a new email.
        if _acceptance_list_fingerprint(old_entries) == _acceptance_list_fingerprint(new_entries):
            continue
        if not new_has:
            continue

        main_entries = [
            row for row in new_entries if isinstance(row, dict) and str(row.get("type") or "").upper() == "MAIN"
        ]
        if not main_entries:
            continue

        main_count = len(main_entries)
        seed_count = 8 if main_count <= 24 else 16
        placeholder_names = {"(AVAILABLE SLOT)", "(SPECIAL EXEMPT)"}
        missing_seed_rank_players = []
        for row in sorted(
            main_entries,
            key=lambda item: (
                _safe_int((item or {}).get("pos_num"), 9999),
                normalize_exact_name((item or {}).get("name") or ""),
            ),
        ):
            name = repair_name_text((row or {}).get("name") or "").strip()
            if not name:
                continue
            if name.upper() in placeholder_names:
                continue
            pos_num = _safe_int((row or {}).get("pos_num"), 9999)
            if pos_num > seed_count:
                continue
            if str((row or {}).get("seed_rank") or "").strip():
                continue
            if (t_key, str(row.get("player_id") or ""), pos_num) in notified_seeds:
                continue
            missing_seed_rank_players.append(
                {
                    "name": name,
                    "pos_num": pos_num,
                    "entry_rank": str((row or {}).get("rank") or "").strip(),
                }
            )

        if missing_seed_rank_players:
            report["itf_seed_missing_rankings"].append(
                {
                    "tournament_key": t_key,
                    "tournament_name": get_tournament_label(t_key, before_tourney, after_tourney),
                    "seed_count": seed_count,
                    "players": missing_seed_rank_players,
                }
            )

    before_files = set()
    after_files = set()
    if os.path.isdir(before_dir):
        before_files = {f for f in os.listdir(before_dir) if f.lower().endswith(".csv")}
    if os.path.isdir(after_dir):
        after_files = {f for f in os.listdir(after_dir) if f.lower().endswith(".csv")}

    for csv_name in sorted(after_files):
        after_path = os.path.join(after_dir, csv_name)
        before_path = os.path.join(before_dir, csv_name)

        after_headers, after_rows = load_csv_rows(after_path)
        if not after_rows:
            continue

        has_match_shape = "matchId" in after_headers or ("winnerName" in after_headers and "loserName" in after_headers)
        if not has_match_shape:
            continue

        if csv_name not in before_files:
            continue
        before_headers, before_rows = load_csv_rows(before_path)

        before_map = {}
        for row in before_rows:
            key = build_row_key(row, before_headers, MATCH_SOURCES.get(csv_name))
            if key:
                before_map[key] = row

        added = []
        for row in after_rows:
            key = build_row_key(row, after_headers, MATCH_SOURCES.get(csv_name))
            if not key:
                continue
            if key not in before_map:
                match_line = format_match_line(row)
                notified = key in notified_matches
                if MATCH_SOURCES.get(csv_name) == "bjkc":
                    identity = (
                        (row.get("tournamentId") or "").strip().casefold(),
                        (row.get("date") or "")[:4],
                        (row.get("matchId") or "").strip().casefold(),
                    )
                    notified = identity in notified_bjkc
                added.append({"line": match_line, "row": row, "notified": notified})

        if added:
            added_rows_by_csv[csv_name] = added

    if added_rows_by_csv:
        new_match_rows = [item.get("row") or {} for rows in added_rows_by_csv.values() for item in rows]
        player_table_path = Path(aliases_path)
        if sync_identities:
            sync_itf_players(player_table_path, new_match_rows)
            sync_wta_match_players(player_table_path, new_match_rows)
        player_index = PlayerIdentityIndex(load_player_rows(player_table_path))

        for csv_name, rows in added_rows_by_csv.items():
            processed = []
            for item in rows:
                row = item.get("row") or {}
                week = monday_from_date_str(row.get("date") or row.get("DATE") or "")
                issues = []
                for _, player_id, player_name in iter_match_sides(row):
                    if not is_itf_id(player_id):
                        continue
                    record = player_index.by_itf_id.get(player_id)
                    if record is None:
                        issues.append(f"{player_name} (itf_id {player_id}) is missing from the canonical player table.")
                        continue
                    if not record.wta_id or not record.wta_name:
                        suffix = f" for week {week}" if week else ""
                        issues.append(
                            f"{record.itf_name or player_name} (itf_id {player_id}) "
                            f"has no verified WTA crosswalk{suffix}."
                        )
                if issues:
                    # Check every new match, including results already emailed or omitted from the display limit.
                    report.setdefault("match_identity_issues", []).extend(issues)
                if item["notified"]:
                    continue
                processed.append({"line": item.get("line", "")})

            if not processed:
                continue
            report["added_matches"][csv_name] = {
                "count": len(processed),
                "items": processed[:MAX_MATCH_LINES_PER_FILE],
                "truncated": len(processed) > MAX_MATCH_LINES_PER_FILE,
            }

    before_players = load_json(os.path.join(before_dir, ALIASES_JSON_FILE)) or []
    after_players = load_json(aliases_path) or []
    report["player_identity_links"] = find_player_identity_links(before_players, after_players)
    report["player_identity_review_candidates"] = find_player_identity_review_candidates(
        before_players,
        after_players,
    )

    before_calendar = load_json(os.path.join(before_dir, "calendar_snapshot.json")) or []
    after_calendar = load_json(os.path.join(after_dir, "calendar_snapshot.json")) or []

    report["long_tournament_name_alerts"] = find_long_tournament_name_alerts(
        before_calendar,
        after_calendar,
        worker_events=worker_events,
    )

    if before_calendar and after_calendar:
        added, changed, cancelled = diff_calendar_tournaments(before_calendar, after_calendar, today=today)
        report["added_calendar_tournaments"] = added
        report["changed_calendar_tournaments"] = changed
        report["cancelled_calendar_tournaments"] = cancelled

    # Detect new tournament draws
    before_draws = load_json(os.path.join(before_dir, "draws_snapshot.json")) or {}
    after_draws = load_json(os.path.join(after_dir, "draws_snapshot.json")) or {}

    new_draws = []
    for t_key, info in after_draws.items():
        t_name = info.get("name", t_key)
        after_types = set(info.get("types", []))
        before_types = set()
        if t_key in before_draws:
            before_types = set(before_draws[t_key].get("types", []))
        new_types = {kind for kind in after_types - before_types if (t_key, kind) not in notified_draws}
        if new_types:
            type_labels = {"MDS": "Main Draw", "QS": "Qualifying"}
            labels = [type_labels.get(t, t) for t in sorted(new_types)]
            new_draws.append({"name": t_name, "types": labels})
    report["new_draws"] = new_draws

    now_utc = utc_now()
    today_str = now_utc.strftime("%Y-%m-%d")

    # Draw fetch failures (tournaments where ITF returned no data and no cache exists).
    # Exclude future-dated tournaments — an empty draw before the event starts is
    # expected (draws aren't published yet), not a real failure.
    failed_draw_fetches = load_json(os.path.join(after_dir, "draw_fetch_errors.json")) or []
    report["failed_draw_fetches"] = [
        item
        for item in failed_draw_fetches
        if isinstance(item, dict) and (item.get("startDate") or "9999") <= today_str
    ]

    blocked_itf_responses = load_json(os.path.join(after_dir, "itf_blocked_responses.json")) or []
    report["blocked_itf_responses"] = [item for item in blocked_itf_responses if isinstance(item, dict)]

    # Stale draws: active tournaments whose draw hasn't been refreshed in >24h
    draws_store = load_json(os.path.join(after_dir, "draws_store_cache.json")) or {}
    stale_draws = []
    for t_key, entry in draws_store.items():
        if not isinstance(entry, dict):
            continue
        end_date = (entry.get("endDate") or "")[:10]
        if end_date and end_date < today_str:
            continue  # tournament is over
        fetched_at_str = get_cache_timestamp(os.path.join(after_dir, "draws_store_cache.json"), t_key, entry)
        if not fetched_at_str:
            continue  # no timestamp yet (pre-existing cache entries)
        try:
            fetched_at = parse_utc_timestamp(fetched_at_str)
        except (TypeError, ValueError):
            continue
        age_hours = (now_utc - fetched_at).total_seconds() / 3600
        if age_hours > 24:
            stale_draws.append(
                {
                    "name": entry.get("name", t_key),
                    "key": t_key,
                    "fetched_at": fetched_at_str,
                    "age_hours": round(age_hours, 1),
                }
            )
    report["stale_draws"] = stale_draws

    # Bad draw scores: concluded matches whose score violates tennis rules
    bad_draw_scores = []
    notified_scores = {
        (event["key"], event["type"], event["round"], event["match_num"],
         normalize_exact_name(event["winner_name"]), event["score"])
        for event in worker_events if event["action"] == "invalid-draw-score"
    }
    for t_key, entry in draws_store.items():
        if not isinstance(entry, dict):
            continue
        t_name = entry.get("name", t_key)
        for draw_type, draw in (entry.get("draws") or {}).items():
            if not isinstance(draw, dict):
                continue
            draw_label = {"MDS": "Main Draw", "QS": "Qualifying"}.get(draw_type, draw_type)
            for m in draw.get("matches") or []:
                if not isinstance(m, dict):
                    continue
                winner = m.get("winner_name") or ""
                score = m.get("score") or ""
                if winner and score and _is_bad_draw_score(score):
                    identity = (t_key, draw_type, m.get("round"), m.get("match_num"),
                                normalize_exact_name(winner), score)
                    if identity in notified_scores:
                        continue
                    bad_draw_scores.append(
                        {
                            "tournament_name": t_name,
                            "draw_label": draw_label,
                            "round": m.get("round", "?"),
                            "match_num": m.get("match_num", "?"),
                            "winner_name": winner,
                            "score": score,
                        }
                    )
    report["bad_draw_scores"] = bad_draw_scores

    return report


def _parse_compact_set(token):
    """Parse a compact set token (e.g. '64', '76(4)') into (winner_games, loser_games).
    Returns None if not a recognisable set token."""
    mc = re.match(r"^\[?(\d+)[-:/](\d+)\]?(?:\(\d+\))?$", token)
    if mc:
        return int(mc.group(1)), int(mc.group(2))
    mc2 = re.match(r"^(\d+)(?:\(\d+\))?$", token)
    if mc2:
        d = mc2.group(1)
        if len(d) == 2:
            return int(d[0]), int(d[1])
        if len(d) == 3:
            return int(d[:2]), int(d[2])
        if len(d) == 4:
            return int(d[:2]), int(d[2:])
        mid = len(d) // 2
        return int(d[:mid]), int(d[mid:])
    return None


def _is_bad_draw_score(score_str):
    """Return True if a concluded match score violates basic tennis rules.

    A score is bad when every parsed set has both players below 6 games
    AND the match is not a walkover or retirement — e.g. '22 22' or '44'.
    Retirements ('65 RET') and walkovers ('W/O') are always valid.
    """
    if not score_str or not score_str.strip():
        return False
    parts = score_str.strip().upper().split()
    non_score_tokens = {"RET", "DEF", "W/O", "WO", "W.O."}
    if any(p in non_score_tokens for p in parts):
        return False  # retirement or walkover — valid regardless of game counts
    for p in parts:
        parsed = _parse_compact_set(p)
        if parsed and max(parsed) >= 6:
            return False  # at least one complete set found — valid
    # Every set token has max games < 6 (or nothing was parseable)
    return True


def _format_itf_empty_draw_status(draw_types):
    types = [t for t in (draw_types or []) if t in {"MDS", "QS"}]
    short = []
    if "MDS" in types:
        short.append("MD")
    if "QS" in types:
        short.append("QS")
    if short == ["MD"]:
        return "MD is empty"
    if short == ["QS"]:
        return "QS is empty"
    if set(short) == {"MD", "QS"}:
        return "MD and QS are empty"
    if short:
        return f"{' / '.join(short)} is empty"
    return "MD and QS are empty"


def _append_execution_summary(
    lines, run_status, *, include_technical=True, include_wtn_alerts=True, include_update_result=True, next_step=None,
):
    from execution_analysis import wtn_alert_lines

    if not run_status:
        return
    analysis = analyze_execution(run_status)
    if include_update_result:
        lines.extend([*update_result_lines(analysis), ""])

    if analysis["issues"]:
        lines.append("## What went wrong")
        for issue in analysis["issues"]:
            count = f" This happened {issue['count']} times." if issue["count"] > 1 else ""
            lines.append(f"- {issue['reason']}{count} {issue['impact']}")
        lines.append("")

    if include_wtn_alerts:
        lines.extend(wtn_alert_lines(run_status))
    lines.append("## What happens next")
    lines.append(f"- **Next step:** {next_step or analysis['next_step']}")
    lines.append("")

    if not include_technical:
        return
    technical = [detail for issue in analysis["issues"] for detail in issue["technical"]]
    if run_status:
        lines.append("## Technical details")
        lines.append(f"- Internal status: {analysis['raw_status']}")
        if run_status.get("run_id"):
            lines.append(f"- Run reference: {run_status['run_id']}")
        for detail in technical:
            count = f" ({detail['count']} occurrences)" if detail["count"] > 1 else ""
            lines.append(f"- {detail['component']} / {detail['operation']}: {detail['message']}{count}")
        lines.append("")


def _format_calendar_row(item):
    return (
        f"{item.get('week_label') or item.get('startDate', '')} | "
        f"{repair_name_text(item.get('name') or '').strip()} | "
        f"{item.get('level', '')} | {item.get('column', '')} | {item.get('continent', '')}"
    )


def _format_calendar_change(item):
    after = item.get("after") or {}
    before = item.get("before") or {}
    name = repair_name_text(after.get("name") or before.get("name") or "").strip()
    details = []
    for change in item.get("changes") or []:
        old_value = repair_name_text(str(change.get("before") or "(blank)"))
        new_value = repair_name_text(str(change.get("after") or "(blank)"))
        details.append(f"{change.get('label', change.get('field', 'Field'))}: {old_value} → {new_value}")
    return f"{name}: {'; '.join(details)}"


def _append_points_audit(lines, audit):
    lines.extend(["## Points Breakdown audit", f"- WTA ranking cutoff {audit['cutoff']}."])
    if error := audit.get("error"):
        lines.extend([f"- {error}", ""])
        return
    differences = audit["differences"]
    lines.extend([f"- Compared {audit['compared']:,} players. {len(differences):,} totals differ.", ""])
    if differences:
        previous_cutoff = audit.get("previous_cutoff")
        tables = [("", differences)]
        if previous_cutoff:
            new, existing, unknown = [], [], []
            for row in differences:
                previous = row.get("previous_difference")
                (unknown if previous is None else new if previous == 0 else existing).append(row)
            lines.append(f"- Previous ranking cutoff {previous_cutoff}.")
            if audit.get("previous_recalculated"):
                lines.append("- Previous differences were recalculated from the verified singles archive.")
            lines.extend([
                f"- {len(new)} new, {len(existing)} already present, {len(unknown)} without a prior comparison.",
                "",
            ])
            tables = [("New discrepancies", new), ("Existing discrepancies", existing),
                      ("No prior comparison", unknown)]
        for title, rows in tables:
            if not rows:
                continue
            if title:
                lines.extend([f"### {title}", ""])
            heading = "| Player | WTA | Points Breakdown | Difference |"
            alignment = "| --- | ---: | ---: | ---: |"
            if previous_cutoff:
                heading += " Previous difference |"
                alignment += " ---: |"
            lines.extend([heading, alignment])
            for row in rows:
                line = f"| {row['name']} | {row['points']} | {row['breakdown']} | {row['difference']:+d} |"
                if previous_cutoff:
                    previous = row.get("previous_difference")
                    previous_text = "—" if previous is None else format(previous, "+d" if previous else "d")
                    line += f" {previous_text} |"
                lines.append(line)
            lines.append("")
    if audit["unlinked"]:
        lines.append("### Players missing a WTA ID link in the archive")
        for row in audit["unlinked"]:
            lines.append(f"- {row['name']} (WTA {row['id']})")
        lines.append("")
    if audit["deductions"]:
        lines.append("### New points deductions and commitment zeros")
        for row in audit["deductions"]:
            points = "0 points" if row["removed"] is None else f"{row['removed']} points removed"
            lines.append(f"- {row['player']} at {row['tournament']} ({points}, {row['reason']}).")
        lines.append("")


def points_alert_lines(report):
    lines = []
    if report.get("points_audit"):
        _append_points_audit(lines, report["points_audit"])
    for audit in report.get("points_audits", ()):
        _append_points_audit(lines, audit)

    if report.get("points_commitment_notices"):
        lines.extend(["## Possible WTA commitment penalties", ""])
        for row in report["points_commitment_notices"]:
            cutoff = "main-draw direct-acceptance cutoff" if row.get("level") == "Grand Slam" else "estimated cutoff"
            lines.append(f"- **{row['player']}** at **{row['name']}** (starts {row['start']}). "
                         f"WTA No. {row['rank']} on {row['deadline']}, {cutoff} No. {row['cutoff']}. "
                         f"{row['reason']}")
        lines.append("")

    if report.get("points_warnings"):
        lines.extend(["## Points Breakdown coverage", ""])
        lines.extend(f"- {warning}" for warning in report["points_warnings"])
        lines.append("")
    return lines


def new_draw_player_lines(players, review_url):
    if not players:
        return []
    lines = ["## New players to review", ""]
    for player in players:
        lines.append(f"- {player['name'] or 'Name missing'} · {player['country'] or 'Country missing'} · "
                     f"{player['source'].upper()} {player['id']} · {player['draw']}")
        if candidates := player.get("candidate_ids"):
            provider = "WTA" if player["source"] == "itf" else "ITF"
            lines.append(f"  Possible {provider} IDs {', '.join(candidates)}")
    if review_url:
        lines.extend(["", f"Open [this run’s artifacts]({review_url}) and download the collector report. "
                      "Open `draw-player-review.html` to review the players."])
    return [*lines, ""]


def identity_alert_lines(report):
    lines = new_draw_player_lines(report.get("new_draw_players"), report.get("draw_review_url"))
    if report.get("player_identity_links"):
        lines.append("## Player Identities Linked Automatically")
        for item in report["player_identity_links"]:
            source_ids = ", ".join(item.get("source_ids") or [])
            new_ids = ", ".join(item.get("new_source_ids") or [])
            new_note = f" (newly linked {new_ids})" if new_ids else ""
            lines.append(f"- {item.get('name', '')}: {source_ids}{new_note}")
        lines.append("")

    if report.get("player_identity_review_candidates"):
        lines.append("## Player Identity Candidates for Manual Review")
        for item in report["player_identity_review_candidates"]:
            left_ids = ", ".join(item.get("left_ids") or [])
            right_ids = ", ".join(item.get("right_ids") or [])
            name_detail = (
                "exact name"
                if item.get("name_match") == "exact"
                else f"similar name ({item.get('similarity', 0)}%)"
            )
            lines.append(
                f"- {item.get('left_name', '')} [{left_ids}] and "
                f"{item.get('right_name', '')} [{right_ids}] ({name_detail}). "
                f"{item.get('country', 'country missing')}, {item.get('dob', 'DOB missing')}."
            )
        lines.append("")

    if report.get("match_identity_issues"):
        lines.append("## Match player identities to review")
        lines.extend(f"- {issue}" for issue in dict.fromkeys(report["match_identity_issues"]))
        lines.append("")
    return lines


def singles_wtn_alert_lines(report):
    from execution_analysis import wtn_alert_lines, wtn_profile_deferral_limit

    run_status = report.get("run_status") or {}
    deferred_wtn = [
        player
        for notice in run_status.get("notices") or []
        if notice.get("component") == "itf-wtn"
        for player in notice.get("context", {}).get("players", [])
        if player.get("draw") in {"entry", "MDS", "QS"} and wtn_profile_deferral_limit(player.get("reason"))
    ]
    deferred_entries = {
        (player["tournament"], normalized_name(player["name"]))
        for player in deferred_wtn if player.get("draw") == "entry"
    }
    main_draw_wtn = report.get("main_draw_players_missing_wtn") or []
    entry_wtn = []
    for group in report.get("wta_players_missing_wtn") or []:
        players = [
            {**player, "draw": "entry", "reason": "WTN unavailable"}
            for player in group.get("players") or []
            if (group.get("tournament_key"), normalized_name(player.get("name"))) not in deferred_entries
        ]
        if players:
            entry_wtn.append({**group, "players": players})
    return wtn_alert_lines(run_status, [*main_draw_wtn, *entry_wtn])


def render_email_markdown(report, *, update_result=None):
    now_utc = utc_now().strftime("%Y-%m-%d %H:%M:%S UTC")
    lines = []
    lines.append(f"# Website Update Alerts ({now_utc})")
    lines.append("")
    if update_result is not None:
        lines.extend([*update_result, ""])

    run_status = report.get("run_status") or {}
    status_name = effective_run_status(run_status)
    new_draw_players = report.get("new_draw_players") or []
    # Keep the snapshot report intact when a Grand Slam list first appears in the cache.
    grand_slam = re.compile(r"/tournaments/(?:901|903|904|905)/")
    new_entry_lists = [
        row for row in report.get("new_entry_lists", []) if not grand_slam.search(row["tournament_key"])
    ]
    withdrawals = [
        row for row in report.get("withdrawals", []) if not grand_slam.search(row["tournament_key"])
    ]
    wtn_lines = [] if report.get("wtn_email_queued") else singles_wtn_alert_lines(report)
    draw_update_warning = bool(
        report.get("failed_draw_fetches")
        or report.get("blocked_itf_responses")
        or any(
            isinstance(issue, dict)
            and (
                (issue.get("component") == "itf-loader" and issue.get("operation") == "fetch drawsheet")
                or (issue.get("component") == "wta-draws" and issue.get("operation") == "fetch published draw")
            )
            for issue in (run_status.get("issues") or [])
        )
    )

    has_any = any(
        [
            bool(withdrawals),
            bool(new_entry_lists),
            bool(report.get("itf_seed_missing_rankings")),
            bool(wtn_lines),
            bool(report.get("added_matches")),
            bool(report.get("match_identity_issues")),
            bool(report.get("new_draws")),
            bool(report.get("added_calendar_tournaments")),
            bool(report.get("changed_calendar_tournaments")),
            bool(report.get("cancelled_calendar_tournaments")),
            bool(report.get("long_tournament_name_alerts")),
            bool(report.get("failed_draw_fetches")),
            bool(report.get("blocked_itf_responses")),
            bool(report.get("bad_draw_scores")),
            bool(report.get("flagless_player_countries")),
            bool(report.get("wta_ranking_status")),
            bool(report.get("points_audit")),
            bool(report.get("points_audits")),
            bool(report.get("points_commitment_notices")),
            bool(report.get("points_warnings")),
            bool(report.get("player_identity_links")),
            bool(report.get("player_identity_review_candidates")),
            bool(new_draw_players),
            status_name in {"failed", "partial", "degraded"},
        ]
    )
    if not has_any:
        lines.append("None detected.")
        return "\n".join(lines).rstrip() + "\n"

    next_step = "Review the new players listed below." if status_name == "success" and new_draw_players else None
    _append_execution_summary(lines, run_status, include_wtn_alerts=False, include_update_result=update_result is None,
                              next_step=next_step)
    lines.extend(identity_alert_lines(report))

    if draw_update_warning:
        lines.append("## Tournament draws that may be out of date")
        if status_name in {"success", "degraded"}:
            lines.append(
                "- The rest of the update passed its checks, but one or more tournament draws could not be refreshed. "
                "The affected draws may be older or missing."
            )
        else:
            lines.append(
                "- One or more tournament draws could not be refreshed. "
                "The affected draws may be older or missing."
            )
        lines.append("")

    if report.get("wta_ranking_status"):
        status = report["wta_ranking_status"]
        lines.append("## WTA Ranking Status")
        lines.append(
            f"- {status.get('requested_date', 'current week')}: "
            f"{status.get('message', status.get('status', 'unknown'))}"
        )
        lines.append("")

    lines.extend(points_alert_lines(report))

    lines.extend(wtn_lines)

    if withdrawals:
        lines.append("## 1) Argentine Withdrawals (WTA/ITF)")
        for item in withdrawals:
            players = ", ".join(item["players"])
            lines.append(
                f"- {format_tournament_key_label(item.get('tournament_key'), item.get('tournament_name'))}: {players}"
            )
        lines.append("")

    if new_entry_lists:
        lines.append("## 2) Tournaments that now have an Entry List")
        lines.extend(
            f"- {item['tournament_name']} ({item['entries_count']} entries)"
            for item in new_entry_lists
        )
        lines.append("")

    if report.get("itf_seed_missing_rankings"):
        lines.append("## 3) ITF Seed Alerts (missing WTA rankings)")
        for item in report["itf_seed_missing_rankings"]:
            players = item.get("players") or []
            players_text = "; ".join(
                (
                    f"{repair_name_text((player or {}).get('name') or '').strip()}"
                    f" (main pos {(_safe_int((player or {}).get('pos_num'), 9999))}, "
                    f"entry rank {((player or {}).get('entry_rank') or 'unavailable')})"
                )
                for player in players
            )
            seed_count = item.get("seed_count", "")
            label = repair_name_text(item.get("tournament_name") or "").strip() or (item.get("tournament_key") or "")
            seed_phrase = "this seed slot" if len(players) == 1 else "these seed slots"
            lines.append(
                f"- {label} (top {seed_count} seeds): {players_text}. WTA ranking not found for {seed_phrase}."
            )
        lines.append("")

    if report.get("new_draws"):
        lines.append("## 4) New Tournament Draws Available")
        for item in report["new_draws"]:
            types_str = ", ".join(item["types"])
            lines.append(f"- {item['name']}: {types_str}")
        lines.append("")

    if report.get("added_calendar_tournaments"):
        lines.append("## 5) Tournaments Added to Calendar")
        lines.extend(f"- {_format_calendar_row(item)}" for item in report["added_calendar_tournaments"])
        lines.append("")

    if report.get("changed_calendar_tournaments"):
        lines.append("## 6) Tournaments Changed on Calendar")
        lines.extend(f"- {_format_calendar_change(item)}" for item in report["changed_calendar_tournaments"])
        lines.append("")

    if report.get("cancelled_calendar_tournaments"):
        lines.append("## 7) Tournaments Cancelled")
        lines.extend(f"- {_format_calendar_row(item)}" for item in report["cancelled_calendar_tournaments"])
        lines.append("")

    if report.get("flagless_player_countries"):
        lines.append("## 8) Player Countries Without a Flag")
        for item in report["flagless_player_countries"]:
            players = "; ".join(item.get("players") or [])
            lines.append(f"- {item.get('country', '')}: {players}")
        lines.append("")

    if report.get("long_tournament_name_alerts"):
        lines.append("## 9) Tournament Names Over 15 Characters")
        for item in report["long_tournament_name_alerts"]:
            lines.append(
                f"- {item['name']}: {item['name_without_category']} has "
                f"{item['character_count']} characters without counting the category."
            )
        lines.append("")

    for csv_name, payload in (report.get("added_matches") or {}).items():
        lines.append(f"## 10) Matches Added ({csv_name})")
        for item in payload.get("items") or []:
            match_line = item.get("line") if isinstance(item, dict) else str(item)
            lines.append(f"- {match_line}")
        if payload.get("truncated"):
            lines.append(f"- ... and {payload['count'] - len(payload.get('items') or [])} more")
        lines.append("")

    if report.get("failed_draw_fetches"):
        lines.append("## 11) Draw Fetch Failures")
        for item in report["failed_draw_fetches"]:
            name = item.get("name") or item.get("key", "")
            key = item.get("key", "")
            reason = (item.get("reason") or "").strip()
            if not reason:
                reason = _format_itf_empty_draw_status(item.get("drawTypes"))
            lines.append(f"- Could not refresh the draw for {format_tournament_key_label(key, name)}: {reason}")
        lines.append("")

    if report.get("blocked_itf_responses"):
        lines.append("## 12) ITF Blocked Responses")
        grouped_blocks = {}
        for item in report["blocked_itf_responses"]:
            endpoint = item.get("endpoint") or "itf"
            tournament_name = item.get("tournament_name") or ""
            tournament_id = item.get("tournament_id") or ""
            key = (endpoint, tournament_id, tournament_name)
            bucket = grouped_blocks.setdefault(
                key,
                {
                    "codes": [],
                    "weeks": [],
                },
            )
            code = (item.get("code") or "").strip()
            week_number = (item.get("week_number") or "").strip()
            if code and code not in bucket["codes"]:
                bucket["codes"].append(code)
            if week_number and week_number not in bucket["weeks"]:
                bucket["weeks"].append(week_number)

        for (endpoint, tournament_id, tournament_name), bucket in grouped_blocks.items():
            context_parts = [
                p
                for p in [
                    tournament_name,
                    f"id={tournament_id}" if tournament_id else "",
                ]
                if p
            ]
            context = " | ".join(context_parts) if context_parts else "general ITF request"
            lines.append(f"- The ITF website blocked the request to {endpoint}: {context}")
            if bucket["codes"]:
                lines.append(f"  - codes: {', '.join(sorted(bucket['codes']))}")
            if bucket["weeks"]:
                lines.append(
                    "  - weeks: "
                    + ", ".join(
                        sorted(bucket["weeks"], key=lambda value: int(value) if str(value).isdigit() else str(value))
                    )
                )
        lines.append("")

    if report.get("bad_draw_scores"):
        lines.append("## 13) Draw Matches with Invalid Scores")
        for item in report["bad_draw_scores"]:
            lines.append(
                f"- {item['tournament_name']} ({item['draw_label']}) "
                f"R{item['round']}M{item['match_num']}: "
                f'winner={item["winner_name"]} score="{item["score"]}"'
            )
        lines.append("")

    return "\n".join(lines).rstrip() + "\n"


def render_markdown(report):
    now_utc = utc_now().strftime("%Y-%m-%d %H:%M:%S UTC")
    lines = []
    lines.append(f"# Website Update Report ({now_utc})")
    lines.append("")

    run_status = report.get("run_status") or {}
    _append_execution_summary(lines, run_status, include_technical=False)

    if report["withdrawals"]:
        lines.append("## 1) Argentine Withdrawals (WTA/ITF)")
        for item in report["withdrawals"]:
            players = ", ".join(item["players"])
            lines.append(f"- {item['tournament_name']}: {players}")
        lines.append("")

    if report["new_entry_lists"]:
        lines.append("## 2) Tournaments that now have an Entry List")
        lines.extend(
            f"- {item['tournament_name']} ({item['entries_count']} entries)"
            for item in report["new_entry_lists"]
        )
        lines.append("")

    if report["added_matches"]:
        lines.append("## 3) Matches Added to CSV Files")
        for csv_name, payload in report["added_matches"].items():
            entries = payload["items"]
            lines.append(f"- {csv_name}: {payload['count']} new match(es)")
            for line in entries:
                if isinstance(line, dict):
                    lines.append(f"  - {line.get('line', '')}")
                else:
                    lines.append(f"  - {line}")
            if payload["truncated"]:
                lines.append(f"  - ... and {payload['count'] - len(entries)} more")
        lines.append("")

    if report.get("new_draws"):
        lines.append("## 4) New Tournament Draws Available")
        for item in report["new_draws"]:
            types_str = ", ".join(item["types"])
            lines.append(f"- {item['name']}: {types_str}")
        lines.append("")

    if report["added_calendar_tournaments"]:
        lines.append("## 5) Tournaments Added to Calendar")
        lines.extend(f"- {_format_calendar_row(item)}" for item in report["added_calendar_tournaments"])
        lines.append("")

    if report.get("changed_calendar_tournaments"):
        lines.append("## 6) Tournaments Changed on Calendar")
        lines.extend(f"- {_format_calendar_change(item)}" for item in report["changed_calendar_tournaments"])
        lines.append("")

    if report.get("cancelled_calendar_tournaments"):
        lines.append("## 7) Tournaments Cancelled")
        lines.extend(f"- {_format_calendar_row(item)}" for item in report["cancelled_calendar_tournaments"])
        lines.append("")

    if report.get("flagless_player_countries"):
        lines.append("## 8) Player Countries Without a Flag")
        for item in report["flagless_player_countries"]:
            players = "; ".join(item.get("players") or [])
            lines.append(f"- {item.get('country', '')}: {players}")
        lines.append("")

    if report.get("long_tournament_name_alerts"):
        lines.append("## 9) Tournament Names Over 15 Characters")
        for item in report["long_tournament_name_alerts"]:
            lines.append(
                f"- {item['name']}: {item['name_without_category']} has "
                f"{item['character_count']} characters without counting the category."
            )
        lines.append("")

    return "\n".join(lines)


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--before", required=True, help="Directory with pre-run snapshot files")
    parser.add_argument("--after", required=True, help="Directory with post-run data files")
    parser.add_argument("--output", required=True, help="Output report markdown file")
    parser.add_argument("--email-output", help="Optional output markdown file for email alerts")
    parser.add_argument("--run-status", help="Optional transactional run-state JSON file")
    args = parser.parse_args()

    for label, directory in (("pre-run snapshot", args.before), ("post-run data", args.after)):
        if not os.path.isdir(directory):
            parser.error(f"{label} directory does not exist: {directory}")

    run_status = load_json(args.run_status) if args.run_status else None
    report = compute_report(args.before, args.after, today=run_madrid_date(run_status) if run_status else None)
    report["run_status"] = run_status
    markdown = render_markdown(report)
    email_markdown = render_email_markdown(report) if args.email_output else None

    out_dir = os.path.dirname(args.output)
    if out_dir:
        os.makedirs(out_dir, exist_ok=True)
    write_text_if_changed(args.output, markdown, encoding="utf-8")

    if args.email_output and email_markdown is not None:
        email_dir = os.path.dirname(args.email_output)
        if email_dir:
            os.makedirs(email_dir, exist_ok=True)
        write_text_if_changed(args.email_output, email_markdown, encoding="utf-8")

    logger.info("Run report written to %s", args.output)


if __name__ == "__main__":
    main()
