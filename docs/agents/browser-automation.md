# Agent browser automation

## Choosing Playwright or collaborative preview

[Follow session policy](browser-workflows.md#choosing-playwright-or-collaborative-preview).
Check where the browser runs. Verify private routes and trust there.

For [file tests](browser-workflows.md#file-import-download-and-reopen) reopen the result.

### Real-time canvas testing

Check [input timing and capture](browser-workflows.md#real-time-canvas-testing).

### Held input without intermediate tool delays

Use a [bounded sequence](browser-workflows.md#held-input-without-intermediate-tool-delays)
for repeatable gestures.

## Measure a browser game

Use `basaltw agent browser profile-game` with a trusted HTTPS URL or a
loopback HTTP server. The default uses the existing managed Chromium
runtime. For a trusted project's installed Playwright add
`--context project --project .`. Check [runtime readiness](browser-readiness.md#verification)
first. No packages or browser payloads are installed.

```bash
basaltw agent browser profile-game http://127.0.0.1:5173/ \
  --ready '#menu' --play-click '#start' --play-ready '#playing' \
  --hold-key ArrowRight --seconds 10 --json
```

The first sample measures the state reached after loading. Use up to five
`--setup-click` selectors in order to enter a specific idle or paused state.
Supply `--play-click`, `--play-key` (pressed once to enter play, such as
`Enter` or `Space`) or `--hold-key` to take a second sample. Confirm the
game actually entered play with a visible `--play-ready` selector after
the click or key press. `--hold-key` is held for the sample. Choose controls
that have no unwanted side effects. Each interval defaults to five seconds (1–60).

For a [prepared build](../workstations/publishing-review.md#play-a-prepared-browser-build),
pass the link on standard input to keep it out of shell history and process
arguments. The launch button is outside the game frame. Change the remaining
selectors to match the game.

```bash
read -rs play_url
printf '%s\n' "$play_url" | basaltw agent browser profile-game - \
  --launch-click button --frame iframe --ready canvas --play-click canvas
unset play_url
```

- `load_ms` measures navigation through the page load event. With `--ready`,
  `ready_ms` also includes launch and the wait for the selected element.
- `samples.idle` and optional `samples.play` report elapsed and CPU milliseconds
  for a fresh headless Chromium process tree, plus `requestAnimationFrame`
  pacing (`raf_frames`, `raf_fps`, `raf_p95_ms`, `raf_max_gap_ms`) and
  `js_heap_used_mb` when available. In `cpu_percent`, 100 means
  one busy core. Several cores can exceed 100. A process that exits during
  sampling can leave work uncounted. Check `exited_processes` and compare
  repeated runs on the same host, browser and scene.
- `errors` counts exceptions, console errors, failed requests and HTTP errors
  by phase. One failure can trigger multiple events. The command exits
  nonzero on errors or a failed stage. It omits page text, URLs and raw
  messages. Use the browser console to investigate.

## Check page behavior

Run `basaltw agent browser check-page URL --ready 'main'` for a read-only
inspection in fresh Chromium contexts at 320 and 1280 CSS pixels. Use a trusted
HTTPS or loopback HTTP page. Choose a marker that appears after startup.
Use `--context project --project .` for an existing project Playwright install.

For repeatable interactions, commit a small [JSON plan](../examples/frontend/web-checks.json).
Review every action first. Clicks and keys can submit real data even in a
fresh browser. Use a disposable fixture and keep reports outside Git.

```bash
basaltw agent browser check-page http://127.0.0.1:4173/ \
  --plan web-checks.json --case keyboard-filter --build v2 > "$HOME/page-v2.json"
```

```json
{
  "version": 1,
  "widths": [320, 768, 1280],
  "cases": [{
    "name": "keyboard-filter",
    "ready": "button:enabled",
    "steps": [
      {"press": "Tab", "focused": "button"},
      {"press": "Enter", "visible": "button[aria-pressed=true]"}
    ]
  }]
}
```

Each step pairs one CSS `click` or key `press` with a CSS `visible`, `hidden` or
`focused` outcome. Use unique targets. The outcome must change. Keys include
Tab, Shift+Tab, Enter, Escape, Space, Home, End and the four Arrow keys.
Use up to eight cases with eight steps each, one to four distinct widths
(280–2560 px), and at most twelve runs per invocation. The viewport is
800 px tall. Plans are limited to 32 KiB. `--wait` sets a 1–15 second action
or assertion timeout (default 5). The full run has a four-minute limit.

The command checks for missing document language and title, duplicate IDs,
horizontal overflow, visible images missing text alternatives, unnamed common
controls in the accessibility tree and browser failures. It inspects readiness
(step zero) and each successful transition. A finding fails the command.
The report includes public case and build names, the width, maximum overflow
and the first step with each issue. It omits selector strings, page text and
URLs. Keep manual keyboard, zoom and assistive technology testing in the
release process. These checks cover only part of accessibility and layout.

## Measure a page load

`basaltw agent browser measure-page` loads a page in fresh headless Chromium profiles,
then opens it again in the same profile as a returning visitor. It uses the same
[runtime and URL rules](#measure-a-browser-game) as the game profiler.

```bash
basaltw agent browser measure-page http://127.0.0.1:4173/ --latency 75 > before.json
# Switch the server to the other build.
basaltw agent browser measure-page http://127.0.0.1:4173/ --latency 75 \
  --baseline before.json
```

- `visits` has medians for `first` and `repeat` visits on a phone and a desktop
  screen. Use `--screen` for one size and `--runs` for 1–9 runs (default 3).
- `requests` and `transfer_bytes` count what crossed the network, with
  `bytes_by_type` for each kind of file. Redirects and revalidation responses
  count as transfers. A file reused without asking the server transfers zero bytes.
- `first_paint_ms` and `largest_paint_ms` measure the first and largest contentful
  paints. An unreported paint is `null`. `layout_shift` reports the highest
  cumulative layout shift over a window during loading, without scrolling or input.
- `--latency` delays each request by 0–2000 ms, so a loopback server shows the
  cost of extra round trips. Bandwidth stays unlimited.
- `--baseline` adds `changes` for each metric measured in both reports. Use the same
  latency and regenerate the baseline if `measurement_version` changes. Compare
  paint times on the same browser and an equally busy host, since
  a few milliseconds are noise. Request and byte counts are steadier.

Serve builds with the headers they get in production, or repeat visits will not
match. Failed requests, HTTP errors and page exceptions are counted in `errors`
and return 1 with the measurements intact. To check the headers of a deployed site
use [`basaltw manifest check-site`](../reference/cli-project-workflows.md#prepare-and-check-a-manifest).

### Compare a working page

Choose a stable, visible readiness marker that only appears after initialization.
Use an action only on a trusted, disposable fixture. Each first and repeat
visit performs it, once per run and screen. The outcome must start hidden.
For a script-only startup failure, check `errors` for `resource_error` or
`ready_timeout`. A readiness timeout stops the run after saving that sample.

```bash
# Save reports outside the checkout. Serve the second build at the same URL.
reports=$(mktemp -d)
basaltw agent browser measure-page http://127.0.0.1:4173/ --build v1 \
  --ready '#editor' --click '#details' --outcome '#inspector' > "$reports/before.json"
basaltw agent browser measure-page http://127.0.0.1:4173/ --build v2 \
  --ready '#editor' --click '#details' --outcome '#inspector' \
  --baseline "$reports/before.json" --max-extra-bytes 8192 --max-extra-requests 1
```

- `ready_ms` measures from navigation through the visibility check.
  `interaction_ms` measures click through visible outcome after the load
  snapshot. Action traffic is separate from load totals. `--wait` allows
  1–30 seconds per selector (default 10). Each metric has a sample count
  and min/max in `ranges`. Unobserved values stay null.
- Use the same URL or supply the same public `--scenario` label on both
  runs to compare different URLs. The report includes a digest of the
  scenario or URL, selectors and wait. Give builds and scenarios public
  labels of up to 96 letters, digits, dots, underscores or hyphens starting
  with a letter or digit. Keep raw reports private.
- Use healthy version 3 reports with matching settings. Changes include
  bytes by resource type. Different Chromium or Playwright versions or run
  counts suppress deltas. Missing pairs appear in `unmeasured`.
- Select either or both limits on the increase in each visit's median.
  The `budget` result is advisory unless you add `--enforce`, which exits
  1 for an exceeded limit or incomplete comparison. Keep timings advisory.
  Repeat an unchanged control before setting limits.

## Installed components and agent configuration

[Managed Playwright](browser-provisioning.md#installed-components-and-agent-configuration)
pairs MCP with a matching Chromium build for Codex and OpenCode.
`--browser` selects a separate interactive browser and profile.

## T3 browser host preparation

[Prepare the host](browser-t3-preview.md#t3-browser-host-preparation) · [Check private URLs](browser-t3-preview.md#diagnose-private-urls)

## Verification

[Check engine readiness](browser-readiness.md#verification), cache freshness and operating limits.
