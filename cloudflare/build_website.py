"""Build website code from an accepted checkpoint without collecting or publishing data."""

from __future__ import annotations

import argparse
import os
import re
import shutil
import socket
import subprocess
import sys
import uuid
from pathlib import Path
from unittest.mock import patch

import requests

from cloudflare.assess_import import ROOT, fingerprints, read_json
from cloudflare.collector_client import PUBLIC_DRAW_READ, CollectorClient, CollectorError, fetch_source_blob
from cloudflare.prepare_read_release import digest, encoded, resources_from_site
from cloudflare.source_checkpoint import unpack_sources, validate_manifest
from cloudflare.verify_import_views import _instant
from time_utils import utc_timestamp

LOCAL = ROOT / "cloudflare/.local"
HASH = re.compile(r"[a-f0-9]{64}")
WTA_DRAW_EDITION = re.compile(r"https://www\.wtatennis\.com/tournaments/(\d+)/[a-z\d-]+/(\d{4})/player-list")
HISTORY_PATH = "/wtarg/v1/match-history"
HISTORY_START = "1970-01-01T00:00:00.000Z"
SAVED_FEEDS = (
    "/data/rankings", "/data/wta-calendar", "/wtarg/v1/itf-calendar", "/wtarg/v1/itf-entries",
    "/wtarg/v1/itf-draws", "/wtarg/v1/wta-draws", "/wtarg/v1/itf-schedule", "/wtarg/v1/wta-schedule",
    "/wtarg/v1/bjkc-results",
)


def _output_path(value: Path) -> Path:
    path = value.resolve()
    if path != (ROOT / ".site").resolve() and (path == LOCAL.resolve() or not path.is_relative_to(LOCAL.resolve())):
        raise ValueError("Website builds must use .site or an isolated directory below cloudflare/.local.")
    if path.exists():
        raise ValueError("Website output already exists; use a fresh output directory.")
    return path


def _renderer_env(data: Path, site: Path, api: str) -> dict:
    environment = {key: value for key, value in os.environ.items()
                   if not key.startswith(("WTARG_", "CLOUDFLARE_", "GH_", "GITHUB_", "ACTIONS_", "GOOGLE_", "AWS_"))
                   and not re.search(r"TOKEN|SECRET|PASSWORD|PRIVATE_KEY", key, re.I)}
    environment.update(WTARG_DATA_DIR=str(data), WTARG_SITE_ROOT=str(site), WTARG_READ_API=api,
                       WTARG_RUN_STATUS_PATH=str(site.parent / "render-status.json"),
                       PYTHONDONTWRITEBYTECODE="1", PYTHONHASHSEED="0", PYTHONUTF8="1", PYTHONIOENCODING="utf-8")
    if os.environ.get("WTARG_DRAW_ARCHIVE"):
        environment["WTARG_DRAW_ARCHIVE"] = os.environ["WTARG_DRAW_ARCHIVE"]
    return environment


def _render(data: Path, site: Path, instant: str, api: str) -> dict:
    logs = {name: site.parent / f"website-render.{name}.log" for name in ("stdout", "stderr")}
    command = [sys.executable, "-B", "-m", "cloudflare.build_website", "--render-only",
               "--data-dir", str(data), "--output", str(site), "--instant", instant, "--api", api]
    with logs["stdout"].open("x", encoding="utf-8") as stdout, logs["stderr"].open("x", encoding="utf-8") as stderr:
        try:
            result = subprocess.run(command, cwd=ROOT, env=_renderer_env(data, site, api), stdin=subprocess.DEVNULL,
                                    stdout=stdout, stderr=stderr, timeout=1800, check=False)
        except subprocess.TimeoutExpired:
            raise ValueError("The isolated website build exceeded its time limit.") from None
    if result.returncode:
        raise ValueError(f"The isolated website build failed; inspect {site.parent}.")
    report = read_json(site.parent / "website-render.json")
    if (report.get("success") is not True or report.get("sources_unchanged") is not True
            or report.get("network_attempts") != 0):
        raise ValueError("Website rendering attempted provider access or changed checkpoint data.")
    return report


def _public(client, application_version: str) -> dict:
    manifest = client.call("GET", "/wtarg/v1/manifest", public=True)
    if (not isinstance(manifest, dict) or manifest.get("schemaVersion") != 1
            or any(not HASH.fullmatch(str(manifest.get(key, "")))
                   for key in ("releaseId", "sourceVersion", "applicationVersion"))
            or manifest["applicationVersion"] != application_version):
        raise ValueError("Accept a public data release matching this website code before publishing the website.")
    return manifest


