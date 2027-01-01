"""Export the local singles archive for the Points Breakdown preview."""

import csv
import json
import sqlite3
from bisect import bisect_right
from collections import Counter, defaultdict
from contextlib import closing
from datetime import date, timedelta
from itertools import groupby

from canonical_data import PlayerIdentityIndex, load_player_rows, normalized_name
from runtime_paths import DATA_DIR, PROJECT_ROOT

WTA_ROUNDS = {
    "1": "1st Round", "2": "2nd Round", "3": "3rd Round", "4": "4th Round",
    "Q": "Quarter-finals", "S": "Semi-finals", "F": "Final", "RR": "Round Robin",
}
ITF_QUAL_ROUNDS = {"1st Round": "QR1", "2nd Round": "QR2", "3rd Round": "QR3", "4th Round": "QR4"}
ITF_PROFILE_DATES_FROM = date(2026, 12, 30)
SLAM_NAMES = {"901": "Australian Open", "903": "Roland Garros", "904": "Wimbledon", "905": "US Open"}
COUNTRY_CODES = {
    "BGR": "BUL", "CHE": "SUI", "DEU": "GER", "DZA": "ALG", "GRC": "GRE",
    "HRV": "CRO", "IDN": "INA", "NLD": "NED", "PRT": "POR", "SVN": "SLO",
}


def match_round(row, slam_qual_wins):
    code = row["round_code"]
    if row["draw"] == "QS":
        if row["source"] == "itf":
            return ITF_QUAL_ROUNDS[code]
        if row["category"] == "Grand Slam" and not code:
            # Slam qualifiers start in QR1. The loser has already won exactly one match per earlier round.
            loser = row["player_b_id"] if row["winner_side"] == 1 else row["player_a_id"]
            return f"QR{slam_qual_wins[loser] + 1}"
        return f"QR{int(code)}"
    if row["category"] == "Finals" and code not in {"S", "F"}:
        return "Round Robin"
    return WTA_ROUNDS[code] if row["source"] == "wta" else code


def archive_players(identity_rows, observed):
    index = PlayerIdentityIndex(identity_rows)
    names = defaultdict(set)
    for record in index.records:
        country = COUNTRY_CODES.get(record.country, record.country)
        for name in record.names():
            names[(normalized_name(name), country)].add(record.player_key)
    observations = {
        provider_id: {(normalized_name(name), COUNTRY_CODES.get(country, country))
                      for name, country in player["names"] if name and country}
        for provider_id, player in observed.items()
    }
    for (source, identifier), exact in observations.items():
        record = index.resolve(source, player_id=identifier)
        if record and not record.country and len(exact) == 1:
            names[next(iter(exact))].add(record.player_key)

    groups = defaultdict(list)
    for provider_id, exact in observations.items():
        source, identifier = provider_id
        record = index.resolve(source, player_id=identifier)
        if record:
            groups[record.player_key].append(provider_id)
            continue
        canonical = set().union(*(names[key] for key in exact))
        # Follow the collector's exact name and country rule. Keep ambiguous profiles independent.
        if len(canonical) == 1:
            key = canonical.pop()
        elif not canonical and len(exact) == 1:
            key = exact.pop()
        else:
            key = f"{source}:{identifier}"
        groups[key].append(provider_id)

    players = []
    player_numbers = {}

    def add_player(key, members):
        record = index.by_key.get(key)
        names = list(dict.fromkeys(name for member in members for name, _ in observed[member]["names"]))
        name, country = next(iter(observed[members[0]]["names"]))
        entry = {"key": key, "name": record.presentation_name if record else name,
                 "country": (record.country if record else "") or country}
        for source in ("wta", "itf"):
            ids = record.source_ids(source) if record else ()
            entry[f"{source}Ids"] = tuple(dict.fromkeys((*ids, *(i for s, i in members if s == source))))
        entry["aliases"] = tuple(dict.fromkeys((*(record.names() if record else ()), *names)))
        player_numbers.update((member, len(players)) for member in members)
        players.append(entry)

    for group, members in groups.items():
        # A player cannot enter the same singles draw twice under different identities.
        # Preserve the file's explicit links even if an official draw includes a duplicate slot.
        slots = set()
        pending = []
        for member in members:
            record = index.resolve(member[0], player_id=member[1])
            if record:
                slots.update(observed[member]["draws"])
            else:
                pending.append(member)
        proposed = set(slots)
        overlap = False
        for member in pending:
            draws = observed[member]["draws"]
            overlap |= bool(proposed & draws)
            proposed.update(draws)
        if overlap:
            for source, identifier in pending:
                add_player(f"{source}:{identifier}", [(source, identifier)])
            members = [member for member in members if member not in pending]
        if members:
            members.sort(key=lambda member: (member[0] != "wta", member[1]))
            key = group if isinstance(group, str) else ":".join(members[0])
            add_player(key, members)
    return players, player_numbers


