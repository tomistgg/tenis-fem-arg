import shutil
import subprocess
from pathlib import Path

import pytest

PROJECT_ROOT = Path(__file__).resolve().parents[1]
NODE = shutil.which("node")
pytestmark = pytest.mark.skipif(NODE is None, reason="Node.js unavailable")


def run_ranking_check(check):
    script = r"""
        const assert = require('node:assert/strict');
        const fs = require('node:fs');
        const vm = require('node:vm');
        const document = {addEventListener() {}, getElementById() {}};
        const context = vm.createContext({document, console, setInterval() {}});
        context.window = context;
        context.WTARG_DATA = {itfDrawSizes: [], wtaDrawSizes: [], pointsDistribution: [
            {Description: 'W50 (32M, 32Q)', R32: 1, R16: 6, QF: 11, SF: 20, F: 33, W: 50},
            {Description: 'W35 (32M, 64/48/32/24Q)', R32: 0, R16: 4, QF: 8, SF: 14, F: 23, W: 35},
            {Description: 'W15 (32M, 64/48/32/24Q)', R32: 0, R16: 1, QF: 3, SF: 5, F: 10, W: 15},
        ]};
        Object.assign(context, context.WTARG_DATA);
        for (const file of ['roadtogs.js', 'ranking-projections.js', 'draws.js']) {
            vm.runInContext(fs.readFileSync('web/js/tabs/' + file, 'utf8'), context);
        }
    """ + check
    completed = subprocess.run([NODE, "-e", script], cwd=PROJECT_ROOT, text=True, capture_output=True, timeout=20)
    assert completed.returncode == 0, completed.stderr


def test_official_correction_expirations_and_live_win_scenarios_share_the_ledger():
    run_ranking_check("""
        vm.runInContext(`
            const player = {key: 'wta:318480', name: 'Victoria Bosio', wtaIds: ['318480'],
                aliases: [], country: 'ARG'};
            const opponent = {key: 'opponent', name: 'Opponent', wtaIds: [], country: 'BRA'};
            const archive = {players: [player, opponent], events: [], matches: [], rankingDate: '2026-12-14'};
            function add(key, week, category, round, won = false) {
                const index = archive.events.length;
                const event = {key, id: key, type: 'ITF', category, start: week,
                    end: _rtgsShiftDays(week, 6), name: key, main: 32};
                archive.events.push(event);
                archive.matches.push([index, 'M', week, '1st Round', 0, 1, false]);
                if (round !== '1st Round') {
                    archive.matches.push([index, 'M', _rtgsShiftDays(week, 1), round,
                        won ? 0 : 1, won ? 1 : 0, false]);
                }
                return event;
            }
            add('expiring', '2025-12-15', 'W50', 'Semi-finals');
            for (let index = 0; index < 17; index++) {
                add('sf' + index, _rtgsShiftDays('2026-01-05', 7 * index), 'W50', 'Semi-finals');
            }
            add('Bolszewo', '2026-06-15', 'W35', 'Semi-finals');
            add('spare', '2026-07-06', 'W50', '2nd Round');
            add('delayed', '2026-12-14', 'W35', 'Semi-finals');
            const playing = add('This week', '2026-12-14', 'W50', '1st Round', true);
            archive.matches.at(-1)[2] = '2026-12-15';
            _rtgsPrepareArchive(archive);
            const input = {
                ids: new Map([['318480', player]]), names: new Map(),
                events: new Map(archive.events.map(event => [event.key, event])),
                tournaments: new Map([[playing.key, {country: 'PER', surface: 'Clay'}]]),
                players: new Map([[player.key, player]]), matches: new Map(),
                progress: new Map([[player.key, {player, event: playing, qualifying: false, number: 2,
                    rounds: 5, translateRound: number => ['1st Round', '2nd Round'][number - 1]}]])
            };
            const metadata = {highs: {'victoria bosio|ARG': 308},
                adjustments: {[player.key]: {Bolszewo: 0, expiring: 25, spare: 10}}};
            const official = [{n: player.name, c: 'ARG', r: 425, id: '318480', pts: 365}];
            const days = {week: '2026-12-14', today: '2026-12-16'};
            const project = (target, live, today = days.today) =>
                rankingBuildProjection(official, archive.rankingDate, target, {...days, today}, input, metadata, live);
            const opening = project('2026-12-21', true, '2026-12-14');
            const live = project('2026-12-21', true);
            const future = project('2026-12-28', false);
            globalThis.results = {opening, live, future};
        `, context);
        const {opening, live, future} = context.results;
        assert.equal(opening.rows[0].expired, -25);
        assert.equal(opening.rows[0].gain, -15);
        const row = live.rows[0];
        assert.equal(row.carried, 0);
        assert.equal(row.chr, 308);
        assert.equal(row.pts, 350);
        assert.equal(row.gain, -15);
        assert.equal(row.playing[0].name, 'This week');
        assert.equal(row.playing[0].round, 'R16');
        assert.equal(row.playing[0].country, 'PER');
        assert.equal(row.playing[0].surface, 'Clay');
        assert.equal(row.next, 351);
        assert.equal(row.max, 390);
        assert.equal(future.rows[0].expired, -25);
        assert.equal(future.rows[0].pts, 354);
    """)


