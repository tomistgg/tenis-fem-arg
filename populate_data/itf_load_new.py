import contextlib
import json
import os
import random
import shutil
import sys
import time
from datetime import date, datetime, timedelta
from pathlib import Path

import pandas as pd
import requests
import undetected_chromedriver as uc

# Allow imports from the project root when invoked as `python populate_data/itf_load_new.py`.
_REPO_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if _REPO_ROOT not in sys.path:
    sys.path.insert(0, _REPO_ROOT)

from canonical_data import normalized_identifier, source_match_key, sync_itf_players
from cloudflare.itf_history_reconciliation import ITF_GAP_PLAN_ENV, accepted_itf_matches, load_itf_history_targets
from cloudflare.itf_request_audit import audit_itf_browser, enable_itf_browser_audit
from cloudflare.tournament_result_retries import (
    RETRIES_ENV,
    defer_tournament_result,
    load_result_retries,
    resolve_tournament_result,
)
from config import ITF_CALENDAR_CACHE_FILE
from draws import _draw_is_complete, _drawsheet_has_arg_in_round1
from http_client import get_with_retry
from itf import ITF_BASE_URL, ITF_CALENDAR_API_URL, ITF_CALENDAR_PAGE_URL
from itf import _is_cancelled_itf_calendar_item as _is_cancelled_tournament
from itf_drawsheet_cache import (
    cloudflare_drawsheet,
    drawsheet_is_complete,
    drawsheet_is_complete_for_nationality,
    get_cached_drawsheet,
    save_drawsheet,
    tournament_draw_codes_with_definitive_no_nationality,
    tournament_ids_with_definitive_no_nationality,
)
from lazy_browser import LazyBrowserSession
from pipeline_errors import DataValidationError, PipelineError
from run_state import record_run_issue, report_run_issue
from runtime_logging import get_logger
from time_utils import itf_match_window, madrid_today, new_york_today
from transactional_io import atomic_write_dataframe
from utils import (
    expand_draws_store_cache,
    expand_entry_lists_cache,
    expand_itf_calendar_cache,
    is_draw_completed,
    load_cache,
    mark_draw_completed,
    save_json_file,
)

# `uc.Chrome.__del__` can raise WinError 6 on Windows after we already call
# `quit()` explicitly. We manage shutdown ourselves, so disable the destructor
# to keep cleanup quiet and deterministic.
uc.Chrome.__del__ = lambda self: None

from runtime_paths import DATA_DIR as RUNTIME_DATA_DIR

logger = get_logger("itf-loader")
DATA_DIR = str(RUNTIME_DATA_DIR)
ITF_EVENT_FILTERS_CACHE_FILE = os.path.join(DATA_DIR, "itf_event_filters_cache.json")
ITF_BLOCKED_RESPONSES_FILE = os.path.join(DATA_DIR, "itf_blocked_responses.json")
DRAWS_STORE_CACHE_FILE = os.path.join(DATA_DIR, "draws_store_cache.json")
ENTRY_LISTS_CACHE_FILE = os.path.join(DATA_DIR, "entry_lists_cache.json")

ITF_BLOCKED_RESPONSES = []
_DRAW_FETCH_GAPS: set[str] = set()
_ITF_FETCH_BLOCKED = object()
ITF_PAGE_LOAD_TIMEOUT_SECONDS = 45
ITF_SCRIPT_TIMEOUT_SECONDS = 30
ITF_DRAWSHEET_REQUEST_INTERVAL_SECONDS = 13.0
ITF_DRAWSHEET_BLOCK_COOLDOWN_SECONDS = 30.0
_LAST_ITF_DRAWSHEET_REQUEST_AT = 0.0

# Date corrections keyed by ITF tournament and match ID.
ITF_MATCH_DATES = {
    ("1100204846", "1183802540"): "2026-12-03",
    ("1100204846", "1183802536"): "2026-12-04",
    ("1100205168", "1183800930"): "2026-12-03",
    ("1100204848", "1183807526"): "2026-12-07",
    ("1100204848", "1183807528"): "2026-12-07",
    ("1100204848", "1183807532"): "2026-12-07",
}


def _quit_driver(driver, operation="quit browser"):
    if driver is None:
        return
    try:
        driver.quit()
    except Exception as exc:
        report_run_issue("itf-loader", operation, exc, severity="degraded")


def _canonical_draw_store_key(t_key):
    key = str(t_key or "").strip()
    return key.lower() if key else ""


def _is_itf_block_page(text):
    raw = str(text or "")
    upper = raw.upper()
    return raw.startswith("<") and "NOINDEX" in upper and "NOFOLLOW" in upper


def _is_valid_itf_draw_payload(payload):
    return isinstance(payload, dict) and bool(payload.get("koGroups"))


def _wait_for_itf_drawsheet_request_slot():
    """Keep drawsheet calls below ITF/Imperva's observed five-per-minute limit."""
    global _LAST_ITF_DRAWSHEET_REQUEST_AT
    now = time.monotonic()
    wait_seconds = ITF_DRAWSHEET_REQUEST_INTERVAL_SECONDS - (now - _LAST_ITF_DRAWSHEET_REQUEST_AT)
    if wait_seconds > 0:
        time.sleep(wait_seconds)
    _LAST_ITF_DRAWSHEET_REQUEST_AT = time.monotonic()


def _record_itf_block(tournament_id, code, week_number, tournament_name=""):
    item = {
        "endpoint": "drawsheet",
        "tournament_id": str(tournament_id or "").strip(),
        "tournament_name": str(tournament_name or "").strip(),
        "code": str(code or "").strip(),
        "week_number": "" if week_number in (None, "") else str(week_number),
    }
    for existing in ITF_BLOCKED_RESPONSES:
        if (
            existing.get("endpoint") == item["endpoint"]
            and existing.get("tournament_id") == item["tournament_id"]
            and existing.get("code") == item["code"]
            and existing.get("week_number") == item["week_number"]
        ):
            return
    ITF_BLOCKED_RESPONSES.append(item)


def _record_draw_outcome(
    tournament_id,
    classification,
    week_number,
    tournament_name,
    *,
    severity,
    reason,
):
    _DRAW_FETCH_GAPS.add(str(tournament_id))
    error = PipelineError(
        component="itf-loader",
        operation="fetch drawsheet",
        message=reason,
        context={
            "tournament_id": str(tournament_id),
            "tournament_name": str(tournament_name or ""),
            "classification": str(classification),
            "week_number": week_number,
        },
    )
    record_run_issue("itf-loader", error, severity=severity)


def _itf_draw_polling_open(start_date_str, today=None):
    """Allow draw polling for current-week events, and for next-week events only on Sat/Sun."""
    if today is None:
        today = madrid_today()
    elif isinstance(today, datetime):
        today = today.date()
    start_str = str(start_date_str or "")[:10]
    if not start_str:
        return True
    try:
        start_dt = datetime.strptime(start_str, "%Y-%m-%d").date()
    except ValueError:
        return True

    current_monday = today - timedelta(days=today.weekday())
    tournament_monday = start_dt - timedelta(days=start_dt.weekday())

    # Current-week and past-week events stay eligible. Next-week events only
    # become eligible on Saturday/Sunday of the week before they start.
    return not (tournament_monday > current_monday and today.weekday() < 5)


def _filter_tournaments_for_polling(tournaments_df, today=None):
    """Return only tournaments whose draws are expected to be polled today."""
    if tournaments_df is None or tournaments_df.empty:
        return tournaments_df, 0
    if today is None:
        today = madrid_today()
    polling_mask = tournaments_df["startDate"].map(lambda start_date: _itf_draw_polling_open(start_date, today=today))
    return tournaments_df.loc[polling_mask].copy(), int((~polling_mask).sum())


