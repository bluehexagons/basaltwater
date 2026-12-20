# Native Windows readiness and acceptance

Use separate evidence for installed-tool health, supervised execution, delivered
input and application behavior. Successful queue submission does not establish
which key an application received or whether its caret moved.

## Verified baseline

| Surface | Observed result and limit |
| --- | --- |
| Host and development | The installed launcher passed host and managed-skill checks, loaded the Windows PowerShell 5.1 desktop worker from PowerShell 7, and compiled and ran a native SDK program in the managed MSVC environment. Headless Godot and shader compilation also passed. An installed skill check establishes bytes on disk. Check session-loaded instructions separately. |
| Supervised tasks | Disposable Scheduler tasks preserved literal argv, confined settings to the disposable profile and accepted live readiness. A caller wait expired without cancelling the task. Project admission resumed after settlement, and native process exit status survived cleanup. |
| Diagnostics | Reports matched live PID and creation identity, returned counters and retained settled exits. Child tracking observed worker replacement and refused a stale creation token. Sampling can miss short-lived workers. |
| Keyboard input | Real SDL 3 and WinForms fixtures observed balanced dedicated navigation and modifier events, bounded sequences and exact committed Unicode text. SDL received no events for invalid requests. IME composition, clipboard behavior and glyph rendering are distinct checks. |
| Held state and warm workers | SDL observed held/repeated keys, balanced releases and cleanup after focus loss, cancellation and caller/worker/watchdog failure. Watchdog or worker loss required explicit reconciliation. An outside-input event refused a lease before key down. Check native timing and real lock/reconnect separately. |
| Game behavior | A disposable Antistatic profile exercised caret/selection, grapheme editing, rejected over-limit edits, focus and resize/fullscreen. These installed checks covered the tested widget. Other widgets and current package behavior still need their own acceptance. |

See [test sessions](windows-test-sessions.md), [diagnostics](windows-diagnostics.md),
[host environment](windows-environment.md), [held input](windows-held-input.md)
and [warm workers](windows-worker.md) for contracts and recovery. Use the
[Windows qualification procedure](windows-qualification.md#check-host-health-and-offline-behavior)
for repository checks. Keep raw logs, captures and private operational paths
outside Git.

## Navigation input acceptance

The adapter uses layout-aware scan-code lookup and marks dedicated navigation
keys as extended on both down and up events, including when the layout returns
an unprefixed scan code. Verify received events independently of the CLI
receipt. Dedicated SDL scancodes are:

| Key | SDL scancode |
| --- | ---: |
| LEFT / RIGHT | 80 / 79 |
| UP / DOWN | 82 / 81 |
| HOME / END | 74 / 77 |
| PAGEUP / PAGEDOWN | 75 / 78 |
| INSERT / DELETE | 73 / 76 |

Check `CTRL+SHIFT+HOME` for scancodes `224,225,74` with CTRL and SHIFT on HOME.
Check `HOME,SHIFT+END,F11` for `74,225,77,68` and verify balanced releases.
A game can change fullscreen geometry on F11, so test the sequence on an event
fixture and reobserve after a fullscreen transition before acting on the game.

## Repeatable acceptance

1. Record installed and tested source revisions, toolkit/runtime and keyboard
   layout in private evidence. Run `basaltw doctor --json`,
   `basaltw doctor --skills --json` and `basaltw desktop doctor` first.
2. Use a disposable owned SDL/text fixture or an isolated game profile. Preserve
   the current human-control state; only an explicit operator decision changes it.
3. Observe/focus the owned window and reobserve identity, generation and geometry
   before each request. Stop on foreground loss or an uncertain outcome.
4. Check all dedicated navigation keys, `CTRL+SHIFT+HOME`, and
   `HOME,SHIFT+END,F11` against the application's event log, including balanced
   releases and modifier state. Keep F11 separate in applications where it changes
   fullscreen/geometry; a sequence cannot wait for that transition.
5. Check the consuming game's actual caret and selection after each action.
   Include Home/End, Left/Right, Shift selection, Ctrl+Shift+Home and selection
   deletion. A correct SDL event alone does not establish text-editing behavior.
6. Confirm terminal cleanup through the original task ID and retain both success
   and refusal evidence. Do not relaunch blindly after a caller wait timeout.

Physical controllers, audio/streaming, GPU-window capture, frame pacing, HDR and
per-window DPI still need their own acceptance evidence. See the
[Windows game testing plan](../plans/windows-game-testing.md) for deferred work.
