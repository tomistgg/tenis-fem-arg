"""Register the players already observed in official draw feeds."""

from __future__ import annotations

import json
import re
import sqlite3
from collections import Counter, defaultdict
from contextlib import closing, suppress
from dataclasses import dataclass
from datetime import date, timedelta
from pathlib import Path

from canonical_data import (
    IGNORED_ITF_IDENTITY_IDS,
    PlayerIdentityIndex,
    PlayerRecord,
    compact_text,
    load_player_rows,
    normalized_name,
    write_player_rows,
)
from cloudflare.collector_client import CollectorClient, CollectorError
from cloudflare.import_catalog import PROVIDER_CALENDARS, calendar_identity
from cloudflare.itf_history_reconciliation import accepted_itf_matches
from points_archive import COUNTRY_CODES
from time_utils import madrid_today, parse_utc_timestamp
from utils import expand_calendar_snapshot, expand_draws_store_cache

REGISTRY = "player_aliases_wta_itf.json"
REVIEW_FILE = "draw-player-review.html"
OTHER = {"itf": "wta", "wta": "itf"}
PLACEHOLDERS = {"bye", "lucky loser", "qualifier", "qualifying", "to be determined", "tbd", "unknown"}
WTA_DIRECTORY_LIMIT = 48
WTA_DIRECTORY_WAIT = timedelta(days=14)
WTA_DIRECTORY_RECHECK = timedelta(days=30)


@dataclass(frozen=True)
class DrawPlayer:
    source: str
    identifier: str
    name: str
    country: str
    draw: str
    played_on: str = ""


def player_id(source, value):
    identifier = compact_text(value)
    if re.fullmatch(r"[1-9][0-9]{0,14}", identifier) and (source != "itf" or identifier.startswith("800")):
        return identifier
    return ""


def display_order(name):
    last, sep, first = name.partition(",")
    if not sep:
        return name
    return compact_text(f"{first} {last.title() if last.isupper() else last}")


def country_key(value):
    code = compact_text(value).upper()
    return COUNTRY_CODES.get(code, code) if re.fullmatch(r"[A-Z]{3}", code) else ""


def draw_player(source, event, kind, value, *, label=False, played_on=""):
    name = compact_text(value.get("name"))
    if name.lower() in PLACEHOLDERS:
        return None
    identifier = player_id(source, value.get(f"{source}_id") or value.get("id"))
    if identifier or name:
        return DrawPlayer(source, identifier, display_order(name) if label else name, country_key(value.get("country")),
                          f"{event} {kind}".strip(), played_on)
    return None


def draw_tournament_names(directory):
    names = {source: {} for source in OTHER}
    mapping = directory / "itf_event_filters_cache.json"
    itf_ids = json.loads(mapping.read_bytes()) if mapping.is_file() else {}
    calendars = (*PROVIDER_CALENDARS, ("calendar_snapshot.json", expand_calendar_snapshot, ""))
    for filename, decoder, source in calendars:
        path = directory / filename
        if not path.is_file():
            continue
        calendar = decoder(json.loads(path.read_bytes()))
        items = calendar.get("items", []) if isinstance(calendar, dict) else calendar or []
        for item in items:
            tour = source or compact_text(item.get("source")).lower()
            if tour not in OTHER:
                continue
            key = calendar_identity(tour, item)
            name = compact_text(
                item.get("name") or item.get("title") or (item.get("tournamentGroup") or {}).get("name")
            )
            if key and name:
                names[tour][key.removeprefix("wta:")] = name
                if tour == "itf" and itf_ids.get(key):
                    names[tour][str(itf_ids[key])] = name
    return names


