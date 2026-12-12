"""CSP-pinned progressive enhancement for panel timestamps and status regions."""

from __future__ import annotations

import base64
import hashlib
import html
import json
from datetime import datetime, timezone
from typing import Any

SCRIPT = r'''(() => {
  'use strict';
  const registry = {host: 30, web: 60, proxmox: 60, audit: 300, agents: 30, storage: 60, 'storage-cleanup': 60, services: 30};
  const key = 'basaltwater.panel.updates-paused';
  let paused = false;
  try { paused = sessionStorage.getItem(key) === '1'; } catch (_) {}
  const regions = [];
  const sectionToggle = document.querySelector('#dashboard-sections button');
  if (sectionToggle) {
    sectionToggle.setAttribute('aria-expanded', 'false');
    sectionToggle.addEventListener('click', () => {
      sectionToggle.setAttribute('aria-expanded', String(sectionToggle.getAttribute('aria-expanded') !== 'true'));
    });
    document.getElementById('dashboard-sections').addEventListener('keydown', event => {
      if (event.key === 'Escape' && sectionToggle.offsetWidth && sectionToggle.getAttribute('aria-expanded') === 'true') {
        sectionToggle.setAttribute('aria-expanded', 'false');
        sectionToggle.focus();
      }
    });
  }
  const text = (root, selector, value) => {
    const element = root.querySelector(selector);
    if (element && element.textContent !== String(value)) element.textContent = value;
  };
  const clock = value => value === null || value === '' ? NaN
    : typeof value === 'number' || /^\d{1,12}(\.\d+)?$/.test(value) ? Number(value) * 1000 : Date.parse(value);
  const health = value => {
    const stamp = clock(value.observed_at);
    if (value.freshness === 'unavailable') return 'unavailable';
    if (!Number.isFinite(stamp) || stamp > Date.now()) return 'unknown';
    return Date.now() - stamp > value.stale_after_seconds * 1000 ? 'stale' : value.freshness;
  };
  const age = stamp => {
    if (!Number.isFinite(stamp) || stamp > Date.now()) return 'Observation time unknown';
    const seconds = Math.floor((Date.now() - stamp) / 1000);
    return `Updated ${seconds < 60 ? seconds + 's' : seconds < 3600 ? Math.floor(seconds / 60) + 'm' : Math.floor(seconds / 3600) + 'h'} ago`;
  };
  function valid(value, name) {
    if (!value || value.schema !== 1 || value.resource !== name || !/^[a-f0-9]{64}$/.test(value.revision)
        || !['fresh', 'stale', 'unknown', 'incomplete', 'unavailable'].includes(value.freshness)
        || !(value.observed_at === null || typeof value.observed_at === 'string')
        || !Number.isInteger(value.interval_seconds) || value.interval_seconds < 5 || value.interval_seconds > 300
        || !Number.isInteger(value.stale_after_seconds) || value.stale_after_seconds < 1 || value.stale_after_seconds > 900
        || !Array.isArray(value.warnings) || value.warnings.length > 4
        || value.warnings.some(item => typeof item !== 'string' || item.length > 300)
        || !value.data || typeof value.data !== 'object' || Array.isArray(value.data)) throw Error('Invalid status');
    if (['host', 'services'].includes(name) && (!Array.isArray(value.data.metrics) || value.data.metrics.length > 48
        || value.data.metrics.some(row => !row || ['label', 'value', 'description'].some(field =>
          typeof row[field] !== 'string' || row[field].length > 200)))) throw Error('Invalid metrics');
    return value;
  }
  function metrics(root, rows) {
    for (const element of root.querySelectorAll('[data-panel-metric]')) {
      const row = rows.find(item => item.label === element.dataset.panelMetric) || {
        value: 'Unavailable', description: 'Not reported in the latest snapshot. Reload to inspect the current list.',
      };
      text(element, '.metric-value', row.value);
      text(element, '.metric-description', row.description);
      const value = element.querySelector('.metric-value');
      const match = /^(\d{1,3})% used$/.exec(row.value);
      const percent = match && Number(match[1]) <= 100 ? Number(match[1]) : null;
      value.className = 'metric-value ' + (percent !== null && percent >= 80 || row.status === 'warning' || row.value === 'Reboot required'
        ? 'warning' : row.value === 'Unavailable' ? 'unavailable' : row.value === 'active' ? 'active' : row.value === 'failed' ? 'failed' : '');
      let meter = element.querySelector('meter');
      if (percent !== null && !meter) {
        meter = document.createElement('meter');
        meter.min = 0; meter.max = 100; meter.low = 80; meter.high = 95; meter.optimum = 0;
        meter.setAttribute('aria-label', row.label + ' used');
        value.after(meter);
      }
      if (meter) { meter.hidden = percent === null; if (percent !== null) meter.value = percent; }
    }
  }
  function apply(region, value) {
    const root = region.root, data = value.data;
    if (['host', 'services'].includes(region.name)) metrics(root, data.metrics);
    if (region.name === 'services') {
      const attention = data.metrics.filter(row => row.value !== 'active').length;
      const total = data.metrics.length;
      const cards = root.querySelectorAll('[data-panel-metric]');
      const changed = total !== cards.length || Array.from(cards).some(card =>
        !data.metrics.some(row => row.label === card.dataset.panelMetric));
      root.querySelector('[data-service-change]').hidden = !changed;
      const empty = root.querySelector('[data-service-empty]');
      if (empty) {
        empty.hidden = changed;
        if (!changed) empty.textContent = 'No supported local services were found.';
      }
      text(root, '[data-service-summary]', `${total} ${total === 1 ? 'record' : 'records'}${attention ? ` · ${attention} inactive or unavailable` : ''} · cached up to 30 seconds`);
    }
    if (region.name === 'web') {
      const counts = data.counts;
      if (!counts || !Array.isArray(data.services) || data.services.length > 64) throw Error('Invalid web summary');
      const keys = ['total', 'ready', 'attention', 'unavailable', 'unchecked'];
      if (keys.some(key => !Number.isInteger(key === 'total' ? data.total : counts[key])
          || (key === 'total' ? data.total : counts[key]) < 0 || (key === 'total' ? data.total : counts[key]) > 64)
          || data.services.some(row => !row || !/^[a-f0-9]{24}$/.test(row.id)
            || !['ready', 'attention', 'unavailable', 'unchecked'].includes(row.status)
            || typeof row.text !== 'string' || row.text.length > 160)) throw Error('Invalid service status');
      text(root, '[data-web-summary]', `${data.total} services · ${counts.ready} responding · ${counts.attention + counts.unavailable} need attention · ${counts.unchecked} not checked`);
      for (const card of root.querySelectorAll('[data-panel-service]')) {
        const row = data.services.find(item => item.id === card.dataset.panelService);
        const element = card.querySelector('.card-status');
        if (element) { element.textContent = row ? row.text : 'No longer reported; reload service links';
          element.className = 'card-status ' + (row ? row.status : 'unchecked'); }
      }
    }
    if (region.name === 'proxmox') {
      if (!['guests', 'running'].every(key => data[key] === null || Number.isInteger(data[key]) && data[key] >= 0 && data[key] <= 512)) throw Error('Invalid inventory summary');
      text(root, '[data-panel-summary]', data.guests === null ? 'Guest inventory unavailable' : `${data.running} running · ${data.guests} reported guests and templates`);
    }
    if (region.name === 'audit') {
      if (typeof data.applicable !== 'boolean' || !(data.events === null || Number.isInteger(data.events) && data.events >= 0 && data.events <= 100)) throw Error('Invalid audit summary');
      text(root, '[data-panel-summary]', data.applicable === false ? 'Kernel audit not applicable' : data.events === null ? 'Audit collection unavailable' : `${data.events} events in the exported snapshot`);
    }
    if (region.name === 'agents') {
      if (!['running', 'queued', 'saved', 'paused'].every(key => Number.isInteger(data[key]) && data[key] >= 0 && data[key] <= 40)
          || !['running', 'completed', 'failed', 'cancelled', 'interrupted', 'not-run'].includes(data.latest)) throw Error('Invalid agent summary');
      const latest = data.latest === 'not-run' ? 'No runs yet' : 'Latest run ' + data.latest;
      text(root, '[data-panel-summary]', `${data.running} running · ${data.queued} queued · ${data.saved} saved · ${data.paused} auto-paused · ${latest}`
        + (data.scheduler_error ? ' · Scheduler needs attention' : ''));
    }
    if (region.name === 'storage') {
      if (!['idle', 'running', 'complete', 'partial', 'failed'].includes(data.state)) throw Error('Invalid scan status');
      const labels = {idle: 'Ready to inspect', running: 'Diagnostic running', complete: 'Diagnostic complete', partial: 'Partial estimate', failed: 'Diagnostic could not finish'};
      text(root, '[data-panel-summary]', labels[data.state]);
      const link = root.querySelector('[data-panel-results]');
      if (link) link.hidden = data.state === 'running' || data.state === 'idle' || data.finished_at === link.dataset.loadedAt;
    }
    if (region.name === 'storage-cleanup') {
      const states = {idle: 'Ready to inspect', complete: 'Results available', failed: 'Cleanup action needs attention'};
      const operations = {inspect: 'Inspecting cleanup candidates', preview: 'Checking selected output',
        apply: 'Removing reviewed output', managed: 'Requesting managed cleanup'};
      const running = data.state === 'running';
      if (!(running ? Object.hasOwn(operations, data.operation) : Object.hasOwn(states, data.state))
          || !(data.finished_at === null || Number.isFinite(data.finished_at))) throw Error('Invalid cleanup status');
      text(root, '[data-panel-summary]', running ? operations[data.operation] : states[data.state]);
      const link = root.querySelector('[data-panel-results]');
      if (link) link.hidden = running || data.finished_at === null || data.finished_at === Number(link.dataset.loadedAt);
    }
    const elapsed = root.querySelector('[data-panel-elapsed]');
    if (elapsed) { elapsed.dataset.startedAt = data.started_at ?? '';
      elapsed.hidden = !data.started_at || ['storage', 'storage-cleanup'].includes(region.name) && data.state !== 'running'; }
  }
  function announce(region, message) { text(region.root, '[data-panel-announcement]', message); }
  function renderAge(region) {
    if (!region.value) return;
    const value = region.value, stamp = clock(value.observed_at), source = health(value);
    text(region.root, '[data-source-time]', age(stamp));
    text(region.root, '[data-source-health]', source.charAt(0).toUpperCase() + source.slice(1));
    region.root.dataset.sourceHealth = source;
    const time = region.root.querySelector('[data-source-time]');
    time.title = value.observed_at || 'Observation time unknown';
    if (value.observed_at) time.dateTime = value.observed_at; else time.removeAttribute('datetime');
    text(region.root, '[data-source-warnings]', value.warnings.join(' '));
    const elapsed = region.root.querySelector('[data-panel-elapsed]');
    if (elapsed && !elapsed.hidden) {
      const start = clock(elapsed.dataset.startedAt);
      elapsed.textContent = Number.isFinite(start) && start <= Date.now()
        ? Math.floor((Date.now() - start) / 1000) + 's elapsed' : 'Start time unknown';
    }
    if (region.lastHealth && region.lastHealth !== source) announce(region, `${region.label}: source ${source}.`);
    region.lastHealth = source;
  }
  function transport(region, state, message) {
    region.root.dataset.transport = state;
    text(region.root, '[data-panel-transport]', message);
  }
  function authorizationError(region) {
    transport(region, 'authorization-error', 'Sign in again, then refresh status.');
  }
  function schedule(region, delay) {
    clearTimeout(region.timer);
    if (!paused && !document.hidden && !region.authorization) region.timer = setTimeout(() => refresh(region), delay);
  }
  async function refresh(region, manual = false) {
    if (document.hidden || region.inflight || (!manual && (paused || region.authorization))) return;
    if (Date.now() < region.retryAt) {
      const remaining = region.retryAt - Date.now();
      if (manual) {
        const message = `Retry after ${new Date(region.retryAt).toLocaleTimeString()}. Last values retained.`;
        transport(region, 'connection-error', message);
        announce(region, region.label + ': ' + message);
      }
      schedule(region, remaining);
      return;
    }
    region.authorization = false;
    region.inflight = true;
    region.cancelled = false;
    region.controller = new AbortController();
    const timeout = setTimeout(() => region.controller.abort(), 30000);
    transport(region, 'updating', 'Updating status…');
    let retry = 0;
    try {
      const response = await fetch('/api/panel/v1/' + region.name, {
        credentials: 'same-origin', cache: 'no-store', redirect: 'error', signal: region.controller.signal,
        headers: region.value ? {'If-None-Match': '"' + region.value.revision + '"'} : {},
      });
      if ([401, 403].includes(response.status)) {
        region.authorization = true;
        authorizationError(region);
        announce(region, `${region.label}: sign in again to update status.`);
        return;
      }
      if (!response.ok && response.status !== 304) {
        const hint = response.headers.get('Retry-After');
        if (hint) retry = /^\d+$/.test(hint) ? Number(hint) * 1000 : Math.max(0, Date.parse(hint) - Date.now());
        throw Error('Status delayed');
      }
      if (response.status !== 304) {
        if (!(response.headers.get('Content-Type') || '').startsWith('application/json')) throw Error('Invalid response');
        const body = await response.text();
        if (body.length > 24576) throw Error('Oversized response');
        const value = valid(JSON.parse(body), region.name);
        const changed = region.value && (JSON.stringify(value.data) !== JSON.stringify(region.value.data) || health(value) !== health(region.value));
        // An unavailable source has no new values to apply. Keep the last good
        // values visible, alongside the explicit source health and warning.
        if (value.freshness !== 'unavailable') apply(region, value);
        region.value = value;
        if (changed) announce(region, `${region.label}: status changed; source ${health(value)}.`);
      } else if (!region.value) throw Error('Missing snapshot');
      region.failures = 0;
      region.retryAt = 0;
      region.interval = region.value.interval_seconds * 1000;
      renderAge(region);
      transport(region, paused ? 'paused' : 'current', paused ? 'Updates paused' : 'Automatic updates on');
    } catch (_) {
      if (!region.cancelled) {
        region.failures += 1;
        region.retryAt = Date.now() + (Number.isFinite(retry) ? retry : 0);
        transport(region, 'connection-error', paused ? 'Status delayed · updates paused · last values retained'
          : 'Status delayed · retrying · last values retained');
        if (region.failures === 1) announce(region, `${region.label}: status delayed; last values retained.`);
      }
    } finally {
      clearTimeout(timeout);
      region.inflight = false;
      region.controller = null;
      const delay = region.failures ? Math.max(region.retryAt - Date.now(), Math.min(300000, region.interval * 2 ** Math.min(region.failures, 5)) * (1 + Math.random() / 5)) : region.interval * (1 + Math.random() / 10);
      schedule(region, region.resume ? Math.random() * 1000 : delay);
      region.resume = false;
    }
  }
  function suspend() {
    for (const region of regions) {
      clearTimeout(region.timer);
      if (region.controller) { region.cancelled = true; region.controller.abort(); }
      if (region.authorization) authorizationError(region);
      else transport(region, paused ? 'paused' : 'suspended', paused ? 'Updates paused' : 'Updates suspended while hidden');
    }
  }
  function resume() {
    for (const region of regions) {
      if (region.authorization) authorizationError(region);
      else if (region.inflight) region.resume = true;
      else schedule(region, Math.random() * 1000);
    }
  }
  function watchPublishing(url, interval, active, applyFragment, error, idleDelay = () => interval) {
    if (!active()) return;
    let timer, controller, retryAt = 0, failures = 0, stopped = false;
    function schedulePoll(delay) {
      clearTimeout(timer);
      if (!document.hidden && !controller && !stopped && active()) {
        timer = setTimeout(poll, Math.max(delay, retryAt - Date.now()));
      }
    }
    async function poll() {
      if (document.hidden || controller || stopped) return;
      controller = new AbortController();
      const deadline = setTimeout(() => controller.abort(), 10000);
      try {
        const response = await fetch(url, {
          credentials: 'same-origin', cache: 'no-store', redirect: 'error', signal: controller.signal,
        });
        if ([401, 403, 404].includes(response.status)) {
          stopped = true;
          error.textContent = 'Live updates are unavailable. Reload this page to resume.';
          return;
        }
        if (!response.ok || !(response.headers.get('Content-Type') || '').startsWith('text/html')) {
          const retry = Number(response.headers.get('Retry-After'));
          if (retry > 0) retryAt = Date.now() + retry * 1000;
          throw Error('Publishing status unavailable');
        }
        const template = document.createElement('template');
        template.innerHTML = await response.text();
        if (!document.hidden && !controller.signal.aborted) {
          applyFragment(template.content);
          failures = 0;
          retryAt = 0;
          error.textContent = '';
        }
      } catch (_) {
        if (!document.hidden && controller.signal.reason !== 'hidden') {
          failures = Math.min(5, failures + 1);
          error.textContent = 'Live updates are delayed. Retrying automatically.';
        }
      } finally {
        clearTimeout(deadline);
        const resume = controller.signal.reason === 'hidden';
        controller = null;
        schedulePoll(resume ? 0 : failures ? Math.min(30000, interval * 2 ** failures) : idleDelay());
      }
    }
    function suspendPoll() {
      clearTimeout(timer);
      controller?.abort('hidden');
    }
    document.addEventListener('visibilitychange', () => {
      if (document.hidden) suspendPoll();
      else schedulePoll(0);
    });
    window.addEventListener('pagehide', suspendPoll);
    window.addEventListener('pageshow', event => { if (event.persisted) schedulePoll(0); });
    schedulePoll(interval / 5);
  }
  function preserveDisclosures(previous, next) {
    const disclosures = new Map(Array.from(previous.querySelectorAll('details'), details =>
      [details.dataset.publishingCard || details.firstElementChild.textContent, details.open]));
    for (const details of next.querySelectorAll('details')) {
      const key = details.dataset.publishingCard || details.firstElementChild.textContent;
      if (disclosures.has(key)) details.open = disclosures.get(key);
    }
  }
  function preserveForms(previous, next) {
    // Move only forms whose exact server-rendered action, fields and CSRF
    // token are still valid. Their live input values never enter the response.
    const remaining = Array.from(previous.querySelectorAll('form'));
    for (const form of next.querySelectorAll('form')) {
      const index = remaining.findIndex(old => old.isEqualNode(form));
      if (index >= 0) form.replaceWith(remaining.splice(index, 1)[0]);
    }
  }
  function restoreFocus(region, field) {
    if (field && region.contains(field) && document.activeElement !== field) field.focus({preventScroll: true});
  }
  function applyAccountCards(root, fragment) {
    const incoming = fragment.querySelector('[data-publishing-accounts]');
    const lists = Array.from(root.querySelectorAll('[data-publishing-list]'), current =>
      [current, incoming?.querySelector(`[data-publishing-list="${current.dataset.publishingList}"]`)]);
    if (lists.some(([, next]) => !next)) throw Error('Invalid account status');
    const announcement = root.closest('#accounts').querySelector('[data-publishing-announcement]');
    const messages = [];
    const focused = document.activeElement;
    for (const [current, nextList] of lists) {
      const cards = new Map(Array.from(current.children, card => [card.dataset.publishingCard, card]));
      for (const next of Array.from(nextList.children)) {
        const previous = cards.get(next.dataset.publishingCard);
        cards.delete(next.dataset.publishingCard);
        if (previous) {
          preserveDisclosures(previous, next);
          if (previous.isEqualNode(next)) continue;
          preserveForms(previous, next);
          previous.replaceWith(next);
        } else current.append(next);
        const message = next.querySelector('[data-sign-in-message]');
        if (message) messages.push(next.querySelector('h3').textContent + '. ' + message.textContent);
      }
      for (const obsolete of cards.values()) obsolete.remove();
    }
    restoreFocus(root, focused);
    if (messages.length) announcement.textContent = messages.join(' ');
  }
  function applyPublishingWorkflow(root, fragment) {
    const ids = ['publishing-activity', 'builds', 'history', 'releases', 'release-overview', 'jobs'];
    const sections = ids.map(id => [document.getElementById(id), fragment.getElementById(id)]);
    if (sections.some(([current, next]) => current && !next)) throw Error('Invalid publishing status');
    const main = root.closest('.publishing');
    const active = root.dataset.active;
    const focused = document.activeElement;
    for (const [current, next] of sections) {
      if (!current || !next) continue;
      const previousCards = new Map(Array.from(current.querySelectorAll('[data-publishing-card]'), card =>
        [card.dataset.publishingCard, card]));
      for (const card of next.querySelectorAll('[data-publishing-card]')) {
        const previous = previousCards.get(card.dataset.publishingCard);
        if (previous) {
          if (card.tagName === 'DETAILS') card.open = previous.open;
          if (card.matches('.publishing-record-card, [data-publishing-schedule]')) preserveDisclosures(previous, card);
        }
      }
      if (current.isEqualNode(next)) continue;
      for (const card of next.querySelectorAll('.publishing-record-card, [data-publishing-schedule]')) {
        const previous = previousCards.get(card.dataset.publishingCard);
        if (previous) preserveForms(previous, card);
      }
      const target = current.id === 'builds' && location.hash.startsWith('#preparation-') ?
        document.getElementById(location.hash.slice(1)) : null;
      const nextTarget = target && fragment.getElementById(target.id);
      const top = nextTarget?.closest('details:not([open])') ? target.getBoundingClientRect().top : null;
      current.replaceChildren(...next.childNodes);
      if (top !== null && top >= 0 && top < window.innerHeight) {
        nextTarget.closest('details').open = true;
        window.scrollBy(0, nextTarget.getBoundingClientRect().top - top);
      }
      if (current === root) {
        root.dataset.active = next.dataset.active;
        root.dataset.watchSchedules = next.dataset.watchSchedules;
      }
    }
    const progressUpdates = new Map(Array.from(fragment.querySelectorAll('[data-publishing-project-progress]'),
      next => [next.dataset.publishingProjectProgress, next]));
    for (const current of main.querySelectorAll('[data-publishing-project-progress]')) {
      const next = progressUpdates.get(current.dataset.publishingProjectProgress);
      if (!next || current.isEqualNode(next)) continue;
      const focusedLink = current.contains(focused);
      current.replaceChildren(...next.childNodes);
      if (focusedLink) (current.querySelector('a') || current.parentElement.querySelector('button, summary'))?.focus({preventScroll: true});
    }
    restoreFocus(main, focused);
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
  if (publishingAccounts) watchPublishing(publishingAccounts.dataset.publishingAccounts, 2000,
    () => publishingAccounts.querySelector('[data-state="running"]'),
    fragment => applyAccountCards(publishingAccounts, fragment), document.querySelector('[data-publishing-update-error]'));
  const githubLogin = document.querySelector('[data-github-login]');
  if (githubLogin) {
    function enableCodeCopy(element) {
      const button = element.querySelector('[data-github-copy-code]');
      if (!button || !navigator.clipboard?.writeText) return;
      button.hidden = false;
      button.addEventListener('click', async () => {
        const code = element.querySelector('[data-github-device-code]');
        const status = element.querySelector('[data-github-copy-status]');
        try {
          await navigator.clipboard.writeText(code.textContent);
          status.textContent = 'Code copied.';
        } catch {
          status.textContent = 'Select the code to copy it.';
        }
      });
    }
    enableCodeCopy(githubLogin);
    watchPublishing(githubLogin.dataset.githubLogin, 2000,
      () => githubLogin.querySelector('[data-github-login-state="running"]'),
      fragment => {
        const next = fragment.querySelector('[data-github-login-state]');
        const current = githubLogin.querySelector('[data-github-login-state]');
        if (!next) throw Error('Sign-in status is unavailable');
        const code = next.querySelector('[data-github-device-code]');
        // Leave clipboard feedback, text selection and keyboard focus in place during authorization.
        if (code && code.textContent === current.querySelector('[data-github-device-code]')?.textContent &&
            current.querySelector('[name=csrf]')?.value === next.querySelector('[name=csrf]')?.value) return;
        if (current.isEqualNode(next)) return;
        enableCodeCopy(next);
        const focused = current.contains(document.activeElement);
        current.replaceWith(next);
        const stored = document.querySelector('.account-token');
        if (stored) stored.disabled = next.dataset.githubLoginState === 'running';
        if (focused) (next.querySelector('button:not([hidden]), a') || next.querySelector('[role="status"]'))
          ?.focus({preventScroll: true});
      }, githubLogin.querySelector('[data-github-login-error]'));
  }

  let repositoryRequest;
  const repositoryError = 'Could not list repositories. Try again or enter a repository URL.';
  function githubRepositories(url) {
    repositoryRequest ||= fetch(url, {credentials: 'same-origin', cache: 'no-store', redirect: 'error'})
      .then(async response => {
        if (!(response.headers.get('Content-Type') || '').startsWith('application/json')) {
          return {error: repositoryError};
        }
        const body = await response.json();
        if (!response.ok || !Array.isArray(body?.repositories)) {
          return {error: typeof body?.error === 'string' ? body.error : repositoryError};
        }
        return body;
      }).then(result => {
        if (result.error) repositoryRequest = undefined;
        return result;
      }).catch(() => {
        repositoryRequest = undefined;
        return {error: repositoryError};
      });
    return repositoryRequest;
  }
  for (const picker of document.querySelectorAll('[data-github-repository-picker]')) {
    const field = picker.parentElement.querySelector('[name="github_repository"]');
    const search = picker.querySelector('[data-github-search]');
    const results = picker.querySelector('[data-github-results]');
    const status = picker.querySelector('[data-github-results-status]');
    const use = picker.querySelector('[data-github-use]');
    const retry = picker.querySelector('[data-github-retry]');
    let repos, loading = false;
    function renderRepos() {
      if (!repos) return;
      const selected = results.value;
      const query = search.value.trim().toLowerCase();
      const matches = repos.filter(repo => repo.name.toLowerCase().includes(query));
      results.replaceChildren(...matches.slice(0, 50).map(repo =>
        new Option(repo.name + (repo.private ? ' · Private' : ''), repo.name)));
      if (matches.slice(0, 50).some(repo => repo.name === selected)) results.value = selected;
      if (!results.value && matches.length) results.selectedIndex = 0;
      results.disabled = use.disabled = !matches.length;
      results.closest('label').hidden = !matches.length;
      status.textContent = matches.length > 50 ? `Showing the first 50 of ${matches.length} matches. Refine your search to see others.`
        : matches.length ? `${matches.length} ${matches.length === 1 ? 'repository' : 'repositories'} found.`
        : query ? 'No repositories match that search.' : 'This account has no repositories available.';
    }
    async function loadRepos() {
      if (loading) return;
      loading = true;
      repos = undefined;
      results.replaceChildren();
      results.closest('label').hidden = true;
      status.removeAttribute('data-error');
      search.disabled = results.disabled = use.disabled = retry.disabled = true;
      status.textContent = 'Loading repositories from the VM’s GitHub account…';
      try {
        const result = await githubRepositories(picker.dataset.githubRepositoryPicker);
        if (result.error) {
          status.textContent = result.error;
          status.setAttribute('data-error', '');
        } else {
          repos = result.repositories;
          search.disabled = false;
          renderRepos();
        }
      } finally {
        loading = false;
        retry.disabled = false;
        retry.hidden = false;
      }
    }
    picker.addEventListener('toggle', () => { if (picker.open && !repos) loadRepos(); });
    retry.addEventListener('click', () => { repositoryRequest = undefined; loadRepos(); });
    search.addEventListener('input', renderRepos);
    search.addEventListener('keydown', event => {
      if (event.isComposing || !['Enter', 'ArrowDown'].includes(event.key)) return;
      event.preventDefault();
      if (results.disabled) return;
      if (event.key === 'Enter' && results.options.length === 1) use.click();
      else results.focus();
    });
    results.addEventListener('keydown', event => {
      if (event.key !== 'Enter') return;
      event.preventDefault();
      use.click();
    });
    use.addEventListener('click', () => {
      if (!results.value) return;
      field.value = results.value;
      field.dispatchEvent(new Event('input', {bubbles: true}));
      picker.open = false;
      field.focus();
    });
    picker.hidden = false;
    if (picker.open) loadRepos();
  }
  for (const picker of document.querySelectorAll('[data-publishing-setup-picker]')) {
    const select = picker.querySelector('select');
    const field = select.form.elements.namedItem(picker.dataset.publishingSetupPicker);
    select.addEventListener('change', () => { if (select.value) field.value = select.value; });
    field.addEventListener('input', () => { select.value = ''; });
  }
  const publishingWorkflow = document.querySelector('[data-publishing-workflow]');
  const projectSearch = document.querySelector('[data-publishing-project-search]');
  const projectFilter = projectSearch?.querySelector('input');
  if (projectFilter) {
    const cards = Array.from(document.querySelectorAll('[data-publishing-project]'));
    function filterProjects() {
      const query = projectFilter.value.trim().toLowerCase();
      const terms = query.split(/\s+/);
      let matches = 0;
      for (const card of cards) {
        const title = card.dataset.publishingProject.toLowerCase();
        card.hidden = !terms.every(term => title.includes(term));
        if (!card.hidden) matches += 1;
      }
      projectSearch.querySelector('[role="status"]').textContent = !query ? '' : matches === 0 ? 'No projects match.'
        : `${matches} ${matches === 1 ? 'project' : 'projects'} found`;
    }
    projectFilter.addEventListener('input', filterProjects);
    projectSearch.hidden = false;
    filterProjects();
  }
  function revealLinkedPublishingTarget() {
    const anchor = location.hash.slice(1);
    const target = document.getElementById(anchor);
    if (!target && anchor && location.pathname === '/publishing' && !location.search) {
      const query = new URLSearchParams();
      const record = /^(publishing-project|publishing-track|destination-settings|project|preparation|build|run)-([\w-]+)$/.exec(anchor);
      const screen = {accounts: 'accounts', builds: 'builds', history: 'history', releases: 'releases', jobs: 'jobs',
        'new-destination': 'new-destination', 'build-jobs': 'build-jobs', 'build-preparations': 'builds',
        'release-overview': 'release-overview', 'publishing-tools': 'tools', writing: 'writing', 'steamworks-api': 'accounts'}[anchor];
      if (screen) query.set('view', screen);
      else if (record) {
        const field = {'publishing-project': 'group', 'publishing-track': 'track', 'destination-settings': 'destination',
          project: 'destination', preparation: 'preparation', build: 'build', run: 'run'}[record[1]];
        if (record[1] === 'destination-settings') query.set('view', 'destination-settings');
        query.set(field, record[2]);
      } else {
        const oldSection = /^(account|release|draft|job)-[\w-]+$/.exec(anchor);
        if (oldSection) query.set('view', {account: 'accounts', release: 'releases', draft: 'writing', job: 'jobs'}[oldSection[1]]);
      }
      if (query.size) location.replace('/publishing?' + query + location.hash);
      return;
    }
    if (!target || !target.closest('.publishing')) return;
    let revealed = !!target.closest('details:not([open])');
    if (projectFilter && target.closest('[data-publishing-project][hidden]')) {
      projectFilter.value = '';
      projectFilter.dispatchEvent(new Event('input'));
      revealed = true;
    }
    for (let disclosure = target.closest('details'); disclosure; disclosure = disclosure.parentElement.closest('details')) {
      revealed ||= !disclosure.open;
      disclosure.open = true;
    }
    if (revealed) (target.closest('.publishing-record-card') || target).scrollIntoView();
  }
  if (document.querySelector('.publishing')) {
    revealLinkedPublishingTarget();
    window.addEventListener('hashchange', revealLinkedPublishingTarget);
  }
  if (publishingWorkflow) watchPublishing(publishingWorkflow.dataset.publishingWorkflow, 5000,
    () => publishingWorkflow.dataset.active === 'true' || publishingWorkflow.dataset.watchSchedules === 'true',
    fragment => applyPublishingWorkflow(publishingWorkflow, fragment), document.querySelector('[data-workflow-update-error]'),
    () => publishingWorkflow.dataset.active === 'true' ? 5000 : 30000);
  const publishingBuildJobs = document.querySelector('[data-publishing-build-jobs]');
  if (publishingBuildJobs) watchPublishing(publishingBuildJobs.dataset.publishingBuildJobs, 10000,
    () => true, fragment => {
      const next = fragment.querySelector('[data-build-job-list]');
      const current = publishingBuildJobs.querySelector('[data-build-job-list]');
      if (!next) throw Error('Build status is unavailable');
      if (current.innerHTML === next.innerHTML) return;
      const focused = document.activeElement;
      if (current.contains(focused)) {
        const target = Array.from(next.querySelectorAll('[data-build-run]')).find(link => link.href === focused.href);
        if (!target) return;
        current.replaceWith(next);
        target.focus({preventScroll: true});
      } else current.replaceWith(next);
    }, publishingBuildJobs.querySelector('[data-build-job-error]'));
  const rollout = document.querySelector('[data-rollout-status]');
  if (rollout) {
    const rolloutState = () => rollout.querySelector('[data-rollout-content]').dataset;
    watchPublishing(rollout.dataset.rolloutStatus, 2500,
      () => rolloutState().active === 'true' || rolloutState().watchRecovery === 'true',
      fragment => {
        const current = rollout.querySelector('[data-rollout-content]');
        const next = fragment.querySelector('[data-rollout-content]');
        if (!next) throw Error('Rollout status is unavailable');
        const focused = document.activeElement;
        const restoreFocus = current.contains(focused);
        preserveDisclosures(current, next);
        if (current.isEqualNode(next) || (restoreFocus && focused.closest('form'))) return;
        let replacement;
        if (restoreFocus && focused.matches('a')) {
          replacement = Array.from(next.querySelectorAll('a')).find(link =>
            link.getAttribute('href') === focused.getAttribute('href') && link.textContent === focused.textContent);
        } else if (restoreFocus && focused.matches('summary') && focused.parentElement.dataset.publishingCard) {
          replacement = Array.from(next.querySelectorAll('details[data-publishing-card] > summary')).find(summary =>
            summary.parentElement.dataset.publishingCard === focused.parentElement.dataset.publishingCard);
        }
        preserveForms(current, next);
        current.replaceWith(next);
        if (restoreFocus) (replacement ?? next).focus({preventScroll: true});
      }, rollout.querySelector('[data-rollout-status-error]'), () => rolloutState().active === 'true' ? 2500 : 10000);
  }
  const logTimes = document.querySelectorAll('time[data-local-time]');
  if (logTimes.length) {
    const formatTime = new Intl.DateTimeFormat(undefined, {
      year: 'numeric', month: 'short', day: 'numeric',
      hour: 'numeric', minute: '2-digit', second: '2-digit', timeZoneName: 'short',
    });
    for (const time of logTimes) {
      const stamp = Date.parse(time.dateTime);
      if (Number.isFinite(stamp)) time.textContent = formatTime.format(stamp);
    }
  }
  for (const root of document.querySelectorAll('[data-panel-resource]')) {
    const name = root.dataset.panelResource;
    if (!Object.hasOwn(registry, name)) continue;
    const region = {root, name, label: root.dataset.panelLabel, interval: registry[name] * 1000,
      value: null, failures: 0, retryAt: 0, inflight: false, authorization: false};
    try {
      const initial = valid(JSON.parse(root.dataset.panelSnapshot), name);
      // A scan can finish between rendering the report and reading status.
      // Apply that transition now since the first poll may return 304.
      if (['storage', 'storage-cleanup'].includes(name) && initial.freshness !== 'unavailable') apply(region, initial);
      region.value = initial;
    } catch (_) {}
    root.querySelector('[data-update-controls]').hidden = false;
    root.querySelector('[data-panel-refresh]').addEventListener('click', () => { clearTimeout(region.timer); refresh(region, true); });
    root.querySelector('[data-panel-pause]').addEventListener('click', () => {
      paused = !paused;
      try { sessionStorage.setItem(key, paused ? '1' : '0'); } catch (_) {}
      for (const item of regions) text(item.root, '[data-panel-pause]', paused ? 'Resume updates' : 'Pause updates');
      if (paused) suspend(); else resume();
    });
    regions.push(region);
    text(root, '[data-panel-pause]', paused ? 'Resume updates' : 'Pause updates');
    transport(region, paused ? 'paused' : 'current', paused ? 'Updates paused' : 'Automatic updates on');
    renderAge(region);
    schedule(region, 500 + Math.random() * 2500);
  }
  for (const access of document.querySelectorAll('[data-route-access]')) {
    const link = access.querySelector('[data-route-url]');
    const button = access.querySelector('[data-route-copy]');
    const status = access.querySelector('[data-route-copy-status]');
    button.hidden = false;
    button.addEventListener('click', async () => {
      try {
        await navigator.clipboard.writeText(link.textContent);
        status.textContent = 'URL copied.';
      } catch {
        const range = document.createRange();
        range.selectNodeContents(link);
        const selection = window.getSelection();
        selection.removeAllRanges();
        selection.addRange(range);
        status.textContent = 'URL selected. Use your device’s Copy command.';
      }
    });
  }
  document.addEventListener('visibilitychange', () => { if (document.hidden) suspend(); else { for (const region of regions) renderAge(region); resume(); } });
  window.addEventListener('pagehide', suspend);
  window.addEventListener('pageshow', event => {
    if (!event.persisted) return;
    // A restored document retains its old closure; another page in this tab
    // may have changed the session pause preference while it was away.
    try { paused = sessionStorage.getItem(key) === '1'; } catch (_) {}
    for (const region of regions) text(region.root, '[data-panel-pause]', paused ? 'Resume updates' : 'Pause updates');
    if (paused) suspend(); else resume();
  });
  setInterval(() => { if (!document.hidden) for (const region of regions) renderAge(region); }, 1000);
})();'''

