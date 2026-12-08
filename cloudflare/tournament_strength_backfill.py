"""Rebuild results from captured official singles data and dated WTN evidence."""

import argparse
import hashlib
import json
import re
import subprocess
from collections import defaultdict
from datetime import date, datetime, timedelta
from functools import lru_cache
from pathlib import Path

from bs4 import BeautifulSoup

from main_draw_wtn import _player_name, _positive_wtn, _roster
from time_utils import MADRID, madrid_today
from tstrength import (
    _draws_for_edition,
    _geometric_mean,
    _load_rankings_index,
    _strength_editions,
    merge_verified_strength,
    score_verified_draw,
    verified_draw_players,
)
from utils import (
    compress_tstrength_cache,
    expand_draws_store_cache,
    expand_entry_lists_cache,
    expand_tstrength_cache,
    normalize_player_name,
    save_json_file,
    tstrength_cache_key,
)

METRIC_FILES = {"tstrength_cache.json", "main_draw_wtn_gm.json"}


def _read(path, default=None):
    return json.loads(path.read_text(encoding="utf-8-sig")) if path.is_file() else default


def _wtn_complete(record):
    return bool(record.get("status") == "complete" and record.get("rosterHash") and not record.get("unfilledPositions")
                and record.get("playerCount", 0) > 0 and record.get("wtnPlayerCount") == record.get("playerCount")
                and _positive_wtn(record.get("wtn_gm")) is not None)


def apply_reviewed_metrics(reviewed, target):
    """Merge additive reviewed rows into the accepted collector sources."""
    strength_file = "tstrength_cache.json"
    accepted = expand_tstrength_cache(_read(target / strength_file, []), include_history=True)
    current = {tstrength_cache_key(row): row.get("metricVersion", 1) for row in accepted}
    candidates = [row for row in expand_tstrength_cache(_read(reviewed / strength_file, []))
                  if row.get("verifiedRoster") is True and row.get("historicalRecovery") is True
                  and row["metricVersion"] > current.get(tstrength_cache_key(row), 0)]
    combined, added = merge_verified_strength(accepted, candidates)
    if added:
        save_json_file(target / strength_file, compress_tstrength_cache(combined))

    wtn_file = "main_draw_wtn_gm.json"
    archive = _read(target / wtn_file, {})
    recovered = {key: row for key, row in _read(reviewed / wtn_file, {}).items()
                 if row.get("historicalRecovery") is True and _wtn_complete(row)
                 and not _wtn_complete(archive.get(key, {}))}
    if recovered:
        save_json_file(target / wtn_file, {**archive, **recovered})
    return {"ranking_scores": len(added), "wtn_scores": len(recovered)}


def _observation_date(observation):
    try:
        return date.fromisoformat(str(observation.get("observed_on") or observation.get("retrieved_at") or "")[:10])
    except ValueError:
        return None


def _dated_wtn(profile, key, start, end):
    saved = profile.get("main_draw_observations", {}).get(key, {})
    candidates = [saved]
    if profile.get("source") == "profile" or profile.get("source_key") == key:
        candidates.append(profile)
    readings = [(observed, v) for item in candidates if (observed := _observation_date(item))
                and start - timedelta(days=5) <= observed <= end and (v := _positive_wtn(item.get("wtn"))) is not None]
    return min(readings, key=lambda pair: (abs((pair[0] - start).days), pair[0])) if readings else None


def _official_roster(capture, edition, draw):
    path = capture / f"brackets-{edition['id']}-{edition['year']}.html"
    if not path.is_file():
        return []
    page = BeautifulSoup(path.read_bytes(), "html.parser")
    widget = page.select_one(f'[data-widget="tournament-draw/draw-controller"][data-event-id="{edition["id"]}"]'
                            f'[data-event-year="{edition["year"]}"]')
    kind = "LS" if draw == "MD" else "RS"
    tab = widget.select_one(f'.tournament-draw__tab[data-event-type="{kind}"]') if widget else None
    rounds = tab.select(".js-round-container[data-round-index]") if tab else []
    if not rounds:
        return []
    finals = rounds[-1].select(".js-match-status")
    if not finals or any(match.get("data-status") != "F" for match in finals):
        return []
    slots, players = rounds[0].select(".match-table__row"), []
    for slot in slots:
        player = slot.select_one(".match-table__player[data-player-id]")
        if player:
            name, identifier = player.select_one(".match-table__player-fullname"), player["data-player-id"]
            if not name or not name.get_text(strip=True) or not identifier.isdecimal() or identifier == "0":
                return []
            players.append({"id": identifier, "name": name.get_text(" ", strip=True)})
        elif not slot.select_one(".match-table__player-name--bye"):
            return []
    return players if len({player["id"] for player in players}) == len(players) else []


