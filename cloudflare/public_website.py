"""Rebuild a local website using only the public, immutable Cloudflare release."""

import json
import re
from concurrent.futures import ThreadPoolExecutor
from html.parser import HTMLParser

import requests

from cloudflare.build_website import saved_draw_paths, write_saved_feeds
from cloudflare.prepare_read_release import MAX_RESOURCE_BYTES, PART_BYTES, RESOURCE_NAME, digest
from cloudflare.ranking_assets import read_points_assets
from html_generator import _write_js_bundle_file, ranking_career_highs, write_frontend_site, write_ranking_career_highs
from points_archive import install_points_archive
from utils import dumps_history_data, dumps_wta_rankings_bundle

ORIGIN = "https://tennis-wta-api.schiter-tomas.workers.dev"
HASH = re.compile(r"[a-f0-9]{64}")
REQUIRED = {"bootstrap", "identities", "history", "rankings-latest"}


def _read_json(path, limit):
    with requests.get(
        ORIGIN + path, headers={"Accept": "application/json"}, timeout=(10, 20), stream=True, allow_redirects=False,
    ) as response:
        if response.status_code != 200:
            raise ValueError(f"Cloudflare returned HTTP {response.status_code} for {path}.")
        body = bytearray()
        for chunk in response.iter_content(chunk_size=65536):
            body.extend(chunk)
            if len(body) > limit:
                raise ValueError(f"The Cloudflare response exceeded its size limit for {path}.")
        return json.loads(body)


def _matches(data, descriptor):
    return len(data) == descriptor["bytes"] and digest(data) == descriptor["sha256"]


def _read_resource(base, name, descriptor):
    if (
        not isinstance(descriptor, dict) or type(descriptor.get("bytes")) is not int
        or not 1 <= descriptor["bytes"] <= MAX_RESOURCE_BYTES
        or not isinstance(descriptor.get("parts"), list) or not 1 <= len(descriptor["parts"]) <= 256
    ):
        raise ValueError(f"Invalid Cloudflare resource description for {name}.")
    data = bytearray()
    for index, part in enumerate(descriptor["parts"]):
        if (not isinstance(part, dict) or type(part.get("bytes")) is not int
                or not 1 <= part["bytes"] <= PART_BYTES or "sha256" not in part):
            raise ValueError(f"Invalid Cloudflare part description for {name}.")
        result = _read_json(f"{base}/{name}/parts/{index}", part["bytes"] * 6 + 128)
        if not isinstance(result, dict) or not isinstance(result.get("text"), str):
            raise ValueError(f"Invalid Cloudflare part for {name}.")
        chunk = result["text"].encode("utf-8")
        if not _matches(chunk, part) or len(data) + len(chunk) > descriptor["bytes"]:
            raise ValueError(f"Checksum or size mismatch for Cloudflare part {name}/{index}.")
        data.extend(chunk)
    if "sha256" not in descriptor or not _matches(data, descriptor):
        raise ValueError(f"Checksum or size mismatch for Cloudflare resource {name}.")
    return json.loads(data)


class _FragmentCheck(HTMLParser):
    """Apply the same active-content restrictions as the browser's release loader."""

    def handle_starttag(self, tag, attrs):
        if tag in {"script", "iframe", "object", "embed", "base", "link", "meta", "style", "form"}:
            raise ValueError("A published website section contains active HTML.")
        for name, value in attrs:
            if name.startswith("on") or (
                name in {"href", "src", "action", "xlink:href"}
                and re.match(r"\s*(?:javascript|vbscript|data):", value or "", re.I)
            ):
                raise ValueError("A published website section contains an active HTML attribute.")


