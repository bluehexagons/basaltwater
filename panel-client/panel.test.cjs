'use strict';

const assert = require('node:assert/strict');
const {readFileSync} = require('node:fs');
const path = require('node:path');
const {test} = require('node:test');
const {Script} = require('node:vm');

// Exercise the shipped classic scripts through their DOM hooks, without
// exporting private helpers or adding a browser dependency to panel-check.
class Element extends EventTarget {
  dataset = {};
  constructor(nodes = {}) {
    super();
    this.nodes = nodes;
  }
  querySelector(selector) { return this.nodes[selector] ?? null; }
  querySelectorAll(selector) { return this.nodes[selector] ?? []; }
}

function run(name, document, globals = {}) {
  const timers = new Map();
  const window = Object.assign(new EventTarget(), {
    setInterval() {},
    setTimeout(callback, delay) {
      timers.set(callback, delay);
      return callback;
    },
    clearTimeout: id => timers.delete(id),
  });
  const context = {window, document, clearTimeout: window.clearTimeout, AbortController, URLSearchParams,
    HTMLElement: Element, HTMLButtonElement: Element, HTMLTimeElement: Element, ...globals};
  const globalsInUse = () => [Object.keys(context), Object.keys(window)];
  const before = globalsInUse();
  const filename = path.join(__dirname, '../common/service_tools/panel_assets', name);
  new Script(readFileSync(filename, 'utf8'), {filename}).runInNewContext(context);
  assert.deepEqual(globalsInUse(), before);
  return timers;
}

test('local web reports reject invalid files and discard late reads after replacement or clear', async () => {
  class ReportElement extends Element {
    children = [];
    textContent = '';
    append(item) { this.children.push(item); }
    prepend(item) { this.children.unshift(item); }
    replaceChildren() { this.children = []; }
    focus() { this.focused = true; }
    get text() { return [this.textContent, ...this.children.map(child => child.text)].join(' '); }
  }
  const input = new ReportElement();
  const clear = new ReportElement();
  const status = new ReportElement();
  const results = new ReportElement();
  const document = new Element({'#report-files': input, '#report-clear': clear,
    '#report-status': status, '#report-results': results});
  document.createElement = () => new ReportElement();
  run('web-reports.js', document, {HTMLInputElement: ReportElement});
  async function open(...files) {
    input.files = files;
    input.dispatchEvent(new Event('change'));
    await new Promise(resolve => setImmediate(resolve));
  }
  const data = {schema_version: 1, ok: true, step_results: [
    {stage: 'test', step: 1, status: 'passed', elapsed_ms: 32}], completed_steps: 1};
  const ci = {name: 'ci.json', size: 128, text: async () => JSON.stringify(data)};
  await open(...Array(9).fill(ci));
  assert.match(status.text, /eight files/);
  await open({...ci, size: 1048577}, {...ci, text: async () => '{'}, {...ci, text: async () => '{"ok":true}'});
  assert.match(status.text, /3 to review/);
  assert.match(results.text, /exceeds 1 MiB/);
  const late = Promise.withResolvers();
  await open({...ci, name: 'old.json', text: () => late.promise});
  await open(ci);
  late.resolve(JSON.stringify(data));
  await new Promise(resolve => setImmediate(resolve));
  assert.match(results.text, /test 1 · passed · 32 ms/);
  assert.doesNotMatch(results.text, /old.json/);
  const pending = Promise.withResolvers();
  await open({...ci, text: () => pending.promise});
  clear.dispatchEvent(new Event('click'));
  pending.resolve(JSON.stringify(data));
  await new Promise(resolve => setImmediate(resolve));
  assert.equal(results.children.length, 0);
  assert.equal(input.focused, true);
  assert.equal(status.text, 'No reports open');
});

function snapshot(resource, data) {
  return {schema: 1, resource, data, revision: 'a'.repeat(64), observed_at: null, freshness: 'unknown',
    interval_seconds: 30, stale_after_seconds: 90, warnings: []};
}

function dashboard(resource, initial, fetch, nodes = {}) {
  const summary = new Element();
  const link = new Element();
  const button = new Element();
  const root = new Element({
    '[data-panel-refresh]': button, '[data-panel-pause]': new Element(), '[data-update-controls]': new Element(),
    '[data-panel-summary]': summary, '[data-panel-results]': link,
  });
  root.dataset = {panelResource: resource, panelSnapshot: JSON.stringify(initial)};
  run('dashboard.js', new Element({'[data-panel-resource]': [root], ...nodes}), {fetch});
  async function refresh() {
    button.dispatchEvent(new Event('click'));
    // The click handler starts a read. Drain its promises before inspecting the view.
    await new Promise(setImmediate);
  }
  return {root, summary, link, refresh};
}

