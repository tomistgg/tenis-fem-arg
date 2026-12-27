"""Archive singles WTN geometric means for main draws and WTA qualifying."""

import hashlib
import json
import math
import re
from datetime import date, timedelta
from pathlib import Path

from cloudflare.collector_client import CollectorClient, CollectorError
from draws import fetch_itf_tournament_draws, fetch_tournament_draws
from execution_analysis import wtn_profile_deferred
from itf_wtn import (
    SinglesRefreshEligibility,
    _latest_profile_url,
    _load_cache,
    _normalize_cache,
    _recent_no_wtn_check,
    _resolver_with_entry_cache_fallback,
    _select_recent_observation,
    _wta_player_with_itf_id,
    player_profile_alert_url,
)
from run_state import report_run_issue
from runtime_logging import get_logger
from time_utils import madrid_today
from utils import normalize_player_name, save_json_file

ARCHIVE_FILENAME = "main_draw_wtn_gm.json"
ERRORS_FILENAME = "main_draw_wtn_errors.json"
QUALIFYING_SUFFIX = "#qualifying"
logger = get_logger("main-draw-wtn")


def _key(value):
    text = str(value or "")
    return text.lower() if text.lower().startswith("w-itf-") else text


def _archive_key(key, kind):
    return key + QUALIFYING_SUFFIX if kind == "QS" else key


def _score_draw_types(key, source):
    if source == "WTA" or key.startswith("https://www.wtatennis.com/tournaments/"):
        return ("MDS", "QS")
    return ("MDS",)


def _score_draws(key, tournament):
    draws = tournament.get("draws") or {}
    for kind in _score_draw_types(key, tournament.get("source")):
        draw = draws.get(kind)
        if draw and draw.get("players"):
            yield kind, draw


def _player_name(player):
    name = str(player.get("name") or "").strip()
    if "," in name:
        family, given = name.split(",", 1)
        name = f"{given.strip()} {family.strip()}"
    return name


def _tournament_is_current(tournament, today):
    meta = tournament.get("meta") or tournament
    end_date = str(meta.get("endDate") or "")[:10]
    try:
        return not end_date or date.fromisoformat(end_date) >= today
    except ValueError:
        return True


def _positive_wtn(value):
    try:
        number = float(value)
    except (TypeError, ValueError):
        return None
    return number if math.isfinite(number) and 0 < number <= 40 else None


def _roster(draw):
    players = [p for p in draw.get("players", []) if _player_name(p)]
    # Qualifier placeholders and byes are positions, not players with profiles.
    players = [p for p in players if _player_name(p).casefold() not in {"qualifier", "bye", "q", "tbd"}]
    positions = {int(p["pos"]) for p in players}
    byes = {int(pos) for pos in draw.get("byes", [])}
    size = int(draw.get("draw_size") or len(players) + len(byes))
    unfilled = len(set(range(1, size + 1)) - positions - byes)
    fingerprint = hashlib.sha256(
        json.dumps(
            [
                sorted(
                    (
                        int(p["pos"]),
                        normalize_player_name(_player_name(p)),
                        p.get("country", ""),
                        str(p.get("itf_id") or ""),
                    )
                    for p in players
                ),
                sorted(byes),
                size,
            ],
            ensure_ascii=False,
        ).encode("utf-8")
    ).hexdigest()
    return players, unfilled, fingerprint


