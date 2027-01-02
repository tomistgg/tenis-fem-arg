import ast
import json
import re
import shutil
import subprocess
from pathlib import Path

import pytest

import build_deploy_site

PROJECT_ROOT = Path(__file__).resolve().parents[1]
STATIC_ASSET_PAIRS = (
    ("web/css/app.css", "assets/app.css"),
    ("web/js/app.js", "assets/js/app.js"),
    ("web/js/data-loader.js", "assets/js/data-loader.js"),
    ("web/js/router.js", "assets/js/router.js"),
    ("web/js/tabs/draws.js", "assets/js/tabs/draws.js"),
    ("web/js/tabs/schedule.js", "assets/js/tabs/schedule.js"),
    ("web/js/tabs/calendar.js", "assets/js/tabs/calendar.js"),
    ("web/js/tabs/roadtogs.js", "assets/js/tabs/roadtogs.js"),
    ("web/js/tabs/planner.js", "assets/js/tabs/planner.js"),
    ("web/js/tabs/planner-points.js", "assets/js/tabs/planner-points.js"),
    ("web/css/planner.css", "assets/planner.css"),
)


def test_spanish_translation_keys_are_unique():
    source = (PROJECT_ROOT / "assets/translations.js").read_text(encoding="utf-8")
    dictionary = source.split("es:", 1)[1].rsplit("}", 1)[0].strip()
    entries = json.loads(dictionary, object_pairs_hook=list)
    seen = set()
    for key, _value in entries:
        assert key not in seen, f"Duplicate Spanish translation key: {key}"
        seen.add(key)


def test_frontend_sources_are_separate_from_python_generator():
    generator_path = PROJECT_ROOT / "html_generator.py"
    source = generator_path.read_text(encoding="utf-8-sig")
    module = ast.parse(source)
    generate_html = next(
        node
        for node in module.body
        if isinstance(node, ast.FunctionDef) and node.name == "generate_html"
    )
    joined_string_sizes = [
        sum(
            len(value.value)
            for value in node.values
            if isinstance(value, ast.Constant) and isinstance(value.value, str)
        )
        for node in ast.walk(generate_html)
        if isinstance(node, ast.JoinedStr)
    ]

    assert (PROJECT_ROOT / "web/templates/app.html").is_file()
    assert (PROJECT_ROOT / "web/templates/index.html").is_file()
    assert max(joined_string_sizes, default=0) < 10_000
    assert "html_template = f" not in source


@pytest.mark.parametrize(("source_name", "generated_name"), STATIC_ASSET_PAIRS)
def test_generated_static_frontend_assets_match_authoring_sources(
    source_name,
    generated_name,
    offline_generated_site,
):
    source = (PROJECT_ROOT / source_name).read_text(encoding="utf-8")
    generated = (offline_generated_site / generated_name).read_text(encoding="utf-8")
    assert generated == source
    assert "@@WTARG_" not in generated


def test_generated_app_loads_data_before_static_application_scripts(offline_generated_site):
    app = (offline_generated_site / "app.html").read_text(encoding="utf-8-sig")
    expected_scripts = (
        "assets/js/generated-data.js",
        "assets/js/data-loader.js",
        "assets/js/app.js",
        "assets/js/tabs/roadtogs.js",
        "assets/js/tabs/planner-points.js",
        "assets/js/tabs/planner.js",
        "assets/js/tabs/draws.js",
        "assets/js/tabs/schedule.js",
        "assets/js/tabs/calendar.js",
        "assets/js/router.js",
    )
    positions = []
    for script in expected_scripts:
        match = re.search(rf'<script\b[^>]*\bsrc="{re.escape(script)}(?:\?[^"]*)?"', app)
        assert match is not None, f"Missing required script: {script}"
        positions.append(match.start())

    assert positions == sorted(positions)
    assert re.search(r'href="assets/app\.css(?:\?[^"]*)?"', app)
    assert "<style>" not in app
    inline_scripts = re.findall(
        r"<script\b(?![^>]*\bsrc\s*=)[^>]*>(.*?)</script>",
        app,
        re.IGNORECASE | re.DOTALL,
    )
    assert len([script for script in inline_scripts if script.strip()]) == 1


