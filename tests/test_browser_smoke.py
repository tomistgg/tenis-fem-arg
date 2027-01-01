import functools
import http.server
import os
import shutil
import threading
from pathlib import Path

import pytest
from selenium import webdriver
from selenium.webdriver.chrome.options import Options
from selenium.webdriver.chrome.service import Service
from selenium.webdriver.common.by import By
from selenium.webdriver.support import expected_conditions
from selenium.webdriver.support.ui import WebDriverWait


def _first_existing(paths):
    return next((str(path) for path in paths if path and Path(path).is_file()), None)


def _browser_paths():
    driver = os.environ.get("CHROMEDRIVER") or shutil.which("chromedriver")
    browser = os.environ.get("CHROME_BINARY")
    if not browser:
        browser = next(
            (
                shutil.which(name)
                for name in ("google-chrome", "google-chrome-stable", "chromium", "chromium-browser")
                if shutil.which(name)
            ),
            None,
        )
    if not browser and os.name == "nt":
        browser = _first_existing(
            [
                Path(os.environ.get("PROGRAMFILES", "")) / "Google/Chrome/Application/chrome.exe",
                Path(os.environ.get("PROGRAMFILES(X86)", "")) / "Google/Chrome/Application/chrome.exe",
                Path(os.environ.get("LOCALAPPDATA", "")) / "Google/Chrome/Application/chrome.exe",
            ]
        )
    return browser, driver