def _filter_tournaments_with_arg_entry_lists(tournaments_df, entry_cache):
    """Drop tournaments whose real Entry List contains no ARG players."""
    if tournaments_df is None or tournaments_df.empty or not isinstance(entry_cache, dict):
        return tournaments_df, 0

    normalized_cache = {
        str(key or "").strip().lower(): players
        for key, players in entry_cache.items()
        if isinstance(players, list)
    }

    def _should_keep(tournament_key):
        players = normalized_cache.get(str(tournament_key or "").strip().lower())
        if not players:
            return True
        return any(
            isinstance(player, dict)
            and str(player.get("country") or "").strip().upper() == "ARG"
            for player in players
        )

    keep_mask = tournaments_df["tournamentKey"].map(_should_keep)
    return tournaments_df.loc[keep_mask].copy(), int((~keep_mask).sum())


def _filter_tournaments_with_possible_arg_draws(tournaments_df, cached_ids):
    """Drop regular events whose published qualifying and main draws have no ARG."""
    if tournaments_df is None or tournaments_df.empty:
        return tournaments_df, 0

    key_to_id = {
        str(key or "").strip().lower(): str(tournament_id or "").strip()
        for key, tournament_id in (cached_ids or {}).items()
        if str(tournament_id or "").strip()
    }
    candidate_ids = {
        key_to_id.get(str(row.get("tournamentKey") or "").strip().lower(), "")
        for _, row in tournaments_df.iterrows()
        if row.get("category") != "ITF Womens Multi-Week Circuit"
    }
    definitive_no_arg_ids = tournament_ids_with_definitive_no_nationality(
        candidate_ids,
        "ARG",
    )
    if not definitive_no_arg_ids:
        return tournaments_df, 0

    skip_mask = tournaments_df.apply(
        lambda row: (
            row.get("category") != "ITF Womens Multi-Week Circuit"
            and key_to_id.get(str(row.get("tournamentKey") or "").strip().lower(), "") in definitive_no_arg_ids
        ),
        axis=1,
    )
    return tournaments_df.loc[~skip_mask].copy(), int(skip_mask.sum())


def _warn_unresolved_tournament_ids(tournaments_df):
    """Log missing source IDs as expected skips, without affecting run status."""
    unresolved_ids = int((tournaments_df["tournamentId"] == "").sum())
    if unresolved_ids:
        logger.debug(f"  [i] Skipping {unresolved_ids} ITF tournament(s) with no source ID.")
    return unresolved_ids


def _get_chrome_major_version():
    import subprocess

    chrome_exe = _get_chrome_executable_path()
    if chrome_exe:
        try:
            out = subprocess.check_output(
                [chrome_exe, "--version"],
                stderr=subprocess.DEVNULL,
                timeout=5,
            ).decode()
            version_str = out.strip().split()[-1]
            return int(version_str.split(".")[0])
        except (OSError, subprocess.SubprocessError, UnicodeError, IndexError, ValueError):
            try:
                import ctypes
                from ctypes import wintypes

                size = ctypes.windll.version.GetFileVersionInfoSizeW(chrome_exe, None)
                if size:
                    buf = ctypes.create_string_buffer(size)
                    if ctypes.windll.version.GetFileVersionInfoW(chrome_exe, 0, size, buf):
                        lp_buffer = ctypes.c_void_p()
                        length = wintypes.UINT()
                        if ctypes.windll.version.VerQueryValueW(
                            buf, "\\", ctypes.byref(lp_buffer), ctypes.byref(length)
                        ):

                            class VS_FIXEDFILEINFO(ctypes.Structure):
                                _fields_ = [
                                    ("dwSignature", wintypes.DWORD),
                                    ("dwStrucVersion", wintypes.DWORD),
                                    ("dwFileVersionMS", wintypes.DWORD),
                                    ("dwFileVersionLS", wintypes.DWORD),
                                    ("dwProductVersionMS", wintypes.DWORD),
                                    ("dwProductVersionLS", wintypes.DWORD),
                                    ("dwFileFlagsMask", wintypes.DWORD),
                                    ("dwFileFlags", wintypes.DWORD),
                                    ("dwFileOS", wintypes.DWORD),
                                    ("dwFileType", wintypes.DWORD),
                                    ("dwFileSubtype", wintypes.DWORD),
                                    ("dwFileDateMS", wintypes.DWORD),
                                    ("dwFileDateLS", wintypes.DWORD),
                                ]

                            info = VS_FIXEDFILEINFO.from_address(lp_buffer.value)
                            return int(info.dwFileVersionMS >> 16)
            except (OSError, ValueError, AttributeError):
                # Fall through to executable-based Chrome version detection.
                logger.debug("  [i] Native Chrome version probe failed; trying executable probes.")
    for cmd in (
        ["google-chrome", "--version"],
        ["google-chrome-stable", "--version"],
        ["chromium-browser", "--version"],
        ["chromium", "--version"],
    ):
        try:
            out = subprocess.check_output(cmd, stderr=subprocess.DEVNULL).decode()
            version_str = out.strip().split()[-1]
            return int(version_str.split(".")[0])
        except (OSError, subprocess.SubprocessError, UnicodeError, IndexError, ValueError):
            continue
    return None


def _get_chrome_executable_path():
    """Return the local Chrome executable path when it can be found."""
    candidates = []

    if os.name == "nt":
        try:
            import winreg

            for root, subkey in (
                (winreg.HKEY_CURRENT_USER, r"Software\Microsoft\Windows\CurrentVersion\App Paths\chrome.exe"),
                (winreg.HKEY_LOCAL_MACHINE, r"Software\Microsoft\Windows\CurrentVersion\App Paths\chrome.exe"),
                (winreg.HKEY_LOCAL_MACHINE, r"SOFTWARE\Microsoft\Windows\CurrentVersion\App Paths\chrome.exe"),
                (
                    winreg.HKEY_LOCAL_MACHINE,
                    r"SOFTWARE\WOW6432Node\Microsoft\Windows\CurrentVersion\App Paths\chrome.exe",
                ),
            ):
                try:
                    with winreg.OpenKey(root, subkey) as key:
                        value, _ = winreg.QueryValueEx(key, None)
                        if value:
                            candidates.append(value)
                except OSError:
                    continue
        except (ImportError, OSError) as exc:
            logger.warning(f"Windows Chrome registry lookup unavailable: {exc}")

    for env_name in ("PROGRAMFILES", "PROGRAMFILES(X86)", "LOCALAPPDATA"):
        base = os.environ.get(env_name) or ""
        if base:
            candidates.append(os.path.join(base, "Google", "Chrome", "Application", "chrome.exe"))

    for exe_name in ("chrome", "chrome.exe", "google-chrome", "google-chrome-stable", "chromium-browser", "chromium"):
        found = shutil.which(exe_name)
        if found:
            candidates.append(found)

    for path in candidates:
        if path and os.path.exists(path):
            return path
    return None


def create_driver():
    opts = uc.ChromeOptions()
    enable_itf_browser_audit(opts)
    opts.page_load_strategy = "eager"
    opts.add_argument("--no-sandbox")
    opts.add_argument("--disable-dev-shm-usage")
    opts.add_argument("--disable-gpu")
    opts.add_argument("window-size=1920,1080")
    version_main = _get_chrome_major_version()
    chrome_exe = _get_chrome_executable_path()
    kwargs = {"options": opts, "headless": True}
    if version_main:
        kwargs["version_main"] = version_main
    if chrome_exe:
        kwargs["browser_executable_path"] = chrome_exe
    driver = uc.Chrome(**kwargs)
    driver.set_page_load_timeout(ITF_PAGE_LOAD_TIMEOUT_SECONDS)
    driver.set_script_timeout(ITF_SCRIPT_TIMEOUT_SECONDS)
    return audit_itf_browser(driver)