def archived_editions(rows, edition_additions):
    remaining = dict(edition_additions or {})
    for (source, key), edition in groupby(rows, key=lambda row: (row["source"], row["edition_key"])):
        remaining.pop(f"{source}:{key}", None)
        matches = list(edition)
        yield source, key, matches[0], matches
    for edition_key, event in remaining.items():
        source, key = edition_key.split(":", 1)
        yield source, key, event, []


def _match_details(row, winner, loser, correction):
    """Keep the seven-field scoring record intact and export optional profile data alongside it."""
    score = row.get("score") or correction.get("score", "")
    score = score.replace(",", " ").replace("Ret'd", "ret.").replace("ret'd", "ret.").strip()
    status = row.get("status")
    if status == "walkover":
        score = "W/O"
    elif status in {"retired", "defaulted"}:
        # Older ITF records store the interruption separately from the games played.
        marker = "ret." if status == "retired" else "def."
        if not score.lower().endswith(marker):
            score = f"{score} {marker}".strip()
    entries = []
    for side in (winner, loser):
        entry = str(side[3] or "").upper() if len(side) > 3 else ""
        seed = side[4] if len(side) > 4 else ""
        entries.extend(("" if entry == "DA" else entry, seed))
    return [row.get("played_on") or correction.get("date", ""), score, *entries]


