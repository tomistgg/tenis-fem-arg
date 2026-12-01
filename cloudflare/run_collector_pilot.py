"""Capture fixed, read-only probes through the isolated Cloudflare development preview."""

from __future__ import annotations

import argparse
import json
import time

import requests

from cloudflare.assess_import import ROOT, fingerprints, save_report
from time_utils import utc_now

PILOT = ROOT / "cloudflare" / ".local" / "pilot"
GROUPS = {
    "wta": ("calendar", "rankings", "matches", "history", "entry-list", "pdf-mds", "pdf-qs", "pdf-mdd"),
    "wta-pagination": ("p1-100", "p1-2000", "p15", "p16"),
    "itf": ("legacy-calendar", "calendar", "filters", "acceptance", "mds", "qs", "wtn", "details"),
}
BASE_URL = "http://127.0.0.1:8791"


def preview_json(path: str, token: str) -> dict:
    with requests.get(BASE_URL + path, headers={"x-pilot-token": token}, timeout=35, stream=True,
                      allow_redirects=False) as response:
        chunks, size = [], 0
        for chunk in response.iter_content(65536):
            size += len(chunk)
            if size > 24_000_000:
                raise ValueError("Preview response exceeds the diagnostic limit.")
            chunks.append(chunk)
        if response.status_code != 200:
            return {"preview_status": response.status_code, "error": "Preview invocation failed.",
                    "transport_valid": False}
        value = json.loads(b"".join(chunks))
        if not isinstance(value, dict):
            raise ValueError("Preview returned an unexpected diagnostic shape.")
        return value


def run(group: str) -> dict:
    token_line = (PILOT / ".dev.vars").read_text(encoding="utf-8").strip()
    name, separator, token = token_line.partition("=")
    if name != "PILOT_TOKEN" or not separator or len(token) < 24 or "\n" in token:
        raise ValueError("Use the isolated pilot's single, temporary PILOT_TOKEN binding.")
    before = fingerprints(ROOT / "data")
    health = preview_json("/health", token)
    if not health.get("ok") or health.get("database_bindings") is not False or not health.get("token_configured"):
        raise ValueError("The isolated pilot preview is not ready.")
    report = {
        "prepared_at": utc_now().isoformat(), "group": group, "health": health,
        "execution": "Wrangler --remote development preview; no production bindings or deployment",
        "timing_note": "Worker wall time is not billed CPU. This report does not establish domain completeness.",
        "source_files": before,
        "probes": [],
    }
    for position, suffix in enumerate(GROUPS[group]):
        if position and group == "itf":
            time.sleep(15)
        key = f"{group}-{suffix}"
        try:
            result = preview_json(f"/probe/{key}", token)
        except (requests.RequestException, ValueError) as error:
            result = {"transport_valid": False, "error": type(error).__name__, "key": key}
        result.setdefault("key", key)
        save_report(result, PILOT / "remote" / f"{key}.json", ROOT / "data")
        report["probes"].append({key: value for key, value in result.items()
                                 if key not in {"body_text", "body_base64"}})
        report["sources_unchanged"] = fingerprints(ROOT / "data") == before
        save_report(report, PILOT / f"remote-{group}.json", ROOT / "data")
        print(f"{key}: valid={result.get('transport_valid')} upstream={result.get('status')} "
              f"colo={result.get('colo')} wall_ms={result.get('wall_ms')}", flush=True)
        if not report["sources_unchanged"]:
            raise ValueError("Source data changed during the pilot; review the run before accepting it.")
    return report


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--group", choices=GROUPS, required=True)
    args = parser.parse_args()
    run(args.group)


if __name__ == "__main__":
    main()
