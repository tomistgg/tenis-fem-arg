import csv
import hashlib
import json
import os
import sys
from datetime import date, datetime, timedelta
from pathlib import Path

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))

from canonical_data import sync_wta_players
from cloudflare.shared_wta import shared_rankings_only
from config import PLAYER_ALIASES_WTA_ITF_FILE, WTA_RANKINGS_CSV
from pipeline_errors import PipelineError
from ranking_publication import (
    ACCEPTED_RANKING_STATUSES,
    PUBLICATION_CUTOFF_LABEL,
    load_ranking_status,
    publication_window_is_open,
    ranking_is_valid,
)
from run_state import report_run_issue
from runtime_logging import get_logger
from time_utils import madrid_now
from transactional_io import atomic_write_csv
from utils import save_json_file
from wta import get_rankings, shared_wta_ranking_rows

logger = get_logger("weekly-ranking")
RANKINGS_CSV = WTA_RANKINGS_CSV
CSV_FIELDNAMES = ["week_date", "id", "rank", "points", "player", "country", "dob"]
RANKING_SIGNATURE_FIELDS = ("id", "rank", "points")
RANKING_STATUS_FILE = os.path.join(os.path.dirname(RANKINGS_CSV), "wta_ranking_refresh_status.json")
MAX_RECHECK_ROW_DROP_FRACTION = 0.05


def load_csv_by_date():
    """Load CSV into a dict: date_str -> list of row dicts."""
    by_date = {}
    if not os.path.exists(RANKINGS_CSV):
        return by_date
    with open(RANKINGS_CSV, encoding="utf-8") as f:
        for row in csv.DictReader(f):
            d = row["week_date"]
            by_date.setdefault(d, []).append(row)
    return by_date


def csv_date_is_complete(rows):
    """Return True when every row is populated and the natural key is unique."""
    if not rows:
        return False
    ids = [str(row.get("id") or "").strip() for row in rows]
    return (
        all(ids)
        and len(ids) == len(set(ids))
        and all(str(row.get("points") or "").strip() for row in rows)
        and all(str(row.get("dob") or "").strip() for row in rows)
    )


def csv_is_sorted(by_date):
    return sorted(by_date) == list(by_date)


def ranking_signature(rows):
    """Return a stable signature for the ranked players and their points."""
    content = sorted(
        tuple(str(row.get(field) or "").strip() for field in RANKING_SIGNATURE_FIELDS) for row in rows or []
    )
    encoded = json.dumps(content, ensure_ascii=False, separators=(",", ":"))
    return hashlib.sha256(encoded.encode("utf-8")).hexdigest()


def load_status():
    return load_ranking_status(Path(RANKING_STATUS_FILE).parent)


def save_status(status):
    current = load_status()
    if current == status:
        return False
    save_json_file(RANKING_STATUS_FILE, status)
    return True


def now_madrid():
    return madrid_now()


def rewrite_csv(by_date):
    """Rewrite the entire CSV sorted by (week_date, rank)."""
    output_rows = []
    for d in sorted(by_date):
        rows = by_date[d]
        try:
            rows_sorted = sorted(rows, key=lambda r: int(r.get("rank") or 0))
        except (ValueError, TypeError):
            rows_sorted = rows
        output_rows.extend({key: row.get(key, "") for key in CSV_FIELDNAMES} for row in rows_sorted)
    atomic_write_csv(
        RANKINGS_CSV,
        CSV_FIELDNAMES,
        output_rows,
        encoding="utf-8",
    )


def fetch_from_api(date_str):
    """Fetch one ranking week as CSV rows, using accepted snapshots on scheduled runs."""
    shared_rows = shared_wta_ranking_rows(date_str)
    if shared_rows or shared_rankings_only():
        return shared_rows
    logger.debug(f"  Fetching from API for {date_str}...")
    try:
        data = get_rankings(date_str)
    except Exception as e:
        report_run_issue(
            "wta-rankings",
            "fetch weekly ranking",
            e,
            severity="degraded",
            context={"week_date": date_str, "fallback": "existing ranking"},
        )
        logger.debug(f"  Error fetching rankings for {date_str}: {e}")
        return []
    if not data:
        report_run_issue(
            "wta-rankings",
            "fetch weekly ranking",
            PipelineError(
                component="wta-rankings",
                operation="fetch weekly ranking",
                message="WTA ranking source returned no rows",
                context={"week_date": date_str, "fallback": "existing ranking"},
            ),
            severity="degraded",
        )
        logger.warning(f"  Could not fetch rankings for {date_str}.")
        return []
    logger.debug(f"  Fetched {len(data)} players.")
    return [
        {
            "week_date": date_str,
            "id": p.get("Id", ""),
            "rank": p.get("Rank", ""),
            "points": p.get("Points", ""),
            "player": (p.get("OfficialPlayer") or (p.get("Player", "") or "").title()).strip(),
            "country": p.get("Country", ""),
            "dob": p.get("DOB", ""),
        }
        for p in data
    ]