def get_itf_calendar_for_range(start_date, end_date, driver=None):
    api_url = (
        f"{ITF_CALENDAR_API_URL}?"
        f"circuitCode=WT&searchString=&skip=0&take=1000&dateFrom={start_date}&dateTo={end_date}"
        f"&isOrderAscending=true&orderField=startDate"
    )
    headers = {
        "User-Agent": (
            "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
            "AppleWebKit/537.36 (KHTML, like Gecko) Chrome/124.0.0.0 Safari/537.36"
        ),
        "Accept": "application/json, text/plain, */*",
        "Referer": ITF_CALENDAR_PAGE_URL,
    }

    all_tournaments = []
    seen_ids = set()

    try:
        resp = get_with_retry(
            api_url,
            component="itf-loader",
            attempts=3,
            headers=headers,
            timeout=(10, 20),
        )
        resp.raise_for_status()
        raw = resp.text.strip()
        # Incapsula returns an HTML block page instead of JSON when it blocks the
        # request. Detect this and treat it the same as a failed fetch.
        if not raw or raw.startswith("<"):
            raise ValueError("Blocked response (HTML instead of JSON)")
        range_data = resp.json()

        if isinstance(range_data, dict):
            range_data = range_data.get("items") or range_data.get("data") or []

        if not isinstance(range_data, list):
            raise ValueError("Unexpected response shape")

        for tournament in range_data:
            if isinstance(tournament, dict):
                if _is_cancelled_tournament(tournament):
                    continue
                t_id = tournament.get("tournamentKey")
                if t_id and t_id not in seen_ids:
                    all_tournaments.append(tournament)
                    seen_ids.add(t_id)

        all_tournaments.sort(key=lambda x: x.get("startDate", ""))
        return all_tournaments

    except PipelineError:
        return None
    except Exception as e:
        report_run_issue(
            "itf-loader",
            "fetch calendar",
            e,
            severity="partial",
            context={"start_date": start_date, "end_date": end_date},
        )
        return None


def create_tournament_df(tournament_list):
    if not tournament_list:
        return None

    rows = []
    for item in tournament_list:
        rows.append(
            {
                "startDate": item.get("startDate"),
                "endDate": item.get("endDate"),
                "tournamentName": item.get("tournamentName"),
                "hostNation": item.get("hostNation"),
                "category": item.get("category"),
                "surfaceDesc": item.get("surfaceDesc"),
                "indoorOrOutDoor": item.get("indoorOrOutDoor"),
                "tournamentKey": item.get("tournamentKey") or item.get("tournamentLink", "").rstrip("/").split("/")[-1],
            }
        )

    return pd.DataFrame(rows)


def fetch_itf_ids_to_json(keys_list, driver=None, *, failed_keys=None):
    if not keys_list:
        return "[]"

    id_cache = {
        key: int(event["tournamentId"]) for key, event in load_result_retries().get("itf", {}).items()
        if event["tournamentId"]
    }
    id_cache.update(_load_cached_tournament_ids())
    results = []
    missing_keys = []

    for key in keys_list:
        cached = id_cache.get(key.lower())
        if cached:
            results.append({"tournamentKey": key, "tournamentId": cached})
        else:
            missing_keys.append(key)

    if missing_keys:
        logger.info(f"  Fetching {len(missing_keys)} IDs not in cache (cached {len(results)}/{len(keys_list)}).")
        headers = {
            "User-Agent": (
                "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
                "AppleWebKit/537.36 (KHTML, like Gecko) Chrome/124.0.0.0 Safari/537.36"
            ),
            "Accept": "application/json, text/plain, */*",
            "Referer": ITF_CALENDAR_PAGE_URL,
        }
        newly_fetched = {}
        for idx, key in enumerate(missing_keys):
            if idx > 0:
                time.sleep(random.uniform(5.0, 10.0))
            url = f"{ITF_BASE_URL}/tennis/api/TournamentApi/GetEventFilters?tournamentKey={key}"
            failure_severity = "degraded" if failed_keys is not None and os.environ.get(RETRIES_ENV) else "partial"
            try:
                response = get_with_retry(
                    url,
                    component="itf-tournament-ids",
                    attempts=3,
                    headers=headers,
                    timeout=(10, 20),
                    failure_status=failure_severity,
                )
                raw = response.text.strip()
                if raw.startswith("<"):
                    raise ValueError("ITF tournament ID endpoint returned HTML.")
                if response.status_code == 200 and raw:
                    data = response.json()
                    if isinstance(data, dict) and "tournamentId" in data:
                        try:
                            tid = int(str(data["tournamentId"]).strip())
                        except (TypeError, ValueError):
                            continue
                        if tid <= 0:
                            continue
                        results.append({"tournamentKey": key, "tournamentId": tid})
                        newly_fetched[key.lower()] = tid
            except PipelineError:
                if failed_keys is not None:
                    failed_keys.add(key)
                continue
            except Exception as e:
                if failed_keys is not None:
                    failed_keys.add(key)
                report_run_issue(
                    "itf-tournament-ids",
                    "fetch tournament ID",
                    e,
                    severity=failure_severity,
                    context={"tournament_key": str(key)},
                )

        # Write newly fetched IDs back so subsequent scripts skip these calls.
        if newly_fetched:
            existing = {}
            if os.path.exists(ITF_EVENT_FILTERS_CACHE_FILE):
                with open(ITF_EVENT_FILTERS_CACHE_FILE, encoding="utf-8") as f:
                    existing = json.load(f)
            existing.update(newly_fetched)
            save_json_file(ITF_EVENT_FILTERS_CACHE_FILE, existing)
    else:
        logger.debug(f"  All {len(keys_list)} tournament IDs resolved from cache.")

    return json.dumps(results)


def merge_ids_with_pandas(calendar_df, json_ids_string):
    try:
        ids_list = json.loads(json_ids_string)
        ids_df = pd.DataFrame(ids_list) if ids_list != [] else pd.DataFrame(columns=["tournamentKey", "tournamentId"])
        return pd.merge(calendar_df, ids_df, on="tournamentKey", how="left")
    except Exception as e:
        raise DataValidationError(
            component="itf-loader",
            operation="merge tournament IDs",
            message="could not merge ITF calendar with tournament IDs",
            context={"cause": str(e)},
        ) from e


