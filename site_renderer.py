"""Render the deployable site entirely from canonical tracked data.

The refresh pipeline owns CSV/JSON caches under ``data/``.  Browser-specific
HTML, CSS, JavaScript, and data bundles are derived output and are written only
to the requested site directory.
"""

from __future__ import annotations

import contextlib
import json
from collections import OrderedDict
from datetime import datetime, timedelta
from pathlib import Path
from typing import Any

from calendar_builder import get_monday_from_date
from config import CONTINENT_KEYS, resolve_player_display_name
from html_generator import generate_html
from main import (
    EXCLUDED_ENTRY_LIST_TOURNAMENT_IDS,
    MANUAL_ENTRY_LIST_TOURNAMENT_IDS,
    _append_schedule_label,
    _entry_list_proves_no_arg,
    _filter_itf_draws_for_website,
    _is_excluded_draw_tournament,
    _is_excluded_entry_list_tournament,
    _prune_expired_draws,
    _published_draw_has_content,
    _schedule_tournament_name,
    enrich_history_with_wta_ranks,
    load_match_history,
)
from ranking_publication import accepted_ranking_dates, load_ranking_status
from time_utils import madrid_today, new_york_now
from utils import (
    expand_calendar_snapshot,
    expand_draws_store_cache,
    expand_entry_lists_cache,
    expand_tournament_snapshot,
    expand_tstrength_cache,
    load_csv_rows,
    normalize_player_name,
)
from wta import _load_wta_csv

CALENDAR_COLUMNS = ("gs", "wta_tour", "wta_125", "itf")
SCHEDULE_WEEK_COUNT = 4
TournamentInfo = dict[str, Any]
TournamentGroups = OrderedDict[str, OrderedDict[str, TournamentInfo]]
ScheduleMap = dict[str, dict[str, str]]


def _load_json(path: Path, default: Any) -> Any:
    try:
        with path.open("r", encoding="utf-8-sig") as source:
            return json.load(source)
    except (OSError, json.JSONDecodeError):
        return default


def _monday_from_date(value: str, week_label: str = "") -> str:
    parsed = datetime.strptime(str(value or "")[:10], "%Y-%m-%d")
    candidates = []
    # A tournament can span two weeks or cross New Year; keep its displayed week.
    for year in range(parsed.year - 1, parsed.year + 2):
        with contextlib.suppress(ValueError):
            candidates.append(datetime.strptime(f"{week_label} {year}", "Week of %B %d %Y"))
    if candidates:
        return min(candidates, key=lambda candidate: abs(candidate - parsed)).strftime("%Y-%m-%d")
    return (parsed - timedelta(days=parsed.weekday())).strftime("%Y-%m-%d")


def _tournament_inputs(data_dir: Path) -> tuple[TournamentGroups, OrderedDict[str, str]]:
    snapshot = expand_tournament_snapshot(_load_json(data_dir / "tournament_snapshot.json", {}))
    tournament_groups: TournamentGroups = OrderedDict()
    for tournament_key, raw_info in (snapshot or {}).items():
        info = dict(raw_info)
        week = str(info.pop("week", "") or "").strip()
        if not week:
            continue
        tournament_groups.setdefault(week, OrderedDict())[tournament_key] = info

    week_dates: dict[str, str] = {}
    for week, tournaments in tournament_groups.items():
        for info in tournaments.values():
            try:
                monday = get_monday_from_date(str(info.get("startDate", "")))
            except ValueError:
                continue
            week_dates[week] = monday.strftime("%Y-%m-%d")
            break
    monday_map = OrderedDict((monday, week) for week, monday in sorted(week_dates.items(), key=lambda item: item[1]))
    return tournament_groups, monday_map


def _visible_schedule_monday_map(monday_map: OrderedDict[str, str]) -> OrderedDict[str, str]:
    """Return the four chronological weeks shown in Schedule."""
    return OrderedDict(list(monday_map.items())[:SCHEDULE_WEEK_COUNT])