def test_calendar_freezes_defer_publication_and_drops_without_a_published_draw():
    run_ranking_check("""
        for (const [level, startDate, endDate, first, frozen, resumes] of [
            ['Grand Slam', '2027-01-17', '2027-01-31', '2027-01-18', '2027-01-25', '2027-02-01'],
            ['WTA 1000', '2027-03-03', '2027-03-14', '2027-03-01', '2027-03-08', '2027-03-15'],
        ]) {
            context.WTARG_DATA.planner = {events: [{level, startDate, endDate, name: 'Australian Open'}]};
            const shift = context._rtgsShiftDays;
            for (const week of [first, frozen]) {
                const main = context.rankingProjectionDates(week, shift(week, 2));
                assert.equal(main.live, resumes);
                assert.deepEqual([...main.notices], [
                    `Next ranking update is ${resumes} because of a 2-week event that freezes the rankings.`,
                ]);
            }
            const qualifying = context.rankingProjectionDates(shift(first, -7), shift(first, -4));
            const qualifyingNotice = 'Points earned from Australian Open Qualifying are added ' +
                `when the Main Draw is over on the ranking of ${resumes}.`;
            assert.deepEqual([...qualifying.notices], level === 'Grand Slam' ? [qualifyingNotice] : []);
            assert.ok(!context.rankingProjectionDates(shift(first, -7), shift(first, -4)).future.includes(frozen));
            const oldPublication = shift(frozen, -364);
            const results = context.rankingResultDates([
                {key: 'simultaneous', end: shift(first, 6), category: 'W75', type: 'ITF'},
                {key: 'expiring', end: shift(oldPublication, -1), category: 'W75', type: 'ITF'},
            ]);
            assert.equal(results.get('simultaneous').publish, resumes);
            assert.equal(results.get('expiring').drop, resumes);
        }
        context.WTARG_DATA.planner = {events: [
            {level: 'WTA 1000', startDate: '2027-02-08', endDate: '2027-02-14'},
        ]};
        assert.equal(context.rankingProjectionDates('2027-02-08', '2027-02-10').live, '2027-02-15');
    """)