def saved_draw_players(directory, names=None):
    names = names or {}
    raw_path = directory / "itf_drawsheets_cache.json"
    if raw_path.is_file():
        for event, snapshot in json.loads(raw_path.read_bytes()).items():
            identifier, _, classification = event.partition("_")
            label = names.get("itf", {}).get(identifier, event)
            kind = {"M": "MDS", "Q": "QS"}.get(classification[:1], "")
            sheet = snapshot.get("data") or {}
            for group in [*(sheet.get("koGroups") or []), *(sheet.get("rrGroups") or [])]:
                for rnd in group.get("rounds") or []:
                    for match in rnd.get("matches") or []:
                        for team in match.get("teams") or []:
                            for person in team.get("players") or [team.get("player")]:
                                if person:
                                    name = compact_text(f"{person.get('givenName') or ''} "
                                                        f"{person.get('familyName') or ''}")
                                    yield draw_player("itf", label, kind, {"id": person.get("playerId"),
                                                                          "name": name,
                                                                          "country": person.get("nationality")})
    draw_path = directory / "draws_store_cache.json"
    if draw_path.is_file():
        for event, tournament in expand_draws_store_cache(json.loads(draw_path.read_bytes())).items():
            source = "itf" if event.startswith("w-itf-") else "wta"
            label = tournament.get("name") or event
            for kind, draw in (tournament.get("draws") or {}).items():
                for slot in draw.get("players") or []:
                    for person in slot.get("members") or [slot]:
                        yield draw_player(source, label, kind, person, label=True)


def live_draw_players(client, source, names, shadow=None):
    cursor = ""
    for _ in range(128):
        page = client.call("GET", f"/draw-identities/{source}" + (f"/{cursor}" if cursor else ""))
        if shadow is not None and shadow[source] is not None:
            ids = page.get("unregisteredIds")
            if isinstance(ids, list) and all(isinstance(value, str) and player_id(source, value) for value in ids):
                shadow[source].update(ids)
            else:
                shadow[source] = None
        for draw in page["draws"]:
            event = draw["event"]
            label = names.get(event.split("_", 1)[0], event)
            played = set()
            observed = ""
            if source == "itf" and draw["type"] in {"MDS", "QS"} and draw.get("playedIds"):
                with suppress(TypeError, ValueError):
                    observed = madrid_today(parse_utc_timestamp(draw.get("resultsSavedAt"))).isoformat()
                    played = set(draw["playedIds"])
            for player in draw["players"]:
                yield draw_player(source, label, draw["type"], player, label=source == "wta",
                                  played_on=observed if player.get("id") in played else "")
        following = page["next"]
        if following is None:
            return
        if not isinstance(following, str) or not re.fullmatch(r"[0-9_:MQ]{1,24}", following) or following <= cursor:
            raise CollectorError("The draw alias feed returned an invalid cursor.")
        cursor = following
    raise CollectorError("The draw alias feed exceeded its page limit.")


def name_key(name, country):
    # Initials and surname-only labels can still be resolved by ID.
    name = normalized_name(name)
    words = [word for word in name.split() if re.search(r"[^\W\d_]{2}", word)]
    return (name, country) if country and len(words) >= 2 else None


def archive_players(database):
    with closing(sqlite3.connect(database.resolve().as_uri() + "?mode=ro", uri=True)) as connection:
        rows = connection.execute("""
            SELECT m.source, json_extract(player.value,'$[0]'), json_extract(player.value,'$[1]'),
                   json_extract(player.value,'$[2]'),
                   min(CASE WHEN m.source='itf' AND m.winner_side IN (1, 2)
                            AND m.status IN ('completed', 'retired')
                       THEN coalesce(nullif(m.played_on, ''), m.end_date) END)
            FROM wtarg_match_archive m, json_each(m.participants_json) team, json_each(team.value) player
            WHERE m.draw IN ('MDS', 'QS') AND (m.source='itf' OR m.source='wta' AND lower(m.category)<>'grand slam')
            GROUP BY m.source, 2, 3, 4
            ORDER BY m.source, 2, 3, 4
        """)
        for source, identifier, name, country, played_on in rows:
            player = draw_player(source, "", "", {"id": identifier, "name": name, "country": country},
                                 played_on=played_on or "")
            if player and player.identifier:
                yield player


