"use strict";
// Keep the manual field usable if discovery or enhanced controls are unavailable.
(() => {
    const repositoryError = 'Could not list repositories. Try again or enter a repository URL.';
    let repositoryRequest;
    let cachedRepositories;
    function isRepository(item) {
        return typeof item === 'object' && item !== null && 'name' in item && 'private' in item &&
            typeof item.name === 'string' && typeof item.private === 'boolean';
    }
    async function fetchRepositories(url) {
        // The VM gives GitHub CLI 25 seconds. Also bound a stalled HTTP request or body.
        const controller = new AbortController();
        const timeout = window.setTimeout(() => controller.abort(), 30000);
        try {
            const response = await fetch(url, {
                credentials: 'same-origin', cache: 'no-store', redirect: 'error', signal: controller.signal,
            });
            if (response.headers.get('Content-Type')?.startsWith('application/json')) {
                const body = await response.json();
                if (body && typeof body === 'object') {
                    if ('error' in body && typeof body.error === 'string' && body.error)
                        return { error: body.error };
                    if (response.ok && 'repositories' in body && Array.isArray(body.repositories) &&
                        body.repositories.every(isRepository))
                        return { repositories: body.repositories };
                }
            }
        }
        catch {
            // Network failures and invalid JSON have the same retry path.
        }
        finally {
            window.clearTimeout(timeout);
        }
        return { error: repositoryError };
    }
    // All pickers on this page use the same account and repository endpoint.
    function githubRepositories(url, reload) {
        if (repositoryRequest)
            return repositoryRequest;
        if (!reload && cachedRepositories)
            return Promise.resolve({ repositories: cachedRepositories });
        repositoryRequest = fetchRepositories(url).then(result => {
            repositoryRequest = undefined;
            cachedRepositories = 'repositories' in result ? result.repositories : undefined;
            return result;
        });
        return repositoryRequest;
    }
    for (const picker of document.querySelectorAll('[data-github-repository-picker]')) {
        const field = picker.parentElement?.querySelector('[name="github_repository"]');
        const search = picker.querySelector('[data-github-search]');
        const results = picker.querySelector('[data-github-results]');
        const status = picker.querySelector('[data-github-results-status]');
        const use = picker.querySelector('[data-github-use]');
        const retry = picker.querySelector('[data-github-retry]');
        const searchLabel = search?.closest('label');
        const label = results?.closest('label');
        if (!(picker instanceof HTMLDetailsElement) || !(field instanceof HTMLInputElement) ||
            !(search instanceof HTMLInputElement) || !(results instanceof HTMLSelectElement) ||
            !(use instanceof HTMLButtonElement) || !(retry instanceof HTMLButtonElement) || !status || !searchLabel || !label)
            continue;
        const url = picker.dataset.githubRepositoryPicker;
        if (!url)
            continue;
        let repos;
        let loading = false;
        const renderRepos = () => {
            if (!repos)
                return;
            const selected = results.value;
            const query = search.value.trim().toLowerCase();
            const matches = repos.filter(repo => repo.name.toLowerCase().includes(query));
            const visible = matches.slice(0, 50);
            results.replaceChildren(...visible.map(repo => new Option(repo.name + (repo.private ? ' · Private' : ''), repo.name)));
            if (visible.some(repo => repo.name === selected))
                results.value = selected;
            if (!results.value && matches.length)
                results.selectedIndex = 0;
            results.disabled = use.disabled = !matches.length;
            label.hidden = !matches.length;
            status.textContent = matches.length > 50 ? `Showing the first 50 of ${matches.length} matches. Refine your search to see others.`
                : matches.length ? `${matches.length} ${matches.length === 1 ? 'repository' : 'repositories'} found.`
                    : query ? 'No repositories match that search.' : 'This account has no repositories available.';
        };
        const loadRepos = async (reload = false) => {
            if (loading)
                return;
            const restoreFocus = reload && document.activeElement === retry;
            loading = true;
            repos = undefined;
            results.replaceChildren();
            label.hidden = true;
            status.removeAttribute('data-error');
            search.disabled = results.disabled = use.disabled = retry.disabled = true;
            status.textContent = 'Loading repositories from the VM’s GitHub account…';
            try {
                const result = await githubRepositories(url, reload);
                if ('error' in result) {
                    status.textContent = result.error;
                    status.setAttribute('data-error', '');
                }
                else {
                    repos = result.repositories;
                    search.disabled = !repos.length;
                    renderRepos();
                }
            }
            finally {
                loading = false;
                searchLabel.hidden = use.hidden = !repos?.length;
                retry.disabled = false;
                retry.hidden = false;
                if (restoreFocus && picker.open && (document.activeElement === document.body || document.activeElement === retry)) {
                    (search.disabled ? retry : search).focus({ preventScroll: true });
                }
            }
        };
        picker.addEventListener('toggle', () => { if (picker.open && !repos)
            loadRepos(); });
        retry.addEventListener('click', () => loadRepos(true));
        search.addEventListener('input', renderRepos);
        search.addEventListener('keydown', event => {
            if (event.isComposing || !['Enter', 'ArrowDown'].includes(event.key))
                return;
            event.preventDefault();
            if (results.disabled)
                return;
            if (event.key === 'Enter' && results.options.length === 1)
                use.click();
            else
                results.focus();
        });
        results.addEventListener('keydown', event => {
            if (event.key !== 'Enter')
                return;
            event.preventDefault();
            use.click();
        });
        const submit = field.form?.querySelector('button[name="step"][value="import-setup"]');
        if (submit instanceof HTMLButtonElement)
            use.textContent = 'Import selected repository';
        use.addEventListener('click', () => {
            if (!results.value)
                return;
            field.value = results.value;
            field.dispatchEvent(new Event('input', { bubbles: true }));
            if (submit instanceof HTMLButtonElement && field.form) {
                field.form.requestSubmit(submit);
                return;
            }
            picker.open = false;
            field.focus();
        });
        picker.hidden = false;
        if (picker.open)
            loadRepos();
    }
})();