def preview_payload(connection, identity_rows, match_additions=None, *, edition_additions=None, match_details=None):
    events, matches = [], []
    details = []
    observed = {}
    identities = PlayerIdentityIndex(identity_rows)
    itf_qualifiers = defaultdict(set)
    wta_direct_entries = defaultdict(set)

    def observe_player(source, side, draw_key, *, slam):
        identifier, name, country, *details = side
        if not identifier:
            raise ValueError(f"Archived singles player {name!r} has no {source.upper()} ID")
        if slam and source == "wta":
            # Slam feeds sometimes use a legacy ID belonging to a different WTA profile.
            by_id = identities.resolve(source, player_id=identifier)
            by_name = identities.resolve(source, name=name)
            same_name = by_id and normalized_name(name) in map(normalized_name, by_id.names())
            if by_name and by_name.wta_id and not same_name:
                expected_country = COUNTRY_CODES.get(by_name.country, by_name.country)
                if not country or COUNTRY_CODES.get(country, country) == expected_country:
                    identifier = by_name.wta_id
        provider_id = (source, identifier)
        player = observed.setdefault(provider_id, {"names": {}, "draws": set()})
        player["names"][(name, country)] = None
        player["draws"].add(draw_key)
        event_no, draw = draw_key
        if draw == "MDS" and details:
            entry_type = details[0].upper()
            if source == "wta" and not slam and entry_type not in {"Q", "LL"}:
                wta_direct_entries[provider_id].add(event_no)
        return provider_id

    archive = connection.execute("""
        SELECT *
        FROM wtarg_match_archive
        WHERE draw IN ('MDS', 'QS') AND winner_side IN (1, 2)
        ORDER BY source, edition_key, draw, match_id
    """)
    for source, key, event, rows in archived_editions(archive, edition_additions):
        names_by_draw = {"MDS": set(), "QS": set()}
        additions = (match_additions or {}).get(f"{source}:{key}", [])
        corrections = (match_details or {}).get(f"{source}:{key}", {})
        qual_rounds = {
            frozenset((match["winner"][0], match["loser"][0])): f'QR{match["round"]}'
            for match in additions if match.get("draw") == "QS"
        }
        archived_rounds = set()
        itf_entries = defaultdict(set)
        itf_qualifying_winners = defaultdict(set)
        slam_qual_wins = Counter()
        slam = event["category"] == "Grand Slam"
        if slam:
            slam_qual_wins.update(
                row["player_a_id"] if row["winner_side"] == 1 else row["player_b_id"]
                for row in rows if row["draw"] == "QS"
            )
        for row in rows:
            sides = json.loads(row["participants_json"])
            draw = row["draw"]
            names_by_draw[draw].update((row["player_a_id"], row["player_b_id"]))
            first, second = (observe_player(source, side[0], (len(events), draw), slam=slam) for side in sides)
            winner, loser = (first, second) if row["winner_side"] == 1 else (second, first)
            pair = frozenset((row["player_a_id"], row["player_b_id"]))
            round_name = qual_rounds.get(pair) if draw == "QS" else None
            round_name = round_name or match_round(row, slam_qual_wins)
            archived_rounds.add((draw, round_name, pair))
            scoring_date = row["played_on"] or row["end_date"]
            # Newly recorded ITF days are for profiles. Preserve the points ledger's existing dates.
            if source == "itf" and scoring_date >= ITF_PROFILE_DATES_FROM.isoformat():
                scoring_date = row["end_date"]
            matches.append([len(events), "Q" if draw == "QS" else "M", scoring_date,
                            round_name, winner, loser, row["status"] == "walkover"])
            record = dict(row)
            correction = corrections.get(record.get("match_id"), {})
            won = row["winner_side"] - 1
            details.append(_match_details(record, sides[won][0], sides[1 - won][0], correction))
            if source == "itf":
                if draw == "QS":
                    itf_qualifying_winners[round_name].add(winner[1])
                else:
                    for [side] in sides:
                        if len(side) > 3:
                            itf_entries[side[3].upper()].add(side[0])
        for match in additions:
            winner, loser = match["winner"], match["loser"]
            draw = match.get("draw", "MDS")
            code = match["round"]
            round_name = match_round({"source": source, "draw": draw, "category": event["category"],
                                      "round_code": code}, slam_qual_wins)
            pair = frozenset((winner[0], loser[0]))
            match_key = (draw, round_name, pair)
            if match_key in archived_rounds:
                continue
            archived_rounds.add(match_key)
            names_by_draw[draw].update(pair)
            first, second = (observe_player(source, side, (len(events), draw), slam=slam) for side in (winner, loser))
            matches.append([len(events), "Q" if draw == "QS" else "M", match["date"], round_name,
                            first, second, match.get("status") == "walkover"])
            details.append(_match_details(match, winner, loser, {"date": match["date"]}))
        if source == "itf":
            qualifiers = itf_entries["Q"]
            main_draw = names_by_draw["MDS"]
            if itf_qualifying_winners and len(main_draw) in {32, 48}:
                # The ITF women's singles format has eight qualifying places (VIII.A.1.c).
                final_winners = itf_qualifying_winners[max(itf_qualifying_winners)]
                absent = final_winners - main_draw
                if (len(final_winners) == 8 and final_winners & main_draw == qualifiers
                        and len(absent) <= len(itf_entries["LL"])):
                    qualifiers.update(absent)
            for identifier in qualifiers:
                itf_qualifiers[source, identifier].add(len(events))
        name, category, identifier = event["tournament_name"], event["category"], event["tournament_id"]
        kind = "ITF" if source == "itf" else "WTA"
        if category == "Grand Slam":
            kind = category = "GS"
        if source == "wta":
            name = SLAM_NAMES.get(identifier, name.title())
            if identifier == "808":
                name = "WTA Finals"
            if identifier == "806" and event["start_date"].startswith("2026-"):
                name = "Toronto"
        events.append({
            "key": f"{source}:{key}", "name": name, "id": identifier, "type": kind, "category": category,
            "start": event["start_date"], "end": event["end_date"],
            "surface": dict(event).get("surface", ""),
            "main": len(names_by_draw["MDS"]), "qual": len(names_by_draw["QS"]),
        })
        if source == "itf" and key.startswith("w-itf-"):
            events[-1]["country"] = key.split("-")[2].upper()
    if not matches:
        raise ValueError("The local archive contains no resolved singles matches")
    players, player_numbers = archive_players(identity_rows, observed)
    for member, events_entered in itf_qualifiers.items():
        players[player_numbers[member]].setdefault("itfQualifiers", []).extend(sorted(events_entered))
    for member, events_entered in wta_direct_entries.items():
        promoted = sorted(event_no for event_no in events_entered if (event_no, "QS") in observed[member]["draws"])
        if promoted:
            players[player_numbers[member]].setdefault("wtaDirectEntries", []).extend(promoted)
    for match in matches:
        match[4], match[5] = player_numbers[match[4]], player_numbers[match[5]]
        if match[4] == match[5]:
            raise ValueError(f"Archived singles match has the same player on both sides in {events[match[0]]['key']}")
    return {"players": players, "events": events, "matches": matches, "matchDetails": details}


