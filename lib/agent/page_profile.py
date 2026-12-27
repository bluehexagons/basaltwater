"""Measure what a page transfers and when it appears, on a first and a repeat visit."""

from __future__ import annotations

import argparse
import hashlib
import json
import re

from lib.agent.game_profile import run_in_chromium, trusted_url
from lib.atomic_io import read_json_file
from lib.tool_results import failure, write_result
from lib.validation import validate_filesystem_path, validate_no_control_characters

_METRICS = ("requests", "transfer_bytes", "first_paint_ms", "largest_paint_ms", "layout_shift", "ready_ms", "interaction_ms")
_MEASUREMENT_VERSION = 3
_LABEL = re.compile(r"[A-Za-z0-9][A-Za-z0-9_.-]{0,95}")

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
  const seen = window.__basaltwaterPage = {largest: null, shift: 0, resourceErrors: 0};
  // Module MIME failures can leave the HTTP requests successful.
  addEventListener('error', event => {
    if (event.target instanceof HTMLScriptElement || event.target instanceof HTMLLinkElement &&
        event.target.relList.contains('stylesheet')) seen.resourceErrors++;
  }, true);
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
  const started = performance.now();
  await page.goto(options.url, {waitUntil: 'commit', timeout: 30000});
  let ready = null;
  if (options.ready) {
    try {
      await page.locator(options.ready).waitFor({state: 'visible', timeout: options.timeout});
      ready = Math.round(performance.now() - started);
    } catch (e) {
      error(e.name === 'TimeoutError' ? 'ready_timeout' : 'ready_failed');
    }
  }
  await page.waitForLoadState('load');
  // A page that keeps connections open is measured after this wait.
  await page.waitForLoadState('networkidle', {timeout: 5000}).catch(() => {});
  const paint = await page.evaluate(() => new Promise(done => requestAnimationFrame(() => setTimeout(() => done({
    first: performance.getEntriesByName('first-contentful-paint')[0]?.startTime ?? null, ...window.__basaltwaterPage,
  }), 100))));
  if (paint.resourceErrors) error('resource_error');
  // Take the load snapshot before triggering any interaction or lazy imports.
  const sample = {requests, transfer_bytes: total, first_paint_ms: paint.first, largest_paint_ms: paint.largest,
    layout_shift: paint.shift, bytes: {...bytes}, ready_ms: ready, interaction_ms: null};
  if (options.click && !Object.keys(report.errors).length) {
    const outcome = page.locator(options.outcome);
    try {
      if (await outcome.isVisible()) error('outcome_already_visible');
      else {
        const actionStart = performance.now();
        await page.locator(options.click).click({timeout: options.timeout});
        await outcome.waitFor({state: 'visible', timeout: options.timeout});
        sample.interaction_ms = Math.round(performance.now() - actionStart);
      }
    } catch (e) {
      error(e.name === 'TimeoutError' ? 'interaction_timeout' : 'interaction_failed');
    }
  }
  await page.close();
  return sample;
}
function summarize(samples) {
  const summary = {samples: samples.length, ranges: {}};
  for (const key of ['requests', 'transfer_bytes', 'first_paint_ms', 'largest_paint_ms', 'layout_shift', 'ready_ms', 'interaction_ms']) {
    const values = samples.map(sample => sample[key]).filter(value => value !== null);
    const value = values.length ? median(values) : null;
    summary.ranges[key] = {count: values.length, min: values[0] ?? null, max: values.at(-1) ?? null};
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
            if (options.ready && first.at(-1).ready_ms === null) return;
            phase = name + '.repeat';
            repeat.push(await visit(context));
            if (options.ready && repeat.at(-1).ready_ms === null) return;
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
    parser.add_argument("--ready", help="Wait for this visible element before taking the load sample")
    parser.add_argument("--click", help="Click this repeatable control after each load sample")
    parser.add_argument("--outcome", help="Require this element to become visible after --click")
    parser.add_argument("--wait", type=int, default=10, metavar="SECONDS", help="Per selector timeout (1–30)")
    parser.add_argument("--scenario", help="Public scenario label for comparisons across URLs")
    parser.add_argument("--build", help="Public identifier for this build, e.g. a commit")
    parser.add_argument("--max-extra-bytes", type=int, help="Warn on a larger increase per visit over baseline")
    parser.add_argument("--max-extra-requests", type=int, help="Warn on a larger increase per visit over baseline")
    parser.add_argument("--enforce", action="store_true", help="Fail on a missed or unmeasurable limit")
    parser.add_argument("--baseline", metavar="REPORT.json", help="Compare with a saved report from this command")
    parser.add_argument("--json", action="store_true", help="Emit the standard JSON report (default)")


def _options(args: argparse.Namespace) -> dict[str, object]:
    if not 1 <= args.runs <= 9 or not 0 <= args.latency <= 2000:
        raise ValueError("Use 1–9 runs and 0–2000 ms of latency.")
    if (args.click is None) != (args.outcome is None):
        raise ValueError("Use --click and --outcome together.")
    for text in (args.ready, args.click, args.outcome):
        if text is not None:
            validate_no_control_characters(text, "Selector")
            if not text.strip() or len(text) > 512:
                raise ValueError("Use nonempty selectors of at most 512 characters.")
    for label in (args.scenario, args.build):
        if label is not None and not _LABEL.fullmatch(label):
            raise ValueError("Use a short public identifier for the scenario and build.")
    if not 1 <= args.wait <= 30:
        raise ValueError("Use --wait between 1 and 30 seconds.")
    options = {"url": trusted_url(args.url), "runs": args.runs, "latency": args.latency,
               "screens": [args.screen] if args.screen else ["phone", "desktop"]}
    if args.ready or args.click:
        options.update(ready=args.ready, click=args.click, outcome=args.outcome, timeout=args.wait * 1000)
    return options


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
            sizes = visit.get("bytes_by_type", {})
            if not isinstance(sizes, dict) or any(not re.fullmatch("[a-z_]{1,48}", key) for key in sizes):
                raise ValueError("Invalid baseline resource types.")
            metrics = [visit[key] for key in _METRICS if visit.get(key) is not None]
            for value in [*metrics, *sizes.values()]:
                if type(value) not in (int, float) or not 0 <= value <= 2**53 - 1:
                    raise ValueError("The baseline contains an invalid metric.")
            if "samples" in visit and type(visit["samples"]) is not int:
                raise ValueError("Invalid baseline sample count.")
            ranges = visit.get("ranges", {})
            if not isinstance(ranges, dict) or any(
                    not isinstance(item, dict) or type(item.get("count")) is not int
                    or not 0 <= item["count"] <= 9 for item in ranges.values()):
                raise ValueError("Invalid baseline measurement counts.")
    label = report.get("build")
    if label is not None and (not isinstance(label, str) or not _LABEL.fullmatch(label)):
        raise ValueError("Invalid baseline build label.")
    return report


def _delta(before, after):
    return {"before": before, "after": after, "change": round(after - before, 3)}


def _compare(report, baseline, limits, enforce):
    """Apply budgets only to paired, healthy samples. Missing evidence is never zero."""
    report["same_browser"] = baseline.get("browser_version") == report.get("browser_version")
    report["baseline_build"] = baseline.get("build")
    report["changes"] = {}
    missing, over = [], []
    compatible = (report["same_browser"] and bool(report.get("browser_version"))
                  and baseline.get("playwright_version") == report.get("playwright_version")
                  and type(baseline.get("runs")) is int and baseline["runs"] == report.get("runs"))
    required = set(limits)
    for condition, metric in (("ready", "ready_ms"), ("interaction", "interaction_ms")):
        if report["checks"][condition]:
            required.add(metric)
    for screen in report["screens"]:
        changes = report["changes"][screen] = {}
        for name in ("first", "repeat"):
            after = report["visits"].get(screen, {}).get(name, {})
            before = baseline["visits"].get(screen, {}).get(name, {})
            delta = changes[name] = {}
            paired = compatible and all(side.get("samples") == report["runs"] for side in (before, after))
            for key in _METRICS:
                partial = any("ranges" in side and side["ranges"].get(key, {}).get("count") != report["runs"]
                              for side in (before, after))
                if before.get(key) is None or after.get(key) is None or not paired or partial:
                    if (key in required or key not in {"ready_ms", "interaction_ms"} or before.get(key) is not None
                            or after.get(key) is not None):
                        missing.append(f"{screen}.{name}.{key}")
                    continue
                delta[key] = _delta(before[key], after[key])
                if key in limits and delta[key]["change"] > limits[key]:
                    over.append({"screen": screen, "visit": name, "metric": key, "limit": limits[key],
                                 "increase": delta[key]["change"]})
            if paired and "bytes_by_type" in before and "bytes_by_type" in after:
                old, new = before["bytes_by_type"], after["bytes_by_type"]
                delta["bytes_by_type"] = {kind: _delta(old.get(kind, 0), new.get(kind, 0))
                                          for kind in sorted(old.keys() | new.keys())}
    report["comparable"] = compatible and any(delta for visits in report["changes"].values() for delta in visits.values())
    report["unmeasured"] = missing
    if limits:
        incomplete = any(not required.issubset(delta) for visits in report["changes"].values() for delta in visits.values())
        report["budget"] = {"limits": limits, "exceeded": over, "complete": not incomplete, "enforced": enforce}
        if enforce and (incomplete or over):
            report.update(ok=False, issue="incomplete_comparison" if incomplete else "budget_exceeded",
                          error="Repeat matching visits with the same browser and run count." if incomplete else
                                "Inspect the per-visit request and transfer increases.")


def run_page_measurement(args: argparse.Namespace) -> int:
    baseline = None
    try:
        options = _options(args)
        limits = {key: value for key, value in (("transfer_bytes", args.max_extra_bytes),
                                                ("requests", args.max_extra_requests)) if value is not None}
        if (args.enforce and not limits) or (limits and not args.baseline) or any(
                not 0 <= value < 2**53 for value in limits.values()):
            raise ValueError("Set nonnegative limits with --baseline before using --enforce.")
        # Never retain private URLs or selector text in measurement reports.
        identity = [args.scenario or options["url"], args.ready, args.click, args.outcome, args.wait]
        fingerprint = hashlib.sha256(json.dumps(identity).encode()).hexdigest()
        if args.baseline is not None:
            baseline = _load_baseline(args.baseline)
            if type(baseline.get("latency_ms")) is not int or baseline["latency_ms"] != args.latency:
                raise ValueError("Use the same --latency as the baseline.")
            if baseline.get("ok") is not True or baseline.get("errors") != {} or baseline.get("failed_stage"):
                raise ValueError("Use a successful baseline without browser errors.")
            if baseline.get("scenario_id") != fingerprint:
                raise ValueError("Use the same scenario, selectors and wait as the baseline.")
    except (OSError, ValueError) as exc:
        return write_result(failure("invalid_input", str(exc)))
    report = run_in_chromium(
        args, _SCRIPT, lambda: options, timeout=60 + len(options["screens"]) * 2 * args.runs * (75 + 3 * args.wait),
        invalid="Check the URL, context, project, number of runs and latency.",
        issue="page_check_failed", error="Check the reported stage and browser errors.")
    if "visits" in report:
        report.update(measurement_version=_MEASUREMENT_VERSION, scenario=args.scenario, scenario_id=fingerprint,
                      build=args.build, screens=options["screens"], runs=args.runs, checks={
                          "ready": bool(args.ready), "interaction": bool(args.click), "wait_seconds": args.wait})
    if baseline and report["ok"]:
        _compare(report, baseline, limits, args.enforce)
    return write_result(report)