def fetch_api_data(tId, classification, week_number=0, driver=None, tournament_name="", *, retry_unfinished=False):
    draw_options = {"retry_unfinished": True} if retry_unfinished else {}
    shared, allow_direct = cloudflare_drawsheet(tId, classification, week_number, **draw_options)
    if shared is not None or not allow_direct:
        return shared
    cached = get_cached_drawsheet(tId, classification, week_number)
    if cached is not None and (not retry_unfinished or drawsheet_is_complete(cached)):
        return cached
    stale_cached = get_cached_drawsheet(tId, classification, week_number, allow_stale=True)

    url = f"{ITF_BASE_URL}/tennis/api/TournamentApi/GetDrawsheet"
    params = {
        "eventClassificationCode": classification,
        "matchTypeCode": "S",
        "tourType": "N",
        "tournamentId": f"{tId}",
        "weekNumber": week_number,
    }

    headers = {
        "User-Agent": (
            "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
            "AppleWebKit/537.36 (KHTML, like Gecko) Chrome/124.0.0.0 Safari/537.36"
        ),
        "Referer": f"{ITF_BASE_URL}/en/tournament/draws-and-results/print/?tournamentId={tId}&circuitCode=WT",
        "Origin": ITF_BASE_URL,
        "Accept": "application/json, text/plain, */*",
    }

    # Keep this API call independent of the Selenium session. Live probing showed
    # that ITF's Imperva policy permits five canonical drawsheet GETs per minute;
    # the sixth request is served an HTML NOINDEX/NOFOLLOW block page. Visiting
    # the print page and retrying from that browser context also reproduces the
    # block, so use a paced canonical GET and one quiet-period retry instead.
    blocked_response = False
    request_error = None
    for attempt in range(2):
        try:
            _wait_for_itf_drawsheet_request_slot()
            response = requests.get(url, params=params, headers=headers, timeout=15)
            raw = response.text.strip()
            blocked_response = response.status_code in {403, 429} or _is_itf_block_page(raw)
            if blocked_response:
                if attempt == 0:
                    logger.warning(
                        f"  [i] ITF draw rate-limited for {tournament_name} "
                        f"(id={tId}, code={classification}); retrying after "
                        f"{ITF_DRAWSHEET_BLOCK_COOLDOWN_SECONDS:.0f}s"
                    )
                    time.sleep(ITF_DRAWSHEET_BLOCK_COOLDOWN_SECONDS)
                    continue
                break

            if response.status_code == 200 and raw and not raw.startswith("<"):
                data = response.json()
                if _is_valid_itf_draw_payload(data):
                    save_drawsheet(tId, classification, week_number, data)
                    return data
                if stale_cached is not None:
                    logger.warning(
                        f"  [i] Using stale cached ITF draw for {tournament_name} "
                        f"(id={tId}, code={classification}) after empty live payload"
                    )
                    _record_draw_outcome(
                        tId,
                        classification,
                        week_number,
                        tournament_name,
                        severity="degraded",
                        reason="using stale draw after empty live payload",
                    )
                    return stale_cached
                if isinstance(data, dict):
                    _record_draw_outcome(
                        tId,
                        classification,
                        week_number,
                        tournament_name,
                        severity="degraded",
                        reason="live draw payload was incomplete",
                    )
                    return _ITF_FETCH_BLOCKED
                return None
            break
        except (requests.RequestException, ValueError, TypeError) as exc:
            request_error = exc
            break

    if blocked_response:
        _record_itf_block(tId, classification, week_number, tournament_name)
        if stale_cached is not None:
            logger.warning(
                f"  [i] Using stale cached ITF draw for {tournament_name} "
                f"(id={tId}, code={classification}) after throttled retry was blocked"
            )
            _record_draw_outcome(
                tId,
                classification,
                week_number,
                tournament_name,
                severity="degraded",
                reason="using stale draw after HTTP block",
            )
            return stale_cached
        _record_draw_outcome(
            tId,
            classification,
            week_number,
            tournament_name,
            severity="degraded",
            reason="drawsheet blocked after throttled retry with no cached fallback",
        )
        return _ITF_FETCH_BLOCKED

    if request_error is not None:
        report_run_issue(
            "itf-loader",
            "fetch drawsheet via HTTP",
            request_error,
            severity="degraded",
            context={"tournament_id": str(tId), "classification": str(classification)},
        )

    if stale_cached is not None:
        logger.warning(
            f"  [i] Using stale cached ITF draw for {tournament_name} "
            f"(id={tId}, code={classification}) after live fetch failed"
        )
        _record_draw_outcome(
            tId,
            classification,
            week_number,
            tournament_name,
            severity="degraded",
            reason="using stale draw after live fetch failure",
        )
        return stale_cached

    _record_draw_outcome(
        tId,
        classification,
        week_number,
        tournament_name,
        severity="degraded",
        reason="drawsheet fetch failed with no cached fallback",
    )
    return None


def fetch_tournament_draw_data(
    tournament_id,
    tournament_name,
    codes,
    week_number=0,
    max_attempts=2,
    external_driver=None,
    skip_live_codes=None,
):
    """Fetch draw data for one tournament.

    ``external_driver`` indicates that the caller owns the shared browser. The
    drawsheet API deliberately does not borrow that browser's cookies because
    the canonical rate-limited GET is more reliable as an independent request.
    """
    tournament_id = int(tournament_id)

    # Completed draw types may use retained stale raw data: their payload cannot
    # change again. Other types retain the normal freshness policy.
    skip_live_codes = set(skip_live_codes or ())
    cached_results = {}
    for code in codes:
        stale = get_cached_drawsheet(tournament_id, code, week_number, allow_stale=True)
        cached = stale if code in skip_live_codes or drawsheet_is_complete(stale) else get_cached_drawsheet(
            tournament_id, code, week_number
        )
        if cached is not None:
            cached_results[code] = cached
    live_codes = [code for code in codes if code not in cached_results and code not in skip_live_codes]
    if not live_codes:
        return cached_results

    def _fetch_codes(session_driver, requested_codes):
        results = {}
        blocked_codes = []
        for code in requested_codes:
            payload = fetch_api_data(
                tournament_id,
                code,
                week_number=week_number,
                driver=session_driver,
                tournament_name=tournament_name,
            )
            if payload is _ITF_FETCH_BLOCKED:
                blocked_codes.append(code)
            elif payload:
                results[code] = payload
            time.sleep(random.uniform(2.0, 5.0) if session_driver is not None else random.uniform(5.0, 10.0))
        return results, blocked_codes

    if external_driver is not None:
        try:
            # The canonical API request is centrally paced. Do not navigate to
            # the print page here: that browser context reproduced the Imperva
            # block and made the immediate retry ineffective.
            results, blocked_codes = _fetch_codes(external_driver, live_codes)
            if blocked_codes:
                logger.error(
                    f"  [!] ITF draw still blocked for {tournament_name} "
                    f"after throttled retry: {', '.join(blocked_codes)}"
                )
            return {**cached_results, **results}
        except Exception as e:
            logger.warning(f"  [!] Draw fetch failed for {tournament_name} (shared session): {e}")
        return cached_results

    # Fallback for callers without a shared driver. The HTTP helper already
    # performs its own paced retry, so no browser session is needed here.
    attempt = 1
    best_results = {}
    while True:
        results = {}
        blocked_codes = []
        try:
            results, blocked_codes = _fetch_codes(None, live_codes)
            best_results.update(results)
            if any(best_results.values()) and not blocked_codes:
                return {**cached_results, **best_results}
        except Exception as e:
            logger.warning(f"  [!] Draw fetch failed for {tournament_name} (attempt {attempt}): {e}")

        if blocked_codes and attempt == 1:
            cooldown = random.uniform(6.0, 10.0)
            logger.warning(
                f"  [!] Blocked draw response for {tournament_name}; "
                f"retrying with a fresh session after {cooldown:.1f}s"
            )
            time.sleep(cooldown)
            attempt += 1
            continue

        if blocked_codes:
            break

        if attempt < max_attempts:
            cooldown = random.uniform(10.0, 16.0)
            logger.warning(
                f"  [!] Empty/blocked draw response for {tournament_name}; "
                f"retrying with a fresh session after {cooldown:.1f}s"
            )
            time.sleep(cooldown)
            attempt += 1
            continue

        break

    return {**cached_results, **best_results}


