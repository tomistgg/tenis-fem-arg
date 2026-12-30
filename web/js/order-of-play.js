(function () {
    'use strict';
    const view = document.getElementById('draw-order-of-play-view');
    const page = view.querySelector('.order-of-play-content');
    const deck = view.querySelector('.courts');
    const picker = document.getElementById('date-picker');
    const scheduleDate = document.getElementById('schedule-date');
    const source = view.querySelector('.source-link');
    const status = view.querySelector('.schedule-status');
    const courtName = view.querySelector('.court-pager-name');
    const previous = view.querySelector('.court-previous');
    const next = view.querySelector('.court-next');
    const events = {
        WS: 'Women’s Singles', WD: 'Women’s Doubles', WSQ: 'Women’s Singles Qualifying',
        MS: 'Men’s Singles', MD: 'Men’s Doubles', MSQ: 'Men’s Singles Qualifying',
    };
    const timing = {
        followed: 'Followed by', after: 'AR', before: 'NB', after_before: 'AR NB',
        after_tba: 'AR TBA', tba: 'TBA',
    };
    let catalogue = null;
    let currentKey = '';
    let fallbackSource = '';
    let tournament = null;
    let date = '';
    let courts = [];
    let selected = 0;
    let error = '';

    function translate(value) {
        return window.WTARG_I18N?.translate(value) || value;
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
        return new Intl.DateTimeFormat(document.documentElement.lang === 'es' ? 'es-AR' : 'en-GB', {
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
        const name = node('span', 'player-name', player.name);
        name.translate = false;
        const country = Object.keys(_iocToIso2).find(code => _iocToIso2[code] === player.flag);
        linkPlayerNode(name, player.name, {country});
        text.append(name);
        if (player.rank) text.append(' ', node('span', 'player-ranking', '(#' + player.rank + ')'));
        line.append(text);
        return line;
    }

    function renderTeam(players) {
        let team = node('div', 'team');
        const alternatives = players.some(player => player.alternative) ? node('div', 'team-alternatives') : null;
        alternatives?.append(team);
        for (const player of players) {
            if (player.alternative) {
                team = node('div', 'team');
                alternatives.append(node('span', 'versus', translate('OR')), team);
            }
            team.append(renderPlayer(player));
        }
        return alternatives || team;
    }

    function renderMatch(match) {
        const item = node('li', 'match');
        item.dataset.event = match.event;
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
                matchup.append(renderTeam(players));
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
        picker.setAttribute('aria-label', translate('Schedule date'));

        const days = tournament?.days || [];
        const day = days.find(item => item.date === date);
        const url = officialUrl(day?.pdf) || officialUrl(tournament?.source) || officialUrl(fallbackSource);
        source.hidden = !url;
        if (url) {
            source.href = url.href;
            const print = url.hostname === 'wtafiles.wtatennis.com' ||
                url.pathname === '/en/tournament/order-of-play/print/';
            source.setAttribute('aria-label', translate(print ? 'Official schedule PDF' : 'Official schedule'));
            document.getElementById('source-name').textContent = print ? 'PDF' : translate('Official schedule');
        }
        const showArrow = days.length > 1 && currentKey.startsWith('w-itf-');
        picker.replaceChildren(...days.map(item => {
            const label = formatDate(item.date) + (showArrow && item.date === date ? ' ▾' : '');
            return new Option(label, item.date);
        }));
        picker.hidden = days.length < 2;
        picker.value = date;
        scheduleDate.hidden = !day || !picker.hidden;
        if (day) {
            scheduleDate.dateTime = day.date;
            scheduleDate.textContent = formatDate(day.date);
        }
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
    window.addEventListener('wtarg-language-change', () => {
        if (currentKey) render();
    });

    function loadCatalogue() {
        if (!catalogue) {
            catalogue = Promise.resolve(window.readLiveOrderOfPlay?.()).then(async live => {
                if (live) return live;
                const response = await fetch('assets/order-of-play.json');
                if (!response.ok) throw new Error('Schedule asset unavailable');
                return response.json();
            }).catch(error => {
                catalogue = null;
                throw error;
            });
        }
        return catalogue;
    }

    window.resolveSavedOrderOfPlay = async function (slug) {
        try {
            const data = await loadCatalogue();
            return Object.keys(data).find(key => entryTournamentStateSlugFromKey(key) === slug) || '';
        } catch (_) {
            return '';
        }
    };

    window.showDrawOrderOfPlay = async function (key, url) {
        fallbackSource = url || '';
        if (key !== currentKey) {
            currentKey = key;
            tournament = null;
            date = '';
            selected = 0;
        }
        if (tournament) {
            render();
            return;
        }
        error = 'Loading page...';
        render();
        try {
            let schedule = key.startsWith('w-itf-') ? await window.readLiveOrderOfPlay?.(key) : null;
            if (!schedule) {
                const data = await loadCatalogue();
                schedule = Object.hasOwn(data, key) ? data[key] : null;
            }
            if (currentKey !== key) return;
            tournament = schedule;
            date = tournament?.days.at(-1)?.date || '';
            error = '';
        } catch (_) {
            if (currentKey !== key) return;
            error = 'Order of play could not be loaded.';
        }
        render();
    };
})();