def update_draw_registry(path: Path, players, reviewed, archived=()):
    rows = load_player_rows(path)
    index = PlayerIdentityIndex(rows)
    originals = {row["player_key"]: row for row in rows}
    owners = {(source, identifier): originals[record.player_key] for record in index.records
              for source in OTHER for identifier in record.source_ids(source)}
    names = defaultdict(set)
    keyed = defaultdict(set)
    details = {}
    reviewed_details = {}
    verified = defaultdict(set)
    reviewed_ids = {}
    first_played = {}
    ignored_keys = {("itf", identifier) for identifier in IGNORED_ITF_IDENTITY_IDS}

    def remember(key, name, country):
        if key in ignored_keys:
            return
        if match := name_key(name, country):
            names[key].add(match)
            keyed[key[0], match].add(key)

    for record in index.records:
        for source in OTHER:
            for identifier in record.source_ids(source):
                key = source, identifier
                for name in record.names():
                    remember(key, name, country_key(record.country))

    for record in reviewed:
        for source, other in OTHER.items():
            for identifier in record.source_ids(source):
                key = source, identifier
                match = other, getattr(record, f"{other}_id")
                if match[1] and match not in ignored_keys:
                    verified[key].add(match)
                reviewed_ids[key] = record.source_ids(source)
                reviewed_details[key] = (getattr(record, f"{source}_name"), country_key(record.country))

    def remember_player(player):
        key = player.source, player.identifier
        if player.played_on:
            first_played[player.identifier] = min(first_played.get(player.identifier, player.played_on),
                                                  player.played_on)
        previous = details.get(key, ("", ""))
        if not previous[0] and (player.source == "itf" or name_key(player.name, "ANY")):
            details[key] = (player.name, player.country)
        remember(key, player.name, player.country)

    for player in players:
        if player.identifier:
            remember_player(player)
    for key, detail in reviewed_details.items():
        if detail[0] and not details.get(key, ("", ""))[0]:
            details[key] = detail
    for player in archived:
        remember_player(player)

    def observed_key(player):
        key = player.source, player.identifier
        if not player.identifier and (match := name_key(player.name, player.country)):
            matches = keyed[player.source, match]
            if len(matches) == 1:
                key, = matches
        elif not player.identifier and player.source == "wta" and name_key(player.name, "ANY"):
            # WTA PDFs can omit both IDs and nationalities. Only reuse a unique, registered full name.
            record = index.resolve("wta", name=player.name)
            if record and record.wta_id:
                key = "wta", record.wta_id
        return key

    primary = {key for player in players if (key := observed_key(player))[1]}

    def candidates(key):
        if key in ignored_keys:
            return set()
        if key in verified and verified[key]:
            return verified[key]
        other = OTHER[key[0]]
        return {match for name in names[key] for match in keyed[other, name]}

    def attach(row, key):
        source, identifier = key
        name, country = details.get(key, ("", ""))
        if row.get(f"{source}_id"):
            row.setdefault(f"additional_{source}_ids", []).append(identifier)
        else:
            row[f"{source}_id"] = identifier
        if name and not row.get(f"{source}_name"):
            row[f"{source}_name"] = name
        if country and not row.get("country"):
            row["country"] = country
        owners[key] = row

    added = linked = 0
    occupied_names = set(index.by_display_name)
    conflicts = {}
    for key in sorted(primary):
        source, identifier = key
        direct = owners.get(key)
        if direct and direct.get(f"{OTHER[source]}_id"):
            continue
        possible = candidates(key)
        pair = None
        reviewed_pair = False
        if len(possible) == 1:
            candidate, = possible
            reviewed_pair = candidate in verified[key]
            if reviewed_pair or candidates(candidate) == {key}:
                pair = candidate
        other = owners.get(pair)
        occupied = other.get(f"{source}_id") if other else None
        different_owners = direct and other and direct is not other
        different_id = occupied and occupied not in reviewed_ids.get(key, ())
        accepted_countries = {country_key(row.get("country")) for row in (direct, other) if row} - {""}
        matching_countries = (
            {country for _, country in names[key] & names[pair]} if pair and not reviewed_pair else set()
        )
        different_country = matching_countries and not accepted_countries <= matching_countries
        if pair and (different_owners or different_id or different_country):
            conflicts[key] = sorted(identifier for _, identifier in possible)
            pair = other = None
        elif possible and pair is None:
            conflicts[key] = sorted(identifier for _, identifier in possible)

        row = direct or other
        if row is None:
            keys = sorted((key, pair)) if pair else [key]
            display = next((details[k][0] for k in keys if k in details and details[k][0]), "")
            if not display:
                continue
            prefix, canonical_id = keys[-1]
            canonical_name = display
            if normalized_name(display) in occupied_names:
                canonical_name = f"{display} ({prefix.upper()} {canonical_id})"
            row = {"player_key": f"{prefix}:{canonical_id}", "display_name": canonical_name,
                   "presentation_name": display}
            occupied_names.add(normalized_name(canonical_name))
            rows.append(row)
            added += 1
        if not direct:
            attach(row, key)
        if pair and not other:
            attach(row, pair)
        if pair:
            linked += 1

    missing, unlinked = {}, {}
    for player in players:
        key = observed_key(player)
        if key in ignored_keys:
            continue
        row = owners.get(key)
        detail = {"source": player.source, "id": key[1], "name": player.name or (row or {}).get("display_name", ""),
                  "country": player.country or (row or {}).get("country", ""), "draw": player.draw}
        if row is None:
            missing.setdefault((key, "" if key[1] else player.name), detail)
        elif not row.get(f"{OTHER[player.source]}_id"):
            if key in conflicts:
                detail["candidate_ids"] = conflicts[key]
            unlinked.setdefault(key, detail)

    missing_rows = list(missing.values())
    if added or linked:
        PlayerIdentityIndex(rows)
        write_player_rows(path, rows)
    return {"checked": len(primary) + sum(not item["id"] for item in missing_rows), "added": added, "linked": linked,
            "missing_aliases": missing_rows, "unlinked": list(unlinked.values()), "first_played": first_played}