SCRIPT_HASH = "sha256-" + base64.b64encode(hashlib.sha256(SCRIPT.encode()).digest()).decode()
SCRIPT_CSP = "'" + SCRIPT_HASH + "'"
SCRIPT_TAG = f'<script src="/assets/panel-refresh.js" integrity="{SCRIPT_HASH}" defer></script>'


def _utc_label(stamp: datetime) -> str:
    return stamp.astimezone(timezone.utc).strftime("%Y-%m-%d %H:%M:%S UTC")


def render_log_time(original: str, *, compact: bool = False) -> str:
    """Keep the source timestamp and mark only absolute times for localization."""
    escaped = html.escape(original)
    try:
        stamp = datetime.fromisoformat(original)
        if stamp.utcoffset() is not None:
            utc = stamp.astimezone(timezone.utc).isoformat()
            label = _utc_label(stamp) if compact else escaped
            return f'<time data-local-time datetime="{utc}" title="{escaped}">{label}</time>'
    except (ValueError, OverflowError):
        pass
    return escaped


STYLE = """
.panel-status {display:flex;align-items:center;flex-wrap:wrap;gap:6px 12px;margin:8px 0;
 font-size:.8rem;color:var(--muted);font-variant-numeric:tabular-nums}
.panel-status [data-source-health] {display:inline-flex;gap:6px;align-items:center;font-weight:700}
.panel-status [data-source-health]::before {content:"";width:8px;height:8px;border-radius:50%;background:currentColor}
[data-source-health=fresh] > .panel-status [data-source-health] {color:var(--ok)}
[data-source-health=stale] > .panel-status [data-source-health],
[data-source-health=incomplete] > .panel-status [data-source-health],
[data-transport=connection-error] [data-panel-transport], [data-transport=paused] [data-panel-transport] {color:var(--warning)}
[data-source-health=unavailable] > .panel-status [data-source-health],
[data-transport=authorization-error] [data-panel-transport] {color:var(--bad)}
.panel-status button {min-height:44px;padding:8px 10px;font-size:.8rem;background:var(--panel);
 border:1px solid var(--line);color:var(--accent);border-radius:7px}
.panel-status [data-update-controls] {display:flex;flex-wrap:wrap;gap:8px;margin-left:auto}
.panel-status [hidden],.panel-live [hidden] {display:none}
.panel-status [data-panel-pause] {background:transparent;border-color:transparent;text-decoration:underline;text-underline-offset:3px}
.panel-status [data-source-warnings]:empty {display:none}
.panel-status [data-source-warnings]:not(:empty) {flex-basis:100%;border-left:3px solid;
 padding:8px 12px;color:var(--warning);background:var(--stone-soft)}
.panel-summary {margin:6px 0;color:var(--text);font-size:.85rem;font-weight:650}
.panel-live > .filesystem-note {margin:4px 0 12px;color:var(--muted);font-size:.8rem}
.panel-live > [data-panel-elapsed]:not([hidden]) {font-size:.85rem;color:var(--accent)}
.panel-announcement {position:absolute;width:1px;height:1px;padding:0;margin:-1px;overflow:hidden;clip-path:inset(50%);white-space:nowrap}
@media(max-width:700px){.panel-status [data-update-controls]{margin-left:0;flex-basis:100%}.panel-status button{width:auto}}
"""


