"""Read the scheduled WTA snapshots from the shared Cloudflare Worker."""

import os

import requests


def shared_rankings_only() -> bool:
    return os.environ.get("WTARG_SHARED_RANKINGS_ONLY") == "1"


def shared_wta_snapshot(resource: str, *, week: str | None = None) -> dict:
    origin = os.environ.get("WTARG_SHARED_WTA_ORIGIN", "").rstrip("/")
    if not origin:
        return {}
    endpoint = {
        "calendar": "/data/wta-calendar", "rankings": "/data/rankings", "entries": "/entry-lists?current=1",
    }[resource]
    if week is not None:
        endpoint += "/" + week
    try:
        response = requests.get(origin + endpoint, timeout=(3, 8), allow_redirects=False)
        if response.status_code != 200 or "application/json" not in response.headers.get("Content-Type", ""):
            return {}
        document = response.json()
    except (requests.RequestException, ValueError):
        return {}
    snapshot = document.get("snapshot") if isinstance(document, dict) else None
    return snapshot if isinstance(snapshot, dict) else {}