def test_generated_frontend_data_is_a_versioned_json_payload(offline_generated_site):
    source = (offline_generated_site / "assets/js/generated-data.js").read_text(encoding="utf-8")
    prefix = "window.__WTARG_GENERATED_DATA__ = "
    assert source.startswith(prefix)
    assert source.endswith(";\n")
    payload = json.loads(source[len(prefix) : -2])

    assert payload["schemaVersion"] == 1
    assert payload["gsThresholdQ"] < payload["gsThresholdMd"]
    assert isinstance(payload["tournaments"], dict)
    assert isinstance(payload["rankingsDatesIndex"], dict)


def test_history_filter_options_use_csp_safe_delegated_clicks(offline_generated_site):
    app_js = (offline_generated_site / "assets/js/app.js").read_text(encoding="utf-8")

    assert 'onclick="toggleFilterOption(event, this)"' not in app_js
    assert "historyFilterPanel.addEventListener('click'" in app_js
    assert "toggleFilterOption(event, element);" in app_js


def test_history_frontend_uses_canonical_qualifying_round_labels(offline_generated_site):
    app_js = (offline_generated_site / "assets/js/app.js").read_text(encoding="utf-8")

    assert "if (qualifyingRound) return 'QR' + qualifyingRound[1];" in app_js
    assert "'1st Round':'QR1'" in app_js
    assert "'QR1': 1, 'QR2': 2, 'QR3': 3, 'QR4': 4" in app_js


@pytest.mark.skipif(shutil.which("node") is None, reason="Node.js unavailable")
def test_entry_rank_uses_acceptance_list_rank_even_with_profile_wtn():
    source = (PROJECT_ROOT / "web/js/app.js").read_text(encoding="utf-8")
    script = """
        const source = require('fs').readFileSync(0, 'utf8');
        const start = source.indexOf('function entryWtnToNumber(');
        const end = source.indexOf('function entryDrawStrengthGM(', start);
        if (start < 0 || end < 0) throw new Error('Entry display functions missing');
        const {entryRankDisplay, entryWtnDisplay} = new Function(
            source.slice(start, end) + '; return {entryRankDisplay, entryWtnDisplay};'
        )();
        for (const [player, rank, wtn] of [
            [{rank: '-', wtn: '13.44'}, '-', '13.44'],
            [{rank: 'ITF 412', wtn: '11.2'}, 'ITF 412', '11.2'],
            [{rank: 'WTN 11.33', wtn: '8.7'}, 'WTN 11.33', '8.7'],
            [{rank: 'JA (-)', wtn: '18.2'}, 'JA (-)', '18.2'],
            [{rank: 'SR', entry_rank: 82, current_rank: 447}, '82 (SR)', '-'],
            [{rank: 'SR', current_rank: 447}, 'SR', '-'],
            [{rank: '218 (SR)', special_ranking: 'inferred'}, '218 (SR)', '-'],
            [{wtn: '9.1'}, '-', '9.1'],
        ]) {
            if (entryRankDisplay(player) !== rank || entryWtnDisplay(player) !== wtn) {
                throw new Error(`Unexpected entry display for ${JSON.stringify(player)}`);
            }
        }
    """
    result = subprocess.run([shutil.which("node"), "-e", script], input=source, text=True, capture_output=True)
    assert result.returncode == 0, result.stderr


