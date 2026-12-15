(function () {
    'use strict';
    const params = new URLSearchParams(location.search);
    const key = params.get('t') || '';
    const page = document.querySelector('.content');
    const deck = document.querySelector('.courts');
    const picker = document.getElementById('date-picker');
    const source = document.querySelector('.source-link');
    const status = document.querySelector('.schedule-status');
    const pager = document.querySelector('.court-pager');
    const courtName = document.querySelector('.court-pager-name');
    const previous = document.querySelector('.court-previous');
    const next = document.querySelector('.court-next');
    const events = {
        WS: 'Women’s Singles', WD: 'Women’s Doubles', WSQ: 'Women’s Singles Qualifying',
        MS: 'Men’s Singles', MD: 'Men’s Doubles', MSQ: 'Men’s Singles Qualifying',
    };
    const timing = {
        followed: 'Followed by', after: 'AR', before: 'NB', after_before: 'AR NB',
        after_tba: 'AR TBA', tba: 'TBA',
    };
    let language = document.documentElement.lang;
    try { language = localStorage.getItem('wtarg-language') || language; } catch (_) {}
    if (params.get('lang') === 'es' || params.get('lang') === 'en') language = params.get('lang');
    language = language === 'es' ? 'es' : 'en';
    let tournament = null;
    let date = '';
    let courts = [];
    let selected = 0;
    let error = '';

    function translate(value) {
        return window.WTARG_TRANSLATIONS?.[language]?.[value] || value;
    }

    function node(tag, className = '', text) {
        const element = document.createElement(tag);
        if (className) element.className = className;
        if (text !== undefined) element.textContent = text;
        return element;
    }

    function flag(country, className) {
        if (!/^[a-z]{2}$/.test(country || '')) return null;
        const image = node('img', className);
        image.src = 'https://purecatamphetamine.github.io/country-flag-icons/3x2/' + country.toUpperCase() + '.svg';
        image.alt = '';
        return image;
    }

    function officialUrl(value) {
        try {
            const url = new URL(value);
            if (url.origin === 'https://wtafiles.wtatennis.com' &&
                /^\/pdf\/draws\/\d{4}\/\d+\/OP\.pdf$/.test(url.pathname)) return url;
            if (url.origin === 'https://www.world.tennis' && (
                /^\/en\/tournament\/[\w-]+\/[a-z]{3}\/\d{4}\/w-itf-[\w-]+\/order-of-play\/$/.test(url.pathname) ||
                (url.pathname === '/en/tournament/order-of-play/print/' &&
                    /^\d+$/.test(url.searchParams.get('tournamentid')) &&
                    /^\d+$/.test(url.searchParams.get('orderOfPlayDayId')))
            )) return url;
        } catch (_) {}
        return null;
    }

    function formatDate(value) {
        return new Intl.DateTimeFormat(language === 'es' ? 'es-AR' : 'en-GB', {
            weekday: 'long', day: 'numeric', month: 'long', year: 'numeric', timeZone: 'UTC',
        }).format(new Date(value + 'T12:00:00Z'));
    }

    function courtLabel(name) {
        const number = /^Court (\d+)$/.exec(name);
        return number ? translate('Court') + ' ' + number[1] : translate(name);
    }

    function renderPlayer(player) {
        const line = node('span', 'player');
        const image = flag(player.flag, 'player-flag');
        if (image) line.append(image);
        const text = node('span', 'player-details');
        if (player.tag) text.append(node('span', 'player-status', '[' + player.tag + ']'), ' ');
        text.append(node('span', 'player-name', player.name));
        if (player.rank) text.append(' ', node('span', 'player-ranking', '(#' + player.rank + ')'));
        line.append(text);
        return line;
    }

    function renderMatch(match) {
        const item = node('li', 'match');
        const heading = node('header', 'match-heading');
        const summary = node('p');
        const prefix = timing[match.timing];
        if (prefix) summary.append(translate(prefix));
        if (match.time) {
            const hour = node('time', '', match.time);
            hour.dateTime = match.time;
            summary.append(prefix ? ' ' : '', hour);
        }
        if (summary.textContent) summary.append(' – ');
        summary.append(translate(events[match.event] || match.event));
        if (match.round) summary.append(' · ', match.round);
        heading.append(summary);
        const body = node('div', 'match-body');
        if (match.teams?.length === 2) {
            const matchup = node('div', 'matchup');
            match.teams.forEach((players, index) => {
                if (index) matchup.append(node('span', 'versus', 'vs'));
                const team = node('div', 'team');
                team.append(...players.map(renderPlayer));
                matchup.append(team);
            });
            body.append(matchup);
        } else {
            body.append(node('span', 'match-label', translate('Men’s Match')));
        }
        item.append(heading, body);
        return item;
    }

    function showCourt(index) {
        if (!courts.length) return;
        courts[selected]?.classList.remove('current-court');
        selected = (index + courts.length) % courts.length;
        const court = courts[selected];
        court.classList.add('current-court');
        courtName.textContent = court.querySelector('h2').textContent;
    }

    function render() {
        document.documentElement.lang = language;
        document.title = translate('Order of Play') + ' · WTARG';
        document.querySelectorAll('[data-label]').forEach(label => {
            label.textContent = translate(label.dataset.label);
        });
        const otherLanguage = language === 'es' ? 'English' : 'Español';
        document.querySelectorAll('.schedule-language').forEach(button => {
            button.textContent = language === 'es' ? 'EN' : 'ES';
            button.setAttribute('aria-label', otherLanguage);
        });
        document.querySelector('.draws-link').href = '../draws/?' + new URLSearchParams({ t: key });
        pager.setAttribute('aria-label', translate('Switch courts'));
        previous.setAttribute('aria-label', translate('Previous court'));
        next.setAttribute('aria-label', translate('Next court'));
        picker.setAttribute('aria-label', translate('Schedule date'));

        const day = tournament?.days.find(item => item.date === date);
        document.getElementById('tournament-name').textContent = tournament?.name || params.get('name') || '';
        const icon = document.querySelector('.tournament-flag');
        const image = flag(tournament?.flag);
        if (image) icon.src = image.src;
        icon.hidden = !image;
        document.getElementById('schedule-day').hidden = !day;
        const time = document.getElementById('schedule-date');
        time.textContent = day ? formatDate(day.date) : '';
        if (day) time.dateTime = day.date;
        const url = officialUrl(day?.pdf) || officialUrl(tournament?.source) || officialUrl(params.get('source'));
        source.hidden = !url;
        if (url) {
            source.href = url.href;
            const print = url.hostname === 'wtafiles.wtatennis.com' ||
                url.pathname === '/en/tournament/order-of-play/print/';
            source.setAttribute('aria-label', translate(print ? 'Official schedule PDF' : 'Official schedule'));
            document.getElementById('source-name').textContent = print ? 'PDF' : translate('Official schedule');
        }
        picker.replaceChildren(...(tournament?.days || []).map(item => new Option(formatDate(item.date), item.date)));
        picker.hidden = picker.options.length < 2;
        picker.value = date;
        status.hidden = Boolean(day?.courts.length);
        status.textContent = translate(error || 'No order of play has been published for this tournament.');
        courts = (day?.courts || []).map((court, index) => {
            const section = node('section', 'court');
            const header = node('header', 'court-heading');
            const name = node('h2', '', courtLabel(court.name));
            name.id = 'court-title-' + index;
            section.setAttribute('aria-labelledby', name.id);
            header.append(name);
            const matches = node('ol', 'matches');
            matches.setAttribute('role', 'list');
            matches.append(...court.matches.map(renderMatch));
            section.append(header, matches);
            return section;
        });
        deck.replaceChildren(...courts);
        page.classList.toggle('court-paging', courts.length > 1);
        deck.classList.toggle('one-court', courts.length === 1);
        showCourt(Math.min(selected, courts.length - 1));
    }

    previous.addEventListener('click', () => showCourt(selected - 1));
    next.addEventListener('click', () => showCourt(selected + 1));
    picker.addEventListener('change', () => {
        date = picker.value;
        selected = 0;
        render();
        picker.focus();
    });
    document.querySelectorAll('.schedule-language').forEach(button => button.addEventListener('click', () => {
        language = language === 'es' ? 'en' : 'es';
        try { localStorage.setItem('wtarg-language', language); } catch (_) {}
        params.set('lang', language);
        history.replaceState(null, '', '?' + params);
        render();
    }));

    async function init() {
        try {
            const response = await fetch('../assets/order-of-play.json');
            if (!response.ok) throw new Error('Schedule asset unavailable');
            const data = await response.json();
            tournament = Object.hasOwn(data, key) ? data[key] : null;
            const dates = tournament?.days || [];
            const today = new Date().toLocaleDateString('sv-SE', { timeZone: tournament?.timeZone });
            date = (dates.find(day => day.date >= today) || dates.at(-1))?.date || '';
        } catch (_) {
            error = 'Order of play could not be loaded.';
        }
        render();
    }
    void init();
})();