def region(resource: str, label: str, content: str, value: dict[str, Any] | None = None) -> str:
    """Retain authoritative HTML and add controls only when JS is available."""
    escaped = html.escape(json.dumps(value, separators=(",", ":")), quote=True)
    stamp = value.get("observed_at") if value else None
    health = str(value["freshness"]) if value else "unknown"
    time_html = '<time data-source-time>Observation time unknown</time>'
    if stamp:
        timestamp = html.escape(stamp, quote=True)
        try:
            observed = _utc_label(datetime.fromisoformat(stamp))
        except (ValueError, OverflowError):
            observed = timestamp
        time_html = f'<time data-source-time datetime="{timestamp}" title="{timestamp}">Observed {observed}</time>'
    warnings = " ".join(value.get("warnings", [])) if value else ""
    refresh_label = {
        "agents": "Refresh summary", "proxmox": "Refresh summary", "audit": "Refresh summary",
        "storage": "Check progress", "storage-cleanup": "Check progress",
    }.get(resource, "Refresh status")
    return f'''<div class="panel-live" data-panel-resource="{html.escape(resource, quote=True)}" data-panel-label="{html.escape(label, quote=True)}" data-panel-snapshot="{escaped}" data-source-health="{health}">
<div class="panel-status" role="group" aria-label="{html.escape(label, quote=True)} updates"><span data-source-health>{health.capitalize()}</span>{time_html}
<span data-panel-transport>Snapshot on page load</span><span data-update-controls hidden>
<button type="button" data-panel-refresh>{refresh_label}</button><button type="button" data-panel-pause title="Applies to all status updates in this tab">Pause updates</button></span>
<span data-source-warnings>{html.escape(warnings)}</span><span class="panel-announcement" data-panel-announcement aria-live="polite" aria-atomic="true"></span></div>{content}</div>'''