def test_live_scenarios_follow_the_result_publication_week():
    run_ranking_check("""
        const player = {key: 'wta:1', name: 'Test Player', country: 'ARG', wtaIds: ['1']};
        const official = [{n: player.name, c: player.country, r: 1, id: '1', pts: 100}];
        const slam = {key: 'slam', id: '901', name: 'Australian Open', type: 'GS', category: 'GS',
            start: '2027-01-17', end: '2027-01-31', week: '2027-01-18'};
        context.WTARG_DATA.planner = {events: [{name: slam.name, level: 'Grand Slam',
            startDate: slam.start, endDate: slam.end}]};
        context._rtgsPrepareArchive({players: [player], events: [slam], matches: []});
        function rowAt(week, category, includeSlamQualifying = false) {
            const shift = context._rtgsShiftDays;
            const days = context.rankingProjectionDates(week, shift(week, 2));
            const event = {key: category, id: category, name: category, type: 'ITF', category,
                week, start: week, end: shift(week, 6), main: 32};
            const input = {
                ids: new Map([['1', player]]), names: new Map(), players: new Map([[player.key, player]]),
                events: new Map([[event.key, event], [slam.key, slam]]), tournaments: new Map(), matches: new Map(),
                progress: new Map([[event.key, {player, event, qualifying: false, number: 1,
                    rounds: 5, translateRound: () => '1st Round'}]]),
            };
            if (includeSlamQualifying) input.progress.set(slam.key, {
                player, event: slam, qualifying: true, number: 1, translateRound: () => 'QR1',
            });
            return context.rankingBuildProjection(official, week, days.live, days, input,
                {highs: {}, adjustments: {}}, true).rows[0];
        }
        for (const [category, next, max] of [['W15', 101, 115], ['W35', 104, 135]]) {
            for (const week of ['2027-01-04', '2027-01-11', '2027-01-25']) {
                const row = rowAt(week, category);
                assert.equal(row.playing[0].name, category);
                assert.deepEqual([row.next, row.max], [null, null]);
            }
            const first = rowAt('2027-01-18', category);
            assert.deepEqual([first.next, first.max], [next, max]);
        }
        const beforeSlam = rowAt('2027-01-11', 'W50');
        assert.deepEqual([beforeSlam.next, beforeSlam.max], [106, 150]);
        const qualifier = rowAt('2027-01-11', 'W50', true);
        assert.deepEqual([qualifier.next, qualifier.max], [null, null]);
        assert.equal(qualifier.gain, 0);
        assert.deepEqual([...qualifier.playing.map(event => event.round)], ['R32', 'QR1']);
    """)


def test_gain_applies_itf_and_slam_delays_to_earned_and_expiring_points():
    run_ranking_check("""
        vm.runInContext(`
            const player = {key: 'wta:1', name: 'Test Player', country: 'ARG', wtaIds: ['1']};
            const rival = {key: 'wta:2', name: 'Test Rival', country: 'FRA', wtaIds: ['2']};
            const events = [], matches = [];
            pointsDistribution.push({Description: 'Grand Slam', QR1: 2, QR2: 20, QR3: 30});
            function add(key, category, start, end, results) {
                const index = events.length;
                events.push({key, category, id: key, name: key, start, end,
                    type: category === 'GS' ? 'GS' : 'ITF', main: category === 'GS' ? 128 : 32});
                for (const [draw, date, round, won] of results) {
                    matches.push([index, draw, date, round, won ? 0 : 1, won ? 1 : 0, false]);
                }
            }
            add('Old W15', 'W15', '2026-01-19', '2026-01-25', [['M', '2026-01-25', 'Final', true]]);
            add('Old W35', 'W35', '2026-01-12', '2026-01-18', [['M', '2026-01-18', 'Final', true]]);
            add('2026 Slam', 'GS', '2026-01-18', '2026-02-01', [
                ['Q', '2026-01-12', 'QR1', true], ['Q', '2026-01-13', 'QR2', false],
            ]);
            add('New W15', 'W15', '2027-01-11', '2027-01-17', [['M', '2027-01-16', 'Final', true]]);
            add('New W35', 'W35', '2027-01-11', '2027-01-17', [
                ['M', '2027-01-15', 'Semi-finals', true], ['M', '2027-01-17', 'Final', false],
            ]);
            add('2027 Slam', 'GS', '2027-01-17', '2027-01-31', [
                ['Q', '2027-01-12', 'QR1', true], ['Q', '2027-01-13', 'QR2', false],
            ]);
            WTARG_DATA.planner = {events: [{name: '2027 Slam', level: 'Grand Slam',
                startDate: '2027-01-17', endDate: '2027-01-31'}]};
            _rtgsPrepareArchive({players: [player, rival], events, matches});
            const input = {players: new Map([[player.key, player]]), ids: new Map([['1', player]]), names: new Map(),
                events: new Map(events.map(event => [event.key, event])), progress: new Map(), matches: new Map()};
            const official = [{n: player.name, c: player.country, id: '1', r: 1, pts: 200},
                {n: 'Idle Player', c: 'ARG', id: '3', r: 2, pts: 100}];
            const metadata = {highs: {}, adjustments: {}};
            function score(officialDate, today) {
                const days = rankingProjectionDates(officialDate, today);
                const {rows: [row, idle]} = rankingBuildProjection(official, officialDate, days.live, days,
                    input, metadata, true);
                return [days.live, row.gain, row.expired, row.pts, idle.gain];
            }
            globalThis.scores = [score('2027-01-11', '2027-01-17'), score('2027-01-18', '2027-01-19'),
                score('2027-01-18', '2027-01-27')];
        `, context);
        assert.deepEqual(Array.from(context.scores, score => Array.from(score)), [
            ['2027-01-18', 0, 0, 200, null],
            ['2027-02-01', -12, -70, 188, null],
            ['2027-02-01', -12, -70, 188, null],
        ]);
    """)


