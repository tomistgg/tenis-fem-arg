"""Prepare the public rolling Points Breakdown snapshot and private collector alerts."""

import gzip
import json
from bisect import bisect_right
from collections import defaultdict
from datetime import date, timedelta
from pathlib import Path

from cloudflare.collector_client import CollectorError
from cloudflare.points_alert import compare_points, points_ranking_rows
from cloudflare.points_commitments import MANDATORY, commitment_candidates, new_commitment_lists, season_500_proposals
from cloudflare.points_matches import refresh_matches
from cloudflare.ranking_assets import ENTRY_SPECIAL_HISTORY, ENTRY_SPECIAL_RANKINGS, read_points_assets
from cloudflare.source_checkpoint import digest
from cloudflare.special_ranking_history import special_ranking_history
from points_archive import build_points_payload, points_identity_rows, ranking_weeks, tournament_monday
from ranking_publication import ACCEPTED_RANKING_STATUSES, load_ranking_status, ranking_is_valid
from runtime_paths import PROJECT_ROOT

SEED_FROM = "2025-11-17"
SEED_THROUGH = "2026-12-07"
RECOVERY_FILES = ("points-matches.bin", "points-state.json", ENTRY_SPECIAL_HISTORY)
# The WTA lists Podoroska's SR 106 at the 2026 US Open. The ITF dates her return to the Junín week.
# https://www.wtatennis.com/news/4553891/andreescu-zheng-kenin-liutova-headline-us-open-qualifying-entries
# https://www.itftennis.com/es/noticias-en-espa%C3%B1ol/noticias/podoroska-arrasa-en-madrid/
VERIFIED_SR_RETURNS = {"319112": (106, date(2026, 3, 30))}

# For breaks that began before the archive, use the first ranking that processed the last W35.
# The ITF order must support the estimate because the return date or any freeze is uncertain.
PRE_ARCHIVE_RANKING_WEEKS = {
    # Jana Bojovic, Brasov, 1 September 2024. https://tennisraptor.com/en/players/jana-bojovic
    "324834": "2024-09-09",
    # Emilie Lindh Gallagher, Solarino, 10 March 2024. https://www.tennisabstract.com/cgi-bin/wplayer.cgi?p=EmilieLindhGallagher
    "327144": "2024-03-18",
}


def _encoded(value):
    return json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(",", ":"), allow_nan=False).encode()


def entry_special_rankings(payload, weeks):
    """Publish possible singles SR windows from observed absences, without asserting WTA approval."""
    coverage = payload["coverage"]
    first, through = (date.fromisoformat(coverage[field]) for field in ("from", "verifiedThrough"))
    published = sorted(weeks)
    played = defaultdict(dict)
    for event_no, _, played_on, _, winner, loser, walkover in payload["matches"]:
        played_day = date.fromisoformat(played_on)
        if walkover or not first <= played_day <= through:
            continue
        event = payload["events"][event_no]
        end = date.fromisoformat(event["end"])
        delayed = event["type"] == "ITF" and event["category"] in {"W15", "W35"}
        points_after = end + timedelta(weeks=int(delayed))
        timing = (end, points_after)
        for player_no in (winner, loser):
            player_days = played[player_no]
            player_days[played_day] = max(timing, player_days.get(played_day, timing))

    windows = defaultdict(list)
    played_ids = set()
    first_returns = {}
    for player_no, days in played.items():
        ids = payload["players"][player_no]["wtaIds"]
        if not ids:
            continue
        played_ids.update(ids)
        dates = sorted(days)
        # A player can return after a full observed absence without a pre-break match in the archive.
        if dates[0] >= first + timedelta(weeks=26):
            start = dates[0] - timedelta(days=dates[0].weekday())
            for player_id in ids:
                first_returns[player_id] = start.isoformat()
        for last, returned in zip(dates, [*dates[1:], None], strict=True):
            last_end, points_after = days[last]
            last_week = last_end - timedelta(days=last_end.weekday())
            eligible = last_week + timedelta(weeks=26)
            if (returned or through) < eligible:
                continue
            start = returned - timedelta(days=returned.weekday()) if returned else eligible
            end = start + timedelta(weeks=52) if returned else None
            if end and end < through - timedelta(weeks=1):
                continue
            publication = bisect_right(published, points_after.isoformat())
            if publication == len(published) or date.fromisoformat(published[publication]) > through:
                continue
            # Use the first published ranking after the last tournament, as an estimate of the SR.
            rankings = weeks[published[publication]]
            ranks = {rankings[player_id][0] for player_id in ids if player_id in rankings}
            if len(ranks) != 1 or not 1 <= (rank := next(iter(ranks)) or 0) <= 750:
                continue
            for player_id in ids:
                windows[player_id].append({"rank": rank, "from": start.isoformat(),
                                           "until": end.isoformat() if end else None})
    # A verified absence can start before the rolling match archive.
    for player in payload["players"]:
        for player_id in player["wtaIds"]:
            if player_id in VERIFIED_SR_RETURNS:
                rank, start = VERIFIED_SR_RETURNS[player_id]
                end = start + timedelta(weeks=52)
                if start <= through <= end:
                    windows[player_id].append({"rank": rank, "from": start.isoformat(), "until": end.isoformat()})
    pre_archive = {}
    for player_id, week in PRE_ARCHIVE_RANKING_WEEKS.items():
        if week >= first.isoformat() or (player_id in played_ids and player_id not in first_returns):
            continue
        rank = weeks.get(week, {}).get(player_id, (None,))[0]
        if rank and 1 <= rank <= 750:
            pre_archive[player_id] = rank
    return {"from": first.isoformat(), "verifiedThrough": through.isoformat(), "players": dict(windows),
            "playedIds": sorted(played_ids), "firstReturns": first_returns, "preArchive": pre_archive}