@pytest.mark.skipif(shutil.which("node") is None, reason="Node.js unavailable")
def test_wta_country_codes_render_the_same_flags_as_itf_codes():
    from html_generator import country_flag_html

    source = (PROJECT_ROOT / "web/js/app.js").read_text(encoding="utf-8")
    flags = source[source.index("const _iocToIso2 ="):source.index("function _syncHomeDarkBtn(")]
    aliases = {"DEU": "GER", "NLD": "NED", "BGR": "BUL", "DNK": "DEN", "IDN": "INA", "LVA": "LAT",
               "PHL": "PHI", "SVN": "SLO"}
    script = """
        const source = require('fs').readFileSync(0, 'utf8');
        const render = new Function('escapeHtml', source + '; return countryFlag;')(String);
        console.log(JSON.stringify(process.argv.slice(1).map(code => render(code, false))));
    """
    result = subprocess.run([shutil.which("node"), "-e", script, *aliases], input=flags, text=True, capture_output=True)
    assert result.returncode == 0, result.stderr
    for html, (wta, itf) in zip(json.loads(result.stdout), aliases.items(), strict=True):
        assert html == country_flag_html(wta, show_code=False)
        assert html.partition(" alt=")[0] == country_flag_html(itf, show_code=False).partition(" alt=")[0]
        assert html.startswith("<img ")


@pytest.mark.skipif(shutil.which("node") is None, reason="Node.js unavailable")
def test_draw_advances_the_correct_player_when_two_players_share_a_surname():
    source = _draw_scripts()
    script = r"""
        const assert = require('node:assert/strict');
        const vm = require('node:vm');
        const source = require('node:fs').readFileSync(0, 'utf8');
        const context = vm.createContext({document: {getElementById: () => null}, setInterval() {},
            countryFlag: String, findDisplayNameForIdentity: () => '', escapeHtml: String, URLSearchParams,
            entryWtnToNumber: () => null, _drawWtnVisible: false});
        vm.runInContext(source, context);
        const [beforeSecondRound, afterSecondRound, issueCount] = vm.runInContext(`
            drawConnectors = () => {};
            const bracket = {dataset: {}};
            const data = {draw_size: 4, players: [
                {pos: 1, name: 'RODRIGUEZ, Ava', country: 'USA'},
                {pos: 2, name: 'GARCIA ROJAS, Valentina', country: 'COL'},
                {pos: 3, name: 'LIZARAZO, Yuliana', country: 'COL'},
                {pos: 4, name: 'RODRIGUEZ, Victoria', country: 'MEX'},
            ], matches: [
                {round: 1, match_num: 0, winner_name: 'A. Rodriguez', score: '64 61'},
                {round: 1, match_num: 1, winner_name: 'V. Rodriguez', score: '64 16 75'},
            ]};
            const openingIssues = renderBracket(data, bracket);
            const before = bracket.innerHTML;
            data.matches.push({round: 2, match_num: 0, winner_name: 'V. Rodriguez', score: '61 61'});
            const finalIssues = renderBracket(data, bracket);
            [before, bracket.innerHTML, openingIssues.length + finalIssues.length];
        `, context);
        assert.equal(issueCount, 0);
        const row = /class="draw-player( winner)?"><span class="country">([A-Z]+)<\/span>(.*?)<\/div>/g;
        const players = html => [...html.matchAll(row)].map(([, winner, country, html]) => [
            Boolean(winner), country, html.match(/<span class="name"><a [^>]+>([^<]+)<\/a><\/span>/)[1],
        ]);
        const rounds = html => html.split('<div class="draw-round" ').slice(1).map(players);
        const [first, second] = rounds(beforeSecondRound);
        assert.deepEqual(first.filter(([winner]) => winner), [
            [true, 'USA', 'RODRIGUEZ, Ava'],
            [true, 'MEX', 'RODRIGUEZ, Victoria'],
        ]);
        assert.deepEqual(second, [
            [false, 'USA', 'RODRIGUEZ, Ava'],
            [false, 'MEX', 'RODRIGUEZ, Victoria'],
        ]);
        assert.deepEqual(rounds(afterSecondRound)[1], [
            [false, 'USA', 'RODRIGUEZ, Ava'],
            [true, 'MEX', 'RODRIGUEZ, Victoria'],
        ]);
    """
    result = subprocess.run([shutil.which("node"), "-e", script], input=source, text=True, capture_output=True)
    assert result.returncode == 0, result.stderr


