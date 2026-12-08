"""Compare a local Worker with the current Tournament Strength job using captured singles data."""

from __future__ import annotations

import argparse
import csv
import hashlib
import json
import logging
import subprocess
from datetime import date, datetime, timedelta
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

import tstrength
from time_utils import MADRID
from utils import expand_tstrength_cache, normalize_player_name

ROOT = Path(__file__).resolve().parents[1]
DEFAULT_REPLAY_WEEK = date(2026, 11, 2)
RANK_FIELDS = ("playerCount", "rankings", "hm", "gm")
WTN_FIELDS = ("wtnPlayerCount", "wtn_hm", "wtn_gm")


def read_capture(path: Path):
    text = path.read_text(encoding="utf-8-sig")
    # Wrangler sometimes includes a banner before its JSON, even with --json.
    return json.loads(text if text.lstrip().startswith(("[", "{")) else text[text.index("[\n  {"):])


def ranking_reference(data: Path, capture: Path, needed: set[str]):
    by_week = {week: [] for week in needed}
    with (data / "wta_rankings_20_29.csv").open(encoding="utf-8-sig", newline="") as handle:
        for row in csv.DictReader(handle):
            if row["week_date"] in by_week:
                by_week[row["week_date"]].append({"name": row["player"], "rank": int(row["rank"])})
    sources, worker_rows = {}, {}
    index_path = capture / "rank-index.json"
    index = {row["week_date"]: row for row in read_capture(index_path)[0]["results"]} if index_path.is_file() else {}
    current_path = capture / "rankings-public.json"
    current = read_capture(current_path) if current_path.is_file() else {}
    for week, rows in by_week.items():
        asset = capture / f"ranking-{week}.json"
        if current.get("date") == week:
            worker_rows[week] = current["rows"]
            sources[week] = "Cloudflare shared ranking"
        elif asset.is_file():
            raw = asset.read_bytes()
            saved = json.loads(raw)
            expected = index[week]
            if (saved["week_date"] != week or saved["series"] != "wta_singles"
                    or len(saved["rows"]) != expected["row_count"]
                    or hashlib.sha256(raw).hexdigest() != expected["content_hash"]):
                raise ValueError(f"The accepted Cloudflare ranking file failed verification for {week}.")
            worker_rows[week] = [{"name": row[3], "rank": int(row[1])} for row in saved["rows"] if row[1]]
            sources[week] = "Cloudflare Pages"
        else:
            worker_rows[week] = rows
            sources[week] = "saved CSV replay"
    return by_week, worker_rows, sources


def match_completion(match):
    stamp = match.get("MatchTimeStamp")
    if not stamp:
        return None
    played_at = datetime.fromisoformat(stamp)
    if played_at.tzinfo is None:
        played_at = played_at.replace(tzinfo=MADRID)
    duration = str(match.get("MatchTimeTotal") or "").split(":")
    if len(duration) == 3 and all(part.isdecimal() for part in duration):
        hours, minutes, seconds = map(int, duration)
        played_at += timedelta(hours=hours, minutes=minutes, seconds=seconds)
    return played_at