def _entry_inputs(
    data_dir: Path,
    tournament_groups: TournamentGroups,
    draws_store: dict[str, dict[str, Any]] | None = None,
    *,
    schedule_rows: list[dict[str, Any]] | None = None,
) -> tuple[dict[str, list[dict[str, Any]]], ScheduleMap, set[str]]:
    entry_cache = expand_entry_lists_cache(_load_json(data_dir / "entry_lists_cache.json", {})) or {}
    active_keys = {
        key
        for tournaments in tournament_groups.values()
        for key, info in tournaments.items()
        if not _is_excluded_entry_list_tournament(key, info)
    }
    active_keys.update(f"{key}#qual" for key in tuple(active_keys))
    tournament_store = {
        key: players for key, players in entry_cache.items() if key in active_keys and isinstance(players, list)
    }

    key_to_week = {key: week for week, tournaments in tournament_groups.items() for key in tournaments}
    for key in tournament_store:
        if key.endswith("#qual") and key not in key_to_week:
            key_to_week[key] = key_to_week.get(key[:-5], "")

    schedule_map: ScheduleMap = {}
    schedule_entries: dict[str, dict[str, list[dict[str, Any]]]] = {}
    unranked_arg_names: set[str] = set()

    def draw_player_display_name(name: Any) -> str:
        """Resolve a draw's LAST, First name to the project's display name."""
        value = str(name or "").strip()
        if "," in value:
            last_name, first_name = value.split(",", 1)
            value = f"{first_name.strip()} {last_name.strip()}"
        return resolve_player_display_name("wta", name=value)

    def draw_player_key(name: Any) -> str:
        """Resolve entry-list and draw aliases to the same canonical name."""
        return normalize_player_name(draw_player_display_name(name))

    def published_draw_players(tournament_key: str, draw_type: str) -> set[str]:
        draw_entry = (draws_store or {}).get(tournament_key)
        if not isinstance(draw_entry, dict):
            return set()
        draw = (draw_entry.get("draws") or {}).get(draw_type)
        if not isinstance(draw, dict):
            return set()
        return {
            draw_player_key(player.get("name"))
            for player in (draw.get("players") or [])
            if isinstance(player, dict) and draw_player_key(player.get("name"))
        }

    for tournament_key, players in tournament_store.items():
        week = key_to_week.get(tournament_key, "")
        base_key = tournament_key.removesuffix("#qual")
        main_draw_players = published_draw_players(base_key, "MDS")
        qualifying_draw_players = published_draw_players(base_key, "QS")
        tournament_info: TournamentInfo = next(
            (
                tournaments.get(tournament_key) or tournaments.get(base_key) or {}
                for tournaments in tournament_groups.values()
                if tournament_key in tournaments or base_key in tournaments
            ),
            {},
        )
        tournament_name = _schedule_tournament_name(tournament_key, tournament_info.get("name", base_key))
        for player in players:
            if not isinstance(player, dict) or str(player.get("country", "")).upper() != "ARG":
                continue
            player_key = str(player.get("name", "")).strip().upper()
            if not player_key:
                continue
            entry_type = str(player.get("type", "MAIN")).upper()
            player_draw_key = draw_player_key(player.get("name"))
            # A published draw is more current than its acceptance list.  Do
            # not keep a player in Schedule after their relevant draw confirms
            # that they are no longer playing. Qualifiers can appear in either
            # the qualifying or main draw once qualifying has concluded.
            if entry_type == "MAIN" and main_draw_players and player_draw_key not in main_draw_players:
                continue
            if (
                entry_type == "QUAL"
                and qualifying_draw_players
                and player_draw_key not in (main_draw_players | qualifying_draw_players)
            ):
                continue
            if (
                entry_type == "ALT"
                and main_draw_players
                and qualifying_draw_players
                and player_draw_key not in (main_draw_players | qualifying_draw_players)
            ):
                continue
            if entry_type == "QUAL":
                suffix = " (Q)"
            elif entry_type == "ALT":
                position = str(player.get("pos", "")).strip()
                suffix = f" (ALT {position})" if position else " (ALT)"
            else:
                suffix = ""
            schedule_entries.setdefault(player_key, {}).setdefault(week, []).append(
                {
                    "label": f"{tournament_name}{suffix}",
                    "key": tournament_key,
                    "confirmed": (
                        (entry_type == "MAIN" and player_draw_key in main_draw_players)
                        or (entry_type == "QUAL" and player_draw_key in qualifying_draw_players)
                    ),
                    "tour_rank": 0 if tournament_key.startswith("http") else 1,
                    "priority": player.get("priority", ""),
                    "entry_type": entry_type,
                    "pos_num": player.get("pos_num", 9999),
                }
            )
            unranked_arg_names.add(player_key)

    # Draws can publish late entrants who never appeared on the Entry List.
    # Add Argentine singles players from either published draw directly to
    # Schedule, while leaving doubles draws out of this path entirely.
    for week, tournaments in tournament_groups.items():
        for tournament_key, tournament_info in tournaments.items():
            if _is_excluded_entry_list_tournament(tournament_key, tournament_info):
                continue
            if not week:
                continue
            tournament_name = _schedule_tournament_name(tournament_key, tournament_info.get("name", tournament_key))
            draw_entry = (draws_store or {}).get(tournament_key)
            if not isinstance(draw_entry, dict):
                continue
            for draw_type in ("MDS", "QS"):
                draw = (draw_entry.get("draws") or {}).get(draw_type)
                if not isinstance(draw, dict):
                    continue
                for player in draw.get("players") or []:
                    if not isinstance(player, dict) or str(player.get("country", "")).upper() != "ARG":
                        continue
                    resolved_name = draw_player_display_name(player.get("name", ""))
                    player_key = str(resolved_name or "").strip().upper()
                    if not player_key:
                        continue
                    label = f"{tournament_name}{' (Q)' if draw_type == 'QS' else ''}"
                    entries = schedule_entries.setdefault(player_key, {}).setdefault(week, [])
                    if any(entry["label"] == label for entry in entries):
                        continue
                    entries.append(
                        {
                            "label": label,
                            "key": tournament_key,
                            "confirmed": True,
                            "tour_rank": 0 if tournament_key.startswith("http") else 1,
                            "priority": "",
                            "entry_type": "QUAL" if draw_type == "QS" else "MAIN",
                            "pos_num": player.get("pos", 9999),
                        }
                    )
                    unranked_arg_names.add(player_key)

    def numeric_sort_value(value: Any) -> int:
        text = str(value or "").strip()
        return int(text) if text.isdigit() else 9999

    entry_type_order = {"MAIN": 0, "QUAL": 1, "ALT": 2}
    for player_key, weeks in schedule_entries.items():
        for week, entries in weeks.items():
            entries.sort(
                key=lambda entry: (
                    entry["tour_rank"],
                    numeric_sort_value(entry["priority"]),
                    entry_type_order.get(entry["entry_type"], 3),
                    numeric_sort_value(entry["pos_num"]),
                    entry["label"].lower(),
                )
            )
            for entry in entries:
                added = _append_schedule_label(
                    schedule_map,
                    player_key,
                    week,
                    entry["label"],
                    style="append_br",
                )
                if added and schedule_rows is not None:
                    schedule_rows.append({
                        "player": player_key,
                        "week": week,
                        "key": entry["key"],
                        "type": entry["entry_type"],
                        "priority": numeric_sort_value(entry["priority"]),
                        "position": numeric_sort_value(entry["pos_num"]),
                        "confirmed": entry["confirmed"],
                    })
    return tournament_store, schedule_map, unranked_arg_names