def _write_resource(site, base, name, descriptor):
    payload = _read_resource(base, name, descriptor)
    if name == "history":
        filename, global_name, formatter = "history_data", "__WTA_HISTORY_DATA__", dumps_history_data
    elif name == "identities":
        filename, global_name, formatter = "player_aliases_wta_itf", "__WTA_PLAYER_MAPPING__", None
    else:
        suffix = name.removeprefix("rankings-")
        filename, global_name = f"wta_rankings_{suffix}", f"__WTA_RANKINGS_{suffix.upper()}__"
        formatter = dumps_wta_rankings_bundle
    _write_js_bundle_file(site / "data" / f"{filename}_bundle.js", global_name, payload, formatter=formatter)
    return ranking_career_highs(payload) if name.startswith("rankings-") else {}


def copy_public_draws(site, draw_info):
    """Include current draws and schedules in a local public-release preview."""
    def snapshot(path, limit):
        try:
            return _read_json(path, limit).get("snapshot")
        except (requests.RequestException, ValueError) as exc:
            print(f"Current draw backup unavailable for {path}: {exc}")
            return None

    feeds = {path: snapshot(path, 128 * 1024) for path in ("/wtarg/v1/itf-draws", "/wtarg/v1/wta-draws")}
    for path in saved_draw_paths(feeds, draw_info):
        feeds[path] = snapshot(path, 256 * 1024)
    schedules = "/wtarg/v1/order-of-play"
    feeds[schedules] = snapshot(schedules, 2 * 1024 * 1024)
    # Current ITF schedules are stored separately from the shared catalogue.
    for event in (feeds["/wtarg/v1/itf-draws"] or {}).get("tournaments", []):
        key = event["key"]
        if re.fullmatch(r"w-itf-[a-z]{3}-\d{4}-\d{1,6}", key):
            path = f"{schedules}/{key}"
            feeds[path] = snapshot(path, 2 * 1024 * 1024)
    write_saved_feeds(site, feeds)


def render_public_site(site):
    manifest = _read_json("/wtarg/v1/manifest", 256 * 1024)
    if not isinstance(manifest, dict) or manifest.get("schemaVersion") != 1:
        raise ValueError("The public WTARG manifest has an unsupported schema.")
    release = manifest.get("releaseId")
    resources = manifest.get("resources")
    if (not isinstance(release, str) or not HASH.fullmatch(release) or not isinstance(resources, dict)
            or not resources.keys() >= REQUIRED or len(resources) > 64
            or any(not RESOURCE_NAME.fullmatch(name) for name in resources)):
        raise ValueError("The public WTARG manifest has an invalid release or resource inventory.")
    base = f"/wtarg/v1/releases/{release}/resources"
    bootstrap = _read_resource(base, "bootstrap", resources["bootstrap"])
    if (not isinstance(bootstrap, dict) or bootstrap.get("schemaVersion") != 1
            or bootstrap.get("applicationVersion") != manifest.get("applicationVersion")
            or not isinstance(bootstrap.get("data"), dict) or bootstrap["data"].get("schemaVersion") != 1
            or not isinstance(bootstrap.get("fragments"), dict)):
        raise ValueError("The public WTARG bootstrap is incompatible.")
    for fragment in bootstrap["fragments"].values():
        if not isinstance(fragment, str):
            raise ValueError("A published website section is invalid.")
        parser = _FragmentCheck()
        parser.feed(fragment)
        parser.close()
    with ThreadPoolExecutor(max_workers=4) as executor:
        jobs = [executor.submit(_write_resource, site, base, name, descriptor)
                for name, descriptor in resources.items() if name != "bootstrap"]
        reference = manifest.get("rankingAssets")
        points_job = executor.submit(read_points_assets, reference, ["points-archive.json"]) if reference else None
        write_ranking_career_highs(site / "data", (job.result() for job in jobs))
    write_frontend_site(site, bootstrap["data"], bootstrap["fragments"])
    copy_public_draws(site, bootstrap["data"].get("drawsTournamentInfo", {}))
    points = points_job.result() if points_job else None
    if points:
        install_points_archive(site, points["points-archive.json"], ranking_assets=reference)
    print(f"Used Cloudflare release {release[:12]} saved at {manifest.get('sourceFrozenAt', 'an unknown time')}.")