def input_cases(capture: Path, data: Path, replay_week: date):
    saved = expand_tstrength_cache(read_capture(data / "tstrength_cache.json"))
    cached = {(str(row["id"]), str(row["year"]), row["draw"]): row for row in saved}
    published = {}
    production_metrics = capture / "published-strength.json"
    if production_metrics.is_file():
        for row in read_capture(production_metrics)[0]["results"]:
            key = (str(row["id"]), str(row["year"]), row["draw"])
            published.setdefault(key, json.loads(row["payload_json"]))
    examples = []
    for file in sorted(capture.glob("wta-*-*.json")):
        _, identifier, year = file.stem.split("-")
        edition = cached.get((identifier, year, "MD")) or cached.get((identifier, year, "Q"))
        if edition:
            examples.append(("WTA completed matches", edition, read_capture(file)["matches"]))
    official = {(str(edition["id"]), str(edition["year"])): matches for _, edition, matches in examples}
    if (capture / "production-coverage.json").is_file():
        for row in read_capture(capture / "production-coverage.json")[0]["results"]:
            identifier, year = row["scope"].split(":")
            edition = cached.get((identifier, year, "MD")) or cached.get((identifier, year, "Q"))
            if edition:
                examples.append(("Cloudflare singles archive", edition, json.loads(row["payload_json"])["matches"]))
    entry_path = capture / "historical-entries.json"
    entries = read_capture(entry_path) if entry_path.is_file() else {}
    cases = []
    for source, edition, matches in examples:
        started = date.fromisoformat(edition["startDate"])
        # A completed WTA draw also gives us its final roster for replaying partial data safely.
        as_of = started + timedelta(days=8)
        capture_entry = entries.get(str(edition["id"]))
        if capture_entry and not capture_entry["list_key"].endswith(f"/{edition['year']}/player-list"):
            capture_entry = None
        for draw in tstrength._draws_for_edition(edition):
            fields = ("id", "name", "level", "startDate", "year", "city", "surface", "country")
            base = {field: edition[field] for field in fields}
            final = official.get((str(edition["id"]), str(edition["year"])), matches)
            players, _ = tstrength._extract_draw_players(final, "Q" if draw == "Q" else "M")
            known_entries = capture_entry["rows"] if capture_entry else None
            case = {"edition": base, "draw": draw, "today": as_of.isoformat(), "matches": matches,
                    "entries": known_entries, "officialRoster": players}
            key = (str(edition["id"]), str(edition["year"]), draw)
            prior = published.get(key, cached.get(key))
            metadata = {"source": source, "entryRevision": capture_entry["revision"] if capture_entry else None,
                        "published": prior if prior and prior["playerCount"] > 0 else None,
                        "publishedSource": "production D1" if key in published else "saved cache" if prior else None}
            cases.append((case, metadata))
            if source == "WTA completed matches" and replay_week <= started < replay_week + timedelta(days=7):
                completion = [(match_completion(match), match) for match in matches]
                for offset in range(7):
                    replay_day = replay_week + timedelta(days=offset)
                    cutoff = datetime.combine(replay_day + timedelta(days=1), datetime.min.time(), tzinfo=MADRID)
                    replay = [match for completed, match in completion if completed and completed < cutoff]
                    cases.append(({**case, "today": replay_day.isoformat(), "matches": replay},
                                  {**metadata, "source": "one-week result replay", "published": None}))
    upcoming = capture / "upcoming-editions.json"
    if upcoming.is_file():
        for case in read_capture(upcoming):
            cases.append((case, {"source": "Cloudflare upcoming edition", "entryRevision": None, "published": None}))
    if not cases:
        raise ValueError("No captured tournament editions matched the saved Tournament Strength data.")
    return cases


def legacy_ranks(rows):
    index = {}
    for row in rows:
        key = normalize_player_name(row["name"])
        index[key] = row["rank"]
        if len(parts := key.split()) >= 3:
            index.setdefault(" ".join(parts[:2]), row["rank"])
    return index


def legacy_result(case, rankings, cache_path):
    edition, draw, date_str = case["edition"], case["draw"], case["today"]
    wtn = {(str(edition["id"]), "Q"): {}, (str(edition["id"]), "MD"): {}}
    for row in case["entries"] or []:
        try:
            value = float(row.get("wtn") or "")
        except ValueError:
            continue
        if value > 0:
            section = "Q" if row["type"] == "QUAL" else "MD"
            wtn[(str(edition["id"]), section)][normalize_player_name(row["name"])] = value
    with patch.multiple(
        tstrength,
        TSTRENGTH_CACHE=cache_path,
        time=SimpleNamespace(sleep=lambda _: None),
        madrid_today=lambda: date.fromisoformat(date_str),
        _load_rankings_index=lambda: rankings,
        _load_entry_wtn_index=lambda: wtn,
        _fetch_tournaments_range=lambda *_: [edition],
        _fetch_tournament_matches=lambda *_: case["matches"],
        save_json_file=lambda *_: None,
    ):
        rows = tstrength.build_tstrength_data(from_year=edition["year"], full_backfill=True)
    row = next((row for row in rows if row["draw"] == draw), None)
    week = tstrength._resolve_ranking_week(edition["startDate"], draw, rankings, sorted(rankings)) if rankings else ""
    players, _ = tstrength._extract_draw_players(case["matches"], "Q" if draw == "Q" else "M")
    return {"status": "complete" if row else "pending", "rankingWeek": week, "players": players, **(row or {})}


