/* WTARG responsive application shell.
   Keeps navigation structure and visual hierarchy separate from data rendering. */
(function () {
    'use strict';

    var PRIMARY_TABS = ['entrylists', 'player', 'calendar', 'tournaments', 'rankings', 'fedbcup'];
    var TAB_LABELS = {
        home: 'Home',
        entrylists: 'Entry Lists',
        player: 'Player Profile',
        calendar: 'Calendar',
        tournaments: 'Tournaments',
        rankings: 'Rankings',
        fedbcup: 'BJKC',
    };
    var TAB_ICONS = {
        entrylists: 'assets/files.png',
        player: 'assets/player.png',
        calendar: 'assets/calendar.png',
        tournaments: 'assets/tournament.png',
        rankings: 'assets/list.png',
        fedbcup: 'assets/bjkc.png',
    };

    function tabButton(tab) {
        return document.getElementById('btn-' + tab);
    }

    function decorateButton(button, tab) {
        if (!button || button.querySelector('.nav-icon')) return;
        var label = document.createElement('span');
        label.className = 'nav-label';
        label.textContent = TAB_LABELS[tab] || button.textContent.trim();
        while (button.firstChild) button.removeChild(button.firstChild);

        var icon = document.createElement('img');
        icon.className = 'nav-icon';
        icon.src = TAB_ICONS[tab];
        icon.alt = '';
        icon.setAttribute('aria-hidden', 'true');

        button.appendChild(icon);
        button.appendChild(label);
    }

    function buildNavigation() {
        var sidebar = document.getElementById('sidebar');
        if (!sidebar || sidebar.dataset.appShellReady === '1') return;
        sidebar.dataset.appShellReady = '1';

        var primary = document.createElement('div');
        primary.className = 'nav-section nav-primary';
        PRIMARY_TABS.forEach(function (tab) {
            var button = tabButton(tab);
            decorateButton(button, tab);
            if (button) primary.appendChild(button);
        });
        sidebar.appendChild(primary);
    }

    function buildMobileHeader() {
        var main = document.querySelector('.main-content');
        if (!main || main.querySelector('.mobile-app-header')) return;

        var header = document.createElement('header');
        header.className = 'mobile-app-header';
        header.innerHTML =
            '<img src="assets/wtarg-app-icon.png" alt="" class="mobile-app-logo">' +
            '<div class="mobile-app-heading"><h1 id="mobile-app-title" tabindex="-1">Home</h1></div>' +
            '<button type="button" class="mobile-header-theme" aria-label="Toggle dark mode">' +
            '<svg class="dm-icon dm-icon-moon" viewBox="0 0 24 24" aria-hidden="true"><path d="M21 12.79A9 9 0 1 1 11.21 3a7 7 0 0 0 9.79 9.79z" fill="currentColor"/></svg>' +
            '<svg class="dm-icon dm-icon-sun" viewBox="0 0 24 24" aria-hidden="true" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round"><circle cx="12" cy="12" r="4" fill="currentColor"/><path d="M12 2v2M12 20v2M4.93 4.93l1.41 1.41M17.66 17.66l1.41 1.41M2 12h2M20 12h2M4.93 19.07l1.41-1.41M17.66 6.34l1.41-1.41"/></svg>' +
            '</button>';
        header.querySelector('.mobile-header-theme').addEventListener('click', function () {
            if (typeof window.toggleDarkMode === 'function') window.toggleDarkMode();
        });
        main.insertBefore(header, main.firstChild);
    }

    function currentTab() {
        if (document.getElementById('view-player')?.style.display === 'flex') return 'player';
        var active = document.querySelector('.menu-item.active');
        if (active && active.id) return active.id.replace(/^btn-/, '');
        return 'home';
    }

    function updateShell(tab) {
        var normalized = TAB_LABELS[tab] ? tab : currentTab();
        var title = document.getElementById('mobile-app-title');
        if (title) title.textContent = TAB_LABELS[normalized] || 'WTARG';
        document.body.dataset.activeTab = normalized;
    }

    function wrapTabSwitch() {
        if (typeof window.switchTab !== 'function' || window.switchTab.__appShellWrapped) return;
        var original = window.switchTab;
        var wrapped = function (tabName, fromRoute) {
            var tab = String(tabName || 'home').trim().toLowerCase();
            original(tab, fromRoute);
            updateShell(tab);
        };
        wrapped.__appShellWrapped = true;
        window.switchTab = wrapped;
    }

    function init() {
        buildNavigation();
        buildMobileHeader();
        if (location.protocol === 'file:') {
            document.querySelectorAll('a[data-tab]').forEach(function (link) {
                link.href = 'app.html#' + link.dataset.tab;
            });
        }
        wrapTabSwitch();
        updateShell(currentTab());

        var sidebar = document.getElementById('sidebar');
        if (sidebar && window.MutationObserver) {
            new MutationObserver(function () { updateShell(currentTab()); })
                .observe(sidebar, { subtree: true, attributes: true, attributeFilter: ['class'] });
        }

        document.addEventListener('click', function (event) {
            if (event.defaultPrevented || event.button !== 0 || event.ctrlKey || event.metaKey || event.shiftKey || event.altKey) return;
            var link = event.target.closest('a[data-tab]');
            if (!link || (link.target && link.target !== '_self') || link.hasAttribute('download')) return;
            event.preventDefault();
            if (['rankings', 'player', 'tournaments'].includes(link.dataset.tab) && location.search) {
                _urlStateSwitching = true;
                history.replaceState(history.state, '', location.pathname);
            }
            window.switchTab(link.dataset.tab);
        });
    }

    function initAndReveal() {
        try {
            init();
        } finally {
            // The generated app starts hidden so its default home view cannot
            // flash beside the destination navigation while the document parses.
            // Routing is registered before this initializer, so revealing here
            // paints the selected page and completed shell together.
            document.documentElement.classList.remove('app-booting');
        }
    }

    if (document.readyState === 'loading') {
        document.addEventListener('DOMContentLoaded', initAndReveal, { once: true });
    } else {
        initAndReveal();
    }
})();