def test_playing_badges_follow_remaining_singles_players():
    run_ranking_check("""
        const tournament = 'https://www.wtatennis.com/tournaments/1072/limoges/2026/player-list';
        const week = '2026-12-14';
        const today = '2026-12-18';
        const players = ['Player One', 'Player Two', 'Player Three', 'Player Four', 'Doubles Only']
            .map((name, index) => {
                const id = String(index + 1);
                return {key: `wta:${id}`, name, country: 'FRA', wtaIds: [id]};
            });
        const official = players.map(({name, country, wtaIds}, index) =>
            ({n: name, c: country, id: wtaIds[0], r: index + 1, pts: 100}));
        const slot = ({name, country, wtaIds}, index) => ({pos: index + 1, name, country, wta_id: wtaIds[0]});
        const singles = {draw_size: 4, players: players.slice(0, 4).map(slot)};
        context._rtgsPrepareArchive({players, events: [], matches: []});
        context.readLiveDrawCatalogue = async source => source === 'wta' ? [{key: tournament,
            name: 'Limoges', level: 'WTA 125', start_date: week, end_date: '2026-12-20', types: ['MDS', 'MDD']}] : [];
        context.readSharedWtaSnapshot = async () => null;
        const matches = [
            {node: 2, winner: '1', loser: '2', score: '64 64'},
            {node: 3, winner: '3', loser: '4', score: '63 62'},
        ];
        context.readLiveDrawResults = async (key, type) => {
            assert.equal(key, tournament);
            assert.equal(type, 'MDS');
            return {draw: singles, matches};
        };

        async function badges() {
            const input = await context.rankingLoadProjectionInputs(week, today);
            const days = context.rankingProjectionDates(week, today);
            const {rows} = context.rankingBuildProjection(official, week, days.live, days, input,
                {highs: {}, adjustments: {}}, true);
            assert.equal(rows.length, players.length);
            return [...rows].filter(row => row.playing.length).map(row => row.n).sort();
        }

        (async () => {
            assert.deepEqual(await badges(), ['Player One', 'Player Three']);
            matches.push({node: 1, winner: '1', loser: '3', score: '76(4) 62'});
            assert.deepEqual(await badges(), []);
        })().catch(error => { console.error(error); process.exitCode = 1; });
    """)


