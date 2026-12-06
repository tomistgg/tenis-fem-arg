"""Refresh a few active ITF lists and apply reviewed match-date corrections."""

import argparse
import re
from pathlib import Path

import pandas as pd

from cloudflare.assess_import import fingerprints
from config import DATA_DIR
from time_utils import madrid_today


def repair_entry_lists(keys: list[str]) -> None:
    if len(set(keys)) != len(keys) or len(keys) > 3 or any(
        not re.fullmatch(r"w-itf-[a-z]{3}-\d{4}-\d+", key) for key in keys
    ):
        raise ValueError("Provide up to three distinct ITF tournament keys.")
    from lazy_browser import LazyBrowserSession
    from main import (
        _itf_keys_with_published_main_draw,
        _itf_keys_with_published_qualifying_draw,
        _normalize_draws_store_keys,
        create_driver,
        process_tournaments,
    )
    from populate_data.itf_load_new import _load_cached_tournament_ids, update_csv_smart
    from site_renderer import _tournament_inputs
    from utils import (
        dumps_entry_lists_cache,
        expand_draws_store_cache,
        expand_entry_lists_cache,
        load_cache,
        save_cache,
    )

    data = Path(DATA_DIR)
    if not data.resolve().is_relative_to((Path(__file__).parent / ".local/collector-runs").resolve()):
        raise ValueError("This repair requires isolated collector data.")
    original = {item["name"]: item["sha256"] for item in fingerprints(data)}
    if keys:
        groups, weeks = _tournament_inputs(data)
        today = madrid_today().isoformat()
        tournament_ids = _load_cached_tournament_ids()
        selected = {
            week: {
                key: {**event, "tournamentId": tournament_ids.get(key)}
                for key, event in tournaments.items() if key in keys and event["endDate"] >= today
            }
            for week, tournaments in groups.items()
        }
        selected = {week: tournaments for week, tournaments in selected.items() if tournaments}
        if set(keys) != {key for tournaments in selected.values() for key in tournaments}:
            raise ValueError("Every requested ITF tournament must be active in the saved calendar.")
        cache_path = str(data / "entry_lists_cache.json")
        cache = expand_entry_lists_cache(load_cache(cache_path, strict=True))
        draws = _normalize_draws_store_keys(expand_draws_store_cache(
            load_cache(str(data / "draws_store_cache.json"), strict=True)
        ))
        fresh = {}
        driver = LazyBrowserSession(create_driver)
        try:
            _, updated = process_tournaments(
                driver, selected, {monday: week for monday, week in weeks.items() if week in selected},
                dict(cache), force_itf_acceptance=True, fresh_itf_entry_lists=fresh,
                qualifying_draw_available_keys=_itf_keys_with_published_qualifying_draw(selected, draws, {}),
                main_draw_available_keys=_itf_keys_with_published_main_draw(selected, draws, {}),
            )
        finally:
            driver.quit()
        missing = set(keys) - fresh.keys()
        if missing:
            raise ValueError(f"No fresh ITF list for {', '.join(sorted(missing))}; retain the saved release.")
        save_cache(cache_path, {**cache, **updated}, formatter=dumps_entry_lists_cache)
    update_csv_smart("itf_matches_arg.csv", pd.DataFrame())
    allowed = {"cache_state.json", "entry_lists_cache.json", "itf_acceptance_state.json",
               "entry_withdrawals.json", "itf_matches_arg.csv"}
    after = {item["name"]: item["sha256"] for item in fingerprints(data)}
    if any(original.get(name) != after.get(name) for name in (original.keys() | after.keys()) - allowed):
        raise ValueError("The limited repair changed files outside its allowed scope.")


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("keys", nargs="*")
    repair_entry_lists(parser.parse_args().keys)
