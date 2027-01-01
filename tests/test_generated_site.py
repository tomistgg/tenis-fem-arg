import json
import re
import shutil
import subprocess
import tempfile
import unittest
from pathlib import Path

from bs4 import BeautifulSoup

import main as main_module
from html_generator import (
    _draw_info_with_wtn,
    _draw_wtn_lookups,
    _schedule_position_suffix,
    _schedule_tournament_base_name,
    _week_label_sort_key,
    _wtn_tstrength_rows,
    country_flag_html,
)
from runtime_paths import DATA_DIR
from site_renderer import render_site_from_data
from utils import compact_tournament_name, display_tournament_name, expand_entry_lists_cache

PROJECT_DIR = Path(__file__).resolve().parents[1]
GENERATED_SITE_DIR = PROJECT_DIR
AUTHORING_FRONTEND_FILES = (
    "web/templates/app.html",
    "web/css/app.css",
    "web/js/app.js",
    "web/js/data-loader.js",
    "web/js/router.js",
    "web/js/tabs/draws.js",
    "web/js/tabs/roadtogs.js",
)
GENERATED_FRONTEND_FILES = (
    "app.html",
    "assets/app.css",
    "assets/js/app.js",
    "assets/js/data-loader.js",
    "assets/js/generated-data.js",
    "assets/js/router.js",
    "assets/js/tabs/draws.js",
    "assets/js/tabs/roadtogs.js",
)


def test_wtn_tournament_strength_rows_include_wta_and_itf_saved_gms():
    archive = {
        "https://www.wtatennis.com/tournaments/1168/lisbon-125/2026/player-list": {
            "name": "WTA 125 Lisbon", "level": "WTA 125", "startDate": "2026-10-05", "wtn_gm": 10.5,
        },
        "w-itf-arg-2026-010": {
            "name": "W15 Trelew", "level": "W15", "startDate": "2026-10-05T00:00:00", "wtn_gm": 17.4,
        },
        "no-gm": {"name": "W15 Unknown", "wtn_gm": None},
    }
    metadata = {
        "wta:1168:2026": {"country": "POR", "surface": "Hard"},
        "itf:w-itf-arg-2026-010": {"country": "ARG", "surface": "Clay"},
    }
    rows = _wtn_tstrength_rows(archive, metadata)
    assert [(row["gm"], row["year"], row["region"], row["surface"]) for row in rows] == [
        (10.5, "2026", "Europe", "Hard"),
        (17.4, "2026", "South America", "Clay"),
    ]


def _combined_source(relative_paths):
    return "\n".join(
        (PROJECT_DIR / relative_path).read_text(encoding="utf-8-sig")
        for relative_path in relative_paths
    )


def _authoring_frontend_source():
    return _combined_source(AUTHORING_FRONTEND_FILES)


def _generated_frontend_source():
    return "\n".join(
        (GENERATED_SITE_DIR / relative_path).read_text(encoding="utf-8-sig")
        for relative_path in GENERATED_FRONTEND_FILES
    )


class GeneratedSiteTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        global GENERATED_SITE_DIR
        cls._generated_site_temp = tempfile.TemporaryDirectory(
            prefix=".wtarg-generated-site-",
            dir=PROJECT_DIR,
        )
        GENERATED_SITE_DIR = Path(cls._generated_site_temp.name)
        render_site_from_data(DATA_DIR, GENERATED_SITE_DIR)

    @classmethod
    def tearDownClass(cls):
        global GENERATED_SITE_DIR
        GENERATED_SITE_DIR = PROJECT_DIR
        cls._generated_site_temp.cleanup()

    def test_us_open_is_excluded_from_draws(self):
        self.assertTrue(
            main_module._is_excluded_draw_tournament(
                "https://www.wtatennis.com/tournaments/905/us-open/2026/player-list"
            )
        )
        self.assertTrue(
            main_module._is_excluded_draw_tournament(
                "905-us-open-2026",
                {"name": "US Open"},
            )
        )

    def test_draw_singles_reuse_entry_list_wtn_but_doubles_do_not(self):
        entries = {
            "tournament-one": [
                {"name": "Joanna Garland", "wtn": "9.3"},
                {"name": "Guiomar Maristany", "wtn": "10.42"},
                {"name": "Lourdes Carlé", "wtn": "10.82"},
            ],
        }
        local_wtn, global_wtn = _draw_wtn_lookups(entries)
        singles = {
            "players": [
                {"name": "GARLAND, Joanna"},
                {"name": "MARISTANY ZULETA DE REALES, Guiomar"},
                {"name": "CARLE, Maria Lourdes"},
            ]
        }

        rendered_main = _draw_info_with_wtn(
            "tournament-one", "MDS", singles, local_wtn, global_wtn
        )
        rendered_qualifying = _draw_info_with_wtn(
            "another-tournament", "QS", singles, local_wtn, global_wtn
        )
        rendered_doubles = _draw_info_with_wtn(
            "tournament-one", "MDD", singles, local_wtn, global_wtn
        )

        self.assertEqual(rendered_main["players"][0]["wtn"], "9.3")
        self.assertEqual(rendered_main["players"][1]["wtn"], "10.42")
        self.assertEqual(rendered_main["players"][2]["wtn"], "10.82")
        self.assertEqual(rendered_qualifying["players"][0]["wtn"], "9.3")
        self.assertNotIn("wtn", rendered_doubles["players"][0])

    def test_legacy_wta_country_codes_render_flags(self):
        players = json.loads(
            (DATA_DIR / "player_aliases_wta_itf.json").read_text(
                encoding="utf-8-sig"
            )
        )
        players_by_name = {player["display_name"]: player for player in players}
        expected = {
            "Sofia Alekseeva": ("CHE", "CH"),
            "Irina Petru": ("CZS", "CZ"),
            "Jones Elizabeth": ("GRB", "GB"),
            "Yvette Flu": ("NET", "NL"),
            "Seddon Kim": ("SAF", "ZA"),
        }

        for player_name, (country_code, iso_code) in expected.items():
            with self.subTest(player=player_name):
                self.assertEqual(players_by_name[player_name]["country"], country_code)
                self.assertIn(
                    f"country-flag-icons/3x2/{iso_code}.svg",
                    country_flag_html(country_code, show_code=False),
                )

    def test_points_breakdown_has_live_and_grand_slam_cutoff_views(self):
        app = (GENERATED_SITE_DIR / "app.html").read_text(encoding="utf-8-sig")

        selector = re.search(
            r'<select id="roadtogs-cutoff-select"[^>]*>(.*?)</select>',
            app,
            re.DOTALL,
        )
        self.assertIsNotNone(selector)
        options = re.findall(r'<option value="([^"]+)">([^<]+)</option>', selector.group(1))
        self.assertEqual(options[0], ("live", "Live"))
        self.assertEqual(
            set(options[1:]),
            {
                ("ao-md", "Australian Open MD"),
                ("ao-q", "Australian Open Q"),
                ("rg-md", "Roland Garros MD"),
                ("rg-q", "Roland Garros Q"),
                ("wim-md", "Wimbledon MD"),
                ("wim-q", "Wimbledon Q"),
                ("uso-md", "US Open MD"),
                ("uso-q", "US Open Q"),
            },
        )

    def test_milestones_are_on_player_profiles(self):
        app = (GENERATED_SITE_DIR / "app.html").read_text(encoding="utf-8-sig")
        index = (GENERATED_SITE_DIR / "index.html").read_text(encoding="utf-8-sig")
        app_js = (GENERATED_SITE_DIR / "assets/js/app.js").read_text(encoding="utf-8-sig")
        app_shell_js = (PROJECT_DIR / "assets/app-shell.js").read_text(encoding="utf-8-sig")

        document = BeautifulSoup(app, "html.parser")
        self.assertIsNotNone(document.select_one('#view-player button[aria-controls="profile-firsts"]'))
        self.assertIsNotNone(document.select_one("#profile-firsts #milestones-historical-body"))
        self.assertIsNotNone(document.select_one("#profile-firsts #milestones-historical-metric"))
        self.assertIn('<option value="proWin">First pro win</option>', app)
        self.assertIsNotNone(document.select_one("#profile-points #milestones-expired-body"))
        self.assertIn('>Expired WTA points</h2>', app)
        expired_table = re.search(
            r'<table class="milestones-points-table milestones-expired-table">(.*?)</table>',
            app,
            re.DOTALL,
        )
        self.assertIsNotNone(expired_table)
        self.assertNotIn("Drop Date", expired_table.group(1))
        self.assertNotIn('id="view-information"', app)
        self.assertNotIn('id="milestones-player-select"', app)
        self.assertNotIn('href="app.html#information"', index)
        self.assertNotIn('href="app.html#information"', app)
        self.assertNotIn("information: 'Firsts & Points'", app_shell_js)
        information_route = (GENERATED_SITE_DIR / "information" / "index.html").read_text(encoding="utf-8-sig")
        self.assertIn("../app.html?id=all&view=firsts#player", information_route)
        self.assertIn("Total ever WTA points earned:", app_js)
        self.assertIn("Last week with WTA ranking:", app_js)

        generated_data = (GENERATED_SITE_DIR / "assets/js/generated-data.js").read_text(encoding="utf-8-sig")
        payload = json.loads(generated_data.split("=", 1)[1].strip().rstrip(";"))
        cohort_2009 = next(row for row in payload["milestones"]["historical"] if row["year"] == 2009)
        mia_point = next(player for player in cohort_2009["point"] if player["name"] == "Mía Brayotta")
        self.assertEqual((mia_point["position"], mia_point["date"]), (1, "2025-09-15"))

        for filename in (
            "player_aliases_wta_itf.json",
            "itf_player_details.json",
            "itf_matches_arg.csv",
        ):
            self.assertNotIn("800715176", (DATA_DIR / filename).read_text(encoding="utf-8-sig"))

    def test_history_qualifying_rounds_use_qr_prefix(self):
        cases = {
            "Q1": "QR1",
            "Q2": "QR2",
            "Q3": "QR3",
            "QR1": "QR1",
            "1st Round": "QR1",
            "2nd Round": "QR2",
            "3rd Round": "QR3",
        }

        for source_round, expected in cases.items():
            with self.subTest(source_round=source_round):
                self.assertEqual(
                    main_module.normalize_history_round(
                        source_round,
                        "" if source_round.startswith("Q") else "Q",
                    ),
                    expected,
                )

        self.assertEqual(
            main_module.normalize_history_round("1st Round", "M"),
            "1st Round",
        )

    def test_history_category_uses_canonical_label(self):
        self.assertEqual(main_module.normalize_history_category("WT"), "World Tour")
        self.assertEqual(main_module.normalize_history_category(" wt "), "World Tour")
        self.assertEqual(main_module.normalize_history_category("Tier 2"), "Tier II")
        self.assertEqual(main_module.normalize_history_category(" tier 2 "), "Tier II")
        self.assertEqual(main_module.normalize_history_category("Tier II"), "Tier II")
        self.assertEqual(main_module.normalize_history_category("WTA 500"), "WTA 500")

    def test_eritrea_country_code_renders_flag(self):
        flag_html = country_flag_html("ERI", show_code=False)

        self.assertIn("country-flag-icons/3x2/ER.svg", flag_html)

    def test_entry_lists_use_public_name_for_id_disambiguated_players(self):
        players = [{"name": "Yue Yuan (1998)", "player_id": "324325"}]

        main_module._canonicalize_player_names(players, source="wta", names_only=True)

        self.assertEqual(players[0]["name"], "Yue Yuan")

        entry_lists = expand_entry_lists_cache(
            json.loads(
                (DATA_DIR / "entry_lists_cache.json").read_text(
                    encoding="utf-8-sig"
                )
            )
        )
        entry_list_names = [
            player.get("name")
            for tournament_players in entry_lists.values()
            for player in tournament_players
        ]
        self.assertNotIn("Yue Yuan (1998)", entry_list_names)
        self.assertNotIn(
            "Yue Yuan (1998)",
            _generated_frontend_source(),
        )

    def test_week_labels_sort_chronologically(self):
        labels = ["Week of August 24", "Week of September 7", "Week of August 17"]
        self.assertEqual(
            sorted(labels, key=_week_label_sort_key),
            ["Week of August 17", "Week of August 24", "Week of September 7"],
        )

    def test_schedule_surface_lookup_strips_numeric_and_mdo_alt_positions(self):
        self.assertEqual(
            _schedule_tournament_base_name("W75 Kursumlijska Banja (ALT 38)"),
            "W75 Kursumlijska Banja",
        )
        self.assertEqual(
            _schedule_tournament_base_name("<b>W75 Kursumlijska Banja (ALT MDO)</b>"),
            "W75 Kursumlijska Banja",
        )
        self.assertEqual(_schedule_position_suffix("W75 Kursumlijska Banja (ALT 38)"), " (A)")
        self.assertEqual(_schedule_position_suffix("W75 Kursumlijska Banja (ALT MDO)"), " (A)")
        self.assertEqual(_schedule_position_suffix("W75 Kursumlijska Banja (Q)"), " (Q)")
        self.assertEqual(_schedule_position_suffix("W75 Kursumlijska Banja"), "")

    def test_moved_from_annotation_is_hidden_in_tournament_display_names(self):
        cases = {
            "W15 Pilar (moved from San Salvador de Jujuy)": "W15 Pilar",
            "W25 Ibague (MOVED from 10 Oct)": "W25 Ibague",
            "W15 Example ( moved   from Somewhere )": "W15 Example",
        }
        for source_name, expected_name in cases.items():
            with self.subTest(source_name=source_name):
                self.assertEqual(display_tournament_name(source_name), expected_name)

    def test_moved_from_annotation_is_absent_from_generated_website_data(self):
        generated_files = (
            GENERATED_SITE_DIR / "app.html",
            GENERATED_SITE_DIR / "data" / "history_data_bundle.js",
            GENERATED_SITE_DIR / "assets" / "js" / "generated-data.js",
        )
        for path in generated_files:
            with self.subTest(path=path.name):
                source = path.read_text(encoding="utf-8-sig")
                self.assertIsNone(re.search(r"\(\s*moved\s+from\b", source, re.IGNORECASE))

    def test_requested_long_tournament_names_use_compact_labels(self):
        cases = {
            "W15 Viserba di Rimini": "W15 Viserba",
            "W35 Santa Margherita di Pula 7": "W35 Santa Marg.",
            "W35 Villeneuve d'Ascq": "W35 Villeneuve",
            "W100 New Braunfels, TX": "W100 N. Braunfels, TX",
            "W15 Hilton Head Island, SC": "W15 Hilton H.I., SC",
            "W15 Feira de Santana": "W15 F. de Santana",
        }
        for source_name, expected_name in cases.items():
            with self.subTest(source_name=source_name):
                self.assertEqual(compact_tournament_name(source_name), expected_name)

    def test_tournament_menus_use_gm_as_category_tiebreaker(self):
        node = shutil.which("node")
        if not node:
            self.skipTest("Node.js unavailable")
        source = (GENERATED_SITE_DIR / "assets/js/app.js").read_text(encoding="utf-8")
        script = """
            const assert = require('node:assert/strict');
            const source = require('node:fs').readFileSync(0, 'utf8');
            const start = source.indexOf('function sortTournamentsByCategoryThenGm(');
            const end = source.indexOf('function sortEntryMenuByCategoryThenGm(', start);
            assert.ok(start >= 0 && end > start);
            const sort = new Function(source.slice(start, end) + '; return sortTournamentsByCategoryThenGm;')();
            const tournaments = [
                {name: 'Missing WTN', category: 'W15', gm: null},
                {name: 'W15 Second', category: 'W15', gm: 16},
                {name: 'W35 First', category: 'W35', gm: 17},
                {name: 'W15 First', category: 'W15', gm: 15},
                {name: 'W15 Tie', category: 'W15', gm: 16},
            ];
            const sorted = sort(tournaments, tournament => tournament.category, tournament => tournament.gm);
            assert.deepEqual(sorted.map(tournament => tournament.name), [
                'W35 First', 'W15 First', 'W15 Second', 'W15 Tie', 'Missing WTN',
            ]);
        """
        result = subprocess.run([node, "-e", script], input=source, text=True, encoding="utf-8", capture_output=True)
        self.assertEqual(result.returncode, 0, result.stderr)

    def test_local_file_url_sync_stays_on_app_html(self):
        for label, source in (
            ("authoring", _authoring_frontend_source()),
            ("generated", _generated_frontend_source()),
        ):
            with self.subTest(path=label):
                self.assertIn("location.protocol === 'file:'", source)
                self.assertIn("location.href.split(/[?#]/)[0]", source)
                self.assertIn("URL state update skipped:", source)

    def test_fed_bjk_series_allows_multiple_open_ties_with_latest_tie_open(self):
        document = BeautifulSoup((GENERATED_SITE_DIR / "app.html").read_text(encoding="utf-8-sig"), "html.parser")
        ties = document.select("#fedbcup-view-series details.bjkc-series-block")
        self.assertGreater(len(ties), 1)
        self.assertTrue(ties[0].has_attr("open"))
        self.assertEqual(sum(tie.has_attr("open") for tie in ties), 1)
        self.assertEqual(len({tie["data-tie-key"] for tie in ties}), len(ties))
        for tie in ties:
            self.assertFalse(tie.has_attr("name"))
            self.assertIsNotNone(tie.select_one('summary.bjkc-series-header .bjkc-header-arrow[aria-hidden="true"]'))
        self.assertIn(
            "visibleBlocks.forEach(function(block, index) { block.open = index === 0; });",
            (GENERATED_SITE_DIR / "assets/js/app.js").read_text(encoding="utf-8-sig"),
        )

    def test_fed_bjk_series_uses_display_names_for_opponents(self):
        source = _generated_frontend_source()
        self.assertIn("Mell Reasco Gonzalez", source)
        self.assertIn("Yleymi Muelle Valdez", source)
        self.assertNotIn("Mell Elizabeth Reasco Gonzalez", source)
        self.assertNotIn("Yleymi Lugiana Muelle Valdez", source)

    def test_bjkc_captain_changes_and_walkovers_are_tie_level_results(self):
        document = BeautifulSoup((GENERATED_SITE_DIR / "app.html").read_text(encoding="utf-8-sig"), "html.parser")
        ties = {tie["data-tie-key"]: tie for tie in document.select("#fedbcup-view-series .bjkc-series-block")}
        played = [tie for tie in ties.values() if tie.name == "details"]
        self.assertEqual(
            sorted(tie.select_one(".bjkc-tie-number").text for tie in played),
            [f"#{number:03d}" for number in range(1, len(played) + 1)],
        )
        self.assertEqual(
            [
                tie.select_one(".bjkc-header-title img")["alt"]
                for key, tie in ties.items()
                if key.startswith("W-FC-2017-")
            ],
            ["CHI", "COL", "MEX", "BRA", "PAR"],
        )
        for key, captain in (
            ("W-FC-1964-WG-M-BEL-ARG-01", "Norma Baylon"),
            ("W-FC-1982-WG-M-PER-ARG-01", "Raquel Giscafré"),
            ("W-FC-1995-WG2-M-ARG-INA-01", "Ricardo Rivera"),
            ("W-FC-1995-WG1-PO-ARG-AUS-01", "Jorge Todero"),
            ("W-FC-2010-WG2-M-EST-ARG-01", "Modesto Vázquez"),
            ("W-FC-2010-WG2-PO-ARG-CAN-01", "Ricardo Rivera"),
            ("W-FC-2016-G1-AM-B-M-ARG-ECU-01", "Marcelo Gómez"),
            ("W-FC-2016-WG2-PO-ARG-UKR-01", "María José Gaidano"),
            ("W-FC-2017-G1-AM-B-M-ARG-CHI-01", "Marcelo Gómez"),
        ):
            self.assertEqual(ties[key].select_one("tfoot").get_text(strip=True, separator=" "), f"Captain: {captain}")
        for key, result in (
            ("W-FC-1975-WG-CR-ARG-ISR-01", "Win"),
            ("W-FC-1975-WG-CR-ARG-NED-01", "Loss"),
            ("W-FC-1984-WG-CR-JPN-ARG-01", "Loss"),
        ):
            tie = ties[key]
            self.assertIsNone(tie.select_one("tbody, .bjkc-header-arrow"))
            self.assertEqual(tie.select_one(".bjkc-tie-number").text, "#---")
            badge = tie.select_one(".bjkc-tie-score")
            self.assertEqual(badge["data-tie-result"], "")
            self.assertEqual((badge.text, badge["title"]), ("W/O", result))

if __name__ == "__main__":
    unittest.main()