def compare_draw_id_detection(accepted_data, live_players, shadow, unlinked):
    """Use the same Worker draws and accepted registry for both detection paths."""
    index = PlayerIdentityIndex(load_player_rows(accepted_data / REGISTRY))
    review_ids = {(row["source"], row["id"]) for row in unlinked
                  if not index.resolve(row["source"], player_id=row["id"])}
    sources = {}
    for source, worker_ids in shadow.items():
        if worker_ids is None:
            sources[source] = {"status": "unavailable"}
            continue
        ignored = IGNORED_ITF_IDENTITY_IDS if source == "itf" else set()
        seen = {player.identifier for player in live_players if player.source == source and player.identifier} - ignored
        # The Worker checks provider IDs. The collector filters placeholder labels and reviewed exclusions.
        worker_new = worker_ids & seen
        collector_new = {identifier for identifier in seen if not index.resolve(source, player_id=identifier)}
        new_for_review = {identifier for tour, identifier in review_ids if tour == source}
        sources[source] = {
            "status": "compared", "live_ids": len(seen), "worker_new_ids": len(worker_new),
            "collector_new_ids": len(collector_new), "worker_only_ids": sorted(worker_new - collector_new),
            "collector_only_ids": sorted(collector_new - worker_new),
            "worker_ids_for_review": sorted(worker_new & new_for_review),
            "review_ids_outside_worker_draws": sorted(new_for_review - seen),
        }
    return sources


def audit_draw_aliases(data: Path, client: CollectorClient, reviewed_path: Path, singles_archive: Path | None = None,
                       accepted_data: Path | None = None):
    # Native sheets preserve the official ITF name. Prefer them to labels in the old draw cache.
    names = draw_tournament_names(data)
    if client.itf_draw_source_enabled:
        with suppress(CollectorError):
            schedule = client.call("GET", "/wtarg/v1/itf-schedule", public=True, params={"coverage": "1"})
            for draw in (schedule.get("snapshot") or {}).get("rosters", []):
                if draw.get("event_id") and draw.get("name"):
                    names["itf"].setdefault(str(draw["event_id"]), draw["name"])
    feeds = []
    unavailable = []
    shadow = {}
    for source in OTHER:
        if not getattr(client, f"{source}_draw_source_enabled"):
            continue
        shadow[source] = set()
        try:
            feeds.extend(player for player in live_draw_players(client, source, names[source], shadow) if player)
        except CollectorError as error:
            unavailable.append(f"{source.upper()}: {error}")
            shadow[source] = None
    native = [player for player in saved_draw_players(data, names) if player]
    reviewed = [PlayerRecord.from_mapping(update["record"]) for update in json.loads(reviewed_path.read_bytes())]
    archived = archive_players(singles_archive) if singles_archive else ()
    result = update_draw_registry(data / REGISTRY, [*feeds, *native], reviewed, archived)
    if accepted_data is not None:
        result["shadow"] = compare_draw_id_detection(accepted_data, feeds, shadow, result["unlinked"])
    return {**result, "unavailable": unavailable}