def _entry_list_hidden_keys(data_dir: Path) -> set[str]:
    """Return tournaments whose main draw has replaced their Entry List."""
    state = _load_json(data_dir / "itf_acceptance_state.json", {})
    if not isinstance(state, dict):
        return set()
    return {
        str(key)
        for key, entry in state.items()
        if isinstance(entry, dict)
        and (
            entry.get("main_draw_available_date")
            or entry.get("argless_entry_list_removed_date")
        )
    }


def _ranking_inputs(
    data_dir: Path,
    entry_arg_names: set[str],
) -> tuple[list[dict[str, Any]], list[dict[str, Any]]]:
    rankings_by_date = _load_wta_csv(data_dir) or {}
    accepted_dates = accepted_ranking_dates(rankings_by_date, new_york_now(), load_ranking_status(data_dir))
    latest_date = max(accepted_dates, default="")
    all_wta_players = list(rankings_by_date.get(latest_date, []))
    players_data = [
        dict(player)
        for player in all_wta_players
        if str(player.get("Country", "")).upper() == "ARG"
        and str(player.get("Rank") or "").isdigit()
    ]
    known_names = {str(player.get("Player", "")).strip().upper() for player in players_data}

    for name in sorted(entry_arg_names - known_names):
        players_data.append({"Player": name, "Key": name, "Rank": "-", "Country": "ARG"})
    return players_data, all_wta_players


