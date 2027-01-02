import json
import shutil
import subprocess
from pathlib import Path

import pytest

from html_generator import _script_safe_json

PROJECT_DIR = Path(__file__).resolve().parents[1]


@pytest.mark.skipif(shutil.which("node") is None, reason="Node.js unavailable")
def test_all_site_routes_and_filter_visits_are_accepted_by_analytics_receiver():
    script = r"""
        const fs = require('fs');
        const vm = require('vm');
        const assert = require('assert/strict');
        const input = JSON.parse(fs.readFileSync(0, 'utf8'));
        const receiver = vm.createContext({Utilities: {formatDate: () => '2026-10-19'}});
        vm.runInContext(input.receiver, receiver);
        function accepted(event) {
            receiver.event = event;
            return vm.runInContext('normalizeAggregateEvent_(event)', receiver);
        }
        function browser(path, navigator = {}, respond = () => ({ok: true})) {
            const events = [], listeners = {};
            const sierra = {player_key: 'wta:329081', wta_id: '329081', display_name: 'Solana Sierra'};
            const context = {URL, URLSearchParams, Intl, console, location: new URL(path, 'https://wtarg.com/'),
                playerMapping: [sierra], normalizeSearchText: value => String(value).toLowerCase(),
                navigator: {userAgent: 'Mozilla/5.0', ...navigator},
                document: {querySelectorAll: () => []},
                setTimeout: () => 1, clearTimeout() {},
                addEventListener: (name, callback) => { listeners[name] = callback; },
                fetch: (url, options) => {
                    if (options.method === 'POST') {
                        const event = JSON.parse(options.body);
                        assert.deepEqual(Object.keys(event).sort(), ['content_id', 'country', 'page_type']);
                        const normalized = accepted(event);
                        events.push(event);
                        return Promise.resolve({json: () => respond(event, normalized)});
                    }
                    return Promise.resolve({ok: true, json: () => Promise.resolve({country: 'AR'})});
                }};
            context.history = {
                pushState: (_, __, path) => { context.location = new URL(path, context.location.href); },
                replaceState: (_, __, path) => { context.location = new URL(path, context.location.href); }
            };
            context.window = context;
            vm.runInNewContext(input.links, context);
            vm.runInNewContext(input.browser, context);
            return {context, events, listeners};
        }
        const flush = () => new Promise(resolve => setImmediate(resolve));
        (async () => {
            const tabs = [...input.app.match(/const URL_STATE_TABS = new Set\(\[([\s\S]*?)\]\)/)[1]
                .matchAll(/'([^']+)'/g)].map(match => match[1]);
            for (const tab of tabs) {
                for (const path of [tab === 'home' ? '/' : '/' + tab + '/',
                    '/app.html#' + tab, '/index.html#' + tab, '/' + tab + '/index.html']) {
                    const page = browser(path);
                    await flush();
                    assert.equal(page.events.length, 1, path);
                    const expected = ['upcoming', 'planner'].includes(tab) ? 'calendar' : tab;
                    assert.equal(page.events[0].page_type, expected, path);
                }
            }
            for (const [path, expected] of [
                ['/entrylists/?t=curitiba&prio=1&view=withdrawals&wtn',
                    't=curitiba&prio=1&view=withdrawals&wtn=1'],
                ['/draws/?t=curitiba&type=QS&round=2&wtn', 'view=current&t=curitiba&type=qs&round=2&wtn=1'],
                ['/draws/?t=w-itf-per-2026-003&type=OP', 'view=current&t=w-itf-per-2026-003&type=op'],
                ['/calendar/?level=w35&changes=0', 'view=calendar&level=w35&changes=0'],
                ['/calendar/?view=schedule&scope=all&page=2', 'view=schedule&scope=all&page=2'],
                ['/upcoming/?scope=all', 'view=schedule&scope=all'],
                ['/tournaments/?t=curitiba&type=QS&round=2&wtn', 'view=current&t=curitiba&type=qs&round=2&wtn=1'],
                ['/tournaments/?archive=list&year=2026&level=wta-500&sort=weakest&q=private%40example.com',
                    'view=archive&archive=list&year=2026&level=wta-500&sort=weakest'],
                ['/tournaments/?archive=wta-2026-2084&type=MDS', 'view=archive&archive=wta-2026-2084&type=mds'],
                ['/tournaments/?archive=w-itf-nzl-2024-001&type=QS&year=2024',
                    'view=archive&archive=w-itf-nzl-2024-001&type=qs&year=2024'],
                ['/fedbcup/?view=records', 'view=records'],
                ['/fedbcup/?surface=clay&captain=mercedes-paz', 'captain=mercedes-paz&surface=clay'],
                ['/rankings/?mode=old&date=2026-11-16', 'mode=old&date=2026-11-16'],
                ['/player/solana-sierra-329081/?view=points&cutoff=ao-md',
                    'player=solana-sierra&id=wta:329081&view=points&cutoff=ao-md'],
                ['/player/?id=all&view=firsts&metric=proWin',
                    'player=all-argentine-players&id=all&view=firsts&metric=prowin'],
                ['/calendar/?view=planner&player=solana-sierra&starting=2026-10-26&ending=2026-11-09'
                    + '&schedule=wta%3A111%3A2026&results=wta%3A111%3A2026~R32~MAIN',
                    'view=planner&player=solana-sierra&starting=2026-10-26&ending=2026-11-09'
                    + '&schedule=wta:111:2026&results=wta:111:2026~r32~main']
            ]) {
                const page = browser(path);
                await flush();
                assert.equal(page.events[0].content_id, expected, path);
            }
            const draw = browser('/tournaments/?t=w-itf-per-2026-003&type=MDS');
            await flush();
            draw.context.history.replaceState(null, '', '/tournaments/?t=w-itf-per-2026-003&type=OP');
            draw.context.trackVisit();
            await flush();
            assert.deepEqual(draw.events.map(event => [event.page_type, event.content_id]), [
                ['tournaments', 'view=current&t=w-itf-per-2026-003&type=mds'],
                ['tournaments', 'view=current&t=w-itf-per-2026-003&type=op']
            ]);
            const cached = accepted({country: 'Argentina', page_type: 'planner', content_id: 'player=solana-sierra'});
            assert.equal(cached.pageType, 'calendar');
            assert.equal(cached.contentId, 'view=planner&player=solana-sierra');
            const oldDraw = accepted({country: 'Argentina', page_type: 'draws', content_id: 't=curitiba&type=mds'});
            assert.equal(oldDraw.pageType, 'tournaments');
            assert.equal(oldDraw.contentId, 'view=current&t=curitiba&type=mds');
            const archivePath = '/tournaments/?archive=w-itf-nzl-2024-001&type=QS&year=2024';
            const stored = [];
            const older = browser(archivePath, {}, (event, normalized) => {
                if (event.page_type === 'tournaments') return {ok: false, error: 'Invalid analytics page_type'};
                stored.push(normalized);
                return {ok: true};
            });
            const lostResponse = browser(archivePath, {}, () => Promise.reject(new Error('Network error')));
            await flush();
            assert.deepEqual(older.events.map(event => event.page_type), ['tournaments', 'draws']);
            assert.equal(stored.length, 1);
            assert.equal(stored[0].pageType, 'tournaments');
            assert.equal(stored[0].contentId, 'view=archive&archive=w-itf-nzl-2024-001&type=qs&year=2024');
            assert.equal(lostResponse.events.length, 1);
            assert.throws(() => accepted({
                country: 'Argentina', page_type: 'draws', content_id: 'archive=list&q=name'
            }));
            const legacyPoints = accepted({country: 'Argentina', page_type: 'roadtogs', content_id: 'solana-sierra'});
            assert.equal(legacyPoints.pageType, 'player');
            assert.equal(legacyPoints.contentId, 'player=solana-sierra&view=points');
            const oldHistory = accepted({country: 'Argentina', page_type: 'history', content_id: 'year=2026'});
            assert.equal(oldHistory.pageType, 'player');
            assert.equal(oldHistory.contentId, 'player=all-argentine-players&id=all&view=history&year=2026');
            const page = browser('/calendar/');
            await flush();
            page.context.history.pushState(null, '', '/calendar/?view=planner&player=solana-sierra');
            page.context.trackVisit(); // App and history hooks must not double-count.
            await flush();
            page.context.history.replaceState(null, '',
                '/calendar/?view=planner&player=solana-sierra&ending=2026-11-09');
            await flush();
            page.context.location = new URL('https://wtarg.com/calendar/');
            page.listeners.popstate();
            await flush();
            page.context.location.hash = '#player';
            page.listeners.hashchange();
            await flush();
            assert.deepEqual(page.events.map(event => [event.page_type, event.content_id]), [
                ['calendar', 'view=calendar'], ['calendar', 'view=planner&player=solana-sierra'],
                ['calendar', 'view=planner&player=solana-sierra&ending=2026-11-09'],
                ['calendar', 'view=calendar'], ['player', 'view=select']
            ]);
            const profile = browser('/player/?id=wta%3A329081');
            profile.context.history.replaceState(null, '', '/player/solana-sierra-329081/');
            profile.context.history.replaceState(null, '', '/player/solana-sierra-329081/?view=points');
            await flush();
            assert.deepEqual(profile.events.map(event => event.content_id), [
                'player=solana-sierra&id=wta:329081&view=history', 'player=solana-sierra&id=wta:329081&view=points'
            ]);
            const legacy = browser('/app.html?id=wta%3A329081&name=private%40example.com&dob=2004-06-17#player');
            const group = browser('/player/?id=all&view=firsts');
            const unknown = browser('/player/?id=private%40example.com&name=private%40example.com');
            await flush();
            assert.equal(legacy.events[0].content_id, 'player=solana-sierra&id=wta:329081&view=history');
            assert.equal(group.events[0].content_id, 'player=all-argentine-players&id=all&view=firsts');
            assert.equal(unknown.events[0].content_id, 'view=select');
            const privatePage = browser('/rankings/?scope=arg&email=secret%40example.com');
            await flush();
            assert.equal(privatePage.events[0].content_id, 'scope=arg');
            privatePage.context.history.replaceState(null, '', '/rankings/?scope=arg&ignored=other');
            await flush();
            assert.equal(privatePage.events.length, 2); // Distinct URLs still count without sending unknown fields.
            assert.equal(privatePage.events[1].content_id, 'scope=arg');
            for (const navigator of [{globalPrivacyControl: true}, {doNotTrack: '1'}, {webdriver: true}]) {
                const excluded = browser('/player/', navigator);
                await flush();
                assert.equal(excluded.events.length, 0);
            }
            assert.throws(() => accepted({country: 'Argentina', page_type: 'unknown', content_id: ''}));
            assert.throws(() => accepted({country: 'Argentina', page_type: 'planner',
                content_id: 'schedule=https://example.com'}));
        })().catch(error => { console.error(error); process.exitCode = 1; });
    """
    payload = {
        "browser": (PROJECT_DIR / "assets/anonymous-analytics.js").read_text(encoding="utf-8"),
        "links": (PROJECT_DIR / "web/js/player-links.js").read_text(encoding="utf-8"),
        "receiver": (PROJECT_DIR / "google_apps_script_visit_tracker.gs").read_text(encoding="utf-8"),
        "app": (PROJECT_DIR / "web/js/app.js").read_text(encoding="utf-8"),
    }
    result = subprocess.run(
        [shutil.which("node"), "-e", script], input=json.dumps(payload), text=True, capture_output=True, timeout=20
    )
    assert result.returncode == 0, result.stderr