def test_wta_main_draw_without_entry_codes_uses_completed_qualifying_wins():
    run_ranking_check("""
        const key = 'https://www.wtatennis.com/tournaments/1072/limoges/2026/player-list';
        const week = '2026-12-14';
        const today = '2026-12-18';
        const players = Array.from({length: 10}, (_, index) => {
            const id = String(index + 1);
            return {key: `wta:${id}`, name: `Player ${id}`, country: 'FRA', wtaIds: [id]};
        });
        const official = players.map(({name, country, wtaIds}, index) =>
            ({n: name, c: country, id: wtaIds[0], r: index + 1, pts: 100}));
        context.WTARG_DATA.pointsDistribution.push({Description: 'WTA 125 (32M, 16Q)',
            R32: 1, R16: 15, QF: 27, SF: 49, F: 81, W: 125, QR1: 1, QR2: 4, QLFR: 6});
        context._rtgsPrepareArchive({players, events: [], matches: []});
        const draw = (size, ids) => ({draw_size: size, players: ids.map((id, index) =>
            ({pos: index + 1, name: players[id - 1].name, wta_id: String(id), entry: ''}))});
        const main = draw(32, [1, 7, 5, 9, 3, 2]);
        main.players[4].entry = 'LL';
        const qualifying = draw(16, [1, 2, 3, 4, 5, 6, 7, 8, 9, 10]);
        const scored = ([node, winner, loser]) =>
            ({node, winner: String(winner), loser: String(loser), score: '64 64'});
        context.readLiveDrawCatalogue = async source => source === 'wta' ? [{key, name: 'Limoges',
            level: 'WTA 125', start_date: week, end_date: '2026-12-20', types: ['MDS', 'QS']}] : [];
        context.readSharedWtaSnapshot = async () => null;
        context.readLiveDrawResults = async (_, type) => type === 'MDS'
            ? {draw: main, matches: [[16, 1, 7], [17, 9, 5], [18, 2, 3], [8, 1, 9]].map(scored)}
            : {draw: qualifying, matches: [[8, 1, 2], [9, 3, 4], [10, 5, 6], [11, 7, 8],
                [12, 9, 10], [4, 1, 3], [5, 5, 7]].map(scored)};

        (async () => {
            const input = await context.rankingLoadProjectionInputs(week, today);
            const days = context.rankingProjectionDates(week, today);
            const {rows} = context.rankingBuildProjection(official, week, days.live, days, input,
                {highs: {}, adjustments: {}}, true);
            const standings = Object.fromEntries(rows.map(row => [row.n, [row.pts, row.next, row.max]]));
            assert.deepEqual(standings['Player 1'], [133, 155, 231]);
            assert.deepEqual(standings['Player 5'], [106, null, null]);
            assert.equal(rows.find(row => row.n === 'Player 1').playing[0].round, 'QF');
            assert.equal(rows.find(row => row.n === 'Player 5').playing.length, 0);
            assert.equal(standings['Player 7'][0], 101);
            assert.equal(standings['Player 9'][0], 115);
            assert.equal(standings['Player 3'][0], 104);
        })().catch(error => { console.error(error); process.exitCode = 1; });
    """)


