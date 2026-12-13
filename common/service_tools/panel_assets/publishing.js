"use strict";
(() => {
    'use strict';
    function enableSetupPickers() {
        for (const picker of document.querySelectorAll('[data-publishing-setup-picker]')) {
            const select = picker.querySelector('select');
            const name = picker.getAttribute('data-publishing-setup-picker');
            if (!select || !name)
                continue;
            const field = select.form?.elements.namedItem(name);
            if (!(field instanceof HTMLInputElement))
                continue;
            select.addEventListener('change', () => { if (select.value)
                field.value = select.value; });
            field.addEventListener('input', () => { select.value = ''; });
        }
    }
    function enableProjectSearch() {
        const projectSearch = document.querySelector('[data-publishing-project-search]');
        const projectFilter = projectSearch?.querySelector('input');
        const count = projectSearch?.querySelector('[role="status"]');
        if (!(projectSearch instanceof HTMLElement) || !projectFilter || !count)
            return;
        const clear = projectSearch.querySelector('[data-project-clear]');
        const cards = document.querySelectorAll('[data-publishing-project]');
        const standalone = document.querySelector('[data-publishing-standalone]');
        const filterProjects = () => {
            const query = projectFilter.value.trim().toLowerCase();
            const terms = query.split(/\s+/);
            let projects = 0;
            let destinations = 0;
            for (const card of cards) {
                const title = (card.dataset.publishingProject ?? '').toLowerCase();
                card.hidden = !terms.every(term => title.includes(term));
                if (card.hidden)
                    continue;
                if (standalone?.contains(card))
                    destinations += 1;
                else
                    projects += 1;
            }
            if (clear)
                clear.hidden = !projectFilter.value;
            if (standalone)
                standalone.hidden = !destinations;
            const matches = [];
            if (projects)
                matches.push(`${projects} ${projects === 1 ? 'project' : 'projects'}`);
            if (destinations)
                matches.push(`${destinations} ${destinations === 1 ? 'destination' : 'destinations'}`);
            count.textContent = !query ? '' : matches.length ? matches.join(' and ') + ' found' : 'No matches.';
        };
        const clearSearch = () => {
            projectFilter.value = '';
            filterProjects();
            projectFilter.focus();
        };
        clear?.addEventListener('click', clearSearch);
        projectFilter.addEventListener('keydown', event => {
            if (event.key === 'Escape' && !event.isComposing && projectFilter.value) {
                event.preventDefault();
                clearSearch();
            }
        });
        projectFilter.addEventListener('input', filterProjects);
        projectSearch.hidden = false;
        filterProjects();
        return projectFilter;
    }
    // Continue to resolve bookmarks from the original single publishing page.
    function legacyQuery(anchor) {
        const query = new URLSearchParams();
        const record = /^(publishing-project|publishing-track|destination-settings|project|preparation|build|run)-([\w-]+)$/.exec(anchor);
        const screens = { accounts: 'accounts', builds: 'builds', history: 'history', releases: 'releases', jobs: 'jobs',
            'new-destination': 'new-destination', 'build-jobs': 'build-jobs', 'build-preparations': 'builds',
            'release-overview': 'release-overview', 'publishing-tools': 'tools', writing: 'writing', 'steamworks-api': 'accounts' };
        const screen = Object.hasOwn(screens, anchor) && screens[anchor];
        if (screen)
            query.set('view', screen);
        else if (record?.[1] && record[2]) {
            const fields = { 'publishing-project': 'group', 'publishing-track': 'track', 'destination-settings': 'destination',
                project: 'destination', preparation: 'preparation', build: 'build', run: 'run' };
            if (record[1] === 'destination-settings')
                query.set('view', 'destination-settings');
            const field = fields[record[1]];
            if (field)
                query.set(field, record[2]);
        }
        else {
            const oldSection = /^(account|release|draft|job)-[\w-]+$/.exec(anchor);
            const views = { account: 'accounts', release: 'releases', draft: 'writing', job: 'jobs' };
            const view = oldSection?.[1] && views[oldSection[1]];
            if (view)
                query.set('view', view);
        }
        return query;
    }
    function enableBookmarks(projectFilter) {
        if (!document.querySelector('.publishing'))
            return;
        function revealTarget() {
            const anchor = location.hash.slice(1);
            const target = document.getElementById(anchor);
            if (!target && anchor && location.pathname === '/publishing' && !location.search) {
                const query = legacyQuery(anchor);
                if (query.size)
                    location.replace('/publishing?' + query + location.hash);
                return;
            }
            if (!target || !target.closest('.publishing'))
                return;
            let revealed = !!target.closest('details:not([open])');
            if (projectFilter && target.closest('[data-publishing-project][hidden]')) {
                projectFilter.value = '';
                projectFilter.dispatchEvent(new Event('input'));
                revealed = true;
            }
            for (let disclosure = target.closest('details'); disclosure; disclosure = disclosure.parentElement?.closest('details') ?? null) {
                revealed ||= !disclosure.open;
                disclosure.open = true;
            }
            if (revealed)
                (target.closest('.publishing-record-card') || target).scrollIntoView();
        }
        revealTarget();
        window.addEventListener('hashchange', revealTarget);
    }
    function enableCodeCopy(element) {
        const button = element.querySelector('[data-github-copy-code]');
        const code = element.querySelector('[data-github-device-code]');
        const status = element.querySelector('[data-github-copy-status]');
        if (!(button instanceof HTMLButtonElement) || !code || !status || !navigator.clipboard?.writeText)
            return;
        button.hidden = false;
        button.addEventListener('click', async () => {
            try {
                await navigator.clipboard.writeText(code.textContent ?? '');
                status.textContent = 'Code copied.';
            }
            catch {
                status.textContent = 'Select the code to copy it.';
            }
        });
    }
    function enablePageCopy(root) {
        if (!navigator.clipboard?.writeText)
            return;
        for (const card of root.querySelectorAll('[data-storefront]')) {
            const button = card.querySelector('[data-copy-page]');
            const page = card.querySelector('a');
            const status = card.querySelector('[role="status"]');
            if (!(button instanceof HTMLButtonElement) || !page || !status)
                continue;
            button.hidden = false;
            button.addEventListener('click', async () => {
                try {
                    await navigator.clipboard.writeText(page.href);
                    status.textContent = 'Page link copied.';
                }
                catch {
                    status.textContent = 'Copy the link manually from the itch.io page above.';
                }
            });
        }
    }
    // Each live region owns one timer and at most one request. Pausing for a
    // hidden page cancels the request without counting it as a failure.
    function watchPublishing(root, update) {
        const { url, interval, error, active = () => true, idleDelay = () => interval, apply } = update;
        if (!url || !error || !active())
            return;
        let timer;
        let controller = null;
        let retryAt = 0;
        let failures = 0;
        let stopped = false;
        function schedulePoll(delay) {
            clearTimeout(timer);
            if (!document.hidden && !controller && !stopped && active()) {
                timer = window.setTimeout(poll, Math.min(2 ** 31 - 1, Math.max(delay, retryAt - Date.now())));
            }
        }
        const poll = async () => {
            if (document.hidden || controller || stopped || !active())
                return;
            if (retryAt > Date.now())
                return schedulePoll(0);
            const request = new AbortController();
            controller = request;
            const deadline = window.setTimeout(() => request.abort(), 10000);
            try {
                const response = await fetch(url, {
                    credentials: 'same-origin', cache: 'no-store', redirect: 'error', signal: request.signal,
                });
                request.signal.throwIfAborted();
                if ([401, 403, 404].includes(response.status)) {
                    stopped = true;
                    error.textContent = 'Live updates are unavailable. Reload this page to resume.';
                    return;
                }
                if (!response.ok || !(response.headers.get('Content-Type') || '').startsWith('text/html')) {
                    const retry = Number(response.headers.get('Retry-After'));
                    if (retry > 0 && Number.isFinite(retry * 1000))
                        retryAt = Date.now() + retry * 1000;
                    throw Error('Publishing status unavailable');
                }
                const template = document.createElement('template');
                template.innerHTML = await response.text();
                request.signal.throwIfAborted();
                if (!document.hidden) {
                    apply(root, template.content);
                    failures = 0;
                    retryAt = 0;
                    error.textContent = '';
                }
            }
            catch {
                if (!document.hidden && request.signal.reason !== 'hidden') {
                    failures = Math.min(5, failures + 1);
                    error.textContent = 'Live updates are delayed. Retrying automatically.';
                }
            }
            finally {
                clearTimeout(deadline);
                const resume = request.signal.reason === 'hidden';
                controller = null;
                schedulePoll(resume ? 0 : failures ? Math.min(30000, interval * 2 ** failures) : idleDelay());
            }
        };
        function suspendPoll() {
            clearTimeout(timer);
            controller?.abort('hidden');
        }
        document.addEventListener('visibilitychange', () => {
            if (document.hidden)
                suspendPoll();
            else
                schedulePoll(0);
        });
        window.addEventListener('pagehide', suspendPoll);
        window.addEventListener('pageshow', event => { if (event.persisted)
            schedulePoll(0); });
        schedulePoll(interval / 5);
    }
    function disclosureKey(details) {
        return details.dataset.publishingCard || details.firstElementChild?.textContent;
    }
    function preserveDisclosures(previous, next) {
        const disclosures = new Map(Array.from(previous.querySelectorAll('details'), details => [disclosureKey(details), details.open]));
        for (const details of next.querySelectorAll('details')) {
            const open = disclosures.get(disclosureKey(details));
            if (open !== undefined)
                details.open = open;
        }
    }
    function preserveForms(previous, next) {
        // Move only forms whose exact server-rendered action, fields and CSRF
        // token are still valid. Their live input values never enter the response.
        const remaining = Array.from(previous.querySelectorAll('form'));
        for (const form of next.querySelectorAll('form')) {
            const index = remaining.findIndex(old => old.isEqualNode(form));
            if (index < 0)
                continue;
            const [match] = remaining.splice(index, 1);
            if (match)
                form.replaceWith(match);
        }
    }
    function replacementControl(region, field) {
        if (!field.matches('summary, a[href]'))
            return;
        // Keep matches local to the original card. Several runs can have identical actions.
        const card = field.closest('[data-publishing-card]');
        const scope = card ? Array.from(region.querySelectorAll('[data-publishing-card]'))
            .find(node => node.dataset.publishingCard === card.dataset.publishingCard) : region;
        if (!scope)
            return;
        if (card && field.parentElement === card && field.matches('summary')) {
            return scope.querySelector(':scope > summary');
        }
        const matches = Array.from(scope.querySelectorAll(field.matches('summary') ? 'summary' : 'a[href]'))
            .filter(node => node.textContent === field.textContent && node.getAttribute('href') === field.getAttribute('href'));
        return matches.length === 1 ? matches[0] : undefined;
    }
    function restoreFocus(region, field, fallback) {
        if (!(field instanceof HTMLElement) || document.activeElement === field)
            return;
        // Only restore form controls that survived the exact form comparison.
        const target = region.contains(field) ? field : replacementControl(region, field);
        (target ?? fallback)?.focus({ preventScroll: true });
    }
    function applyAccountCards(root, fragment) {
        const incoming = fragment.querySelector('[data-publishing-accounts]');
        const lists = Array.from(root.querySelectorAll('[data-publishing-list]'), current => {
            const name = current.getAttribute('data-publishing-list');
            const nextList = incoming?.querySelector(`[data-publishing-list="${name}"]`);
            if (!nextList)
                throw Error('Invalid account status');
            return { current, nextList };
        });
        const announcement = root.closest('#accounts')?.querySelector('[data-publishing-announcement]');
        const messages = [];
        const focused = document.activeElement;
        const wasFocused = root.contains(focused);
        let session;
        for (const { current, nextList } of lists) {
            const cards = new Map(Array.from(current.children, card => [card.getAttribute('data-publishing-card'), card]));
            for (const next of Array.from(nextList.children)) {
                const key = next.getAttribute('data-publishing-card');
                const previous = cards.get(key);
                cards.delete(key);
                if (previous) {
                    preserveDisclosures(previous, next);
                    if (previous.isEqualNode(next))
                        continue;
                    if (previous.contains(focused) && next instanceof HTMLElement && next.matches('.publishing-session'))
                        session = next;
                    preserveForms(previous, next);
                    previous.replaceWith(next);
                }
                else
                    current.append(next);
                const message = next.querySelector('[data-sign-in-message]');
                if (message) {
                    const title = next.querySelector('[data-sign-in-title]')?.textContent;
                    messages.push([title, message.textContent].filter(Boolean).join('. '));
                }
            }
            for (const obsolete of cards.values())
                obsolete.remove();
        }
        if (wasFocused)
            restoreFocus(root, focused, session);
        if (announcement && messages.length)
            announcement.textContent = messages.join(' ');
    }
    function applyPublishingWorkflow(root, fragment) {
        const ids = ['publishing-activity', 'builds', 'history', 'releases', 'release-overview', 'jobs'];
        const sections = ids.map(id => [document.getElementById(id), fragment.getElementById(id)]);
        if (sections.some(([current, next]) => current && !next))
            throw Error('Invalid publishing status');
        const main = root.closest('.publishing');
        if (!main)
            throw Error('Missing publishing view');
        const active = root.dataset.active;
        const focused = document.activeElement;
        for (const [current, next] of sections) {
            if (!current || !next)
                continue;
            const wasFocused = current.contains(focused);
            const previousCards = new Map(Array.from(current.querySelectorAll('[data-publishing-card]'), card => [card.getAttribute('data-publishing-card'), card]));
            for (const card of next.querySelectorAll('[data-publishing-card]')) {
                const previous = previousCards.get(card.getAttribute('data-publishing-card'));
                if (previous) {
                    if (card instanceof HTMLDetailsElement && previous instanceof HTMLDetailsElement)
                        card.open = previous.open;
                    if (card.matches('.publishing-record-card, [data-publishing-schedule]'))
                        preserveDisclosures(previous, card);
                }
            }
            if (current.isEqualNode(next))
                continue;
            for (const card of next.querySelectorAll('.publishing-record-card, [data-publishing-schedule]')) {
                const previous = previousCards.get(card.getAttribute('data-publishing-card'));
                if (previous)
                    preserveForms(previous, card);
            }
            const target = current.id === 'builds' && location.hash.startsWith('#preparation-') ?
                document.getElementById(location.hash.slice(1)) : null;
            const nextTarget = target && fragment.getElementById(target.id);
            const disclosure = nextTarget?.closest('details:not([open])');
            const top = disclosure && target ? target.getBoundingClientRect().top : -1;
            current.replaceChildren(...next.childNodes);
            if (wasFocused)
                restoreFocus(current, focused);
            if (disclosure && nextTarget && top >= 0 && top < window.innerHeight) {
                disclosure.open = true;
                window.scrollBy(0, nextTarget.getBoundingClientRect().top - top);
            }
            if (current === root) {
                root.dataset.active = next.dataset.active;
                root.dataset.watchSchedules = next.dataset.watchSchedules;
            }
        }
        const progressUpdates = new Map(Array.from(fragment.querySelectorAll('[data-publishing-project-progress]'), next => [next.getAttribute('data-publishing-project-progress'), next]));
        for (const current of main.querySelectorAll('[data-publishing-project-progress]')) {
            const next = progressUpdates.get(current.getAttribute('data-publishing-project-progress'));
            if (!next || current.isEqualNode(next))
                continue;
            const focusedLink = current.contains(focused);
            current.replaceChildren(...next.childNodes);
            if (focusedLink)
                (current.querySelector('a') || current.parentElement?.querySelector('button, summary'))?.focus({ preventScroll: true });
        }
        if (active === 'true' && root.dataset.active === 'false') {
            const announcement = main.querySelector('[data-workflow-announcement]');
            if (announcement) {
                announcement.textContent = document.querySelector('#builds .publishing-approval')
                    ? 'The build is ready. Review and approve the upload.'
                    : 'Publishing activity finished. Review the updated status.';
            }
        }
    }
    function fragmentPair(root, fragment, selector) {
        const current = root.querySelector(selector);
        const next = fragment.querySelector(selector);
        if (!(next instanceof HTMLElement) || !current)
            throw Error('Invalid publishing status');
        return { current, next };
    }
    function applyGithubLogin(root, fragment) {
        const { current, next } = fragmentPair(root, fragment, '[data-github-login-state]');
        const code = next.querySelector('[data-github-device-code]');
        // Leave clipboard feedback, text selection and keyboard focus in place during authorization.
        if (code && code.textContent === current.querySelector('[data-github-device-code]')?.textContent &&
            current.querySelector('input[name=csrf]')?.getAttribute('value') === next.querySelector('input[name=csrf]')?.getAttribute('value'))
            return;
        if (current.isEqualNode(next))
            return;
        enableCodeCopy(next);
        const focused = current.contains(document.activeElement);
        current.replaceWith(next);
        const stored = document.querySelector('.account-token');
        if (stored instanceof HTMLFieldSetElement)
            stored.disabled = next.dataset.githubLoginState === 'running';
        if (focused)
            (next.querySelector('button:not([hidden]), a') || next.querySelector('[role="status"]'))
                ?.focus({ preventScroll: true });
    }
    function applyBuildJobs(root, fragment) {
        const { current, next } = fragmentPair(root, fragment, '[data-build-job-list]');
        if (current.isEqualNode(next))
            return;
        const focused = document.activeElement;
        if (focused && current.contains(focused)) {
            // A repository feed and a registered workflow can show the same run.
            const target = Array.from(next.querySelectorAll('a[data-build-run]')).find(link => link.getAttribute('data-build-run') === focused.getAttribute('data-build-run') &&
                link.getAttribute('href') === focused.getAttribute('href'));
            if (!target)
                return;
            current.replaceWith(next);
            target.focus({ preventScroll: true });
        }
        else
            current.replaceWith(next);
    }
    function applyRollout(root, fragment) {
        const { current, next } = fragmentPair(root, fragment, '[data-rollout-content]');
        const focused = document.activeElement;
        const wasFocused = focused && current.contains(focused);
        preserveDisclosures(current, next);
        if (current.isEqualNode(next))
            return;
        preserveForms(current, next);
        enablePageCopy(next);
        current.replaceWith(next);
        if (wasFocused)
            restoreFocus(next, focused, next);
    }
    function startLiveUpdates() {
        const accounts = document.querySelector('[data-publishing-accounts]');
        if (accounts instanceof HTMLElement)
            watchPublishing(accounts, {
                url: accounts.dataset.publishingAccounts, interval: 2000,
                error: document.querySelector('[data-publishing-update-error]'),
                active: () => !!accounts.querySelector('[data-state="running"]'),
                apply: applyAccountCards,
            });
        const login = document.querySelector('[data-github-login]');
        if (login instanceof HTMLElement) {
            enableCodeCopy(login);
            watchPublishing(login, {
                url: login.dataset.githubLogin, interval: 2000,
                error: login.querySelector('[data-github-login-error]'),
                active: () => !!login.querySelector('[data-github-login-state="running"]'),
                apply: applyGithubLogin,
            });
        }
        const workflow = document.querySelector('[data-publishing-workflow]');
        if (workflow instanceof HTMLElement)
            watchPublishing(workflow, {
                url: workflow.dataset.publishingWorkflow, interval: 5000,
                error: document.querySelector('[data-workflow-update-error]'),
                active: () => workflow.dataset.active === 'true' || workflow.dataset.watchSchedules === 'true',
                idleDelay: () => workflow.dataset.active === 'true' ? 5000 : 30000,
                apply: applyPublishingWorkflow,
            });
        const notice = document.querySelector('[data-release-notice]');
        if (notice instanceof HTMLElement)
            watchPublishing(notice, {
                url: notice.dataset.releaseNotice, interval: 2500,
                error: notice.querySelector('[data-notice-error]'),
                active: () => !!notice.querySelector('[data-notice-result][data-pending="true"]'),
                apply: (root, fragment) => {
                    const { current, next } = fragmentPair(root, fragment, '[data-notice-result]');
                    if (next.dataset.pending === 'true')
                        return;
                    const focused = current.contains(document.activeElement);
                    current.replaceWith(next);
                    if (focused)
                        next.querySelector('a')?.focus({ preventScroll: true });
                },
            });
        const jobs = document.querySelector('[data-publishing-build-jobs]');
        if (jobs instanceof HTMLElement)
            watchPublishing(jobs, {
                url: jobs.dataset.publishingBuildJobs, interval: 10000,
                error: jobs.querySelector('[data-build-job-error]'),
                apply: applyBuildJobs,
            });
        const queue = document.querySelector('[data-runner-queue]');
        if (queue)
            watchPublishing(queue, {
                url: queue.dataset.runnerQueue, interval: 15000,
                error: queue.querySelector('[data-queue-error]'),
                active: () => !!queue.querySelector('[data-waiting]'),
                apply: (root, fragment) => {
                    const { current, next } = fragmentPair(root, fragment, '.runner-workspace');
                    // Refresh the queue and its form revisions together. Never replace work in progress.
                    if (current.isEqualNode(next) || current.contains(document.activeElement) || current.querySelector('details[open]'))
                        return;
                    for (const input of current.querySelectorAll('input')) {
                        if (input.value !== input.defaultValue || input.checked !== input.defaultChecked)
                            return;
                    }
                    for (const select of current.querySelectorAll('select')) {
                        const initial = Array.from(select.options).findIndex(option => option.defaultSelected);
                        if (select.selectedIndex !== Math.max(0, initial))
                            return;
                    }
                    current.replaceWith(next);
                },
            });
        const rollout = document.querySelector('[data-rollout-status]');
        if (rollout instanceof HTMLElement) {
            enablePageCopy(rollout);
            const state = () => rollout.querySelector('[data-rollout-content]')?.dataset;
            watchPublishing(rollout, {
                url: rollout.dataset.rolloutStatus, interval: 2500,
                error: rollout.querySelector('[data-rollout-status-error]'),
                active: () => state()?.active === 'true' || state()?.watchRecovery === 'true',
                idleDelay: () => state()?.active === 'true' ? 2500 : 10000,
                apply: applyRollout,
            });
        }
    }
    enableSetupPickers();
    const projectFilter = enableProjectSearch();
    enableBookmarks(projectFilter);
    startLiveUpdates();
})();
