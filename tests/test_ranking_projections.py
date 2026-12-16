import shutil
import subprocess
from pathlib import Path

import pytest

PROJECT_ROOT = Path(__file__).resolve().parents[1]
NODE = shutil.which("node")


@pytest.mark.skipif(NODE is None, reason="Node.js unavailable")
def test_official_correction_expirations_and_live_win_scenarios_share_the_ledger():
    script = r"""
        const assert = require('node:assert/strict');
        const fs = require('node:fs');
        const vm = require('node:vm');
        const context = vm.createContext({document: {addEventListener() {}}, console});
        context.window = context;
        context.WTARG_DATA = {itfDrawSizes: [], wtaDrawSizes: [], pointsDistribution: [
            {Description: 'W50 (32M, 32Q)', R32: 1, R16: 6, QF: 11, SF: 20, F: 33, W: 50},
            {Description: 'W35 (32M, 64/48/32/24Q)', R32: 0, R16: 4, QF: 8, SF: 14, F: 23, W: 35},
        ]};
        Object.assign(context, context.WTARG_DATA);
        for (const file of ['roadtogs.js', 'ranking-projections.js']) {
            vm.runInContext(fs.readFileSync('web/js/tabs/' + file, 'utf8'), context);
        }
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
            for (let index = 0; index < 16; index++) {
                add('sf' + index, _rtgsShiftDays('2026-01-05', 7 * index), 'W50', 'Semi-finals');
            }
            add('Bolszewo', '2026-06-15', 'W35', 'Semi-finals');
            add('spare', '2026-07-06', 'W50', '2nd Round');
            add('delayed', '2026-12-14', 'W35', 'Semi-finals');
            const playing = add('This week', '2026-12-14', 'W50', '1st Round', true);
            _rtgsPrepareArchive(archive);
            const input = {
                ids: new Map([['318480', player]]), names: new Map(),
                events: new Map(archive.events.map(event => [event.key, event])),
                tournaments: new Map([[playing.key, {country: 'PER', surface: 'Clay'}]]),
                players: new Map([[player.key, player]]), matches: new Map(),
                progress: new Map([[player.key, {player, event: playing, qualifying: false, number: 2,
                    translateRound: number => ['1st Round', '2nd Round'][number - 1]}]])
            };
            const metadata = {highs: {'victoria bosio|ARG': 308}, adjustments: {[player.key]: {Bolszewo: 0}}};
            const official = [{n: player.name, c: 'ARG', r: 425, id: '318480', pts: 346}];
            const days = {week: '2026-12-14', today: '2026-12-16'};
            const project = (target, live) =>
                rankingBuildProjection(official, archive.rankingDate, target, days, input, metadata, live);
            const live = project('2026-12-21', true);
            const future = project('2026-12-28', false);
            globalThis.results = {live, future};
        `, context);
        const {live, future} = context.results;
        const row = live.rows[0];
        assert.equal(row.carried, 0);
        assert.equal(row.chr, 308);
        assert.equal(row.pts, 332);
        assert.equal(row.playing[0].name, 'This week');
        assert.equal(row.playing[0].country, 'PER');
        assert.equal(row.playing[0].surface, 'Clay');
        assert.equal(row.next, 337);
        assert.equal(row.max, 376);
        assert.equal(future.rows[0].expired, -20);
        assert.equal(future.rows[0].pts, 340);
    """
    completed = subprocess.run([NODE, "-e", script], cwd=PROJECT_ROOT, text=True, capture_output=True, timeout=20)
    assert completed.returncode == 0, completed.stderr
