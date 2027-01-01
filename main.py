import os
import sys

from python_bootstrap import ensure_project_environment

ensure_project_environment(os.path.dirname(os.path.abspath(__file__)))
if "--check-environment" in sys.argv:
    print(f"WTARG environment ready: {sys.executable} (Python {sys.version.split()[0]})")
    raise SystemExit(0)

import argparse
import copy
import csv
import html
import json
import random
import re
import shutil
import subprocess
import time
from datetime import datetime, timedelta
from pathlib import Path

import pandas as pd
from selenium import webdriver
from selenium.webdriver.chrome.options import Options
from selenium.webdriver.chrome.service import Service
from webdriver_manager.chrome import ChromeDriverManager

from cloudflare.tournament_result_retries import load_result_retries
from ranking_publication import accepted_ranking_dates, effective_wta_ranking_date, load_ranking_status
from run_state import report_run_issue, run_madrid_date
from runtime_logging import configure_logging, get_logger
from runtime_paths import DATA_DIR as RUNTIME_DATA_DIR
from time_utils import MADRID, madrid_now, madrid_today, new_york_now, utc_now, utc_timestamp

try:
    import undetected_chromedriver as uc

    uc.Chrome.__del__ = lambda self: None
except Exception:
    uc = None

from calendar_builder import (
    build_calendar_data,
    format_week_label,
    generate_dynamic_monday_map,
    get_calendar_tournament_key,
    get_monday_offset,
    get_previous_monday,
)
from calendar_changes import update_calendar_change_history
from cloudflare.itf_history_reconciliation import ITF_GAP_PLAN_ENV
from cloudflare.itf_request_audit import audit_itf_browser, enable_itf_browser_audit
from config import (
    ENTRY_LISTS_CACHE_FILE,
    ITF_ACCEPTANCE_STATE_FILE,
    NAME_LOOKUP,
    repair_name_text,
    resolve_player_display_name,
    resolve_player_presentation_name,
)
from draws import (
    _draw_is_complete,
    _wta_tournament_has_started,
    draw_results_window_start,
    fetch_itf_tournament_draws,
    fetch_tournament_draws,
    wta_draw_polling_open,
)
from entry_withdrawals import (
    WITHDRAWALS_FILENAME,
    load_withdrawals,
    promote_wta_qualifying_entries,
    record_itf_withdrawals,
    record_wta_withdrawals,
    remove_wta_draw_absences,
    withdrawal_deadline,
)
from itf import (
    ITF_CALENDAR_CACHE_FILE,
    _load_itf_event_filters_cache,
    apply_itf_deadline_ranks,
    get_draws_itf_tournament_list,
    get_dynamic_itf_calendar,
    get_full_itf_calendar,
    get_itf_level,
    get_itf_players,
    itf_entries_need_deadline_ranks,
    parse_itf_entry_list,
    read_cloudflare_itf_entries,
    refresh_cloudflare_itf_calendar,
)
from itf_drawsheet_cache import (
    tournament_draw_codes_with_definitive_no_nationality,
    tournament_ids_with_published_main_draw,
    tournament_ids_with_published_qualifying_draw,
)
from itf_wtn import (
    ITF_WTN_CACHE_FILENAME,
    WTN_DRAW_HISTORY_FILENAME,
    propagate_wtn,
    refresh_draw_wtn,
    refresh_entry_list_wtn,
)
from itf_wtn import _load_cache as load_wtn_cache
from itf_wtn import _normalize_cache as normalize_wtn_cache
from lazy_browser import LazyBrowserSession
from tournament_snapshot import (
    TournamentSnapshotRecord,
    dumps_tournament_snapshot,
    normalize_tournament_snapshot_key,
    normalize_tournament_snapshot_record,
)
from tstrength import build_tstrength_data
from utils import (
    compact_tournament_name,
    compress_calendar_snapshot,
    compress_draws_snapshot,
    compress_tournament_snapshot,
    deduplicate_entry_list,
    display_tournament_name,
    dumps_calendar_snapshot,
    dumps_draws_store_cache,
    dumps_entry_lists_cache,
    entry_seed_gaps,
    expand_calendar_snapshot,
    expand_draws_store_cache,
    expand_entry_lists_cache,
    fix_encoding,
    fix_encoding_keep_accents,
    format_player_name,
    get_cache_entry_meta,
    get_cache_file_meta,
    get_cache_timestamp,
    is_draw_completed,
    load_cache,
    mark_draw_completed,
    merge_entry_list,
    previous_seed_gap_ids,
    save_cache,
    save_json_file,
    set_cache_entry_meta,
    utc_now_iso,
)
from wta import (
    _load_wta_csv,
    build_tournament_groups,
    get_draws_tournament_list,
    get_full_wta_calendar,
    get_wta_rankings_cached,
    import_cloudflare_wta_entries,
    read_cloudflare_wta_entries,
    scrape_tournament_players,
)

logger = get_logger("main")
BASE_DIR = os.path.dirname(os.path.abspath(__file__))
DATA_DIR = str(RUNTIME_DATA_DIR)
TOURNAMENT_SNAPSHOT_FILE = os.path.join(DATA_DIR, "tournament_snapshot.json")
CALENDAR_SNAPSHOT_FILE = os.path.join(DATA_DIR, "calendar_snapshot.json")
CALENDAR_CHANGE_HISTORY_FILE = os.path.join(DATA_DIR, "calendar_change_history.json")
DRAWS_STORE_CACHE_FILE = os.path.join(DATA_DIR, "draws_store_cache.json")
DRAW_FETCH_ERRORS_FILE = os.path.join(DATA_DIR, "draw_fetch_errors.json")
ENTRY_WITHDRAWALS_FILE = os.path.join(DATA_DIR, WITHDRAWALS_FILENAME)
ITF_WTN_CACHE_FILE = os.path.join(DATA_DIR, ITF_WTN_CACHE_FILENAME)
ENABLE_ITF_DRAWS_PREFETCH = False
HOURLY_PREFLIGHT_SCRIPTS = (
    ("weekly ranking", os.path.join(BASE_DIR, "populate_data", "load_weekly_ranking.py")),
    ("ITF loader", os.path.join(BASE_DIR, "populate_data", "itf_load_new.py")),
    ("WTA loader", os.path.join(BASE_DIR, "populate_data", "wta_load_new.py")),
    ("draw sizes updater", os.path.join(BASE_DIR, "populate_data", "tournament_sizes_update.py")),
    ("ITF player details updater", os.path.join(BASE_DIR, "populate_data", "update_itf_player_details.py")),
)


def _subprocess_env():
    env = os.environ.copy()
    # Keep child scripts from crashing on Windows when they print Unicode status text.
    env.setdefault("PYTHONIOENCODING", "utf-8")
    env.setdefault("PYTHONUTF8", "1")
    return env


def _find_local_chromedriver():
    """Return a cached chromedriver.exe path if one exists locally."""
    base_dir = os.path.join(os.path.expanduser("~"), ".wdm", "drivers", "chromedriver", "win64")
    if not os.path.isdir(base_dir):
        return None

    def _version_key(name):
        parts = re.findall(r"\d+", name or "")
        return tuple(int(p) for p in parts[:4]) if parts else ()

    candidates = []
    for version_name in os.listdir(base_dir):
        version_dir = os.path.join(base_dir, version_name)
        if not os.path.isdir(version_dir):
            continue
        exe = os.path.join(version_dir, "chromedriver-win32", "chromedriver.exe")
        if os.path.exists(exe):
            candidates.append((version_name, exe))

    if not candidates:
        return None

    candidates.sort(key=lambda item: _version_key(item[0]), reverse=True)
    return candidates[0][1]


def _get_chrome_executable_path():
    candidates = []
    for exe in ("google-chrome", "google-chrome-stable", "chromium", "chromium-browser", "chrome"):
        found = shutil.which(exe)
        if found:
            candidates.append(found)

    if os.name == "nt":
        for env_name in ("PROGRAMFILES", "PROGRAMFILES(X86)", "LOCALAPPDATA"):
            base = os.environ.get(env_name)
            if base:
                candidates.append(os.path.join(base, "Google", "Chrome", "Application", "chrome.exe"))

    for path in candidates:
        if path and os.path.exists(path):
            return path
    return None


def _get_chrome_major_version():
    chrome_path = _get_chrome_executable_path()
    if chrome_path and os.name == "nt":
        quoted_path = chrome_path.replace("'", "''")
        try:
            output = subprocess.check_output(
                [
                    "powershell",
                    "-NoProfile",
                    "-Command",
                    f"(Get-Item -LiteralPath '{quoted_path}').VersionInfo.ProductVersion",
                ],
                stderr=subprocess.STDOUT,
                text=True,
                timeout=5,
            )
            match = re.search(r"(\d+)\.", output or "")
            if match:
                return int(match.group(1))
        except (OSError, subprocess.SubprocessError, ValueError):
            # Continue through the executable-based version probes below.
            output = ""

    commands = []
    if chrome_path:
        commands.append([chrome_path, "--version"])
    for exe in ("google-chrome", "google-chrome-stable", "chromium", "chromium-browser", "chrome"):
        found = shutil.which(exe)
        if found:
            commands.append([found, "--version"])

    for cmd in commands:
        try:
            output = subprocess.check_output(cmd, stderr=subprocess.STDOUT, text=True, timeout=5)
        except (OSError, subprocess.SubprocessError, UnicodeError):
            continue
        match = re.search(r"(\d+)\.", output or "")
        if match:
            return int(match.group(1))
    return None


