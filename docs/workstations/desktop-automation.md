# Native desktop automation

The shared desktop supports AT-SPI inspection and actions alongside screenshots,
window management and keyboard/pointer input. Run commands as the configured
desktop owner. Browser workflows remain covered by [browser automation](../agents/browser-automation.md).

Desktop setup installs `python3-gi`, `gir1.2-atspi-2.0` and `at-spi2-core` with
their package dependencies. They run on the shared session's accessibility bus;
no office suite or application adapter is required. Existing installations need
updated runtime code and these packages; normal desktop setup applies them after
its existing logout checks. Save work before rerunning setup.

`basaltw desktop doctor` checks that the system Python can import AT-SPI.
This dependency probe neither starts the desktop nor reads application content;
application accessibility coverage still requires an inspection.

[Agent desktop control](desktop-control.md) defines the persistent enabled,
human override, and disabled states, UI choices, approved CLI transitions, and
restart behavior. Enabled agents work without a control lease or unpause request.

For screenshot-based input, use the shared [observation contract](desktop-observations.md).
`screenshot --max-age-seconds 180` explicitly selects a longer capture lifetime
for stable scenes (1–600 seconds, default 60); `input --observation ID` binds
one action to that exact capture. Window tokens also recheck placement and
active state. Input without a token retains its existing geometry checks.
`input --observe` now supports Debian: it preserves completion timestamps,
settles and captures again without claiming subsequent compositor-frame timing.

Agent-created sessions start at 1600×900 so media editors fit; existing sessions
and RDP-client resolution choices are retained. `desktop windows` preserves
Unicode titles for matching and identity checks. Application screenshots require
the entire client area to fit on screen; clipped windows fail with placement
guidance. Hide oversized editor panels or use a larger resolution when a
window's minimum height prevents it from fitting. Recapture before more input.

Window capture reads the screen and never raises a window or changes focus.
If another application's window covers any part of the target, the capture is
refused and names the covering window. Inspect that window, or use
`desktop window focus` when taking focus is in scope. Add `--require-active`
with `--window ID` to refuse capture immediately when another window is active
without listing every open window first. Dialogs of the same
application and desktop panels stay in the image and are listed under
`overlaid_by` in the reply and capture receipt. Notifications and menus are not
managed windows, so inspect the image for them. Receipts also record
`frame_received_at`, `frame_received_monotonic_ns`, `pixel_sha256` and
`changed` for timing audits and unchanged-frame checks.

## Inspect and act

```bash
basaltw desktop start
basaltw desktop windows
basaltw desktop inspect --pid PID
basaltw desktop inspect --pid PID --name Save --role button
basaltw desktop element invoke --generation GENERATION --ref REF --action-name click
```

Copy the PID from the current window inventory. Inspection covers that
application's showing controls, including its dialogs, rather than assuming one
PID corresponds to one window. Names and roles are exact matches. Inspect the
returned tree paths, states and text to distinguish duplicate controls.

Each row includes a reference, name, role, states and advertised action names.
Name and text previews stop at 256 characters and report `name_truncated` and
`text_truncated`. A shortened name does not match an exact name selector; select
by role and inspect the returned reference instead. Identity checks use the full
name. Marked password controls omit their names, text and descendants. Other
document content may be private; inspect output before sharing it.

Scans skip hidden subtrees and stop at 512 visited nodes, depth 20, 128 returned
rows, or a response size/time limit. `truncated` reports incomplete results.
Exact name/role filters reduce returned rows but do not remove the traversal
limit. A showing control may still be occluded. Use screenshots for visual
judgment and when an application exposes insufficient accessibility information.

## Keep observation output small

Use exact name/role selectors and a scoped root when possible. Add `--save-output`
to `windows`, `inspect`, `wait`, or `wait-element` when a broader observation is
needed:

```bash
basaltw desktop inspect --pid PID --save-output
basaltw desktop wait-element --pid PID --role dialog --generation GENERATION --save-output
```

The command saves the full JSON result in a private `observation.json` under
`~/.local/state/basaltwater/desktop-artifacts` and prints its `artifact` path,
byte size, returned row counts, and at most three preview rows per collection.
Read only needed fields or excerpts from that file.
The summary retains available generation, root, coverage, truncation and error
fields; the exit status is unchanged. Counts describe returned rows, not all
controls or windows. Shortening output does not make a partial scan complete,
extend a reference's lifetime, or change wait semantics. Without the flag, the
existing full JSON output is preserved. Delete disposable artifacts when done.
The flag also works with `basaltw desktop --native` on CachyOS.

