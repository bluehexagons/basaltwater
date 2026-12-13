"use strict";
(() => {
    'use strict';
    const sections = document.getElementById('dashboard-sections');
    const menu = document.querySelector('.nav-mobile');
    if (menu instanceof HTMLDetailsElement) {
        menu.addEventListener('keydown', event => {
            if (event.key === 'Escape' && menu.open) {
                menu.open = false;
                menu.querySelector('summary')?.focus();
            }
        });
    }
    const sectionToggle = sections?.querySelector('button');
    if (sections && sectionToggle) {
        sectionToggle.setAttribute('aria-expanded', 'false');
        sectionToggle.addEventListener('click', () => {
            const expanded = sectionToggle.getAttribute('aria-expanded') === 'true';
            sectionToggle.setAttribute('aria-expanded', String(!expanded));
        });
        sections.addEventListener('keydown', event => {
            if (event.key === 'Escape' && sectionToggle.offsetWidth && sectionToggle.getAttribute('aria-expanded') === 'true') {
                sectionToggle.setAttribute('aria-expanded', 'false');
                sectionToggle.focus();
            }
        });
        sections.addEventListener('click', event => {
            if (sectionToggle.offsetWidth && event.target instanceof HTMLAnchorElement) {
                sectionToggle.setAttribute('aria-expanded', 'false');
            }
        });
    }
    const logTimes = document.querySelectorAll('time[data-local-time]');
    if (logTimes.length) {
        const formatTime = new Intl.DateTimeFormat(undefined, {
            year: 'numeric', month: 'short', day: 'numeric',
            hour: 'numeric', minute: '2-digit', second: '2-digit', timeZoneName: 'short',
        });
        for (const time of logTimes) {
            if (!(time instanceof HTMLTimeElement))
                continue;
            const stamp = Date.parse(time.dateTime);
            if (Number.isFinite(stamp))
                time.textContent = formatTime.format(stamp);
        }
    }
    for (const access of document.querySelectorAll('[data-route-access]')) {
        const link = access.querySelector('[data-route-url]');
        const button = access.querySelector('[data-route-copy]');
        const status = access.querySelector('[data-route-copy-status]');
        if (!link || !(button instanceof HTMLButtonElement) || !status)
            continue;
        button.hidden = false;
        button.addEventListener('click', async () => {
            try {
                await navigator.clipboard.writeText(link.textContent ?? '');
                status.textContent = 'URL copied.';
            }
            catch {
                const selection = window.getSelection();
                if (!selection)
                    return;
                const range = document.createRange();
                range.selectNodeContents(link);
                selection.removeAllRanges();
                selection.addRange(range);
                status.textContent = 'URL selected. Use your device’s Copy command.';
            }
        });
    }
})();
