"""Measure a trusted game in a fresh, bounded Chromium process tree."""

from __future__ import annotations

import json
import subprocess
import sys
from urllib.parse import urlsplit

from lib.streamed_process import run_captured
from lib.tool_results import failure, from_report, write_result
from lib.validation import validate_network_port, validate_no_control_characters
from lib.validators import validate_host


_SCRIPT = r"""
const {chromium} = require(process.argv[1]);
const options = JSON.parse(require('node:fs').readFileSync(0, 'utf8'));
const report = {engine: 'chromium', samples: {}, errors: {}};
const delay = ms => new Promise(resolve => setTimeout(resolve, ms));
let phase = 'launch';
function error(kind) {
  const key = phase + '.' + kind;
  report.errors[key] = (report.errors[key] || 0) + 1;
}
async function sample(cdp, name) {
  phase = name;
  const read = async () => (await cdp.send('SystemInfo.getProcessInfo')).processInfo;
  const before = new Map((await read()).map(p => [p.id, p.cpuTime]));
  const start = performance.now();
  await delay(options.seconds * 1000);
  const after = await read();
  const elapsed = performance.now() - start;
  let cpu = 0;
  for (const p of after) {
    cpu += Math.max(0, p.cpuTime - (before.get(p.id) ?? 0)) * 1000;
    before.delete(p.id);
  }
  report.samples[name] = {elapsed_ms: Math.round(elapsed), cpu_ms: Math.round(cpu),
    cpu_percent: Math.round(cpu / elapsed * 1000) / 10, exited_processes: before.size};
}
(async () => {
  const browser = await chromium.launch({headless: true, executablePath: chromium.executablePath(),
    args: ['--disable-features=NativeNotifications'], timeout: 30000});
  try {
    report.browser_version = browser.version();
    const cdp = await browser.newBrowserCDPSession();
    const page = await browser.newPage();
    page.setDefaultTimeout(10000);
    page.on('pageerror', e => error(['ReferenceError','SyntaxError','RangeError','TypeError'].includes(e.name)
      ? e.name : 'exception'));
    page.on('console', msg => { if (msg.type() === 'error') error('console'); });
    page.on('requestfailed', req => error(req.resourceType() + '.failed'));
    page.on('response', res => {
      if (res.status() >= 400) error(res.request().resourceType() + '.' + res.status());
    });
    phase = 'startup';
    const start = performance.now();
    await page.goto(options.url, {waitUntil: 'load', timeout: 30000});
    report.load_ms = Math.round(performance.now() - start);
    if (options.launch) await page.locator(options.launch).click();
    const game = options.frame ? page.frameLocator(options.frame) : page;
    if (options.ready) {
      await game.locator(options.ready).waitFor({state: 'visible'});
      report.ready_ms = Math.round(performance.now() - start);
    }
    for (const selector of options.setup) await game.locator(selector).click();
    await delay(500);
    await sample(cdp, 'idle');
    if (options.play || options.key) {
      phase = 'play';
      if (options.play) await game.locator(options.play).click();
      if (options.playReady) await game.locator(options.playReady).waitFor({state: 'visible'});
      if (options.key) await page.keyboard.down(options.key);
      try { await sample(cdp, 'play'); }
      finally { if (options.key) await page.keyboard.up(options.key); }
    }
  } finally { await browser.close(); }
})().catch(() => { report.failed_stage = phase; })
  .finally(() => process.stdout.write(JSON.stringify(report)));
"""


def add_profile_arguments(parser):
    parser.add_argument("url", help="Trusted HTTPS or loopback HTTP game URL, or - to read it from stdin")
    parser.add_argument("--context", choices=("managed", "project"), default="managed")
    parser.add_argument("--project", help="Trusted Playwright project directory for --context project")
    parser.add_argument("--seconds", type=int, default=5, help="Seconds per sample (1–60)")
    parser.add_argument("--launch-click", help="Click a page selector to launch the game")
    parser.add_argument("--frame", help="Select the game iframe for subsequent selectors")
    parser.add_argument("--ready", help="Wait for this visible game selector before measuring")
    parser.add_argument("--setup-click", action="append", default=[], help="Click before idle, repeat up to five times")
    parser.add_argument("--play-click", help="Click this selector to begin the play sample")
    parser.add_argument("--play-ready", help="Wait for a visible game selector after --play-click")
    parser.add_argument("--hold-key", help="Hold this Playwright key during the play sample")
    parser.add_argument("--json", action="store_true", help="Emit the standard JSON report (default)")


def _options(args):
    url = sys.stdin.readline(4098).rstrip("\r\n") if args.url == "-" else args.url
    validate_no_control_characters(url, "Game URL")
    parsed = urlsplit(url)
    if args.play_ready and not args.play_click:
        raise ValueError("--play-ready requires --play-click.")
    if not 1 <= args.seconds <= 60 or len(args.setup_click) > 5:
        raise ValueError("Use 1–60 seconds and at most five setup clicks.")
    if (len(url) > 4096 or parsed.username is not None or "\\" in url
            or not (validate_host(parsed.hostname) or parsed.hostname == "::1")
            or not (parsed.scheme == "https" or parsed.scheme == "http" and
                    parsed.hostname in {"127.0.0.1", "localhost", "::1"})):
        raise ValueError("Use a trusted HTTPS or loopback HTTP URL without credentials.")
    if parsed.port is not None:
        validate_network_port(parsed.port)
    return {"url": url, "seconds": args.seconds, "launch": args.launch_click, "frame": args.frame,
            "ready": args.ready, "setup": args.setup_click, "play": args.play_click,
            "playReady": args.play_ready, "key": args.hold_key}


def run_profile(args):
    from lib.agent.browser import _environment, _runtime, browser_node

    try:
        options = _options(args)
        runtime = _runtime(args.context, args.project)
        if not runtime:
            return write_result(failure("runtime_missing", "Check the selected Playwright context with agent browser doctor."))
        if args.context == "managed":
            from pathlib import Path
            from common.browser_automation_steps import verify_playwright_release

            verify_playwright_release(Path(runtime["root"]), stable=True)
        node = browser_node(args.context, args.project)
    except ValueError:
        return write_result(failure("invalid_input", "Check the URL, context, project, sample length and game controls."))
    except (OSError, RuntimeError, subprocess.SubprocessError):
        return write_result(failure("browser_check_failed", "Check the selected runtime with agent browser doctor."))
    try:
        result = run_captured([node, "-e", _SCRIPT, runtime["module"]], cwd=runtime["root"],
                              env=_environment(args.context), input_data=json.dumps(options).encode(),
                              timeout=130 + 10 * len(args.setup_click) + 2 * args.seconds, max_bytes=65536)
        if result.returncode:
            raise RuntimeError
        report = json.loads(result.stdout)
        if not isinstance(report, dict) or not isinstance(report.get("errors"), dict):
            raise RuntimeError
        report.update(context=args.context, playwright_version=runtime["version"])
        ok = not report.get("failed_stage") and not report["errors"]
        return write_result(from_report(report, ok=ok, issue="game_check_failed",
                                        error="Check the reported stage, game controls and browser errors."))
    except (OSError, ValueError, RuntimeError, subprocess.SubprocessError):
        return write_result(failure("browser_check_failed", "Check the selected Chromium runtime with agent browser doctor."))
