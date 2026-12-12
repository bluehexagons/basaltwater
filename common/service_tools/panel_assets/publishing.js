"use strict";
(() => {
    'use strict';
    // Each live region owns one timer and at most one request. Pausing for a
    // hidden page cancels the request without counting it as a failure.
    function watchPublishing(url, interval, active, applyFragment, error, idleDelay = () => interval) {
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
                    applyFragment(template.content);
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
    function preserveDisclosures(previous, next) {
        const disclosures = new Map(Array.from(previous.querySelectorAll('details'), details => [details.dataset.publishingCard || details.firstElementChild?.textContent, details.open]));
        for (const details of next.querySelectorAll('details')) {
            const key = details.dataset.publishingCard || details.firstElementChild?.textContent;
            const open = disclosures.get(key);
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
        for (const { current, nextList } of lists) {
            const cards = new Map(Array.from(current.children, card => [card.getAttribute('data-publishing-card'), card]));
            for (const next of Array.from(nextList.children)) {
                const previous = cards.get(next.getAttribute('data-publishing-card'));
                cards.delete(next.getAttribute('data-publishing-card'));
                if (previous) {
                    preserveDisclosures(previous, next);
                    if (previous.isEqualNode(next))
                        continue;
                    preserveForms(previous, next);
                    previous.replaceWith(next);
                }
                else
                    current.append(next);
                const message = next.querySelector('[data-sign-in-message]');
                if (message)
                    messages.push(next.querySelector('h3')?.textContent + '. ' + message.textContent);
            }
            for (const obsolete of cards.values())
                obsolete.remove();
        }
        if (wasFocused)
            restoreFocus(root, focused);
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
    const publishingAccounts = document.querySelector('[data-publishing-accounts]');
    if (publishingAccounts instanceof HTMLElement)
        watchPublishing(publishingAccounts.dataset.publishingAccounts, 2000, () => !!publishingAccounts.querySelector('[data-state="running"]'), fragment => applyAccountCards(publishingAccounts, fragment), document.querySelector('[data-publishing-update-error]'));
    const githubLogin = document.querySelector('[data-github-login]');
    if (githubLogin instanceof HTMLElement) {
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
        enableCodeCopy(githubLogin);
        watchPublishing(githubLogin.dataset.githubLogin, 2000, () => !!githubLogin.querySelector('[data-github-login-state="running"]'), fragment => {
            const next = fragment.querySelector('[data-github-login-state]');
            const current = githubLogin.querySelector('[data-github-login-state]');
            if (!(next instanceof HTMLElement) || !current)
                throw Error('Sign-in status is unavailable');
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
        }, githubLogin.querySelector('[data-github-login-error]'));
    }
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
    const projectSearch = document.querySelector('[data-publishing-project-search]');
    const projectFilter = projectSearch?.querySelector('input');
    const count = projectSearch?.querySelector('[role="status"]');
    if (projectSearch instanceof HTMLElement && projectFilter && count) {
        const cards = document.querySelectorAll('[data-publishing-project]');
        const filterProjects = () => {
            const query = projectFilter.value.trim().toLowerCase();
            const terms = query.split(/\s+/);
            let matches = 0;
            for (const card of cards) {
                const title = (card.dataset.publishingProject ?? '').toLowerCase();
                card.hidden = !terms.every(term => title.includes(term));
                if (!card.hidden)
                    matches += 1;
            }
            count.textContent = !query ? '' : matches === 0 ? 'No projects match.'
                : `${matches} ${matches === 1 ? 'project' : 'projects'} found`;
        };
        projectFilter.addEventListener('input', filterProjects);
        projectSearch.hidden = false;
        filterProjects();
    }
    // Continue to resolve bookmarks from the original single publishing page.
    function revealLinkedPublishingTarget() {
        const anchor = location.hash.slice(1);
        const target = document.getElementById(anchor);
        if (!target && anchor && location.pathname === '/publishing' && !location.search) {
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
    if (document.querySelector('.publishing')) {
        revealLinkedPublishingTarget();
        window.addEventListener('hashchange', revealLinkedPublishingTarget);
    }
    const publishingWorkflow = document.querySelector('[data-publishing-workflow]');
    if (publishingWorkflow instanceof HTMLElement)
        watchPublishing(publishingWorkflow.dataset.publishingWorkflow, 5000, () => publishingWorkflow.dataset.active === 'true' || publishingWorkflow.dataset.watchSchedules === 'true', fragment => applyPublishingWorkflow(publishingWorkflow, fragment), document.querySelector('[data-workflow-update-error]'), () => publishingWorkflow.dataset.active === 'true' ? 5000 : 30000);
    const publishingBuildJobs = document.querySelector('[data-publishing-build-jobs]');
    if (publishingBuildJobs instanceof HTMLElement)
        watchPublishing(publishingBuildJobs.dataset.publishingBuildJobs, 10000, () => true, fragment => {
            const next = fragment.querySelector('[data-build-job-list]');
            const current = publishingBuildJobs.querySelector('[data-build-job-list]');
            if (!next || !current)
                throw Error('Build status is unavailable');
            if (current.isEqualNode(next))
                return;
            const focused = document.activeElement;
            if (focused && current.contains(focused)) {
                const target = Array.from(next.querySelectorAll('a[data-build-run]')).find(link => link.getAttribute('href') === focused.getAttribute('href'));
                if (!target)
                    return;
                current.replaceWith(next);
                target.focus({ preventScroll: true });
            }
            else
                current.replaceWith(next);
        }, publishingBuildJobs.querySelector('[data-build-job-error]'));
    const rollout = document.querySelector('[data-rollout-status]');
    if (rollout instanceof HTMLElement) {
        const rolloutState = () => rollout.querySelector('[data-rollout-content]')?.dataset;
        watchPublishing(rollout.dataset.rolloutStatus, 2500, () => rolloutState()?.active === 'true' || rolloutState()?.watchRecovery === 'true', fragment => {
            const current = rollout.querySelector('[data-rollout-content]');
            const next = fragment.querySelector('[data-rollout-content]');
            if (!(next instanceof HTMLElement) || !current)
                throw Error('Rollout status is unavailable');
            const focused = document.activeElement;
            const wasFocused = focused && current.contains(focused);
            preserveDisclosures(current, next);
            if (current.isEqualNode(next))
                return;
            preserveForms(current, next);
            current.replaceWith(next);
            if (wasFocused)
                restoreFocus(next, focused, next);
        }, rollout.querySelector('[data-rollout-status-error]'), () => rolloutState()?.active === 'true' ? 2500 : 10000);
    }
})();