def recover_wtn(archive, snapshots, verified_wta):
    """Only complete main draws with an edition-time WTN for each player can become official scores."""
    recovered = {}
    coverage = {}
    for snapshot in snapshots:
        old_scores = _read(snapshot / "main_draw_wtn_gm.json", {})
        for key, row in old_scores.items():
            if _wtn_complete(row) and not _wtn_complete(archive.get(key, {})):
                recovered[key] = {**row, "historicalRecovery": True}
        profiles = _read(snapshot / "itf_wtn_cache.json", {})
        by_name = defaultdict(list)
        for identifier, profile in profiles.items():
            by_name[normalize_player_name(profile.get("name"))].append(identifier)
        draws = expand_draws_store_cache(_read(snapshot / "wtn_singles_draw_history.json", {}))
        for key, event in draws.items():
            if _wtn_complete(archive.get(key, {})) or key in recovered:
                continue
            previous = archive.get(key) or old_scores.get(key, {})
            meta = event.get("meta", {})
            start_text = str(meta.get("startDate") or previous.get("startDate", ""))[:10]
            end_text = str(meta.get("endDate") or previous.get("endDate", ""))[:10]
            draw = event.get("draws", {}).get("MDS")
            if not start_text or not end_text or end_text >= madrid_today().isoformat() or not draw or not previous:
                continue
            start, end = date.fromisoformat(start_text), date.fromisoformat(end_text)
            players, unfilled, fingerprint = _roster(draw)
            if not players or unfilled or fingerprint != previous.get("rosterHash"):
                continue
            if key.startswith("https://www.wtatennis.com/"):
                _, _, _, _, identifier, _, year, _ = key.split("/", 7)
                official = verified_wta.get((year, identifier))
                if official is None or {normalize_player_name(_player_name(player)) for player in players} != official:
                    continue
            values = []
            for player in players:
                identifier = str(player.get("itf_id") or (player.get("player_id") if key.startswith("w-itf-") else "")
                                 or "")
                if not identifier:
                    identifiers = by_name[normalize_player_name(_player_name(player))]
                    country = player.get("country")
                    matches = [pid for pid in identifiers if not country or profiles[pid].get("country") == country]
                    identifier = matches[0] if len(matches) == 1 else ""
                reading = _dated_wtn(profiles.get(identifier, {}), key, start, end)
                if reading:
                    values.append(reading)
            coverage[key] = max(coverage.get(key, 0), len(values))
            if len(values) == len(players):
                recovered[key] = {**previous, "status": "complete", "playerCount": len(players),
                                  "wtnPlayerCount": len(values), "unfilledPositions": 0,
                                  "wtn_gm": round(_geometric_mean([value for _, value in values]), 4),
                                  "observedOn": max(observed for observed, _ in values).isoformat(),
                                  "historicalRecovery": True}
    return recovered, coverage


@lru_cache(maxsize=32)
def _entry_capture_day(revision):
    if not re.fullmatch(r"[a-f0-9]{40}", revision or ""):
        raise ValueError("Historical singles WTN evidence needs its source revision.")
    stamp = subprocess.check_output(["git", "show", "-s", "--format=%aI", revision], text=True).strip()
    return datetime.fromisoformat(stamp).astimezone(MADRID).date()