def parse_drawsheet(data, tourney_meta, draw_type, week_offset=0):
    if not data or not isinstance(data, dict):
        return []
    rows = []

    # Fast skip: if round 1 has no ARG player, this draw cannot produce an ARG
    # match later via Q, WC, LL, SE, or bye progression.
    if not _drawsheet_has_arg_in_round1(data):
        return rows

    t_id = tourney_meta.get("tournamentId")
    t_name = tourney_meta.get("tournamentName")
    t_cat = tourney_meta.get("category")
    t_surf = tourney_meta.get("surfaceDesc")
    t_indoor = tourney_meta.get("indoorOrOutDoor", "")
    t_io = "I" if t_indoor == "Indoor" else "O"
    t_nation = tourney_meta.get("hostNation")
    # The drawsheet has no played-on date. Use today's date when no prior observation is available.
    t_date = new_york_today().isoformat()

    ko_groups = data.get("koGroups", [])

    q_map = {}
    if draw_type == "Q":
        seen_q = {}
        for group in ko_groups:
            for rnd in group.get("rounds", []):
                rd = rnd.get("roundDesc")
                rn = rnd.get("roundNumber")
                if rd and rd not in seen_q:
                    seen_q[rd] = int(rn) if isinstance(rn, (int, float)) else 9999
        q_map = {rd: f"QR{i + 1}" for i, (rd, _) in enumerate(sorted(seen_q.items(), key=lambda x: x[1]))}

    def get_p(t):
        ps = t.get("players", [])
        if not ps or not isinstance(ps[0], dict):
            return "Unknown", "", ""
        p = ps[0]
        return (
            p.get("playerId", ""),
            f"{p.get('givenName', '')} {p.get('familyName', '')}".strip(),
            p.get("nationality", ""),
        )

    for group in ko_groups:
        for rnd in group.get("rounds", []):
            r_ds = rnd.get("roundDesc")
            arg_survives_this_round = False
            for match in rnd.get("matches", []):
                try:
                    teams = match.get("teams", [])
                    match_has_arg = False
                    for team in teams:
                        for player in team.get("players", []):
                            if isinstance(player, dict) and str(player.get("nationality") or "").upper() == "ARG":
                                match_has_arg = True
                                break
                        if match_has_arg:
                            break
                    if match_has_arg and match.get("resultStatusCode") == "BYE":
                        arg_survives_this_round = True

                    if match.get("playStatusCode") != "PC" and match.get("resultStatusCode") not in ("WO", "BYE"):
                        continue

                    matchId = match.get("matchId")
                    if len(teams) < 2:
                        continue

                    is_winner_0 = str(teams[0].get("isWinner")).lower() == "true"

                    winner, loser = (teams[0], teams[1]) if is_winner_0 else (teams[1], teams[0])

                    w_id, w_n, w_c = get_p(winner)
                    l_id, l_n, l_c = get_p(loser)

                    w_en = winner.get("entryStatus") or ""
                    w_sd = int(winner["seeding"]) if winner.get("seeding") else ""
                    l_en = loser.get("entryStatus") or ""
                    l_sd = int(loser["seeding"]) if loser.get("seeding") else ""

                    # Score Parsing
                    w_s, l_s = winner.get("scores", []), loser.get("scores", [])
                    parts = []
                    for i in range(max(len(w_s), len(l_s))):
                        ws = w_s[i] if i < len(w_s) else {}
                        ls = l_s[i] if i < len(l_s) else {}
                        if isinstance(ws, dict) and isinstance(ls, dict):
                            sc_w = ws.get("score")
                            sc_l = ls.get("score")
                            if sc_w is not None and sc_l is not None:
                                s = f"{sc_w}-{sc_l}"
                                tb = ws.get("losingScore") or ls.get("losingScore")
                                if tb:
                                    s += f"({tb})"
                                parts.append(s)

                    res = " ".join(parts)
                    status_desc = match.get("resultStatusDesc", "Completed")
                    if status_desc:
                        if "Retired" in status_desc:
                            res += " ret."
                        elif "Defaulted" in status_desc or "Default" in status_desc:
                            res += " def."

                    if match.get("resultStatusCode") == "BYE":
                        res = "-"
                        status_desc = "Bye"
                        l_n = "Bye"
                        l_c = "-"
                    elif match.get("resultStatusCode") == "WO" or not any(char.isdigit() for char in res):
                        res = "W/O"
                        status_desc = "Walkover"
                        if not l_n:
                            l_id = "Unknown"
                            l_n = "Unknown"
                            l_c = "-"

                    if w_c != "ARG" and l_c != "ARG":
                        continue

                    if w_c == "ARG":
                        arg_survives_this_round = True

                    rows.append(
                        {
                            "matchType": "ITF",
                            "matchId": matchId,
                            "date": t_date,
                            "tournamentId": t_id,
                            "tournamentName": t_name,
                            "tournamentCategory": t_cat,
                            "surface": t_surf,
                            "inOrOutdoor": t_io,
                            "tournamentCountry": t_nation,
                            "roundName": q_map.get(r_ds, r_ds) if draw_type == "Q" else r_ds,
                            "draw": draw_type,
                            "result": res,
                            "resultStatusDesc": status_desc,
                            "winnerId": w_id,
                            "winnerEntry": w_en,
                            "winnerSeed": w_sd,
                            "winnerName": w_n,
                            "winnerCountry": w_c,
                            "loserId": l_id,
                            "loserEntry": l_en,
                            "loserSeed": l_sd,
                            "loserName": l_n,
                            "loserCountry": l_c,
                        }
                    )
                except Exception as e:
                    report_run_issue(
                        "itf-loader",
                        "parse drawsheet match",
                        e,
                        severity="partial",
                        context={
                            "tournament_id": str(t_id),
                            "tournament_name": str(t_name or ""),
                            "draw": str(draw_type),
                            "match_id": str(match.get("matchId") or ""),
                        },
                    )
                    continue
            if not arg_survives_this_round:
                break
    return rows


def apply_shared_match_dates(matches, since):
    """Keep the shared feed's first observation when archiving ITF results."""
    origin = os.environ.get("WTARG_API_URL", "").rstrip("/")
    if not origin:
        return
    by_id = {}
    for match in matches:
        key = normalized_identifier(match["tournamentId"]), normalized_identifier(match["matchId"])
        by_id.setdefault(key, []).append(match)

    after = ""
    for _ in range(12):
        try:
            response = requests.get(
                f"{origin}/wtarg/v1/match-history", params={"since": since.isoformat(), "after": after},
                timeout=(3, 5), allow_redirects=False,
            )
            if response.status_code != 200:
                return
            page = response.json()
        except (requests.RequestException, ValueError):
            return
        if not isinstance(page, dict) or not isinstance(page.get("rows"), list):
            return
        for row in page["rows"]:
            if not isinstance(row, dict) or row.get("MATCH_TYPE") != "ITF":
                continue
            key = normalized_identifier(row.get("TOURNAMENT_ID")), normalized_identifier(row.get("_matchId"))
            if key not in by_id:
                continue
            observed_date = row.get("DATE")
            try:
                if date.fromisoformat(observed_date).isoformat() != observed_date:
                    continue
            except (TypeError, ValueError):
                continue
            for match in by_id.pop(key):
                match["date"] = min(match["date"], observed_date)
        cursor = page.get("next")
        if not by_id or not isinstance(cursor, str) or cursor <= after:
            return
        after = cursor