def _calendar_inputs(data_dir: Path) -> list[dict[str, Any]]:
    rows = expand_calendar_snapshot(_load_json(data_dir / "calendar_snapshot.json", [])) or []
    weeks: OrderedDict[str, dict[str, Any]] = OrderedDict()
    for row in rows:
        if not isinstance(row, dict):
            continue
        week_label = str(row.get("week_label", "") or "")
        column = str(row.get("column", "") or "")
        continent = str(row.get("continent", "") or "")
        if not week_label or column not in CALENDAR_COLUMNS or continent not in CONTINENT_KEYS:
            continue
        week = weeks.setdefault(
            week_label,
            {
                "week_label": week_label,
                "monday_date": "",
                "has_any": False,
                "columns": {name: {key: [] for key in CONTINENT_KEYS} for name in CALENDAR_COLUMNS},
            },
        )
        tournament = {
            key: row.get(key, "")
            for key in (
                "name",
                "level",
                "surface",
                "country",
                "startDate",
                "endDate",
                "source",
                "tournamentKey",
                "tournamentId",
                "calendarKey",
            )
        }
        week["columns"][column][continent].append(tournament)
        week["has_any"] = True
        if not week["monday_date"]:
            with contextlib.suppress(ValueError):
                week["monday_date"] = _monday_from_date(row.get("startDate", ""), week_label)
    return [week for week in weeks.values() if week.get("monday_date")]


def render_site_from_data(data_dir: str | Path, site_root: str | Path) -> None:
    """Generate a complete browser site without network access."""

    data_dir = Path(data_dir).resolve()
    site_root = Path(site_root).resolve()
    site_root.mkdir(parents=True, exist_ok=True)

    tournament_groups, monday_map = _tournament_inputs(data_dir)
    draws_store = expand_draws_store_cache(_load_json(data_dir / "draws_store_cache.json", {})) or {}
    schedule_rows: list[dict[str, Any]] = []
    tournament_store, schedule_map, entry_arg_names = _entry_inputs(
        data_dir, tournament_groups, draws_store, schedule_rows=schedule_rows
    )
    schedule_dates = {label: monday for monday, label in monday_map.items()}
    monday_map = _visible_schedule_monday_map(monday_map)
    hidden_entry_keys = _entry_list_hidden_keys(data_dir)
    hidden_entry_keys.update(
        key for key, entry in draws_store.items()
        if isinstance(entry, dict) and _published_draw_has_content((entry.get("draws") or {}).get("MDS"))
    )
    today = madrid_today()
    hidden_entry_keys.update(
        key for week, tournaments in tournament_groups.items()
        if week in schedule_dates and schedule_dates[week] <= today.isoformat()
        for key in tournaments
        if key.startswith("w-itf-") and _entry_list_proves_no_arg(tournament_store.get(key))
    )
    schedule = {
        "weeks": list(monday_map),
        "events": {
            key: {
                "name": _schedule_tournament_name(key, info.get("name", key)).replace("Sharm ElSheikh", "Sharm ES"),
                "week": schedule_dates[week],
                "level": info.get("level", ""),
                "surface": info.get("surface", ""),
                "country": info.get("country", ""),
                "closed": key in hidden_entry_keys,
            }
            for week, tournaments in tournament_groups.items()
            if week in schedule_dates
            for key, info in tournaments.items()
            if not _is_excluded_entry_list_tournament(key, info)
        },
        "rows": [
            {**row, "week": schedule_dates[row["week"]]}
            for row in schedule_rows if row["week"] in schedule_dates
        ],
        "wtaExcludedIds": sorted(EXCLUDED_ENTRY_LIST_TOURNAMENT_IDS | MANUAL_ENTRY_LIST_TOURNAMENT_IDS),
    }
    players_data, all_wta_players = _ranking_inputs(data_dir, entry_arg_names)
    match_history_data, cleaned_history = load_match_history(data_dir)
    enrich_history_with_wta_ranks(cleaned_history, data_dir)
    calendar_change_history = _load_json(data_dir / "calendar_change_history.json", []) or []
    tstrength_data = expand_tstrength_cache(_load_json(data_dir / "tstrength_cache.json", [])) or []
    visible_draws = {
        key: entry for key, entry in draws_store.items() if not _is_excluded_draw_tournament(key, entry)
    }
    _prune_expired_draws(visible_draws, set(), today)

    generate_html(
        tournament_groups,
        tournament_store,
        players_data,
        schedule_map,
        cleaned_history,
        _calendar_inputs(data_dir),
        match_history_data,
        all_wta_players,
        national_team_data=load_csv_rows(data_dir / "national_team_order.csv", delimiter=";"),
        captains_data=load_csv_rows(data_dir / "captains.csv"),
        draws_data=_filter_itf_draws_for_website(visible_draws),
        calendar_changes=calendar_change_history,
        tstrength_data=tstrength_data,
        monday_map=monday_map,
        entry_list_hidden_keys=hidden_entry_keys,
        schedule=schedule,
        data_dir=data_dir,
        site_root=site_root,
    )