def import_cloudflare_wtn_scores(archive_path, main_draws, *, today):
    """Keep the saved draw archive populated with Worker-calculated singles scores."""
    path = Path(archive_path)
    archive = json.loads(path.read_text(encoding="utf-8-sig")) if path.exists() else {}
    cutoff = (today - timedelta(days=21)).isoformat()
    years = {cutoff[:4], str(today.year)}
    changed = 0
    try:
        client = CollectorClient.from_environment()
        for year in sorted(years):
            snapshot = client.call("GET", f"/wtarg/v1/wtn-scores/{year}", public=True).get("snapshot") or {}
            for score in snapshot.get("rows", []):
                key, draw, start = score.get("key"), score.get("draw"), score.get("startDate")
                if not (isinstance(key, str) and isinstance(start, str) and re.fullmatch(r"\d{4}-\d{2}-\d{2}", start)
                        and cutoff <= start <= today.isoformat()
                        and all(isinstance(score.get(field), str) and score[field] for field in ("name", "level"))):
                    continue
                is_wta = re.fullmatch(r"https://www\.wtatennis\.com/tournaments/\d+/[a-z\d-]+/20\d{2}/player-list"
                                      r"(?:#qualifying)?", key, re.IGNORECASE)
                is_itf = re.fullmatch(r"w-itf-[a-z]{3}-\d{4}-\d{1,6}", key)
                kind = "QS" if key.endswith(QUALIFYING_SUFFIX) else "MDS"
                if not (is_wta or is_itf) or draw != ("Q" if kind == "QS" else "MD"):
                    continue
                gm, player_count, covered = (score.get(field) for field in ("gm", "playerCount", "wtnPlayerCount"))
                fingerprint = score.get("rosterHash")
                if not (type(gm) in (int, float) and 0 < gm <= 40 and type(covered) is int
                        and type(player_count) is int and 0 <= covered <= player_count <= 128 and player_count >= 2
                        and isinstance(fingerprint, str) and re.fullmatch(r"[a-f\d]{64}", fingerprint)):
                    continue
                previous = archive.get(key) or {}
                if previous.get("status") == "complete" or (
                    previous.get("rosterHash") == fingerprint and (previous.get("wtnPlayerCount") or 0) > covered
                ):
                    continue
                candidate = {**previous, "name": score["name"], "level": score["level"], "startDate": start,
                             "draw": kind, "wtn_gm": gm, "playerCount": player_count, "wtnPlayerCount": covered,
                             "unfilledPositions": 0, "status": "complete" if covered == player_count else "pending",
                             "source": "ITF singles WTNs", "rosterHash": fingerprint}
                if candidate != previous:
                    archive[key] = candidate
                    changed += 1
    except (CollectorError, ValueError) as exc:
        report_run_issue("main-draw-wtn", "import saved Cloudflare draw averages", exc, severity="notice")
    if changed:
        save_json_file(archive_path, archive)
    logger.info("Imported %d updated Cloudflare draw WTN averages.", changed)
    for key, tournament in main_draws:
        for kind, draw in _score_draws(key, tournament):
            previous = archive.get(_archive_key(key, kind)) or {}
            if previous.get("rosterHash") == _roster(draw)[2]:
                draw["wtn_gm"] = previous["wtn_gm"]


def collect_main_draws(
    driver,
    wta_groups,
    itf_groups,
    draws_store,
    prefetched=None,
    *,
    today=None,
    archive_path=None,
    itf_tournament_ids=None,
):
    """Yield published singles scoring rosters independently of website ARG filters."""
    today = today or madrid_today()
    seen = set()
    prefetched = prefetched or {}
    itf_tournament_ids = itf_tournament_ids or {}
    wta_groups = {week: dict(events) for week, events in (wta_groups or {}).items()}
    itf_groups = {week: dict(events) for week, events in (itf_groups or {}).items()}
    pending_draws = {}
    if archive_path and Path(archive_path).exists():
        archive = json.loads(Path(archive_path).read_text(encoding="utf-8"))
        active = {_key(key) for groups in (wta_groups, itf_groups) for events in groups.values() for key in events}
        for archive_key, record in archive.items():
            key = archive_key.removesuffix(QUALIFYING_SUFFIX)
            if record.get("status") == "pending" and key not in active:
                groups = itf_groups if key.startswith("w-itf-") else wta_groups
                groups.setdefault("Pending WTN", {})[key] = record
                pending_draws.setdefault(key, set()).add(record.get("draw") or "MDS")
    for source, groups in (("WTA", wta_groups), ("ITF", itf_groups)):
        for week, tournaments in (groups or {}).items():
            for raw_key, info in tournaments.items():
                key = _key(raw_key)
                seen.add(key)
                cached = draws_store.get(key) or {}
                cached_draws = cached.get("draws") or {}
                if source == "ITF":
                    # The website parser can discard singles draws without ARG players.
                    # Reuse published qualifying sheets for WTN eligibility without adding ITF requests.
                    codes = ["MDS"] if key in pending_draws else ["MDS", "QS"]
                    available = {**(prefetched.get(key) or {}), **cached_draws}
                    tid = info.get("tournamentId") or itf_tournament_ids.get(key)
                    if tid:
                        info = {**info, "tournamentId": tid}
                        try:
                            all_draws = fetch_itf_tournament_draws(
                                tid,
                                is_multiweek=info.get("is_multiweek", False),
                                driver=driver,
                                tournament_name=info.get("name", key),
                                draw_types=codes,
                                include_all_players=True,
                                cache_only_types=("QS",),
                            )
                            available.update(all_draws or {})
                        except Exception as exc:
                            report_run_issue("main-draw-wtn", "fetch main draw", exc, context={"key": key})
                    singles = {kind: available[kind] for kind in codes if (available.get(kind) or {}).get("players")}
                    if "MDS" in singles and cached_draws.get("MDS"):
                        cached_draws["MDS"] = singles["MDS"]
                else:
                    codes = _score_draw_types(key, source)
                    if key in pending_draws:
                        codes = tuple(kind for kind in codes if kind in pending_draws[key])
                    singles = {
                        kind: cached_draws[kind] for kind in codes if (cached_draws.get(kind) or {}).get("players")
                    }
                    missing = [kind for kind in codes if kind not in singles]
                    if missing:
                        try:
                            year = re.search(r"/tournaments/\d+/[^/]+/(\d{4})/", key)
                            fetched = fetch_tournament_draws(
                                key,
                                year.group(1) if year else str(today.year),
                                start_date=info.get("startDate"),
                                draw_types=missing,
                                poll_early=True,
                                purpose="wtn-roster",
                            ) or {}
                            singles.update({kind: fetched[kind] for kind in missing
                                            if (fetched.get(kind) or {}).get("players")})
                        except Exception as exc:
                            report_run_issue("main-draw-wtn", "fetch WTA singles draws", exc, context={"key": key})
                if singles:
                    yield key, {**info, "week": week, "source": source, "draws": singles}
    # Capture existing draws before the website prunes finished events.
    for raw_key, tournament in (draws_store or {}).items():
        key = _key(raw_key)
        if key not in seen and (singles := dict(_score_draws(key, tournament))):
            yield key, {**tournament, "draws": singles,
                        "tournamentId": tournament.get("tournamentId") or itf_tournament_ids.get(key)}