def update_csv_smart(filename, new_data_df, reset_if_not_current_week=False, current_week_start=None,
                     *, correct_existing_dates=True):
    """
    Handles loading, checking dates, deduplicating, and saving.
    """
    file_path = os.path.join(DATA_DIR, filename)

    existing_df = pd.DataFrame()
    file_exists = os.path.exists(file_path)

    if file_exists:
        try:
            existing_df = pd.read_csv(file_path, dtype=str, keep_default_na=False)
        except Exception as e:
            raise DataValidationError(
                component="itf-loader",
                operation="read existing CSV",
                message=f"refusing to replace unreadable {filename}",
                context={"path": file_path, "cause": str(e)},
            ) from e

    # Logic 1: Weekly Reset Check
    if reset_if_not_current_week and file_exists and not existing_df.empty:
        if "date" in existing_df.columns:
            try:
                sample_date_str = existing_df["date"].iloc[0]
                sample_date = datetime.strptime(str(sample_date_str), "%Y-%m-%d").date()
                file_week_start = sample_date - timedelta(days=sample_date.weekday())
                if file_week_start != current_week_start:
                    existing_df = pd.DataFrame()
            except (TypeError, ValueError, IndexError) as e:
                raise DataValidationError(
                    component="itf-loader",
                    operation="validate weekly CSV date",
                    message=f"refusing to reset {filename} after an invalid existing date",
                    context={"path": file_path, "cause": str(e)},
                ) from e
        else:
            logger.error(f"[!] No date column found in {filename}. Resetting file.")
            existing_df = pd.DataFrame()

    # Logic 2: Deduplication (Add only what doesn't exist)
    has_new_matches = not new_data_df.empty
    if not has_new_matches:
        final_df = existing_df
    elif not existing_df.empty:
        existing_ids = set(existing_df.apply(lambda row: source_match_key(row.to_dict(), "itf"), axis=1))
        new_data_df = new_data_df.copy()
        new_data_df["_canonical_key"] = new_data_df.apply(lambda row: source_match_key(row.to_dict(), "itf"), axis=1)
        unique_new_rows = new_data_df[~new_data_df["_canonical_key"].isin(existing_ids)].drop_duplicates(
            subset=["_canonical_key"], keep="last"
        )
        unique_new_rows = unique_new_rows.drop(columns=["_canonical_key"])

        has_new_matches = not unique_new_rows.empty
        final_df = pd.concat([existing_df, unique_new_rows], ignore_index=True) if has_new_matches else existing_df
    else:
        final_df = new_data_df.copy()
        final_df["_canonical_key"] = final_df.apply(lambda row: source_match_key(row.to_dict(), "itf"), axis=1)
        final_df = final_df.drop_duplicates(subset=["_canonical_key"], keep="last")
        final_df = final_df.drop(columns=["_canonical_key"])

    corrected = False
    if filename == "itf_matches_arg.csv" and not final_df.empty and (has_new_matches or correct_existing_dates):
        tournament_ids = final_df["tournamentId"].map(normalized_identifier)
        match_ids = final_df["matchId"].map(normalized_identifier)
        for (tournament_id, match_id), match_date in ITF_MATCH_DATES.items():
            changed = tournament_ids.eq(tournament_id) & match_ids.eq(match_id) & final_df["date"].ne(match_date)
            if not correct_existing_dates:
                changed &= final_df.index >= len(existing_df)
            if changed.any():
                final_df.loc[changed, "date"] = match_date
                corrected = True
    if not has_new_matches and not corrected:
        return

    def _normalize_seed(value):
        if value is None or (hasattr(pd, "isna") and pd.isna(value)):
            return ""
        s = str(value).strip()
        if not s or s.lower() == "nan":
            return ""
        try:
            f = float(s)
            if f.is_integer():
                return str(int(f))
        except (TypeError, ValueError, OverflowError):
            # Non-numeric seeds are legitimate labels and are preserved below.
            return s
        return s

    if has_new_matches:
        for col in ("winnerSeed", "loserSeed"):
            if col in final_df.columns:
                final_df[col] = final_df[col].map(_normalize_seed)

    atomic_write_dataframe(final_df, file_path, index=False, encoding="utf-8-sig")


def _load_cached_tournament_ids():
    """Load ITF tournament IDs from the persistent event-filters cache.

    Returns a dict mapping tournamentKey (lowercase) -> tournamentId (str).
    Used as a fallback when the live Selenium-based ID fetch is blocked.
    """
    if not os.path.exists(ITF_EVENT_FILTERS_CACHE_FILE):
        return {}
    try:
        with open(ITF_EVENT_FILTERS_CACHE_FILE, encoding="utf-8") as f:
            data = json.load(f)
    except (OSError, json.JSONDecodeError) as exc:
        raise DataValidationError(
            component="itf-loader",
            operation="load tournament ID cache",
            message="cannot read existing ITF tournament ID cache",
            context={"path": ITF_EVENT_FILTERS_CACHE_FILE, "cause": str(exc)},
        ) from exc
    if not isinstance(data, dict):
        raise DataValidationError(
            component="itf-loader",
            operation="validate tournament ID cache",
            message="ITF tournament ID cache must contain a JSON object",
            context={"path": ITF_EVENT_FILTERS_CACHE_FILE},
        )
    return {k.lower(): str(v) for k, v in data.items() if v and str(v).strip().lower() not in ("none", "null", "")}


def _load_cached_calendar_tournaments(week_start, week_end, *, required=False):
    """Load ITF tournament entries from the persistent calendar cache that fall
    within [week_start, week_end].  Returns a list of raw tournament dicts in
    the same shape as the live GetCalendar API response so they can be fed
    directly into create_tournament_df().
    """
    if not required and not os.path.exists(ITF_CALENDAR_CACHE_FILE):
        return []
    try:
        with open(ITF_CALENDAR_CACHE_FILE, encoding="utf-8") as f:
            data = expand_itf_calendar_cache(json.load(f))
    except (OSError, json.JSONDecodeError) as exc:
        raise DataValidationError(
            component="itf-loader",
            operation="load calendar cache",
            message="cannot read existing ITF calendar cache",
            context={"path": ITF_CALENDAR_CACHE_FILE, "cause": str(exc)},
        ) from exc
    items = data.get("items", []) if isinstance(data, dict) else (data or [])
    if required and (not isinstance(items, list) or not items):
        raise DataValidationError("itf-loader", "load calendar cache", "Catch-up requires an accepted ITF calendar.")

    results = []
    for item in items:
        if not isinstance(item, dict) or _is_cancelled_tournament(item):
            continue
        start = str(item.get("startDate") or "")[:10]
        if not start:
            continue
        try:
            start_dt = datetime.strptime(start, "%Y-%m-%d").date()
        except ValueError:
            continue
        if week_start <= start_dt <= week_end:
            results.append(item)
    return results


def _archive_itf_matches(matches, since, *, correct_existing_dates=True):
    if not matches:
        logger.info("No new ARG matches found.")
        return
    apply_shared_match_dates(matches, since)
    added_players = sync_itf_players(Path(DATA_DIR) / "player_aliases_wta_itf.json", matches)
    if added_players:
        logger.info(f"Added {added_players} new ITF identities to the canonical player table.")
    update_csv_smart("itf_matches_arg.csv", pd.DataFrame(matches), correct_existing_dates=correct_existing_dates)
    logger.info("CSV update complete.")