def test_next_week_draws_are_visible_before_their_points_count():
    run_ranking_check("""
        const key = 'https://www.wtatennis.com/tournaments/800/brisbane/2027/player-list';
        const players = ['Main', 'Qualifier', 'Eliminated'].map((name, i) => ({
            name, country: 'AUS', key: 'wta:' + (i + 1), wtaIds: [String(i + 1)]
        }));
        const official = players.map((player, i) =>
            ({n: player.name, c: player.country, id: player.wtaIds[0], r: i + 1, pts: 100}));
        context.pointsDistribution.push({Description: 'WTA 500 (48M, 24Q)', R64: 1, R32: 32, W: 500,
            QR1: 1, QR2: 13, QLFR: 25});
        context._rtgsPrepareArchive({players, events: [], matches: []});
        context.readSharedWtaSnapshot = async () => null;
        context.readLiveDrawCatalogue = async source => source === 'wta' ? [{key, name: 'Brisbane',
            start_date: '2027-01-03', end_date: '2027-01-10', country: 'AUS', level: 'WTA 500',
            types: ['MDS', 'QS']}] : [];
        const slots = roster => roster.map((player, i) => ({pos: i + 1, name: player.name,
            wta_id: player.wtaIds[0], country: player.country}));
        context.readLiveDrawResults = async (_, type) => type === 'MDS'
            ? {draw: {draw_size: 64, players: slots(players.slice(0, 1))}, matches: []}
            : {draw: {draw_size: 32, players: slots(players.slice(1))},
                matches: [{node: 16, winner: '2', loser: '3', score: '6-4 6-4'}]};
        async function project(week, today) {
            const days = context.rankingProjectionDates(week, today);
            const input = await context.rankingLoadProjectionInputs(week, today);
            const {rows} = context.rankingBuildProjection(official, week, days.live, days, input,
                {highs: {}, adjustments: {}}, true);
            return rows.sort((a, b) => a.id - b.id);
        }
        (async () => {
            for (const today of ['2027-01-01', '2027-01-03', '2027-01-04']) {
                const rows = await project('2026-12-28', today);
                assert.deepEqual(Array.from(rows, r => r.playing[0]?.round), ['R64', 'QR2', undefined]);
                for (const row of rows) {
                    assert.deepEqual([row.pts, row.gain, row.next, row.max], [100, null, null, null]);
                }
            }
            const [main, qualifier, eliminated] = await project('2027-01-04', '2027-01-04');
            assert.deepEqual([main.pts, main.gain, main.next, main.max], [100, 0, 132, 600]);
            assert.ok(qualifier.pts > 100 && qualifier.next > qualifier.pts && qualifier.max > qualifier.next);
            assert.equal(eliminated.playing.length, 0);
            assert.equal(eliminated.pts, 101);
        })().catch(error => { console.error(error); process.exitCode = 1; });
    """)


def test_united_cup_replaces_the_prior_edition_and_scores_group_and_knockout_wins_once():
    run_ranking_check("""
        const week = '2026-12-28', today = '2027-01-01';
        const players = ['SUI', 'POL', 'GER'].map((country, i) => ({
            name: country, country, key: 'wta:' + (i + 1), wtaIds: [String(i + 1)], aliases: []
        }));
        const old = {key: 'wta:2084:2026:2026-01-02', id: '2084', type: 'WTA', name: 'United Cup',
            start: '2026-01-02', end: '2026-01-11', category: 'WTA 500'};
        context.pointsDistribution.push({Description: 'United Cup', '0W': 1, '1W_RR': 32, '1W_KO': 60,
            '2W_RR': 90, '2W_KO': 108, '3W': 150, '4W': 325, '5W': 500});
        context._rtgsPrepareArchive({players, events: [old],
            matches: [[0, 'M', old.start, 'Round Robin', 0, 2, false]]});
        const row = {_eventStartDate: today, _eventEndDate: '2027-01-10', MATCH_TYPE: 'WTA', TOURNAMENT_ID: '2084',
            DRAW: 'M', ROUND: 'Round Robin', DATE: today, SCORE: '7-5 6-1', _matchId: 'UC-RR-POL-SUI',
            _winnerId: '2', _loserId: '1'};
        context._rtgsUpdateUnitedCup([row]);
        context._rtgsUpdateUnitedCup([{...row}]);
        assert.equal(players[1].matches.length, 1);
        assert.equal(context.computeBest18('wta:1', week), 32);
        assert.equal(context.computeBest18('wta:2', '2027-01-04'), 0);
        const event = {key: 'https://www.wtatennis.com/tournaments/2084/united-cup/2027/player-list',
            name: 'United Cup', level: 'WTA 500', country: 'AUS', start_date: today, end_date: row._eventEndDate,
            grouped: true, types: ['MDS']};
        context.readSharedWtaSnapshot = async () => null;
        context.readLiveDrawCatalogue = async source => source === 'wta' ? [event] : [];
        context.readLiveDrawResults = async () => ({draw: {
            players: players.map(p => ({pos: p.wtaIds[0], wta_id: p.wtaIds[0], name: p.name, country: p.country})),
            extra: [['Group E', '2', '1', row.SCORE, false, today],
                ['Group E', '2', '3', '', false, '2027-01-02'], ['Group E', '1', '3', '', false, '2027-01-03']]
        }});
        (async () => {
            const input = await context.rankingLoadProjectionInputs(week, today);
            const official = [{n: 'SUI', c: 'SUI', id: '1', r: 1, pts: 132},
                {n: 'POL', c: 'POL', id: '2', r: 2, pts: 100}];
            const project = (date, today) => {
                const days = context.rankingProjectionDates(date, today);
                const {rows} = context.rankingBuildProjection(official, date, days.live, days, input,
                    {highs: {}, adjustments: {}}, true);
                return id => rows.find(p => p.id === id);
            };
            assert.equal(input.events.get('wta:2084:2027').week, '2027-01-04');
            for (const day of [today, '2027-01-04']) {
                const pending = project(week, day);
                assert.equal(pending('1').expired, -32);
                for (const id of ['1', '2']) {
                    const result = pending(id);
                    assert.equal(result.playing[0].name, 'United Cup');
                    assert.deepEqual([result.pts, result.gain, result.next, result.max], [100, null, null, null]);
                }
            }
            official[0].pts = 100;
            const monday = project('2027-01-04', '2027-01-04');
            assert.deepEqual([monday('1').pts, monday('1').gain, monday('1').next], [101, 1, 132]);
            assert.deepEqual([monday('2').pts, monday('2').gain, monday('2').next, monday('2').max],
                [132, 32, 190, 600]);
            const quarter = {...row, ROUND: 'Quarter-finals', _matchId: 'UC-Q-POL-SUI', DATE: '2027-01-07'};
            context._rtgsUpdateUnitedCup([row, quarter]);
            assert.equal(context.computeBest18('wta:2', '2027-01-11'), 108);
            const correction = {...quarter, _winnerId: '1', _loserId: '2'};
            context._rtgsUpdateUnitedCup([row, correction]);
            assert.equal(context.computeBest18('wta:2', '2027-01-11'), 32);
            assert.equal(context.computeBest18('wta:1', '2027-01-11'), 60);
        })().catch(error => { console.error(error); process.exitCode = 1; });
    """)