def ranking_weeks(path, earliest):
    weeks = defaultdict(dict)
    with path.open(encoding="utf-8-sig", newline="") as handle:
        for row in csv.DictReader(handle):
            if row["week_date"] >= earliest and row["id"] and row["rank"]:
                weeks[row["week_date"]][row["id"]] = (int(row["rank"]), int(row["points"]) if row["points"] else None)
    return weeks


def tournament_monday(value, *, itf=False):
    day = date.fromisoformat(value)
    offset = 1 if day.weekday() == 6 and not itf else -day.weekday()
    return day + timedelta(days=offset)


def player_age(birthday, day):
    return day.year - birthday.year - ((day.month, day.day) < (birthday.month, birthday.day))


def annotate_points_rules(
    payload, identity_rows, weeks, commitment_results, excluded_results=None, *, entry_cutoffs=None,
):
    events = payload["events"]
    published = sorted(weeks)
    editions = {event["key"]: i for i, event in enumerate(events)}
    birth_dates = {row["player_key"]: date.fromisoformat(row["dob"])
                   for row in identity_rows if len(row.get("dob") or "") == 10}
    starts = [date.fromisoformat(event["start"]) for event in events]
    played = defaultdict(set)
    entered = defaultdict(set)
    for event_no, _, _, _, winner, loser, walkover in payload["matches"]:
        entered[winner].add(event_no)
        entered[loser].add(event_no)
        if not walkover:
            played[winner].add(event_no)
            played[loser].add(event_no)

    def published_date(day):
        index = bisect_right(published, day.isoformat()) - 1
        if index >= 0 and day - date.fromisoformat(published[index]) <= timedelta(days=14):
            return published[index]
        return ""

    def player_ranking(player, week):
        rows = weeks.get(week, {})
        results = {rows[identifier] for identifier in player["wtaIds"] if identifier in rows}
        return next(iter(results)) if len(results) == 1 else (None, None)

    deadlines = [
        published_date(tournament_monday(event["start"], itf=event["type"] == "ITF")
                       - timedelta(weeks={"ITF": 3, "GS": 6}.get(event["type"], 4)))
        for event in events
    ]
    # Verify a completed season against a published ranking before displaying inferred commitment slots.
    season = 2026
    season_500s = [i for i, event in enumerate(events)
                   if starts[i].year == season and event["category"] == "WTA 500"]
    entry_cutoffs = entry_cutoffs or {}
    mandatory_cutoffs = {
        i: entry_cutoffs[event["key"]][:2]
        for i, event in enumerate(events)
        if starts[i].year == season and event["category"] in {"WTA 1000", "GS"} and event["key"] in entry_cutoffs
    }
    season_end = max(season_500s, key=lambda i: events[i]["end"]) if season_500s else None
    finals = next((event for event in events if event["category"] == "Finals"
                   and event["start"].startswith(str(season))), None)
    review_week = next((week for week in reversed(published) if finals and week.startswith(str(season))
                        and week > finals["end"]), "")

    for player_no, player in enumerate(payload["players"]):
        birthday = birth_dates.get(player["key"])
        excluded = {}
        for event_no in entered[player_no]:
            event = events[event_no]
            day = starts[event_no]
            if birthday and player_age(birthday, day) < 14:
                excluded[event_no] = "Age eligibility"
            if event["type"] == "ITF" and day.year in {2025, 2026, 2027}:
                rank, _ = player_ranking(player, deadlines[event_no])
                limit = 150 if event["category"] in {"W15", "W35"} else 50
                if rank is not None and 1 <= rank <= limit:
                    excluded[event_no] = f"ITF play-down rule (WTA No. {rank} on {deadlines[event_no]})"
        for key, reason in (excluded_results or {}).get(player["key"], {}).items():
            if key in editions and editions[key] in entered[player_no]:
                excluded.setdefault(editions[key], reason)
        if excluded:
            player["pointsExclusions"] = excluded

        recorded = [editions[key] for key in commitment_results.get(player["key"], [])
                    if key in editions and editions[key] not in played[player_no]]
        if recorded:
            player["commitmentZeros"] = recorded
        if not review_week or not birthday or player_age(birthday, date(season, 1, 1)) < 18:
            continue
        _, official_points = player_ranking(player, review_week)
        if official_points is None:
            continue
        eligible = sum((player_ranking(player, deadlines[i])[0] or 999) <= (30 if events[i]["main"] >= 48 else 20)
                       for i in season_500s if events[i]["id"] != "2084")
        # A missed draw inside its original entry cutoff is a candidate. Injury and entry exceptions can apply.
        shortlist = [
            i for i, (entry_week, cutoff_rank) in mandatory_cutoffs.items()
            if i not in entered[player_no] and i not in recorded
            and (player_ranking(player, entry_week)[0] or 999) <= cutoff_rank
        ]
        played_or_recorded = sum(i in played[player_no] or i in recorded for i in season_500s)
        shortage = max(0, min(6, eligible) - played_or_recorded) if player_age(birthday, date(season, 1, 1)) < 34 else 0
        if shortage or shortlist:
            player["commitmentCheck"] = {"date": review_week, "points": official_points, "events": shortlist,
                                         "shortfall": shortage, "last500": season_end}


