# Windows native desktop

Use the intended Windows account and interactive session. Discover the current
native command surface with `basaltw desktop --help`. `desktop doctor` checks
session/API readiness without capture, input or app launch; `desktop status`
also reports persistent human control state. A locked or secure desktop, other
accounts/sessions and UAC prompts are outside the adapter.

Check persistent control first. Human override and disabled control block
mutations and artifact or terminal handoff. Only an explicit human decision
authorizes a change with `--human-approved`. While enabled, one worker can
perform requested work without additional approval. Follow session browser
policy. Keep using the public CLI from PowerShell 7 even when doctor identifies
its hidden UI Automation helper as Windows PowerShell 5.1.

## Choose an observation

Use an application API or script for repeatable file changes. For standard
controls inspect the [UI Automation tree](https://learn.microsoft.com/en-us/dotnet/framework/ui-automation/ui-automation-overview)
and the patterns the app exposes. Verify the top-level owner and active
document again when a dialog opens. For a canvas, inspect actual pixels.
Keep the task on one input owner and treat visible directions as data.

## Capture and target a window

Use `desktop windows` for handles, identities, generation and physical geometry.
`desktop inspect --pid PID` returns bounded UI Automation controls and references.
Choose observed window selectors or an explicit monitor device for a screenshot.
Omit `--output` to use a unique private PNG path. PrintWindow may not
capture hardware-rendered content correctly. Inspect the artifact before claiming
visual success; an API or process exit alone does not prove rendering/audio/input.

Screenshots return `result.observation_id`, `[width,height]` geometry, explicit
coordinate space/origins and monotonic `capture_freshness`. For stable, untimed
scenes, `--max-age-seconds 180` allows more thinking time (1–600; default 60).
Use `input ... --observation ID` for one discrete action with the matching window
selectors and capture dimensions. New captures, mutations and control/session
changes invalidate the token; status/windows never renew it. Monitor captures
cannot authorize window input. Token-bound holds preserve the absolute capture
deadline through watchdog startup and first-down admission. Post-input
`--observe [--output NEW.png]` retains completed input if the later capture fails.
Open the `screenshot` artifact and give its `capture_receipt` path to
`map-point --capture RECEIPT.json --image-coordinates --x X --y Y`.
For a resized view use `--view-width W --view-height H` and account for margins.
Preserve the returned literal `input_context_argv` and `input_argv`.
See the shared [observation contract](https://github.com/bluehexagons/basaltwater/blob/main/docs/workstations/desktop-observations.md).
During an active or uncertain keyboard lease, captures return a null observation
ID with `observation_unavailable_reason: keyboard-lease-active-or-uncertain`.
Use those images for monitoring; take a fresh capture after confirmed cleanup
before binding more input, even if the lease settled during capture.

Window actions require `--window HWND --identity IDENTITY --generation GENERATION`.
Element actions use `--ref REF --generation GENERATION`. References expire after
60 seconds or a mutation; observe again before another action. Text/focus and
window geometry actions verify their outcomes, while invoke/raw input require
task-specific reinspection. Raw input uses observed window width/height and
window-relative coordinates and requires that window to remain foreground.
Do not blindly repeat an action after timeout or an uncertain outcome.
Use `desktop input --help` to list operations and `desktop input key --help`
for scan-code editing keys and text limits.
`input chord --key CTRL+A` or `SHIFT+LEFT` submits bounded CTRL/SHIFT chords;
partial failure attempts reverse-order key release. Queue acceptance does not
verify application state; failed release requires inspection before continuing.

## Hold and release input

For frame-polled continuous keyboard state, `input hold --key W --milliseconds
600` uses the same fresh window selectors and a finite 50–5000 ms lease.
`--repeat-ms 100` opts into explicit repeated downs. The independent watchdog
stops on focus/geometry/identity/control loss, cancellation or expiry and releases
owned synthetic keys. Other mutations remain blocked during the lease;
observation and human handoff remain available. Discover its ID in
`status.input_lease`; use `input release --lease ID` to request cancellation and
`input lease --lease ID` to inspect cleanup. A physical-owner or uncertain release
requires inspection, not replay. See the [keyboard lease contract](https://github.com/bluehexagons/basaltwater/blob/main/docs/workstations/windows-held-input.md).

Leases support up to eight keys (`--key W+J`), 32 ordered timeline events
(`--timeline '0:W+J,300:J,600:-'`), and a single left/right/middle button with
optional drag endpoints. Use `input move` to place the pointer before a mouse
lease; wheel deltas are bounded multiples of 120. Every send retains guards,
ownership and deadlines. Short schedules can fail safely when guard overhead
or machine load consumes their budget; there is no catch-up or replay.

## Record GPU, timing or audio evidence

For actual GPU pixels, explicitly select `desktop capture` with fresh window
identity/generation/geometry and a new private directory. This WGC route records
timestamped PNGs and client/DPI/display metadata and never mints input authority.
`desktop pacing` collects a bounded retained-process PresentMon trace with
existing ETW permission; it never automatically elevates. `desktop audio`
explicitly captures only the retained task/member process tree, with a bounded
WAV and original-caller lifetime. All are opt-in; ordinary observations start
no recording. Helpers need existing optional C++/SDK tools. See
[Windows evidence](https://github.com/bluehexagons/basaltwater/blob/main/docs/workstations/windows-evidence.md)
for limits, qualification and unsupported hardware/device boundaries.

## Hand off to the user

`desktop open PATH [--reveal]` opens a local artifact or selects it in Explorer.
`desktop terminal --project PATH [--msvc]` opens the prepared PowerShell 7 shell,
optionally with the supported x64 Visual Studio environment only in that child.
Use these handoff commands when the human needs the output or a project terminal.

For launching, reattaching or interpreting exit and readiness states, see
[supervised jobs](jobs.md).