def recover_itf_history(targets):
    today = madrid_today()
    starts = [date.fromisoformat(target["startDate"]) for target in targets]
    cached_events = _load_cached_calendar_tournaments(min(starts), max(starts), required=True)
    calendar = create_tournament_df(cached_events)
    events = {} if calendar is None else {
        (str(event["tournamentKey"]).lower(), str(event["startDate"])[:10]): event
        for event in calendar.to_dict("records")
    }
    cached_ids = _load_cached_tournament_ids()
    existing = {(normalized_identifier(row["tournamentId"]), normalized_identifier(row["matchId"]))
                for row in accepted_itf_matches(DATA_DIR)}
    matches = {}
    for target in targets:
        key, start = target["key"], target["startDate"]
        event = events.get((key, start))
        event_id, draw, week = str(target["tournamentId"]), target["draw"], target["week_number"]
        if (event is None or cached_ids.get(key, event_id) != event_id
                or not start <= str(event["endDate"])[:10] < today.isoformat()
                or ("multi-week" in str(event["category"]).lower()) != (week > 0)):
            error = DataValidationError(
                "itf-loader", "validate catch-up draw", "Saved ITF calendar or ID disagrees with the catch-up plan.",
                {"key": key, "draw": draw, "week_number": week},
            )
            record_run_issue("itf-loader", error, severity="degraded")
            continue
        name = event["tournamentName"]
        expected = target.get("match_dates")
        if expected:
            payload, _ = cloudflare_drawsheet(event_id, draw, week, accepted_only=True)
        else:
            stale = get_cached_drawsheet(event_id, draw, week, allow_stale=True)
            payload = stale if drawsheet_is_complete(stale) else fetch_api_data(
                event_id, draw, week_number=week, tournament_name=name, retry_unfinished=True,
            )
        recovered = set()
        for match in parse_drawsheet(payload, {**event, "tournamentId": event_id}, draw, week_offset=max(0, week - 1)):
            match_id = normalized_identifier(match["matchId"])
            if not match_id or (expected and match_id not in expected):
                continue
            recovered.add(match_id)
            if (event_id, match_id) in existing:
                continue
            if expected:
                match["date"] = expected[match_id]
            matches[(event_id, match_id)] = match
        if expected and expected.keys() - recovered:
            _record_draw_outcome(event_id, draw, week, name, severity="degraded",
                                 reason="saved ITF draw did not contain every reported missing match")
        elif not drawsheet_is_complete(payload):
            _record_draw_outcome(event_id, draw, week, name, severity="degraded",
                                 reason="targeted catch-up did not find a completed draw")
    _archive_itf_matches(list(matches.values()), min(starts), correct_existing_dates=False)