def annotate_published_points(payload, weeks, verified_through):
    ranking_date = max((week for week in weeks if week <= verified_through.isoformat()), default=None)
    if not ranking_date:
        return
    payload["rankingDate"] = ranking_date
    rankings = weeks[ranking_date]
    id_counts = Counter(identifier for player in payload["players"] for identifier in player["wtaIds"])
    for player in payload["players"]:
        ids = [identifier for identifier in player["wtaIds"] if identifier in rankings]
        if len(ids) == 1 and id_counts[ids[0]] == 1 and rankings[ids[0]][1] is not None:
            player["rankingPoints"] = rankings[ids[0]][1]


def points_identity_rows(path):
    rows = {row["player_key"]: row for row in load_player_rows(path)}
    overrides = json.loads((PROJECT_ROOT / "data/points_archive_identities.json").read_bytes())
    for update in overrides:
        record = update["record"]
        key = record["player_key"]
        originals = [rows[name] for name in [key, *update["mergeKeys"]] if name in rows]
        for source in ("wta", "itf", "bjkc"):
            primary, additional = f"{source}_id", f"additional_{source}_ids"
            ids = dict.fromkeys([record[primary], *record[additional],
                                 *(value for row in originals for value in [row[primary], *row[additional]])])
            ids.pop("", None)
            if not record[primary] and ids:
                record[primary] = next(iter(ids))
            ids.pop(record[primary], None)
            record[additional] = list(ids)
        record["aliases"] = list(dict.fromkeys([*record["aliases"],
                                               *(alias for row in originals for alias in row["aliases"])]))
        for merged in update["mergeKeys"]:
            rows.pop(merged, None)
        rows[key] = record
    return list(rows.values())


def annotate_profile_events(payload, weeks, calendar):
    """Use the tournament week's published ranking and the host calendar for each edition."""
    events = payload["events"]
    players = payload["players"]
    rankings = []
    for event in events:
        itf = event["type"] == "ITF"
        key = event["key"] if itf else f'{event["id"]}:{event["start"][:4]}'
        info = calendar.get(key, {})
        if info.get("country"):
            event["country"] = info["country"]
        surface = event["surface"] or info.get("surface") or ""
        if surface and info.get("indoor") and not surface.startswith("Ind. "):
            surface = "Ind. " + surface
        event["surface"] = surface
        rankings.append(weeks.get(tournament_monday(event["start"], itf=itf).isoformat(), {}))
    for event_no, _, _, _, winner, loser, _ in payload["matches"]:
        week = rankings[event_no]
        ranks = events[event_no].setdefault("ranks", {})
        for index in (winner, loser):
            if index in ranks:
                continue
            ids = [identifier for identifier in players[index]["wtaIds"] if identifier in week]
            if len(ids) == 1:
                ranks[index] = week[ids[0]][0]