def _directory_page(client, surname, page):
    data = client.paced_request("/wta-directory", {"name": surname, "page": page})
    if status := data.get("providerStatus"):
        raise ValueError(f"HTTP {status}")
    if not isinstance(data.get("pageInfo"), dict):
        raise ValueError("Invalid WTA directory response")
    info, rows = data["pageInfo"], data.get("content")
    pages = info.get("numPages")
    if (info.get("page") != page or type(pages) is not int or pages < 0 or
            not isinstance(rows, list) or len(rows) > 100 or (not rows and pages > 0) or (rows and not pages)):
        raise ValueError("Incomplete WTA directory page")
    return rows, pages


def _directory_matches(name, country, rows):
    words = normalized_name(name).split()
    matches = {}
    for row in rows:
        if not isinstance(row, dict):
            raise ValueError("Invalid WTA directory player")
        identifier = player_id("wta", row.get("id"))
        raw_name = row.get("fullName")
        full_name = compact_text(raw_name) if isinstance(raw_name, str) else ""
        if not identifier or not full_name or len(full_name) > 160:
            raise ValueError("Invalid WTA directory identity")
        if country and country_key(row.get("countryCode")) != country:
            continue
        candidate = normalized_name(full_name).split()
        # A provider may include extra middle names. Require the exact first and last names.
        if candidate == words or (country and candidate and candidate[0] == words[0] and candidate[-1] == words[-1]
                                  and set(words) <= set(candidate)):
            matches[identifier] = full_name
    return matches


def first_itf_results(data, observed):
    """Include dated singles results from the accepted match history, including both sides."""
    first = dict(observed)
    if (data / "itf_matches_arg.csv").is_file():
        for row in accepted_itf_matches(data):
            if (row["matchType"] != "ITF" or row["draw"] not in {"M", "Q"} or
                    not re.search(r"[1-9]", row["result"] or "") or
                    normalized_name(row.get("resultStatusDesc")) in {"bye", "walkover"}):
                continue
            try:
                played = date.fromisoformat(row["date"]).isoformat()
            except (TypeError, ValueError):
                continue
            for field in ("winnerId", "loserId"):
                if pid := player_id("itf", row.get(field)):
                    first[pid] = min(first.get(pid, played), played)
    return first


def _link_exact_directory_matches(path, rows, index, cache, eligible, active):
    """Only attach a unique, unclaimed WTA ID for an exact full name and known country."""
    claims = Counter(wid for entry in cache.values() for wid in entry["matches"])
    by_key = {row["player_key"]: row for row in rows}
    linked = set()
    for pid, since in eligible.items():
        entry = cache[pid]
        if entry.get("checked", "") < since or not entry["country"] or len(entry["matches"]) != 1:
            continue
        (wid, full_name), = entry["matches"].items()
        if (wid in index.by_wta_id or claims[wid] != 1 or active.get(pid, {}).get("candidate_ids")
                or normalized_name(entry["name"]) != normalized_name(full_name)):
            continue
        record = index.by_itf_id[pid]
        if index.resolve("itf", name=entry["name"]) is not record:
            continue
        by_key[record.player_key].update(wta_id=wid, wta_name=full_name)
        linked.add(pid)
    if linked:
        PlayerIdentityIndex(rows)
        write_player_rows(path, rows)
    return linked


