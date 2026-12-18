"""One shared WTA tournament calendar for every pipeline consumer."""

from __future__ import annotations

import json
import os
import re
from datetime import date, timedelta

from cloudflare.shared_wta import shared_wta_snapshot
from http_client import get_with_retry
from pipeline_errors import DataValidationError, PipelineError
from run_state import report_run_issue
from runtime_logging import get_logger
from runtime_paths import DATA_DIR
from time_utils import madrid_today, parse_utc_timestamp, utc_now, utc_timestamp
from utils import (
    dumps_wta_full_calendar_cache,
    expand_tstrength_cache,
    expand_wta_calendar_cache,
    get_cache_file_meta,
    get_cache_timestamp,
    save_json_file,
    set_cache_file_meta,
)

logger = get_logger("wta-calendar")

WTA_CALENDAR_URL = "https://api.wtatennis.com/tennis/tournaments/"
WTA_CALENDAR_CACHE_FILE = os.path.join(DATA_DIR, "wta_full_calendar_cache.json")
TSTRENGTH_CACHE_FILE = os.path.join(DATA_DIR, "tstrength_cache.json")
WTA_CALENDAR_TTL_SECONDS = 3 * 60 * 60
WTA_CALENDAR_LOOKBACK_DAYS = 28

WTA_CALENDAR_HEADERS = {
    "accept": "application/json",
    "account": "wta",
    "origin": "https://www.wtatennis.com",
    "referer": "https://www.wtatennis.com/",
    "user-agent": (
        "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
        "AppleWebKit/537.36 (KHTML, like Gecko) Chrome/145.0.0.0 Safari/537.36"
    ),
}

_attempted_without_run_id = False


def _tstrength_required_calendar_start(current):
    """Preserve tournament-strength catch-up after an unusually long run gap."""
    january_first = date(current.year, 1, 1)
    try:
        with open(TSTRENGTH_CACHE_FILE, encoding="utf-8") as handle:
            entries = expand_tstrength_cache(json.load(handle))
    except (FileNotFoundError, OSError, UnicodeError, json.JSONDecodeError, TypeError, ValueError):
        return january_first

    latest_start = None
    for entry in entries or []:
        if not isinstance(entry, dict) or str(entry.get("year") or "") != str(current.year):
            continue
        try:
            player_count = int(entry.get("playerCount") or 0)
        except (TypeError, ValueError):
            continue
        if player_count <= 0:
            continue
        try:
            start = date.fromisoformat(str(entry.get("startDate") or "")[:10])
        except (TypeError, ValueError):
            continue
        if latest_start is None or start > latest_start:
            latest_start = start

    if latest_start is None:
        return january_first
    return max(january_first, latest_start - timedelta(days=21))


def canonical_wta_calendar_range(today=None):
    """Return shared-cache coverage from the lookback through the end of next year."""
    current = today or madrid_today()
    normal_start = current - timedelta(days=WTA_CALENDAR_LOOKBACK_DAYS)
    if current.year >= 2027 and current.month <= 2:
        normal_start = date(current.year - 1, 10, 1)
    recovery_start = _tstrength_required_calendar_start(current)
    return (
        min(normal_start, recovery_start).isoformat(),
        date(current.year + 1, 12, 31).isoformat(),
    )


def filter_wta_calendar(items, from_date, to_date, *, exclude_levels=()):
    excluded = {str(level or "").strip().casefold() for level in exclude_levels}
    result = []
    for tournament in items or []:
        if not isinstance(tournament, dict):
            continue
        start_date = str(tournament.get("startDate") or "")[:10]
        tournament_group = tournament.get("tournamentGroup")
        metadata = tournament_group.get("metadata") if isinstance(tournament_group, dict) else None
        season = str(tournament.get("year") or start_date[:4])
        cancelled_seasons = metadata.get("cancelledSeasons") if isinstance(metadata, dict) else ""
        if season in re.findall(r"\b\d{4}\b", str(cancelled_seasons or "")):
            continue
        level = str(tournament.get("level") or "").strip().casefold()
        if from_date <= start_date <= to_date and level not in excluded:
            result.append(tournament)
    return result


