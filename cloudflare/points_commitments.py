"""Screen WTA tour and official Grand Slam lists and retain evidence through the ranking cutoff."""

import re
from collections import Counter, defaultdict
from datetime import date, timedelta

from points_archive import player_age, tournament_monday
from utils import load_tournament_lists

MANDATORY = {"WTA 1000", "Grand Slam"}
WTA_500_TARGETS = {2026: 6, 2027: 4}


def _usable_cutoff(entry):
    # Older snapshots estimated Slam cutoffs from all main-draw players, including wild cards.
    return entry["level"] != "Grand Slam" or entry.get("cutoff_source") == "main_draw"


def _manual_slam_lists(today, ranking_weeks, updates, models):
    """Use the latest verified qualifying field with the official main-draw cutoff."""
    entries = load_tournament_lists()["entryLists"]
    for url, entry in entries.items():
        if entry.get("level") != "Grand Slam" or not entry.get("main"):
            continue
        match = re.fullmatch(r"https://www\.wtatennis\.com/tournaments/(\d+)/[^/]+/(\d{4})/player-list", url)
        if not match or not entry.get("source"):
            continue
        deadline = entry.get("entryRankDate")
        start = entry.get("startDate", entry["week"])
        if not entry["asOf"] <= today.isoformat() < start or deadline not in ranking_weeks or deadline >= start:
            continue
        key = ":".join(match.groups())
        # Plain ranks are direct acceptances. The transcriptions mark wild cards and special rankings.
        direct = [int(row[2]) for row in entry["main"] if row[2].isdecimal()]
        if not direct:
            continue
        original = updates.get(key, {})
        # Promotions from qualifying can move the last entrant beyond the original acceptance cutoff.
        initial_cutoff = entry.get("directAcceptanceCutoff", max(direct))
        cutoff = original["cutoff"] if original.get("deadline") == deadline else initial_cutoff
        qualifying = entries.get(url + "#qual", {})
        roster = set()
        for side, saved in (("main", entry), ("qualifying", qualifying)):
            live = next((
                model for model in models
                if f"{model.get('wta_id')}:{model.get('year')}" == key
                and model.get("sources", {}).get(side) == saved.get("source")
                and saved.get("source")
                and saved.get("asOf", "") <= model.get(f"{side}AsOf", "") <= today.isoformat()
                and (model.get("verified", {}).get(side) or model.get("retained"))
                and (104 <= len(model.get(side, ())) <= 112 if side == "main" else len(model.get(side, ())) == 128)
            ), None)
            if live:
                roster.update(row["id"] for row in live[side])
            else:
                roster.update(row[4] for row in saved.get(side, []))
        updates[key] = {"name": entry["name"], "level": entry["level"], "start": start, "end": entry["endDate"],
                        "deadline": deadline, "cutoff": cutoff, "cutoff_source": "main_draw",
                        "source": entry["source"], "roster": sorted(roster)}


def new_commitment_lists(models, ranking_weeks, today, calendar, previous):
    """Keep the original cutoff evidence while accepting subsequent roster withdrawals."""
    updates = {key: entry for key, entry in previous.items() if _usable_cutoff(entry)}
    _manual_slam_lists(today, ranking_weeks, updates, models)
    for model in models:
        level = model.get("level")
        if level not in {"WTA 1000", "WTA 500"} or not model.get("verified", {}).get("main"):
            continue
        key = f"{model.get('wta_id')}:{model.get('year')}"
        event = calendar.get(key)
        if not event or event["start"] <= today.isoformat():
            continue
        deadline = model.get("dates", {}).get("main", "")
        if deadline not in ranking_weeks or deadline >= event["start"]:
            continue
        ranking = ranking_weeks[deadline]
        main = {str(row["id"]) for row in model["main"]}
        roster = main | {str(row["id"]) for row in model.get("qualifying", ())}
        if len(main) < 16:
            continue
        ranked_main = sorted(ranking[identifier][0] for identifier in main
                             if identifier in ranking and ranking[identifier][0] is not None)
        if len(ranked_main) < 16:
            continue
        original = updates.get(key, {})
        if original.get("deadline") != deadline:
            original = {}
        # WTA tour pages can omit acceptance types. Leave room for non-ranking entries and alternates.
        cutoff = original.get("cutoff") or ranked_main[-9]
        updates[key] = {**event, "level": level, "deadline": deadline, "cutoff": cutoff, "roster": sorted(roster)}
    return updates


