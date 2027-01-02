(function () {
    'use strict';

    var ANALYTICS_ENDPOINT = 'https://script.google.com/macros/s/AKfycbzPF0VRKkJawXA5bCfiu0122ku_X76g_-zAMvSXsa5hMNnLllpFPLN85HU3VN8BrWVT/exec';
    var COUNTRY_ENDPOINT = 'https://api.country.is/';
    var historyFilters = ['surface', 'round', 'result', 'year', 't', 'category', 'opp', 'oppcountry',
        'entry', 'seed', 'asrank', 'asmode', 'vsrank', 'vsmode'];
    var ANALYTICS_FILTER_PARAMS = {
        home: [],
        player: ['player', 'id', 'view', 'cutoff', 'metric'].concat(historyFilters),
        entrylists: ['t', 'prio', 'view', 'wtn'],
        tournaments: ['view', 'archive', 't', 'type', 'round', 'wtn', 'year', 'level', 'surface', 'region', 'sort', 'page'],
        calendar: ['view', 'level', 'continent', 'surface', 'changes', 'q', 'scope', 'page',
            'player', 'starting', 'ending', 'compare', 'schedule', 'target', 'results'],
        rankings: ['q', 'scope', 'mode', 'date'],
        fedbcup: ['view', 'player', 'captain', 'oppcountry', 'surface']
    };
    var ANALYTICS_PAGES = new Set(Object.keys(ANALYTICS_FILTER_PARAMS));
    var appRouting = typeof _currentTabName !== 'undefined';
    var SAFE_FILTER_VALUE_RE = /^[a-z0-9][a-z0-9,.~:-]*$/;
    var MAX_FILTER_VALUE_LENGTH = 160;
    var MAX_CONTENT_ID_LENGTH = 1024;
    var lastTrackedUrl = '';
    var countryPromise = null;

    function analyticsSlug(value) {
        return (value == null ? '' : String(value))
            .normalize('NFD')
            .replace(/[\u0300-\u036f]/g, '')
            .toLowerCase()
            .replace(/[^a-z0-9]+/g, '-')
            .replace(/^-+|-+$/g, '')
            .replace(/-+/g, '-')
            .slice(0, 80);
    }

    function profileAnalyticsParams(params, route) {
        var result = new URLSearchParams();
        var key = route?.key || params.get('id') || '';
        if (key === 'all') {
            result.set('player', 'all-argentine-players');
            result.set('id', 'all');
        } else {
            // Only use a public directory name. A shared URL can contain arbitrary text.
            var player = typeof playerDirectory !== 'undefined'
                ? playerDirectory.resolve(params.get('name') || '', {key: key}) : null;
            if (player) {
                var name = player.presentation_name || player.display_name || player.wta_name || player.itf_name;
                result.set('player', analyticsSlug(name));
                key = player.wta_id ? 'wta:' + player.wta_id : player.player_key;
            }
            if (/^(wta|itf|bjkc):[0-9]{1,15}$/.test(key)) result.set('id', key);
        }
        var secondary = key === 'all' ? 'firsts' : 'points';
        var view = !result.has('id') ? 'select' : params.get('view') === secondary ? secondary : 'history';
        result.set('view', view);
        if (view === 'points' && params.has('cutoff')) result.set('cutoff', params.get('cutoff'));
        if (view === 'firsts' && params.has('metric')) result.set('metric', params.get('metric'));
        if (view === 'history') {
            for (var field of historyFilters) {
                if (params.has(field)) result.set(field, params.get(field));
            }
        }
        return result;
    }

    function canonicalFilterContentId(url, pageType, route) {
        var allowedKeys = ANALYTICS_FILTER_PARAMS[pageType] || [];
        var params = pageType === 'player' ? profileAnalyticsParams(url.searchParams, route) : url.searchParams;
        if (pageType === 'calendar') {
            var view = params.get('view');
            params.set('view', view === 'schedule' || view === 'planner' ? view : 'calendar');
        }
        if (pageType === 'tournaments') {
            params.set('view', params.has('archive') ? 'archive' : 'current');
        }
        var parts = [];
        allowedKeys.forEach(function (key) {
            var value = (params.get(key) || '').trim().toLowerCase();
            if (key === 'wtn' && params.has(key)) value = '1';
            if (!value || value.length > MAX_FILTER_VALUE_LENGTH || !SAFE_FILTER_VALUE_RE.test(value)) return;
            parts.push(key + '=' + value);
        });
        var contentId = parts.join('&');
        return contentId.length <= MAX_CONTENT_ID_LENGTH ? contentId : '';
    }

    function normalizedAggregatePage(pageOverride) {
        var url;
        try {
            url = new URL(pageOverride || location.href, location.href);
        } catch (error) {
            url = new URL(location.href);
        }

        var segments = url.pathname.split('/').filter(Boolean);
        if (segments[segments.length - 1] === 'index.html') segments.pop();
        var pageType = segments.length ? segments[segments.length - 1].toLowerCase() : 'home';
        var route = typeof playerRoute === 'function' ? playerRoute(url.pathname) : null;
        if (route) pageType = 'player';
        if (pageType === 'app.html' || pageType === 'index.html') pageType = '';
        var hashTab = (url.hash || '').replace(/^#/, '').split(/[?&/]/)[0].toLowerCase();
        if (ANALYTICS_PAGES.has(hashTab) || ['upcoming', 'planner', 'draws'].includes(hashTab)) pageType = hashTab;
        if (pageType === 'upcoming' || pageType === 'planner') {
            url.searchParams.set('view', pageType === 'upcoming' ? 'schedule' : 'planner');
            pageType = 'calendar';
        }
        if (pageType === 'draws') pageType = 'tournaments';
        if (!ANALYTICS_PAGES.has(pageType)) pageType = 'home';
        var contentId = canonicalFilterContentId(url, pageType, route);
        return { page_type: pageType, content_id: contentId };
    }

    function isLikelyAutomatedVisit() {
        var userAgent = (navigator.userAgent || '').toString();
        return navigator.webdriver === true
            || /(bot|crawler|spider|crawling|headlesschrome|lighthouse|google-inspectiontool|pagespeed)/i.test(userAgent);
    }

    function analyticsOptedOut() {
        return navigator.globalPrivacyControl === true || navigator.doNotTrack === '1';
    }

    function countryNameFromCode(value) {
        var code = (value == null ? '' : String(value)).trim().toUpperCase();
        if (!/^[A-Z]{2}$/.test(code)) return 'Unknown';
        try {
            if (typeof Intl !== 'undefined' && Intl.DisplayNames) {
                return new Intl.DisplayNames(['en'], { type: 'region' }).of(code) || code;
            }
        } catch (error) {}
        return code;
    }

    function lookupCountry() {
        var controller = typeof AbortController !== 'undefined' ? new AbortController() : null;
        var timeout = controller ? setTimeout(function () { controller.abort(); }, 3500) : null;
        var options = {
            credentials: 'omit',
            cache: 'no-store',
            referrerPolicy: 'no-referrer'
        };
        if (controller) options.signal = controller.signal;

        return fetch(COUNTRY_ENDPOINT, options)
            .then(function (response) {
                if (!response.ok) throw new Error('Country lookup failed');
                return response.json();
            })
            .then(function (data) {
                if (timeout) clearTimeout(timeout);
                return countryNameFromCode(data && data.country);
            })
            .catch(function () {
                if (timeout) clearTimeout(timeout);
                return 'Unknown';
            });
    }

    function getCountry() {
        if (!countryPromise) countryPromise = lookupCountry();
        return countryPromise;
    }

    async function postAggregatePage(country, pageType, contentId) {
        var response = await fetch(ANALYTICS_ENDPOINT, {
            method: 'POST',
            body: JSON.stringify({
                country: country,
                page_type: pageType,
                content_id: contentId
            }),
            mode: 'cors',
            credentials: 'omit',
            cache: 'no-store',
            referrerPolicy: 'no-referrer',
            keepalive: true
        });
        return response.json();
    }

    async function sendAggregatePage(page) {
        var country = await getCountry();
        var result = await postAggregatePage(country, page.page_type, page.content_id);
        // Older deployments use "draws". Only retry a rejection that precedes the sheet write.
        if (page.page_type === 'tournaments' && result.ok === false && result.error === 'Invalid analytics page_type') {
            result = await postAggregatePage(country, 'draws', page.content_id);
        }
        if (result.ok === false) console.warn('WTARG analytics rejected a visit:', result.error);
    }

    function trackVisit(pageOverride) {
        if (isLikelyAutomatedVisit() || analyticsOptedOut()) return;
        if (appRouting && (_urlStateApplying || _urlStateSwitching)) return;
        var url;
        try {
            url = new URL(pageOverride || location.href, location.href).href;
        } catch (error) {
            url = location.href;
        }
        var page = normalizedAggregatePage(url);
        // Equivalent profile URLs and private archive searches share one aggregate.
        if (page.page_type === 'player' || page.page_type === 'tournaments') {
            url = page.page_type + ':' + page.content_id;
        }
        if (lastTrackedUrl === url) return;
        sendAggregatePage(page).catch(function () {});
        lastTrackedUrl = url;
    }
    window.trackVisit = trackVisit;

    (function installUrlChangeVisitTracking() {
        function currentPage() {
            return location.pathname + location.search + (location.hash || '');
        }

        function trackAfterHistoryChange(previousPage) {
            var page = currentPage();
            if (page !== previousPage) trackVisit(page);
        }

        var originalPushState = history.pushState;
        var originalReplaceState = history.replaceState;

        history.pushState = function () {
            var previousPage = currentPage();
            var result = originalPushState.apply(this, arguments);
            trackAfterHistoryChange(previousPage);
            return result;
        };

        history.replaceState = function () {
            var previousPage = currentPage();
            var result = originalReplaceState.apply(this, arguments);
            trackAfterHistoryChange(previousPage);
            return result;
        };

        if (!appRouting) {
            window.addEventListener('popstate', function () { trackVisit(currentPage()); });
            window.addEventListener('hashchange', function () { trackVisit(currentPage()); });
        }
    }());

    // The app reports the final URL after redirects, player resolution and filter restoration.
    if (!appRouting) trackVisit();
}());