Prefer application scripts for bulk edits and file checks for exports, with
focused UI observations to verify the relevant state. Only one worker should
control the shared desktop; independent script or file validation can run
separately.

## Scope to a dialog or subtree

Inspect the application to find a dialog, panel, or other container, then use its
reference as `--root`. The root and its showing descendants become the entire
search scope, so unrelated menus and windows do not consume the scan budget:

```bash
basaltw desktop inspect --pid PID --role dialog
basaltw desktop inspect --pid PID --root ROOT_REF --generation GENERATION
basaltw desktop wait-element --pid PID --root ROOT_REF --name Save \
  --role button --state enabled --generation GENERATION
```

Scoped inspection requires an explicit generation from the original observation.
References are opaque: copy them intact rather than constructing or parsing them.
The helper walks the recorded ancestry and rechecks its identity on every call.
A changed, hidden, or missing root is an error, including for an absence wait;
it never falls back to the full application. Scope reads can reuse a root while
its identity remains valid, including across actions; reobserve if it changes.
An absence result refers only to showing controls inside that root.

The usual node, time and output limits still apply within the subtree; the depth
limit remains relative to the application root.
If needed, inspect a smaller container next. Normal `element` commands resolve
descendant references along their recorded ancestry without rescanning
unrelated UI.

## Act on observed controls

References are retained in a bounded session-local inventory for up to 60 seconds.
Desktop mutations and human control changes clear them. Actions recheck the application's
D-Bus/object identity, tree position, name, role and enabled/showing state. These
checks reduce stale targeting; application changes can still race with an action.
Actions refresh the target's cached identity/state immediately before requesting
the mutation. All mutations require enabled agent control, the existing session
generation, and the current human control revision, supplied by the CLI.

`element focus` requests keyboard focus. `element set-text --text TEXT` replaces
the entire editable control with up to 4096 characters, including Unicode and
newlines. `element invoke --action-name NAME` invokes an advertised action.
Responses report application acceptance, not completed work. Reinspect after
each action. A timed-out action may have reached the application; do not retry it
without observing the result.

## Wait and verify

Window waits can exclude known splash titles and require a stable observation:

```bash
basaltw desktop exec --wait-window MuseScore --exclude-title Startup \
  --stable-seconds 1 --timeout 20 -- musescore3 /absolute/task/input.mid
basaltw desktop wait --title MuseScore --exclude-title Startup \
  --stable-seconds 1 --timeout 20
```

These options also work with `desktop open --wait-window TITLE`. Repeat
`--exclude-title` for up to 16 nonempty, case-sensitive literal substrings of
at most 512 characters. `--stable-seconds` defaults to zero and accepts 0–5
seconds, no longer than the timeout. The same matching window identities,
titles and PIDs must satisfy the condition across observations for that interval.
Changes, disappearance or an incomplete inventory restart the interval.
For `--condition absent`, absence must persist across complete observations.
Polling samples the desktop; changes between samples can go unobserved.

Window waits remain available during human override or disabled control.
The options work on shared XRDP and native desktop backends. They do not establish document
readiness: inspect the actual document and verify its files before acting.
A launch can reuse an existing window. Check returned PIDs and
`existing_window_ids`; do not assume the launch PID owns every matching window.
`window_baseline` records whether the pre-launch inventory was complete and
which IDs were observed. An unavailable baseline has `observed_window_ids: null`
and diagnostic detail; it does not prevent the requested launch. For partial or
unavailable baselines, `existing_window_ids` is `null`, so matching windows cannot
be classified as new. Session/control changes before launch still stop it.
On the shared desktop, unavailable client-list metadata is explicitly incomplete;
visibility polling can wait for the first window, while absence stays unknown.
Failed launch waits retain the launch token/PID and identify terminating signals
such as `SIGSEGV (11)`. A lost launch reply may leave no receipt even if the app
started. Inspect launch status and windows before retrying.

For accessible controls:

```bash
basaltw desktop wait-element --pid PID --name Save --role button \
  --state enabled --generation GENERATION --timeout 15
basaltw desktop wait-element --pid PID --role text \
  --state focused --text 'expected text' --generation GENERATION
```

Waits combine exact name/role, state (`present`, `absent`, `enabled`, `showing`,
or `focused`) and optional complete text equality. They require an unambiguous
match and a complete scan. Absence means no matching showing control; it cannot
prove that a document saved or an export finished. Truncated text cannot satisfy
text equality. Timeout errors include the last observation.

