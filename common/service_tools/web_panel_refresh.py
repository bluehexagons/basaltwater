"""CSP-pinned progressive enhancement for panel timestamps and status regions."""

from __future__ import annotations

import html
import json
from datetime import datetime, timezone
from typing import Any

from common.service_tools.web_panel_assets import integrity, script

SCRIPT = r'''(() => {
  'use strict';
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
})();''' + "\n;\n" + script("dashboard.js", "enhancements.js", "github-picker.js")

SCRIPT_HASH = integrity(SCRIPT)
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