test('dashboard accepts complete resource data and ignores malformed embedded snapshots', () => {
  const metric = {label: 'Memory', value: '12% used', description: ''};
  const web = {total: 1, counts: {ready: 1, attention: 0, unavailable: 0, unchecked: 0},
    services: [{id: 'a'.repeat(24), status: 'ready', text: 'OK'}]};
  const agents = {running: 0, queued: 0, saved: 40, paused: 0, latest: 'not-run', scheduler_error: false};
  const cleanup = {state: 'running', operation: 'inspect', finished_at: null};
  for (const [resource, valid, invalid] of [
    ['host', {metrics: [metric]}, {metrics: [metric, {label: 'Incomplete'}]}],
    ['services', {metrics: [metric]}, {metrics: Array(49).fill(metric)}],
    ['web', web, {...web, services: [{...web.services[0], id: 'bad'}]}],
    ['proxmox', {guests: null, running: null}, {guests: 513, running: 0}],
    ['audit', {applicable: true, events: 100}, {applicable: true, events: 1.5}],
    ['audit', {applicable: true, events: 4, flagged: 2}, {applicable: true, events: 1, flagged: 2}],
    ['agents', agents, {...agents, saved: 41}],
    ['storage', {state: 'complete', scan_mode: 'quick'}, {state: 'constructor'}],
    ['storage-cleanup', cleanup, {...cleanup, operation: 'toString'}],
  ]) {
    const check = data => dashboard(resource, snapshot(resource, data)).root.dataset.sourceHealth;
    assert.equal(check(valid), 'unknown', resource);
    assert.equal(check(invalid), undefined, resource);
  }
  const mounts = {total: 2, attention: 1, critical: 1, limited: false, root: true};
  const health = value => dashboard('host', snapshot('host', {metrics: [metric], mounts: value})).root.dataset.sourceHealth;
  assert.equal(health(mounts), 'unknown');
  for (const invalid of [{critical: 2}, {attention: 3}, {total: 33}, {root: 'false'}, {limited: null}, {attention: 1.5}]) {
    assert.equal(health({...mounts, ...invalid}), undefined);
  }
  const cold = {...snapshot('agents', {}), freshness: 'unavailable'};
  assert.equal(dashboard('agents', cold).root.dataset.sourceHealth, 'unavailable');
  assert.equal(dashboard('agents', snapshot('agents', {})).root.dataset.sourceHealth, undefined);
});

test('a blocked outcome raises the dashboard notice until the next successful run', async () => {
  const focus = new Element();
  const agents = {running: 0, queued: 0, saved: 1, paused: 0, latest: 'blocked', scheduler_error: false, started_at: null};
  const value = {...snapshot('agents', agents), freshness: 'fresh', observed_at: new Date().toISOString()};
  const {refresh, summary} = dashboard('agents', value, () => Response.json(value), {'[data-focus="agents"]': focus});
  assert.equal(focus.hidden, false);
  assert.equal(focus.textContent, 'Review agent activity');
  agents.latest = 'completed';
  await refresh();
  assert.equal(focus.hidden, true);
  assert.match(summary.textContent, /Latest run completed/);
});

test('only a current agent observation can point to the previous run report', async () => {
  const report = new Element();
  report.hidden = true;
  const active = new Element({'[data-run-report]': report});
  active.dataset.activeStart = '100';
  const agents = {running: 0, queued: 0, saved: 1, paused: 0, latest: 'completed', scheduler_error: false, started_at: null};
  const value = {...snapshot('agents', agents), freshness: 'fresh', observed_at: new Date(0).toISOString()};
  const {refresh} = dashboard('agents', value, () => Response.json(value), {'[data-active-start]': active});
  assert.equal(report.hidden, true);
  value.observed_at = new Date().toISOString();
  await refresh();
  assert.equal(report.hidden, false);
});

test('dashboard rejects invalid envelopes before using their revision or updating the view', async () => {
  const value = snapshot('audit', {applicable: true, events: 3});
  let response = value;
  let revision;
  const {root, refresh, summary} = dashboard('audit', null, (_url, options) => {
    revision = options.headers['If-None-Match'];
    return Response.json(response);
  });
  await refresh();
  assert.equal(revision, undefined);
  assert.match(summary.textContent, /3 events/);
  for (const invalid of [{schema: 2}, {resource: 'host'}, {revision: 'invalid'}, {interval_seconds: 4},
    {stale_after_seconds: 901}, {warnings: ['x'.repeat(301)]}, {warnings: Array(5).fill('')}, {data: []}]) {
    response = {...value, revision: 'b'.repeat(64), data: {applicable: true, events: 4}, ...invalid};
    await refresh();
    assert.equal(revision, '"' + value.revision + '"');
    assert.equal(root.dataset.transport, 'connection-error', JSON.stringify(invalid));
    assert.match(summary.textContent, /3 events/);
  }
  response = {...value, freshness: 'unavailable', data: {applicable: true, events: null}};
  await refresh();
  assert.equal(revision, '"' + value.revision + '"');
  assert.equal(root.dataset.sourceHealth, 'unavailable');
  assert.equal(summary.textContent, 'Last known · 3 events in the export');
  await refresh();
  assert.equal(summary.textContent, 'Last known · 3 events in the export');
});

