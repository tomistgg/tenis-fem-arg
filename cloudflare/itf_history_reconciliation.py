"""Compare accepted ITF singles history with the Worker's saved results and draw status."""

import csv
import json
import re
from collections import Counter, defaultdict
from datetime import date, timedelta
from pathlib import Path

from canonical_data import normalized_identifier

ITF_GAP_PLAN = "itf-history-targets.json"
ITF_GAP_PLAN_ENV = "WTARG_ITF_HISTORY_TARGETS"
_SCOPE = re.compile(r"(\d{4}-\d{2}-\d{2}):itf:([1-9]\d{0,14}):([MQ])([012])")
_EVENT_KEY = re.compile(r"w-itf-[a-z]{3}-\d{4}-\d{1,6}")
_DRAW_CODES = {"MDS": "M", "QS": "Q"}
_EVENT_ID = re.compile(r"[1-9]\d{0,14}")


def _week_start(day):
    return day - timedelta(days=day.weekday())


def _draw_week(start, week):
    return _week_start(start + timedelta(weeks=max(0, (week or 0) - 1)))


def _identity(event_id, match_id):
    event_id = normalized_identifier(event_id)
    match_id = normalized_identifier(match_id)
    return (event_id, match_id) if event_id and match_id else None


def _score(value):
    return " ".join(str(value or "").casefold().split()).replace("ret.", "ret").replace("def.", "def")


def accepted_itf_matches(data_dir):
    with (Path(data_dir) / "itf_matches_arg.csv").open(encoding="utf-8-sig", newline="") as source:
        rows = csv.DictReader(source)
        required = {"matchType", "tournamentId", "matchId", "date", "draw", "result", "tournamentName"}
        if not required.issubset(rows.fieldnames or ()):
            raise ValueError("The accepted ITF match archive is missing required columns.")
        return list(rows)


def verify_itf_history_append(before_dir, after_dir):
    """Prevent targeted recovery from removing or changing any accepted dates and scores."""
    def records(data_dir):
        return Counter(
            (row["matchType"], row["draw"], row["tournamentId"], row["matchId"], row["date"], row["result"])
            for row in accepted_itf_matches(data_dir)
        )

    before = records(before_dir)
    after = records(after_dir)
    if before - after:
        raise ValueError("Targeted ITF recovery changed or removed an accepted match.")
    added = after - before
    if any(key[:2] not in {("ITF", "M"), ("ITF", "Q")} for key in added):
        raise ValueError("Targeted ITF recovery added a row outside singles history.")
    return {"preserved": before.total(), "added_main": sum(count for key, count in added.items() if key[1] == "M"),
            "added_qualifying": sum(count for key, count in added.items() if key[1] == "Q")}


def load_itf_history_targets(path):
    with Path(path).open(encoding="utf-8") as source:
        plan = json.load(source)
    targets = plan.get("targets") if isinstance(plan, dict) else None
    if not isinstance(targets, list) or not targets:
        raise ValueError("ITF results catch-up requires a nonempty draw plan.")
    for row in targets:
        if (not isinstance(row, dict) or not _EVENT_KEY.fullmatch(str(row.get("key") or ""))
                or not _EVENT_ID.fullmatch(str(row.get("tournamentId") or ""))
                or row.get("draw") not in ("M", "Q") or type(row.get("week_number")) is not int
                or row["week_number"] not in (0, 1, 2)):
            raise ValueError("Invalid ITF singles draw in the results catch-up plan.")
        if date.fromisoformat(str(row.get("startDate"))).isoformat() != row["startDate"]:
            raise ValueError("Invalid tournament date in the ITF results catch-up plan.")
        if "match_dates" in row:
            dates = row["match_dates"]
            if not isinstance(dates, dict) or not dates or any(
                not _EVENT_ID.fullmatch(match_id) or not isinstance(played, str)
                or date.fromisoformat(played).isoformat() != played for match_id, played in dates.items()
            ):
                raise ValueError("Invalid match dates in the ITF results catch-up plan.")
    return targets


def _worker_results(read, since):
    params = {"updatedSince": f"{since.isoformat()}T00:00:00.000Z"}
    results = {}
    previous_cursor = ""
    for _ in range(32):
        page = read("/wtarg/v1/match-history", params)
        through = page.get("through")
        events = page.get("events")
        if not isinstance(through, str) or through != params.get("through", through) or not isinstance(events, list):
            raise ValueError("The Worker returned an incomplete ITF results page.")
        params["through"] = through
        for event in events:
            scope = _SCOPE.fullmatch(str(event.get("scope") or ""))
            if not scope:
                continue
            start, event_id, draw, week = scope.groups()
            group = (event_id, draw, int(week), date.fromisoformat(start))
            for row in event["rows"]:
                match = _identity(row.get("TOURNAMENT_ID"), row.get("_matchId"))
                if row.get("MATCH_TYPE") != "ITF" or row.get("DRAW") != draw or not match or match[0] != event_id:
                    raise ValueError("The Worker returned a match outside its ITF draw scope.")
                if match in results and results[match][0] != group:
                    raise ValueError("The same ITF match appeared in more than one Worker draw.")
                results[match] = (group, row)
        cursor = page.get("next")
        if cursor is None:
            return results
        if not isinstance(cursor, str) or cursor <= previous_cursor:
            raise ValueError("The Worker returned a repeated ITF results cursor.")
        params["after"] = previous_cursor = cursor
    raise ValueError("The Worker results comparison exceeded its page limit.")