Polling remains available while agent mutations are blocked. Each
accessibility helper has an eight-second limit, so the final observation can
extend a wait beyond its requested timeout by that amount. A failed helper never
restarts the application or desktop.

Verify task results with ordinary file tools: compare saved text, inspect an
export, or reopen the output. There is no separate artifact-verification service.

## Pointer moves and clicks

Pointer moves verify the destination before clicks and accept repeated moves or
clicks at the current position. An unconfirmed destination fails without clicking;
inspect the desktop before retrying. Updating this behavior requires a new desktop
session because the supervisor retains the code loaded at login. Save work and
use normal logout when changing sessions.

## Press keys by position

Use `input key` by default. It sends a key by name, and most programs follow the
name. Some games and web pages read the key's position instead, including
Godot's default bindings and `event.code` in a browser. On Debian they ignore or
misread arrows, Home, End, Insert and Delete sent by name, because the XRDP
driver numbers those keys the older XFree86 way. If a delivered key has no effect in
such a program, send its position:

```bash
basaltw desktop input keycode --codes 106 --capture /absolute/private/frame.json --observe
```

Codes are Linux evdev numbers from 1 to 247. Arrows are 103 up, 105 left, 106
right and 108 down. Several codes form a chord. Letter positions follow a US
layout. The running supervisor must list `keycode` under `input_capabilities`.
Sequences accept the same input as `"kind": "keycode", "codes": [106]`.

- Agent keys have their own keymap in X, and only that one changes. The first
  position press switches the keymap that applications see, which takes about 0.2
  seconds. The session keymap returns after five idle seconds, before the next
  key, text or launch, and when a person takes control.
- A person's own keyboard is never changed. Their arrow keys still have the older
  numbering in these programs until the XRDP driver changes. Loading an evdev
  keymap for the whole session would break their arrows, Delete and AltGr.
- Keep `key` for SDL2 games. SDL2 picks its key table once, when the game starts,
  and already reads the older numbering. It misreads arrow positions.

## Pace text for custom editors

On Debian/XRDP, each input request has one eight-second runtime budget, capped
by an optional finite absolute `time.monotonic()` `deadline` in the local payload.
The transport propagates that deadline so an expired queued request cannot
inject later. Geometry probes and input subprocesses consume the same budget;
permission and control revision are rechecked after probes and before each
injection, including the click after a pointer move. These checks cannot make
the permission read and X server injection atomic. Filesystem locks, process
creation and OS scheduling can also delay return beyond a timeout.

Debian input rejects `hold_ms` and `duration`, including zero. It supports
discrete input only. Commands no longer ask xdotool to clear and restore human
modifiers; a held human modifier can therefore affect typed text or a chord.
Avoid simultaneous human and agent input. A failed/timed-out xdotool chord can
leave a partial chord or uncertain modifier state. No global key release is
attempted: the subprocess adapter cannot prove which pressed keys belong to
this request. Inspect the desktop and modifier state before further input; do
not replay an uncertain request. A position press queues its releases together
with its presses and lasts about 20 milliseconds. Longer holds still need a
persistent X connection with owned press/release tracking and qualified failure
cleanup.

Some custom editors, including Blender's Python Console, can drop characters
at the default typing speed. Use `--delay-ms 10` for these controls:

```bash
basaltw desktop input --generation GENERATION --geometry WIDTH HEIGHT \
  text --delay-ms 10 --text "print('desktop check')"
```

Non-ASCII text on Debian defaults to this per-character path with 10 ms pacing.
A native Tk fixture exposed intermittent character loss from rapid Unicode
keymap changes in an unpaced xdotool batch. This default avoids that batch;
application text still requires verification. Updated supervisors advertise
`server-paced-text`: with `--observation`, the client sends the whole string in
one request and the supervisor delivers individual characters. It consumes the
token once and rechecks its original age, geometry, window placement and active
state before every character. Unicode uses the same 10 ms default. Older
supervisors refuse token-bound pacing before input; refresh and load a new
supervisor at a safe normal logout checkpoint. Accessible `element set-text`
with read-back remains preferable when available.

The delay accepts 1–100 milliseconds. Paced input rechecks session generation,
geometry, enabled state and the same human control revision on every request.
Human intervention invalidates the remaining characters. Text remains limited
to 1024 characters; pacing has a 20-second budget including request overhead.
Use shorter commands if it exceeds the budget. Sequence input actions accept
`"delay_ms": 10` and share that budget across paced actions in the sequence.
Without a token, Debian retains its per-character request fallback. Token-bound
server pacing retains the eight-second runtime budget, including probes and
subprocess overhead; shorten text if interrupted. These checks do not establish
a persistent X connection or release guarantee. Local approved control changes
persist before querying the supervisor, so a pending text request can observe
revocation between characters. The control window bounds status polling to
half a second. Browser control requests still queue behind serialized work;
live takeover and reconnect qualification remain open.