def _load_calendar_payload():
    try:
        with open(WTA_CALENDAR_CACHE_FILE, encoding="utf-8") as handle:
            payload = expand_wta_calendar_cache(json.load(handle))
        return payload if isinstance(payload, dict) else {}
    except FileNotFoundError:
        return {}
    except (OSError, UnicodeError, json.JSONDecodeError, TypeError, ValueError) as exc:
        report_run_issue(
            "wta-calendar",
            "load shared calendar cache",
            exc,
            severity="degraded",
            context={"path": WTA_CALENDAR_CACHE_FILE},
        )
        return {}


def _payload_covers(payload, from_date, to_date):
    return bool(payload.get("from", "") <= from_date and payload.get("to", "") >= to_date)


def _payload_is_fresh(payload):
    fetched_at_text = get_cache_timestamp(WTA_CALENDAR_CACHE_FILE, payload=payload)
    if not fetched_at_text:
        return False
    try:
        fetched_at = parse_utc_timestamp(fetched_at_text)
    except (TypeError, ValueError):
        return False
    return (utc_now() - fetched_at).total_seconds() <= WTA_CALENDAR_TTL_SECONDS


def _calendar_was_attempted_this_run(payload):
    run_id = os.environ.get("WTARG_RUN_ID", "").strip()
    return bool(run_id and payload.get("lastAttemptRunId") == run_id)


def _save_calendar_payload(payload):
    save_json_file(
        WTA_CALENDAR_CACHE_FILE,
        payload,
        formatter=dumps_wta_full_calendar_cache,
    )


def _record_failed_attempt(payload, from_date, to_date):
    global _attempted_without_run_id

    attempted_at = utc_timestamp()
    run_id = os.environ.get("WTARG_RUN_ID", "").strip()
    updated = dict(payload)
    updated.setdefault("from", from_date)
    updated.setdefault("to", to_date)
    updated.setdefault("items", [])
    updated["lastAttemptAt"] = attempted_at
    if run_id:
        updated["lastAttemptRunId"] = run_id
    else:
        _attempted_without_run_id = True
    _save_calendar_payload(updated)
    set_cache_file_meta(
        WTA_CALENDAR_CACHE_FILE,
        lastAttemptAt=attempted_at,
        lastAttemptRunId=run_id or None,
    )
    return updated


def _fetch_calendar_once(from_date, to_date, component):
    items = []
    page = 0
    while True:
        response = get_with_retry(
            WTA_CALENDAR_URL,
            component=component,
            attempts=4,
            headers=WTA_CALENDAR_HEADERS,
            params={
                "page": page,
                "pageSize": 500,
                "excludeLevels": "ITF",
                "from": from_date,
                "to": to_date,
            },
            timeout=(10, 20),
            failure_status="degraded",
        )
        data = response.json()
        batch = data.get("content", []) if isinstance(data, dict) else []
        if not isinstance(batch, list) or not batch:
            raise ValueError("WTA calendar returned an empty or incomplete response")
        page_info = data.get("pageInfo") or {}
        if int(page_info.get("page", page)) != page:
            raise ValueError("WTA calendar returned the wrong page")
        items.extend(batch)
        # The API caps pages at 100 even when pageSize=500; numPages can remain zero.
        expected_total = int(page_info.get("numEntries") or len(items))
        if len(items) >= expected_total and data.get("last") is not False:
            return items
        if len(items) >= 500:
            raise ValueError("WTA calendar exceeded the shared 500-tournament request")
        page += 1