@pytest.mark.skipif(shutil.which("node") is None, reason="Node.js unavailable")
def test_visit_receiver_opens_bound_spreadsheet_without_active_web_app_context():
    script = r"""
        const assert = require('node:assert/strict');
        const vm = require('node:vm');
        const properties = new Map();
        const sheet = {getId: () => 'fixture-spreadsheet'};
        const context = vm.createContext({
            PropertiesService: {getScriptProperties: () => ({
                setProperty: (key, value) => properties.set(key, value),
                getProperty: key => properties.get(key)
            })},
            SpreadsheetApp: {
                getActiveSpreadsheet: () => sheet,
                openById: id => id === sheet.getId() ? sheet : null
            },
            Utilities: {formatDate: () => '2027-01-02'},
            ContentService: {MimeType: {JSON: 'json'}, createTextOutput: text => ({
                setMimeType: () => JSON.parse(text)
            })}
        });
        vm.runInContext(require('fs').readFileSync(0, 'utf8'), context);
        context.configureVisitSpreadsheet();
        context.SpreadsheetApp.getActiveSpreadsheet = () => null;
        const writes = [];
        context.recordAggregateEvent_ = (spreadsheet, event) => {
            writes.push([spreadsheet, event.pageType, event.contentId]);
            return {views: 1};
        };
        const content_id = 'view=archive&archive=w-itf-nzl-2024-001&type=qs&year=2024';
        const contents = JSON.stringify({country: 'Argentina', page_type: 'tournaments', content_id});
        assert.equal(context.doPost({postData: {contents}}).ok, true);
        assert.deepEqual(writes, [[sheet, 'tournaments', content_id]]);
    """
    source = (PROJECT_DIR / "google_apps_script_visit_tracker.gs").read_text(encoding="utf-8")
    result = subprocess.run(
        [shutil.which("node"), "-e", script], input=source, text=True, capture_output=True, timeout=20
    )
    assert result.returncode == 0, result.stderr