def _resolve_player(player, tournament_key, resolver):
    name = _player_name(player)
    player_id = str(player.get("itf_id") or "").strip()
    if not player_id and tournament_key.startswith("w-itf-"):
        player_id = str(player.get("player_id") or "").strip()
    if player_id:
        return {**player, "player_id": player_id, "name": name}
    resolved = resolver({**player, "name": name})
    if not resolved and str(player.get("country") or "").strip() in {"", "-"}:
        # Some WTA PDF rows omit the country. A unique canonical identity can
        # supply it before the existing name/country ITF-cache lookup.
        from config import PLAYER_IDENTITY_INDEX

        identity = PLAYER_IDENTITY_INDEX.resolve("wta", name=name)
        if identity and identity.country:
            resolved = resolver({**player, "name": name, "country": identity.country})
    return resolved


def _restore_profile_wtn(players, key, profiles, resolver):
    """Restore display WTNs when a refreshed draw has replaced its player rows."""
    for player in players:
        resolved = _resolve_player(player, key, resolver)
        if not resolved:
            continue
        record = profiles.get(str(resolved["player_id"]), {})
        if _positive_wtn(record.get("wtn")) is not None:
            observation = record
            player["wtn"] = str(observation["wtn"])


def _draw_observation(record, key, *, today=None):
    """Use the latest fresh WTN, falling back to a fresh saved draw lookup."""
    latest = _select_recent_observation(record, today) if today else {}
    if latest:
        return latest
    if today and _recent_no_wtn_check(record, today) and record.get("source") == "entry_list" \
            and record.get("source_key") == key \
            and _positive_wtn(record.get("wtn")) is not None:
        return record
    observation = record.get("main_draw_observations", {}).get(key, {})
    if observation.get("source") in {"profile", "entry_list"} and _positive_wtn(observation.get("wtn")) is not None:
        return _select_recent_observation(observation, today) if today else observation
    return {}