def _draw_scripts(player_mapping=()):
    scripts = PROJECT_ROOT / "web/js"
    return "\n".join((
        f"const playerMapping = {json.dumps(player_mapping)}, location = {{protocol: 'https:'}};",
        "const normalizeSearchText = value => String(value).toLowerCase();",
        (scripts / "player-links.js").read_text(encoding="utf-8"),
        (scripts / "tabs/draws.js").read_text(encoding="utf-8"),
    ))


@pytest.mark.skipif(shutil.which("node") is None, reason="Node.js unavailable")
def test_player_profile_resolves_ids_and_merges_overlapping_singles_results():
    scripts = PROJECT_ROOT / "web/js"
    source = (scripts / "player-links.js").read_text(encoding="utf-8")
    source += (scripts / "tabs/player.js").read_text(encoding="utf-8")
    script = r"""
        const assert = require('node:assert/strict');
        const playerMapping = [
            {player_key: 'wta:1', wta_id: '1', itf_id: '800000001', display_name: 'Eva Ruiz',
                country: 'ARG', aliases: ['Eva R.']},
            {player_key: 'wta:2', wta_id: '2', display_name: 'Eva Ruiz', country: 'ESP'},
            {player_key: 'itf:800000003', itf_id: '800000003', display_name: 'Anna Lee', country: 'PAR'},
            {player_key: 'wta:3', wta_id: '3', display_name: 'Anna Lee', country: 'PRY'},
        ];
        const document = {querySelectorAll: () => [], getElementById: () => null};
        const location = {protocol: 'https:'};
        const normalizeSearchText = value => String(value).toLowerCase();
        const historyPlayerSource = () => 'itf';
        const getRowMatchType = row => row.MATCH_TYPE;
        const displayRound = round => round;
        const isDoublesHistoryRow = row => row._winnerName.includes('/');
        const archive = {key: 'wta:1', name: 'Eva Ruiz', wtaIds: ['1'], itfIds: ['800000001'],
            matches: [[0, 'M', '2026-07-01', 'R64', 1, 0, false],
                [1, 'M', '2026-07-10', 'QF', 0, 1, false, ['', '6-1 6-4', 'WC', '', '', '3']]]};
        const opponent = {key: 'wta:3', name: 'Anna Lee', country: 'PRY', wtaIds: ['3'], itfIds: ['800000003'],
            matches: [archive.matches[0]]};
        const _rtgsArchivePlayers = new Map([[archive.key, archive], [opponent.key, opponent]]);
        const roadToGSArchiveSelection = key => key === 'itf:800000003' ? 'wta:3' : '';
        const _rtgsArchive = {players: [archive, opponent],
            events: [{type: 'GS', id: '904', name: 'Wimbledon'},
                {type: 'ITF', id: '777', name: 'Test', start: '2026-07-06', end: '2026-07-10',
                    country: 'PER', surface: 'Clay', ranks: {0: 337, 1: 1455}}]};
        eval(require('node:fs').readFileSync(0, 'utf8') + '\n' + String.raw`
            assert.equal(playerHref('Eva R.', {source: 'itf', id: '800000001'}), 'player/eva-ruiz-1/');
            assert.equal(playerHref('Eva Ruiz', {country: 'ESP'}), 'player/eva-ruiz-2/');
            assert.equal(playerRoute('/player/eva-ruiz-1/').key, 'wta:1');
            assert.equal(playerHref('Anna Lee', {source: 'itf', id: '800000003'}), 'player/?id=itf%3A800000003');
            assert.equal(playerHref('Qualifier'), '');
            assert.equal(playerDirectory.resolve('Eva Ruiz'), null);
            const player = profileIdentity(new URLSearchParams('id=wta:1'));
            const oldTeamLink = profileIdentity(new URLSearchParams('id=itf:1&name=Eva+Ruiz&country=ARG'));
            assert.equal(oldTeamLink.key, player.key);
            assert.equal(oldTeamLink.itfId, '800000001');
            assert.equal(oldTeamLink.archive, player.archive);
            const mismatched = profileIdentity(new URLSearchParams('id=itf:1&name=Eva+R.&country=ESP'));
            assert.equal(mismatched.key, 'itf:1');
            const result = {MATCH_TYPE: 'GS', TOURNAMENT_ID: '1100204629', TOURNAMENT: 'Wimbledon',
                DATE: '2026-06-30', ROUND: 'R64', _winnerName: 'Anna Lee', _loserName: 'Eva R.',
                _winnerId: '800000003', _winnerCountry: 'PAR', _loserId: '800000001', SCORE: '6-4 6-1'};
            const rows = profileMatches(player, [result, {...result, _winnerName: 'Anna Lee / Mei'},
                {...result, _loserName: 'Eva Ruiz', _loserId: '', _loserCountry: 'ESP'}]);
            assert.equal(rows.length, 2);
            assert.equal(rows[0]._profileWon, false);
            assert.equal(rows[0].SCORE, '6-4 6-1');
            assert.equal(rows[1]._profileWon, true);
            assert.equal(rows[1]._winnerName, 'Eva Ruiz');
            assert.equal(rows[1]._loserName, 'Anna Lee');
            assert.equal(rows[1].SCORE, '6-1 6-4');
            assert.equal(rows[1]._winnerEntry, 'WC');
            assert.equal(rows[1]._loserSeed, '3');
            assert.equal(rows[1]._loserRank, 1455);
            assert.equal(rows[1].TOURNAMENT_COUNTRY, 'PER');
            assert.equal(rows[1].SURFACE, 'Clay');
            assert.equal(rows[1]._tournamentWeek, '2026-07-06');

            // The archive uses the tournament end date and links the ITF and WTA profiles.
            const other = profileIdentity(new URLSearchParams('id=wta:3'));
            const otherRows = profileMatches(other, [result]);
            assert.equal(otherRows.length, 1);
            assert.equal(otherRows[0].DATE, '2026-06-30');
            assert.equal(otherRows[0].SCORE, '6-4 6-1');
            assert.equal(otherRows[0]._profileWon, true);
        `);
    """
    result = subprocess.run([shutil.which("node"), "-e", script], input=source, text=True, capture_output=True)
    assert result.returncode == 0, result.stderr