def test_script_safe_json_neutralizes_html_and_script_boundaries():
    payload = {
        "player": "</script><img src=x onerror=alert(1)>",
        "separator": "line\u2028paragraph\u2029",
        "ampersand": "A&B",
    }

    serialized = _script_safe_json(payload, ensure_ascii=False)

    assert "</script" not in serialized.lower()
    assert "<" not in serialized
    assert ">" not in serialized
    assert "&" not in serialized
    assert "\u2028" not in serialized
    assert "\u2029" not in serialized
    assert json.loads(serialized) == payload


def test_browser_analytics_sends_country_and_allowlisted_aggregate_dimensions():
    source = (PROJECT_DIR / "assets" / "anonymous-analytics.js").read_text(encoding="utf-8")

    for required in (
        "page_type",
        "content_id",
        "country: country",
        "https://api.country.is/",
        "credentials: 'omit'",
        "referrerPolicy: 'no-referrer'",
        "navigator.globalPrivacyControl",
        "ANALYTICS_FILTER_PARAMS",
        "canonicalFilterContentId",
        "entrylists: ['t', 'prio', 'view', 'wtn']",
        "rankings: ['q', 'scope', 'mode', 'date']",
    ):
        assert required in source

    for forbidden in (
        "previous_page_type",
        "previous_content_id",
        "previousAggregatePage",
        "sessionStorage",
        "localStorage",
        "document.referrer",
        "landing_page",
        "utm_",
        "ipwho.is",
        "ipapi.co",
        "data.ip",
    ):
        assert forbidden not in source