def _lookups(data, earliest):
    ranking_path = data / "wta_rankings_20_29.csv"
    weeks = ranking_weeks(ranking_path, earliest)
    aliases = data / "player_aliases_wta_itf.json"
    birthdays = {identifier: date.fromisoformat(row["dob"]) for row in points_identity_rows(aliases)
                 if len(row.get("dob") or "") == 10
                 for identifier in [row["wta_id"], *row["additional_wta_ids"]] if identifier}
    return aliases, weeks, birthdays


def published_ranking(client, today):
    """Read the latest already-published WTA singles ranking from the shared provider feed."""
    snapshot = client.call("GET", "/data/rankings", public=True)["snapshot"]
    week = date.fromisoformat(snapshot["date"])
    rows = snapshot["rows"]
    if week.weekday() != 0 or week > today or not isinstance(rows, list) or not ranking_is_valid(rows):
        raise ValueError("The published WTA ranking feed is incomplete.")
    rankings = sorted([{"id": str(row["id"]), "name": row["name"], "rank": int(row["rank"]),
                        "points": int(row["points"])} for row in rows], key=lambda row: (row["rank"], row["id"]))
    if any(not row["id"].isdecimal() or not row["name"] or row["rank"] < 1 or row["points"] < 0 for row in rankings):
        raise ValueError("The published WTA ranking feed has invalid singles rows.")
    return week.isoformat(), rankings


def monday_retry_needed(client, today):
    """Check the accepted audit before starting a second singles verification."""
    if today.weekday() != 0:
        return False
    day = today.isoformat()
    source = client.call("GET", "/source")["manifest"]
    reference = source.get("rankingAssets")
    assets = read_points_assets(reference, ["points-state.json"]) if reference else None
    if assets:
        state = json.loads(assets["points-state.json"])
        if day in state["audited"] or state.get("manualRefreshAttempt") == [day, day]:
            return False
        if day in state["pending"]:
            return True
    # A failed morning run may have stopped before saving the pending cutoff.
    week, _ = published_ranking(client, today)
    return week == day


def _calendar(client):
    raw = client.call("GET", "/data/wta-calendar", public=True)["snapshot"]["items"]
    return {f"{event['tournamentGroup']['id']}:{event['year']}": {
        "start": event["startDate"][:10], "end": event["endDate"][:10], "level": event["level"],
        "name": event.get("title") or event["tournamentGroup"]["name"],
    } for event in raw if str(event["year"]) not in
        str((event["tournamentGroup"].get("metadata") or {}).get("cancelledSeasons") or "")}


def _attach_zeros(payload, confirmed):
    editions = {event["key"]: i for i, event in enumerate(payload["events"])}
    players = {player["key"]: i for i, player in enumerate(payload["players"])}
    by_player = defaultdict(set)
    for row in confirmed.values():
        if row["event"] in editions and row["player"] in players:
            idx, event = players[row["player"]], editions[row["event"]]
            if row.get("shortfall"):
                payload["players"][idx].setdefault("commitment500Zeros", {})[event] = row["shortfall"]
            else:
                by_player[idx].add(event)
    if not by_player:
        return
    for event, _, _, _, winner, loser, walkover in payload["matches"]:
        if not walkover:
            for idx in (winner, loser):
                if idx in by_player:
                    by_player[idx].discard(event)
    for idx, additions in by_player.items():
        player = payload["players"][idx]
        player["commitmentZeros"] = sorted(set(player.get("commitmentZeros", ())) | additions)