def _entry_wtn_score(edition, draw, roster, index, evidence):
    if not roster or not evidence:
        return None
    values = index[(edition["id"], draw)]
    names = sorted({normalize_player_name(player) for player in roster})
    if len(names) != len(roster) or not all(name in values for name in names):
        return None
    observed = _entry_capture_day(evidence["revision"])
    start, end = date.fromisoformat(edition["startDate"]), date.fromisoformat(edition["endDate"])
    if not start - timedelta(days=5) <= observed <= end:
        return None
    key = evidence["list_key"] + ("#qualifying" if draw == "Q" else "")
    fingerprint = hashlib.sha256(json.dumps(names, ensure_ascii=False).encode()).hexdigest()
    return key, {
        "name": edition["name"], "level": edition["level"], "startDate": edition["startDate"],
        "endDate": edition["endDate"], "tournamentId": edition["id"], "draw": "QS" if draw == "Q" else "MDS",
        "wtn_gm": round(_geometric_mean([values[name] for name in names]), 4), "playerCount": len(names),
        "wtnPlayerCount": len(names), "unfilledPositions": 0, "status": "complete", "observedOn": observed.isoformat(),
        "source": "Saved singles WTN entry list", "sourceRevision": evidence["revision"], "rosterHash": fingerprint,
        "historicalRecovery": True,
    }


def backfill(capture, data, snapshots):
    history = expand_tstrength_cache(_read(data / "tstrength_cache.json", []), include_history=True)
    archived = _read(data / "main_draw_wtn_gm.json", {})
    rankings = _load_rankings_index(data)
    candidates, missing, verified_wta, entry_scores = [], [], {}, {}
    entry_wtn = _read(capture.parent / "historical-entries.json", {})
    for calendar in sorted(capture.glob("calendar-*.json")):
        year = calendar.stem.split("-")[1]
        for edition in _strength_editions(_read(calendar), year, madrid_today().isoformat()):
            matches = _read(capture / f"matches-{edition['id']}-{year}.json", [])
            historical = entry_wtn.get(edition["id"], {})
            index = defaultdict(dict)
            if historical.get("list_key", "").endswith(f"/{year}/player-list"):
                entries = expand_entry_lists_cache({historical["list_key"]: historical["rows"]})
                for entry in entries[historical["list_key"]]:
                    if (value := _positive_wtn(entry.get("wtn"))) is not None:
                        draw = "Q" if entry.get("type") == "QUAL" else "MD"
                        index[(edition["id"], draw)][normalize_player_name(entry["name"])] = value
            for draw in _draws_for_edition(edition):
                roster = verified_draw_players(edition, draw, matches)
                if not roster and (official := _official_roster(capture, edition, draw)):
                    edition.setdefault("officialRoster", {})[draw] = official
                    roster = verified_draw_players(edition, draw, matches)
                if draw == "MD" and roster:
                    verified_wta[(year, edition["id"])] = {normalize_player_name(player) for player in roster}
                if wtn := _entry_wtn_score(edition, draw, roster, index, historical):
                    entry_scores[wtn[0]] = wtn[1]
                score = score_verified_draw(edition, draw, matches, rankings, index, players=roster)
                if score:
                    candidates.append({**score, "historicalRecovery": True})
                else:
                    missing.append({"edition": edition["name"], "id": edition["id"], "year": year, "draw": draw,
                                    "reason": "no complete official roster or accepted ranking"})
    if not candidates:
        raise ValueError("The historical capture contains no verified Tournament Strength scores.")
    updated, revisions = merge_verified_strength(history, candidates)
    recovered, coverage = recover_wtn(archived, [data, *snapshots], verified_wta)
    recovered.update({key: score for key, score in entry_scores.items()
                      if not _wtn_complete(archived.get(key, {})) and key not in recovered})
    if revisions:
        save_json_file(data / "tstrength_cache.json", compress_tstrength_cache(updated))
    if recovered:
        save_json_file(data / "main_draw_wtn_gm.json", {**archived, **recovered})
    revisions = [(r["year"], r["name"], r["draw"]) for r in revisions]
    return {"verifiedRankDraws": len(candidates), "rankingUpdates": revisions,
            "unverifiedRankingDraws": missing, "wtnRecovered": sorted(recovered), "wtnEvidenceCoverage": coverage}


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--capture", type=Path, required=True)
    parser.add_argument("--data", type=Path, required=True)
    args = parser.parse_args()
    report = backfill(args.capture, args.data, sorted((args.capture / "wtn-evidence").glob("*")))
    output = args.capture / "strength-backfill-report.json"
    save_json_file(output, report)
    print(f"Verified {report['verifiedRankDraws']} draws, appended {len(report['rankingUpdates'])} scores, "
          f"and recovered {len(report['wtnRecovered'])} WTN scores. Report: {output}")


if __name__ == "__main__":
    main()
