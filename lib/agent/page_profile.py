"""Measure what a page transfers and when it appears, on a first and a repeat visit."""

from __future__ import annotations

import argparse

from lib.agent.game_profile import run_in_chromium, trusted_url
from lib.atomic_io import read_json_file
from lib.tool_results import failure, write_result
from lib.validation import validate_filesystem_path

_METRICS = ("requests", "transfer_bytes", "first_paint_ms", "largest_paint_ms", "layout_shift")
_MEASUREMENT_VERSION = 2

_SCRIPT = r"""
const {chromium} = require(process.argv[1]);
const options = JSON.parse(require('node:fs').readFileSync(0, 'utf8'));
const report = {engine: 'chromium', runs: options.runs, latency_ms: options.latency, visits: {}, errors: {}};
const screens = {
  phone: {viewport: {width: 390, height: 844}, deviceScaleFactor: 2, isMobile: true, hasTouch: true},
  desktop: {viewport: {width: 1280, height: 900}},
};
let phase = 'launch';
function error(kind) {
  const key = phase + '.' + kind;
  report.errors[key] = (report.errors[key] || 0) + 1;
}
function median(values) {
  values.sort((a, b) => a - b);
  const middle = Math.floor(values.length / 2);
  return values.length % 2 ? values[middle] : (values[middle - 1] + values[middle]) / 2;
}
// Runs before the page, so a paint or shift during loading cannot be missed.
function observe() {
  const seen = window.__basaltwaterPage = {largest: null, shift: 0};
  let firstShift = -Infinity, lastShift = -Infinity, sessionScore = 0;
  new PerformanceObserver(list => { seen.largest = list.getEntries().at(-1).startTime; })
    .observe({type: 'largest-contentful-paint', buffered: true});
  new PerformanceObserver(list => {
    for (const entry of list.getEntries()) {
      if (entry.hadRecentInput) continue;
      if (entry.startTime - lastShift >= 1000 || entry.startTime - firstShift >= 5000) {
        firstShift = entry.startTime;
        sessionScore = 0;
      }
      lastShift = entry.startTime;
      sessionScore += entry.value;
      seen.shift = Math.max(seen.shift, sessionScore);
    }
  }).observe({type: 'layout-shift', buffered: true});
}
async function visit(context) {
  const page = await context.newPage();
  page.setDefaultTimeout(30000);
  page.on('pageerror', () => error('exception'));
  page.on('requestfailed', request => error(request.resourceType() + '.failed'));
  page.on('response', response => {
    if (response.status() >= 400) error(response.request().resourceType() + '.' + response.status());
  });
  await page.addInitScript(observe);
  const cdp = await context.newCDPSession(page);
  const kinds = new Map(), bytes = {};
  let requests = 0, total = 0;
  function recordTransfer(requestId, length) {
    // Files reused without asking the server transfer nothing.
    if (!(length > 0)) return;
    const kind = kinds.get(requestId) || 'other';
    requests++; total += length;
    bytes[kind] = (bytes[kind] || 0) + length;
  }
  cdp.on('Network.requestWillBeSent', event => {
    // Chromium reuses the request ID across a redirect and only finishes the final response.
    if (event.redirectResponse) recordTransfer(event.requestId, event.redirectResponse.encodedDataLength);
    kinds.set(event.requestId, (event.type || 'Other').toLowerCase());
  });
  cdp.on('Network.loadingFinished', event => {
    recordTransfer(event.requestId, event.encodedDataLength);
    kinds.delete(event.requestId);
  });
  cdp.on('Network.loadingFailed', event => kinds.delete(event.requestId));
  await cdp.send('Network.enable');
  if (options.latency) await cdp.send('Network.emulateNetworkConditions',
    {offline: false, latency: options.latency, downloadThroughput: -1, uploadThroughput: -1});
  await page.goto(options.url, {waitUntil: 'load', timeout: 30000});
  // A page that keeps connections open is measured after this wait.
  await page.waitForLoadState('networkidle', {timeout: 5000}).catch(() => {});
  const paint = await page.evaluate(() => new Promise(done => requestAnimationFrame(() => setTimeout(() => done({
    first: performance.getEntriesByName('first-contentful-paint')[0]?.startTime ?? null, ...window.__basaltwaterPage,
  }), 100))));
  await page.close();
  return {requests, transfer_bytes: total, first_paint_ms: paint.first, largest_paint_ms: paint.largest,
    layout_shift: paint.shift, bytes};
}
function summarize(samples) {
  const summary = {};
  for (const key of ['requests', 'transfer_bytes', 'first_paint_ms', 'largest_paint_ms', 'layout_shift']) {
    const values = samples.map(sample => sample[key]).filter(value => value !== null);
    const value = values.length ? median(values) : null;
    summary[key] = value === null ? null : key === 'layout_shift' ? Math.round(value * 1000) / 1000 : value;
  }
  summary.bytes_by_type = {};
  for (const kind of new Set(samples.flatMap(sample => Object.keys(sample.bytes))))
    summary.bytes_by_type[kind] = median(samples.map(sample => sample.bytes[kind] || 0));
  return summary;
}
(async () => {
  const browser = await chromium.launch({headless: true, executablePath: chromium.executablePath(),
    args: ['--disable-features=NativeNotifications'], timeout: 30000});
  try {
    report.browser_version = browser.version();
    for (const name of options.screens) {
      const first = [], repeat = [];
      try {
        for (let run = 0; run < options.runs; run++) {
          phase = name + '.first';
          const context = await browser.newContext(screens[name]);
          try {
            first.push(await visit(context));
            phase = name + '.repeat';
            repeat.push(await visit(context));
          } finally { await context.close(); }
        }
      } finally {
        report.visits[name] = {};
        if (first.length) report.visits[name].first = summarize(first);
        if (repeat.length) report.visits[name].repeat = summarize(repeat);
      }
    }
  } finally { await browser.close(); }
})().catch(() => { report.failed_stage = phase; })
  .finally(() => process.stdout.write(JSON.stringify(report)));
"""