def _audit(rankings, bootstrap, payload, cutoff, weeks, state, candidates, birthdays, calendar):
    if not rankings:
        raise ValueError("The accepted WTA ranking has no player rows.")
    checksum = digest(_encoded(rankings))
    day = cutoff.isoformat()
    accepted = state["audited"].get(day)
    if (accepted.get("checksum") if isinstance(accepted, dict) else accepted) == checksum:
        # Backfill display notes for an accepted ranking without reopening its audit or sending another email.
        if isinstance(accepted, dict) and "rankingNotes" not in accepted:
            result = compare_points(payload, bootstrap, cutoff, cutoff, rankings)
            accepted["rankingNotes"] = result.get("rankingNotes", {})
        return None
    prior = date.fromisoformat(max((week for week in weeks if week < day),
                                   default=(cutoff - timedelta(days=7)).isoformat()))
    previous_rankings = {identifier: points for identifier, (_, points) in weeks.get(prior.isoformat(), {}).items()}
    proposals = season_500_proposals(state["lists"], weeks, birthdays, payload, calendar, cutoff, prior)
    for key, candidate in candidates.items():
        effective = tournament_monday(candidate["end"]) + timedelta(days=7)
        if (candidate["level"] in MANDATORY and candidate["adult"] and candidate["event"] is not None
                and prior < effective <= cutoff and key not in state["confirmed"]):
            proposals.setdefault(candidate["id"], []).append({"key": key, "event": candidate["event"]})
    audit = compare_points(payload, bootstrap, cutoff, prior, rankings, candidates=proposals,
                           previous_rankings=previous_rankings)
    audit["previous_cutoff"] = prior.isoformat()
    previous_audit = state["audited"].get(audit["previous_cutoff"])
    audit["previous_recalculated"] = not isinstance(previous_audit, dict)
    if isinstance(previous_audit, dict):
        unlinked = set(previous_audit["unlinked"])
        for row in audit["differences"]:
            identifier = row["id"]
            row["previous_difference"] = (previous_audit["differences"].get(identifier, 0)
                                          if identifier in previous_rankings and identifier not in unlinked else None)
    for row in audit.pop("confirmed"):
        state["confirmed"][row["key"]] = row
    state["audited"][day] = {
        "checksum": checksum,
        "differences": {row["id"]: row["difference"] for row in audit["differences"]},
        "unlinked": [row["id"] for row in audit["unlinked"]],
        "rankingNotes": audit.pop("rankingNotes", {}),
    }
    return audit


def restore_points_snapshot(work: Path, reference):
    assets = read_points_assets(reference, RECOVERY_FILES) if reference else None
    if assets is None:
        packed = (PROJECT_ROOT / "data/points_archive_seed.sqlite.gz").read_bytes()
        state = {"from": SEED_FROM, "through": SEED_THROUGH, "lists": {}, "notified": {}, "confirmed": {},
                 "pending": [], "audited": {}}
    else:
        packed = assets["points-matches.bin"]
        state = json.loads(assets["points-state.json"])
        if ENTRY_SPECIAL_HISTORY in assets:
            (work / ENTRY_SPECIAL_HISTORY).write_bytes(assets[ENTRY_SPECIAL_HISTORY])
    database = work / "points-matches.sqlite"
    database.write_bytes(gzip.decompress(packed))
    return packed, state