@pytest.mark.skipif(shutil.which("node") is None, reason="Node.js unavailable")
def test_draw_rejects_duplicate_players_and_contradictory_advancement():
    source = _draw_scripts()
    script = r"""
        const assert = require('node:assert/strict');
        const vm = require('node:vm');
        const source = require('node:fs').readFileSync(0, 'utf8');
        const context = vm.createContext({document: {getElementById: () => null}, setInterval() {},
            countryFlag: String, escapeHtml: String, entryWtnToNumber: () => null, _drawWtnVisible: false,
            findDisplayNameForIdentity: () => '', URLSearchParams});
        vm.runInContext(source + "\ndrawConnectors = () => {}; currentDrawTKey = 'w-itf-arg-2026-001';", context);
        const players = ['ALFA, Ava', 'BETA, Bea', 'GAMMA, Gia', 'DELTA, Dina'].map((name, index) => ({
            name, pos: index + 1, itf_id: String(index + 1),
        }));
        const result = (round, match_num, winner_pos, score = '64 62') => ({
            round, match_num, winner_pos, winner_name: players[winner_pos - 1].name, score,
        });
        function render(data, live = []) {
            Object.assign(context, {data, live, bracket: {dataset: {}}});
            return vm.runInContext('({issues: renderBracket(data, bracket, live), html: bracket.innerHTML})', context);
        }
        const round = (html, index) => html.split('<div class="draw-round" ').slice(1)[index];
        const duplicate = render({draw_size: 4, players: [
            players[0], players[1], {...players[0], pos: 3, name: 'ALFA, Ava Marie'}, players[3],
        ]});
        assert.equal(duplicate.issues[0].reason, 'Player entered more than once');
        assert.doesNotMatch(duplicate.html, /ALFA, Ava/);

        const ladder = render({draw_size: 8, players, matches: [
            result(1, 0, 1), {...result(1, 1, 3, '44 44'), winner_pos: undefined}, result(3, 0, 2),
        ]});
        assert.ok(ladder.issues.some(issue => issue.reason === 'Invalid or unfinished score'));
        assert.ok(ladder.issues.some(issue => issue.reason === 'Winner does not match an eligible player'));
        assert.match(round(ladder.html, 1), /ALFA, Ava/);
        assert.doesNotMatch(round(ladder.html, 1), /BETA, Bea|GAMMA, Gia/);
        assert.doesNotMatch(round(ladder.html, 2), /class="draw-player winner"/);

        const conflicting = render({draw_size: 4, players, matches: [result(1, 1, 3), result(1, 1, 4)]}, [
            {round: 1, slot: 0, winner: '1', loser: '2', score: '64 62'},
            {round: 1, slot: 0, winner: '2', loser: '1', score: '64 62'},
        ]);
        const conflicts = conflicting.issues.filter(issue => issue.reason === 'Conflicting results for one match');
        assert.equal(conflicts.length, 2);
        assert.doesNotMatch(round(conflicting.html, 1), /ALFA, Ava|BETA, Bea|GAMMA, Gia|DELTA, Dina/);

        const valid = render({draw_size: 4, players: [players[0], players[2], players[3]], byes: [2],
            matches: [result(1, 1, 3, 'W/O')]});
        assert.equal(valid.issues.length, 0);
        assert.match(round(valid.html, 1), /ALFA, Ava.*GAMMA, Gia/);

        const retirement = render({draw_size: 4, players, matches: [result(1, 0, 1, '61 00')]});
        assert.equal(retirement.issues.length, 0);
        assert.match(round(retirement.html, 1), /ALFA, Ava/);

        const partial = {draw_size: 4, players, matches: [result(1, 0, 1, '62 31'), result(1, 1, 3, '63 20 DEF')]};
        assert.doesNotMatch(render(partial).html, /set-score won">6<\/span><span class="set-score">3</);
        vm.runInContext('archiveMode = true;', context);
        const saved = render(partial);
        assert.equal(saved.issues.length, 0);
        assert.match(saved.html, /set-score won">6<\/span><span class="set-score">3</);
        assert.match(saved.html, /Dina Delta<\/a><span class="stoppage"> \(def\.\)<\/span>/);
    """
    result = subprocess.run([shutil.which("node"), "-e", script], input=source, text=True, capture_output=True)
    assert result.returncode == 0, result.stderr