def saved_draw_paths(feeds: dict, draw_info: dict) -> list[str]:
    paths = set()
    for source in ("itf", "wta"):
        catalogue = feeds.get(f"/wtarg/v1/{source}-draws") or {}
        for event in catalogue.get("tournaments", []):
            key = event["key"]
            if source == "wta":
                match = WTA_DRAW_EDITION.fullmatch(key)
                if not match:
                    continue
                key = "/".join(match.groups())
            for kind in event["types"]:
                path = f"/wtarg/v1/draw-results/{source}/{key}/{kind}"
                if PUBLIC_DRAW_READ.fullmatch(path):
                    paths.add(path)
    for key in draw_info:
        match = WTA_DRAW_EDITION.fullmatch(key)
        if match:
            path = f"/wtarg/v1/draw-results/wta/{'/'.join(match.groups())}"
            if PUBLIC_DRAW_READ.fullmatch(path):
                paths.add(path)
    return sorted(paths)


def _saved_match_history(client) -> dict:
    events, through, after = [], "", ""
    for _ in range(512):
        page = client.call("GET", HISTORY_PATH, public=True,
                           params={"updatedSince": HISTORY_START, "through": through, "after": after})
        chunk, stamp, cursor = page.get("events"), page.get("through"), page.get("next")
        if (not isinstance(chunk, list) or not isinstance(stamp, str) or not stamp.endswith("Z")
                or through and stamp != through
                or cursor is not None and (not isinstance(cursor, str) or cursor <= after)
                or any(not isinstance(event, dict) or not isinstance(event.get("scope"), str)
                       or not isinstance(event.get("rows"), list) for event in chunk)):
            raise ValueError("The public match history backup is incomplete.")
        _instant(stamp)
        events.extend(chunk)
        through = stamp
        if cursor is None:
            return {"through": through, "events": events}
        after = cursor
    raise ValueError("The public match history backup exceeded its page limit.")


def _copy_saved_feeds(client, site: Path, bootstrap: dict) -> None:
    feeds = {path: client.call("GET", path, public=True).get("snapshot") for path in SAVED_FEEDS}
    feeds["/wtarg/v1/order-of-play"] = client.call("GET", "/order-of-play", fenced=False).get("snapshot")
    for path in saved_draw_paths(feeds, bootstrap["data"].get("drawsTournamentInfo", {})):
        feeds[path] = client.call("GET", path, public=True).get("snapshot")
    feeds[HISTORY_PATH] = _saved_match_history(client)
    write_saved_feeds(site, feeds)


def write_saved_feeds(site: Path, feeds: dict) -> None:
    saved_at = utc_timestamp()
    for path, snapshot in feeds.items():
        if snapshot is None:
            continue
        if not isinstance(snapshot, dict):
            raise ValueError("A public website backup is invalid.")
        target = site / f"data/live{path}.json"
        target.parent.mkdir(parents=True, exist_ok=True)
        content = encoded({"saved_at": saved_at, "snapshot": snapshot})
        if len(content) > 16 * 1024 * 1024:
            raise ValueError("A public website backup exceeded its size limit.")
        target.write_bytes(content)