test('cleanup compares numeric completion times and leaves the results link untouched on 304', async () => {
  const running = snapshot('storage-cleanup', {state: 'running', operation: 'preview', finished_at: null});
  const done = snapshot('storage-cleanup', {state: 'complete', finished_at: 123});
  const responses = [Response.json(done), new Response(null, {status: 304}), Response.json(done)];
  const {summary, link, refresh, root} = dashboard('storage-cleanup', running, () => responses.shift());
  assert.match(summary.textContent, /Checking/);
  assert.equal(link.hidden, true);
  link.dataset.loadedAt = '122';
  await refresh();
  assert.equal(link.hidden, false);
  link.dataset.loadedAt = '123';
  await refresh();
  assert.equal(root.dataset.transport, 'current');
  assert.equal(link.hidden, false);
  await refresh();
  assert.equal(link.hidden, true);
});

test('legacy publishing bookmarks redirect only recognized anchors on the original page', () => {
  function redirect(hash, search = '') {
    const document = new Element({'.publishing': new Element()});
    document.getElementById = () => null;
    let url;
    const location = {hash, pathname: '/publishing', search, replace(value) { url = value; }};
    run('publishing.js', document, {location});
    return url;
  }
  assert.equal(redirect('#destination-settings-a-b'), '/publishing?view=destination-settings&destination=a-b#destination-settings-a-b');
  assert.equal(redirect('#job-123'), '/publishing?view=jobs#job-123');
  assert.equal(redirect('#build-1', '?view=jobs'), undefined);
  assert.equal(redirect('#constructor'), undefined);
});

test('runner queue preserves in-progress edits and stops polling after dispatch', async () => {
  const input = {value: 'v2', defaultValue: ''};
  const current = new Element({input: [input]});
  const next = new Element();
  const queue = new Element({'[data-queue-error]': new Element(), '[data-waiting]': new Element(), '.runner-workspace': current});
  queue.dataset.runnerQueue = '/publishing?view=runners&group=game';
  const document = new Element({'[data-runner-queue]': queue});
  document.createElement = () => ({content: new Element({'.runner-workspace': next})});
  current.isEqualNode = () => false;
  current.contains = field => field === input;
  current.replaceWith = node => {
    queue.nodes['.runner-workspace'] = node;
    delete queue.nodes['[data-waiting]'];
  };
  const timers = run('publishing.js', document, {fetch: () => new Response('', {headers: {'Content-Type': 'text/html'}})});
  async function poll() {
    const callback = timers.keys().next().value;
    timers.delete(callback);
    await callback();
  }
  await poll();
  assert.equal(queue.nodes['.runner-workspace'], current);
  input.value = '';
  document.activeElement = input;
  await poll();
  assert.equal(queue.nodes['.runner-workspace'], current);
  document.activeElement = null;
  await poll();
  assert.equal(queue.nodes['.runner-workspace'], next);
  assert.equal(timers.size, 0);
});

test('publishing resumes after a temporary failure and stops after lost authorization', async () => {
  const error = new Element();
  const current = new Element();
  const next = new Element();
  let replacement;
  current.isEqualNode = () => false;
  current.replaceWith = node => { replacement = node; };
  const jobs = new Element({'[data-build-job-error]': error, '[data-build-job-list]': current});
  jobs.dataset.publishingBuildJobs = '/jobs';
  const document = new Element({'[data-publishing-build-jobs]': jobs});
  document.createElement = () => ({content: new Element({'[data-build-job-list]': next})});
  const responses = [
    new Response(null, {status: 503}),
    new Response('<div data-build-job-list></div>', {headers: {'Content-Type': 'text/html'}}),
    new Response(null, {status: 403}),
  ];
  const timers = run('publishing.js', document, {fetch: () => responses.shift()});
  async function poll(delay) {
    assert.equal(timers.size, 1);
    const [callback, scheduled] = timers.entries().next().value;
    assert.equal(scheduled, delay);
    timers.delete(callback);
    await callback();
  }
  await poll(2000);
  assert.match(error.textContent, /Retrying/);
  assert.equal(replacement, undefined);
  await poll(20000);
  assert.equal(replacement, next);
  assert.equal(error.textContent, '');
  await poll(10000);
  assert.match(error.textContent, /Reload/);
  document.dispatchEvent(new Event('visibilitychange'));
  assert.equal(timers.size, 0);
});