def add_page_arguments(parser: argparse.ArgumentParser) -> None:
    parser.add_argument("url", help="Trusted HTTPS or loopback HTTP page")
    parser.add_argument("--context", choices=("managed", "project"), default="managed")
    parser.add_argument("--project", help="Trusted Playwright project directory for --context project")
    parser.add_argument("--screen", choices=("phone", "desktop"), help="Measure one screen size (default both)")
    parser.add_argument("--runs", type=int, default=3, help="Runs per screen, reported as medians (1–9)")
    parser.add_argument("--latency", type=int, default=0, metavar="MS", help="Delay added to each request (0–2000)")
    parser.add_argument("--baseline", metavar="REPORT.json", help="Compare with a saved report from this command")
    parser.add_argument("--json", action="store_true", help="Emit the standard JSON report (default)")


def _options(args: argparse.Namespace) -> dict[str, object]:
    if not 1 <= args.runs <= 9 or not 0 <= args.latency <= 2000:
        raise ValueError("Use 1–9 runs and 0–2000 ms of latency.")
    return {"url": trusted_url(args.url), "runs": args.runs, "latency": args.latency,
            "screens": [args.screen] if args.screen else ["phone", "desktop"]}


def _load_baseline(path: str) -> dict:
    validate_filesystem_path(path, must_exist=True)
    report = read_json_file(path, max_bytes=65536)
    visits = report.get("visits") if isinstance(report, dict) and report.get("schema_version") == 1 else None
    if not isinstance(visits, dict) or not all(
            isinstance(screen, dict) and all(isinstance(visit, dict) for visit in screen.values()) for screen in visits.values()):
        raise ValueError("The baseline is not a saved measure-page report.")
    if report.get("measurement_version") != _MEASUREMENT_VERSION:
        raise ValueError("Repeat the baseline with this version of measure-page.")
    for screen in visits.values():
        for visit in screen.values():
            for metric in _METRICS:
                value = visit.get(metric)
                if value is not None and (type(value) not in (int, float) or not 0 <= value <= 2**53 - 1):
                    raise ValueError("The baseline contains an invalid metric.")
    return report


def _changes(before: dict, after: dict) -> dict[str, dict]:
    """List metrics measured in both reports as before, after and difference."""
    changes: dict[str, dict] = {}
    for screen, visits in after.items():
        for visit, metrics in visits.items():
            earlier = before.get(screen, {}).get(visit, {})
            changes.setdefault(screen, {})[visit] = {
                name: {"before": earlier[name], "after": metrics[name], "change": round(metrics[name] - earlier[name], 3)}
                for name in _METRICS if isinstance(earlier.get(name), (int, float)) and metrics.get(name) is not None
            }
    return changes


def run_page_measurement(args: argparse.Namespace) -> int:
    baseline = None
    try:
        if args.baseline:
            baseline = _load_baseline(args.baseline)
            if type(baseline.get("latency_ms")) is not int or baseline["latency_ms"] != args.latency:
                raise ValueError("Use the same --latency as the baseline.")
    except (OSError, ValueError) as exc:
        return write_result(failure("invalid_input", str(exc)))
    report = run_in_chromium(
        args, _SCRIPT, lambda: _options(args), timeout=60 + 160 * args.runs,
        invalid="Check the URL, context, project, number of runs and latency.",
        issue="page_check_failed", error="Check the reported stage and browser errors.")
    if "visits" in report:
        report["measurement_version"] = _MEASUREMENT_VERSION
    if baseline and isinstance(report.get("visits"), dict):
        report["changes"] = _changes(baseline["visits"], report["visits"])
        # Paint times are only comparable on the same browser and an equally busy host.
        report["same_browser"] = baseline.get("browser_version") == report.get("browser_version")
    return write_result(report)
