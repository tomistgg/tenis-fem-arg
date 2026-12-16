(function () {
    'use strict';

    const DAY = 86400000;
    const madrid = new Intl.DateTimeFormat('en-CA', {timeZone: 'Europe/Madrid', year: 'numeric', month: '2-digit', day: '2-digit'});
    const weekLabel = new Intl.DateTimeFormat('en-US', {timeZone: 'UTC', month: 'long', day: 'numeric'});
    const dateString = value => new Date(value).toISOString().slice(0, 10);
    const dateNumber = value => /^\d{4}-\d{2}-\d{2}$/.test(value) ? Date.parse(value + 'T00:00:00Z') : NaN;
    const monday = value => value - (new Date(value).getUTCDay() + 6) % 7 * DAY;
    const normalize = value => String(value || '').replace(/\s+/g, ' ').trim().toLowerCase();
    const levelOrder = ['grandslam', 'wta1000', 'wta500', 'wta250', 'wta125', 'finals', 'wtafinals'];
    const levelKey = level => normalize(level).replace(/ /g, '');
    const editionKey = key => /^wta:\d+:\d{4}(\|qualifying)?$/.test(key) ? key.replace(/\|qualifying$/, '') : null;
    const displayName = name => String(name || '').replace(/\s+-\s+(?:Carribean|Caribbean) Islands(?=\))/gi, '')
        .replace(/\s*\(\s*moved\s+from\b[^)]*\)/gi, '').trim();
    const compactName = (name, replacements) => Object.entries(replacements).reduce(
        (text, [from, to]) => text.replaceAll(from, to), displayName(name).replace(/\s+\d+\s*$/, '')
    ).trim();
    const calendarCountry = (name, country, presentation) => Object.entries(presentation.territories)
        .find(([territory]) => name.includes(territory))?.[1] || country;

    function eventName(event, presentation) {
        if (event.key?.startsWith('itf:')) return displayName(presentation.names[event.name] || event.name);
        const level = levelKey(event.level);
        if (level === 'finals' || level === 'wtafinals') return 'WTA Finals';
        const city = String(event.city || event.group || '').trim().toLowerCase()
            .replace(/(^|[\s'-])(\p{L})/gu, (_, separator, letter) => separator + letter.toUpperCase());
        const edition = /#\s*(\S+)/.exec(event.group)?.[1];
        const name = `${level === 'grandslam' ? 'Grand Slam' : event.level} ${city}${edition ? ' ' + edition : ''}`.trim();
        return Object.entries(presentation.cities).reduce((text, [from, to]) => text.replaceAll(from, to),
            presentation.names[name] || name);
    }

    function calendarItems(source, presentation, knownCountries) {
        return source.items.flatMap(item => {
            const group = item?.tournamentGroup;
            if (!/^\d+$/.test(group?.id) || !/^\d{4}$/.test(item.year) ||
                !levelOrder.includes(levelKey(item.level)) ||
                String(group.metadata?.cancelledSeasons || '').split(/\D+/).includes(String(item.year))) return [];
            const start = dateNumber(item.startDate), end = dateNumber(item.endDate);
            if (!Number.isFinite(start) || !Number.isFinite(end) || end < start || end - start > 42 * DAY) return [];
            const key = `wta:${group.id}:${item.year}`;
            const country = (item.countryCode || /,\s*([A-Z]{3})$/.exec(item.title)?.[1] ||
                (/^[A-Z]{3}$/.test(item.country) ? item.country : knownCountries.get(key)) || '').toUpperCase();
            const name = eventName({...item, group: group.name}, presentation);
            const tournament = { key, start, end, country, name, level: item.level, surface: item.surface };
            const qualifying = levelKey(item.level) === 'grandslam' ? [{...tournament, key: key + '|qualifying',
                name: name + ' Qualifying', start: start - 7 * DAY, end: start - DAY}] : [];
            return [tournament, ...qualifying];
        });
    }

    function calendarBadge(item, continent, presentation) {
        const badge = document.createElement('span');
        const level = levelKey(item.level);
        const isItf = item.key.startsWith('itf:');
        const surface = ['clay', 'carpet', 'grass'].find(key => normalize(item.surface).includes(key)) || 'hard';
        badge.className = `calendar-tournament cal-${surface}${isItf ? '' : ' cal-tournament-bold cal-tournament-wta'}`;
        badge.dataset.calFilter = isItf ? level : level === 'grandslam' ? 'gs' : level === 'wta125' ? 'wta125' : 'wta_tour';
        badge.dataset.calContinent = continent;
        badge.dataset.calSurface = surface;
        if (item.country) badge.innerHTML = countryFlag(item.country, false) + ' ';
        badge.append(compactName(item.name, presentation.compactNames));
        return badge;
    }

    function renderCalendar(table, source, itf, presentation, firstWeek) {
        const stored = [...table.querySelectorAll('[data-cal-key]')];
        const knownCountries = new Map(stored.map(item => [editionKey(item.dataset.calKey), item.dataset.calCountry]));
        const items = source ? calendarItems(source, presentation, knownCountries) : [];
        const covered = new Set(source?.items.map(item => `wta:${item.tournamentGroup?.id}:${item.year}`));
        const itfKeys = new Set(itf?.items.map(item => item.key));
        for (const event of itf?.items || []) {
            const start = dateNumber(event.startDate), end = dateNumber(event.endDate);
            if (event.cancelled || !/^itf:w-itf-[a-z]{3}-\d{4}-\d{1,6}$/.test(event.key) ||
                !Number.isFinite(start) || !Number.isFinite(end) || end < start || typeof event.name !== 'string') continue;
            const name = eventName(event, presentation);
            const country = calendarCountry(name, event.country, presentation);
            items.push({...event, name, country, start, end});
        }
        for (const badge of stored) {
            const id = editionKey(badge.dataset.calKey);
            const start = badge.dataset.calStart;
            if (source && id && (covered.has(id) || source.from <= start && start <= source.to) ||
                itf && /^itf:w-itf-/.test(badge.dataset.calKey) && (itfKeys.has(badge.dataset.calKey) ||
                    itf.from <= start && start <= itf.to)) badge.remove();
        }
        const header = table.tHead.rows[0];
        const body = [...table.tBodies[0].rows];
        const savedWeeks = [...header.querySelectorAll('[data-cal-week]')].map(cell => cell.dataset.calWeek);
        const live = new Map();
        for (const item of items) {
            const continent = presentation.continents[item.country] || 'europe';
            for (let week = Math.max(firstWeek, monday(item.start)); week <= item.end; week += 7 * DAY) {
                if (Math.min(item.end, week + 6 * DAY) - Math.max(item.start, week) < 3 * DAY) continue;
                const date = dateString(week);
                if (!live.has(date)) live.set(date, []);
                live.get(date).push({item, continent});
            }
        }
        const known = new Map(savedWeeks.map((date, index) => [date, {
            head: header.cells[index + 1], cells: body.map(row => row.cells[index + 1]),
        }]));
        const dates = [...new Set([...savedWeeks, ...live.keys()])].filter(date => dateNumber(date) >= firstWeek).sort();
        const columns = dates.map(date => {
            const column = known.get(date) || {head: document.createElement('th'), cells: body.map(() => document.createElement('td'))};
            column.head.className = 'cal-week-header';
            column.head.dataset.calWeek = date;
            column.head.textContent = weekLabel.format(dateNumber(date));
            for (const cell of column.cells) cell.className = 'cal-cell';
            const order = item => item.key.startsWith('itf:') ? 200 - (Number(item.level.slice(1)) || 0) :
                levelOrder.indexOf(levelKey(item.level));
            const events = (live.get(date) || []).sort((a, b) => order(a.item) - order(b.item));
            for (const [index, row] of body.entries()) {
                const badges = events.filter(event => event.continent === row.dataset.calRowContinent)
                    .map(event => calendarBadge(event.item, event.continent, presentation));
                column.cells[index].prepend(...badges);
            }
            return column;
        });
        header.replaceChildren(header.cells[0], ...columns.map(column => column.head));
        for (const [index, row] of body.entries()) {
            row.replaceChildren(row.cells[0], ...columns.map(column => column.cells[index]));
        }
    }

    function changeActions(change, presentation) {
        if (change.action === 'added') return ['Added'];
        if (change.action === 'cancelled') return ['Cancelled'];
        const after = change.after;
        const actions = {
            startDate: `Moved to ${after.startDate}`, endDate: `End date changed to ${after.endDate}`,
            city: `Renamed to ${eventName(after, presentation)}`, level: `Category changed to ${after.level}`,
            name: `Renamed to ${eventName(after, presentation)}`,
            surface: `Surface changed to ${after.surface}`, country: `Country changed to ${after.country}`,
        };
        return ['startDate', 'endDate', 'level', 'city', 'name', 'surface', 'country']
            .filter(field => change.fields?.includes(field) && (field !== 'endDate' || !change.fields.includes('startDate')))
            .map(field => actions[field]);
    }

    function renderChanges(panel, groups, presentation, today) {
        const cutoff = dateString(dateNumber(today) - 2 * DAY);
        const sections = new Map([...panel.querySelectorAll('.calendar-change-group')].flatMap(section => {
            const date = section.querySelector('.calendar-change-date')?.textContent.trim();
            return date && cutoff <= date && date <= today ? [[date, section]] : [];
        }));
        const signatures = new Set([...sections.values()].flatMap(section => [...section.querySelectorAll('li')]
            .map(item => normalize(item.textContent))));
        for (const group of groups || []) {
            if (!Array.isArray(group.changes) || group.date < cutoff || group.date > today) continue;
            for (const change of group.changes) {
                const reference = change.before || change.after;
                if (!reference || change.action === 'changed' && !change.after) continue;
                const actions = changeActions(change, presentation);
                if (!actions.length) continue;
                const name = eventName(reference, presentation);
                const description = `${name} (${reference.startDate}) → ${actions.join('; ')}`;
                const signature = normalize(description);
                if (signatures.has(signature)) continue;
                signatures.add(signature);
                if (!sections.has(group.date)) {
                    const section = document.createElement('section');
                    section.className = 'calendar-change-group';
                    const heading = document.createElement('h3');
                    heading.className = 'calendar-change-date';
                    heading.textContent = group.date;
                    section.append(heading, document.createElement('ul'));
                    sections.set(group.date, section);
                }
                const li = document.createElement('li');
                li.className = 'calendar-change-item';
                const flag = document.createElement('span');
                flag.className = 'calendar-change-flag';
                flag.innerHTML = countryFlag(calendarCountry(name, reference.country, presentation), false);
                if (flag.firstChild) li.append(flag);
                const line = document.createElement('span');
                const title = document.createElement('strong');
                title.textContent = name;
                const date = document.createElement('span');
                date.className = 'calendar-change-start';
                date.textContent = `(${reference.startDate})`;
                const arrow = document.createElement('span');
                arrow.className = 'calendar-change-arrow';
                arrow.textContent = '\u2192';
                line.append(title, ' ', date, ' ', arrow, ' ', actions.join('; '));
                li.append(line);
                sections.get(group.date).querySelector('ul').append(li);
            }
        }
        const fallback = panel.querySelector('.calendar-change-empty');
        if (sections.size) panel.replaceChildren(...[...sections.entries()].sort(([a], [b]) => a.localeCompare(b))
            .map(([, section]) => section));
        else {
            const empty = fallback || document.createElement('p');
            empty.className = 'calendar-change-empty';
            if (!fallback) empty.textContent = 'No calendar changes in the last 3 days.';
            panel.replaceChildren(empty);
        }
    }

    let originalTable, originalChanges, lastRender = '';
    window.refreshCalendar = async function () {
        if (_currentTabName !== 'calendar' || document.visibilityState === 'hidden') return;
        const [wta, itf] = await Promise.all(['calendar', 'itfCalendar'].map(key => window.readSharedWtaSnapshot?.(key)));
        const valid = value => Array.isArray(value?.items) && Number.isFinite(dateNumber(value.from)) &&
            Number.isFinite(dateNumber(value.to)) && Number.isFinite(Date.parse(value.fetched_at));
        const snapshot = wta?.schema_version === 2 && valid(wta) ? wta : null;
        const itfSnapshot = itf?.schema_version === 1 && valid(itf) ? itf : null;
        if (_currentTabName !== 'calendar' || !snapshot && !itfSnapshot) return;
        const today = madrid.format(new Date());
        const version = [today, snapshot?.fetched_at, itfSnapshot?.fetched_at].join('|');
        if (version === lastRender) return;
        const table = document.querySelector('#view-calendar .calendar-table');
        const panel = document.getElementById('calendar-changes-panel');
        const presentation = window.WTARG_DATA.calendarPresentation;
        if (!table || !panel || !presentation) return;
        originalTable ||= table.cloneNode(true);
        originalChanges ||= panel.cloneNode(true);
        const nextTable = originalTable.cloneNode(true);
        renderCalendar(nextTable, snapshot, itfSnapshot, presentation, monday(dateNumber(today)) + 7 * DAY);
        const changes = originalChanges.cloneNode(true);
        renderChanges(changes, [...(snapshot?.changes || []), ...(itfSnapshot?.changes || [])], presentation, today);
        table.replaceWith(nextTable);
        panel.replaceChildren(...changes.childNodes);
        applyCalendarFilters();
        lastRender = version;
    };
    setInterval(() => { void window.refreshCalendar(); }, 120000);
})();
