"use strict";
(() => {
    'use strict';
    const intervals = {
        host: 30, web: 60, proxmox: 60, audit: 300, agents: 30, storage: 60, 'storage-cleanup': 60, services: 30,
    };
    const freshnessStates = ['fresh', 'stale', 'unknown', 'incomplete', 'unavailable'];
    const scanLabels = {
        idle: 'Ready to inspect', running: 'Diagnostic running', complete: 'Diagnostic complete',
        partial: 'Partial estimate', failed: 'Diagnostic could not finish',
    };
    const cleanupLabels = { idle: 'Ready to inspect', complete: 'Results available', failed: 'Cleanup action needs attention' };
    const cleanupOperations = {
        inspect: 'Inspecting cleanup candidates', preview: 'Checking selected output',
        apply: 'Removing reviewed output', managed: 'Requesting managed cleanup',
    };
    function hasKey(object, key) {
        return typeof key === 'string' && Object.hasOwn(object, key);
    }
    function clock(value) {
        if (value == null || value === '')
            return NaN;
        if (typeof value === 'number' || /^\d{1,12}(\.\d+)?$/.test(value))
            return Number(value) * 1000;
        return Date.parse(value);
    }
    // Both embedded and fetched JSON enter through this reader. Keep schema
    // checks independent of DOM state and derive the render types from them.
    function createSnapshotReader() {
        const serviceStates = ['ready', 'attention', 'unavailable', 'unchecked'];
        const agentStates = ['running', 'completed', 'waiting', 'progress', 'blocked', 'failed', 'cancelled', 'interrupted', 'not-run'];
        function isRecord(value) {
            return typeof value === 'object' && value !== null && !Array.isArray(value);
        }
        function isOneOf(value, choices) {
            return choices.some(choice => choice === value);
        }
        function isText(value, max) {
            return typeof value === 'string' && value.length <= max;
        }
        function isInteger(value, min, max) {
            return typeof value === 'number' && Number.isInteger(value) && value >= min && value <= max;
        }
        function isCount(value, max) {
            return isInteger(value, 0, max);
        }
        function isFiniteNumber(value) {
            return typeof value === 'number' && Number.isFinite(value);
        }
        function isTimestamp(value) {
            return value === undefined || value === null || isFiniteNumber(value) || isText(value, 64);
        }
        function isList(value, max, check) {
            return Array.isArray(value) && value.length <= max && value.every(check);
        }
        function isMetric(row) {
            return isRecord(row) && isText(row.label, 200) && isText(row.value, 200) && isText(row.description, 200)
                && (row.status === undefined || isOneOf(row.status, ['', 'warning', 'unavailable']));
        }
        function readMounts(value) {
            if (value == null)
                return null;
            if (!isRecord(value))
                throw Error('Invalid mounted storage summary');
            const { total, attention, critical, limited, root } = value;
            if (!isCount(total, 32) || !isCount(attention, total) || !isCount(critical, attention)
                || typeof limited !== 'boolean' || typeof root !== 'boolean' || (!total && (root || !limited))) {
                throw Error('Invalid mounted storage counts');
            }
            return { total, attention, critical, limited, root };
        }
        function isWebService(row) {
            return isRecord(row) && typeof row.id === 'string' && /^[a-f0-9]{24}$/.test(row.id)
                && isOneOf(row.status, serviceStates) && isText(row.text, 160);
        }
        function readData(resource, data, freshness) {
            switch (resource) {
                case 'host':
                case 'services':
                    if (!isList(data.metrics, 48, isMetric))
                        throw Error('Invalid metrics');
                    return resource === 'host' ? { resource, metrics: data.metrics, mounts: readMounts(data.mounts) }
                        : { resource, metrics: data.metrics };
                case 'web': {
                    const { counts, total, services } = data;
                    if (!isRecord(counts) || !isCount(total, 64) || !isList(services, 64, isWebService)) {
                        throw Error('Invalid web summary');
                    }
                    const { ready, attention, unavailable, unchecked } = counts;
                    if (!isCount(ready, 64) || !isCount(attention, 64) || !isCount(unavailable, 64) || !isCount(unchecked, 64)) {
                        throw Error('Invalid service counts');
                    }
                    return { resource, total, services, ready, attention, unavailable, unchecked };
                }
                case 'proxmox': {
                    const { guests, running } = data;
                    if (!(guests === null || isCount(guests, 512)) || !(running === null || isCount(running, 512))) {
                        throw Error('Invalid inventory summary');
                    }
                    return { resource, guests, running };
                }
                case 'audit': {
                    const { applicable, events, flagged } = data;
                    if (typeof applicable !== 'boolean' || !(events === null || isCount(events, 100))
                        || (flagged !== undefined && (events === null ? flagged !== null : !isCount(flagged, events)))) {
                        throw Error('Invalid audit summary');
                    }
                    return { resource, applicable, events, flagged };
                }
                case 'agents': {
                    // A cold, unavailable agent source has no saved counts to report.
                    if (freshness === 'unavailable' && Object.keys(data).length === 0)
                        return null;
                    const { running, queued, saved, paused, latest, started_at, scheduler_error } = data;
                    if (!isCount(running, 40) || !isCount(queued, 40) || !isCount(saved, 40) || !isCount(paused, 40)
                        || !isOneOf(latest, agentStates) || !isTimestamp(started_at) || typeof scheduler_error !== 'boolean') {
                        throw Error('Invalid agent summary');
                    }
                    return { resource, running, queued, saved, paused, latest, startedAt: started_at, schedulerError: scheduler_error };
                }
                case 'storage': {
                    const { state, started_at, finished_at, report_generated_at, scan_mode } = data;
                    if (!hasKey(scanLabels, state) || !isTimestamp(started_at)
                        || !(finished_at == null || isText(finished_at, 64))
                        || !(report_generated_at == null || isText(report_generated_at, 64))
                        || !(scan_mode === undefined || isOneOf(scan_mode, ['quick', 'extended']))) {
                        throw Error('Invalid scan status');
                    }
                    return { resource, state, startedAt: started_at, finishedAt: finished_at };
                }
                case 'storage-cleanup': {
                    const { state, operation, started_at, finished_at } = data;
                    if (!isTimestamp(started_at) || !(finished_at === null || isFiniteNumber(finished_at))) {
                        throw Error('Invalid cleanup timestamps');
                    }
                    if (state === 'running' && hasKey(cleanupOperations, operation)) {
                        return { resource, state, operation, startedAt: started_at, finishedAt: finished_at };
                    }
                    if (!hasKey(cleanupLabels, state))
                        throw Error('Invalid cleanup status');
                    return { resource, state, startedAt: started_at, finishedAt: finished_at };
                }
            }
        }
        return function readSnapshot(json, resource) {
            const value = JSON.parse(json);
            if (!isRecord(value) || value.schema !== 1 || value.resource !== resource
                || typeof value.revision !== 'string' || !/^[a-f0-9]{64}$/.test(value.revision)
                || !isOneOf(value.freshness, freshnessStates) || !(value.observed_at === null || isText(value.observed_at, 64))
                || !isInteger(value.interval_seconds, 5, 300) || !isInteger(value.stale_after_seconds, 1, 900)
                || !isList(value.warnings, 4, (item) => isText(item, 300)) || !isRecord(value.data)) {
                throw Error('Invalid status');
            }
            return {
                revision: value.revision, freshness: value.freshness, observedAt: value.observed_at,
                observedStamp: clock(value.observed_at), intervalSeconds: value.interval_seconds,
                staleAfterSeconds: value.stale_after_seconds, warnings: value.warnings,
                data: readData(resource, value.data, value.freshness), dataSignature: JSON.stringify(value.data),
            };
        };
    }
    const readSnapshot = createSnapshotReader();
    function setText(root, selector, value) {
        const element = root.querySelector(selector);
        if (element && element.textContent !== value)
            element.textContent = value;
    }
    function renderMetrics(root, rows) {
        for (const card of root.querySelectorAll('[data-panel-metric]')) {
            if (!(card instanceof HTMLElement))
                continue;
            const row = rows.find(item => item.label === card.dataset.panelMetric);
            const reading = row?.value ?? 'Unavailable';
            setText(card, '.metric-value', reading);
            setText(card, '.metric-description', row?.description
                ?? 'Not reported in the latest snapshot. Reload to inspect the current list.');
            const value = card.querySelector('.metric-value');
            if (!value)
                continue;
            const match = /^(\d{1,3})% used$/.exec(reading);
            const percent = match && Number(match[1]) <= 100 ? Number(match[1]) : null;
            const warning = (percent !== null && percent >= 80) || row?.status === 'warning' || reading === 'Reboot required';
            const state = reading === 'Unavailable' ? 'unavailable' : reading === 'active' || reading === 'failed' ? reading : '';
            value.className = 'metric-value ' + (warning ? 'warning' : state);
            let meter = card.querySelector('meter');
            if (row && percent !== null && !meter) {
                meter = document.createElement('meter');
                meter.min = 0;
                meter.max = 100;
                meter.low = 80;
                meter.high = 95;
                meter.optimum = 0;
                meter.setAttribute('aria-label', row.label + ' used');
                value.after(meter);
            }
            if (meter) {
                meter.hidden = percent === null;
                if (percent !== null)
                    meter.value = percent;
            }
        }
    }
    function renderLocalServices(root, rows) {
        renderMetrics(root, rows);
        const total = rows.length;
        const cards = root.querySelectorAll('[data-panel-metric]');
        const changed = total !== cards.length || Array.from(cards).some(card => !rows.some(row => row.label === card.getAttribute('data-panel-metric')));
        const change = root.querySelector('[data-service-change]');
        if (change instanceof HTMLElement)
            change.hidden = !changed;
        const empty = root.querySelector('[data-service-empty]');
        if (empty instanceof HTMLElement) {
            empty.hidden = changed;
            if (!changed)
                empty.textContent = 'No supported local services were found.';
        }
        const failed = rows.filter(row => row.value === 'failed').length;
        const unavailable = rows.filter(row => row.value === 'Unavailable').length;
        const other = total - failed - unavailable - rows.filter(row => row.value === 'active').length;
        const parts = [`${total} ${total === 1 ? 'record' : 'records'}`];
        if (failed)
            parts.push(`${failed} failed`);
        if (unavailable)
            parts.push(`${unavailable} unavailable`);
        if (other)
            parts.push(`${other} inactive or changing state`);
        if (total && parts.length === 1)
            parts.push('All active');
        setText(root, '[data-service-summary]', parts.join(' · '));
    }
    function renderElapsed(root, startedAt, running = true) {
        const elapsed = root.querySelector('[data-panel-elapsed]');
        if (elapsed instanceof HTMLElement) {
            elapsed.dataset.startedAt = String(startedAt ?? '');
            elapsed.hidden = !startedAt || !running;
        }
    }
    function applyStatus(root, data) {
        switch (data.resource) {
            case 'host':
                renderMetrics(root, data.metrics);
                break;
            case 'services':
                renderLocalServices(root, data.metrics);
                break;
            case 'web': {
                const count = data.attention + data.unavailable;
                const summary = [`${data.total} service${data.total === 1 ? '' : 's'}`];
                if (data.total)
                    summary.push(`${data.ready} responding`);
                if (count)
                    summary.push(`${count} ${count === 1 ? 'needs' : 'need'} attention`);
                if (data.unchecked)
                    summary.push(`${data.unchecked} not checked`);
                setText(root, '[data-web-summary]', summary.join(' · '));
                const cards = root.querySelectorAll('[data-panel-service]');
                let changed = cards.length !== data.total;
                for (const card of cards) {
                    const row = data.services.find(item => item.id === card.getAttribute('data-panel-service'));
                    if (!row)
                        changed = true;
                    const element = card.querySelector('.card-status');
                    if (element) {
                        element.textContent = row?.text ?? 'No longer reported; reload service links';
                        element.className = 'card-status ' + (row?.status ?? 'unchecked');
                    }
                }
                const notice = root.querySelector('[data-web-change]');
                if (notice instanceof HTMLElement)
                    notice.hidden = !changed;
                break;
            }
            case 'proxmox':
                setText(root, '[data-panel-summary]', data.guests === null ? 'Guest inventory unavailable'
                    : `${data.running} running · ${data.guests} reported guests and templates`);
                break;
            case 'agents': {
                const latest = data.latest === 'not-run' ? 'No runs yet'
                    : data.latest === 'progress' ? 'Latest run reported progress' : 'Latest run ' + data.latest;
                setText(root, '[data-panel-summary]', `${data.running} running · ${data.queued} queued · ${data.saved} saved · `
                    + `${data.paused} auto-paused · ${latest}` + (data.schedulerError ? ' · Scheduler needs attention' : ''));
                renderElapsed(root, data.startedAt);
                break;
            }
            case 'storage':
            case 'storage-cleanup': {
                const running = data.state === 'running';
                const summary = data.resource === 'storage' ? scanLabels[data.state]
                    : data.state === 'running' ? cleanupOperations[data.operation] : cleanupLabels[data.state];
                setText(root, '[data-panel-summary]', summary);
                const link = root.querySelector('[data-panel-results]');
                if (link instanceof HTMLElement) {
                    // Scans report ISO strings while cleanup reports Unix seconds.
                    const loaded = link.dataset.loadedAt;
                    link.hidden = running || (data.resource === 'storage'
                        ? data.state === 'idle' || data.finishedAt === loaded
                        : data.finishedAt === null || data.finishedAt === Number(loaded));
                }
                renderElapsed(root, data.startedAt, running);
                break;
            }
        }
    }
    function sourceHealth(value, now = Date.now()) {
        if (value.freshness === 'unavailable')
            return 'unavailable';
        if (!Number.isFinite(value.observedStamp) || value.observedStamp > now)
            return 'unknown';
        return now - value.observedStamp > value.staleAfterSeconds * 1000 ? 'stale' : value.freshness;
    }
    function ageLabel(stamp, now) {
        if (!Number.isFinite(stamp) || stamp > now)
            return 'Observation time unknown';
        const seconds = Math.floor((now - stamp) / 1000);
        const age = seconds < 60 ? `${seconds}s` : seconds < 3600 ? `${Math.floor(seconds / 60)}m` : `${Math.floor(seconds / 3600)}h`;
        return `Updated ${age} ago`;
    }
    function announce(region, message) {
        setText(region.root, '[data-panel-announcement]', `${region.label}: ${message}`);
    }
    function updateFocus(key, label) {
        const link = document.querySelector(`[data-focus="${key}"]`);
        if (!(link instanceof HTMLElement))
            return;
        if (link.textContent !== label)
            link.textContent = label;
        link.hidden = !label;
    }
    function renderMounts(mounts, loadedMounts) {
        let label = mounts?.limited || !mounts ? 'Check mounted storage' : '';
        if (mounts?.attention) {
            label = `${mounts.attention} filesystem${mounts.attention === 1 ? '' : 's'} at 80% or more`;
            if (mounts.critical)
                label += ` · ${mounts.critical} critical`;
        }
        updateFocus('mounts', label);
        const notice = document.querySelector('[data-mount-change]');
        if (notice instanceof HTMLElement)
            notice.hidden = JSON.stringify(mounts) === JSON.stringify(loadedMounts);
    }
    function renderFocus(value, source, loadedMounts) {
        const { data } = value;
        const limited = source !== 'fresh';
        if (data?.resource === 'host') {
            const issues = data.metrics.filter(row => {
                if (loadedMounts?.root && (row.label === 'Root disk' || row.label === 'Root inodes'))
                    return false;
                return row.status === 'warning' || row.value === 'Reboot required' || /^(?:[89]\d|100)% used$/.test(row.value);
            });
            updateFocus('host', issues.length ? 'Check ' + issues.map(row => row.label).join(', ') : limited ? 'Check host readings' : '');
            if (loadedMounts && source !== 'unavailable')
                renderMounts(data.mounts, loadedMounts);
        }
        else if (data?.resource === 'web') {
            const count = data.attention + data.unavailable;
            updateFocus('web', count ? `Check ${count} web service${count === 1 ? '' : 's'}` : limited ? 'Check service readings' : '');
        }
        else if (data?.resource === 'audit') {
            const label = data.flagged ? `Review ${data.flagged} audit event${data.flagged === 1 ? '' : 's'}`
                : limited || data.events === null ? 'Check audit coverage' : '';
            updateFocus('audit', data.applicable ? label : '');
        }
        else if (data?.resource === 'agents' || data === null) {
            const issue = limited || data?.paused || data?.schedulerError || data?.latest === 'failed'
                || data?.latest === 'interrupted' || data?.latest === 'blocked';
            updateFocus('agents', issue ? 'Review agent activity' : '');
            updateFocus('work', data && source !== 'unavailable' && (data.running || data.queued)
                ? `${data.running} running · ${data.queued} queued` : '');
        }
    }
    function renderAge(region) {
        const { root, value } = region;
        if (!value)
            return;
        const now = Date.now();
        const source = sourceHealth(value, now);
        if (region.lastHealth !== source)
            renderFocus(value, source, region.loadedMounts);
        setText(root, '[data-source-time]', ageLabel(value.observedStamp, now));
        setText(root, '[data-source-health]', source.charAt(0).toUpperCase() + source.slice(1));
        root.dataset.sourceHealth = source;
        const time = root.querySelector('[data-source-time]');
        if (time instanceof HTMLTimeElement) {
            time.title = value.observedAt || 'Observation time unknown';
            if (value.observedAt)
                time.dateTime = value.observedAt;
            else
                time.removeAttribute('datetime');
        }
        setText(root, '[data-source-warnings]', value.warnings.join(' '));
        const elapsed = root.querySelector('[data-panel-elapsed]');
        if (elapsed instanceof HTMLElement && !elapsed.hidden) {
            const start = clock(elapsed.dataset.startedAt);
            elapsed.textContent = Number.isFinite(start) && start <= now
                ? `${Math.floor((now - start) / 1000)}s elapsed` : 'Start time unknown';
        }
        if (region.lastHealth && region.lastHealth !== source)
            announce(region, `source ${source}.`);
        region.lastHealth = source;
    }
    function transport(region, state, message) {
        region.root.dataset.transport = state;
        setText(region.root, '[data-panel-transport]', message);
    }
    function authorizationError(region) {
        transport(region, 'authorization-error', 'Sign in again, then refresh status.');
    }
    function renderCurrent(region, paused) {
        transport(region, paused ? 'paused' : 'current', paused ? 'Updates paused' : 'Automatic updates on');
    }
    function renderPause(region, paused) {
        const label = paused ? 'Resume updates' : 'Pause updates';
        if (region.pauseButton.textContent !== label)
            region.pauseButton.textContent = label;
    }
    function renderSnapshot(region, value, initial = false) {
        const { data } = value;
        // The table and choice of fallback root cards belong to the initial HTML.
        if (initial && data?.resource === 'host')
            region.loadedMounts = data.mounts;
        // Scans and runs may finish during rendering and return 304 on the first poll.
        const scan = data?.resource === 'storage' || data?.resource === 'storage-cleanup';
        if (data && value.freshness !== 'unavailable' && (!initial || scan))
            applyStatus(region.root, data);
        if (data?.resource === 'audit') {
            if (initial)
                region.loadedAudit = value;
            if (data.events !== null && value.freshness !== 'unavailable') {
                const events = `${data.events} event${data.events === 1 ? '' : 's'} in the export`;
                const flagged = data.flagged ? ` · ${data.flagged} warning/error event${data.flagged === 1 ? '' : 's'}` : '';
                region.lastAuditSummary = events + flagged;
            }
            const retained = value.freshness === 'unavailable' && region.lastAuditSummary;
            const summary = retained ? 'Last known · ' + retained : region.lastAuditSummary ?? '';
            setText(region.root, '[data-panel-summary]', data.applicable ? summary : 'Kernel audit not applicable');
            const loaded = region.loadedAudit;
            const notice = region.root.querySelector('[data-audit-change]');
            if (notice instanceof HTMLElement) {
                notice.hidden = loaded?.observedAt === value.observedAt && loaded.dataSignature === value.dataSignature;
            }
        }
        if (data?.resource === 'agents' && sourceHealth(value, Date.now()) === 'fresh') {
            const active = document.querySelector('[data-active-start]');
            if (active instanceof HTMLElement && (!data.running ||
                (data.startedAt != null && clock(data.startedAt) !== clock(active.dataset.activeStart)))) {
                setText(active, '[data-active-state]', 'Earlier run');
                setText(active, '[data-active-note]', 'Queue activity changed. Open this run for its latest status and report.');
                const report = active.querySelector('[data-run-report]');
                if (report instanceof HTMLElement)
                    report.hidden = false;
            }
        }
        const previous = region.value;
        if (previous) {
            const now = Date.now();
            const health = sourceHealth(value, now);
            if (value.dataSignature !== previous.dataSignature || health !== sourceHealth(previous, now)) {
                announce(region, `status changed; source ${health}.`);
            }
        }
        region.value = value;
        renderFocus(value, sourceHealth(value), region.loadedMounts);
    }
    function startPolling() {
        const pauseKey = 'basaltwater.panel.updates-paused';
        const regions = [];
        let paused = readPause(false);
        function schedule(region, delay) {
            window.clearTimeout(region.timer);
            if (!paused && !document.hidden && !region.authorization) {
                // A server hint can exceed the browser's timer range. Refresh rechecks the deadline.
                region.timer = window.setTimeout(() => void refresh(region), Math.min(delay, 2 ** 31 - 1));
            }
        }
        function retryDelay(hint) {
            if (!hint)
                return 0;
            const delay = /^\d+$/.test(hint) ? Number(hint) * 1000 : Math.max(0, Date.parse(hint) - Date.now());
            return Number.isFinite(delay) ? delay : 0;
        }
        function backoff(region) {
            return Math.min(300000, region.interval * 2 ** Math.min(region.failures, 5)) * (1 + Math.random() / 5);
        }
        async function refresh(region, manual = false) {
            if (document.hidden || region.request || (!manual && (paused || region.authorization)))
                return;
            // A manual read can skip local backoff, but never the server's Retry-After.
            const deadline = manual ? region.retryAt : region.automaticRetryAt;
            const now = Date.now();
            if (deadline > now) {
                const message = `Retry after ${new Date(deadline).toLocaleTimeString()}. Last values retained.`;
                transport(region, 'connection-error', message);
                if (manual)
                    announce(region, message);
                schedule(region, region.automaticRetryAt - now);
                return;
            }
            region.authorization = false;
            const request = { controller: new AbortController(), cancelled: false };
            region.request = request;
            const { controller } = request;
            const timeout = window.setTimeout(() => controller.abort(), 30000);
            transport(region, 'updating', 'Updating status…');
            let retry = 0;
            try {
                const previous = region.value;
                const response = await fetch('/api/panel/v1/' + region.name, {
                    credentials: 'same-origin', cache: 'no-store', redirect: 'error', signal: controller.signal,
                    headers: previous ? { 'If-None-Match': '"' + previous.revision + '"' } : {},
                });
                controller.signal.throwIfAborted();
                if (response.status === 401 || response.status === 403) {
                    region.authorization = true;
                    authorizationError(region);
                    announce(region, 'sign in again to update status.');
                    return;
                }
                let value;
                if (response.status === 304) {
                    if (!previous)
                        throw Error('Missing snapshot');
                    value = previous;
                }
                else {
                    if (!response.ok) {
                        retry = retryDelay(response.headers.get('Retry-After'));
                        throw Error('Status delayed');
                    }
                    if (!response.headers.get('Content-Type')?.startsWith('application/json'))
                        throw Error('Invalid response');
                    const body = await response.text();
                    controller.signal.throwIfAborted();
                    if (body.length > 24576)
                        throw Error('Oversized response');
                    value = readSnapshot(body, region.name);
                    renderSnapshot(region, value);
                }
                region.failures = 0;
                region.retryAt = 0;
                region.automaticRetryAt = 0;
                region.interval = value.intervalSeconds * 1000;
                renderAge(region);
                renderCurrent(region, paused);
            }
            catch {
                if (!request.cancelled) {
                    region.failures += 1;
                    const failedAt = Date.now();
                    region.retryAt = failedAt + retry;
                    region.automaticRetryAt = failedAt + Math.max(retry, backoff(region));
                    transport(region, 'connection-error', paused ? 'Status delayed · updates paused · last values retained'
                        : 'Status delayed · retrying · last values retained');
                    if (region.failures === 1)
                        announce(region, 'status delayed; last values retained.');
                }
            }
            finally {
                window.clearTimeout(timeout);
                region.request = null;
                const delay = region.failures ? region.automaticRetryAt - Date.now() : region.interval * (1 + Math.random() / 10);
                schedule(region, region.resumeAfterRequest ? Math.random() * 1000 : delay);
                region.resumeAfterRequest = false;
            }
        }
        function suspend() {
            for (const region of regions) {
                window.clearTimeout(region.timer);
                if (region.request) {
                    region.request.cancelled = true;
                    region.request.controller.abort();
                }
                if (region.authorization)
                    authorizationError(region);
                else
                    transport(region, paused ? 'paused' : 'suspended', paused ? 'Updates paused' : 'Updates suspended while hidden');
            }
        }
        function resume() {
            for (const region of regions) {
                if (region.authorization)
                    authorizationError(region);
                else if (region.request)
                    region.resumeAfterRequest = true;
                else
                    schedule(region, Math.random() * 1000);
            }
        }
        function readPause(fallback) {
            try {
                return sessionStorage.getItem(pauseKey) === '1';
            }
            catch {
                return fallback;
            }
        }
        function togglePause() {
            paused = !paused;
            try {
                sessionStorage.setItem(pauseKey, paused ? '1' : '0');
            }
            catch {
                // The in-memory preference still applies if session storage is unavailable.
            }
            for (const region of regions)
                renderPause(region, paused);
            if (paused)
                suspend();
            else
                resume();
        }
        for (const root of document.querySelectorAll('[data-panel-resource]')) {
            if (!(root instanceof HTMLElement))
                continue;
            const { panelResource: name, panelLabel, panelSnapshot } = root.dataset;
            if (!hasKey(intervals, name))
                continue;
            const controls = root.querySelector('[data-update-controls]');
            const refreshButton = root.querySelector('[data-panel-refresh]');
            const pauseButton = root.querySelector('[data-panel-pause]');
            if (!(controls instanceof HTMLElement) || !(refreshButton instanceof HTMLButtonElement)
                || !(pauseButton instanceof HTMLButtonElement))
                continue;
            const region = {
                root, name, label: panelLabel ?? name, pauseButton, interval: intervals[name] * 1000,
                value: null, failures: 0, retryAt: 0, automaticRetryAt: 0,
                authorization: false, request: null, resumeAfterRequest: false,
            };
            if (panelSnapshot !== undefined) {
                try {
                    renderSnapshot(region, readSnapshot(panelSnapshot, name), true);
                }
                catch {
                    // A full snapshot can recover on the first request; keep the rendered values meanwhile.
                }
            }
            controls.hidden = false;
            refreshButton.addEventListener('click', () => {
                window.clearTimeout(region.timer);
                void refresh(region, true);
            });
            pauseButton.addEventListener('click', togglePause);
            regions.push(region);
            renderPause(region, paused);
            renderCurrent(region, paused);
            renderAge(region);
            schedule(region, 500 + Math.random() * 2500);
        }
        if (!regions.length)
            return;
        document.addEventListener('visibilitychange', () => {
            if (document.hidden)
                suspend();
            else {
                for (const region of regions)
                    renderAge(region);
                resume();
            }
        });
        window.addEventListener('pagehide', suspend);
        window.addEventListener('pageshow', event => {
            if (!event.persisted)
                return;
            // Another page in this tab can change the pause preference before history restoration.
            paused = readPause(paused);
            for (const region of regions)
                renderPause(region, paused);
            if (paused)
                suspend();
            else
                resume();
        });
        window.setInterval(() => {
            if (!document.hidden)
                for (const region of regions)
                    renderAge(region);
        }, 1000);
    }
    startPolling();
})();