def prepare(output: Path | None = None, client=None, *, renderer=None) -> dict:
    from html_generator import frontend_application_version

    work = LOCAL / "website-builds" / uuid.uuid4().hex
    destination = _output_path(Path(output) if output is not None else work / "site")
    client = client or CollectorClient.from_environment()
    version = frontend_application_version()
    manifest = _public(client, version)
    saved = client.call("GET", "/source")
    source = validate_manifest(saved.get("manifest"))
    if source["sourceVersion"] != manifest["sourceVersion"]:
        raise ValueError("Public data and the accepted source checkpoint have different versions.")
    instant = _instant(source["capturedAt"]).isoformat()
    work.mkdir(parents=True, exist_ok=False)
    data, staged = work / "data", work / "rendered"
    unpack_sources(source, data, lambda checksum: fetch_source_blob(client, checksum))
    before = fingerprints(data)
    flags = ROOT / "data/flags"
    if flags.is_dir():
        shutil.copytree(flags, data / "flags")
    rendering = (renderer or _render)(data, staged, instant, client.origin)
    if (not isinstance(rendering, dict) or rendering.get("success") is not True
            or rendering.get("sources_unchanged") is not True or rendering.get("network_attempts") != 0
            or before != fingerprints(data)):
        raise ValueError("Website rendering failed its isolated read-only checks.")
    resources = resources_from_site(staged)
    if resources["bootstrap"]["applicationVersion"] != version or frontend_application_version() != version:
        raise ValueError("Website code or its bootstrap changed during the build.")
    current = _public(client, version)
    if current["releaseId"] != manifest["releaseId"] or current["sourceVersion"] != source["sourceVersion"]:
        raise ValueError("The accepted checkpoint changed during the build; retry with the new release.")
    if digest(encoded(before)) != source["sourceVersion"]:
        raise ValueError("The restored website sources differ from their complete accepted checkpoint.")
    entry_snapshot = client.call("GET", "/entry-lists", public=True).get("snapshot")
    if entry_snapshot is not None:
        if (not isinstance(entry_snapshot, dict) or not isinstance(entry_snapshot.get("saved_at"), str)
                or not isinstance(entry_snapshot.get("models"), list)):
            raise ValueError("The public WTA entry-list snapshot is invalid.")
        _instant(entry_snapshot.get("saved_at"))
        entry_backup = staged / "data/wta-entry-lists.json"
        entry_backup.parent.mkdir(parents=True, exist_ok=True)
        entry_backup.write_bytes(encoded(entry_snapshot))
    _copy_saved_feeds(client, staged, resources["bootstrap"])
    if os.environ.get("WTARG_POINTS_ENABLED") == "1":
        from cloudflare.ranking_assets import read_points_assets
        from points_archive import install_points_archive

        reference = manifest.get("rankingAssets")
        assets = read_points_assets(reference, ["points-archive.json"]) if reference else None
        if not assets:
            raise ValueError("Accept a verified Points Breakdown archive before publishing the website.")
        install_points_archive(staged, assets["points-archive.json"], ranking_assets=reference)
    destination = _output_path(destination)
    destination.parent.mkdir(parents=True, exist_ok=True)
    os.replace(staged, destination)
    report = {"schemaVersion": 1, "output": str(destination), "work_dir": str(work),
              "release_id": manifest["releaseId"], "source_version": source["sourceVersion"],
              "application_version": version, "source_files": len(source["files"]),
              "api_origin": client.origin, "sources_unchanged": True, "network_attempts": 0,
              "providers_fetched": False, "published": False}
    (work / "report.json").write_bytes(encoded(report))
    (LOCAL / "website-build-latest.json").write_bytes(encoded(report))
    return report


def _render_child(data: Path, site: Path, instant: str, api: str) -> None:
    data, site = data.resolve(), _output_path(site)
    if (not data.is_relative_to(LOCAL.resolve()) or not data.is_dir()
            or os.environ.get("WTARG_DATA_DIR") != str(data) or os.environ.get("WTARG_SITE_ROOT") != str(site)
            or os.environ.get("WTARG_READ_API") != api):
        raise ValueError("The renderer requires isolated runtime paths and an explicit API origin.")
    import time_utils

    attempts = []

    def deny_network(*args, **kwargs):
        attempts.append(True)
        raise RuntimeError("Provider/network access is disabled during website-code builds.")

    before = fingerprints(data)
    with (
        patch.object(time_utils, "utc_now", return_value=_instant(instant)),
        patch.object(requests.sessions.Session, "request", side_effect=deny_network),
        patch.object(socket.socket, "connect", side_effect=deny_network),
        patch.object(socket, "getaddrinfo", side_effect=deny_network),
    ):
        from build_deploy_site import build_site
        from data_quality import validate_site_artifacts

        build_site(site)
        site_validation = validate_site_artifacts(site, site)
    unchanged = before == fingerprints(data)
    if attempts or not unchanged:
        raise ValueError("The website build attempted networking or changed accepted input files.")
    (site.parent / "website-render.json").write_bytes(encoded(
        {"success": True, "sources_unchanged": True, "network_attempts": 0, "site_validation": site_validation},
    ))


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--output", type=Path)
    parser.add_argument("--render-only", action="store_true", help=argparse.SUPPRESS)
    parser.add_argument("--data-dir", type=Path, help=argparse.SUPPRESS)
    parser.add_argument("--instant", help=argparse.SUPPRESS)
    parser.add_argument("--api", help=argparse.SUPPRESS)
    args = parser.parse_args()
    if args.render_only:
        if not args.output or not args.data_dir or not args.instant or not args.api:
            parser.error("internal rendering requires all isolated arguments")
        _render_child(args.data_dir, args.output, args.instant, args.api)
    else:
        report = prepare(args.output)
        print(encoded(report).decode("utf-8"))


if __name__ == "__main__":
    try:
        main()
    except (ValueError, CollectorError) as error:
        print(str(error), file=sys.stderr)
        raise SystemExit(1) from None