@pytest.mark.browser
def test_generated_site_loads_rankings_bundle_offline(offline_generated_site):
    browser_binary, driver_binary = _browser_paths()
    required = os.environ.get("WTARG_REQUIRE_BROWSER_TESTS") == "1"
    if not browser_binary or not driver_binary:
        message = f"Chrome browser/driver not available (browser={browser_binary!r}, driver={driver_binary!r})"
        if required:
            pytest.fail(message)
        pytest.skip(message)

    handler = functools.partial(http.server.SimpleHTTPRequestHandler, directory=str(offline_generated_site))
    server = http.server.ThreadingHTTPServer(("127.0.0.1", 0), handler)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    options = Options()
    options.binary_location = browser_binary
    options.add_argument("--headless=new")
    options.add_argument("--no-sandbox")
    options.add_argument("--disable-dev-shm-usage")
    options.add_argument("--disable-gpu")
    options.add_argument("--host-resolver-rules=MAP * 127.0.0.1, EXCLUDE localhost")
    options.set_capability("goog:loggingPrefs", {"browser": "ALL"})
    driver = webdriver.Chrome(service=Service(driver_binary), options=options)
    try:
        driver.execute_cdp_cmd("Network.enable", {})
        driver.execute_cdp_cmd("Network.setBlockedURLs", {"urls": ["https://*"]})
        driver.get(f"http://127.0.0.1:{server.server_port}/app.html#rankings")
        wait = WebDriverWait(driver, 15)
        wait.until(expected_conditions.presence_of_element_located((By.ID, "rankings-table")))
        wait.until(lambda current: current.execute_script("return document.readyState") == "complete")
        assert "WTARG" in driver.title
        body_text = driver.find_element(By.TAG_NAME, "body").text
        assert "Failed to load local rankings data" not in body_text

        saved = driver.execute_async_script(r'''
            const done = arguments[arguments.length - 1];
            const api = document.querySelector('meta[name=wtarg-api]');
            const originalApi = api.content;
            const originalFetch = window.fetch;
            const model = (id, week) => ({
                player_list_path: '/tournaments/' + id + '/fallback/2080/player-list',
                week, name: 'Saved Entry Event', level: 'WTA 250', surface: 'Hard',
                main: [{id: '90123', name: 'Saved Entry Player', country: 'ARG'}], qualifying: [],
            });
            api.content = location.origin;
            let failLive;
            window.fetch = async (target, options) => {
                const url = new URL(target, document.baseURI);
                if (url.pathname === '/entry-lists') return new Promise((_, reject) => { failLive = reject; });
                if (url.href === location.origin + '/data/wta-entry-lists.json') {
                    return new Response(JSON.stringify({
                        saved_at: new Date(Date.now() - 3 * 3600000).toISOString(),
                        models: [model(90110, '2080-12-30'), model(90109, '2020-01-06')],
                    }), {headers: {'Content-Type': 'application/json'}});
                }
                return originalFetch(target, options);
            };
            const loaded = window.readSharedWtaSnapshot('entries', {savedOnly: true});
            switchTab('entrylists');
            loaded.then(() => {
                const stored = JSON.parse(localStorage.getItem('wtarg:wta-entry-lists:v1'));
                done(stored?.models?.length);
            }).catch(error => done(String(error)));
            window.restoreEntryFixture = () => {
                failLive(new TypeError('Live source unavailable'));
                window.fetch = originalFetch;
                api.content = originalApi;
            };
        ''')
        assert saved == 2
        wait.until(expected_conditions.visibility_of_element_located(
            (By.CSS_SELECTOR, '[data-shared-wta][data-key*="/90110/"]')
        ))
        assert not driver.find_elements(By.CSS_SELECTOR, '[data-shared-wta][data-key*="/90109/"]')
        driver.execute_script("window.restoreEntryFixture();")

        driver.execute_script('''
            window.WTARG_DATA = {...window.WTARG_DATA, wtaSinglesWtn: {90123: 8.4, 90126: 10.1, 90127: 9.5}};
            window.readSharedWtaSnapshot = async resource => resource === 'rankings' ? {
                date: window.WTARG_DATA.rankingsLatestDate,
                rows: Array.from({length: 1000}, (_, index) => ({
                    id: String(80000 + index), rank: index + 1, points: 1000 - index,
                    name: 'Cloudflare Ranked Player', dob: '2000-01-01', country: 'ARG',
                })),
            } : resource === 'entries' ? {
                saved_at: new Date().toISOString(), models: [{
                    player_list_path: '/tournaments/90111/shared-test/2080/player-list',
                    week: '2080-12-30', name: 'Cloudflare Entry Event', level: 'WTA 250',
                    country: 'ARG', surface: 'Outdoor Hard',
                    main: [{id: '90123', name: 'Shared Entry Player', country: 'ARG', rank: 17}], qualifying: [],
                }, {
                    player_list_path: '/tournaments/90114/weaker-field/2080/player-list',
                    week: '2080-12-30', name: 'Weaker Field', level: 'WTA 500',
                    main: [{id: '90126', name: 'Weaker Field Player'}], qualifying: [],
                }, {
                    player_list_path: '/tournaments/90115/stronger-field/2080/player-list',
                    week: '2080-12-30', name: 'Stronger Field', level: 'WTA 500',
                    main: [{id: '90127', name: 'Stronger Field Player'}], qualifying: [],
                }, {
                    player_list_path: '/tournaments/90112/later-test/2081/player-list',
                    week: '2081-01-13', name: 'Later Entry Event', level: 'WTA 250',
                    main: [{id: '90124', name: 'Later Entry Player'}], qualifying: [],
                }, {
                    player_list_path: '/tournaments/90113/late-surface/2081/player-list',
                    week: '2081-01-13', name: 'Late Surface Event', level: 'WTA 250',
                    main: [{id: '90125', name: 'Late Surface Player'}], qualifying: [],
                }],
            } : resource === 'calendar' ? {
                items: [{tournamentGroup: {id: 90112}, year: 2081, surface: 'Indoor Carpet'},
                    {tournamentGroup: {id: 90112}, year: 2080, surface: 'Clay'}],
            } : null;
            switchTab('rankings');
        ''')
        wait.until(lambda current: 'Cloudflare Ranked Player' in current.find_element(By.ID, 'rankings-body').text)
        driver.execute_script('''
            const menu = document.querySelector('#view-entrylists .entry-menu');
            const heading = document.createElement('div');
            heading.className = 'entry-menu-week';
            heading.dataset.entryWeek = '2081-01-06';
            heading.textContent = 'JANUARY 6';
            menu.append(heading);
        ''')
        driver.execute_script("switchTab('entrylists')")
        shared_entry = wait.until(expected_conditions.visibility_of_element_located(
            (By.CSS_SELECTOR, '[data-shared-wta][data-key*="/90111/"]')
        ))
        assert shared_entry.find_element(By.CSS_SELECTOR, '.entry-menu-dot').get_attribute('title') == 'Hard court'
        assert shared_entry.find_element(By.CSS_SELECTOR, '.entry-menu-gm-value').text == '8.4'
        assert driver.execute_script('''
            const heading = document.querySelector('.entry-menu-week[data-entry-week="2080-12-30"]');
            const names = [];
            for (let item = heading.nextElementSibling; item?.classList.contains('entry-menu-item');
                item = item.nextElementSibling) {
                names.push(item.querySelector('.entry-menu-name').textContent);
            }
            return names;
        ''') == ['Stronger Field', 'Weaker Field', 'Cloudflare Entry Event']
        shared_entry.click()
        wait.until(lambda current: 'Shared Entry Player' in current.find_element(By.ID, 'entry-body').text)
        strength = driver.find_element(By.CSS_SELECTOR, '#entry-strength .entry-gm-value')
        assert strength.text == '8.4'
        strength.click()
        assert '8.4' in driver.find_element(By.ID, 'entry-body').text
        assert driver.execute_script('''
            return [...document.querySelectorAll('#view-entrylists .entry-menu-week[data-entry-week^="208"]')]
                .map(heading => heading.dataset.entryWeek);
        ''') == ['2080-12-30', '2081-01-06', '2081-01-13']
        later = driver.find_element(By.CSS_SELECTOR, '[data-shared-wta][data-key*="/90112/"] .entry-menu-dot')
        wait.until(lambda _: later.get_attribute('title') == 'Carpet court')
        delayed = driver.find_element(By.CSS_SELECTOR, '[data-shared-wta][data-key*="/90113/"] .entry-menu-dot')
        assert delayed.get_attribute('aria-label') == 'Surface unconfirmed'
        driver.execute_async_script('''
            const done = arguments[arguments.length - 1];
            window.readSharedWtaSnapshot('entries').then(snapshot => {
                snapshot.saved_at = new Date(Date.now() - 1000).toISOString();
                snapshot.models.find(model => model.name === 'Late Surface Event').surface = 'Grass';
                applySharedWtaEntries(snapshot);
                done();
            });
        ''')
        assert delayed.get_attribute('title') == 'Grass court'

        published_entry = driver.execute_async_script('''
            const done = arguments[arguments.length - 1];
            (async () => {
                const original = window.readLiveDrawCatalogue;
                const draw = {key: 'https://www.wtatennis.com/tournaments/90111/another-slug/2080/player-list',
                    types: ['QS']};
                const listed = id => Boolean(document.querySelector(`.entry-menu-item[data-key*="/${id}/"]`));
                window.readLiveDrawCatalogue = async () => [draw];
                try {
                    await restoreEntryListUrlState(new URLSearchParams());
                    const qualifying = listed(90111);
                    draw.types = ['QS', 'MDS'];
                    await restoreEntryListUrlState(new URLSearchParams());
                    const main = listed(90111);
                    const snapshot = await window.readSharedWtaSnapshot('entries');
                    snapshot.saved_at = new Date(Date.now() - 1500).toISOString();
                    applySharedWtaEntries(snapshot);
                    return {qualifying, main, stale: listed(90111), other: listed(90112)};
                } finally {
                    window.readLiveDrawCatalogue = original;
                }
            })().then(done).catch(error => done({error: String(error)}));
        ''')
        assert published_entry == {"qualifying": True, "main": False, "stale": False, "other": True}

        itf_entries = driver.execute_async_script('''
            const done = arguments[arguments.length - 1];
            (async () => {
                const original = window.readLiveDrawCatalogue;
                const readSnapshot = window.readSharedWtaSnapshot;
                const week = '2026-12-21';
                const pune = 'w-itf-ind-2026-021';
                const nextPune = 'w-itf-ind-2026-020';
                const models = [
                    {key: pune, name: 'W35 Pune', startDate: week},
                    {key: 'w-itf-tun-2026-047', name: 'W15 Monastir', startDate: week},
                    {key: 'w-itf-tur-2026-034', name: 'W15 Antalya', startDate: week},
                    {key: nextPune, name: 'W35 Pune', startDate: '2026-12-28'},
                ].map(model => ({...model, level: model.name.split(' ')[0],
                    players: [{name: 'Fixture Entrant', type: 'MAIN', player_id: '98901', country: 'ARG'}]}));
                const snapshot = {schema_version: 1, saved_at: 'first', models};
                const draws = models.map(({key}) => ({key, types: ['QS']}));
                window.readLiveDrawCatalogue = async source => source === 'itf' ? draws : [];
                window.readSharedWtaSnapshot = async resource => resource === 'itfEntries' ? snapshot : null;
                try {
                    await restoreEntryListUrlState(new URLSearchParams({t: pune}));
                    const qualifying = _entrySelectedKey === pune;
                    draws.slice(0, 3).forEach(draw => draw.types.push('MDS'));
                    _sharedViewCheckedAt = 0;
                    await window.refreshSharedWtaView();
                    const selected = _entrySelectedKey;
                    snapshot.saved_at = 'later';
                    await restoreEntryListUrlState(new URLSearchParams({t: pune}));
                    const visible = [...document.querySelectorAll('[data-shared-itf]')].map(item => item.dataset.key);
                    const hasWeek = !!document.querySelector(`[data-entry-week="${week}"]`);
                    return {qualifying, selected, visible, hasWeek};
                } finally {
                    window.readLiveDrawCatalogue = original;
                    window.readSharedWtaSnapshot = readSnapshot;
                }
            })().then(done).catch(error => done({error: String(error)}));
        ''')
        assert itf_entries == {
            "qualifying": True, "selected": "w-itf-ind-2026-020", "visible": ["w-itf-ind-2026-020"], "hasWeek": False,
        }

        australian_open = driver.execute_async_script('''
            const done = arguments[arguments.length - 1];
            window.readSharedWtaSnapshot('entries').then(async snapshot => {
                const key = 'https://www.wtatennis.com/tournaments/901/australian-open/2081/player-list';
                const main = {week: '2081-01-20', endDate: '2081-02-02', level: 'Grand Slam',
                    players: [{name: 'Protected Entry', type: 'MAIN', rank: '*38', pos: '1', pos_num: 1}]};
                manualEntryLists.set(key, main);
                snapshot.saved_at = new Date(Date.now() - 2000).toISOString();
                snapshot.models.push({
                    player_list_path: '/tournaments/901/melbourne/2081/player-list',
                    week: '2081-01-20', name: 'Australian Open', level: 'Grand Slam',
                    main: [{id: '90128', name: 'Protected Entry', rank: 81}],
                    qualifying: [{id: '90129', name: 'Qualifying Entry', rank: 110}],
                    changes: [
                        {action: 'removed', confirmed: true, player_id: '90130', name: 'Former Qualifier',
                            draw: 'qualifying', country: 'ARG', rank: 108, pos: 1, date: '2081-01-03'},
                        {action: 'removed', confirmed: true, player_id: '90131', name: 'Former Main',
                            draw: 'main', country: 'ARG', rank: 60, pos: 1, date: '2081-01-04'},
                    ],
                });
                applySharedWtaEntries(snapshot);
                const combined = entryPlayers(key).map(player => [player.type, player.rank]);
                const qualifyingKey = key + '#qual';
                const list = {key: qualifyingKey, week: '2081-01-13', endDate: '2081-01-16', name: 'Australian Open',
                    label: 'Australian Open Qualifying', level: 'Grand Slam', country: 'AUS', surface: 'Hard',
                    qualifying: [['Qualifying Entry', 'ARG', '110']],
                    withdrawals: [{player_id: '90130', name: 'Former Qualifier', country: 'ARG',
                        rank: '108', pos: 1, date: '2081-01-02'}],
                    players: [{name: 'Qualifying Entry', type: 'QUAL', rank: '110', pos: '1', pos_num: 1}]};
                manualQualifyingLists.set('901:2081', list);
                manualEntryLists.set(qualifyingKey, list);
                addManualEntryLists();
                const item = document.querySelector(`.entry-menu-item[data-key="${qualifyingKey}"]`);
                let week = item?.previousElementSibling;
                while (week?.classList.contains('entry-menu-item')) week = week.previousElementSibling;
                const result = {combined, main: entryPlayers(key).map(player => player.type),
                    standalone: entryPlayers(qualifyingKey).map(player => player.type),
                    qualifyingWeek: week?.dataset.entryWeek,
                    qualifyingSlug: entryTournamentStateSlugFromKey(qualifyingKey)};
                const withdrawals = entryKey => {
                    const body = document.createElement('tbody');
                    renderEntryWithdrawals(entryKey, body);
                    return [...body.rows].map(row => [row.cells[0].textContent, row.cells[3].textContent]);
                };
                result.withdrawals = [withdrawals(key), withdrawals(qualifyingKey)];

                main.players.push({name: 'Main Two', type: 'MAIN', rank: '40', pos: '2', pos_num: 2});
                list.players.push({name: 'Qual Two', type: 'QUAL', rank: '120', pos: '2', pos_num: 2});
                const ranking = (date, names) => ({date, rows: [
                    ...names, ...Array.from({length: 1000}, (_, i) => 'Other Player ' + i),
                ].map((name, i) => ({name, rank: i + 1, points: 2000 - i, country: 'ARG', dob: ''}))});
                const current = ranking('2080-12-30', ['Main Two', 'Qual Two', 'Protected Entry', 'Qualifying Entry']);
                const weeks = {rankings: current};
                const read = window.readSharedWtaSnapshot;
                window.readSharedWtaSnapshot = async resource => weeks[resource] || null;
                const drawSeeds = () => [main, list].map(draw => draw.players.map(player => player.seed));
                try {
                    await refreshManualEntrySeeds('2081-01-01');
                    result.projectedSeeds = drawSeeds();
                    updateEntryList(key, 'Australian Open');
                    result.protectedEntry = [
                        document.querySelector('#entry-body .entry-seed-col')?.textContent,
                        document.querySelector('#entry-body .entry-rank-col')?.textContent,
                    ];
                    weeks['2081-01-06'] = ranking('2081-01-06', ['Qualifying Entry', 'Qual Two']);
                    await refreshManualEntrySeeds('2081-01-07');
                    result.qualifyingWeekSeeds = drawSeeds();
                    weeks['2081-01-13'] = ranking('2081-01-13', ['Protected Entry', 'Main Two']);
                    await refreshManualEntrySeeds('2081-01-13');
                    result.mainWeekSeeds = drawSeeds();
                    delete weeks['2081-01-06'];
                    delete weeks['2081-01-13'];
                    weeks.rankings = {...current, date: '2081-01-14'};
                    await refreshManualEntrySeeds('2081-01-14');
                    result.retainedSeeds = drawSeeds();
                } finally {
                    window.readSharedWtaSnapshot = read;
                }
                const model = snapshot.models.find(row => row.player_list_path.includes('/901/melbourne/2081/'));
                list.source = 'Womens-Qualifying.pdf';
                list.asOf = '2081-01-02';
                model.sources = {qualifying: list.source};
                model.verified = {qualifying: true};
                model.qualifyingAsOf = '2081-01-03';
                model.qualifying = Array.from({length: 128}, (_, index) => ({
                    id: String(10000 + index), name: 'Qualifier ' + index, country: 'AUS', rank: index + 100,
                }));
                model.qualifying[0].entry_type = 'other';
                model.alternates = [{id: '90132', name: 'Alternate', country: 'ARG', rank: 229}];
                model.withdrawals = [{player_id: '90130', name: 'Former Qualifier', country: 'ARG',
                    rank: '108', pos: 1, date: '2081-01-02'}];
                snapshot.saved_at = new Date(Date.now() - 1000).toISOString();
                applySharedWtaEntries(snapshot);
                const updated = entryPlayers(qualifyingKey);
                result.pdf = [updated.length, updated[0].rank, updated.at(-1).type, entryPlayers(key).length,
                    withdrawals(qualifyingKey)];
                item?.remove();
                if (!week?.nextElementSibling?.classList.contains('entry-menu-item')) week?.remove();
                manualQualifyingLists.delete('901:2081');
                manualEntryLists.delete(qualifyingKey);
                done(result);
            }).catch(error => done({error: String(error)}));
        ''')
        assert australian_open == {
            "combined": [["MAIN", "*38"], ["QUAL", 110]],
            "main": ["MAIN"], "standalone": ["QUAL"], "qualifyingWeek": "2081-01-13",
            "qualifyingSlug": "901-australian-open-2081-qualifying",
            "pdf": [129, "100 (WC)", "ALT", 2, [["1-Q", "2081-01-02"]]],
            "withdrawals": [[["1-MD", "2081-01-04"]], [["1-Q", "2081-01-02"]]],
            "projectedSeeds": [[2, 1], [2, 1]], "protectedEntry": ["2", "*38"],
            "qualifyingWeekSeeds": [[2, 1], [1, 2]],
            "mainWeekSeeds": [[1, 2], [1, 2]], "retainedSeeds": [[1, 2], [1, 2]],
        }

        driver.execute_script("switchTab('calendar')")
        changes_toggle = wait.until(
            expected_conditions.visibility_of_element_located((By.ID, "calendar-changes-toggle"))
        )
        changes_panel = driver.find_element(By.ID, "calendar-changes-panel")
        changes_arrow = changes_toggle.find_element(By.CLASS_NAME, "calendar-toggle-arrow")
        changes_open_transform = changes_arrow.value_of_css_property("transform")
        assert changes_toggle.get_attribute("aria-expanded") == "true"
        assert changes_panel.is_displayed()

        changes_toggle.click()
        wait.until(lambda _current: changes_toggle.get_attribute("aria-expanded") == "false")
        assert not changes_panel.is_displayed()
        wait.until(lambda _current: changes_arrow.value_of_css_property("transform") != changes_open_transform)

        planner_button = driver.find_element(By.ID, "calendar-view-planner")
        planner_button.click()
        wait.until(expected_conditions.visibility_of_element_located((By.ID, "planner-root")))
        driver.find_element(By.ID, "calendar-view-schedule").click()
        wait.until(expected_conditions.visibility_of_element_located((By.ID, "schedule-table")))
        driver.find_element(By.ID, "calendar-view-calendar").click()

        categories_toggle = driver.find_element(
            By.CSS_SELECTOR,
            '[data-cal-dd="categories"] [data-cal-dd-btn]',
        )
        categories_arrow = categories_toggle.find_element(By.CLASS_NAME, "calendar-toggle-arrow")
        categories_closed_transform = categories_arrow.value_of_css_property("transform")
        categories_toggle.click()
        wait.until(lambda _current: categories_toggle.get_attribute("aria-expanded") == "true")
        wait.until(lambda _current: categories_arrow.value_of_css_property("transform") != categories_closed_transform)

        # Switching language translates current and future UI, preserving names,
        # filter values, saved language, and theme behavior across both entry pages.
        driver.get(f'http://127.0.0.1:{server.server_port}/index.html')
        language_button = wait.until(expected_conditions.visibility_of_element_located(
            (By.CSS_SELECTOR, '.home-preferences .language-toggle')
        ))
        theme_button = driver.find_element(By.ID, 'home-dark-btn')
        assert language_button.rect['x'] > theme_button.rect['x']
        assert language_button.text == 'ES'
        language_button.click()
        wait.until(lambda current: current.find_element(By.TAG_NAME, 'html').get_attribute('lang') == 'es')
        assert language_button.text == 'EN'
        assert not language_button.find_elements(By.TAG_NAME, 'img')
        assert driver.find_element(By.ID, 'home-dark-label').text == 'Modo oscuro'
        theme_button.click()
        wait.until(lambda current: current.find_element(By.ID, 'home-dark-label').text == 'Modo claro')

        driver.get(f'http://127.0.0.1:{server.server_port}/app.html#calendar')
        wait.until(lambda current: current.find_element(By.ID, 'calendar-changes-toggle').text.endswith('Cambios'))
        driver.execute_script('''
            const fixture = document.createElement('div');
            fixture.id = 'language-fixture';
            fixture.innerHTML = '<span translate="no">May</span><span class="calendar-tournament">Changes</span>'
                + '<span class="history-player-name">Clay</span><span id="dynamic-ui">Points: 123</span>'
                + '<span id="plain-date">May 31</span><table><thead><tr>'
                + '<th id="calendar-date" class="cal-week-header">September 14</th></tr></thead></table>'
                + '<span id="entry-week" class="entry-menu-week">WEEK OF SEPTEMBER 21</span>'
                + '<span id="round-result">1st + QR2</span><span class="draw-player">'
                + '<span class="name" data-ui-label id="qualifier-label">Qualifier</span></span>'
                + '<button id="seed-value" data-value="Yes">Yes</button>'
                + '<span id="cutoff-date" class="gs-cutoff-date">Apr 26</span>'
                + '<span id="may-cutoff-date" class="gs-cutoff-date">May 31</span>'
                + '<select id="language-options"><option>Grass</option></select>';
            document.body.appendChild(fixture);
        ''')
        wait.until(lambda current: current.find_element(By.ID, 'dynamic-ui').text == 'Puntos: 123')
        for selector, expected in [('[translate=no]', 'May'), ('.calendar-tournament', 'Changes'),
                                   ('.history-player-name', 'Clay')]:
            assert driver.execute_script(
                "return document.querySelector('#language-fixture ' + arguments[0]).textContent", selector
            ) == expected
        assert driver.execute_script("return document.getElementById('language-options').value") == 'Grass'
        assert driver.find_element(By.CSS_SELECTOR, '#language-options option').text == 'Césped'
        assert driver.find_element(By.ID, 'plain-date').text == 'May 31'
        assert driver.find_element(By.ID, 'calendar-date').text == '14 DE SEPTIEMBRE'
        assert driver.find_element(By.ID, 'entry-week').text == '21 DE SEPTIEMBRE'
        assert driver.find_element(By.ID, 'round-result').text == '1ª + QR2'
        assert driver.find_element(By.ID, 'qualifier-label').text == 'CLASIFICADA'
        assert driver.find_element(By.ID, 'seed-value').text == 'Si'
        assert driver.find_element(By.ID, 'seed-value').get_attribute('data-value') == 'Yes'
        assert driver.find_element(By.ID, 'cutoff-date').text == 'Abr 26'
        assert driver.find_element(By.ID, 'may-cutoff-date').text == 'May 31'
        driver.execute_script("document.getElementById('dynamic-ui').textContent = 'Points: 456'")
        wait.until(lambda current: current.find_element(By.ID, 'dynamic-ui').text == 'Puntos: 456')
        for source, translated in [
            ('1-50 of 120', '1-50 de 120'), ('May 17', 'May 17'),
            ('TOURNAMENT', 'TORNEO'), ('Renamed to Changes', 'Renombrado a Changes'),
            ('Surface changed to Grass', 'Superficie cambiada a Césped'), ('Losses by RET', 'Derrotas por retiro'),
            ('Round of 32', 'Dieciseisavos'), ('I.clay', 'Arcilla (cubierta)'),
            ('Round of 16', 'Octavos'),
            ('Draw', 'DRAW'), ('Drop Date', 'Vence'), ('Seed', 'Seed'),
            ('Cut Off', 'CORTE'), ('Acc. Pts', 'PTS ACU.'), ('Est. Need', 'EST. NEC.'),
            ('ACC. PTS', 'PTS ACU.'),
            ('Tournaments', 'Torneos'), ('Yes', 'Si'), ('No', 'No'),
            ("Draw quality measured by player's WTN.",
             'Calidad del cuadro medida por el WTN de las jugadoras.'),
        ]:
            assert driver.execute_script('return WTARG_I18N.translate(arguments[0])', source) == translated
        driver.execute_script("WTARG_I18N.setLanguage('en')")
        assert driver.find_element(By.ID, 'dynamic-ui').text == 'Points: 456'
        assert driver.find_element(By.CSS_SELECTOR, '#language-options option').text == 'Grass'
        assert driver.find_element(By.ID, 'calendar-date').text == 'SEPTEMBER 14'
        assert driver.find_element(By.ID, 'entry-week').text == 'SEPTEMBER 21'
        assert driver.find_element(By.ID, 'round-result').text == '1st + QR2'
        assert driver.find_element(By.ID, 'qualifier-label').text == 'Qualifier'
        assert driver.find_element(By.ID, 'seed-value').text == 'Yes'
        assert driver.find_element(By.ID, 'cutoff-date').text == 'Apr 26'
        assert driver.find_element(By.ID, 'may-cutoff-date').text == 'May 31'
        driver.execute_script("WTARG_I18N.setLanguage('es')")

        # Reload in Spanish, then return to English from the mobile header.
        driver.refresh()
        wait.until(lambda current: current.find_element(By.TAG_NAME, 'html').get_attribute('lang') == 'es')
        driver.set_window_size(390, 844)
        assert driver.execute_script("""
            const filters = document.querySelector('#view-tournaments .draw-archive-filters');
            const historyTable = document.getElementById('history-table');
            return getComputedStyle(filters).display === 'grid'
                && document.getElementById('btn-tournaments').textContent.trim() === 'Torneos'
                && !document.getElementById('view-tstrength')
                && !document.getElementById('btn-tstrength')
                && !historyTable.tHead;
        """)
        mobile_language = wait.until(expected_conditions.visibility_of_element_located(
            (By.CSS_SELECTOR, '.mobile-app-header .language-toggle')
        ))
        mobile_theme = driver.find_element(By.CSS_SELECTOR, '.mobile-header-theme')
        assert mobile_language.rect['x'] + mobile_language.rect['width'] <= mobile_theme.rect['x']
        mobile_language.click()
        wait.until(lambda current: current.find_element(By.ID, 'calendar-changes-toggle').text.endswith('Changes'))
        driver.get(f'http://127.0.0.1:{server.server_port}/index.html')
        home_language = wait.until(expected_conditions.visibility_of_element_located(
            (By.CSS_SELECTOR, '.home-preferences .language-toggle')
        ))
        assert home_language.text == 'ES'
        home_language.click()
        wait.until(lambda current: current.find_element(By.TAG_NAME, 'html').get_attribute('lang') == 'es')
        wait.until(lambda current: current.find_element(
            By.CSS_SELECTOR, '.home-btn[href="calendar/"] .home-label'
        ).text == 'Calendario')
        profile_card = driver.find_element(By.CSS_SELECTOR, '.home-btn[href="player/"]')
        assert profile_card.text == "Perfil de Jugadora"
        assert profile_card.find_element(By.TAG_NAME, 'img').get_attribute('src').endswith('/assets/player.png')
        assert not driver.find_elements(By.CSS_SELECTOR, '.home-btn[href="history/"], .home-btn[href="roadtogs/"]')
        home_url = driver.current_url
        profile_card.click()
        picker = (By.CSS_SELECTOR, '#profile-name .select2-selection')
        wait.until(expected_conditions.element_to_be_clickable(picker)).click()
        search = wait.until(expected_conditions.visibility_of_element_located(
            (By.CSS_SELECTOR, '.profile-player-dropdown .select2-search__field')
        ))
        search.send_keys('Fixture Player')
        wait.until(expected_conditions.element_to_be_clickable((
            By.XPATH, '//*[contains(@class, "profile-player-result") and normalize-space(.)="Fixture Player"]'
        ))).click()
        wait.until(expected_conditions.url_contains('/player/fixture-player-1/'))
        wait.until(expected_conditions.element_to_be_clickable((By.CSS_SELECTOR, '.profile-back'))).click()
        wait.until(expected_conditions.url_to_be(home_url))
        wait.until(expected_conditions.visibility_of_element_located((By.CSS_SELECTOR, '.home-grid')))
        driver.find_element(By.CSS_SELECTOR, '.home-btn').click()
        wait.until(lambda current: current.find_element(By.TAG_NAME, 'html').get_attribute('lang') == 'es')

        malicious_name = '<img src=x onerror="window.injected=true">'
        driver.execute_script(
            "_renderRankingRows([{n: arguments[0], c: 'ARG', r: 1, pts: 100, d: '2000-01-01'}]);",
            malicious_name,
        )
        ranking_body = driver.find_element(By.ID, 'rankings-body')
        assert malicious_name.lower() in ranking_body.get_attribute('textContent').lower()
        assert not ranking_body.find_elements(By.CSS_SELECTOR, 'img[src="x"]')

        ranking_search = driver.execute_script("""
            const search = document.getElementById('rankings-search');
            _renderRankingRows([{n: 'Jazmín Ortenzi', c: 'ARG', r: 1, pts: 100},
                {n: 'Other Player', c: 'ARG', r: 2, pts: 80}]);
            const matches = term => {
                search.value = term;
                search.dispatchEvent(new Event('input'));
                return [...document.querySelectorAll('#rankings-body tr:not(.hidden) .ranking-player')]
                    .map(cell => cell.textContent.trim());
            };
            const results = ['Jazmin', 'JAZMÍN', 'Jazmín'.normalize('NFD')].map(matches);
            matches('');
            return results;
        """)
        assert ranking_search == [["Jazmín Ortenzi"]] * 3

        assert driver.execute_script('''
            const menu = document.querySelector('#view-entrylists .entry-menu');
            const item = document.createElement('div');
            item.className = 'entry-menu-item';
            item.dataset.key = 'fixture';
            item.textContent = 'Fixture';
            menu.append(item);
            try {
                item.click();
                return item.classList.contains('active');
            } finally {
                item.remove();
            }
        ''')

        assert driver.execute_script('''
            _historyCurrentPage = 2;
            const calls = [];
            const render = _renderHistoryPage;
            _renderHistoryPage = page => calls.push(page);
            try {
                _updateHistoryPagination(2001, 2, 3);
                const [prev, next] = document.querySelectorAll('#history-pagination .history-page-btn');
                prev.click();
                next.click();
                return calls;
            } finally {
                _renderHistoryPage = render;
            }
        ''') == [1, 3]

        profile_button = driver.find_element(By.ID, 'btn-player')
        assert profile_button.text == "Perfil de Jugadora"
        assert profile_button.find_element(By.TAG_NAME, 'img').get_attribute('src').endswith('/assets/player.png')
        assert not driver.find_elements(By.CSS_SELECTOR, '#btn-history, #btn-roadtogs')
        profile_button.click()
        heading = '#profile-name .select2-selection__rendered'
        wait.until(lambda current: current.find_element(By.CSS_SELECTOR, heading).text == 'Seleccionar jugadora')
        assert driver.current_url.endswith('/player/')
        assert driver.find_element(By.ID, 'profile-schedule').is_displayed()
        assert driver.find_element(By.ID, 'profile-history').is_displayed()
        assert not driver.find_elements(By.CSS_SELECTOR, '#history-body tr, #profile-schedule .calendar-tournament')
        assert not driver.find_element(By.CSS_SELECTOR, '[aria-controls="profile-points"]').is_enabled()
        driver.execute_script("WTARG_I18N.setLanguage('en');")
        wait.until(lambda current: current.find_element(By.CSS_SELECTOR, heading).text == 'Select Player')
        driver.find_element(By.CSS_SELECTOR, '#profile-name .select2-selection').click()
        wait.until(expected_conditions.element_to_be_clickable((By.CSS_SELECTOR, '.profile-argentine-history'))).click()
        wait.until(expected_conditions.visibility_of_element_located((By.ID, 'history-table')))
        wait.until(lambda current: current.find_element(By.CSS_SELECTOR, heading).text == 'All Argentine Players')
        assert driver.current_url.endswith('/player/?id=all')

        profile_url = f'http://127.0.0.1:{server.server_port}/player/fixture-player-1/'
        driver.get(profile_url + '?view=points')
        wait.until(expected_conditions.visibility_of_element_located((By.ID, 'profile-points-results')))
        assert driver.current_url == profile_url + '?view=points'
        assert driver.find_element(By.CSS_SELECTOR, heading).text == 'Fixture Player'
        driver.refresh()
        wait.until(expected_conditions.visibility_of_element_located((By.ID, 'profile-points-results')))
        assert driver.current_url == profile_url + '?view=points'
        driver.get(f'http://127.0.0.1:{server.server_port}/player/?id=wta%3A1')
        wait.until(expected_conditions.visibility_of_element_located((By.ID, 'profile-history-results')))
        assert driver.current_url == profile_url
        driver.find_element(By.ID, 'btn-player').click()
        wait.until(lambda current: current.find_element(By.CSS_SELECTOR, heading).text == 'Select Player')
        assert driver.current_url.endswith('/player/')

        for path, panel in (('history', 'history'), ('roadtogs', 'points')):
            driver.get(f'http://127.0.0.1:{server.server_port}/{path}/?player=fixture-player')
            wait.until(expected_conditions.visibility_of_element_located((By.ID, f'profile-{panel}-results')))
            assert '/player/' in driver.current_url
            assert driver.find_element(By.CSS_SELECTOR, heading).text.lower() == 'fixture player'

        race_results = driver.execute_async_script('''
            const done = arguments[arguments.length - 1];
            (async () => {
                const originalLoader = ensureHistoryDataLoaded;
                try {
                    const group = new URLSearchParams('id=all');
                    for (const fail of [false, true]) {
                        let finish;
                        ensureHistoryDataLoaded = () => new Promise((resolve, reject) => {
                            finish = () => fail ? reject(new Error('delayed failure')) : resolve([]);
                        });
                        const pending = showPlayerProfile(new URLSearchParams('name=Old+Player'));
                        ensureHistoryDataLoaded = originalLoader;
                        ++_urlStateRestoreSeq;
                        await showPlayerProfile(group);
                        finish();
                        await pending;
                        if (profileHistoryPlayer !== '__ALL__' || profilePointsSelection ||
                            !document.getElementById('profile-points').hidden) return false;
                    }
                    return true;
                } finally {
                    ensureHistoryDataLoaded = originalLoader;
                }
            })().then(done).catch(error => done({error: String(error)}));
        ''')
        assert race_results is True, race_results

        # A BJK Cup winner ID alone does not establish that the rubber was played.
        assert driver.execute_script("""
            const tie = {MATCH_TYPE: 'Fed/BJK Cup', TOURNAMENT_ID: 'W-FC-2026-POS-M-JPN-ARG-01',
                _winnerName: 'Florencia Urrutia', _winnerId: 'side-a', _loserId: 'side-b'};
            const rows = normalizeHistoryData([{...tie, rows: [
                {_matchId: 'unplayed', _loserName: 'Mai Hontama', SCORE: '', _resultStatusDesc: ''},
                {_matchId: 'cancelled', SCORE: '', _resultStatusDesc: 'Not played'},
                {_matchId: 'played', SCORE: '6-0 6-4'},
                {_matchId: 'walkover', SCORE: '', _resultStatusDesc: 'Walkover'},
            ]}]);
            return rows.map(row => row._matchId);
        """) == ["played", "walkover"]

        live_history = driver.execute_async_script('''
            const done = arguments[arguments.length - 1];
            (async () => {
                const original = historyData;
                const originalReader = window.readLiveMatchHistory;
                const match = {MATCH_TYPE: 'ITF', TOURNAMENT_ID: '123', TOURNAMENT: 'W15 Lima',
                    DRAW: 'M', ROUND: 'Final', DATE: '2026-12-03', CATEGORY: 'W15', SURFACE: 'Clay',
                    _matchId: '81', _winnerId: '800', _winnerName: 'Fixture Winner', _winnerCountry: 'ARG',
                    _loserId: '801', _loserName: 'Fixture Opponent', _loserCountry: 'PER', SCORE: '6-4 6-4'};
                const group = new URLSearchParams('id=all');
                try {
                    historyData = [match];
                    recentHistoryCheck = null;
                    window.readLiveMatchHistory = async () => [
                        {...match, DATE: '2026-12-04'},
                        {...match, _matchId: '82', ROUND: 'Quarter-finals', DATE: '2026-12-07',
                            _winnerId: '802', _winnerName: 'Live Player', SCORE: '6-2 6-3'},
                    ];
                    await showPlayerProfile(group);
                    const livePlayer = profileSearchPlayers([], currentPlayerData)
                        .find(player => player.name.toUpperCase() === 'LIVE PLAYER');
                    const all = currentPlayerData.map(row => [row._matchId, row.DATE]).sort();
                    const individualParams = new URL(livePlayer.id, document.baseURI).searchParams;
                    await showPlayerProfile(individualParams);
                    const individual = currentPlayerData.map(row => row._matchId);
                    recentHistoryCheck = null;
                    window.readLiveMatchHistory = async () => null;
                    await showPlayerProfile(individualParams);
                    const retainedAfterFailure = currentPlayerData.length;
                    recentHistoryRows = [];
                    recentHistoryCheck = null;
                    historyData = [
                        match,
                        {...match, _matchId: '83', TOURNAMENT_ID: '124', CATEGORY: 'W80', TOURNAMENT: 'W80 Test'},
                        {...match, _matchId: '84', TOURNAMENT_ID: '125', MATCH_TYPE: 'WTA',
                            CATEGORY: 'WTA 125', TOURNAMENT: 'Quito'},
                        {...match, _matchId: '85', TOURNAMENT_ID: '126', MATCH_TYPE: 'GS',
                            CATEGORY: 'GS', TOURNAMENT: 'Wimbledon'},
                    ];
                    const filtered = [];
                    const queries = ['category=itf-wtt', 'type=ITF&category=w80', 'category=wta-tour,grand-slams'];
                    for (const query of queries) {
                        await showPlayerProfile(new URLSearchParams('id=all&' + query));
                        filtered.push(_historyPagedMatches.map(row => row._matchId).sort());
                    }
                    return {hasPlayer: Boolean(livePlayer), all, individual, retainedAfterFailure, filtered};
                } finally {
                    historyData = original;
                    recentHistoryCheck = null;
                    recentHistoryRows = [];
                    window.readLiveMatchHistory = originalReader;
                }
            })().then(done).catch(error => done({error: String(error)}));
        ''')
        assert live_history == {
            "hasPlayer": True,
            "all": [["81", "2026-12-03"], ["82", "2026-12-07"]],
            "individual": ["82"],
            "retainedAfterFailure": 1,
            "filtered": [["81", "83"], ["83"], ["84", "85"]],
        }

        live_points = driver.execute_async_script('''
            const done = arguments[arguments.length - 1];
            (async () => {
                const original = historyData;
                const originalReader = window.readLiveMatchHistory;
                const tableCount = pointsDistribution.length;
                const monday = Date.parse(_rtgs_monday(new Date().toISOString().slice(0, 10)));
                const day = offset => new Date(monday + offset * 86400000).toISOString().slice(0, 10);
                const match = {MATCH_TYPE: 'ITF', TOURNAMENT_ID: '500', TOURNAMENT: 'W50 Saved Name',
                    DRAW: 'Q', ROUND: 'QR2', DATE: day(-21), CATEGORY: 'W50', _matchId: '51',
                    _winnerId: '900', _winnerName: 'Points Fixture', _winnerCountry: 'ARG',
                    _loserId: '901', _loserName: 'Fixture Opponent', _loserCountry: 'PER', SCORE: '6-4 6-4'};
                const cutoffSelect = document.getElementById('roadtogs-cutoff-select');
                const cutoffOption = new Option('Australian Open MD', 'ao-md');
                const australianOpen = gsCutoffs.find(slam => slam.id.toLowerCase() === 'ao');
                const originalCutoff = australianOpen.mdCutoff;
                try {
                    pointsDistribution.push(
                        {Description: 'W50 (32M, 32Q)', R16: 6, QR2: 1, QLFR: 2},
                        {Description: 'W50 (48M, 32/24Q)', R32: 3, QR2: 1, QLFR: 2},
                        {Description: 'W15 (32M, 64/48/32/24Q)', W: 15}
                    );
                    _rtgs_pointsLookup = null;
                    historyData = [match];
                    recentHistoryCheck = null;
                    window.readLiveMatchHistory = async () => [
                        {...match, _matchId: '52', DRAW: 'M', ROUND: '2nd Round', _mainDrawSize: 48,
                            TOURNAMENT: 'W50 New Name', _winnerId: match._loserId, _loserId: match._winnerId,
                            _winnerName: match._loserName, _loserName: match._winnerName,
                            _winnerCountry: 'PER', _loserCountry: 'ARG'},
                        {...match, _matchId: '53', TOURNAMENT_ID: '150', TOURNAMENT: 'W15 Late Result',
                            DRAW: 'M', ROUND: 'Final', DATE: day(0), _eventEndDate: day(-8),
                            CATEGORY: 'W15', _mainDrawSize: 32},
                    ];
                    const player = profileSearchPlayers([], await loadMatchHistory())
                        .find(player => player.name.toUpperCase() === 'POINTS FIXTURE');
                    await showPlayerProfile(new URL(player.id, document.baseURI).searchParams);
                    const total = document.getElementById('roadtogs-points-total');
                    const live = total.textContent;
                    const after = _rtgsComputeBreakdown('POINTS FIXTURE', day(0));
                    australianOpen.mdCutoff = day(-1);
                    cutoffSelect.add(cutoffOption);
                    cutoffOption.selected = true;
                    await renderRoadToGS();
                    return {live, earlier: total.textContent, current: after.totalPoints,
                        tournaments: after.countable.length,
                        savedName: after.countable.some(t => t.tournament === 'W50 Saved Name')};
                } finally {
                    australianOpen.mdCutoff = originalCutoff;
                    cutoffOption.remove();
                    cutoffSelect.value = 'live';
                    profilePointsSelection = null;
                    pointsDistribution.splice(tableCount);
                    _rtgs_pointsLookup = null;
                    historyData = original;
                    recentHistoryCheck = null;
                    recentHistoryRows = [];
                    combinedHistory = null;
                    window.readLiveMatchHistory = originalReader;
                }
            })().then(done).catch(error => done({error: String(error)}));
        ''')
        assert live_points == {
            "live": "Points: 17", "earlier": "Points: 2", "current": 17, "tournaments": 2, "savedName": True,
        }

        calendar_ranking = driver.execute_async_script(r'''
            const done = arguments[arguments.length - 1];
            (async () => {
                const original = window.readSharedWtaSnapshot;
                const today = new Intl.DateTimeFormat('en-CA', {timeZone: 'Europe/Madrid',
                    year: 'numeric', month: '2-digit', day: '2-digit'}).format(new Date());
                const monday = new Date(today + 'T00:00:00Z');
                monday.setUTCDate(monday.getUTCDate() + 7 - (monday.getUTCDay() + 6) % 7);
                const date = offset => new Date(+monday + offset * 86400000).toISOString().slice(0, 10);
                const table = document.querySelector('#view-calendar .calendar-table');
                const header = document.createElement('th');
                header.className = 'cal-week-header';
                header.dataset.calWeek = date(0);
                table.tHead.rows[0].append(header);
                for (const row of table.tBodies[0].rows) {
                    const cell = row.insertCell();
                    if (row.dataset.calRowContinent === 'south_america') cell.innerHTML =
                        '<span data-cal-key="manual:event">Manual Event</span>' +
                        '<span data-cal-key="itf:fixture">ITF Event</span>' +
                        '<span data-cal-key="wta:980:2026" data-cal-start="' + date(0) + '">Old WTA Event</span>';
                }
                const old = '2027-01-04', latest = '2027-01-11';
                const roster = name => Array.from({length: 1000}, (_, index) => ({
                    id: String(index + 1), rank: index + 1, points: 1000 - index,
                    name, country: 'ARG', dob: '2000-01-01',
                }));
                const event = {tournamentGroup: {id: 981, name: 'Cloudflare Fixture'}, year: 2026,
                    city: 'Fixture City', level: 'WTA 250', startDate: date(7), endDate: date(13), countryCode: 'ARG'};
                const itfEvent = {key: 'itf:w-itf-fra-2027-013', name: 'W35+H Cayenne (French Guiana)',
                    level: 'W35', country: 'FRA', surface: 'Clay', startDate: date(14), endDate: date(20)};
                window.readSharedWtaSnapshot = async resource => {
                    if (resource === 'rankingWeeks') return {dates: [latest, old]};
                    if (resource === 'rankings') return {date: latest, rows: roster('Current Cloudflare Week')};
                    if (resource === old) return {date: old, rows: roster('Archived Cloudflare Week')};
                    if (resource === 'calendar') return {schema_version: 2, from: date(-7), to: date(20),
                        fetched_at: new Date().toISOString(), items: [event], changes: [{date: today, changes: [
                            {action: 'added', after: {...event, country: 'ARG'}},
                        ]}]};
                    if (resource === 'itfCalendar') return {schema_version: 1, from: date(-7), to: date(20),
                        fetched_at: new Date().toISOString(), items: [itfEvent], changes: [{date: today, changes: [
                            {action: 'added', after: itfEvent},
                        ]}]};
                    return original(resource);
                };
                try {
                    switchTab('calendar');
                    await window.refreshCalendar();
                    const calendar = [...document.querySelectorAll('#view-calendar .calendar-table tbody td')]
                        .map(cell => cell.textContent.trim()).filter(text => /Event|Fixture City|Cayenne/.test(text));
                    const itfBadge = [...document.querySelectorAll('#view-calendar .calendar-tournament')]
                        .find(badge => badge.textContent.trim() === 'W35+H Cayenne');
                    const itfCountry = itfBadge?.querySelector('img')?.alt;
                    const itfRegion = itfBadge?.closest('tr')?.dataset.calRowContinent;
                    const w35Toggle = document.querySelector('[data-cal-filter-toggle="w35"]');
                    const itfVisible = itfBadge?.checkVisibility() ?? false;
                    w35Toggle.click();
                    const itfHiddenWithCategoryOff = itfBadge ? !itfBadge.checkVisibility() : false;
                    w35Toggle.click();
                    const changes = document.getElementById('calendar-changes-panel');
                    const changed = changes.textContent.includes('Added');
                    const itfChangeCountry = [...changes.querySelectorAll('.calendar-change-item')]
                        .find(item => item.textContent.includes('Cayenne'))?.querySelector('img')?.alt;
                    switchTab('rankings');
                    await restoreRankingsUrlState(new URLSearchParams({date: old}));
                    const years = [...document.getElementById('rankings-year-select').options]
                        .map(option => option.value);
                    const rankings = document.getElementById('rankings-body').textContent;
                    return {calendar, changed, itfCountry, itfRegion, itfChangeCountry,
                        itfVisible, itfHiddenWithCategoryOff,
                        archivedYear: years.includes('2027'), archived: rankings.includes('Archived Cloudflare Week')};
                } finally {
                    window.readSharedWtaSnapshot = original;
                }
            })().then(done).catch(error => done({error: String(error)}));
        ''')
        assert calendar_ranking == {
            "calendar": ["Manual EventITF Event", "WTA 250 Fixture City", "W35+H Cayenne"],
            "changed": True, "itfVisible": True, "itfHiddenWithCategoryOff": True,
            "itfCountry": "GUF", "itfRegion": "south_america", "itfChangeCountry": "GUF",
            "archivedYear": True, "archived": True,
        }

        schedule_updates = driver.execute_async_script(r'''
            const done = arguments[arguments.length - 1];
            (async () => {
                const now = new Date();
                const today = new Intl.DateTimeFormat('en-CA', {timeZone: 'Europe/Madrid',
                    year: 'numeric', month: '2-digit', day: '2-digit'}).format(now);
                const date = new Date(today + 'T00:00:00Z');
                date.setUTCDate(date.getUTCDate() + 7 - (date.getUTCDay() + 6) % 7);
                const week = date.toISOString().slice(0, 10);
                const wtaPath = '/tournaments/90150/fixture-open/2026/player-list';
                const wta = 'https://www.wtatennis.com' + wtaPath;
                const itf = 'w-itf-per-2026-140';
                const empty = 'w-itf-fra-2026-141';
                const ranked = {name: 'Fixture Ranked', key: 'Fixture Ranked', ranked: true};
                const event = (name, level) => ({name, level, week, country: 'PER', surface: 'Clay'});
                const entry = (key, player, type) => ({
                    key, player, type, week, priority: 1, position: 1, confirmed: false,
                });
                const nextWeek = new Date(date.getTime() + 7 * 86400000).toISOString().slice(0, 10);
                manualQualifyingLists.clear();
                manualQualifyingLists.set('90150:2026', {
                    ...event('Fixture Open', 'Grand Slam'), key: wta + '#qual', endDate: week,
                    qualifying: [['Fixture Ranked', 'ARG', '110'], ['Fixture Overseas', 'PER', '111']],
                });
                window.WTARG_DATA.manualTournaments.schedule = [{
                    id: 'fixture-team-cup', name: 'Fixture Team Cup', level: 'WTA 500', country: 'AUS', surface: 'Hard',
                    weeks: [week, nextWeek], players: [
                        {name: 'Fixture Ranked', country: 'ARG', wta_id: '90001'},
                        {name: 'Fixture Overseas', country: 'PER', wta_id: '90055'},
                        'Fixture Team Player',
                    ],
                }];
                Object.assign(window.WTARG_DATA.schedule, {
                    weeks: [week], wtaExcludedIds: ['1166'],
                    players: [ranked, {name: 'Fixture Removed', key: 'Fixture Removed', ranked: false}],
                    events: {[wta]: event('WTA 125 Fixture Open', 'WTA 125'),
                        [itf]: event('W15 Lima', 'W15'), [empty]: event('W15 Empty', 'W15')},
                    rows: [entry(wta, 'Fixture Removed', 'MAIN'), entry(itf, 'Fixture Ranked', 'ALT'),
                        entry(empty, 'Fixture Ranked', 'MAIN')],
                });
                const savedAt = new Date(+now - 3 * 3600000).toISOString();
                let finishRankings;
                const pendingRankings = new Promise(resolve => { finishRankings = resolve; });
                const entryLists = {saved_at: savedAt, models: [
                    {player_list_path: wtaPath, week: nextWeek, name: 'Fixture Open', level: 'WTA 125', country: 'PER',
                        verified: {main: true}, main: [{id: '90001', name: 'Fixture Ranked', country: 'ARG'}],
                        qualifying: [{id: '90001', name: 'Fixture Ranked', country: 'ARG'}]},
                    {player_list_path: '/tournaments/1166/philly/2026/player-list', week,
                        name: 'Philadelphia', level: 'WTA 125', verified: {main: true},
                        main: [{id: '90002', name: 'Fixture Manual', country: 'ARG'}]},
                ]};
                window.readSharedWtaSnapshot = async resource => resource === 'rankings' ? pendingRankings : entryLists;
                window.readLiveItfSchedule = async () => [
                    {key: itf, name: 'W15 Lima', start_date: week, country: 'PER', surface: 'Clay',
                        level: 'W15', type: 'QS', complete: true, players: [{id: '91001', name: 'RANKED, Fixture'}]},
                    {key: 'w-itf-ita-2026-144', name: 'W35 New Event', start_date: week, country: 'ITA',
                        level: 'W35', type: 'MDS', complete: true, players: [{id: '91002', name: 'LATE, Fixture'}]},
                    {key: empty, name: 'W15 Empty', start_date: week, country: 'FRA', surface: 'Clay',
                        level: 'W15', type: 'MDS', complete: true, players: []},
                ];
                switchTab('upcoming');
                const refresh = window.refreshSchedule();
                const table = () => Array.from(document.querySelectorAll('#tb tr')).map(row => [
                    row.dataset.name, Array.from(row.querySelectorAll('.calendar-tournament'))
                        .map(label => label.textContent.replace(/\s+/g, ' ').trim())]);
                const beforeRankings = table().map(([name, labels]) =>
                    [name, labels.filter(label => label === 'Fixture Team Cup')]).filter(([, labels]) => labels.length);
                finishRankings(null);
                await refresh;
                const weeks = document.querySelectorAll('#schedule-table th.col-week').length;
                const qualifyingWeek = [...document.querySelectorAll('#tb tr[data-name="fixture ranked"] .col-week')]
                    .findIndex(cell => cell.textContent.includes('Fixture Open (Q)'));
                const profileLinks = document.querySelectorAll('#tb td.col-name a[href^="player/"]').length;
                const rows = table();
                const previousRanking = _sharedRanking;
                const readSnapshot = window.readSharedWtaSnapshot;
                const savedData = window.WTARG_DATA;
                _sharedRanking = {date: today, players: [
                    {n: 'Fixture Ranked', c: 'ARG', r: 1, id: '90001'},
                    {n: 'Fixture Overseas', c: 'PER', r: 2, id: '90055'},
                    ...Array.from({length: 99}, (_, i) => ({n: 'Ranked ' + (i + 3), c: 'USA', r: i + 3})),
                ]};
                try {
                    const team = window.WTARG_DATA.manualTournaments.schedule[0];
                    window.WTARG_DATA = {...savedData, wtaSinglesWtn: {'90001': 4}};
                    const entries = [{player_id: '90001', wtn: 10}, {player_id: '90055', wtn: 16}];
                    manualEntryLists.set(wta, {players: entries});
                    const roster = teamRosterPlayers(team.players.filter(player => player.wta_id))
                        .map(player => ({...player, team: player.country, group: 'Group A'}));
                    manualEntryLists.delete(wta);
                    const entryRankDate = '2026-11-16';
                    const list = {id: team.id, teamRoster: true, players: roster, entryRankDate};
                    manualEntryLists.set(team.id, list);
                    const teamProfiles = profileSearchPlayers(_sharedRanking.players, [])
                        .filter(player => roster.some(member => member.name === player.name))
                        .map(player => player.key);
                    roster.push(
                        {name: 'Second Player', country: 'PER', group: 'Group A',
                            wta_id: '90056', type: 'MAIN', wtn: 6},
                        {name: 'Unranked Player', country: 'PER', group: 'Group A', wta_id: '90058', type: 'MAIN'},
                        {name: 'Other Group', country: 'USA', group: 'Group B', wta_id: '90057', type: 'MAIN'});
                    const ids = ['90055', '90001', '90057', '90056'];
                    const entryRankings = {
                        date: entryRankDate, rows: Array.from({length: 1000}, (_, i) => ({
                            id: ids[i] || String(i), rank: i + 1, points: 1000 - i,
                            name: 'Ranking Fixture', country: 'ARG', dob: '2000-01-01',
                        })),
                    };
                    window.readSharedWtaSnapshot = async resource =>
                        resource === entryRankDate ? entryRankings : readSnapshot(resource);
                    await loadTeamRanks(list);
                    const teamGm = entryTournamentGm(roster, team.id).toFixed(1);
                    const tableBody = document.createElement('tbody');
                    tableBody.innerHTML = teamRosterRows(roster);
                    const teamRows = [...tableBody.rows].map(row => row.cells.length === 1 ? row.textContent :
                        [row.cells[0].textContent, row.querySelector('a').textContent, row.cells[2].textContent]);
                    document.getElementById('schedule-scope').click();
                    await window.refreshSchedule();
                    const first = table();
                    document.querySelector('.schedule-pagination button:last-child').click();
                    const second = table();
                    document.querySelector('.schedule-pagination button:first-child').click();
                    const returned = table().length;
                    document.getElementById('schedule-scope').click();
                    const all = {size: first.length, overseas: first[1], second, returned, restored: table().length};
                    return {beforeRankings, rows, weeks, qualifyingWeek, profileLinks, all,
                        teamProfiles, teamRows, teamGm};
                } finally {
                    manualEntryLists.delete('fixture-team-cup');
                    window.WTARG_DATA = savedData;
                    window.readSharedWtaSnapshot = readSnapshot;
                    _sharedRanking = previousRanking;
                }
            })().then(done).catch(error => done({error: String(error)}));
        ''')
        assert schedule_updates == {
            "teamGm": "8.0",
            "teamProfiles": ["wta:90001", "wta:90055"],
            "teamRows": [
                "Group A",
                ["1", "Fixture Overseas", "1"],
                ["2", "Fixture Ranked", "2"],
                ["3", "Second Player", "4"],
                ["4", "Unranked Player", "-"],
                "Group B",
                ["1", "Other Group", "3"],
            ],
            "beforeRankings": [
                ["fixture ranked", ["Fixture Team Cup", "Fixture Team Cup"]],
                ["fixture team player", ["Fixture Team Cup", "Fixture Team Cup"]],
            ],
            "rows": [
                ["fixture ranked", ["Fixture Open (Q)", "Fixture Team Cup", "W15 Lima (Q)",
                                    "WTA 125 Fixture Open", "Fixture Team Cup"]],
                ["fixture late", ["W35 New Event"]],
                ["fixture team player", ["Fixture Team Cup", "Fixture Team Cup"]],
            ],
            "weeks": 4,
            "qualifyingWeek": 0,
            "profileLinks": 3,
            "all": {
                "size": 100,
                "overseas": ["fixture overseas", ["Fixture Open (Q)", "Fixture Team Cup", "Fixture Team Cup"]],
                "second": [
                    ["ranked 101", []],
                    ["fixture late", ["W35 New Event"]],
                    ["fixture team player", ["Fixture Team Cup", "Fixture Team Cup"]],
                ],
                "returned": 100,
                "restored": 3,
            },
        }

        driver.execute_script("switchTab('tournaments')")
        live_draw = driver.execute_async_script('''
            const done = arguments[arguments.length - 1];
            (async () => {
                const key = 'w-itf-arg-2026-100';
                const drawKey = key + '|MDS';
                const result = {round: 1, slot: 0, winner: '801', loser: '999', score: '64 62'};
                const snapshot = {fetched_at: '2026-12-06T18:00:00Z', matches: [result]};
                window.readLiveDrawResults = async () => snapshot;
                drawsData[drawKey] = {draw_size: 2, num_rounds: 1, round_labels: ['Final'], matches: [],
                    players: [{pos: 1, itf_id: '800', name: 'ALFA, Ana', country: 'ARG'},
                              {pos: 2, itf_id: '801', name: 'BETA, Bea', country: 'ITA'}]};
                currentDrawTKey = key;
                currentDrawType = 'MDS';
                await refreshLiveDraw();
                const winner = () => document.querySelector('#draw-bracket .draw-player.winner .name')?.textContent;
                const mismatch = winner() || '';
                window.readLiveDrawResults = async () => ({fetched_at: '2026-12-06T18:01:00Z',
                    matches: [{...result, loser: '800'}]});
                liveDraws.get(drawKey).checked = 0;
                await refreshLiveDraw();
                return {mismatch, winner: winner(), scores: [...document.querySelectorAll(
                    '#draw-bracket .draw-player.winner .set-score')].map(cell => cell.textContent)};
            })().then(done).catch(error => done({error: String(error)}));
        ''')
        assert live_draw == {"mismatch": "", "winner": "BETA, Bea", "scores": ["6", "6"]}

        catalogue = driver.execute_async_script('''
            const done = arguments[arguments.length - 1];
            (async () => {
                const key = 'w-itf-per-2026-101';
                const select = document.getElementById('draws-tournament-select');
                const fallback = new Option('Published WTA tournament', 'published-wta');
                select.appendChild(fallback);
                const event = {key, name: 'W15 Live Lima', country: 'PER', start_date: '2026-12-07',
                    end_date: '2026-12-13', types: ['QS']};
                window.WTARG_DATA = {...window.WTARG_DATA, itfSinglesWtn: {'800': 11.04}};
                const readSnapshot = window.readSharedWtaSnapshot;
                window.readSharedWtaSnapshot = resource => resource === 'itfEntries'
                    ? Promise.resolve({schema_version: 1, saved_at: '2026-12-07', models: [{
                        key, players: [{player_id: '801', wtn: '12.30'}],
                    }]}) : readSnapshot(resource);
                window.readLiveItfDraws = async () => [{...event}];
                window.readLiveDrawResults = async () => ({fetched_at: '2026-12-07T08:00:00Z', matches: [],
                    draw: {draw_size: 2, num_rounds: 1, round_labels: ['Final'], matches: [],
                        players: [{pos: 1, name: 'ALFA, Ana', itf_id: '800', country: 'ARG'},
                                  {pos: 2, name: 'BETA, Bea', itf_id: '801', country: 'ITA'}]}});
                const types = () => [...document.querySelectorAll('.draw-type-btn')].map(button => button.dataset.type);
                liveItfCatalogueCheck = null;
                await restoreDrawsUrlState(new URLSearchParams({t: key, type: 'QS', wtn: ''}));
                const ratings = () => [...document.querySelectorAll('#draw-bracket .draw-player-wtn')]
                    .map(el => el.textContent);
                const qualifying = {selection: select.value, types: types()};
                event.types = ['QS', 'MDS'];
                liveItfCatalogueCheck = null;
                await refreshLiveItfCatalogue();
                document.querySelector('.draw-type-btn[data-type="MDS"]').click();
                await new Promise(resolve => setTimeout(resolve, 0));
                const main = {name: document.getElementById('draws-tournament-current').textContent,
                    types: types(), ratings: ratings(),
                    players: [...document.querySelectorAll('#draw-bracket .draw-player .name')]
                        .map(player => player.textContent)};
                window.readSharedWtaSnapshot = readSnapshot;
                window.readLiveItfDraws = async () => [];
                liveItfCatalogueCheck = null;
                await refreshLiveItfCatalogue();
                const expired = !Array.from(select.options).some(option => option.value === key);
                const wta = 'https://www.wtatennis.com/tournaments/90150/fixture-open/2026/player-list';
                window.readLiveDrawCatalogue = async source => source === 'wta' ? [
                    {...event, key: wta, name: 'Live WTA Draw', types: ['QS', 'MDS', 'MDD']},
                ] : [];
                liveItfCatalogueCheck = null;
                await restoreDrawsUrlState(new URLSearchParams({t: wta, type: 'QS'}));
                return {qualifying, main, expired, fallback: fallback.isConnected,
                    wta: {selected: select.value === wta, types: types()}};
            })().then(done).catch(error => done({error: String(error)}));
        ''')
        assert catalogue == {
            "qualifying": {"selection": "w-itf-per-2026-101", "types": ["QS"]},
            "main": {"name": "W15 Live Lima", "types": ["QS", "MDS"], "players": ["ALFA, Ana", "BETA, Bea"],
                     "ratings": ["11.04", "12.30"]},
            "expired": True,
            "fallback": True,
            "wta": {"selected": True, "types": ["QS", "MDS", "MDD"]},
        }

        draw_weeks = driver.execute_script("""
            const event = {country: 'AUS', end_date: '2027-01-10', types: ['MDS']};
            const cup = {...event, key: 'https://www.wtatennis.com/tournaments/2084/united-cup/2027/player-list',
                name: 'United Cup', start_date: '2027-01-01', grouped: true};
            const brisbane = {...event, key: 'https://www.wtatennis.com/tournaments/800/brisbane/2027/player-list',
                name: 'WTA 500 Brisbane', start_date: '2027-01-03'};
            const itf = {...event, key: 'w-itf-tun-2026-048', name: 'W15 Monastir', country: 'TUN',
                start_date: '2026-12-28', end_date: '2027-01-03'};
            applyLiveDrawCatalogue([itf], [cup, brisbane]);
            const options = [...document.getElementById('draws-tournament-select').options];
            const weeks = [itf, cup, brisbane].map(t => options.find(o => o.value === t.key).parentElement.label);
            const bracket = document.getElementById('draw-bracket');
            bracket.replaceChildren();
            showExtraMatches({players: [], extra: []}, bracket);
            const borders = [...bracket.querySelectorAll('.draw-pending')]
                .map(row => getComputedStyle(row).borderBottomWidth);
            return {weeks, borders};
        """)
        assert draw_weeks["weeks"] == ["WEEK OF DECEMBER 28", "WEEK OF JANUARY 4", "WEEK OF JANUARY 4"]
        assert draw_weeks["borders"] == ["1px"] * 7

        acceptance = driver.execute_script(r'''
            const key = 'w-itf-fra-2027-011';
            applySharedItfEntries({schema_version: 1, saved_at: new Date().toISOString(), models: [{
                key, name: 'W35 Petit-Bourg (Guadeloupe - Carribean Islands)', level: 'W35', country: 'FRA',
                startDate: '2027-01-18',
                deadline: '2026-12-02',
                players: [
                    {name: 'Fixture Entrant', type: 'MAIN', player_id: '98901', country: 'ARG', wtn: '12.30'},
                    {name: 'Fixture Saved', type: 'MAIN', player_id: '800', country: 'ARG', wtn: '-'},
                ],
                withdrawals: [{name: 'Fixture Withdrawal', player_id: '98902', country: 'ITA', type: 'QUAL',
                    pos: '2', date: '2026-12-03', rank: '333'}],
            }]});
            const menu = document.querySelector(`.entry-menu-item[data-key="${key}"]`);
            const table = document.createElement('tbody');
            renderEntryWithdrawals(key, table);
            return {name: entryMenuNameForItem(menu),
                flag: menu.querySelector('.entry-menu-flag img')?.getAttribute('src'),
                country: menu.dataset.country, wtn: entryPlayers(key).map(p => p.wtn),
                withdrawal: table.rows[0].cells[0].textContent};
        ''')
        assert acceptance == {
            "name": "W35 Petit-Bourg", "flag": "data/flags/glp.svg", "country": "GLP",
            "wtn": ["12.30", 11.04], "withdrawal": "2-Q",
        }

        live_views = driver.execute_async_script(r'''
            const done = arguments[arguments.length - 1];
            (async () => {
                const now = new Date();
                const today = new Intl.DateTimeFormat('en-CA', {timeZone: 'Europe/Madrid', year: 'numeric',
                    month: '2-digit', day: '2-digit'}).format(now);
                const day = offset => new Date(Date.parse(today) + offset * 86400000).toISOString().slice(0, 10);
                const event = {key: 'itf:w-itf-arg-2026-148', name: 'W35 Live Planner', level: 'W35',
                    startDate: day(14), endDate: day(20), country: 'ARG', surface: 'Clay'};
                const player = {name: 'Fixture Pro', id: '800990001', country: 'ARG', surname: 'Pro'};
                const partner = {name: 'Fixture Ace', id: '800990002', country: 'ARG', surname: 'Ace'};
                const opponent = {name: 'Fixture Opponent', id: '800990003', country: 'ITA'};
                const basis = {rankingFacts: [[player.name, '', '', '2004']], schedules: {
                    periods: [{from: '1980-01-01', to: '2099-12-31', itf: 'current'}], exceptions: [],
                    profiles: {current: [{category: 'W35', draw: 32, R16: 1, QR1: 0}]},
                }};
                window.WTARG_DATA.milestones.liveInputs = basis;
                window.readSharedWtaSnapshot = async resource => ({
                    itfCalendar: {schema_version: 1, from: day(0), to: day(100),
                        fetched_at: now.toISOString(), items: [event]},
                    itfProfiles: {schema_version: 1, profiles: {[player.id]: {year: 2005, name: player.name}}},
                    argRankingWeeks: {players: [{id: '97999', name: player.name, first: day(-1), last: day(-1)}]},
                    bjkc: {schema_version: 1, saved_at: now.toISOString(), ties: [{key: 'W-FC-FIXTURE-ONLY',
                        title: 'Fixture Cup', country: 'ITA', date: today, opponent: 'Italy',
                        matches: [
                            {id: 'fixture-double', order: 1, date: today, started: now.toISOString(),
                                result: 'W', score: '6-4 6-4', players: [player, partner], opponents: [opponent]},
                            {id: 'fixture-single', order: 2, date: today, result: 'L', score: '4-6 4-6',
                                players: [player], opponents: [opponent]},
                            {id: 'fixture-unplayed', order: 3, date: today, result: 'W', score: '',
                                players: [partner], opponents: [opponent]},
                        ]}]},
                }[resource] || null);
                window.loadMatchHistory = async () => [{MATCH_TYPE: 'ITF', CATEGORY: 'W35', DRAW: 'M', DATE: today,
                    TOURNAMENT: 'W35 Existing Result', TOURNAMENT_ID: '333333', ROUND: '1st Round', SCORE: '6-4 6-4',
                    _winnerName: player.name, _winnerCountry: 'ARG', _winnerId: player.id, _loserName: opponent.name,
                    _loserId: opponent.id, _loserCountry: 'ITA', _mainDrawSize: 32}];
                switchTab('planner');
                await window.initPlanner();
                const planner = window.WTARG_DATA.planner.events.some(item => item.sourceId === 'w-itf-arg-2026-148');
                history.replaceState(null, '', '/player/?id=all&view=firsts');
                switchTab('player');
                await window.refreshMilestones();
                const metric = document.getElementById('milestones-historical-metric');
                metric.value = 'proWin';
                metric.dispatchEvent(new Event('change'));
                const first = document.querySelector('#profile-firsts .player-link')?.textContent;
                const career = await window.getProfileCareer({...player, aliases: []}, await loadMatchHistory());
                switchTab('fedbcup');
                await refreshFedBjk();
                const newTie = document.querySelector('[data-tie-key="W-FC-FIXTURE-ONLY"]');
                const results = newTie?.querySelectorAll('[data-result="W"]').length;
                const debuts = [...document.querySelectorAll('[data-live-debut]')].map(row => row.cells[1].textContent);
                document.getElementById('fedbcup-player-filter').value = partner.name;
                filterFedBjk();
                document.getElementById('fedbcup-records-toggle').click();
                const records = {};
                for (const table of document.querySelectorAll('#fedbcup-records table')) {
                    records[table.dataset.record] = Object.fromEntries([...table.tBodies[0].rows].map(row =>
                        [row.cells[1].textContent, row.cells[2].textContent]));
                }
                return {planner, livePoints: career?.livePoints, first, results, debuts, records};
            })().then(done).catch(error => done({error: String(error)}));
        ''')
        assert live_views == {
            "planner": True, "livePoints": 1, "first": "Fixture Pro", "results": 1,
            "debuts": ["Fixture Ace Debuted together", "Fixture Pro Debuted together"],
            "records": {
                "total": {"Fixture Ace": "1–0", "Fixture Pro": "1–1"},
                "singles": {"Fixture Pro": "0–1"},
                "doubles": {"Fixture Ace": "1–0", "Fixture Pro": "1–0"},
                "ties": {"Fixture Ace": "1", "Fixture Pro": "1"},
            },
        }

        driver.get(f"http://127.0.0.1:{server.server_port}/app.html?outage=1#rankings")
        saved_views = driver.execute_async_script(r'''
            const done = arguments[arguments.length - 1];
            (async () => {
                await window.__WTARG_APP_READY__;
                document.querySelector('meta[name=wtarg-api]').content = location.origin;
                const now = new Date();
                const today = new Intl.DateTimeFormat('en-CA', {timeZone: 'Europe/Madrid', year: 'numeric',
                    month: '2-digit', day: '2-digit'}).format(now);
                const key = 'w-itf-per-2026-003', matchId = 'outage-history';
                const drawPath = '/wtarg/v1/draw-results/itf/' + key + '/QS';
                const draw = {fetched_at: now.toISOString(), matches: [{winner: 'One', loser: 'Two', score: '6-4'}]};
                const saved = {
                    '/data/rankings': {date: '2026-07-27', rows: [{name: 'Saved Ranked Player'}]},
                    '/data/wta-calendar': {schema_version: 2, fetched_at: now.toISOString(),
                        items: [{city: 'Saved Calendar City'}]},
                    '/wtarg/v1/itf-draws': {tournaments: [{key, name: 'W35 Lima', country: 'PER',
                        start_date: today, end_date: today, types: ['QS']}]},
                    '/wtarg/v1/match-history': {through: now.toISOString(), events: [{scope: key, rows: [
                        {MATCH_TYPE: 'ITF', TOURNAMENT_ID: '123', DATE: today,
                            SCORE: '6-4', _matchId: matchId, _winnerCountry: 'ARG'},
                    ]}]},
                };
                const originalFetch = window.fetch;
                const json = body => new Response(JSON.stringify(body),
                    {headers: {'Content-Type': 'application/json'}});
                let drawLive = true;
                window.fetch = async (target, options) => {
                    const path = new URL(target, document.baseURI).pathname;
                    if (path === drawPath && drawLive) return json({snapshot: draw});
                    if (path.startsWith('/data/live/')) {
                        const snapshot = saved[path.slice('/data/live'.length, -'.json'.length)];
                        if (snapshot) return json({saved_at: now.toISOString(), snapshot});
                        throw new TypeError('Fixture website copy unavailable');
                    }
                    if (path in saved || path === drawPath) {
                        throw new TypeError('Fixture Worker unavailable');
                    }
                    return originalFetch(target, options);
                };
                const [rankings, calendar, catalogue, history, receivedDraw] = await Promise.all([
                    window.readSharedWtaSnapshot('rankings'), window.readSharedWtaSnapshot('calendar'),
                    window.readLiveItfDraws(), window.readLiveMatchHistory(), window.readLiveDrawResults(key, 'QS'),
                ]);
                drawLive = false;
                const rememberedDraw = await window.readLiveDrawResults(key, 'QS');
                return {
                    rankings: rankings?.rows[0]?.name, calendar: calendar?.items[0]?.city,
                    catalogue: catalogue?.[0]?.key, history: history?.[0]?._matchId,
                    rememberedDraw: receivedDraw?.matches[0]?.score === '6-4' &&
                        rememberedDraw?.matches[0]?.score === '6-4',
                };
            })().then(done).catch(error => done({error: String(error)}));
        ''')
        assert saved_views == {
            "rankings": "Saved Ranked Player", "calendar": "Saved Calendar City", "catalogue": "w-itf-per-2026-003",
            "history": "outage-history", "rememberedDraw": True,
        }

        # Check a two-week United Cup with only match history, without an archive end date.
        driver.get(profile_url)
        wait.until(expected_conditions.visibility_of_element_located((By.ID, "profile-history-results")))
        united_cup_drop = driver.execute_script('''
            const firstWeek = _rtgsShiftDays(_rtgs_monday(madridToday.format(new Date())), 7);
            const cup = {MATCH_TYPE: 'WTA', TOURNAMENT: 'United Cup', TOURNAMENT_ID: '9999',
                CATEGORY: 'WTA 500', TOURNAMENT_COUNTRY: 'AUS', DRAW: 'M', ROUND: 'Round Robin'};
            pointsDistribution.push({Description: 'United Cup', '1W_RR': 32});
            _rtgs_pointsLookup = null;
            profilePointsSelection = {key: 'POINTS FIXTURE', matches: [
                {...cup, DATE: _rtgsShiftDays(firstWeek, -367), _winnerKey: 'POINTS FIXTURE'},
                {...cup, DATE: _rtgsShiftDays(firstWeek, -366), _loserKey: 'POINTS FIXTURE'},
                {...cup, DATE: _rtgsShiftDays(firstWeek, -362), _loserKey: 'POINTS FIXTURE',
                    ROUND: 'Quarter-finals'},
            ]};
            const schedule = {...window.WTARG_DATA.schedule, weeks: [firstWeek], rows: []};
            window.WTARG_DATA = {...window.WTARG_DATA, schedule};
            window.setProfileSchedule({name: 'Points Fixture', country: 'ARG', aliases: []});
            const drop = document.querySelector('#profile-schedule tbody td .profile-schedule-drop');
            return drop?.textContent;
        ''')
        assert united_cup_drop == "-32 WTA 500 United Cup 1W-2L"

        messages = "\n".join(entry["message"] for entry in driver.get_log("browser"))
        assert "Uncaught" not in messages
    finally:
        driver.quit()
        server.shutdown()
        server.server_close()
        thread.join(timeout=5)