def main():
    by_date = load_csv_by_date()
    publication_now = now_madrid()
    this_monday = str(publication_now.date() - timedelta(days=publication_now.weekday()))
    previous_monday = str(date.fromisoformat(this_monday) - timedelta(days=7))
    status_before = load_status()
    needs_rewrite = False

    # Accepted rankings remain publishable while bounded follow-up checks run.
    status_is_accepted = (
        status_before.get("requested_date") == this_monday
        and status_before.get("status") in ACCEPTED_RANKING_STATUSES
        and ranking_is_valid(by_date.get(this_monday))
    )
    publication_is_open = publication_window_is_open(publication_now)
    try:
        last_checked_at = datetime.fromisoformat(status_before.get("last_checked_at", ""))
        if last_checked_at.tzinfo is None:
            last_checked_at = None
    except (TypeError, ValueError):
        last_checked_at = None
    daily_cutoff = publication_now.replace(hour=12, minute=0, second=0, microsecond=0)
    shared_only = shared_rankings_only()
    daily_mode = not shared_only and os.environ.get("WTARG_DAILY_RANKINGS") == "1"
    retry_due = (
        status_is_accepted
        and publication_now.weekday() <= 4
        and (status_before.get("status") == "confirmed_frozen" or publication_now.weekday() == 4)
        and publication_now >= daily_cutoff
        and (last_checked_at is None or last_checked_at < daily_cutoff)
    )
    if daily_mode:
        try:
            last_attempt = datetime.fromisoformat(status_before.get("daily_last_attempt_at", ""))
            if last_attempt.tzinfo is None or last_attempt > publication_now:
                last_attempt = None
        except (TypeError, ValueError):
            last_attempt = None
        last_attempt = last_attempt or last_checked_at
        checked_today = last_attempt is not None and last_attempt.astimezone(publication_now.tzinfo).date() == (
            publication_now.date()
        )
        # A frozen first publication before noon still gets its existing late-publication follow-up.
        frozen_followup = (status_before.get("status") == "confirmed_frozen" and publication_now.weekday() <= 4
                           and (last_attempt is None or last_attempt < daily_cutoff))
        retry_due = status_is_accepted and publication_now >= daily_cutoff and (not checked_today or frozen_followup)

    if shared_only:
        # Pick up an accepted week or correction missed before the Monday rollover.
        saved = by_date.get(previous_monday)
        if status_before.get("requested_date") != this_monday or not ranking_is_valid(saved):
            previous_rows = fetch_from_api(previous_monday)
            if previous_rows and previous_rows != saved and len(previous_rows) >= len(saved or []) * (
                1 - MAX_RECHECK_ROW_DROP_FRACTION
            ):
                sync_wta_players(Path(PLAYER_ALIASES_WTA_ITF_FILE), previous_rows)
                by_date[previous_monday] = previous_rows
                needs_rewrite = True
        retry_due = status_is_accepted and publication_is_open

    # --- Step 1: re-fetch CSV dates missing points/dob ---
    for date_str in sorted(by_date):
        if shared_only or daily_mode:
            # File history is immutable recovery evidence, not a queue of historical API repairs.
            continue
        # Step 2 exclusively owns an unaccepted current week so that the generic
        # repair pass cannot fetch or publish it before Monday 10:00 Madrid time.
        if date_str == this_monday and not status_is_accepted:
            continue
        if csv_date_is_complete(by_date[date_str]):
            continue
        logger.warning(f"CSV for {date_str} is incomplete. Re-fetching...")
        rows = fetch_from_api(date_str)
        if rows and ranking_is_valid(rows):
            added = sync_wta_players(Path(PLAYER_ALIASES_WTA_ITF_FILE), rows)
            if added:
                logger.info(f"  Added {added} new WTA identities to the canonical player table.")
            by_date[date_str] = rows
            needs_rewrite = True

    # --- Step 2: validate this week's ranking against last week ---
    if not status_is_accepted or retry_due:
        current_rows = by_date.get(this_monday) or []
        previous_rows = by_date.get(previous_monday) or []

        if not publication_is_open:
            # Never expose an unaccepted current-week copy before the first
            # refresh at or after Monday 10:00 Madrid time.
            if this_monday in by_date:
                by_date.pop(this_monday, None)
                needs_rewrite = True
            status = {
                "requested_date": this_monday,
                "previous_date": previous_monday,
                "status": "pending_publication",
                "comparison": "not_checked_before_cutoff",
                "cutoff": PUBLICATION_CUTOFF_LABEL,
                "message": "Waiting until Monday 10:00 Europe/Madrid before checking the new WTA ranking.",
            }
            logger.info(status["message"])
        else:
            source = "Cloudflare snapshot" if shared_only else "WTA ranking"
            logger.info("Checking the %s for %s.", source, this_monday)
            rows = fetch_from_api(this_monday)

            if rows and not ranking_is_valid(rows):
                logger.warning(f"Rejected incomplete/invalid ranking response for {this_monday}.")
                rows = []
            if rows and status_is_accepted and len(rows) < len(current_rows) * (1 - MAX_RECHECK_ROW_DROP_FRACTION):
                logger.warning(
                    "Rejected ranking recheck for %s: only %d of %d accepted rows returned.",
                    this_monday,
                    len(rows),
                    len(current_rows),
                )
                rows = []

            if rows and shared_only and status_is_accepted and current_rows == rows:
                status = status_before
            elif rows:
                added = sync_wta_players(Path(PLAYER_ALIASES_WTA_ITF_FILE), rows)
                if added:
                    logger.info(f"Added {added} new WTA identities to the canonical player table.")
                same_as_previous = bool(previous_rows) and ranking_signature(rows) == ranking_signature(previous_rows)
                new_status = "confirmed_frozen" if same_as_previous else "confirmed_changed"
                if current_rows != rows:
                    by_date[this_monday] = rows
                    needs_rewrite = True
                status = {
                    "requested_date": this_monday,
                    "previous_date": previous_monday,
                    "status": new_status,
                    "comparison": "same_as_previous_week" if same_as_previous else "different_from_previous_week",
                    "cutoff": PUBLICATION_CUTOFF_LABEL,
                    "last_checked_at": publication_now.isoformat(),
                    "message": (
                        "Ranking unchanged after the publication cutoff."
                        if same_as_previous
                        else "New WTA ranking accepted after the publication cutoff."
                    ),
                }
                logger.info(status["message"])
            elif status_is_accepted:
                # A failed recheck must not retract an already accepted week.
                status = dict(status_before)
                logger.warning("Ranking unavailable; retaining the accepted week and retrying later.")
            else:
                # A failed post-cutoff check is not an accepted update. Remove
                # any unconfirmed current copy and retry on a later run.
                if this_monday in by_date:
                    by_date.pop(this_monday, None)
                    needs_rewrite = True
                status = {
                    "requested_date": this_monday,
                    "previous_date": previous_monday,
                    "status": "pending_publication",
                    "comparison": "unavailable",
                    "cutoff": PUBLICATION_CUTOFF_LABEL,
                    "message": (
                        "No valid current-week WTA ranking was returned; retaining last week's ranking "
                        "and retrying later."
                    ),
                }
                logger.info(status["message"])
            if daily_mode:
                status["daily_last_attempt_at"] = publication_now.isoformat()
        save_status(status)
    else:
        logger.debug(f"This week's ranking already accepted as {status_before.get('status')}; next check is not due.")

    # --- Step 3: check CSV is sorted ---
    if not needs_rewrite and not csv_is_sorted(by_date):
        logger.warning("CSV is out of order. Rewriting to sort.")
        needs_rewrite = True

    # --- Step 4: rewrite CSV if anything changed ---
    if needs_rewrite:
        logger.debug("Rewriting CSV...")
        rewrite_csv(by_date)
        logger.info("Done. CSV rewritten sorted by date and rank.")
    else:
        logger.info("CSV is up to date.")


if __name__ == "__main__":
    from pipeline_transaction import run_current_script_transaction, transaction_is_active

    if transaction_is_active():
        main()
    else:
        raise SystemExit(run_current_script_transaction(__file__))