def _worker_rosters(read):
    response = read("/wtarg/v1/itf-schedule", {"coverage": "1"})
    payload = response.get("snapshot")
    if not isinstance(payload, dict) or not isinstance(payload.get("rosters"), list):
        raise ValueError("The Worker ITF draw-status feed is unavailable.")
    rosters = {}
    for row in payload["rosters"]:
        event_id = normalized_identifier(row.get("event_id"))
        draw = _DRAW_CODES.get(row.get("type"))
        week = row.get("week_number")
        if not event_id or not draw or type(week) is not int or week not in {0, 1, 2}:
            continue
        group = (event_id, draw, week, date.fromisoformat(row["start_date"]))
        if group in rosters:
            raise ValueError("The Worker returned duplicate ITF draw statuses.")
        rosters[group] = row
    coverage_since = response.get("coverage_since")
    if coverage_since is not None and date.fromisoformat(coverage_since).isoformat() != coverage_since:
        raise ValueError("The Worker returned an invalid ITF draw coverage date.")
    return rosters, coverage_since


def _target(row, group, today, has_arg_result, missing):
    if date.fromisoformat(row["end_date"]) >= today:
        return None
    finished = row.get("finished")
    if finished is True:
        if not missing:
            return None
    elif finished is not False or not (row.get("players") or has_arg_result or row.get("complete") is False):
        return None
    event_id, draw, week, start = group
    key = str(row.get("key") or "")
    if not _EVENT_KEY.fullmatch(key) or not _EVENT_ID.fullmatch(event_id):
        return None
    return {"key": key, "tournamentId": event_id, "draw": draw, "week_number": week, "startDate": start.isoformat(),
            **({"match_dates": missing} if finished is True else {})}


def reconcile_itf_history(read, accepted_rows, today, *, since=None):
    """Use accepted dates for existing matches and target gaps in ended singles draws."""
    since = since or _week_start(today) - timedelta(weeks=3)
    observed = _worker_results(read, since - timedelta(weeks=1))
    rosters, coverage_since = _worker_rosters(read)
    accepted = {}
    for row in accepted_rows:
        match = _identity(row.get("tournamentId"), row.get("matchId"))
        if row.get("matchType") == "ITF" and row.get("draw") in {"M", "Q"} and match:
            accepted[match] = row

    draw_groups = defaultdict(set)
    for group in {*rosters, *(group for group, _ in observed.values())}:
        draw_groups[group[:2]].add(group)
    report_rows = {}
    archived_groups = set()

    def row_for(group, name):
        event_id, draw, week, start = group
        if group not in report_rows:
            roster = rosters.get(group) or {}
            report_rows[group] = {"tournament_id": event_id, "tournament": roster.get("name") or name,
                                  "draw": draw, "week_number": week,
                                  "week_of": _draw_week(start, week).isoformat(),
                                  "finished": roster.get("finished"), "matched": 0, "archive_only": [],
                                  "cloudflare_only": [], "date_conflicts": [], "score_conflicts": []}
        return report_rows[group]

    for match, row in accepted.items():
        played = date.fromisoformat(row["date"])
        if not since <= played <= today:
            continue
        live = observed.get(match)
        if live:
            group = live[0]
        else:
            candidates = [candidate for candidate in draw_groups[(match[0], row["draw"])]
                          if candidate[2] == 0 or _draw_week(candidate[3], candidate[2]) == _week_start(played)]
            group = candidates[0] if len(candidates) == 1 else (match[0], row["draw"], None, _week_start(played))
        archived_groups.add(group)
        out = row_for(group, row["tournamentName"])
        if live is None:
            out["archive_only"].append(match[1])
            continue
        out["matched"] += 1
        live_date = live[1].get("DATE")
        if row["date"] != live_date:
            out["date_conflicts"].append({"match_id": match[1], "accepted": row["date"], "cloudflare": live_date})
        live_score = live[1].get("SCORE")
        if _score(row["result"]) != _score(live_score):
            out["score_conflicts"].append({"match_id": match[1], "accepted": row["result"], "cloudflare": live_score})

    missing_dates = defaultdict(dict)
    for match, (group, row) in observed.items():
        if match not in accepted and since <= date.fromisoformat(row["DATE"]) <= today:
            row_for(group, row.get("TOURNAMENT"))["cloudflare_only"].append(match[1])
            if _EVENT_ID.fullmatch(match[1]):
                missing_dates[group][match[1]] = row["DATE"]

    targets = []
    arg_groups = archived_groups | {group for group, _ in observed.values()}
    for group, roster in rosters.items():
        if roster.get("players") or group in arg_groups or roster.get("complete") is False:
            row_for(group, roster.get("name"))
        if coverage_since and (target := _target(roster, group, today, group in arg_groups, missing_dates.get(group))):
            targets.append(target)

    rows = sorted(report_rows.values(), key=lambda row: (row["week_of"], row["tournament_id"], row["draw"],
                                                          row["week_number"] or 0))
    totals = {field: sum(len(row[field]) for row in rows)
              for field in ("archive_only", "cloudflare_only", "date_conflicts", "score_conflicts")}
    totals.update(matched=sum(row["matched"] for row in rows), unfinished=sum(row["finished"] is False for row in rows))
    return {"since": since.isoformat(), "through": today.isoformat(), "draw_status_since": coverage_since,
            "totals": totals, "draws": rows,
            "recovery_targets": sorted(targets, key=lambda row: (row["startDate"], row["key"], row["week_number"],
                                                                 row["draw"]))}