def refresh_main_draw_wtn(
    tournaments,
    archive_path,
    profile_cache_path,
    errors_path,
    *,
    entry_cache=None,
    today=None,
    resolve_itf_player=None,
    profile_failures=None,
    recent_draws=None,
):
    """Archive saved singles WTNs, freezing means for complete rosters.

    Individual observations remain in the existing operational profile cache.
    The permanent tournament archive contains aggregates and metadata only.
    Successful tournament-specific lookups survive retries and roster changes.
    Fresh profile and entry-list observations are shared across tournaments.
    """
    today = today or madrid_today()
    tournaments = [(_key(key), tournament) for key, tournament in tournaments]
    score_draws = [(key, tournament, kind, draw) for key, tournament in tournaments
                   for kind, draw in _score_draws(key, tournament)]
    archive_file = Path(archive_path)
    # A damaged archive must fail visibly instead of discarding historical GMs.
    archive = json.loads(archive_file.read_text(encoding="utf-8")) if archive_file.exists() else {}
    if not isinstance(archive, dict):
        raise ValueError("Main-draw WTN archive must be an object")
    profiles = _normalize_cache(_load_cache(profile_cache_path))
    resolver = _resolver_with_entry_cache_fallback(
        entry_cache or {},
        profiles,
        resolve_itf_player or _wta_player_with_itf_id,
    )
    eligibility = (
        SinglesRefreshEligibility([*recent_draws, *tournaments], today, resolver)
        if recent_draws is not None else None
    )
    errors = []

    for key, tournament, kind, draw in score_draws:
        archive_key = _archive_key(key, kind)
        players, unfilled, fingerprint = _roster(draw)
        if not players:
            continue
        previous = archive.get(archive_key) or {}
        if previous.get("status") == "complete" and previous.get("rosterHash") == fingerprint:
            _restore_profile_wtn(players, key, profiles, resolver)
            draw["wtn_gm"] = previous["wtn_gm"]
            continue
        values = []
        missing = []
        for player in players:
            name = _player_name(player)
            refresh_allowed = eligibility is None or eligibility.allows(player, key)
            resolved = _resolve_player(player, key, resolver)
            if not resolved:
                missing.append({"name": name, "reason": "No unambiguous ITF player ID",
                                "refresh_skipped": not refresh_allowed})
                continue
            player_id = str(resolved["player_id"])
            observation = _draw_observation(profiles.get(player_id, {}), key, today=today)
            if not observation and not refresh_allowed:
                record = profiles.get(player_id, {})
                if _positive_wtn(record.get("wtn")) is not None:
                    observation = record
            if observation:
                profiles[player_id].setdefault("main_draw_observations", {})[key] = {
                    field: observation[field]
                    for field in ("wtn", "source", "profile_url", "retrieved_at", "observed_on")
                    if field in observation
                }
                wtn = _positive_wtn(observation["wtn"])
                values.append(wtn)
                player["wtn"] = str(profiles[player_id].get("wtn", wtn))
                continue
            record = profiles.get(player_id, {})
            reason = (profile_failures or {}).get(player_id)
            if not reason and eligibility is None and _recent_no_wtn_check(record, today):
                reason = "ITF profile has no valid singles WTN"
            missing.append({
                "name": name, "itf_id": player_id,
                "profile_url": player_profile_alert_url(player_id, _latest_profile_url(record)), "reason": reason,
            })

        complete = not missing and not unfilled
        # Keep missing profiles pending for retry; 30 is only a GM fallback.
        gm_values = values + [30.0] * len(missing)
        wtn_gm = round(math.exp(sum(math.log(v) for v in gm_values) / len(gm_values)), 4) if not unfilled else None
        archive[archive_key] = {
            "name": tournament.get("name", key),
            "level": tournament.get("level", ""),
            "startDate": tournament.get("startDate", ""),
            "endDate": tournament.get("endDate", ""),
            "tournamentId": tournament.get("tournamentId"),
            "is_multiweek": tournament.get("is_multiweek", False),
            "draw": kind,
            "wtn_gm": wtn_gm,
            "playerCount": len(players),
            "wtnPlayerCount": len(values),
            "unfilledPositions": unfilled,
            "status": "complete" if complete else "pending",
            "observedOn": today.isoformat(),
            "source": "ITF singles WTNs",
            "rosterHash": fingerprint,
        }
        draw["wtn_gm"] = archive[archive_key]["wtn_gm"]
        reportable = [{**player, "draw": kind} for player in missing
                      if not player.get("refresh_skipped") and player.get("reason")
                      and not wtn_profile_deferred(player["reason"])]
        if reportable and _tournament_is_current(tournament, today):
            errors.append({"tournament_key": key, "tournament_name": tournament.get("name", key),
                           "draw": kind, "players": reportable})
            logger.warning(
                "Singles WTN missing for %s (%s): %s", tournament.get("name", key), kind,
                ", ".join(p["name"] for p in reportable),
            )
        save_json_file(profile_cache_path, profiles)
        save_json_file(archive_path, archive)
    save_json_file(profile_cache_path, profiles)
    save_json_file(archive_path, archive)
    save_json_file(errors_path, errors)
    if errors:
        report_run_issue(
            "main-draw-wtn", "calculate main-draw GMs",
            ValueError(f"WTN unavailable for {sum(len(item['players']) for item in errors)} singles draw players"),
            severity="degraded", context={"players": [
                {**player, "tournament": item["tournament_key"],
                 "tournament_name": item["tournament_name"]}
                for item in errors for player in item["players"]
            ]},
        )
    current = [archive[key] for event, _, kind, _ in score_draws if (key := _archive_key(event, kind)) in archive]
    logger.info("Singles draw GMs: %s complete, %s pending.",
                sum(item.get("status") == "complete" for item in current),
                sum(item.get("status") == "pending" for item in current))
    return archive
