# Windows supervised jobs

Use PowerShell 7 in the intended Windows account. Check [desktop control](desktop.md)
before launch or interaction. Keep receipts and logs private.

## Run a project task

Use `desktop develop --help` for task options and examples.
`desktop develop doctor --project PATH` discovers project tools. `develop exec
--project PATH -- EXECUTABLE ARGV...` preserves literal arguments. `develop node
NPM_SCRIPT --project PATH [-- NPM_ARGS...]` runs a named `package.json` script,
selecting an installed fnm numeric pin and matching npm;
it rejects unsupported package-manager pins instead of using incompatible tools.
For a JavaScript file, use `develop exec --project PATH -- node.exe script.js`;
explicit execution uses that executable without selecting a project runtime.
Add `--track-children` to exec/node/run for sampled owned-child identities,
including replacement workers and observed exits. `develop diagnose ID --tree`
lists bounded retained identities and counters; `--member PID:FILETIME` selects
an exact retained token. Default diagnostics select the native root. Sampling
can miss short-lived workers; terminal cleanup does not invent their exits.
See [diagnostics](https://github.com/bluehexagons/basaltwater/blob/main/docs/workstations/windows-diagnostics.md).
Godot `develop editor|run|import --project PATH` honors `GODOT_BIN`, then the managed
engine. Project pins, templates and build commands remain authoritative.

For Electron tests, read the shared
[platform testing guide](../../basaltwater-project-development/references/electron-testing.md#native-windows).
Use native Windows commands and graphics evidence; Xvfb and WSL results do not
qualify the Windows executable. Preserve the sandbox and distinguish a rendered
application frame from a successful launch or screenshot API call.

## Recover a job

Retain `job.id` for `develop status ID`, `logs ID`, `wait ID` and `cancel ID`.
A successful status read can describe failed work. Inspect `job.state` and the
native `child_exit_code` separately. `--dry-run` creates no task.
`--msvc`, `--env NAME=VALUE` and `--timeout SECONDS` apply only to the task.
Real executables are accepted directly; scripts/batch launchers
need an explicit executable wrapper. Scheduled guardians survive T3 closing,
contain child processes and settle cleanup before recording completion. Private
environment snapshots are removed afterward. Logs are bounded and require review
before sharing. No upload/signing credentials are implied by local tasks.
Save the ID, initial receipt, selected executable/runtime and worker source
revision in private notes before waiting. Reattach to that same ID after a
terminal/turn interruption. If the submission reply was lost, use
`develop list --project PATH --json` and pass the matching `tasks[].job.id` to
`develop status`. Check `truncated` before drawing conclusions about missing
records. Record installed setup, selected checkout and delivered skill provenance
separately; the session-loaded skill revision can remain unknown.
`develop prune [--older-than DAYS] [--project PATH]` previews old finished
records. `--apply` permanently deletes their logs and artifacts, so use it only
when the user asks.

`develop wait ID [--timeout SECONDS]` waits for confirmed completion (default 60,
range 1–86400), returning JSON with `WaitState`, `TimedOut` and `Receipt`.
Exit 0 means completed success. Exit 1 needs attention. Exit 124 means the
caller wait expired. Reuse the same ID. Ctrl+C also ends the wait only.
Inspect `Receipt.State` for a task timeout. For logs, `output_truncated`
describes a bounded excerpt and `log_truncated` describes retained stream loss.

## Verify a test session

Opt-in `develop exec|node|run --test-session` creates a disposable profile and
retains provenance/logs/artifacts with the task receipt. The project must honor
`BASALTWATER_TEST_PROFILE` and atomically publish its readiness token; this does
not sandbox an app that ignores the profile. `--ready-timeout` bounds readiness
to 1–300 seconds (default 30). `develop ready ID [--timeout SECONDS]` waits for
live readiness: exit 0 ready, 1 ended/attention, 124 caller timeout. It does not
replace `wait` for confirmed terminal cleanup. Conflicting supervised work for
the same project is refused until the session settles; uncertain cleanup retains
the reservation and profile. See the [session contract](https://github.com/bluehexagons/basaltwater/blob/main/docs/workstations/windows-test-sessions.md)
before adapting a project. Sessions retain a bounded host GPU/driver/display
snapshot. `desktop environment --json` collects the same read-only inventory
independently, without pixels or input/control-state changes. Partial/unavailable
sections remain explicit; mode refresh and scale do not establish per-window
DPI, HDR, renderer GPU selection or actual frame pacing. See the
[environment report](https://github.com/bluehexagons/basaltwater/blob/main/docs/workstations/windows-environment.md).
Recording remains separate.

## Interpret timing and log retention

Status includes UTC execution boundaries and monotonic elapsed seconds from gate
release preparation through confirmed cleanup, excluding queue time. Unknown or
legacy timing is not reconstructed. Settled stream counters distinguish the
4 MiB retention cap from `logs` tail omission at 64 KiB; review both before sharing.
New logs retain the first 2 MiB plus a rolling last 2 MiB, with `RetentionPolicy`,
`HeadBytes` and `TailBytes` identifying the policy. Discarded bytes are the missing
middle; raw logs join head and tail without a gap marker. Older prefix logs stay
unchanged.
Project doctor only discovers paths, conventional runtime requirements and Git
revision/dirty state; it does not execute project shims, GUI tools or
recipes. Missing Git metadata stays unknown. Use host doctor for version health
and project-owned commands for verification. Keep one current checkpoint and
return evidence through the shared
[checkpoint and handoff guidance](https://github.com/bluehexagons/basaltwater/blob/main/docs/agents/handoffs.md).

Active or uncertain tasks block setup/reboot; cancellation is a request, so verify
terminal status before retrying maintenance. Tasks temporarily prevent idle sleep
and release the request when finished; they do not change the power plan or lock
policy. A GUI process remains subject to the real display/session state.

See the [Windows desktop guide](https://github.com/bluehexagons/basaltwater/blob/main/docs/workstations/windows-desktop.md)
for command examples and qualification limits.