@pytest.mark.skipif(shutil.which("node") is None, reason="Node.js unavailable")
def test_itf_order_of_play_links_use_the_selected_edition(tmp_path):
    from html_generator import _itf_tournament_links

    lima = "w-itf-per-2026-003"
    mogi = "w-itf-bra-2026-018"
    lima_path = f"/en/tournament/w35-lima/per/2026/{lima}/"
    mogi_path = f"/en/tournament/w15-mogi-das-cruzes/bra/2026/{mogi}/"
    (tmp_path / "itf_calendar_cache.json").write_text(json.dumps({"items": [
        {"tournamentKey": lima.upper(), "tournamentLink": lima_path},
        {"tournamentKey": mogi.upper(), "tournamentLink": mogi_path},
    ]}), encoding="utf-8")
    links = _itf_tournament_links(tmp_path)
    script = r"""
        const assert = require('node:assert/strict');
        const vm = require('node:vm');
        const {source, links, lima, mogi} = JSON.parse(require('node:fs').readFileSync(0, 'utf8'));
        const ctx = vm.createContext({document: {getElementById: () => null}, setInterval() {}, lima, mogi,
            window: {WTARG_DATA: {itfTournamentLinks: links}},
            wtaTournamentEdition: key => key === 'limoges' ? '1072:2026' : undefined});
        vm.runInContext(source, ctx);
        const url = key => vm.runInContext(`drawOrderOfPlayUrl(${JSON.stringify(key)})`, ctx);
        assert.equal(url(lima), 'https://www.world.tennis' + links[lima] + 'order-of-play/');
        assert.equal(url(mogi), 'https://www.world.tennis' + links[mogi] + 'order-of-play/');
        assert.equal(url('limoges'), 'https://wtafiles.wtatennis.com/pdf/draws/2026/1072/OP.pdf');
        links[lima] = links[mogi];
        assert.equal(url(lima), '');
        links[lima] = '//example.com' + links[mogi];
        assert.equal(url(lima), '');
        assert.equal(url(''), '');
    """
    source = (PROJECT_ROOT / "web/js/tabs/draws.js").read_text(encoding="utf-8")
    data = json.dumps({"source": source, "links": links, "lima": lima, "mogi": mogi})
    result = subprocess.run([shutil.which("node"), "-e", script], input=data, text=True, capture_output=True)
    assert result.returncode == 0, result.stderr


