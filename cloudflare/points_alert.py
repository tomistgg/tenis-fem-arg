"""Compare a published WTA ranking with the shared Points Breakdown calculation."""

import csv
import json
import os
import subprocess
from datetime import date, timedelta
from pathlib import Path
from urllib.parse import urlsplit

import requests

from ranking_publication import ACCEPTED_RANKING_STATUSES, load_ranking_status
from runtime_paths import PROJECT_ROOT

MAX_ARCHIVE_BYTES = 16_000_000


def points_ranking_rows(data_dir, cutoff):
    decade = (cutoff.year % 100) // 10 * 10
    path = data_dir / f"wta_rankings_{decade:02d}_{decade + 9:02d}.csv"
    with path.open(encoding="utf-8-sig", newline="") as handle:
        rows = [{"id": row["id"], "name": row["player"], "rank": int(row["rank"]), "points": int(row["points"])}
                for row in csv.DictReader(handle) if row["week_date"] == cutoff.isoformat()]
    return sorted(rows, key=lambda row: (row["rank"], row["id"]))


def read_points_archive(source):
    parts = urlsplit(source)
    if parts.scheme == "https" and parts.hostname and not parts.username and not parts.password:
        raw = bytearray()
        with requests.get(source, timeout=(5, 25), stream=True, allow_redirects=False) as response:
            response.raise_for_status()
            if response.status_code != 200:
                raise ValueError("The archive URL did not return a snapshot.")
            for chunk in response.iter_content(chunk_size=65_536):
                raw.extend(chunk)
                if len(raw) > MAX_ARCHIVE_BYTES:
                    raise ValueError("The archive snapshot exceeds the size limit.")
    else:
        with Path(source).open("rb") as handle:
            raw = handle.read(MAX_ARCHIVE_BYTES + 1)
        if len(raw) > MAX_ARCHIVE_BYTES:
            raise ValueError("The archive snapshot exceeds the size limit.")
    return json.loads(raw)


def compare_points(archive, data, cutoff, previous, rankings, *, candidates=None, previous_rankings=None):
    coverage = archive.get("coverage", {})
    if (date.fromisoformat(coverage.get("from", "")) > cutoff - timedelta(weeks=55)
            or date.fromisoformat(coverage.get("verifiedThrough", "")) < cutoff):
        raise ValueError("The verified singles archive does not cover the ranking cutoff.")
    payload = {
        "archive": archive,
        "data": {key: data[key] for key in ("pointsDistribution", "itfDrawSizes", "wtaDrawSizes")},
        "cutoff": cutoff.isoformat(),
        "previous": previous.isoformat(),
        "rankings": rankings,
        "commitmentCandidates": candidates or {},
        "previousRankings": previous_rankings or {},
    }
    script = PROJECT_ROOT / "cloudflare/points-audit.mjs"
    result = subprocess.run(["node", str(script)], input=json.dumps(payload, ensure_ascii=False), encoding="utf-8",
                            capture_output=True, check=True, timeout=60)
    return json.loads(result.stdout)


def accepted_points_alert(before, after, bootstrap):
    status = load_ranking_status(after)
    if status.get("status") not in ACCEPTED_RANKING_STATUSES:
        return None
    before_status = load_ranking_status(before)
    if status == before_status:
        return None
    cutoff = status.get("requested_date", "")
    try:
        ranking_day = date.fromisoformat(cutoff)
        rankings = points_ranking_rows(after, ranking_day)
        if not rankings:
            return {"cutoff": cutoff, "error": "The accepted ranking file has no rows for this date."}
        if before_status.get("requested_date") == cutoff and rankings == points_ranking_rows(before, ranking_day):
            return None
        source = os.environ.get("WTARG_POINTS_ARCHIVE", "").strip()
        if not source:
            return {"cutoff": cutoff, "error": "The collector has no verified all-player singles archive configured."}
        archive = read_points_archive(source)
        data = json.loads(bootstrap.read_bytes())["data"]
        previous = ranking_day - timedelta(days=7)
        if before_status.get("status") in ACCEPTED_RANKING_STATUSES and before_status.get("requested_date"):
            previous = min(ranking_day, date.fromisoformat(before_status["requested_date"]))
        return compare_points(archive, data, ranking_day, previous, rankings)
    except (OSError, ValueError, TypeError, KeyError, AttributeError, subprocess.SubprocessError):
        return {
            "cutoff": cutoff,
            "error": "The collector could not verify and compare the singles archive for this date.",
        }