def main():
    if target_path := os.environ.get(ITF_GAP_PLAN_ENV):
        recover_itf_history(load_itf_history_targets(target_path))
        return
    update_csv_smart("itf_matches_arg.csv", pd.DataFrame())
    required_start = os.environ.get("WTARG_ITF_MATCH_HISTORY_START")
    window_start, window_end = itf_match_window(
        madrid_today(), date.fromisoformat(required_start) if required_start else None,
    )
    pending = load_result_retries().get("itf", {})

    # Most runs are fully served by disk caches and direct HTTP. Keep Chrome
    # dormant unless a future browser fallback actually accesses it.
    driver = LazyBrowserSession(create_driver)
    try:
        # ITF tournaments in the window are scheduled well in advance, so the
        # year-wide calendar that main.py refreshed on the previous cron run is
        # authoritative here. Read it first and only fall back to a live
        # GetCalendar fetch when the persistent cache is missing (e.g. very
        # first run on a fresh checkout).
        logger.info(f"  ITF calendar window: {window_start} -> {window_end}")
        cached_items = _load_cached_calendar_tournaments(window_start, window_end, required=bool(required_start))
        if (not cached_items and os.getenv("WTARG_ITF_CALENDAR_MODE") != "saved"
                and os.getenv("WTARG_SHARED_CALENDARS_ONLY") != "1"):
            logger.warning("[!] No cached calendar available; falling back to live GetCalendar fetch.")
            live_items = get_itf_calendar_for_range(
                window_start.strftime("%Y-%m-%d"), window_end.strftime("%Y-%m-%d"), driver=driver
            )
            if live_items is None:
                raise PipelineError(
                    component="itf-loader",
                    operation="load calendar window",
                    message="ITF calendar was unavailable and no cached window exists",
                    context={"start": str(window_start), "end": str(window_end)},
                )
            cached_items = live_items

        raw_events = {}
        for t in cached_items:
            key = str(t.get("tournamentKey") or "").strip().lower()
            if key:
                raw_events.setdefault(key, {**t, "tournamentKey": key})
        for key, event in pending.items():
            raw_events.setdefault(key, {**event, "tournamentKey": key})
        raw_data = list(raw_events.values())
        if not raw_data:
            logger.info("  No ITF tournaments are scheduled in this window.")
            raise SystemExit(0)
        logger.info(f"  ITF calendar window: {len(raw_data)} tournaments.")

        tournaments_df = create_tournament_df(raw_data)

        if tournaments_df is None or tournaments_df.empty:
            logger.info("  No eligible ITF tournaments remain after calendar normalization.")
            raise SystemExit(0)

        entry_cache = expand_entry_lists_cache(load_cache(ENTRY_LISTS_CACHE_FILE)) or {}
        tournaments_df, skipped_argless_entries = _filter_tournaments_with_arg_entry_lists(
            tournaments_df,
            {key: rows for key, rows in entry_cache.items() if key.lower() not in pending},
        )
        if skipped_argless_entries:
            logger.debug(
                f"  Skipping {skipped_argless_entries} tournament(s): "
                "published Entry List contains no ARG players."
            )
        if tournaments_df.empty:
            logger.info("  No ITF tournaments with possible ARG participation remain.")
            raise SystemExit(0)

        completed_mask = tournaments_df["tournamentKey"].map(
            lambda key: bool(key and key not in pending and is_draw_completed(_canonical_draw_store_key(key)))
        )
        if completed_mask.any():
            skipped_completed = int(completed_mask.sum())
            logger.debug(f"  Skipping {skipped_completed} completed tournament(s) already marked finished.")
            tournaments_df = tournaments_df.loc[~completed_mask].copy()
        if tournaments_df.empty:
            logger.info("  All ITF tournaments in this window were already completed.")
            raise SystemExit(0)

        # On Friday, next-week tournaments are included in the calendar window
        # for visibility but their draws are intentionally not polled until the
        # weekend. Exclude them before ID resolution so an expected missing ID
        # cannot mark the transaction as partial.
        tournaments_df, skipped_future_week = _filter_tournaments_for_polling(
            tournaments_df,
            today=madrid_today(),
        )
        if skipped_future_week:
            logger.debug(
                f"  Skipping {skipped_future_week} next-week tournament(s) until the weekend before they start."
            )
        if tournaments_df.empty:
            logger.info("  No ITF tournaments are eligible for draw polling today.")
            raise SystemExit(0)

        cached_ids = _load_cached_tournament_ids()
        possible_keys = set(tournaments_df["tournamentKey"])
        tournaments_df, skipped_no_arg = _filter_tournaments_with_possible_arg_draws(
            tournaments_df,
            cached_ids,
        )
        for key in (possible_keys - set(tournaments_df["tournamentKey"])) & pending.keys():
            resolve_tournament_result("itf", key)
        if skipped_no_arg:
            logger.debug(
                f"  Skipping {skipped_no_arg} tournament(s): published qualifying "
                "and main draws contain no ARG players."
            )
        if tournaments_df.empty:
            logger.info("  No ITF tournaments can still produce ARG match history.")
            raise SystemExit(0)

        keys_list = tournaments_df["tournamentKey"].dropna().unique().tolist()

        failed_keys = set()
        json_ids_string = fetch_itf_ids_to_json(keys_list, driver=driver, failed_keys=failed_keys)

        final_df = merge_ids_with_pandas(tournaments_df, json_ids_string)

        # If the live ID fetch returned no results (ITF blocked), fall back to the
        # persistent itf_event_filters_cache.json so we still fetch drawsheets for
        # the current set of known tournaments.
        cached_ids = _load_cached_tournament_ids()
        missing_id_mask = final_df["tournamentId"].isna()
        if missing_id_mask.any() and cached_ids:
            logger.warning(
                f"[!] {missing_id_mask.sum()} tournament(s) missing IDs from live fetch; filling from cache."
            )
            for idx in final_df.index[missing_id_mask]:
                key = str(final_df.at[idx, "tournamentKey"] or "").strip().lower()
                cached_id = cached_ids.get(key)
                if cached_id:
                    with contextlib.suppress(ValueError, TypeError):
                        final_df.at[idx, "tournamentId"] = float(cached_id)

        def _coerce_id(val):
            s = str(val).strip() if val is not None else ""
            if not s or s.lower() in ("none", "nan", "0", "null"):
                return ""
            try:
                return str(int(float(s)))
            except (ValueError, TypeError):
                return ""

        final_df["tournamentId"] = final_df["tournamentId"].apply(_coerce_id)
        _warn_unresolved_tournament_ids(final_df)
        for key in set(final_df.loc[final_df["tournamentId"] == "", "tournamentKey"]) & failed_keys:
            defer_tournament_result("itf", key, raw_events[key])

        regular_ids = {
            str(row.get("tournamentId") or "").strip()
            for _, row in final_df.iterrows()
            if row.get("category") != "ITF Womens Multi-Week Circuit" and str(row.get("tournamentId") or "").strip()
        }
        no_arg_draw_codes = tournament_draw_codes_with_definitive_no_nationality(
            regular_ids,
            "ARG",
        )
        draws_store = expand_draws_store_cache(load_cache(DRAWS_STORE_CACHE_FILE)) or {}
        draws_store = {
            _canonical_draw_store_key(key): value for key, value in draws_store.items() if isinstance(value, dict)
        }

        all_matches = []
        completed_draw_keys = set()
        active_count = 0
        consecutive_empty = 0
        _MAX_CONSECUTIVE_EMPTY = 2  # Recreate session after this many all-empty results

        def _week_key(t):
            raw = str(t.get("startDate") or "")[:10]
            try:
                d = datetime.strptime(raw, "%Y-%m-%d").date()
                return d - timedelta(days=d.weekday())
            except ValueError:
                return raw

        tournaments_list = final_df.to_dict("records")

        from itertools import groupby

        tournaments_list.sort(key=_week_key)
        week_groups = [list(g) for _, g in groupby(tournaments_list, key=_week_key)]
        for group_idx, week_group in enumerate(week_groups):
            if group_idx > 0:
                logger.debug("  Sleeping 35s before next week's tournaments...")
                time.sleep(35)
            random.shuffle(week_group)
            for tourney in week_group:
                tId = tourney.get("tournamentId")
                tName = tourney.get("tournamentName")
                tCategory = tourney.get("category", "")
                event_key = tourney["tournamentKey"]

                if tCategory and str(tCategory).strip().startswith("Tier"):
                    continue

                if not tId or pd.isna(tId) or str(tId) == "":
                    logger.debug(f"  Skipping {tName} — no tournament ID")
                    continue

                is_multiweek = tCategory == "ITF Womens Multi-Week Circuit"

                requested_codes = ["Q", "M"]
                completed_codes = set()
                if not is_multiweek and event_key not in pending:
                    cached_draw_entry = draws_store.get(_canonical_draw_store_key(tourney.get("tournamentKey"))) or {}
                    cached_draws = cached_draw_entry.get("draws") if isinstance(cached_draw_entry, dict) else {}
                    if _draw_is_complete((cached_draws or {}).get("QS"), is_qualifying=True):
                        completed_codes.add("Q")
                    if _draw_is_complete((cached_draws or {}).get("MDS")):
                        completed_codes.add("M")
                    if completed_codes:
                        logger.debug(
                            f"  Reusing completed {', '.join(sorted(completed_codes))} draw cache for {tName}"
                        )
                if not is_multiweek:
                    excluded_codes = no_arg_draw_codes.get(str(tId), set())
                    requested_codes = [code for code in requested_codes if code not in excluded_codes]
                if not requested_codes:
                    if event_key in pending:
                        resolve_tournament_result("itf", event_key)
                    logger.debug(f"  Skipping {tName} — its published draws contain no ARG players")
                    continue

                active_count += 1
                tourney_matches_before = len(all_matches)
                _DRAW_FETCH_GAPS.discard(str(tId))
                fetched_draws = False

                if is_multiweek:
                    for week in range(1, 11):
                        has_data_this_week = False

                        draw_payloads = fetch_tournament_draw_data(
                            tId,
                            tName,
                            requested_codes,
                            week_number=week,
                            max_attempts=1,
                            external_driver=driver,
                            skip_live_codes=completed_codes,
                        )
                        fetched_draws |= all(draw_payloads.get(code) for code in requested_codes)

                        for code in requested_codes:
                            json_data = draw_payloads.get(code)

                            if json_data:
                                parsed = parse_drawsheet(json_data, tourney, code, week_offset=(week - 1))
                                if parsed:
                                    all_matches.extend(parsed)
                                    has_data_this_week = True
                            else:
                                logger.debug(f"  [!] No data returned for {tName} (id={tId}, code={code}, week={week})")

                        if not has_data_this_week:
                            break
                else:
                    draw_payloads = fetch_tournament_draw_data(
                        tId,
                        tName,
                        requested_codes,
                        week_number=0,
                        max_attempts=1,
                        external_driver=driver,
                        skip_live_codes=completed_codes,
                    )
                    fetched_draws = all(draw_payloads.get(code) for code in requested_codes)

                    for code in requested_codes:
                        json_data = draw_payloads.get(code)

                        if json_data:
                            parsed = parse_drawsheet(json_data, tourney, code, week_offset=0)
                            all_matches.extend(parsed)
                        else:
                            logger.debug(f"  [!] No data returned for {tName} (id={tId}, code={code})")

                    main_draw = draw_payloads.get("M")
                    if (
                        main_draw
                        and all(draw_payloads.get(code) for code in requested_codes)
                        and ("Q" not in requested_codes or drawsheet_is_complete(draw_payloads.get("Q")))
                        and drawsheet_is_complete_for_nationality(main_draw, "ARG")
                    ):
                        completed_draw_keys.add(_canonical_draw_store_key(tourney.get("tournamentKey")))

                added = len(all_matches) - tourney_matches_before
                logger.debug(f"  {tName} (id={tId}): {added} ARG matches found")

                if str(tId) in _DRAW_FETCH_GAPS:
                    defer_tournament_result("itf", event_key, {**raw_events[event_key], "tournamentId": tId})
                elif fetched_draws and event_key in pending:
                    resolve_tournament_result("itf", event_key)

                got_any_draw = any(draw_payloads.values())
                if got_any_draw:
                    consecutive_empty = 0
                else:
                    consecutive_empty += 1
                    if consecutive_empty >= _MAX_CONSECUTIVE_EMPTY:
                        logger.warning(
                            f"  [!] {consecutive_empty} consecutive empty results — refreshing browser session."
                        )
                        driver.reset()
                        consecutive_empty = 0

                time.sleep(random.uniform(5.0, 10.0))

        logger.info(f"Tournaments processed: {active_count}, total ARG matches found: {len(all_matches)}")

    finally:
        _quit_driver(driver)

    save_json_file(ITF_BLOCKED_RESPONSES_FILE, ITF_BLOCKED_RESPONSES)

    if all_matches:
        retry_starts = (date.fromisoformat(event["startDate"][:10]) for event in pending.values())
        _archive_itf_matches(all_matches, min(window_start, *retry_starts) if pending else window_start)
    else:
        logger.info("No new ARG matches found — CSV not updated.")

    for draw_key in completed_draw_keys:
        mark_draw_completed(draw_key)
    if completed_draw_keys:
        logger.debug(f"Marked {len(completed_draw_keys)} tournament(s) complete for ARG match history.")


if __name__ == "__main__":
    from pipeline_transaction import run_current_script_transaction, transaction_is_active

    if not transaction_is_active():
        raise SystemExit(run_current_script_transaction(__file__))
    main()