@pytest.mark.skipif(shutil.which("node") is None, reason="Node.js unavailable")
def test_draws_use_canonical_player_names_without_changing_provider_results():
    source = _draw_scripts([{
        "player_key": "wta:333885", "wta_id": "333885", "display_name": "Ava Monet Sycamore", "country": "AUS",
    }])
    script = r"""
        const assert = require('node:assert/strict');
        const vm = require('node:vm');
        const source = require('node:fs').readFileSync(0, 'utf8');
        const key = 'https://www.wtatennis.com/tournaments/1072/limoges-125/2026/player-list';
        const ids = {wta: {101: 'Lucie Nguyen Tan', 102: 'Marie Hodžić', 103: 'Elsa Jacquemot'},
            itf: {800101: 'Ava Rodriguez', 800102: 'Valentina García Rojas'}};
        const aliases = {'AVALON WEST': 'Ava West'};
        const lookup = (source, id, label) => ids[source]?.[id] || aliases[label?.toUpperCase()] || '';
        const window = {WTARG_DATA: {schedule: {events: {[key]: {name: 'WTA 125 Limoges'}}}}};
        const context = vm.createContext({document: {getElementById: () => null}, window, setInterval() {},
            countryFlag: String, escapeHtml: String, entryWtnToNumber: () => null, _drawWtnVisible: false,
            findDisplayNameForIdentity: lookup, key, URLSearchParams});
        vm.runInContext(source + "\ndrawConnectors = () => {}; currentDrawTKey = key;", context);
        const label = vm.runInContext("wtaDrawTournamentName({key, name:'WTA 125 LIMOGES'})", context);
        assert.equal(label, 'WTA 125 Limoges');
        window.WTARG_DATA.schedule.events = {};
        const fallback = vm.runInContext("wtaDrawTournamentName({key, name:'WTA 125 LIMOGES'})", context);
        assert.equal(fallback, 'WTA 125 Limoges');

        const draw = {draw_size: 4, round_labels: ['Round 1', 'Round 2'], players: [
            {pos: 1, name: 'Nguyen Tan, L.', wta_id: '101'},
            {pos: 2, name: 'Hodzic, M.', wta_id: '102'},
            {pos: 3, name: 'Jacquemot, C.', wta_id: '103'},
            {pos: 4, name: 'Unknown, B.', wta_id: '104'},
        ], matches: [{round: 1, match_num: 0, winner_pos: 1, winner_name: 'Nguyen Tan, L.', score: '64 62'}]};
        Object.assign(context, {draw, bracket: {dataset: {}}});
        const {html, issues} = vm.runInContext(
            "currentDrawType='QS'; ({issues:renderBracket(draw, bracket), html:bracket.innerHTML});", context);
        assert.equal(issues.length, 0);
        assert.match(html, />1st Round</);
        assert.match(html, />2nd Round</);
        assert.match(html, /Lucie Nguyen Tan/);
        assert.match(html, /Marie Hodžić/);
        assert.match(html, /Elsa Jacquemot/);
        assert.match(html, /UNKNOWN, B\./);
        assert.equal(draw.players[0].name, 'Nguyen Tan, L.');
        assert.equal(draw.matches[0].winner_name, 'Nguyen Tan, L.');
        assert.match(vm.runInContext(
            "currentDrawType='MDS'; renderBracket(draw, bracket); bracket.innerHTML;", context), />Round of 4</);
        const wtaTeam = vm.runInContext(`renderPlayer({members: [
            {name: 'Jacquemot', id: '103'}, {name: 'Nguyen Tan, L.', id: '101'},
        ]}, false, false, false, true)`, context);
        assert.match(wtaTeam, /Elsa Jacquemot.*Lucie Nguyen Tan/);
        assert.match(wtaTeam, /player\/elsa-jacquemot-103\/.*player\/lucie-nguyen-tan-101\//);
        const itfTeam = vm.runInContext(`
            currentDrawTKey = 'w-itf-per-2026-003';
            renderPlayer({members: [
                {name: 'RODRIGUEZ, Ava', itf_id: '800101'}, {name: 'GARCIA ROJAS, Valentina', id: '800102'},
            ]}, false, false, false, true);`, context);
        assert.match(itfTeam, /Ava Rodriguez.*Valentina García Rojas/);
        assert.match(itfTeam, /player\/\?id=itf%3A800101.*player\/\?id=itf%3A800102/);
        assert.equal(vm.runInContext("formatDrawName({name: 'WEST, Avalon'})", context), 'Ava West');
        const legacyTeam = vm.runInContext("formatDrawName({name: 'WEST, Avalon / OTHER, Bea'})", context);
        assert.equal(legacyTeam, 'Ava West / OTHER, Bea');

        const archived = vm.runInContext(`
            archiveMode = true;
            const qualifying = decodeArchiveDraw([[0, 1, 2, null], [[[0, '64 62'], null]]], [
                [800728158, 'BOND-SCOTT, Kirra', 'AUS'],
                [800101, 'RODRIGUEZ, A.', 'ESP'],
                [800683771, 'SYCAMORE, Ava-Monet', 'AUS'],
            ], 'itf');
            renderBracket(qualifying, bracket);
            bracket.innerHTML;`, context);
        assert.match(archived, /id=itf%3A800728158[^>]*>Kirra Bond-Scott</);
        assert.match(archived, />Ava Rodriguez</);
        assert.match(archived, /player\/ava-monet-sycamore-333885\/">Ava Monet Sycamore</);
        assert.equal(vm.runInContext('qualifying.players[0].name', context), 'BOND-SCOTT, Kirra');
    """
    result = subprocess.run([shutil.which("node"), "-e", script], input=source, text=True, capture_output=True)
    assert result.returncode == 0, result.stderr