`submitted_characters` counts acknowledged character injections, not verified
application text. Server failures between characters report `partial` with that
count; failure during a character reports `unknown` with only the earlier
acknowledged prefix counted. A lost transport reply cannot establish a prefix.
Inspect the command before pressing Return, and verify its result afterward.
On failure, a prefix may have arrived, including the last unacknowledged character;
inspect before retrying. Failed paced sequence actions stop subsequent actions.
For longer trusted Blender operations, write a script file and type a short loader
command rather than entering the entire script through the UI.

## Map and record Debian observations

Debian supports receipt-bound coordinate mapping without input:

```bash
basaltw desktop screenshot --compact
basaltw desktop map-point --capture CAPTURE_RECEIPT_PATH --image-coordinates --x 400 --y 300 --json
```

Inspect the image first and use the returned `capture_receipt` artifact path.
Mapping adds a window image's origin once and checks the current generation,
control revision, observation identity, geometry and
freshness. It neither consumes nor renews the token. Input still revalidates the
window and token. For resized previews, use `--view-geometry WIDTH HEIGHT` with
the actual displayed image dimensions; viewer margins require `--view-origin`.
Arithmetic cannot establish the viewer's scale or that a semantic target stayed
in place.

`desktop evidence start --project /absolute/project` and `desktop evidence finish`
now work with Debian's supervisor. Journals checkpoint input receipts, including
acknowledged character counts and completion uncertainty, launch status and
screenshot file hashes in private state. They omit typed text and
command arguments, expose bounded capacity, and checkpoint on orderly helper
shutdown. Lost transport replies and truncated history remain uncertain. A
checkpoint failure adds `evidence_error` without turning completed input into a
retryable failure. No capture is created automatically by recording.

`desktop evidence verify ARTIFACT`, offline crop/point-preview/excerpt/export/
timeline tools and `desktop audio analyze WAV` work without `--native` or a live
helper. Finalization can inventory the configured Debian owner's development
task records, including [supervised Debian jobs](debian-development.md). Legacy
`desktop exec` still tracks only its immediate child; recording does not add
process ownership. Live audio capture and conditional
execution retain their native backend requirements.

## Desktop editing check

Run the repeatable live check on a running desktop:

```bash
basaltw desktop smoke
```

It launches a disposable GTK window with a private temporary document and an English
UTF-8 locale, edits Unicode text, verifies the saved file's exact bytes, and
exercises a scoped Find dialog wait. Success closes its own window, verifies
that the instance has no remaining windows, and removes its temporary files.
The shared desktop stays running. No packages are installed by this command.

JSON output lists completed stages. Failure returns a nonzero exit code with the
failed stage, artifact directory and launch/PID/window identities when known.
It retains the test instance and files for inspection; it does not retry actions,
force-close applications, or change agent permission. Inspect and close that test
instance before rerunning. Waits are bounded individually, not by a single overall
deadline. This is an explicit live check, separate from `doctor` and unit tests.

To reproduce the edit/save portion manually:

For a separate real-editor check, select `--editor geany` and use its editor and
Save button. Verify availability with `command -v geany`.

1. Create a private temporary directory and a UTF-8 text file containing a short,
   unique marker. Keep a separate expected file containing the desired result.
2. Launch `basaltw desktop exec --wait-window Geany -- geany --new-instance
   --no-session --config /absolute/temporary/profile /absolute/temporary/check.txt`.
   The private profile avoids changing the user's editor preferences or session.
3. Read the new window's PID and generation. Use `desktop inspect --pid PID
   --role text` and identify the editor by the marker. Its search field is also
   a text control, so do not select an arbitrary first match.
4. Use `element set-text` with the editor reference and desired contents. Include
   accented or non-Latin characters to exercise Unicode handling.
5. Use `wait-element --pid PID --name Save --role button --state enabled
   --generation GENERATION`, then invoke the returned button's `click` action.
6. Compare the saved file to the expected file with `cmp`. Optionally capture the
   application window for visual inspection. Close only this test instance using
   its current window identity, and retain or remove the temporary files as needed.

This verifies real application editing and saving without an office dependency.
The automated unit tests mock AT-SPI, subprocesses and session operations; they
do not launch applications or modify the test host.