def _run_hourly_preflight(*, scheduled_itf=False, match_history_only=False):
    """Run the same data-refresh scripts the hourly workflow used to call separately."""
    timeout_seconds = int(os.getenv("WTARG_PREFLIGHT_TIMEOUT_SECONDS", "1500"))
    cloudflare_profiles = os.getenv("WTARG_ITF_PROFILES_ENABLED") == "true"
    for label, script_path in HOURLY_PREFLIGHT_SCRIPTS:
        if match_history_only and label not in {"ITF loader", "WTA loader"}:
            continue
        if label == "ITF player details updater" and (scheduled_itf or cloudflare_profiles):
            continue
        retry_wta_only = (
            label == "WTA loader" and not match_history_only and os.getenv("WTARG_WTA_HISTORY_MANAGED") == "1"
        )
        if retry_wta_only and not load_result_retries().get("wta"):
            continue
        environment = _subprocess_env()
        shared_draw_sizes = label == "draw sizes updater" and os.getenv("WTARG_DRAW_SIZES_FROM_CLOUDFLARE") == "true"
        logger.info("Importing Cloudflare draw sizes..." if shared_draw_sizes else f"Running {label} preflight...")
        if match_history_only and label == "WTA loader":
            environment["WTARG_WTA_MATCH_CALENDAR_SAVED"] = "1"
        if retry_wta_only:
            environment["WTARG_WTA_RESULTS_RETRY_ONLY"] = "1"
        draw_sizes = label == "draw sizes updater"
        script_timeout = min(timeout_seconds, 300) if draw_sizes else timeout_seconds
        if draw_sizes:
            environment["WTARG_DRAW_SIZE_LOOKUP_SECONDS"] = str(script_timeout * 7 // 10)
        existing_temps = set(Path(DATA_DIR).glob(".*.tmp")) if draw_sizes else set()
        try:
            subprocess.run(
                [sys.executable, script_path],
                check=True,
                env=environment,
                timeout=script_timeout,
            )
        except subprocess.TimeoutExpired as exc:
            if not draw_sizes:
                raise
            report_run_issue("draw-sizes", "refresh draw sizes", exc, severity="notice")
        finally:
            if draw_sizes:
                for path in set(Path(DATA_DIR).glob(".*.tmp")) - existing_temps:
                    path.unlink(missing_ok=True)
    if (not match_history_only and run_madrid_date().month in {4, 11}
            and os.getenv("WTARG_BJKC_SOURCE_ENABLED") != "true"):
        subprocess.run(
            [sys.executable, os.path.join(BASE_DIR, "populate_data", "bjkc_load_new.py"), "--seasonal"],
            check=True,
            env=_subprocess_env(),
            timeout=timeout_seconds,
        )


# ITF draw-fetch pacing — anti-bot recovery strategy.
# Sleep between requests, cooldown after the first burst (Incapsula often blocks
# right after the tournament-id resolution burst), and longer backoff if we keep
# getting empty draws back (likely a session-level block — driver is recreated).
ITF_INTER_DRAW_SLEEP_RANGE = (15.0, 30.0)
ITF_FIRST_BURST_COOLDOWN_SEC = 65
ITF_FIRST_BURST_MIN_JOBS = 6
ITF_CONSECUTIVE_EMPTY_BACKOFF_SEC = 35
ITF_CONSECUTIVE_EMPTY_THRESHOLD = 3
ITF_CONSECUTIVE_BLOCKED_BACKOFF_SEC = 35
ITF_CONSECUTIVE_BLOCKED_THRESHOLD = 3


ITF_BLOCKED_RESPONSES_FILE = os.path.join(DATA_DIR, "itf_blocked_responses.json")
EXCLUDED_ENTRY_LIST_TOURNAMENT_IDS = {"903", "905"}  # Roland Garros, US Open
# United Cup is served by the live team schedule, outside the legacy bracket cache.
EXCLUDED_DRAWS_TOURNAMENT_IDS = {"903", "904", "905", "2084"}
# Entry lists maintained manually by the project owner. These tournaments stay
# visible, but their cached player lists must not be replaced or merged with
# live WTA data during a refresh.
MANUAL_ENTRY_LIST_TOURNAMENT_IDS = {"1166"}  # Philadelphia 125


def _is_excluded_entry_list_tournament(t_key, t_info=None):
    """Return True when a tournament should be hidden from Schedule/Entry Lists."""
    key_text = str(t_key or "").lower()
    name_text = str((t_info or {}).get("name") or "").lower()
    if any(f"/tournaments/{tid}/" in key_text for tid in EXCLUDED_ENTRY_LIST_TOURNAMENT_IDS):
        return True
    return "roland garros" in name_text or "us open" in name_text


def _is_manual_entry_list_tournament(t_key):
    """Return True when an entry list is frozen and maintained in the cache."""
    key_text = str(t_key or "").lower()
    return any(f"/tournaments/{tid}/" in key_text for tid in MANUAL_ENTRY_LIST_TOURNAMENT_IDS)


def _is_excluded_draw_tournament(t_key, t_info=None):
    """Return True when a tournament should be hidden from Draws."""
    key_text = str(t_key or "").lower()
    name_text = str((t_info or {}).get("name") or "").lower()
    level_text = str((t_info or {}).get("level") or "").lower().replace(" ", "")
    if any(f"/tournaments/{tid}/" in key_text for tid in EXCLUDED_DRAWS_TOURNAMENT_IDS):
        return True
    return bool(
        "roland garros" in name_text
        or "wimbledon" in name_text
        or "us open" in name_text
        or "wta finals" in name_text
        or level_text in {"finals", "wtafinals"}
    )


def _canonicalize_player_names(players, source="", names_only=False):
    """Map player rows to canonical names, preferring their source ID.

    Entry Lists use ``names_only`` to retain canonical ID matching while
    presenting the explicitly configured public name without disambiguators.
    """
    changed = 0
    for player in players or []:
        if not isinstance(player, dict):
            continue
        raw_name = str(player.get("name") or "").strip()
        if not raw_name:
            continue
        player_id = str(
            player.get("player_id") or player.get("itf_id") or player.get("wta_id") or player.get("playerId") or ""
        ).strip()
        resolver = resolve_player_presentation_name if names_only else resolve_player_display_name
        mapped_name = resolver(source, player_id=player_id, name=raw_name)
        if mapped_name != raw_name:
            player["name"] = mapped_name
            changed += 1
    if changed:
        logger.info(f"[Alias] Canonicalized {changed} player names")
    return players


def _remove_duplicate_entry_players(players, tournament_key, tournament_name, *, worker_alerted=()):
    cleaned, duplicates = deduplicate_entry_list(players)
    if not duplicates:
        return cleaned

    cache_meta = get_cache_entry_meta(ENTRY_LISTS_CACHE_FILE, tournament_key)
    alerted_names = [
        " ".join(str(name or "").split())
        for name in cache_meta.get("duplicatePlayersAlerted", [])
        if str(name or "").strip()
    ]
    alerted_keys = {name.casefold() for name in alerted_names}
    alerted_keys.update(
        " ".join(row["name"].split()).casefold()
        for row in players if str(row.get("player_id")) in worker_alerted
    )
    new_duplicates = []
    for item in duplicates:
        player_name = " ".join(str(item.get("name") or "").split())
        player_key = player_name.casefold()
        if not player_key or player_key in alerted_keys:
            continue
        new_duplicates.append(item)
        alerted_names.append(player_name)
        alerted_keys.add(player_key)

    if new_duplicates:
        set_cache_entry_meta(
            ENTRY_LISTS_CACHE_FILE,
            tournament_key,
            duplicatePlayersAlerted=alerted_names,
        )
        details = ", ".join(
            f"{item['name']} ({item['kept_type']} / {item['removed_type']})" for item in new_duplicates
        )
        message = f"Duplicate players removed from {tournament_name} [{tournament_key}]: {details}"
        logger.warning(message)
        report_run_issue(
            "entry-list",
            "remove duplicate players",
            ValueError(message),
            severity="notice" if os.getenv("WTARG_CLOUDFLARE_PACING") == "1" else "degraded",
            context={"tournament_key": tournament_key, "duplicates": new_duplicates},
        )
    else:
        logger.debug(
            f"Removed {len(duplicates)} previously reported duplicate player row(s) from {tournament_name}"
        )
    return cleaned


def _normalize_schedule_text(text):
    """Normalize a schedule label/cell for robust duplicate detection."""
    raw = str(text or "")
    raw = re.sub(r"(?i)<br\s*/?>", "\n", raw)
    raw = raw.replace("</div>", "\n")
    raw = re.sub(r"<[^>]+>", "", raw)
    raw = html.unescape(raw)
    return re.sub(r"\s+", " ", raw).strip().lower()


def _schedule_cell_contains_label(cell_html, label):
    """Return True when a rendered schedule cell already contains a label."""
    normalized_label = _normalize_schedule_text(label)
    if not normalized_label:
        return False
    raw = str(cell_html or "")
    raw = re.sub(r"(?i)<br\s*/?>", "\n", raw)
    raw = raw.replace("</div>", "\n")
    raw = re.sub(r"<[^>]+>", "", raw)
    return any(_normalize_schedule_text(line) == normalized_label for line in raw.splitlines())


def _append_schedule_label(target_map, player_key, week_label, label, style="append_div"):
    """Append one schedule label with style, skipping duplicates per player/week."""
    if not player_key or not week_label or not label:
        return False
    weeks = target_map.setdefault(player_key, {})
    existing = weeks.get(week_label, "")
    label = html.escape(str(label), quote=True)
    if _schedule_cell_contains_label(existing, label):
        return False
    if not existing:
        weeks[week_label] = label
    elif style == "prepend_br":
        weeks[week_label] = f"{label}<br>{existing}"
    elif style == "append_br":
        weeks[week_label] = f"{existing}<br>{label}"
    else:
        weeks[week_label] = f'{existing}<div style="margin-top: 3px;">{label}</div>'
    return True


def _schedule_tournament_name(cache_key, tournament_name):
    """Return the Schedule label without a redundant qualifying descriptor."""
    name = str(tournament_name or "").strip()
    if str(cache_key or "").endswith("#qual"):
        name = re.sub(r"\s+Qualifying\s*$", "", name, flags=re.IGNORECASE)
    return compact_tournament_name(name)


def _canonical_draw_store_key(t_key):
    """Normalize draw cache keys so ITF keys are case-stable across runs."""
    key = str(t_key or "").strip()
    if not key:
        return ""
    if key.lower().startswith("w-itf-"):
        return key.lower()
    return key


def _itf_entry_has_arg(players):
    """Return True if an ITF acceptance list contains an ARG player."""
    for p in players or []:
        if str(p.get("country") or "").upper() == "ARG" and p.get("type") in {"MAIN", "QUAL", "ALT"}:
            return True
    return False


def _entry_list_proves_no_arg(players):
    """Return True only for a real, non-empty Entry List with no ARG players."""
    return bool(players) and not _itf_entry_has_arg(players)


def _published_draw_has_content(draw_data):
    """Return True once a parsed draw contains published players."""
    if not isinstance(draw_data, dict):
        return False
    return bool(draw_data.get("players"))


def _report_wta_draw_fetch_failure(t_key, t_info, requested_types, cached_draws, fresh_draws, today, error=None):
    """Report missing expected draws after the PDF and API fallbacks finish."""
    cached_draws = cached_draws if isinstance(cached_draws, dict) else {}
    fresh_draws = fresh_draws if isinstance(fresh_draws, dict) else {}
    main_draw_due = _wta_tournament_has_started(t_info.get("startDate"), today=today)
    missing_types = [
        draw_type
        for draw_type in requested_types
        if ((draw_type == "MDS" and main_draw_due) or _published_draw_has_content(cached_draws.get(draw_type)))
        and not _published_draw_has_content(fresh_draws.get(draw_type))
    ]
    if missing_types:
        report_run_issue(
            "wta-draws",
            "fetch published draw",
            error or RuntimeError(f"Expected published WTA draw unavailable: {', '.join(missing_types)}"),
            severity="degraded",
            context={"tournament_key": t_key, "draw_types": missing_types},
        )


def _keys_with_published_itf_draw(
    itf_draws_tournaments,
    cached_draws_store,
    prefetched_itf_draws,
    *,
    draw_code,
    draw_type,
):
    """Map a published ITF draw from raw and parsed caches to tournament keys."""
    keys_by_id = {}
    for tourneys in (itf_draws_tournaments or {}).values():
        for tournament_key, tournament_info in (tourneys or {}).items():
            tournament_id = str((tournament_info or {}).get("tournamentId") or "").strip()
            if not tournament_id:
                continue
            keys_by_id.setdefault(tournament_id, set()).add(_canonical_draw_store_key(tournament_key))

    published_id_loader = (
        tournament_ids_with_published_main_draw
        if draw_code == "M"
        else tournament_ids_with_published_qualifying_draw
    )
    published_ids = published_id_loader(keys_by_id)
    published_keys = {
        tournament_key for tournament_id in published_ids for tournament_key in keys_by_id.get(tournament_id, ())
    }

    for source in (cached_draws_store, prefetched_itf_draws):
        for tournament_key, entry in (source or {}).items():
            draws = entry.get("draws") if isinstance(entry, dict) else None
            if not isinstance(draws, dict):
                draws = entry if isinstance(entry, dict) else {}
            if _published_draw_has_content(draws.get(draw_type)):
                published_keys.add(_canonical_draw_store_key(tournament_key))
    return published_keys


def _itf_keys_with_published_main_draw(
    itf_draws_tournaments,
    cached_draws_store,
    prefetched_itf_draws,
):
    """Return entry-list keys whose main draw has been published."""
    return _keys_with_published_itf_draw(
        itf_draws_tournaments,
        cached_draws_store,
        prefetched_itf_draws,
        draw_code="M",
        draw_type="MDS",
    )


def _itf_keys_with_published_qualifying_draw(
    itf_draws_tournaments,
    cached_draws_store,
    prefetched_itf_draws,
):
    """Return entry-list keys whose qualifying draw has been published."""
    return _keys_with_published_itf_draw(
        itf_draws_tournaments,
        cached_draws_store,
        prefetched_itf_draws,
        draw_code="Q",
        draw_type="QS",
    )


def _itf_empty_draw_counts_toward_backoff(acceptance_players, cached_draw_entry):
    """Return True when an empty ITF draw is suspicious enough to count."""
    if _itf_entry_has_arg(acceptance_players):
        return True
    return _itf_cached_draw_arg_visibility(cached_draw_entry).get("has_arg_any", False)


def _itf_requested_draw_types(prev_draws):
    """Return incomplete draw types, for both WTA and ITF polling."""
    requested = []
    if not _draw_is_complete((prev_draws or {}).get("MDS")):
        requested.append("MDS")
    if not _draw_is_complete((prev_draws or {}).get("QS"), is_qualifying=True):
        requested.append("QS")
    return requested


def _itf_draw_types_label(draw_types):
    """Return a human-readable label for a draw-type list."""
    types = [t for t in (draw_types or []) if t in {"MDS", "QS"}]
    if types == ["MDS"]:
        return "main"
    if types == ["QS"]:
        return "qualifying"
    if set(types) == {"MDS", "QS"}:
        return "main and qualifying"
    if types:
        return " / ".join(types)
    return "main and qualifying"


def _itf_empty_draw_status(draw_types):
    """Return a compact status string for an empty draw fetch."""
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


def _itf_cached_draw_arg_visibility(draw_entry):
    """Return ARG visibility flags for a cached ITF draw entry."""
    draws = (draw_entry or {}).get("draws")
    if not isinstance(draws, dict):
        draws = {}
    has_arg_main = False
    has_arg_qual = False
    for dtype, draw_data in draws.items():
        if not isinstance(draw_data, dict):
            continue
        players = draw_data.get("players") or []
        has_arg = any(isinstance(p, dict) and str(p.get("country") or "").upper() == "ARG" for p in players)
        if dtype == "MDS" and has_arg:
            has_arg_main = True
        elif dtype == "QS" and has_arg:
            has_arg_qual = True
    return {
        "has_arg_main": has_arg_main,
        "has_arg_qual": has_arg_qual,
        "has_arg_any": has_arg_main or has_arg_qual,
    }


def _itf_draw_skip_reason(
    store_key,
    t_info,
    acceptance_players,
    cached_draw_entry,
    today,
    definitive_no_arg_draw=False,
):
    """Return the reason an ITF draw should be skipped, or None if it should be fetched."""
    start_date = str((t_info or {}).get("startDate") or "")[:10]
    end_date = str((t_info or {}).get("endDate") or "")[:10]
    try:
        start_dt = datetime.strptime(start_date, "%Y-%m-%d") if start_date else None
    except (TypeError, ValueError):
        start_dt = None
    try:
        end_dt = datetime.strptime(end_date, "%Y-%m-%d") if end_date else None
    except (TypeError, ValueError):
        end_dt = None

    prev_draws = (cached_draw_entry or {}).get("draws") or {}
    mds_complete = _draw_is_complete(prev_draws.get("MDS"))
    qs_complete = _draw_is_complete(prev_draws.get("QS"), is_qualifying=True)
    cached_visibility = _itf_cached_draw_arg_visibility(cached_draw_entry)

    # A completion marker is trustworthy only after the completed main draw has
    # reached draws_store_cache.json. Older loaders could mark the tournament as
    # complete immediately after updating the raw drawsheet, leaving Draws stale.
    if is_draw_completed(store_key) and mds_complete:
        return "tournament already completed"

    # A real Entry List with no ARG players makes the tournament irrelevant to
    # the Draws page. Do not poll either draw merely to track publication.
    if _entry_list_proves_no_arg(acceptance_players):
        return "published acceptance list contains no ARG players"

    # For next-week ITF events, only start draw polling on the Saturday/Sunday
    # immediately before the event, or once the tournament week itself begins.
    if start_dt:
        days_until_start = (start_dt.date() - today.date()).days
        if days_until_start > 2:
            return "next-week gating: wait until the weekend before the event"

    if cached_visibility["has_arg_any"]:
        if mds_complete and (qs_complete or "QS" not in prev_draws):
            return "cached ARG draws already complete"
        return None

    if definitive_no_arg_draw:
        return "published qualifying and main draws contain no ARG players"

    if _itf_entry_has_arg(acceptance_players):
        return None

    if end_dt and end_dt.date() < draw_results_window_start(today.date()):
        return "event already ended"

    if mds_complete and (qs_complete or "QS" not in prev_draws):
        return "cached draws already complete"

    return None


def _filter_itf_draws_for_website(draws_store):
    """Keep only ITF draws that actually contain ARG players, with allowed sides."""
    filtered = {}
    for store_key, entry in (draws_store or {}).items():
        if not isinstance(entry, dict):
            continue
        if not str(store_key).lower().startswith("w-itf-"):
            filtered[store_key] = entry
            continue

        vis = entry.get("arg_visibility")
        if not isinstance(vis, dict):
            vis = _itf_cached_draw_arg_visibility(entry)
        if not vis.get("has_arg_any"):
            continue

        draws = entry.get("draws")
        if not isinstance(draws, dict):
            continue

        visible_draws = {}
        if vis.get("has_arg_main"):
            for dtype in ("MDS", "QS"):
                if dtype in draws:
                    visible_draws[dtype] = draws[dtype]
        elif vis.get("has_arg_qual") and "QS" in draws:
            visible_draws["QS"] = draws["QS"]

        if not visible_draws:
            continue

        visible_entry = dict(entry)
        visible_entry["draws"] = visible_draws
        visible_entry["arg_visibility"] = vis
        filtered[store_key] = visible_entry
    return filtered


def _merge_draw_store_entry(existing, incoming):
    """Merge two draw cache entries, preferring non-empty incoming metadata and newer draw payloads."""
    if not isinstance(existing, dict):
        existing = {}
    if not isinstance(incoming, dict):
        incoming = {}
    if not existing:
        return dict(incoming)
    if not incoming:
        return dict(existing)

    merged = dict(existing)
    for field in ("name", "level", "week", "startDate", "endDate"):
        value = incoming.get(field)
        if value is not None and str(value).strip() != "":
            merged[field] = value

    existing_draws = existing.get("draws") if isinstance(existing.get("draws"), dict) else {}
    incoming_draws = incoming.get("draws") if isinstance(incoming.get("draws"), dict) else {}
    if existing_draws or incoming_draws:
        merged_draws = {}
        merged_draws.update(existing_draws)
        for dtype_code, new_draw in incoming_draws.items():
            old_draw = merged_draws.get(dtype_code)
            if (
                isinstance(old_draw, dict)
                and old_draw.get("players")
                and isinstance(new_draw, dict)
                and not new_draw.get("players")
            ):
                continue
            merged_draws[dtype_code] = new_draw
        merged["draws"] = merged_draws

    return merged


def _normalize_draws_store_keys(draws_store):
    """Collapse case-only ITF key duplicates into a single canonical cache key."""
    if not isinstance(draws_store, dict):
        return {}
    normalized = {}
    for raw_key, tdata in draws_store.items():
        canonical_key = _canonical_draw_store_key(raw_key)
        if not canonical_key:
            continue
        normalized[canonical_key] = _merge_draw_store_entry(normalized.get(canonical_key), tdata)
    return normalized


def _normalize_name_for_lookup(name):
    """Normalize names for cross-source lookups (case/accents/whitespace)."""
    if not name:
        return ""
    return " ".join(fix_encoding(str(name)).strip().upper().split())


def _map_to_display_name_upper(name):
    """Map aliases to display_name (from `player_aliases_wta_itf.json`) when possible."""
    if not name:
        return ""
    raw_upper = " ".join(str(name).strip().upper().split())
    if not raw_upper:
        return ""
    # Try raw first, then encoding/accents-normalised key (common in older datasets).
    alt_upper = _normalize_name_for_lookup(raw_upper)
    return NAME_LOOKUP.get(raw_upper) or NAME_LOOKUP.get(alt_upper) or raw_upper


def enrich_history_with_wta_ranks(cleaned_history, data_dir=None):
    """Add `_winnerRank` / `_loserRank` to cleaned history rows (empty if unknown)."""
    if not cleaned_history:
        return cleaned_history

    source_data_dir = os.fspath(data_dir or DATA_DIR)
    aliases_file = os.path.join(source_data_dir, "player_aliases_wta_itf.json")

    # Optional: map ITF-side names to WTA-side names (to resolve rankings even when
    # the match dataset uses ITF spelling while rankings CSV uses WTA spelling).
    aliases_lookup = {}
    itf_id_to_wta_id = {}
    if os.path.exists(aliases_file):
        try:
            with open(aliases_file, encoding="utf-8-sig") as f:
                items = json.load(f)
            if not isinstance(items, list):
                items = []
        except (OSError, UnicodeError, json.JSONDecodeError, TypeError, ValueError):
            items = []
        for it in items:
            if not isinstance(it, dict):
                continue
            itf_name = repair_name_text(it.get("itf_name")).strip()
            # New format: {display_name,wta_id,wta_name,itf_id,itf_name,bjkc_name}
            itf_id = (it.get("itf_id") or "").strip()
            wta_id = (it.get("wta_id") or "").strip()
            wta_name = repair_name_text(it.get("wta_name")).strip()
            display_name = repair_name_text(it.get("display_name")).strip()
            if itf_id and wta_id and itf_id not in itf_id_to_wta_id:
                itf_id_to_wta_id[itf_id] = wta_id
            cand_norms = []
            for n in [wta_name, display_name]:
                n = str(n or "").strip()
                if not n:
                    continue
                n_norm = _normalize_name_for_lookup(n)
                if n_norm and n_norm not in cand_norms:
                    cand_norms.append(n_norm)
                disp_norm = _normalize_name_for_lookup(_map_to_display_name_upper(n))
                if disp_norm and disp_norm not in cand_norms:
                    cand_norms.append(disp_norm)
            if not itf_name or not cand_norms:
                continue
            # Allow lookups by raw ITF name or by our display-mapped key.
            for k in {
                _normalize_name_for_lookup(itf_name),
                _normalize_name_for_lookup(_map_to_display_name_upper(itf_name)),
            }:
                if not k:
                    continue
                if k not in aliases_lookup:
                    aliases_lookup[k] = []
                for cn in cand_norms:
                    if cn not in aliases_lookup[k]:
                        aliases_lookup[k].append(cn)

    csv_by_week = _load_wta_csv(source_data_dir) or {}
    accepted_weeks = set(accepted_ranking_dates(csv_by_week, new_york_now(), load_ranking_status(source_data_dir)))

    def _is_itf_id(value):
        s = str(value or "").strip()
        if not s.isdigit():
            return False
        return len(s) >= 9 or s.startswith("800")

    def _index_variants(name):
        """Generate additional lookup keys for common WTA naming variants (e.g., married-name hyphens)."""
        if not name:
            return []
        base_upper = " ".join(str(name).strip().upper().split())
        if not base_upper:
            return []
        out = []
        for cand in [base_upper, base_upper.replace("-", " ")]:
            norm = _normalize_name_for_lookup(cand)
            if norm and norm not in out:
                out.append(norm)
        parts = base_upper.split()
        if len(parts) >= 2 and any("-" in p for p in parts[1:]):
            stripped = parts[:]
            for i in range(1, len(stripped)):
                if "-" in stripped[i]:
                    stripped[i] = stripped[i].split("-")[0]
            norm = _normalize_name_for_lookup(" ".join(stripped))
            if norm and norm not in out:
                out.append(norm)
        return out

    def week_index(week_date):
        idx_by_name = {}
        idx_by_id = {}
        for p in csv_by_week.get(week_date) or []:
            r = p.get("Rank", "")
            if r is None or r == "":
                continue
            raw = p.get("OfficialPlayer") or p.get("Player", "")
            rank_str = str(r)
            pid = str(p.get("Id") or "").strip()
            if pid:
                idx_by_id[pid] = rank_str
            for key_name in [raw, _map_to_display_name_upper(raw)]:
                for k in _index_variants(key_name):
                    idx_by_name[k] = rank_str
        return idx_by_name, idx_by_id

    def resolve_rank(name_raw, idx):
        """Resolve a ranking for a raw name using direct and alias-based lookups."""
        if not name_raw:
            return ""
        raw_norm = _normalize_name_for_lookup(name_raw)
        disp_norm = _normalize_name_for_lookup(_map_to_display_name_upper(name_raw))
        rank = idx.get(disp_norm) or idx.get(raw_norm) or ""
        if rank:
            return rank
        # Alias-based lookup: try ITF name -> WTA name candidates.
        for k in (disp_norm, raw_norm):
            if not k:
                continue
            for cand in aliases_lookup.get(k) or []:
                rank = idx.get(cand) or ""
                if rank:
                    return rank
        return ""

    def resolve_rank_by_ids(name_raw, player_id_raw, idx_by_name, idx_by_id):
        """Resolve rank preferring WTA id lookups (direct or ITF-id->WTA-id via aliases JSON)."""
        pid = str(player_id_raw or "").strip()
        wta_id = ""
        if pid.isdigit():
            wta_id = itf_id_to_wta_id.get(pid, "") if _is_itf_id(pid) else pid
        if wta_id:
            rank = idx_by_id.get(wta_id) or ""
            if rank:
                return rank
        return resolve_rank(name_raw, idx_by_name)

    history_rows_by_week = {}
    for row in cleaned_history:
        row["_winnerRank"] = ""
        row["_loserRank"] = ""
        week_date = get_previous_monday(row.get("DATE", ""))
        if week_date not in accepted_weeks:
            continue
        history_rows_by_week.setdefault(week_date, []).append(row)

    # Process each week as one batch so its name/id indexes are released before
    # the next week instead of retaining an index for the entire archive.
    for week_date, week_rows in history_rows_by_week.items():
        idx_by_name, idx_by_id = week_index(week_date)
        for row in week_rows:
            row["_winnerRank"] = resolve_rank_by_ids(
                row.get("_winnerName", ""), row.get("_winnerId", ""), idx_by_name, idx_by_id
            )
            row["_loserRank"] = resolve_rank_by_ids(
                row.get("_loserName", ""), row.get("_loserId", ""), idx_by_name, idx_by_id
            )

    return cleaned_history


def create_driver():
    if uc is not None and os.getenv("USE_UNDETECTED_CHROME", "1").strip().lower() not in {"0", "false", "no"}:
        try:
            chrome_options = uc.ChromeOptions()
            enable_itf_browser_audit(chrome_options)
            chrome_options.add_argument("--no-sandbox")
            chrome_options.add_argument("--disable-dev-shm-usage")
            chrome_options.add_argument("--disable-gpu")
            chrome_options.add_argument("window-size=1920,1080")
            version_main = _get_chrome_major_version()
            chrome_exe = _get_chrome_executable_path()
            kwargs = {"options": chrome_options, "headless": True}
            if version_main:
                kwargs["version_main"] = version_main
            if chrome_exe:
                kwargs["browser_executable_path"] = chrome_exe
            driver = uc.Chrome(**kwargs)
            logger.debug("Using undetected Chrome driver.")
        except Exception as e:
            logger.warning(f"Warning creating undetected Chrome driver, falling back to Selenium: {e}")
            driver = None
    else:
        driver = None

    if driver is None:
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
        chrome_options.add_experimental_option(
            "prefs",
            {
                "plugins.always_open_pdf_externally": True,
                "download.prompt_for_download": False,
                "download.directory_upgrade": True,
                "safebrowsing.enabled": True,
            },
        )
        chromedriver_path = _find_local_chromedriver()
        if chromedriver_path:
            driver = webdriver.Chrome(service=Service(chromedriver_path), options=chrome_options)
        else:
            driver = webdriver.Chrome(service=Service(ChromeDriverManager().install()), options=chrome_options)
    driver.set_page_load_timeout(60)
    driver.set_script_timeout(30)
    # Selenium's async-script timeout only covers the browser-side JS.
    # The HTTP transport to ChromeDriver can still hang longer, so cap it too.
    if hasattr(driver, "command_executor") and hasattr(driver.command_executor, "client_config"):
        driver.command_executor.client_config.timeout = 20
    return audit_itf_browser(driver)


def _quit_driver(driver, operation="quit browser"):
    if driver is None:
        return
    try:
        driver.quit()
    except Exception as exc:
        report_run_issue("browser", operation, exc, severity="degraded")


def build_all_tournament_groups(driver, *, itf_only=False):
    """Merge WTA tournament groups with ITF calendar and save snapshot."""
    tournament_groups = {} if itf_only else build_tournament_groups()
    monday_map = generate_dynamic_monday_map(num_weeks=4)
    itf_monday_map = generate_dynamic_monday_map(num_weeks=3)

    # Add the current week's Monday only on Monday, dropping the last future
    # week to keep the total at 4.
    today = madrid_now()
    current_monday = today - timedelta(days=today.weekday())
    current_monday_str = current_monday.strftime("%Y-%m-%d")
    current_monday_label = format_week_label(current_monday)
    next_monday_str = (current_monday + timedelta(days=7)).strftime("%Y-%m-%d")
    itf_items = get_dynamic_itf_calendar(driver, num_weeks=3)
    has_current_wta = bool(tournament_groups.get(current_monday_label))
    has_current_itf = any(
        current_monday_str <= str(item.get("startDate") or "")[:10] < next_monday_str for item in itf_items
    )
    if today.weekday() == 0 and (has_current_wta or has_current_itf):
        m_keys = list(monday_map)
        monday_map = {k: monday_map[k] for k in m_keys[:-1]}
        monday_map = {current_monday_str: current_monday_label, **monday_map}
        itf_keys = list(itf_monday_map)
        itf_monday_map = {k: itf_monday_map[k] for k in itf_keys[:-1]}
        itf_monday_map = {current_monday_str: current_monday_label, **itf_monday_map}

    for label in monday_map.values():
        if label not in tournament_groups:
            tournament_groups[label] = {}

    for item in itf_items:
        t_name = item["tournamentName"]
        if "cancel" in t_name.lower():
            continue
        s_date = pd.to_datetime(item["startDate"])
        monday_date = (s_date - timedelta(days=s_date.weekday())).strftime("%Y-%m-%d")
        if monday_date in itf_monday_map:
            week_label = itf_monday_map[monday_date]
            tournament_groups[week_label][item["tournamentKey"].lower()] = {
                "name": t_name,
                "level": get_itf_level(t_name),
                "surface": item.get("surfaceDesc") or item.get("surface") or "",
                "country": item.get("hostNationCode") or item.get("hostNation") or item.get("countryCode") or "",
                "startDate": item["startDate"],
                "endDate": item.get("endDate", None),
            }

    if itf_only:
        return tournament_groups, monday_map

    tournament_snapshot: dict[str, TournamentSnapshotRecord] = {}
    for week, tourneys in tournament_groups.items():
        for key, info in tourneys.items():
            if "cancel" in info.get("name", "").lower():
                continue
            normalized_key = normalize_tournament_snapshot_key(key)
            tournament_snapshot[normalized_key] = normalize_tournament_snapshot_record(
                {
                    "name": info.get("name", key),
                    "level": info.get("level", ""),
                    "surface": info.get("surface", ""),
                    "country": info.get("country", ""),
                    "startDate": info.get("startDate"),
                    "endDate": info.get("endDate"),
                    "week": week,
                }
            )
    save_json_file(
        TOURNAMENT_SNAPSHOT_FILE,
        compress_tournament_snapshot(tournament_snapshot),
        formatter=dumps_tournament_snapshot,
    )

    return tournament_groups, monday_map


def fetch_ranking_data_status():
    """Fetch WTA rankings and return their freshness status."""
    eastern_now = new_york_now()
    ranking_monday = effective_wta_ranking_date(eastern_now, load_ranking_status(DATA_DIR)).isoformat()

    _, wta_status = get_wta_rankings_cached(ranking_monday, nationality=None, with_status=True)
    return {
        "generatedAt": utc_now_iso(),
        "sources": {
            "wtaRankings": wta_status,
        },
    }


def log_data_status_warnings(data_status):
    """Print operator-only freshness warnings without exposing them in the site."""
    sources = (data_status or {}).get("sources")
    if not isinstance(sources, dict):
        return
    for source_status in sources.values():
        if not isinstance(source_status, dict):
            continue
        source = source_status.get("source") or "Data"
        status = source_status.get("status")
        requested = source_status.get("requestedDate")
        effective = source_status.get("effectiveDate")
        if status == "error":
            logger.warning(f"Data status warning: {source} unavailable for {requested or 'requested date'}.")
        elif source_status.get("stale"):
            if requested and effective and requested != effective:
                logger.warning(f"Data status warning: {source} using {effective} instead of {requested}.")
            else:
                logger.warning(f"Data status warning: {source} using cached data.")


def _itf_acceptance_list_available(start_date_str, today):
    """Return True if the ITF acceptance list should be available yet.

    Entry lists for a given week are published on the Friday that is 3 weeks
    before the tournament's start Monday (Mon - 17 days = Friday 3 weeks prior).
    """
    if not start_date_str:
        return True
    try:
        start_dt = datetime.strptime(start_date_str[:10], "%Y-%m-%d")
    except ValueError:
        return True
    week_monday = start_dt - timedelta(days=start_dt.weekday())
    threshold_friday = week_monday - timedelta(days=17)
    return today.date() >= threshold_friday.date()


def _acceptance_fingerprint(players):
    """Stable fingerprint of a player list used to detect acceptance-list changes."""
    if not players:
        return ""
    key_fields = sorted(
        (str(p.get("player_id") or ""), p.get("name", ""), p.get("type", ""), p.get("pos_num", 9999))
        for p in players
    )
    return json.dumps(key_fields, ensure_ascii=False)


def _load_acceptance_state():
    """Load per-tournament acceptance polling and lifecycle state from disk."""
    if not os.path.exists(ITF_ACCEPTANCE_STATE_FILE):
        return {}
    try:
        with open(ITF_ACCEPTANCE_STATE_FILE, encoding="utf-8") as f:
            data = json.load(f)
        return data if isinstance(data, dict) else {}
    except (OSError, UnicodeError, json.JSONDecodeError, TypeError, ValueError):
        return {}


def _save_acceptance_state(state):
    """Persist per-tournament acceptance-check state to disk."""
    try:
        save_json_file(ITF_ACCEPTANCE_STATE_FILE, state)
    except Exception as e:
        logger.warning(f"Warning: could not save ITF acceptance state: {e}")


def _record_entry_draw_availability(
    itf_draws_tournaments,
    draws_store,
    entry_cache,
    prefetched_itf_draws=None,
    *,
    observed_date=None,
):
    """Persist draw publication milestones that close entry-list polling."""
    state = _load_acceptance_state()
    changed = False
    date_text = str(observed_date or madrid_today().isoformat())
    milestones = (
        (_itf_keys_with_published_qualifying_draw, "qualifying_draw_available_date"),
        (_itf_keys_with_published_main_draw, "main_draw_available_date"),
    )
    for published_keys, field in milestones:
        for key in published_keys(itf_draws_tournaments, draws_store, prefetched_itf_draws):
            if key.startswith("w-itf-") and _entry_list_proves_no_arg(entry_cache.get(key)):
                continue
            entry = state.setdefault(key, {})
            if not entry.get(field):
                entry[field] = date_text
                changed = True
    if changed:
        _save_acceptance_state(state)
    return state


def _promote_wta_entries_for_draws(key, previous, current, draws, withdrawal_state, published_date):
    if _is_manual_entry_list_tournament(key):
        return current
    if not (draws.get("QS") or {}).get("players"):
        return current
    history = withdrawal_state.setdefault(key, {"withdrawals": [], "last_seen": {}})
    updated = current
    if not (draws.get("MDS") or {}).get("players"):
        updated = promote_wta_qualifying_entries(previous, current, draws["QS"], history, published_date)
    remove_wta_draw_absences(history, published_date)
    return updated


def process_tournaments(
    driver,
    tournament_groups,
    monday_map,
    entry_cache,
    force_itf_acceptance=False,
    qualifying_draw_available_keys=None,
    main_draw_available_keys=None,
    itf_main_draw_available_keys=None,
    fresh_itf_entry_lists=None,
    wta_draws=None,
    scheduled_itf_entry_hour=None,
    use_saved_itf_entries=False,
):
    """Refresh WTA and ITF entry lists, seeds, and withdrawal state."""
    tournament_store = {}
    ranking_cache = {}
    opening_rankings = {}

    _utc_now = utc_now()
    _now = _utc_now.astimezone(MADRID)
    today_str = _now.strftime("%Y-%m-%d")
    _past_noon_spain = _now.hour >= 12
    cloudflare_collection = os.getenv("WTARG_CLOUDFLARE_PACING") == "1"
    worker_entries = (
        read_cloudflare_itf_entries(_utc_now)
        if cloudflare_collection and os.getenv("WTARG_ITF_ENTRIES_MANAGED") == "1"
        else None
    )
    if fresh_itf_entry_lists is not None:
        # A draw can open after the acceptance list closes. Keep the provider's original ratings
        # available for first-time lookups even when the site no longer displays the list.
        for key, (fetched_at, model) in (worker_entries or {}).items():
            fresh_itf_entry_lists[key] = {**model, "fetched_at": fetched_at.astimezone(MADRID).date().isoformat()}
    worker_wta_entries = (
        read_cloudflare_wta_entries(_utc_now)
        if os.getenv("WTARG_SHARED_WTA_ENTRIES_ONLY") == "1" and scheduled_itf_entry_hour is None
        else None
    )
    itf_poll_slot = None
    if scheduled_itf_entry_hour is not None:
        itf_poll_slot = f"{today_str}T{scheduled_itf_entry_hour:02d}:00"
    elif cloudflare_collection and _now.hour >= 6 and not use_saved_itf_entries:
        # A later run can fill a missed final morning check once that day.
        slot_hour = min(_now.hour // 2 * 2, 10)
        itf_poll_slot = f"{today_str}T{slot_hour:02d}:00"
    current_monday_str = (_now - timedelta(days=_now.weekday())).strftime("%Y-%m-%d")
    acceptance_state = _load_acceptance_state()
    acceptance_state_dirty = False
    withdrawal_state = load_withdrawals(ENTRY_WITHDRAWALS_FILE)
    previous_withdrawal_state = copy.deepcopy(withdrawal_state)
    qualifying_draw_available_keys = {
        _canonical_draw_store_key(key) for key in (qualifying_draw_available_keys or set())
    }
    supplied_main_draw_keys = set(main_draw_available_keys or ())
    supplied_main_draw_keys.update(itf_main_draw_available_keys or ())
    main_draw_available_keys = {_canonical_draw_store_key(key) for key in supplied_main_draw_keys}
    if force_itf_acceptance:
        logger.info("Forcing refresh of all open ITF acceptance lists.")

    def _apply_argless_itf_entry_policy(store_key, players, week_monday):
        nonlocal acceptance_state_dirty
        if not _entry_list_proves_no_arg(players):
            return
        state_entry = acceptance_state.setdefault(_canonical_draw_store_key(store_key), {})
        # Draw publication must never control a confirmed no-ARG list.
        for field in ("qualifying_draw_available_date", "main_draw_available_date"):
            if state_entry.pop(field, None):
                acceptance_state_dirty = True
        if week_monday > current_monday_str:
            return
        if not state_entry.get("argless_entry_list_removed_date"):
            state_entry["argless_entry_list_removed_date"] = today_str
            acceptance_state_dirty = True

    mondays = sorted(monday_map.keys())
    total_weeks = len(mondays) or 4

    for i, week_monday in enumerate(mondays, start=1):
        logger.debug(f"Processing Tournaments ({i}/{total_weeks})")
        week = monday_map.get(week_monday)
        if not week:
            continue
        tourneys = tournament_groups.get(week, {})
        md_date = get_monday_offset(week_monday, 4)
        q_date = get_monday_offset(week_monday, 3)

        today_date = _now.date()
        md_datetime = datetime.strptime(md_date, "%Y-%m-%d").date()
        q_datetime = datetime.strptime(q_date, "%Y-%m-%d").date()

        if md_datetime > today_date:
            md_date = (today_date - timedelta(days=today_date.weekday())).strftime("%Y-%m-%d")
        if q_datetime > today_date:
            q_date = (today_date - timedelta(days=today_date.weekday())).strftime("%Y-%m-%d")

        # WTA tournaments
        for key, t_info in list(tourneys.items()):
            t_name = t_info["name"]
            if key.startswith("http"):
                if _is_excluded_entry_list_tournament(key, t_info):
                    continue
                store_key = _canonical_draw_store_key(key)
                cached_players = entry_cache.get(key, [])
                if not isinstance(cached_players, list):
                    cached_players = []
                state_entry = acceptance_state.get(store_key, {}) or {}
                qualifying_draw_available = bool(state_entry.get("qualifying_draw_available_date"))
                main_draw_available = bool(state_entry.get("main_draw_available_date"))
                if not qualifying_draw_available and store_key in qualifying_draw_available_keys:
                    state_entry = acceptance_state.setdefault(store_key, {})
                    state_entry["qualifying_draw_available_date"] = today_str
                    acceptance_state_dirty = True
                    qualifying_draw_available = True
                if not main_draw_available and store_key in main_draw_available_keys:
                    state_entry = acceptance_state.setdefault(store_key, {})
                    state_entry["main_draw_available_date"] = today_str
                    acceptance_state_dirty = True
                    main_draw_available = True
                is_manual_entry = _is_manual_entry_list_tournament(key)
                published_draws = ((wta_draws or {}).get(store_key) or {}).get("draws") or {}

                entry_refresh_closed = qualifying_draw_available or main_draw_available
                observation = {}
                if is_manual_entry or entry_refresh_closed:
                    if entry_refresh_closed:
                        draw_name = "main" if main_draw_available else "qualifying"
                        logger.debug(f"  WTA {draw_name} draw published, entry list closed: {t_name}")
                    t_list = copy.deepcopy(cached_players)
                    t_list = _promote_wta_entries_for_draws(
                        key, cached_players, t_list, published_draws, withdrawal_state,
                        state_entry.get("qualifying_draw_available_date") or today_str,
                    )
                else:
                    observed_date = today_str
                    entry_rank_date = t_info.get("entryRankDate")
                    if entry_rank_date:
                        if entry_rank_date not in opening_rankings:
                            ranks, status = get_wta_rankings_cached(entry_rank_date, with_status=True)
                            opening_rankings[entry_rank_date] = (
                                ranks if status.get("effectiveDate") == entry_rank_date else []
                            )
                        md_rankings = qual_rankings = opening_rankings[entry_rank_date]
                    else:
                        for rank_date in (md_date, q_date):
                            if rank_date not in ranking_cache:
                                ranking_cache[rank_date] = get_wta_rankings_cached(rank_date, nationality=None)
                        md_rankings, qual_rankings = ranking_cache[md_date], ranking_cache[q_date]
                    if worker_wta_entries is None:
                        t_list = scrape_tournament_players(
                            key, md_rankings, qual_rankings, cached_players, observation=observation,
                        )
                    else:
                        fetched_at, models = worker_wta_entries
                        version = fetched_at.isoformat() if fetched_at else ""
                        last_version = state_entry.get("last_worker_fetch") or ""
                        t_list = []
                        if fetched_at and version >= last_version:
                            observed_date = madrid_today(fetched_at).isoformat()
                            t_list = import_cloudflare_wta_entries(
                                key, week_monday, models, md_rankings, qual_rankings, cached_players,
                                observation=observation, entry_rank_date=entry_rank_date,
                            )
                            if observation.get("complete_sections") and version > last_version:
                                acceptance_state.setdefault(store_key, {})["last_worker_fetch"] = version
                                acceptance_state_dirty = True
                    t_list = _promote_wta_entries_for_draws(
                        key, cached_players, t_list, published_draws, withdrawal_state,
                        state_entry.get("qualifying_draw_available_date") or today_str,
                    )
                    record_wta_withdrawals(
                        withdrawal_state, key, cached_players, t_list, observation, observed_date,
                        qualifying_draw_date=(
                            state_entry.get("qualifying_draw_available_date")
                            or (today_str if (published_draws.get("QS") or {}).get("players") else None)
                        ),
                    )
                    complete_sections = set(observation.get("complete_sections", []))
                    t_list = [p for p in t_list if p.get("type") in complete_sections]
                    t_list = merge_entry_list(cached_players, t_list)
                    t_list = _promote_wta_entries_for_draws(
                        key, cached_players, t_list, published_draws, withdrawal_state,
                        state_entry.get("qualifying_draw_available_date") or today_str,
                    )
                if not is_manual_entry:
                    _canonicalize_player_names(t_list, source="wta", names_only=True)
                t_list = _remove_duplicate_entry_players(
                    t_list, key, t_name, worker_alerted=observation.get("duplicate_alerted", ()),
                )
                entry_cache[key] = t_list
                tournament_store[key] = t_list

                # Compute seeds for WTA tournaments based on level and draw size.
                # Grand Slams: 32 seeds for main draw and qualifying independently.
                # Other WTA: seed count by main draw player count.
                _level = t_info.get("level", "")
                _is_gs = "grand slam" in _level.lower()
                _main_players = [_p for _p in t_list if _p.get("type") == "MAIN"]
                _qual_players = [_p for _p in t_list if _p.get("type") == "QUAL"]
                _main_count = len(_main_players)
                if _is_gs or _main_count > 70:
                    _num_seeds = 32
                elif _main_count >= 40:
                    _num_seeds = 16
                elif _main_count >= 18:
                    _num_seeds = 8
                else:
                    _num_seeds = 4
                _seed_date = (datetime.strptime(week_monday, "%Y-%m-%d") - timedelta(days=7)).strftime("%Y-%m-%d")
                if _seed_date > current_monday_str:
                    _seed_date = current_monday_str
                if _seed_date not in ranking_cache:
                    ranking_cache[_seed_date] = get_wta_rankings_cached(_seed_date, nationality=None)
                _name_to_rank = {}
                for _sp in ranking_cache.get(_seed_date, []):
                    _sname = _map_to_display_name_upper(_sp.get("Player", ""))
                    _srank = _sp.get("Rank")
                    if _sname and _srank is not None:
                        _name_to_rank[_sname] = int(_srank)
                for _p in t_list:
                    _pname_up = _map_to_display_name_upper(_p["name"])
                    _r = _name_to_rank.get(_pname_up)
                    _p["seed_rank"] = _r if _r is not None else ""

                def _build_seed_map(player_list, n):
                    candidates = []
                    for _p in player_list:
                        _r = _p.get("seed_rank")
                        if isinstance(_r, int):
                            candidates.append((_r, _p["name"]))
                    candidates.sort()
                    return {name: i + 1 for i, (_, name) in enumerate(candidates[:n])}

                _main_seed_map = _build_seed_map(_main_players, _num_seeds)
                for _p in t_list:
                    if _p.get("type") == "MAIN":
                        _sv = _main_seed_map.get(_p["name"])
                        _p["seed"] = _sv if _sv is not None else ""
                if _is_gs and _qual_players:
                    _qual_seed_map = _build_seed_map(_qual_players, 32)
                    for _p in t_list:
                        if _p.get("type") == "QUAL":
                            _sv = _qual_seed_map.get(_p["name"])
                            _p["seed"] = _sv if _sv is not None else ""

        # ITF tournaments
        for key, t_info in list(tourneys.items()):
            t_name = t_info["name"]
            if "cancel" in t_name.lower():
                continue
            if not key.startswith("http"):
                cached_players = entry_cache.get(key, [])
                if not isinstance(cached_players, list):
                    cached_players = []

                store_key = _canonical_draw_store_key(key)
                cached_list_has_no_arg = _entry_list_proves_no_arg(cached_players)
                argless_entry_closed = cached_list_has_no_arg and week_monday <= current_monday_str
                state_entry = acceptance_state.get(store_key, {}) or {}
                qualifying_draw_available = (
                    bool(state_entry.get("qualifying_draw_available_date")) and not cached_list_has_no_arg
                )
                main_draw_available = bool(state_entry.get("main_draw_available_date")) and not cached_list_has_no_arg
                if (
                    not cached_list_has_no_arg
                    and not qualifying_draw_available
                    and store_key in qualifying_draw_available_keys
                ):
                    state_entry = acceptance_state.setdefault(store_key, {})
                    state_entry["qualifying_draw_available_date"] = today_str
                    acceptance_state_dirty = True
                    qualifying_draw_available = True
                if not cached_list_has_no_arg and not main_draw_available and store_key in main_draw_available_keys:
                    state_entry = acceptance_state.setdefault(store_key, {})
                    state_entry["main_draw_available_date"] = today_str
                    acceptance_state_dirty = True
                    main_draw_available = True
                fetched_today = state_entry.get("last_fetched_date") == today_str
                midday_already_fetched = state_entry.get("last_fetched_midday_date") == today_str
                start_date_str = t_info.get("startDate", "")
                list_available = _itf_acceptance_list_available(start_date_str, _now)
                deadline = withdrawal_deadline(start_date_str)
                withdrawals_need_refresh = (
                    deadline is not None and today_str >= deadline.isoformat()
                    and withdrawal_state.get(key, {}).get("last_checked_date") != today_str
                )
                worker_model = None
                observed_date = today_str
                worker_withdrawals = None
                if worker_entries is not None:
                    poll_due = False
                    if observation := worker_entries.get(store_key):
                        fetched_at, worker_model = observation
                        worker_day = fetched_at.astimezone(MADRID).date().isoformat()
                        version = fetched_at.isoformat()
                        last_version = state_entry.get("last_worker_fetch") or ""
                        if force_itf_acceptance:
                            poll_due = worker_day == today_str and version >= last_version
                        else:
                            last_day = state_entry.get("last_fetched_date") or ""
                            poll_due = worker_day >= last_day and version > last_version
                        if poll_due and list_available:
                            # A published draw freezes the roster, but already observed withdrawals still count.
                            observed_date = worker_day
                            worker_withdrawals = worker_model["withdrawals"]
                            state_entry = acceptance_state.setdefault(store_key, {})
                            seed_alerted = worker_model.get("seed_alerted")
                            if seed_alerted and seed_alerted != state_entry.get("seed_alerted"):
                                state_entry["seed_alerted"] = seed_alerted
                                acceptance_state_dirty = True
                            if version != last_version:
                                state_entry["last_worker_fetch"] = version
                                acceptance_state_dirty = True
                elif use_saved_itf_entries:
                    poll_due = False
                elif cloudflare_collection or scheduled_itf_entry_hour is not None:
                    last_poll_slot = state_entry.get("last_cloudflare_poll_slot") or ""
                    poll_due = (
                        itf_poll_slot is not None and last_poll_slot < itf_poll_slot
                    )
                else:
                    poll_due = withdrawals_need_refresh or not fetched_today or (
                        _past_noon_spain and not midday_already_fetched
                    )
                fresh_players = []
                itf_entries = []
                roster_changed = False

                if main_draw_available:
                    # The published main draw is the final roster boundary.
                    # Never fetch this tournament's acceptance list again.
                    logger.debug(f"  ITF main draw published, acceptance list closed: {t_name}")
                    tourney_players_list = list(cached_players)
                elif qualifying_draw_available:
                    # Qualifying publication freezes the acceptance list. Keep
                    # showing the last cached list until the main draw replaces it.
                    logger.debug(f"  ITF qualifying draw published, acceptance list closed: {t_name}")
                    tourney_players_list = list(cached_players)
                elif argless_entry_closed:
                    tourney_players_list = list(cached_players)
                elif not poll_due and (worker_entries is not None or not force_itf_acceptance):
                    logger.debug(f"  Using saved ITF acceptance list outside its next polling window: {t_name}")
                    tourney_players_list = list(cached_players)
                elif not list_available:
                    # Entry list not published yet (before Friday 3 weeks prior)
                    tourney_players_list = list(cached_players)
                else:
                    if worker_model is not None:
                        profile_urls = {
                            p.get("player_id"): p["profile_url"] for p in cached_players if p.get("profile_url")
                        }
                        for player in worker_model["players"]:
                            if player.get("type") in worker_model["sections"]:
                                accepted = dict(player)
                                if profile_url := profile_urls.get(player.get("player_id")):
                                    accepted["profile_url"] = profile_url
                                fresh_players.append(accepted)
                    else:
                        itf_entries = get_itf_players(key, driver, has_saved_list=bool(cached_players))
                        try:
                            fresh_players = parse_itf_entry_list(itf_entries)
                        except (AttributeError, KeyError, TypeError, ValueError) as exc:
                            logger.error(f"Error parsing ITF acceptance list for {key}: {exc}")
                            itf_entries = []
                    if fresh_players and fresh_itf_entry_lists is not None and worker_model is None:
                        fresh_itf_entry_lists[key] = copy.deepcopy(fresh_players)
                    # Record attempts so each daily polling window runs once, even without changes.
                    state_entry = acceptance_state.setdefault(store_key, {})
                    if (
                        worker_model is None and itf_poll_slot
                        and state_entry.get("last_cloudflare_poll_slot") != itf_poll_slot
                    ):
                        state_entry["last_cloudflare_poll_slot"] = itf_poll_slot
                        acceptance_state_dirty = True
                    if state_entry.get("last_fetched_date") != observed_date:
                        state_entry["last_fetched_date"] = observed_date
                        acceptance_state_dirty = True
                    if (
                        worker_model is None and _past_noon_spain
                        and state_entry.get("last_fetched_midday_date") != today_str
                    ):
                        state_entry["last_fetched_midday_date"] = today_str
                        acceptance_state_dirty = True
                    if fresh_players:
                        cached_fp = _acceptance_fingerprint(cached_players)
                        fresh_fp = _acceptance_fingerprint(fresh_players)
                        roster_changed = cached_fp != fresh_fp
                        if roster_changed:
                            logger.info(f"  ITF acceptance list updated for: {t_name}")
                            state_entry["last_changed_date"] = today_str
                            acceptance_state_dirty = True
                        else:
                            logger.debug(f"  No changes in ITF acceptance list yet for: {t_name}")
                    else:
                        logger.warning(f"  Using cached ITF acceptance list (fetch failed): {t_name}")

                record_itf_withdrawals(
                    withdrawal_state, key, cached_players, fresh_players, itf_entries,
                    start_date_str, observed_date, worker_withdrawals=worker_withdrawals,
                )

                # Preserve the saved cache when ITF returns nothing. We still
                # use a working copy for ranking and seeding,
                # but we only write back when the live fetch actually produced
                # rows.
                if not fresh_players and not cached_players:
                    continue

                tourney_players_list = copy.deepcopy(cached_players)
                if fresh_players:
                    tourney_players_list = merge_entry_list(tourney_players_list, fresh_players)

                _canonicalize_player_names(tourney_players_list, source="itf", names_only=True)
                tourney_players_list = _remove_duplicate_entry_players(
                    tourney_players_list, key, t_name, worker_alerted=(worker_model or {}).get("duplicate_alerted", ()),
                )
                if itf_entries_need_deadline_ranks(tourney_players_list):
                    event_week = get_previous_monday(start_date_str) or week_monday
                    deadline_week = get_monday_offset(event_week, 3)
                    apply_itf_deadline_ranks(tourney_players_list, _load_wta_csv().get(deadline_week, []))

                if fresh_players or tourney_players_list != cached_players:
                    entry_cache[key] = tourney_players_list
                tournament_store[key] = tourney_players_list
                _apply_argless_itf_entry_policy(store_key, tourney_players_list, week_monday)

                # Compute seeds for ITF main draws using WTA ranking one week before.
                # ≤24 MAIN entries → 32-draw (8 seeds); >24 → 64-draw (16 seeds).
                _main_count = sum(1 for _p in tourney_players_list if _p.get("type") == "MAIN")
                _num_seeds = 8 if _main_count <= 24 else 16
                _seed_date = (datetime.strptime(week_monday, "%Y-%m-%d") - timedelta(days=7)).strftime("%Y-%m-%d")
                if _seed_date > current_monday_str:
                    _seed_date = current_monday_str
                if _seed_date not in ranking_cache:
                    ranking_cache[_seed_date] = get_wta_rankings_cached(_seed_date, nationality=None)
                _name_to_rank = {}
                for _sp in ranking_cache.get(_seed_date, []):
                    _sname = _map_to_display_name_upper(_sp.get("Player", ""))
                    _srank = _sp.get("Rank")
                    if _sname and _srank is not None:
                        _name_to_rank[_sname] = int(_srank)
                for _p in tourney_players_list:
                    _pname_up = _map_to_display_name_upper(_p["name"])
                    _wta_rank = _name_to_rank.get(_pname_up)
                    _p["seed_rank"] = _wta_rank if _wta_rank is not None else ""
                _main_candidates = []
                for _p in tourney_players_list:
                    if _p.get("type") != "MAIN":
                        continue
                    _wta_rank = _p.get("seed_rank")
                    if isinstance(_wta_rank, int):
                        _main_candidates.append((_wta_rank, _p["name"]))
                _main_candidates.sort()
                _seed_map = {name: i + 1 for i, (_, name) in enumerate(_main_candidates[:_num_seeds])}
                for _p in tourney_players_list:
                    if _p.get("type") == "MAIN":
                        _sv = _seed_map.get(_p["name"])
                        _p["seed"] = _sv if _sv is not None else ""

                # The collector compares against the previous checkpoint. Preserve gaps from older
                # rosters even when a player leaves or a later ranking refresh fills the gap.
                if roster_changed:
                    prior_ids = previous_seed_gap_ids(state_entry, cached_players)
                    _, gaps = entry_seed_gaps(tourney_players_list)
                    gap_ids = sorted((prior_ids | gaps.keys()) - set(state_entry.get("seed_alerted", ())))
                    if gap_ids != state_entry.get("seed_gap_ids"):
                        state_entry["seed_gap_ids"] = gap_ids
                        acceptance_state_dirty = True

    if acceptance_state_dirty:
        _save_acceptance_state(acceptance_state)
    if withdrawal_state != previous_withdrawal_state:
        save_json_file(ENTRY_WITHDRAWALS_FILE, withdrawal_state)

    # Remove tournaments no longer in the visible Schedule/Entry Lists window.
    active_keys = set()
    active_itf_keys = set()
    for tourneys in tournament_groups.values():
        for t_key, t_info in tourneys.items():
            if _is_excluded_entry_list_tournament(t_key, t_info):
                continue
            active_keys.add(t_key)
            if not str(t_key).startswith("http"):
                active_itf_keys.add(t_key)

    # Defensive fallback: when ITF calendar fetch fails for a run, keep previous ITF
    # entry lists instead of deleting them from cache.
    if not active_itf_keys:
        for cached_key in entry_cache:
            if not str(cached_key).startswith("http"):
                active_keys.add(cached_key)

    entry_cache = {k: v for k, v in entry_cache.items() if k in active_keys}

    return tournament_store, entry_cache


def normalize_history_round(raw_round, draw_type):
    """Return the canonical match-history label for qualifying rounds."""
    round_name = str(raw_round or "").strip()
    compact = round_name.upper().replace(" ", "")
    qualifying_match = re.fullmatch(r"Q(?:R)?(\d+)", compact)
    if qualifying_match:
        return f"QR{qualifying_match.group(1)}"

    draw_name = str(draw_type or "").strip().upper()
    if draw_name != "Q" and "QUAL" not in draw_name:
        return round_name

    return {
        "1st Round": "QR1",
        "2nd Round": "QR2",
        "3rd Round": "QR3",
        "4th Round": "QR4",
    }.get(round_name, round_name)


def normalize_history_category(raw_category):
    """Return the canonical match-history tournament category label."""
    category = str(raw_category or "").strip()
    if category.upper() == "WT":
        return "World Tour"
    if re.fullmatch(r"Tier\s*2", category, flags=re.IGNORECASE):
        return "Tier II"
    return category


def load_match_history(data_dir=None):
    """Read all match CSV files and return raw + cleaned/normalized rows."""
    source_data_dir = os.fspath(data_dir or DATA_DIR)
    match_history_data = []
    matches_files = [
        os.path.join(source_data_dir, "itf_matches_arg.csv"),
        os.path.join(source_data_dir, "wta_matches_arg.csv"),
        os.path.join(source_data_dir, "gs_matches_arg.csv"),
        os.path.join(source_data_dir, "og_matches_arg.csv"),
        os.path.join(source_data_dir, "bjkc_matches_arg.csv"),
        os.path.join(source_data_dir, "united_cup_matches_arg.csv"),
        os.path.join(source_data_dir, "manually_added_matches.csv"),
    ]
    for file_path in matches_files:
        try:
            with open(file_path, encoding="utf-8-sig") as file_obj:
                match_history_data.extend(csv.DictReader(file_obj, delimiter=","))
        except (OSError, UnicodeError, csv.Error) as e:
            logger.error(f"Error reading matches data from {file_path}: {e}")

    def _history_identity_source(match_type):
        value = str(match_type or "").strip().upper()
        if value == "ITF":
            return "itf"
        if value in {"WTA", "GS", "OG", "UNITED CUP"}:
            return "wta"
        if "BJK" in value or "FED CUP" in value:
            return "bjkc"
        return value.casefold()

    def normalize_history_player_name(raw_name, *, player_id="", source=""):
        name = fix_encoding_keep_accents(str(raw_name or "")).strip()
        if not name:
            return name
        if "/" in name:
            return " / ".join(
                normalize_history_player_name(part, source=source) if part.strip() else part.strip()
                for part in name.split("/")
            )
        mapped = resolve_player_display_name(source, player_id=player_id, name=name)
        return format_player_name(mapped)

    cleaned_history = []
    for m in match_history_data:
        fecha = m.get("date") or m.get("Date") or m.get("matchDate") or m.get("match_date") or m.get("FECHA") or ""

        winner_entry = m.get("winnerEntry") or m.get("winner_entry") or m.get("WinnerEntry") or ""
        loser_entry = m.get("loserEntry") or m.get("loser_entry") or m.get("LoserEntry") or ""
        winner_entry = winner_entry.strip().upper()
        loser_entry = loser_entry.strip().upper()
        winner_entry = "LL" if winner_entry == "L" else ("" if winner_entry == "DA" else winner_entry)
        loser_entry = "LL" if loser_entry == "L" else ("" if loser_entry == "DA" else loser_entry)

        raw_round = m.get("roundName") or m.get("round_name") or m.get("RoundName") or ""
        draw_type = m.get("draw") or m.get("Draw") or m.get("DRAW") or ""
        match_type_value = (m.get("matchType") or m.get("MatchType") or m.get("MATCH_TYPE") or "").strip()
        tournament_category_value = normalize_history_category(
            m.get("tournamentCategory") or m.get("tournament_category") or m.get("TournamentCategory") or ""
        )
        tournament_name_value = (
            m.get("tournamentName") or m.get("tournament_name") or m.get("TournamentName") or ""
        ).strip()
        identity_source = _history_identity_source(match_type_value)

        final_round = normalize_history_round(raw_round, draw_type)

        raw_surface = m.get("surface") or m.get("Surface") or ""
        in_or_outdoor = m.get("inOrOutdoor") or m.get("InOrOutdoor") or ""
        if raw_surface.startswith("I."):
            formatted_surface = "Ind. " + raw_surface[2:].capitalize()
        elif in_or_outdoor == "I":
            formatted_surface = "Ind. " + raw_surface
        else:
            formatted_surface = raw_surface

        tournament_id_value = (m.get("tournamentId") or m.get("tournament_id") or m.get("TournamentId") or "").strip()
        winner_id_value = (m.get("winnerId") or m.get("winner_id") or m.get("WinnerId") or "").strip()
        loser_id_value = (m.get("loserId") or m.get("loser_id") or m.get("LoserId") or "").strip()

        cleaned_history.append(
            {
                "DATE": fecha,
                "TOURNAMENT": display_tournament_name(fix_encoding(tournament_name_value)),
                "TOURNAMENT_ID": tournament_id_value,
                "TOURNAMENT_COUNTRY": (m.get("tournamentCountry") or m.get("tournament_country") or "").strip(),
                "CATEGORY": fix_encoding(tournament_category_value),
                "SURFACE": formatted_surface,
                "MATCH_TYPE": match_type_value,
                "DRAW": draw_type,
                "ROUND": final_round,
                "PLAYER": "",
                "ENTRY": "",
                "SEED": "",
                "RESULT": "",
                "SCORE": m.get("result") or m.get("Result") or "",
                "_matchId": (m.get("matchId") or "").strip(),
                "RIVAL_ENTRY": "",
                "RIVAL_SEED": "",
                "RIVAL": "",
                "RIVAL_COUNTRY": "",
                "_winnerId": winner_id_value,
                "_loserId": loser_id_value,
                "_winnerName": normalize_history_player_name(
                    m.get("winnerName") or m.get("winner_name") or m.get("WinnerName") or "",
                    player_id=winner_id_value,
                    source=identity_source,
                ),
                "_loserName": normalize_history_player_name(
                    m.get("loserName") or m.get("loser_name") or m.get("LoserName") or "",
                    player_id=loser_id_value,
                    source=identity_source,
                ),
                "_winnerCountry": m.get("winnerCountry") or m.get("winner_country") or m.get("WinnerCountry") or "",
                "_loserCountry": m.get("loserCountry") or m.get("loser_country") or m.get("LoserCountry") or "",
                "_winnerEntry": winner_entry,
                "_loserEntry": loser_entry,
                "_winnerSeed": m.get("winnerSeed") or m.get("winner_seed") or m.get("WinnerSeed") or "",
                "_loserSeed": m.get("loserSeed") or m.get("loser_seed") or m.get("LoserSeed") or "",
                "_resultStatusDesc": m.get("resultStatusDesc")
                or m.get("result_status_desc")
                or m.get("ResultStatusDesc")
                or "",
            }
        )

    def parse_match_date(item):
        d = item.get("DATE") or "1900-01-01"
        try:
            return pd.to_datetime(d, dayfirst=False)
        except (ValueError, TypeError):
            return pd.to_datetime("1900-01-01")

    cleaned_history.sort(key=parse_match_date, reverse=True)

    return match_history_data, cleaned_history


def build_calendar_snapshot(calendar_data):
    """Deduplicate calendar data into snapshot list and save JSON."""
    calendar_snapshot = []
    seen = set()
    for week in calendar_data:
        week_label = week.get("week_label", "")
        columns = week.get("columns", {})
        for column_name, continents in columns.items():
            for continent, tournaments in continents.items():
                for t in tournaments:
                    calendar_key = get_calendar_tournament_key(t)
                    key = (week_label, column_name, continent, calendar_key)
                    if key in seen:
                        continue
                    seen.add(key)
                    calendar_snapshot.append(
                        {
                            "week_label": week_label,
                            "column": column_name,
                            "continent": continent,
                            "name": t.get("name", ""),
                            "level": t.get("level", ""),
                            "surface": t.get("surface", ""),
                            "country": t.get("country", ""),
                            "startDate": t.get("startDate", ""),
                            "endDate": t.get("endDate", ""),
                            "source": t.get("source", ""),
                            "tournamentKey": t.get("tournamentKey", ""),
                            "tournamentId": t.get("tournamentId", ""),
                            "calendarKey": calendar_key,
                        }
                    )
    # Store week labels once and keep the tournament rows compact.
    save_json_file(
        CALENDAR_SNAPSHOT_FILE,
        compress_calendar_snapshot(calendar_snapshot),
        formatter=dumps_calendar_snapshot,
    )
    return calendar_snapshot


def _refresh_wta_draws(draws_tournaments, draws_store, active_draw_keys, *, cached_types_only=False):
    """Refresh incomplete WTA brackets and keep the last good draw on a source failure."""
    wta_draw_jobs = []
    today = madrid_now()
    for week, tourneys in (draws_tournaments or {}).items():
        for t_key, t_info in (tourneys or {}).items():
            if _is_excluded_draw_tournament(t_key, t_info):
                continue
            store_key = _canonical_draw_store_key(t_key)
            if not wta_draw_polling_open(t_info.get("startDate"), today=today.date()):
                logger.debug(
                    f"  WTA draw outside the polling window: {t_info.get('name', '')} "
                    f"({t_info.get('startDate', '')})"
                )
                continue
            cached_entry = draws_store.get(store_key) if isinstance(draws_store.get(store_key), dict) else {}
            cached_draws = (cached_entry or {}).get("draws") or {}
            requested_draw_types = [
                dtype for dtype in ("MDS", "QS", "MDD")
                if (not cached_types_only or dtype in cached_draws)
                and not _draw_is_complete(cached_draws.get(dtype), is_qualifying=(dtype == "QS"))
            ]
            if not requested_draw_types:
                logger.debug(f"  Skipping completed WTA draw types: {t_info.get('name', '')}")
                continue
            active_draw_keys.add(store_key)
            wta_draw_jobs.append((week, t_key, t_info, requested_draw_types))

    total_wta_draws = len(wta_draw_jobs) or 1
    logger.info(f"Fetching WTA Draws (0/{total_wta_draws}) — parallel")

    def _fetch_wta_draw_job(job):
        _, t_key, t_info, requested_draw_types = job
        year = re.search(r"/(\d{4})/player-list", t_key)
        return fetch_tournament_draws(
            t_key,
            year.group(1) if year else str(today.year),
            start_date=t_info.get("startDate"),
            draw_types=requested_draw_types,
        ) or {}

    from concurrent.futures import ThreadPoolExecutor, as_completed

    wta_draw_results = {}
    with ThreadPoolExecutor(max_workers=6) as pool:
        futures = {pool.submit(_fetch_wta_draw_job, job): job for job in wta_draw_jobs}
        for done, fut in enumerate(as_completed(futures), start=1):
            week, t_key, t_info, requested_draw_types = futures[fut]
            fetch_error = None
            try:
                t_draws = fut.result()
            except Exception as e:
                t_draws = {}
                fetch_error = e
                logger.warning(f"  [!] WTA draw fetch failed for {t_info.get('name', '')}: {e}")
            store_key = _canonical_draw_store_key(t_key)
            cached_entry = draws_store.get(store_key)
            cached_draws = cached_entry.get("draws") if isinstance(cached_entry, dict) else {}
            _report_wta_draw_fetch_failure(
                t_key, t_info, requested_draw_types, cached_draws, t_draws, today.date(), fetch_error
            )
            wta_draw_results[store_key] = (week, t_key, t_info, t_draws)
            logger.debug(f"  WTA draw fetched ({done}/{total_wta_draws}): {t_info.get('name', '')}")

    for store_key, (week, _t_key, t_info, t_draws) in wta_draw_results.items():
        prev = draws_store.get(store_key) if isinstance(draws_store.get(store_key), dict) else {}
        prev_draws = (prev or {}).get("draws") or {}
        merged_draws = {}
        if isinstance(prev_draws, dict):
            merged_draws.update(prev_draws)
        if isinstance(t_draws, dict):
            for dtype_code, new_draw in t_draws.items():
                old_draw = merged_draws.get(dtype_code)
                # Don't overwrite a non-empty cached draw with an empty new fetch
                if (
                    isinstance(old_draw, dict)
                    and old_draw.get("players")
                    and isinstance(new_draw, dict)
                    and not new_draw.get("players")
                ):
                    logger.warning(
                        f"  Keeping cached {dtype_code} for {t_info.get('name', '')} (new fetch returned empty)"
                    )
                    continue
                merged_draws[dtype_code] = new_draw
        if merged_draws:
            fetched_at = utc_timestamp() if t_draws else get_cache_timestamp(DRAWS_STORE_CACHE_FILE, store_key, prev)
            if not t_draws and prev_draws:
                logger.warning(f"  Using cached WTA draws for: {t_info.get('name', '')}")
            arg_visibility = _itf_cached_draw_arg_visibility({"draws": merged_draws})
            draws_store[store_key] = {
                "name": t_info["name"],
                "level": t_info.get("level", ""),
                "week": week,
                "startDate": t_info.get("startDate"),
                "endDate": t_info.get("endDate"),
                "draws": merged_draws,
                "arg_visibility": arg_visibility,
            }
            set_cache_entry_meta(DRAWS_STORE_CACHE_FILE, store_key, fetchedAt=fetched_at)
            if (not t_info.get("is_multiweek")) and _draw_is_complete(merged_draws.get("MDS")):
                mark_draw_completed(store_key)


def _refresh_itf_draws(driver, itf_draws_tournaments, draws_store, tournament_store, entry_cache,
                       prefetched_itf_draws, active_draw_keys):
    """Refresh the ITF bracket projection with the same cache and eligibility rules for every job."""
    _event_filters_cache = _load_itf_event_filters_cache()
    _regular_itf_draw_ids = set()
    for _tourneys in (itf_draws_tournaments or {}).values():
        for _t_key, _t_info in (_tourneys or {}).items():
            if (_t_info or {}).get("is_multiweek"):
                continue
            _tid = (_t_info or {}).get("tournamentId")
            if not _tid and isinstance(_t_key, str) and _t_key.lower().startswith("w-itf-"):
                _tid = _event_filters_cache.get(_t_key.lower())
            if _tid:
                _regular_itf_draw_ids.add(str(_tid).strip())
    _no_arg_draw_codes_by_id = tournament_draw_codes_with_definitive_no_nationality(
        _regular_itf_draw_ids,
        "ARG",
    )
    _definitive_no_arg_draw_ids = {
        tournament_id
        for tournament_id, excluded_codes in _no_arg_draw_codes_by_id.items()
        if excluded_codes == {"Q", "M"}
    }
    itf_draw_jobs = []
    today = madrid_now()
    for week, tourneys in (itf_draws_tournaments or {}).items():
        for t_key, t_info in (tourneys or {}).items():
            if _is_excluded_draw_tournament(t_key, t_info):
                continue
            store_key = _canonical_draw_store_key(t_key)
            tid = (t_info or {}).get("tournamentId")
            if not tid and isinstance(t_key, str) and t_key.lower().startswith("w-itf-"):
                cached_tid = _event_filters_cache.get(t_key.lower())
                if isinstance(cached_tid, int) and cached_tid > 0:
                    tid = cached_tid
                    t_info["tournamentId"] = cached_tid
            acceptance_players = (
                tournament_store.get(t_key)
                or entry_cache.get(t_key)
                or tournament_store.get(store_key)
                or entry_cache.get(store_key)
                or []
            )
            cached_entry = draws_store.get(store_key) if isinstance(draws_store.get(store_key), dict) else {}
            tid_text = str(tid or "").strip()
            skip_reason = _itf_draw_skip_reason(
                store_key,
                t_info,
                acceptance_players,
                cached_entry,
                today,
                definitive_no_arg_draw=tid_text in _definitive_no_arg_draw_ids,
            )
            if skip_reason is not None:
                logger.debug(f"  Skipping ITF draw for: {t_info.get('name', '')} ({skip_reason})")
                if cached_entry and _itf_cached_draw_arg_visibility(cached_entry).get("has_arg_any"):
                    logger.debug(f"  Keeping cached ARG ITF draws for: {t_info.get('name', '')}")
                continue
            active_draw_keys.add(store_key)
            if not tid:
                existing = draws_store.get(store_key) if isinstance(draws_store.get(store_key), dict) else {}
                existing_draws = existing.get("draws") if isinstance(existing.get("draws"), dict) else {}
                if existing_draws:
                    logger.warning(f"  Keeping cached ITF draws for: {t_info.get('name', '')} (missing tournamentId)")
                    arg_visibility = _itf_cached_draw_arg_visibility({"draws": existing_draws})
                    draws_store[store_key] = _merge_draw_store_entry(
                        existing,
                        {
                            "name": t_info.get("name", ""),
                            "level": t_info.get("level", ""),
                            "week": week,
                            "startDate": t_info.get("startDate"),
                            "endDate": t_info.get("endDate"),
                            "draws": existing_draws,
                            "arg_visibility": arg_visibility,
                        },
                    )
                continue
            count_empty_for_backoff = _itf_empty_draw_counts_toward_backoff(acceptance_players, cached_entry)
            cached_draws = (cached_entry or {}).get("draws") or {}
            requested_draw_types = _itf_requested_draw_types(cached_draws)
            excluded_codes = _no_arg_draw_codes_by_id.get(tid_text, set())
            requested_draw_types = [
                dtype_code
                for dtype_code in requested_draw_types
                if not (
                    (dtype_code == "QS" and "Q" in excluded_codes) or (dtype_code == "MDS" and "M" in excluded_codes)
                )
            ]
            if not requested_draw_types:
                logger.debug(f"  Skipping ITF draw for: {t_info.get('name', '')} (no ARG-relevant draw types remain)")
                continue
            itf_draw_jobs.append((week, t_key, t_info, count_empty_for_backoff, requested_draw_types))

    total_itf_draws = len(itf_draw_jobs) or 1
    itf_cooloff_applied = False
    itf_consecutive_empty = 0
    itf_consecutive_blocked = 0
    draw_fetch_errors = []
    itf_blocked_responses = []
    itf_blocked_response_keys = set()

    def _record_itf_blocked_responses(meta):
        for item in (meta or {}).get("blocked_responses") or []:
            if not isinstance(item, dict):
                continue
            record = {
                "endpoint": item.get("endpoint") or "itf",
                "tournament_id": str(item.get("tournament_id") or ""),
                "tournament_name": item.get("tournament_name") or "",
                "code": item.get("code") or "",
                "week_number": str(item.get("week_number") or ""),
            }
            record_key = (
                record["endpoint"],
                record["tournament_id"],
                record["tournament_name"],
                record["code"],
                record["week_number"],
            )
            if record_key in itf_blocked_response_keys:
                continue
            itf_blocked_response_keys.add(record_key)
            itf_blocked_responses.append(record)

    def _fetch_itf_draws_with_meta(
        tid,
        is_multiweek,
        cached_draws,
        tournament_name,
        requested_draw_types,
    ):
        draws_result, meta = fetch_itf_tournament_draws(
            tid,
            is_multiweek=is_multiweek,
            driver=driver,
            cached_draws=cached_draws,
            tournament_name=tournament_name,
            return_meta=True,
            draw_types=requested_draw_types,
        )
        _record_itf_blocked_responses(meta)
        return draws_result, meta

    for i, (week, t_key, t_info, count_empty_for_backoff, requested_draw_types) in enumerate(itf_draw_jobs, start=1):
        logger.debug(f"Fetching ITF Draws ({i}/{total_itf_draws})")
        # Keep request cadence gentle to avoid ITF anti-bot throttling.
        # draws._fetch_itf_drawsheet bypasses itf.py's rate limiter, so pace here.
        if i > 1:
            time.sleep(random.uniform(*ITF_INTER_DRAW_SLEEP_RANGE))
        tid = t_info.get("tournamentId")
        is_multiweek = t_info.get("is_multiweek", False)
        store_key = _canonical_draw_store_key(t_key)
        prev = draws_store.get(store_key) if isinstance(draws_store.get(store_key), dict) else {}
        prev_draws = (prev or {}).get("draws") or {}

        # Skip fetching entirely if all cached draws are already complete.
        qs_complete = _draw_is_complete(prev_draws.get("QS"), is_qualifying=True)
        mds_complete = _draw_is_complete(prev_draws.get("MDS"))
        if mds_complete and (qs_complete or "QS" not in prev_draws):
            logger.debug(f"  Draws complete, using cache: {t_info.get('name', '')}")
            arg_visibility = _itf_cached_draw_arg_visibility({"draws": prev_draws})
            draws_store[store_key] = _merge_draw_store_entry(
                prev,
                {
                    "name": t_info["name"],
                    "level": t_info.get("level", ""),
                    "week": week,
                    "startDate": t_info.get("startDate"),
                    "endDate": t_info.get("endDate"),
                    "draws": prev_draws,
                    "arg_visibility": arg_visibility,
                },
            )
            continue

        t_draws = prefetched_itf_draws.get(store_key) if isinstance(prefetched_itf_draws.get(store_key), dict) else {}
        fetch_had_block = False
        if not t_draws:
            t_draws, meta = _fetch_itf_draws_with_meta(
                tid,
                is_multiweek,
                prev_draws,
                t_info.get("name", ""),
                requested_draw_types,
            )
            fetch_had_block = bool((meta or {}).get("blocked_responses"))
        if not t_draws and not itf_cooloff_applied and i == 1 and len(itf_draw_jobs) >= ITF_FIRST_BURST_MIN_JOBS:
            # ITF often enforces a short temporary block after the tournament-id burst.
            # Wait once, then retry the same event with a fresh session.
            logger.warning(f"  ITF cooldown triggered ({ITF_FIRST_BURST_COOLDOWN_SEC}s) before retrying draw fetch...")
            time.sleep(ITF_FIRST_BURST_COOLDOWN_SEC)
            itf_cooloff_applied = True
            t_draws, meta = _fetch_itf_draws_with_meta(
                tid,
                is_multiweek,
                prev_draws,
                t_info.get("name", ""),
                requested_draw_types,
            )
            fetch_had_block = fetch_had_block or bool((meta or {}).get("blocked_responses"))

        merged_draws = {}
        if isinstance(prev_draws, dict):
            merged_draws.update(prev_draws)
        if isinstance(t_draws, dict):
            merged_draws.update(t_draws)
        # Extra gap-fill pass for ordinary empty responses. A blocked request
        # has already had its quiet-period retry; an immediate gap-fill burst
        # only extends Imperva's block.
        expected_draw_types = set(requested_draw_types)
        if not expected_draw_types.issubset(merged_draws) and not fetch_had_block:
            for _ in range(2):
                extra_draws, meta = _fetch_itf_draws_with_meta(
                    tid,
                    is_multiweek,
                    merged_draws,
                    t_info.get("name", ""),
                    requested_draw_types,
                )
                fetch_had_block = fetch_had_block or bool((meta or {}).get("blocked_responses"))
                if isinstance(extra_draws, dict):
                    merged_draws.update(extra_draws)
                if expected_draw_types.issubset(merged_draws):
                    break
        if merged_draws:
            itf_consecutive_empty = 0
            itf_consecutive_blocked = 0
            fetched_at = utc_timestamp() if t_draws else get_cache_timestamp(DRAWS_STORE_CACHE_FILE, store_key, prev)
            if not t_draws and prev_draws:
                logger.warning(f"  Using cached ITF draws for: {t_info.get('name', '')}")
            arg_visibility = _itf_cached_draw_arg_visibility({"draws": merged_draws})
            draws_store[store_key] = {
                "name": t_info["name"],
                "level": t_info.get("level", ""),
                "week": week,
                "startDate": t_info.get("startDate"),
                "endDate": t_info.get("endDate"),
                "draws": merged_draws,
                "arg_visibility": arg_visibility,
            }
            set_cache_entry_meta(DRAWS_STORE_CACHE_FILE, store_key, fetchedAt=fetched_at)
            if (not t_info.get("is_multiweek")) and _draw_is_complete(merged_draws.get("MDS")):
                mark_draw_completed(store_key)
        else:
            if fetch_had_block:
                itf_consecutive_blocked += 1
                itf_consecutive_empty = 0
                if (
                    itf_consecutive_blocked >= ITF_CONSECUTIVE_BLOCKED_THRESHOLD
                    and i < total_itf_draws
                ):
                    logger.warning(
                        f"  ITF backoff triggered ({ITF_CONSECUTIVE_BLOCKED_BACKOFF_SEC}s) "
                        "after consecutive 403 blocks."
                    )
                    time.sleep(ITF_CONSECUTIVE_BLOCKED_BACKOFF_SEC)
                    itf_consecutive_blocked = 0
                    itf_consecutive_empty = 0
            elif count_empty_for_backoff:
                itf_consecutive_empty += 1
                itf_consecutive_blocked = 0
                draw_fetch_errors.append(
                    {
                        "key": t_key,
                        "name": t_info.get("name", t_key),
                        "startDate": (t_info.get("startDate") or "")[:10],
                        "drawTypes": requested_draw_types,
                        "reason": _itf_empty_draw_status(requested_draw_types),
                    }
                )
                if itf_consecutive_empty >= ITF_CONSECUTIVE_EMPTY_THRESHOLD and i < total_itf_draws:
                    # Back off only for ARG-relevant empties; no-ARG events often
                    # legitimately return nothing and should not look like a block.
                    draw_label = _itf_draw_types_label(requested_draw_types)
                    draw_noun = (
                        f"{draw_label} draw" if draw_label in {"main", "qualifying"} else f"{draw_label} draws"
                    )
                    logger.warning(
                        f"  ITF backoff triggered ({ITF_CONSECUTIVE_EMPTY_BACKOFF_SEC}s) after consecutive "
                        f"ARG-relevant empty {draw_noun} - refreshing session."
                    )
                    time.sleep(ITF_CONSECUTIVE_EMPTY_BACKOFF_SEC)
                    driver.reset()
                    itf_consecutive_empty = 0

    # Write draw fetch errors for this run (always overwrite so stale errors are cleared).
    save_json_file(DRAW_FETCH_ERRORS_FILE, draw_fetch_errors)
    save_json_file(ITF_BLOCKED_RESPONSES_FILE, itf_blocked_responses)


def _prune_expired_draws(draws_store, active_draw_keys, today):
    results_start = draw_results_window_start(today)
    for key, entry in list(draws_store.items()):
        if not isinstance(entry, dict) or _canonical_draw_store_key(key) in active_draw_keys:
            continue
        try:
            end_date = datetime.strptime((entry.get("endDate") or "")[:10], "%Y-%m-%d").date()
        except (TypeError, ValueError):
            continue
        if end_date < results_start:
            del draws_store[key]


def _save_draws_snapshot(draws_store):
    # Save draws snapshot (tournament key -> list of draw types available)
    draws_snapshot = {}
    for t_key, tdata in draws_store.items():
        draws_snapshot[t_key] = {
            "name": tdata["name"],
            "types": list(tdata.get("draws", {})),
        }
    save_json_file(os.path.join(DATA_DIR, "draws_snapshot.json"), compress_draws_snapshot(draws_snapshot))


def _publish_calendar(full_wta, full_itf):
    previous_calendar_snapshot = expand_calendar_snapshot(load_cache(CALENDAR_SNAPSHOT_FILE)) or []
    previous_calendar_change_history = load_cache(CALENDAR_CHANGE_HISTORY_FILE) or []
    _manual_entries_file = os.path.join(DATA_DIR, "manual_calendar_entries.json")
    if os.path.exists(_manual_entries_file):
        with open(_manual_entries_file, encoding="utf-8") as source:
            _manual_entries = json.load(source)
    else:
        _manual_entries = []
    calendar_data = build_calendar_data(full_wta + full_itf + _manual_entries)
    current_calendar_snapshot = build_calendar_snapshot(calendar_data)
    calendar_change_history = update_calendar_change_history(
        previous_calendar_change_history,
        previous_calendar_snapshot,
        current_calendar_snapshot,
        detected_on=madrid_today(),
    )
    for group in calendar_change_history:
        group["keyVersion"] = 2
    save_json_file(CALENDAR_CHANGE_HISTORY_FILE, calendar_change_history)


def _collect_scheduled_itf_entries(driver, hour):
    groups, weeks = build_all_tournament_groups(driver, itf_only=True)
    today = madrid_today().isoformat()
    ids = _load_itf_event_filters_cache()
    selected = {
        week: {key: {**info, "tournamentId": ids.get(key)} for key, info in tournaments.items()
               if key.startswith("w-itf-") and (info.get("endDate") or info["startDate"]) >= today}
        for week, tournaments in groups.items()
    }
    selected = {week: tournaments for week, tournaments in selected.items() if tournaments}
    if not selected:
        return
    entries = expand_entry_lists_cache(load_cache(ENTRY_LISTS_CACHE_FILE)) or {}
    draws = _normalize_draws_store_keys(expand_draws_store_cache(load_cache(DRAWS_STORE_CACHE_FILE)) or {})
    fresh = {}
    _, updated = process_tournaments(
        driver, selected, {monday: week for monday, week in weeks.items() if week in selected},
        dict(entries), scheduled_itf_entry_hour=hour, fresh_itf_entry_lists=fresh,
        qualifying_draw_available_keys=_itf_keys_with_published_qualifying_draw(selected, draws, {}),
        main_draw_available_keys=_itf_keys_with_published_main_draw(selected, draws, {}),
    )
    if fresh:
        historical_draws = load_cache(os.path.join(DATA_DIR, WTN_DRAW_HISTORY_FILENAME)) or {}
        refresh_entry_list_wtn(
            driver, updated, ITF_WTN_CACHE_FILE, today=run_madrid_date(), fetch_profiles=False,
            tournament_weeks={key: info["startDate"] for group in selected.values() for key, info in group.items()},
            fresh_itf_entry_lists=fresh, recent_draws=historical_draws.items(),
        )
    save_cache(ENTRY_LISTS_CACHE_FILE, {**entries, **updated}, formatter=dumps_entry_lists_cache)


def _collect_scheduled_itf_draws(driver):
    script = os.path.join(BASE_DIR, "populate_data", "itf_load_new.py")
    subprocess.run([sys.executable, script], check=True, env=_subprocess_env(), timeout=1500)
    draws = _normalize_draws_store_keys(expand_draws_store_cache(load_cache(DRAWS_STORE_CACHE_FILE)) or {})
    entries = expand_entry_lists_cache(load_cache(ENTRY_LISTS_CACHE_FILE)) or {}
    tournaments = get_draws_itf_tournament_list(driver, include_next_week=True)
    active = set()
    _refresh_itf_draws(driver, tournaments, draws, {}, entries, {}, active)
    today = madrid_today()
    results_start = draw_results_window_start(today).isoformat()
    closing_wta = {}
    for key, entry in draws.items():
        end_date = (entry.get("endDate") or "")[:10]
        if key.startswith("https://www.wtatennis.com/tournaments/") and results_start <= end_date <= today.isoformat():
            closing_wta.setdefault(entry.get("week", ""), {})[key] = entry
    _refresh_wta_draws(closing_wta, draws, active, cached_types_only=True)
    _record_entry_draw_availability(tournaments, draws, entries, observed_date=today.isoformat())
    _prune_expired_draws(draws, active, today)
    for key, entry in list(draws.items()):
        if key.startswith("w-itf-") and not _itf_cached_draw_arg_visibility(entry).get("has_arg_any"):
            del draws[key]
    itf_draws = {key: draw for key, draw in draws.items() if key.startswith("w-itf-")}
    propagate_wtn({}, normalize_wtn_cache(load_wtn_cache(ITF_WTN_CACHE_FILE)), itf_draws, today=run_madrid_date())
    save_json_file(DRAWS_STORE_CACHE_FILE, draws, formatter=dumps_draws_store_cache)
    _save_draws_snapshot(draws)


def _run_scheduled_itf_job(job):
    if job == "itf-gaps":
        if not os.environ.get(ITF_GAP_PLAN_ENV):
            raise RuntimeError("The ITF results catch-up job requires a scoped draw plan.")
        script = os.path.join(BASE_DIR, "populate_data", "itf_load_new.py")
        subprocess.run([sys.executable, script], check=True, env=_subprocess_env(), timeout=2100)
        return
    # Keep cache-state writes in the refresh process before the ITF job loads its own copy.
    subprocess.run([sys.executable, "-m", "wta_calendar_cache"], check=True, env=_subprocess_env())
    if job == "history":
        _run_hourly_preflight(match_history_only=True)
        return
    if job == "details":
        script = os.path.join(BASE_DIR, "populate_data", "update_itf_player_details.py")
        subprocess.run([sys.executable, script], check=True, env=_subprocess_env(), timeout=1500)
        return
    driver = LazyBrowserSession(create_driver)
    try:
        if job == "calendar":
            _publish_calendar(
                get_full_wta_calendar(cached_only=os.getenv("WTARG_SHARED_CALENDARS_ONLY") != "1"),
                get_full_itf_calendar(driver),
            )
        elif job == "draws":
            _collect_scheduled_itf_draws(driver)
        else:
            _collect_scheduled_itf_entries(driver, int(job.removeprefix("entries")))
    finally:
        _quit_driver(driver)


def main():
    parser = argparse.ArgumentParser(description="Refresh site data and regenerate app.html.")
    parser.add_argument(
        "--fast",
        action="store_true",
        help="Skip the hourly preflight refresh scripts and only run the main update flow.",
    )
    parser.add_argument(
        "--verbose",
        action="store_true",
        help="Show per-tournament and cache-level diagnostic progress.",
    )
    parser.add_argument(
        "--force-itf-acceptance",
        action="store_true",
        help="Fetch available ITF acceptance lists except tournaments whose main draw is already published.",
    )
    parser.add_argument(
        "--skip-wtn",
        action="store_true",
        help="Skip WTN observations, profile requests, and main-draw WTN archiving for this run.",
    )
    parser.add_argument("--scheduled-itf-job", choices=("full", "draws", "entries06", "entries08", "entries10",
                                                       "calendar", "details", "history", "itf-gaps"))
    args = parser.parse_args()
    wtn_today = run_madrid_date()

    if args.verbose:
        os.environ["WTARG_VERBOSE"] = "1"
    configure_logging(verbose=True if args.verbose else None)

    shared_calendars = os.getenv("WTARG_SHARED_CALENDARS_ONLY") == "1"
    if shared_calendars:
        # A scoped job can be the first to run after the calendar year changes.
        verified_year = get_cache_file_meta(ITF_CALENDAR_CACHE_FILE).get("year")
        if args.scheduled_itf_job in {None, "full", "calendar"} or verified_year != wtn_today.year:
            refresh_cloudflare_itf_calendar()
    if args.scheduled_itf_job:
        os.environ["WTARG_ITF_CALENDAR_MODE"] = "refresh" if args.scheduled_itf_job == "calendar" else "saved"
        if args.scheduled_itf_job != "full":
            _run_scheduled_itf_job(args.scheduled_itf_job)
            return

    if not args.fast:
        _run_hourly_preflight(scheduled_itf=args.scheduled_itf_job == "full")

    skip_draws_fetch = os.getenv("SKIP_DRAWS_FETCH", "").strip().lower() in {"1", "true", "yes", "on"}

    # Calendar and drawsheet APIs have direct HTTP/cache paths. Keep Chrome
    # dormant unless an ITF acceptance-list request actually needs browser
    # functionality later in process_tournaments().
    driver = LazyBrowserSession(create_driver)
    itf_draws_tournaments = {}
    prefetched_itf_draws = {}
    try:
        # 1. Fetch full-year ITF calendar first (populates cache for dynamic subset)
        full_itf = get_full_itf_calendar(driver)

        # 2. Build tournament groups (WTA + ITF) — uses cached ITF data
        tournament_groups, monday_map = build_all_tournament_groups(driver)

        # 2b. Fetch ITF draws tournament list and prefetch draw payloads before
        # heavier ITF traffic later in the run.
        if skip_draws_fetch:
            logger.info("Skipping ITF draws tournament list fetch (SKIP_DRAWS_FETCH=1).")
            itf_draws_tournaments = {}
        else:
            logger.info("Fetching ITF draws tournament list...")
            itf_draws_tournaments = get_draws_itf_tournament_list(driver, include_next_week=True)
        if ENABLE_ITF_DRAWS_PREFETCH and not skip_draws_fetch:
            itf_prefetch_jobs = []
            for week, tourneys in (itf_draws_tournaments or {}).items():
                for t_key, t_info in (tourneys or {}).items():
                    tid = (t_info or {}).get("tournamentId")
                    if not tid:
                        continue
                    if is_draw_completed(_canonical_draw_store_key(t_key)):
                        continue
                    itf_prefetch_jobs.append((week, t_key, t_info))

            total_itf_prefetch = len(itf_prefetch_jobs) or 1
            for i, (_week, t_key, t_info) in enumerate(itf_prefetch_jobs, start=1):
                logger.debug(f"Prefetching ITF Draws ({i}/{total_itf_prefetch})")
                tid = t_info.get("tournamentId")
                is_multiweek = t_info.get("is_multiweek", False)
                t_draws = fetch_itf_tournament_draws(tid, is_multiweek=is_multiweek) or {}
                if t_draws:
                    prefetched_itf_draws[_canonical_draw_store_key(t_key)] = t_draws

        # 3. Check ranking freshness.
        log_data_status_warnings(fetch_ranking_data_status())

        # 4. Process all entry lists.
        entry_cache = expand_entry_lists_cache(load_cache(ENTRY_LISTS_CACHE_FILE))
        cached_draws_for_acceptance = expand_draws_store_cache(load_cache(DRAWS_STORE_CACHE_FILE)) or {}
        qualifying_draw_available_keys = _itf_keys_with_published_qualifying_draw(
            itf_draws_tournaments,
            _normalize_draws_store_keys(cached_draws_for_acceptance),
            prefetched_itf_draws,
        )
        main_draw_available_keys = _itf_keys_with_published_main_draw(
            itf_draws_tournaments,
            _normalize_draws_store_keys(cached_draws_for_acceptance),
            prefetched_itf_draws,
        )
        fresh_itf_entry_lists = {}
        tournament_store, entry_cache = process_tournaments(
            driver,
            tournament_groups,
            monday_map,
            entry_cache,
            force_itf_acceptance=args.force_itf_acceptance,
            qualifying_draw_available_keys=qualifying_draw_available_keys,
            main_draw_available_keys=main_draw_available_keys,
            fresh_itf_entry_lists=fresh_itf_entry_lists,
            wta_draws=_normalize_draws_store_keys(cached_draws_for_acceptance),
            use_saved_itf_entries=args.scheduled_itf_job == "full",
        )

        entry_tournament_weeks = {
            str(key): info.get("startDate")
            for tournaments in tournament_groups.values()
            for key, info in tournaments.items()
        }
        wtn_draw_history_path = os.path.join(DATA_DIR, WTN_DRAW_HISTORY_FILENAME)
        wtn_draw_history = load_cache(wtn_draw_history_path) or {}
        if not args.skip_wtn:
            refresh_entry_list_wtn(
                driver,
                entry_cache,
                ITF_WTN_CACHE_FILE,
                today=wtn_today,
                fetch_profiles=False,
                tournament_weeks=entry_tournament_weeks,
                fresh_itf_entry_lists=fresh_itf_entry_lists,
                recent_draws=wtn_draw_history.items(),
            )

        # Persist the refreshed entry lists after the tournament pass.
        save_cache(ENTRY_LISTS_CACHE_FILE, entry_cache, formatter=dumps_entry_lists_cache)

        # 4b-seed. Compute seeds for separate qualifying-only Wimbledon lists.
        _gs_now = madrid_now()
        _gs_seed_date = (_gs_now - timedelta(days=_gs_now.weekday())).strftime("%Y-%m-%d")
        _gs_rankings = get_wta_rankings_cached(_gs_seed_date, nationality=None)
        _gs_name_to_rank = {}
        for _sp in _gs_rankings:
            _sname = _map_to_display_name_upper(_sp.get("Player") or "")
            _srank = _sp.get("Rank")
            if _sname and _srank is not None:
                _gs_name_to_rank[_sname] = int(_srank)
        for _gs_key in [k for k in tournament_store if str(k).endswith("#qual")]:
            _gs_players = tournament_store.get(_gs_key)
            if not _gs_players:
                continue
            _candidates = []
            for _p in _gs_players:
                if _p.get("type") != "QUAL":
                    continue
                _pname_up = _map_to_display_name_upper(_p["name"])
                _r = _gs_name_to_rank.get(_pname_up)
                if _r is not None:
                    _candidates.append((_r, _p["name"]))
            _candidates.sort()
            _gs_seed_map = {name: i + 1 for i, (_, name) in enumerate(_candidates[:32])}
            for _p in _gs_players:
                if _p.get("type") == "QUAL":
                    _sv = _gs_seed_map.get(_p["name"])
                    _p["seed"] = _sv if _sv is not None else ""

    except Exception:
        _quit_driver(driver, "quit browser after pipeline failure")
        raise

    # 6. Fetch draws (WTA + ITF). Keep a persistent cache so draws don't "disappear"
    # when a fetch fails temporarily.
    draws_store = expand_draws_store_cache(load_cache(DRAWS_STORE_CACHE_FILE)) or {}
    if not isinstance(draws_store, dict):
        draws_store = {}
    draws_store = _normalize_draws_store_keys(draws_store)
    today_date = madrid_today()
    for store_key, entry in (draws_store or {}).items():
        if not isinstance(entry, dict):
            continue
        end_date = str(entry.get("endDate") or "")[:10]
        try:
            entry_end = datetime.strptime(end_date, "%Y-%m-%d").date() if end_date else None
        except (TypeError, ValueError):
            entry_end = None
        if entry_end and entry_end <= today_date and _draw_is_complete((entry.get("draws") or {}).get("MDS")):
            mark_draw_completed(store_key)
    if skip_draws_fetch:
        logger.info("Skipping draws fetch (SKIP_DRAWS_FETCH=1). Using cached draws store.")
        draws_tournaments = {}
        itf_draws_tournaments = {}
    else:
        draws_tournaments = get_draws_tournament_list()
    active_draw_keys = set()
    _refresh_wta_draws(draws_tournaments, draws_store, active_draw_keys)
    _refresh_itf_draws(driver, itf_draws_tournaments, draws_store, tournament_store, entry_cache,
                       prefetched_itf_draws, active_draw_keys)

    # WTN history covers all tournaments before website visibility/pruning.
    # Scoring rosters without ARG players are fetched separately from the site's
    # nationality-filtered draw pipeline, including hidden WTA tournaments.
    if not skip_draws_fetch and not args.skip_wtn:
        from main_draw_wtn import (
            ARCHIVE_FILENAME,
            ERRORS_FILENAME,
            collect_main_draws,
            refresh_main_draw_wtn,
        )

        main_draws = list(collect_main_draws(
                driver, draws_tournaments, itf_draws_tournaments, draws_store,
                prefetched_itf_draws,
                archive_path=os.path.join(DATA_DIR, ARCHIVE_FILENAME),
                itf_tournament_ids=_load_itf_event_filters_cache(),
                today=wtn_today,
            ))
    else:
        main_draws = []

    profile_failures = {}
    if not args.skip_wtn:
        logger.info("Refreshing singles WTNs for entry lists and all available draws...")
        refresh_draw_wtn(
            driver, draws_store, ITF_WTN_CACHE_FILE, entry_cache=entry_cache,
            main_draws=main_draws, archive_path=os.path.join(DATA_DIR, "main_draw_wtn_gm.json"),
            include_entry_players=True, profile_failures=profile_failures,
            tournament_weeks=entry_tournament_weeks, fresh_itf_entry_lists=fresh_itf_entry_lists,
            max_profile_fetches=40,
            require_previous_week_draw=True, recent_draws=wtn_draw_history.items(),
            today=wtn_today,
        )

    if not skip_draws_fetch and not args.skip_wtn:
        archive_path = os.path.join(DATA_DIR, ARCHIVE_FILENAME)
        if os.getenv("WTARG_WTN_SCORES_MANAGED") == "1":
            from main_draw_wtn import import_cloudflare_wtn_scores

            import_cloudflare_wtn_scores(archive_path, main_draws, today=wtn_today)
        else:
            logger.info("Archiving singles WTN geometric means for main draws and WTA qualifying...")
            refresh_main_draw_wtn(
                main_draws,
                archive_path,
                ITF_WTN_CACHE_FILE,
                os.path.join(DATA_DIR, ERRORS_FILENAME),
                entry_cache=entry_cache,
                profile_failures=profile_failures,
                recent_draws=[*draws_store.items(), *main_draws, *wtn_draw_history.items()],
                today=wtn_today,
            )

    # Preserve singles rosters for next week's WTN decisions without retaining old website draws.
    previous_monday = wtn_today - timedelta(days=wtn_today.weekday() + 7)
    previous_monday_text = previous_monday.isoformat()
    for key, tournament in [*draws_store.items(), *main_draws]:
        meta = tournament.get("meta") or tournament
        last_tournament_date = max(str(meta.get("startDate") or "")[:10], str(meta.get("endDate") or "")[:10])
        if last_tournament_date >= previous_monday_text:
            singles = {**((draws_store.get(key) or {}).get("draws") or {}), **(tournament.get("draws") or {})}
            wtn_draw_history[key] = {
                "meta": {"startDate": meta.get("startDate"), "endDate": meta.get("endDate")},
                "draws": {kind: {field: draw[field] for field in ("players", "byes", "draw_size") if field in draw}
                          for kind, draw in singles.items() if draw and kind in {"MDS", "QS"}},
            }
    wtn_draw_history = {
        key: tournament for key, tournament in wtn_draw_history.items()
        if max(str((tournament.get("meta") or tournament).get("startDate") or "")[:10],
               str((tournament.get("meta") or tournament).get("endDate") or "")[:10]) >= previous_monday_text
    }
    save_json_file(wtn_draw_history_path, wtn_draw_history)
    # Leave the next calendar day for late finals before pruning completed events.
    today = madrid_today()
    _prune_expired_draws(draws_store, active_draw_keys, today)

    # Always remove explicitly excluded draws (e.g., Roland Garros) from cache/output.
    excluded_draw_keys = [
        k for k, v in (draws_store or {}).items() if _is_excluded_draw_tournament(k, v if isinstance(v, dict) else None)
    ]
    for t_key in excluded_draw_keys:
        draws_store.pop(t_key, None)

    # Capture draw publication for every WTA Entry List and ARG-relevant ITF
    # lists. Confirmed no-ARG ITF lists use the Monday-removal rule instead.
    draw_acceptance_state = _record_entry_draw_availability(
        itf_draws_tournaments,
        draws_store,
        {**tournament_store, **entry_cache},
        prefetched_itf_draws,
        observed_date=today.isoformat(),
    )

    withdrawal_state = load_withdrawals(ENTRY_WITHDRAWALS_FILE)
    previous_withdrawals = copy.deepcopy(withdrawal_state)
    for key, players in entry_cache.items():
        if not key.startswith("http") or _is_manual_entry_list_tournament(key):
            continue
        draw_entry = (draws_store.get(_canonical_draw_store_key(key)) or {}).get("draws") or {}
        if not (draw_entry.get("QS") or {}).get("players"):
            continue
        publication = draw_acceptance_state.get(_canonical_draw_store_key(key), {}).get(
            "qualifying_draw_available_date"
        )
        updated = _promote_wta_entries_for_draws(key, players, players, draw_entry, withdrawal_state, publication)
        entry_cache[key] = updated
        if key in tournament_store:
            tournament_store[key] = updated
    if withdrawal_state != previous_withdrawals:
        save_json_file(ENTRY_WITHDRAWALS_FILE, withdrawal_state)

    # Remove any ITF draw entries that do not contain ARG players.
    argless_draw_keys = [
        k
        for k, v in (draws_store or {}).items()
        if str(k).lower().startswith("w-itf-") and not _itf_cached_draw_arg_visibility(v).get("has_arg_any")
    ]
    for t_key in argless_draw_keys:
        draws_store.pop(t_key, None)

    # Persist draws cache so a successful draw doesn't disappear on a later failed run.
    propagate_wtn(
        entry_cache, normalize_wtn_cache(load_wtn_cache(ITF_WTN_CACHE_FILE)), draws_store,
        today=wtn_today,
    )
    save_cache(ENTRY_LISTS_CACHE_FILE, entry_cache, formatter=dumps_entry_lists_cache)
    save_json_file(DRAWS_STORE_CACHE_FILE, draws_store, formatter=dumps_draws_store_cache)

    _save_draws_snapshot(draws_store)

    _quit_driver(driver)

    # 7. Build calendar — uses cached WTA data
    _publish_calendar(get_full_wta_calendar(), full_itf)

    if os.getenv("WTARG_RANKING_STRENGTH_ENABLED") != "1":
        logger.info("Processing WTA Tournament Strength")
        build_tstrength_data()


if __name__ == "__main__":
    from pipeline_transaction import run_current_script_transaction, transaction_is_active

    if transaction_is_active():
        main()
    else:
        raise SystemExit(run_current_script_transaction(__file__, include_generated_site=True))