def test_deploy_builder_copies_static_assets_then_renders_site(tmp_path, monkeypatch):
    base_dir = tmp_path / "project"
    output_dir = base_dir / ".site"
    data_dir = base_dir / "data"
    (base_dir / "assets/vendor").mkdir(parents=True)
    data_dir.mkdir()
    (base_dir / "assets/vendor/library.js").write_text("vendor", encoding="utf-8")

    def fake_render(source_data_dir, site_root):
        assert source_data_dir == data_dir
        generated = site_root / "assets/js/app.js"
        generated.parent.mkdir(parents=True)
        generated.write_text("generated", encoding="utf-8")

    monkeypatch.setattr(build_deploy_site, "BASE_DIR", base_dir)
    monkeypatch.setattr(build_deploy_site, "DATA_DIR", data_dir)
    monkeypatch.setattr(build_deploy_site, "render_site_from_data", fake_render)
    monkeypatch.setattr(build_deploy_site, "COPY_ROOT_FILES", ())
    monkeypatch.setattr(build_deploy_site, "COPY_ROOT_DIRS", ("assets",))
    monkeypatch.setattr(build_deploy_site, "COPY_DATA_DIRS", ())

    build_deploy_site._build_site_contents(output_dir)

    assert (output_dir / "assets/vendor/library.js").read_text(encoding="utf-8") == "vendor"
    assert (output_dir / "assets/js/app.js").read_text(encoding="utf-8") == "generated"