def differences(candidate, expected, fields):
    return {key: {"worker": candidate.get(key), "python": expected.get(key)}
            for key in fields if candidate.get(key) != expected.get(key)}


def run(capture: Path, data: Path, replay_week: date):
    cases = input_cases(capture, data, replay_week)
    weeks = {}
    for case, _ in cases:
        start = date.fromisoformat(case["edition"]["startDate"]) - timedelta(days=case["draw"] == "Q")
        week = start - timedelta(days=start.weekday())
        key = (case["edition"]["id"], case["draw"])
        weeks[key] = week
    ours, cloud, ranking_sources = ranking_reference(data, capture, {week.isoformat() for week in weeks.values()})
    baseline = {week: legacy_ranks(rows) for week, rows in ours.items() if rows}
    inputs, report = [], []
    for index, (case, metadata) in enumerate(cases):
        cutoff = min(weeks[(case["edition"]["id"], case["draw"])], date.fromisoformat(case["today"]))
        available = max((week for week in baseline if week <= cutoff.isoformat()), default="")
        ranks = {available: cloud[available]} if available else {}
        reference = legacy_result(case, {available: baseline[available]} if available else {},
                                  str(capture / "unused-reference-cache.json"))
        inputs.append({"key": str(index), "input": {**case, "rankingWeeks": ranks}})
        report.append({**metadata, "edition": case["edition"]["name"], "draw": case["draw"], "date": case["today"],
                       "rankingSource": ranking_sources.get(available), "python": reference})
    fixture = capture / "worker-inputs.json"
    fixture.write_text(json.dumps(inputs, ensure_ascii=False), encoding="utf-8")
    output = subprocess.run(["node", str(ROOT / "cloudflare/worker/verify-tournament-strength.mjs"), str(fixture)],
                            capture_output=True, check=True, encoding="utf-8")
    worker = json.loads(output.stdout)
    for record, checked in zip(report, worker["results"], strict=True):
        candidate, reference, published = checked["result"], record["python"], record.pop("published")
        fields = ("status", "players", "rankingWeek")
        if reference["status"] == candidate["status"] == "complete":
            fields += RANK_FIELDS + WTN_FIELDS if candidate["wtnPlayerCount"] is not None else RANK_FIELDS
        record["worker"] = candidate
        record["differences"] = differences(candidate, reference, fields)
        saved_fields = RANK_FIELDS + WTN_FIELDS if published and published.get("wtnPlayerCount") else RANK_FIELDS
        record["publishedDifferences"] = differences(candidate, published, saved_fields) if published else None
    completed = [item for item in report if item["worker"]["status"] == "complete"]
    replay = [item for item in report if item["source"] == "one-week result replay"]
    saved_differences = sorted({(item["edition"], item["draw"]) for item in report if item["publishedDifferences"]})
    counts = {"cases": len(report), "completed": len(completed),
              "completed_nonmatching": sum(bool(item["differences"]) for item in completed),
              "replay_dates": len({item["date"] for item in replay}),
              "replay_stage_differences": sum("status" in item["differences"] for item in replay),
              "published_draws_with_differences": saved_differences}
    path = capture / "report.json"
    summary = {"localCalculationCpuMs": worker["localCpuMs"], "summary": counts, "cases": report}
    path.write_text(json.dumps(summary, ensure_ascii=False, indent=2), encoding="utf-8")
    for record in report:
        if record["source"] != "one-week result replay":
            print(record["source"], record["edition"], record["draw"], record["worker"]["status"],
                  "reference differences", ",".join(record["differences"]) or "none",
                  "saved differences", ",".join(record["publishedDifferences"] or {}) or "none")
    print(f"Compared {len(report)} cases. Local calculation CPU {worker['localCpuMs']:.3f} ms per draw.")
    print(json.dumps(counts))
    print(f"Report saved to {path}")


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--capture", type=Path, default=ROOT / "cloudflare/.local/tournament-strength-pilot")
    parser.add_argument("--data", type=Path, default=ROOT / "data")
    parser.add_argument("--replay-week", type=date.fromisoformat, default=DEFAULT_REPLAY_WEEK)
    args = parser.parse_args()
    logging.getLogger("wtarg.tstrength").setLevel(logging.ERROR)
    run(args.capture, args.data, args.replay_week)


if __name__ == "__main__":
    main()