def state_region(state: Any, resource: str, label: str, content: str) -> str:
    from common.service_tools.web_panel_status import StatusBusy
    try:
        value = state.status.read(resource)
    except (StatusBusy, OSError, RuntimeError, ValueError):
        value = None
    if value and value["freshness"] != "unavailable":
        data = value["data"]
        summary = None
        if resource == "agents":
            latest = "No runs yet" if data["latest"] == "not-run" else "Latest run " + data["latest"]
            summary = (f'{data["running"]} running · {data["queued"]} queued · {data["saved"]} saved · '
                       f'{data["paused"]} auto-paused · {latest}'
                       + (' · Scheduler needs attention' if data["scheduler_error"] else ''))
        elif resource == "proxmox":
            summary = (f'{data["running"]} running · {data["guests"]} reported guests and templates'
                       if data["guests"] is not None else 'Guest inventory unavailable')
        elif resource == "audit":
            summary = ('Kernel audit not applicable' if not data["applicable"] else
                       f'{data["events"]} events in the exported snapshot' if data["events"] is not None else
                       'Audit collection unavailable')
        if summary is not None:
            start = content.find('data-panel-summary>') + len('data-panel-summary>')
            end = content.find('</p>', start)
            if start >= len('data-panel-summary>') and end >= start:
                content = content[:start] + html.escape(summary) + content[end:]
    return region(resource, label, content, value)


def agent_summary(state: Any) -> str:
    """Keep the live activity summary separate from static reports and forms."""
    if not state.features().prompts:
        return ""
    return state_region(state, "agents", "Agent activity",
        '<p class="panel-summary" data-panel-summary>Saved agent activity</p><span data-panel-elapsed hidden></span>'
        '<p class="filesystem-note">Only this summary updates. Inspect changed runs or review requests again before deciding.</p>')