def prepare_points(work: Path, client, reference, today, *, restored=None,
                   refresh_provider_matches=True, retry_coverage=False):
    """Use only the last accepted snapshot as a baseline, so a failed run cannot consume an alert."""
    packed, state = restored or restore_points_snapshot(work, reference)
    database = work / "points-matches.sqlite"

    data = work / "data"
    aliases, weeks, birthdays = _lookups(data, (
        date.fromisoformat(state["from"]) - timedelta(weeks=8)
    ).isoformat())
    verified = date.fromisoformat(state["through"])
    status = load_ranking_status(data)
    warnings = []
    provider_rankings = state.setdefault("providerRankings", {})
    requested = ""
    if status.get("status") in ACCEPTED_RANKING_STATUSES:
        requested = status["requested_date"]
    try:
        provider_week, provider_rows = published_ranking(client, today)
        provider_rankings[provider_week] = provider_rows
        requested = max(requested, provider_week)
    except (CollectorError, ValueError, TypeError, KeyError, AttributeError):
        warnings.append("The latest published WTA ranking feed could not be verified on this run.")
    for week, rows in provider_rankings.items():
        weeks[week] = {row["id"]: (row["rank"], row["points"]) for row in rows}
    minimum_cutoff = (date.fromisoformat(state["from"]) + timedelta(weeks=55)).isoformat()
    if requested >= minimum_cutoff:
        newest_audit = max(state["audited"], default=SEED_THROUGH)
        needed = {week for week in weeks if newest_audit < week <= requested}
        state["pending"] = sorted(set(state["pending"]) | needed | {requested})
    cutoff = date.fromisoformat(max(state["pending"], default=state["through"]))
    attempt = [today.isoformat(), cutoff.isoformat()]
    attempt_key = "manualRefreshAttempt" if retry_coverage else "refreshAttempt"
    if refresh_provider_matches and verified < cutoff <= today and state.get(attempt_key) != attempt:
        state["refreshAttempt"] = state[attempt_key] = attempt
        retain_from = date.fromisoformat(min(state["pending"])) - timedelta(weeks=55, days=14)
        errors = refresh_matches(database, verified, cutoff, client, retain_from=retain_from)
        if errors:
            warnings.append("Singles results still need verification for " + ", ".join(sorted(set(errors))) + ".")
        else:
            verified = cutoff
            state["through"] = cutoff.isoformat()
            state["from"] = max(state["from"], retain_from.isoformat())
        packed = gzip.compress(database.read_bytes(), compresslevel=6, mtime=0)

    payload = build_points_payload(database, verified, identities=aliases, weekly_rankings=weeks)
    payload["coverage"]["from"] = state["from"]
    _attach_zeros(payload, state["confirmed"])
    try:
        calendar = _calendar(client)
        models = client.call("GET", "/entry-lists", public=True)["snapshot"]["models"]
    except (CollectorError, ValueError, TypeError, KeyError):
        calendar, models = {}, []
        warnings.append("The published WTA entry lists could not be verified on this run.")
    state["lists"] = new_commitment_lists(models, weeks, today, calendar, state["lists"])
    floor = (today - timedelta(weeks=55, days=14)).isoformat()
    state["lists"] = {key: value for key, value in state["lists"].items() if value["end"] >= floor}
    candidates = commitment_candidates(state["lists"], weeks, birthdays, payload, calendar, today)
    labels = {identifier: player["name"] for player in payload["players"] for identifier in player["wtaIds"]}
    notices = []
    for key, candidate in candidates.items():
        if key in state["notified"] or candidate["start"] <= today.isoformat():
            continue
        notices.append({**candidate, "player": labels.get(candidate["id"], "WTA " + candidate["id"])})
        state["notified"][key] = candidate["start"]
    state["notified"] = {key: day for key, day in state["notified"].items() if day >= floor}
    state["confirmed"] = {key: row for key, row in state["confirmed"].items()
                          if any(event["key"] == row["event"] for event in payload["events"])}

    audits = []
    ready = [week for week in state["pending"] if week <= verified.isoformat() and week in weeks]
    if ready:
        bootstrap = json.loads((work / "site/data/read-bootstrap.json").read_bytes())["data"]
        for week in ready:
            day = date.fromisoformat(week)
            rows = provider_rankings.get(week) or points_ranking_rows(data, day)
            audit = _audit(rows, bootstrap, payload, day, weeks, state, candidates,
                           birthdays, calendar)
            if audit:
                audits.append(audit)
                _attach_zeros(payload, state["confirmed"])
    state["pending"] = [week for week in state["pending"] if week not in ready]
    latest = state["audited"].get(payload.get("rankingDate"))
    if isinstance(latest, dict):
        notes = latest.get("rankingNotes", {})
        for player in payload["players"]:
            if player["key"] in notes:
                player["rankingNote"] = notes[player["key"]]
            elif "rankingNotes" in latest and player.get("rankingNote", {}).get("difference"):
                player.pop("rankingNote")
    state["audited"] = {week: checksum for week, checksum in state["audited"].items() if week >= floor}
    cutoff_recent = (today - timedelta(weeks=8)).isoformat()
    state["providerRankings"] = {week: rows for week, rows in provider_rankings.items()
                                 if week >= cutoff_recent or week in state["pending"]}
    if cutoff > verified and warnings:
        audits.append({"cutoff": cutoff.isoformat(), "error": "The singles archive has not yet verified this week."})
    reports = {"points_audits": audits, "points_commitment_notices": notices, "points_warnings": warnings}
    # Keep older matches and rankings out of every scoring and commitment calculation.
    history, history_bytes = special_ranking_history(work, payload)
    earliest = min(history["coverage"]["from"], *PRE_ARCHIVE_RANKING_WEEKS.values())
    history_weeks = ranking_weeks(data / "wta_rankings_20_29.csv", earliest)
    history_weeks.update(weeks)
    files = {
        "points-matches.bin": packed, "points-state.json": _encoded(state), "points-archive.json": _encoded(payload),
        ENTRY_SPECIAL_HISTORY: history_bytes,
        ENTRY_SPECIAL_RANKINGS: _encoded(entry_special_rankings(history, history_weeks)),
    }
    return files, {key: value for key, value in reports.items() if value}