def review_wta_directory(data, client, aliases, previous, today):
    """Search eligible ITF players, link exact matches and report remaining candidates."""
    path = data / REGISTRY
    rows = load_player_rows(path)
    index = PlayerIdentityIndex(rows)
    active = {row["id"]: row for row in aliases["unlinked"] if row["source"] == "itf"}
    players = {}
    for record in index.records:
        pid = player_id("itf", record.itf_id)
        if not pid or pid in IGNORED_ITF_IDENTITY_IDS or record.source_ids("wta"):
            continue
        name = display_order(record.itf_name or record.presentation_name)
        if len(name) > 160 or not name_key(name, "ANY"):
            continue
        players[pid] = (name, country_key(record.country))

    first = first_itf_results(data, aliases.pop("first_played", {}))
    cache = {}
    eligible = {}
    for pid, (name, country) in players.items():
        old = previous.get(pid, {})
        if (old.get("name"), old.get("country")) == (name, country):
            cache[pid] = old.copy()
        # A draw may expire while the player is still waiting for the first search.
        dates = [value for value in (first.get(pid), old.get("firstPlayed")) if value]
        if not dates:
            continue
        try:
            played = date.fromisoformat(min(dates))
        except ValueError:
            continue
        if played > today:
            continue
        entry = cache.setdefault(pid, {"name": name, "country": country, "matches": {}})
        entry["firstPlayed"] = played.isoformat()
        start = played + WTA_DIRECTORY_WAIT
        if start <= today:
            eligible[pid] = start.isoformat()

    cutoff = (today - WTA_DIRECTORY_RECHECK).isoformat()
    due = [pid for pid, since in eligible.items()
           if cache[pid].get("checked", "") < since or cache[pid]["checked"] <= cutoff]
    due.sort(key=lambda pid: (pid not in active, cache[pid].get("checked", ""), pid))
    pages = {}
    requests_made = 0
    for pid in due:
        name, country = players[pid]
        surname = normalized_name(name).split()[-1]
        try:
            if surname not in pages:
                if requests_made >= WTA_DIRECTORY_LIMIT:
                    break
                requests_made += 1
                results, count = _directory_page(client, surname, 0)
                if count > WTA_DIRECTORY_LIMIT:
                    aliases["unavailable"].append(f"WTA directory: too many pages for {surname}")
                    continue
                if requests_made + count - 1 > WTA_DIRECTORY_LIMIT:
                    break
                for page in range(1, count):
                    requests_made += 1
                    batch, total = _directory_page(client, surname, page)
                    if total != count:
                        raise ValueError("WTA directory changed during pagination")
                    results.extend(batch)
                pages[surname] = results
            matches = _directory_matches(name, country, pages[surname])
        except (ValueError, CollectorError) as error:
            aliases["unavailable"].append(f"WTA directory: {error}")
            break
        cache[pid].update(checked=today.isoformat(), matches=matches)

    linked = _link_exact_directory_matches(path, rows, index, cache, eligible, active)
    if linked:
        aliases["linked"] += len(linked)
        aliases["unlinked"] = [row for row in aliases["unlinked"]
                               if row["source"] != "itf" or row["id"] not in linked]
    for pid, row in active.items():
        if pid not in players:
            continue
        row.pop("search_pending", None)
        played = cache.get(pid, {}).get("firstPlayed")
        if not played:
            row["search_pending"] = "Waiting for a played singles match"
        elif pid not in eligible:
            row["search_pending"] = f"Eligible from {date.fromisoformat(played) + WTA_DIRECTORY_WAIT}"
        elif cache[pid].get("checked", "") < eligible[pid]:
            row["search_pending"] = "WTA search pending"

    for pid, since in eligible.items():
        if pid in linked:
            continue
        entry = cache[pid]
        matches = entry["matches"]
        if not matches or entry.get("checked", "") < since:
            continue
        if pid not in active:
            active[pid] = {"id": pid, "source": "itf", "name": entry["name"], "country": entry["country"],
                           "draw": "ITF registry"}
            aliases["unlinked"].append(active[pid])
        row = active[pid]
        row["wta_matches"] = matches
        row["candidate_ids"] = sorted(set(row.get("candidate_ids", [])) | matches.keys())
        new = sorted(matches.keys() - previous.get(pid, {}).get("matches", {}).keys())
        if new:
            row["new_candidate_ids"] = new
    with_results = sum("firstPlayed" in entry for entry in cache.values())
    aliases["directory"] = {
        "requests": requests_made, "eligible": len(eligible),
        "checked": sum(cache[pid].get("checked", "") >= since for pid, since in eligible.items()),
        "waiting_for_match": len(players) - with_results, "waiting_for_14_days": with_results - len(eligible),
    }
    return {pid: entry for pid, entry in cache.items() if pid not in linked}


def new_unlinked_draw_players(accepted_data, unlinked):
    index = PlayerIdentityIndex(load_player_rows(accepted_data / REGISTRY))
    return [
        item for item in unlinked
        if item.get("new_candidate_ids") or not index.resolve(item["source"], player_id=item["id"])
    ]


def write_draw_review(path, unlinked, new):
    new_ids = {(item["source"], item["id"]) for item in new}
    rows = [{**item, "new": (item["source"], item["id"]) in new_ids} for item in unlinked]
    rows.sort(key=lambda item: (not item["new"], item["name"].casefold(), item["source"], item["id"]))
    template = Path(__file__).with_name(REVIEW_FILE).read_text(encoding="utf-8")
    # Keep provider text inside the JSON script element even if it includes markup.
    path.write_text(template.replace("__DRAW_REVIEW_ROWS__", json.dumps(rows).replace("<", "\\u003c")),
                    encoding="utf-8")