def test_generated_pages_do_not_load_the_removed_attribution_tracker(offline_generated_site):
    html_paths = [
        offline_generated_site / "app.html",
        offline_generated_site / "index.html",
        offline_generated_site / "404.html",
    ]
    html_paths.extend(offline_generated_site.glob("*/index.html"))

    for path in (offline_generated_site / "app.html", offline_generated_site / "index.html"):
        assert "assets/anonymous-analytics.js" in path.read_text(encoding="utf-8-sig")
    for path in html_paths:
        assert "visit-attribution.js" not in path.read_text(encoding="utf-8-sig"), path


def test_apps_script_aggregates_country_without_raw_ip_or_precise_location():
    source = (PROJECT_DIR / "google_apps_script_visit_tracker.gs").read_text(encoding="utf-8")

    assert "recordAggregateEvent_" in source
    assert "ANALYTICS_SCHEMA_VERSION_ = 2" in source
    assert "function doGet()" in source
    assert "accepts_filter_content_ids: true" in source
    assert "function doPost(e)" in source
    assert "ANALYTICS_EVENT_FIELDS_" in source
    assert "LockService.getScriptLock()" in source
    assert "ALLOWED_ANALYTICS_PAGES_" in source
    assert "ANALYTICS_FILTER_PARAMS_" in source
    assert "SAFE_CONTENT_PART_RE_" in source
    assert "SAFE_LEGACY_PLAYER_SLUG_RE_" in source
    assert "entrylists: ['t', 'prio', 'view', 'wtn']" in source
    assert "rankings: ['q', 'scope', 'mode', 'date']" in source
    assert "migrateLegacyPageViews_" in source
    assert "'Anonymous Page Views'" in source
    assert "'Country'" in source
    assert "'Views'" in source
    current_schema = source.split("const PAGE_VIEW_HEADERS_", 1)[1].split("];", 1)[0]
    assert "Updated At" not in current_schema

    for forbidden in (
        "Anonymous Transitions",
        "TRANSITION_HEADERS_",
        "migrateLegacyTransitions_",
        "previousPageType",
        "previousContentId",
        "'IP'",
        "'Region'",
        "'City'",
        "'Landing Page'",
        "'Referrer'",
        "'UTM Source'",
        "appendRow",
    ):
        assert forbidden not in source