def commitment_candidates(lists, rankings, birthdays, archive, calendar, today):
    joined = {f"{event['id']}:{event['key'].split(':')[1]}": i
              for i, event in enumerate(archive["events"]) if event["type"] in {"WTA", "GS"}
              and ":" in event["key"]}
    participated = defaultdict(set)
    for event_no, _, _, _, winner, loser, walkover in archive["matches"]:
        if not walkover:
            for idx in (winner, loser):
                participated[event_no].update(archive["players"][idx]["wtaIds"])
    played_500s = Counter()
    for edition, event_no in joined.items():
        event = archive["events"][event_no]
        if event["category"] == "WTA 500" or event["id"] == "2084":
            played_500s.update((edition.split(":")[1], identifier) for identifier in participated[event_no])
    candidates = {}
    for key, entry in sorted(lists.items()):
        if not _usable_cutoff(entry):
            continue
        year = int(key.split(":")[1])
        deadline = entry["deadline"]
        event_no = joined.get(key)
        roster = set(entry["roster"]) | participated[event_no]
        for identifier, (rank, _) in rankings.get(deadline, {}).items():
            birthday = birthdays.get(identifier)
            adult = birthday is not None and player_age(birthday, date.fromisoformat(deadline)) >= 18
            if rank is None or rank < 1 or rank > entry["cutoff"] or identifier in roster:
                continue
            if birthday and not adult:
                continue  # Age eligibility can permit an opt-out or timely withdrawal.
            if entry["level"] == "WTA 500":
                target = WTA_500_TARGETS.get(year)
                if target is None or rank > 50 or (birthday and player_age(birthday, date(year, 1, 1)) >= 34):
                    continue
                opportunities = sum(other["level"] == "WTA 500" and other_key.endswith(f":{year}")
                                    and 1 <= (rankings.get(other["deadline"], {}).get(identifier, (None, None))[0]
                                              or 999) <= min(50, other["cutoff"])
                                    for other_key, other in lists.items())
                target = min(target, opportunities)
                remaining = sum(event["level"] == "WTA 500" and event["start"] >= today.isoformat()
                                and event_year.split(":")[1] == str(year) and event_year != key
                                for event_year, event in calendar.items())
                if played_500s[str(year), identifier] + remaining >= target:
                    continue
                reason = (f"Possible WTA 500 season shortfall. {played_500s[str(year), identifier]} of up to {target} "
                          f"events played, with {remaining} other WTA 500 dates still ahead. Eligibility, "
                          "qualifying, United Cup, same-week WTA 250 credit and exemptions can affect the count.")
            elif entry["level"] == "Grand Slam":
                reason = ("Absent from both entry lists. Check main-draw acceptance, withdrawal and eligibility "
                          "before assigning a zero.")
            else:
                reason = "Absent from the WTA entry list inside the estimated direct-acceptance range."
            candidates[f"{key}:{identifier}"] = {
                "id": identifier, "rank": rank, "event": event_no, "name": entry["name"],
                "start": entry["start"], "end": entry["end"], "deadline": deadline, "cutoff": entry["cutoff"],
                "level": entry["level"], "reason": reason, "adult": adult,
            }
    return candidates


def season_500_proposals(lists, rankings, birthdays, archive, calendar, cutoff, prior):
    """Propose the season shortfall only after the final WTA 500 and with a known lower bound."""
    year = cutoff.year
    target = WTA_500_TARGETS.get(year)
    if not target or year < 2027:
        return {}
    editions = {key: event for key, event in calendar.items()
                if key.endswith(f":{year}") and event["level"] == "WTA 500"}
    if not editions:
        return {}
    last_key, last = max(editions.items(), key=lambda item: item[1]["end"])
    effective = tournament_monday(last["end"]) + timedelta(days=7)
    if not prior < effective <= cutoff:
        return {}
    event_indices = {f"{event['id']}:{event['key'].split(':')[1]}": idx for idx, event in enumerate(archive["events"])
                     if event["type"] == "WTA" and ":" in event["key"]}
    if not set(editions) <= set(event_indices):
        return {}
    played = defaultdict(set)
    for event_no, _, _, _, winner, loser, walkover in archive["matches"]:
        if not walkover:
            played[winner].add(event_no)
            played[loser].add(event_no)
    proposals = defaultdict(list)
    for idx, player in enumerate(archive["players"]):
        credit = {position for position in played[idx] if archive["events"][position]["start"].startswith(str(year))
                  and (archive["events"][position]["category"] == "WTA 500"
                       or archive["events"][position]["id"] == "2084")}
        for identifier in player["wtaIds"]:
            birthday = birthdays.get(identifier)
            age = player_age(birthday, date(year, 1, 1)) if birthday else None
            if age is None or not 19 <= age < 34:
                continue
            qualified_for = [key for key, event in lists.items() if key in editions
                             and 1 <= (rankings.get(event["deadline"], {}).get(identifier, (None, None))[0] or 999)
                             <= min(50, event["cutoff"])]
            # Give potential same-week WTA 250 substitutions the benefit of the doubt.
            weeks = {archive["events"][event_indices[key]]["week"] for key in editions if key not in qualified_for}
            alternate_credit = min(2, sum(archive["events"][position]["category"] == "WTA 250"
                                          and archive["events"][position]["week"] in weeks for position in played[idx]))
            shortfall = min(target, len(qualified_for)) - len(credit) - alternate_credit
            for count in range(1, shortfall + 1):
                proposals[identifier].append({"key": f"wta500:{year}:{identifier}", "event": event_indices[last_key],
                                              "shortfall": count})
    return proposals
