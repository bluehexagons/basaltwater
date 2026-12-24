# One inspected input and two delayed observations

Use this Linux recipe for a brief, already-inspected transition when reasoning
between tool calls would miss useful frames. It sends one input and attempts two
captures, stops on the first failure and never retries input. It is not continuous
video or a guarantee of catching a combat transition. Project scripts own the
capture delays and interpretation. Keep one desktop controller.

## Inspect, then run once

On CachyOS, capture the consent-selected monitor:

```bash
basaltw desktop --native screenshot --compact --json
```

Read the `capture_receipt` and inspect the `screenshot` PNG in `artifacts`. Confirm the application,
focus and target. Replace the geometry, observation ID, coordinates and generation
below with that inspected frame's values. For a resized view, pass the
`capture_receipt` path to `map-point --capture`. Use a fresh, unconsumed token.

Save this JSON as a private `observe-pair.json` outside Git:

```json
[
  {"action": "input", "kind": "click", "geometry": [2400, 1600],
   "observation_id": "aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa", "x": 400, "y": 200, "button": 1},
  {"action": "screenshot", "after_ms": 150, "next_frame": true},
  {"action": "screenshot", "after_ms": 400, "next_frame": true}
]
```

Omitting `output` generates a different private PNG path for each capture. An
explicit `output` must be a new absolute `.png` path under an existing writable
parent. The CLI preflights input geometry, coordinates, action options, capture
paths and delays before dispatch. The helper checks live geometry, observation
freshness and window identity at dispatch. A later filesystem change can still
cause a capture to fail.
Run once, promptly after inspection:

```bash
basaltw desktop --native sequence /absolute/private/observe-pair.json --generation GEN --save-output
```

The `full_result` entry in `artifacts` names the private JSON result.
Read it even on nonzero exit. `results[0]` retains the input receipt; later results
contain compact capture receipts with PNG `output` paths. `completed` counts only
successful actions; `failed_action_index` is zero-based and `failed_action` retains
the failure receipt. If the second capture fails, the completed input and first
capture remain in `results`. A failed sequence is never a reason to replay its
input. Inspect retained evidence, then capture again separately if permitted.
If the helper saves a PNG during a failed capture step, `artifacts` lists that
image for diagnosis. Only verified captures receive a `capture_receipt` for
mapping input coordinates.
The next step requires confirmed input delivery. An acknowledged input does not
prove its application effect. `--save-output` preserves the full result before
emitting a short preview, including the latest recorder headroom and any
recording error. If that save fails, the command returns the full result on
stdout with a nonzero exit and an `output_save_error`.
Omit `--save-output` for the full result on stdout. `--json` selects the default
machine result in either case.

`after_ms` waits **after the preceding action's response**, not at a fixed offset
from input or compositor presentation. Each delay is 0–5000 ms, with at most
5000 ms across the sequence, within the existing 20-second sequence deadline.
Initial and per-action status requests share that controller deadline, as do
capture socket reads on both Linux backends. A timeout does not prove that an
in-flight helper capture stopped; inspect its status and output before recapture.
Capture acquisition and status checks add time. `timings` retains requested and
actual delay, action start/request/finish monotonic times and elapsed milliseconds,
including the failed action. Retain these alongside helper input/frame timestamps;
stream PTS and controller receipt times are not input-to-photon measurements.
The client rechecks generation, permission and control revision after each delay;
human intervention stops subsequent steps, even if agents are enabled again.

On Debian XFCE/XRDP omit `--native` and remove both `next_frame` fields. Captures
use scrot and carry no claim about compositor frame freshness. Explicit Debian
paths cannot contain `%`, `$` or backslash; these are rejected before input.
The same bounded delays, completed-prefix receipts and no-replay rule apply.

Native Windows has a separate `desktop input sequence` keyboard contract; it does
not accept this Linux JSON recipe. A project-owned supervised PowerShell script
can issue one inspected, observation-bound Windows input and two screenshots,
with a `Stopwatch`, bounded delays, exit checks and retained receipts for each
command. Abort on input uncertainty or human pause; do not retry input in a catch
block. Windows post-input receipt/stage parity still requires separate work.
See [Windows observation selectors](desktop-observations.md#capture-and-bind-one-action).

## Disposable native qualification

The [observation probe](../../scripts/desktop_observation_probe.py) is a small
cross-platform Tk application. Run with an existing Python that has Tk; it installs
nothing. It logs only its synthetic button/phase events to a new private JSONL
file and never collects global keys. In a permitted desktop session, launch from
the root of a Basaltwater checkout:

```bash
python3 -c 'import tkinter'
python3 scripts/desktop_observation_probe.py --log /absolute/private/probe.jsonl
```

Check the import before starting a recording or launching the probe. On CachyOS,
Python can include `tkinter` while its optional `tk` runtime package is absent,
causing an import failure for `libtk8.6.so`. Install the missing `tk` package
through the workstation's package-management procedure when authorized; do not
repair it with a partial repository synchronization. Retain a failed launch and
its exit status separately from input/capture failures.

For small-control targeting qualification, add `--small-controls`. This places
adjacent **Advance** and **Decoy** buttons below the phase display. Advance keeps
the same one-shot transition and `button` event. Decoy changes the visible label
and logs `decoy`, without advancing phases or creating a blocked output. Use
fresh independent probes for reduced-view and crop tests. Retain any decoy event
as a visible miss, then reinspect and explain the corrected mapping before
recovery. Button sizes depend on desktop theme/scaling; inspect actual geometry.

Inspect a fresh capture, target **Advance once** (or **Advance** in small-control
mode), and use the recipe above.
The probe shows an immediate amber phase, a blue phase after 300 ms and a green
phase after 1200 ms. Compare PNGs, probe logs and actual receipt timings; slow
capture may miss a phase. Reinspect before a second independent input.

Probe `phase` events timestamp the Tk callback's label update, without a paint or
compositor acknowledgment. A label getter and the log can report **Settled phase**
while a capture still shows **Transition phase**. Inspect the PNG before assigning
a visual phase. If needed, take a separately inspected follow-up capture; do not
replay the completed input to repair that evidence. Returning control to Tk lets
painting proceed, but a fixed extra delay does not guarantee a particular frame.

For a deliberate partial-capture failure, start a fresh probe with
`--block-output /absolute/private/blocked.png`, and set only the second screenshot's
`output` to that new path. On the first button event the probe creates that file,
after the sequence's preflight but before capture. The first PNG and completed
input must survive the second capture's refusal. The probe log must show exactly
one button event. Preserve the blocked fixture and failed receipt; do not rerun
the input to obtain a clean record.

During recording, follow the complete [rotation procedure](desktop-evaluation.md#rotate-a-recording-at-a-safe-checkpoint).
Opening [the human control window](desktop-control.md#handoff-is-not-a-permission-change)
must leave permission unchanged, including while blocked. A human-selected override
must invalidate subsequent sequence work. Never simulate human approval in a real
account merely to qualify a recipe. Close only the disposable probe normally;
preserve unrelated windows, the desktop and recorder evidence.

## Verified baseline

Disposable Debian X11 and native CachyOS KDE probes verified reduced-view and
crop targeting, a single input followed by two captures, and deliberate
second-capture failure with the first capture and input receipt retained.
Native CachyOS also exercised manual recorder rotation. The Debian fixture
checked recorder headroom and handoff permission under isolated X11.

A probe callback can report the settled phase before the corresponding
pixels appear. Assign the visual phase from the PNG and capture again if
needed while preserving the original result. Keep live KDE takeover and
low-headroom warnings, Windows parity, and consuming-game timing open.