def get_shared_wta_calendar(
    from_date=None,
    to_date=None,
    *,
    exclude_levels=(),
    component="wta-calendar",
    force_refresh=False,
    cached_only=False,
):
    """Return one cached calendar, filtered locally for a consumer's window.

    The first caller in a run may refresh the canonical broad range. All later
    callers—including child processes—reuse the resulting file. A failed first
    attempt is also recorded by run ID so the pipeline does not hammer the same
    endpoint repeatedly during that execution.
    """
    shared_only = os.getenv("WTARG_SHARED_CALENDARS_ONLY") == "1"
    default_from, default_to = canonical_wta_calendar_range()
    requested_from = str(from_date or default_from)[:10]
    requested_to = str(to_date or default_to)[:10]
    fetch_from = min(default_from, requested_from)
    fetch_to = max(default_to, requested_to)

    payload = _load_calendar_payload()
    cached_items = payload.get("items") if isinstance(payload.get("items"), list) else []
    if cached_only:
        if not cached_items or not _payload_covers(payload, requested_from, requested_to):
            raise DataValidationError(
                component, "reuse WTA calendar", "The accepted calendar does not cover the window.",
            )
        return filter_wta_calendar(cached_items, requested_from, requested_to, exclude_levels=exclude_levels)
    if (
        not force_refresh
        and cached_items
        and _payload_covers(payload, fetch_from, fetch_to)
        and _payload_is_fresh(payload)
    ):
        return filter_wta_calendar(
            cached_items,
            requested_from,
            requested_to,
            exclude_levels=exclude_levels,
        )

    if _calendar_was_attempted_this_run(payload) or (
        not os.environ.get("WTARG_RUN_ID", "").strip() and _attempted_without_run_id
    ):
        logger.warning("Reusing cached WTA calendar after this run's single refresh attempt.")
        return filter_wta_calendar(
            cached_items,
            requested_from,
            requested_to,
            exclude_levels=exclude_levels,
        )

    logger.info(f"Refreshing shared WTA calendar ({fetch_from} to {fetch_to})...")
    shared = shared_wta_snapshot("calendar")
    shared_items = None
    if (shared.get("schema_version") == 2 and isinstance(shared.get("items"), list) and shared["items"]
            and _payload_covers(shared, fetch_from, fetch_to)):
        shared_items = [item for item in shared["items"] if isinstance(item, dict)
                        and fetch_from <= str(item.get("startDate") or "")[:10] <= fetch_to]
    try:
        if shared_items is None and shared_only:
            raise ValueError("The saved Cloudflare WTA calendar does not cover the requested date range.")
        items = shared_items if shared_items is not None else _fetch_calendar_once(fetch_from, fetch_to, component)
    except Exception as exc:
        payload = _record_failed_attempt(payload, fetch_from, fetch_to)
        cached_items = payload.get("items") if isinstance(payload.get("items"), list) else []
        if cached_items and (not shared_only or _payload_covers(payload, requested_from, requested_to)):
            if not isinstance(exc, PipelineError):
                report_run_issue(
                    component,
                    "fetch shared WTA calendar",
                    exc,
                    severity="degraded",
                    context={"fallback": "cached calendar"},
                )
            logger.warning("Using cached WTA calendar after the shared refresh failed.")
        else:
            report_run_issue(
                component,
                "fetch shared WTA calendar",
                exc,
                severity="partial",
                context={"fallback": None},
            )
        return filter_wta_calendar(
            cached_items,
            requested_from,
            requested_to,
            exclude_levels=exclude_levels,
        )

    attempted_at = utc_timestamp()
    fetched_at = shared.get("fetched_at", attempted_at) if shared_items is not None else attempted_at
    run_id = os.environ.get("WTARG_RUN_ID", "").strip()
    payload = {
        "from": fetch_from,
        "to": fetch_to,
        "fetchedAt": fetched_at,
        "lastAttemptAt": attempted_at,
        "items": items,
    }
    if run_id:
        payload["fetchedRunId"] = run_id
        payload["lastAttemptRunId"] = run_id
    _save_calendar_payload(payload)
    set_cache_file_meta(
        WTA_CALENDAR_CACHE_FILE,
        fetchedAt=fetched_at,
        lastAttemptAt=attempted_at,
        fetchedRunId=run_id or None,
        lastAttemptRunId=run_id or None,
        **{"from": fetch_from, "to": fetch_to},
    )
    return filter_wta_calendar(
        items,
        requested_from,
        requested_to,
        exclude_levels=exclude_levels,
    )


def refresh_wta_calendar_for_publication() -> None:
    from data_quality import load_quality_policy

    max_age_days = load_quality_policy().cache_freshness[os.path.basename(WTA_CALENDAR_CACHE_FILE)]
    # Leave a day for later scheduled runs to retry before the publication limit.
    refresh_after = timedelta(days=max_age_days - 1)
    metadata = get_cache_file_meta(WTA_CALENDAR_CACHE_FILE)
    try:
        age = utc_now() - parse_utc_timestamp(metadata.get("fetchedAt"))
    except ValueError:
        pass
    else:
        if timedelta(0) <= age < refresh_after:
            return
    get_shared_wta_calendar(force_refresh=True)


if __name__ == "__main__":
    refresh_wta_calendar_for_publication()