def test_non_arg_itf_singles_supply_live_points_and_max_for_existing_ranking_rows():
    run_ranking_check("""
        const key = 'w-itf-fra-2026-001';
        const week = '2026-12-14';
        const today = '2026-12-18';
        const official = [{n: 'Anne Exemple', c: 'FRA', id: '90', r: 1, pts: 100}];
        context._rtgsPrepareArchive({players: [], events: [], matches: []});
        context.getDisplayNameForIdentity = (source, id, name) => name;
        context.readSharedWtaSnapshot = async () => null;
        context.readLiveDrawCatalogue = async (source, options) => {
            if (source !== 'itf') return [];
            assert.equal(options.forRankings, true);
            return [{key, name: 'W50 Example', level: 'W50', country: 'FRA', start_date: week,
                end_date: '2026-12-20', types: ['MDS']}];
        };
        context.readLiveDrawResults = async (tournament, type, hasLiveWtaDraw, options) => {
            assert.equal(tournament, key);
            assert.equal(type, 'MDS');
            assert.equal(options.forRankings, true);
            return {draw: {draw_size: 32, players: [
                {pos: 1, name: 'Exemple, Anne', country: 'FRA', itf_id: '800001'},
                {pos: 2, name: 'Other, Maria', country: 'ITA', itf_id: '800002'},
            ]}, matches: [{round: 1, slot: 0, winner: '800001', loser: '800002', score: '64 64'}]};
        };
        (async () => {
            const input = await context.rankingLoadProjectionInputs(week, today);
            const days = context.rankingProjectionDates(week, today);
            const {rows} = context.rankingBuildProjection(official, week, days.live, days, input,
                {highs: {}, adjustments: {}}, true);
            assert.equal(rows.length, 1);
            const [row] = rows;
            assert.equal(row.playing[0].name, 'W50 Example');
            assert.equal(row.pts, 106);
            assert.equal(row.gain, 6);
            assert.equal(row.max, 150);
        })().catch(error => { console.error(error); process.exitCode = 1; });
    """)