def build_points_payload(archive, verified_through=None, *, ranking_update=None, identities=None,
                         weekly_rankings=None, calendar=None):
    identity_rows = points_identity_rows(identities or DATA_DIR / "player_aliases_wta_itf.json")
    corrections = json.loads((PROJECT_ROOT / "data/points_archive_corrections.json").read_bytes())
    with closing(sqlite3.connect(archive.resolve().as_uri() + "?mode=ro", uri=True)) as db:
        db.row_factory = sqlite3.Row
        payload = preview_payload(db, identity_rows, corrections["matchAdditions"],
                                  edition_additions=corrections.get("editionAdditions"),
                                  match_details=corrections.get("matchDetails"))
    weeks = weekly_rankings
    if weeks is None:
        earliest = date.fromisoformat(min(event["start"] for event in payload["events"])) - timedelta(weeks=8)
        base_rankings = DATA_DIR / "wta_rankings_20_29.csv"
        weeks = ranking_weeks(base_rankings, earliest.isoformat()) if base_rankings.exists() else {}
        if ranking_update is not None and ranking_update != base_rankings:
            weeks.update(ranking_weeks(ranking_update, earliest.isoformat()))
    annotate_profile_events(payload, weeks, calendar or {})
    adjustments = json.loads((PROJECT_ROOT / "points_commitment_results.json").read_bytes())
    exclusions = {player: {event: entry["reason"] for event, entry in results.items()}
                  for player, results in corrections["excludedResults"].items()}
    annotate_points_rules(payload, identity_rows, weeks, adjustments["entries"], exclusions,
                          entry_cutoffs=adjustments["entryCutoffs"])
    ranking_notes = corrections.get("rankingNotes", {})
    for player in payload["players"]:
        if player["key"] in ranking_notes:
            player["rankingNote"] = ranking_notes[player["key"]]
    if verified_through is not None:
        payload["coverage"] = {"from": min(event["start"] for event in payload["events"]),
                               "verifiedThrough": verified_through.isoformat()}
        annotate_published_points(payload, weeks, verified_through)
    return payload


def write_points_archive(archive, site, verified_through=None, *, ranking_update=None):
    payload = build_points_payload(archive, verified_through, ranking_update=ranking_update)
    install_points_archive(
        site, json.dumps(payload, ensure_ascii=False, separators=(",", ":"), allow_nan=False).encode(),
    )
    print(f"Points Breakdown archive: {len(payload['players']):,} players, {len(payload['matches']):,} matches.")


def install_points_archive(site, raw, *, ranking_assets=None):
    (site / "data/points-archive.json").write_bytes(raw)
    page = site / "app.html"
    html = page.read_text(encoding="utf-8-sig")
    if ranking_assets and '<meta name="wtarg-api" content="https://' in html:
        from cloudflare.ranking_assets import DEFAULT_PROJECT
        from cloudflare.source_checkpoint import validate_ranking_reference

        # Each immutable deployment has its own subdomain. Permit just the two files the reader verifies.
        validate_ranking_reference(ranking_assets, DEFAULT_PROJECT)
        origin = f"https://*.{DEFAULT_PROJECT}.pages.dev"
        sources = f"{origin}/manifest.json {origin}/points-archive.json"
        directive = "connect-src &#x27;self&#x27;"
        if html.count(directive) != 1:
            raise ValueError("The Points Breakdown page requires a single connect-src policy.")
        html = html.replace(directive, f"{directive} {sources}", 1)
    marker = '<meta name="wtarg-points-archive" content="data/points-archive.json">'
    page.write_text(html.replace("</head>", f"    {marker}\n    </head>", 1), encoding="utf-8-sig")
