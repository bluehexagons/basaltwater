# Linux virtual controller for testing

`basaltw desktop [--native] gamepad` creates one owned uinput controller. Use
`--native` for CachyOS KDE Wayland; plain `desktop gamepad` uses the configured
Debian desktop supervisor. Both routes require running desktop observation and
enabled shared agent control. Events travel through Linux uinput, separately
from portal keyboard/pointer delivery. No Steam or global mapping is changed.

## Prerequisites

Run the adapter as the existing non-root desktop account. The read-only check
reports `effect: none` if prerequisites are unmet. Its `issues` list identifies
missing `evdev`, unavailable uinput, denied uinput access, and desktop session
readiness. When the session is unready, inspect `session.error` and check
`desktop --native status` on CachyOS or `desktop status` on Debian.

```sh
basaltw desktop --native gamepad doctor --json  # CachyOS
basaltw desktop gamepad doctor --json           # Debian
```

Install `python-evdev` on CachyOS or `python3-evdev` on Debian for system Python.
For an isolated Python installation, install `basaltwater[gamepad]` into that
environment instead; system packages may be invisible to its interpreter.
The [Debian package](https://packages.debian.org/trixie/python3-evdev) and
[evdev guide](https://python-evdev.readthedocs.io/en/latest/tutorial.html#injecting-input)
provide the uinput bindings. The optional extra leaves other platforms unchanged.

The kernel needs uinput and the account needs read/write access to `/dev/uinput`
and read access to the adapter's resulting event device. An administrator can
provision a dedicated testing group on either distribution. Replace `tester`
with the selected desktop account. Do this once at a maintenance checkpoint:

```sh
sudo groupadd --force basaltwater-gamepad
sudo usermod --append --groups basaltwater-gamepad tester
sudo tee /etc/modules-load.d/basaltwater-gamepad.conf <<'EOF'
uinput
EOF
sudo tee /etc/udev/rules.d/70-basaltwater-gamepad.rules <<'EOF'
KERNEL=="uinput", SUBSYSTEM=="misc", GROUP="basaltwater-gamepad", MODE="0660"
SUBSYSTEM=="input", KERNEL=="event*", ATTRS{name}=="Basaltwater QA Virtual Gamepad", GROUP="basaltwater-gamepad", MODE="0660"
SUBSYSTEM=="input", KERNEL=="js*", ATTRS{name}=="Basaltwater QA Virtual Gamepad", GROUP="basaltwater-gamepad", MODE="0660"
EOF
sudo modprobe uinput
sudo udevadm control --reload-rules
sudo udevadm trigger --action=change --subsystem-match=misc --sysname-match=uinput
```

Start a new login with the new group membership, including the process launching
the game and any user service manager that launches it. Preserve active work;
do not forcibly restart a shared desktop to refresh groups. A dedicated group
also works for Debian XRDP sessions without an active local seat; `uaccess`
alone may not grant those sessions access. This grants trusted group members
kernel virtual-device creation, not permission to read arbitrary physical input
devices. Basaltwater does not add the account to the broad `input` group or make
devices world-writable. Existing administrator-managed access can be retained.
Run doctor again, then qualify actual device recognition in a disposable inspector.
VMs need their own uinput support; installing a Python package cannot supply it.

## Commands and ownership

Use a private evidence parent outside Git. `serve` runs in the foreground with
a finite lifetime, so supervise it using the existing development-task route:

```sh
basaltw desktop --native develop exec --project /absolute/basaltwater -- \
  basaltw desktop --native gamepad serve --output /private/new-pad-run --lifetime 900
basaltw desktop --native gamepad status --json
```

On Debian omit **both** occurrences of `--native`. The installed CLI must include
the adapter; use an explicit executable path when testing another installation.
Retain the returned development task handle and verify its completion at closeout.
Use `device.json` or the running pad's `status.worker_provenance` to
identify the serving adapter. Both report the same startup observation,
even if a later client uses a different checkout. Record the desktop
supervisor's own provenance separately. For older pad receipts lacking
this field, retain the launch command and revision observed at launch.
An unacknowledged launch needs status/task inspection before another start.
On KDE Wayland the helper learns display geometry from its first successful
capture. A neutral adapter can start before that capture and adopts the first
geometry it observes for the same helper generation and control revision.
With older adapters, capture once before starting the adapter, then start
the game with the adapter already connected.
The default lifetime is 900 seconds. Choose 60–10800 seconds to cover the
bounded match and cleanup. Loss of a device mid-match may invalidate its
seat assignment. Start the pad before launching games that enumerate
controllers at startup. Check the game's own selector and verify an action
on its assigned seat. A launcher connection notice only establishes that
the launcher recognized a device.

For a Steam title that supports native controller bindings, inspect its
per-title Controller override if a qualified pad appears in Steam but is
missing from the game. Record the original value. During an authorized
diagnostic relaunch, use the per-title **Disable Steam Input** option with
the pad present, then check the game's selector and one visible action.
Restore the original override on exit. In the
[split-screen setup check](https://github.com/bluehexagons/game-testing/blob/4be3535/games/mythic-battle/runs/MB-R069/bugs.md),
the first process had the pad ID on its SDL ignore list. A second process
launched with those two changes opened the event device and assigned it to
the guest. In a [later comparison](https://github.com/bluehexagons/game-testing/blob/0ac12d5/games/mythic-battle/runs/MB-RT007/bugs.md#mb-r069-f02--steam-input-enabled-blocked-guest-assignment),
the pad stayed connected across both launches. Controller 1 was offered with
Steam Input disabled. With Steam Input enabled, that route stopped at device
assignment.
The source entry point `python3 -m desktop.gamepad_qa` uses native by default;
its top-level `--debian` flag selects Debian. Prefer the public CLI for run briefs.

One same-user private Unix socket and lock own the controller across both
backends. Clients must select the server's original backend. The identity is
`Basaltwater QA Virtual Gamepad`, USB Xbox 360 mapping (045e:028e). Button names
describe physical positions: south=A, east=B, west=X, north=Y; plus
left/right-shoulder, select, start, guide and left/right-stick. Axes are
left/right-x/y (-32768..32767), left/right-trigger (0..255), and dpad-x/y (-1..1).
Negative d-pad Y is up, positive is down; neutral is zero throughout.
Force feedback is unavailable. Keyboard remapping is a separate test condition.
Use `select` for a named View, Back or Select binding and `start` for Menu.
When a glyph is ambiguous, inspect the game's textual binding and cancel
the rebind dialog. Guide is the system button and may invoke launcher UI.
An unexpected desktop permission request interrupts game input.
Press receipts include the requested button and axis names alongside raw
device events, delivery, and neutralization. For a missing game effect,
retain the before and after captures and, when available, compare an
independent controller inspector's press and release on the same owned pad.
For a Ready or confirm action, record the hold duration and the state of
each seat before and after release. Try a bounded hold on the stock binding
while the action remains available. A split-screen fixture accepted a 2,500 ms
Select hold on the original guest binding while the host stayed unready.
Check the target game's own bindings before considering a temporary remap.
[Stock-binding retest](https://github.com/bluehexagons/game-testing/blob/ae2a5bc/games/mythic-battle/runs/MB-RT006-results.md)

For relative mouse, side buttons and true multitouch testing through the native
portal, use [pointer and touch QA](pointer-touch-qa.md). Those events have a
different transport, permission and qualification boundary from this controller.

Inspect a fresh screenshot from the selected backend. Open the named
`screenshot` image and pass `artifacts[].path` for the `capture_receipt` entry
to `gamepad press --capture` (also accepted as `--observation`). This is the
same receipt accepted by
`map-point --capture` and [desktop team publish](desktop-teams.md#claim-hand-off-and-recover-input).
Each action consumes that observation within this bridge. Capture and inspect
again after each action, a restart or a switch to keyboard/pointer input:

```sh
basaltw desktop --native screenshot --compact
# Inspect the PNG and substitute the returned capture_receipt path below.
basaltw desktop --native gamepad press --capture /private/capture.json --button south --hold-ms 120
# Take and inspect another capture before the next action.
basaltw desktop --native gamepad press --capture /private/next-capture.json --axis dpad-y=1 --hold-ms 120
basaltw desktop --native gamepad stop --json
```

Actions accept simultaneous buttons/axes and a 0–5000 ms hold. All owned buttons
and axes return to neutral afterward. Freshness, supervisor generation, geometry
and control revision must match. Disabled/override, browser-reserved control,
changed session, lost supervisor, client disconnect, lifetime expiry, SIGINT or
SIGTERM end the bridge and destroy its device. SIGKILL relies on kernel descriptor
closure and cannot write a final release receipt. Guards poll during holds
(20 ms), while idle, and against the supervisor (200 ms, request deadline 250 ms);
they do not provide emergency compositor isolation. Reconcile changed/lost
supervisors before starting again. See the [kernel uinput lifecycle](https://docs.kernel.org/input/uinput.html).

Private JSON receipts retain backend, requested events, dispatch/release times,
observation provenance and delivery/neutralization. Link the pad receipts and
the desktop recorder inventory in the handoff. The public `press` reply names
the retained `input_receipt` artifact when available and uses the same
`input_delivery` and `dispatch_stage` fields as keyboard and pointer. The
reply also exposes the server's dispatch timestamp as `input_dispatch_at`
and `input_dispatch_monotonic_ns` when that timestamp was retained. A
dispatch timestamp can coexist with uncertain release. Legacy
`delivery` is also retained. Use `input_delivery` when combining routes:

| `input_delivery` | Evidence |
| --- | --- |
| `completed` | The bridge reports completed input and confirmed neutralization. Check the game effect separately. |
| `not-sent` | The client failed before sending or the bridge rejected the request before device writes. A bridge validation rejection carries `rejected: true` and a retained receipt. |
| `unknown` | Dispatch or release is uncertain. After a failed send or missing reply, `dispatch_stage: transport` marks the gap. Inspect the screen and bridge receipts before further input. |

The retained server JSON has its original `delivery` and `neutralized` fields.
A validation rejection leaves the neutral pad connected for a fresh capture.
Device or persistence failures end the bridge. Stop/status
need no screenshot; the watchdog also closes the device after blocked control.
When no socket exists, status returns `running: false` and stop is idempotent;
unsafe sockets and failed connections still report errors. Idle lifetime expiry
is successful closeout with reason `lifetime-expired`. A dispatch failure,
failed release, or expiry during a held action makes the supervised adapter task
exit nonzero even if final neutralization succeeds. `closed.json` records the
close reason, overall `ok`, and successful neutralization or a cleanup error.
Inspect the individual action receipts for delivery and release evidence.

## Qualification scope

A contained native KDE Wayland Godot 4.7.2 inspector observed individually
mapped face buttons, both sticks, triggers, d-pad diagonals and neutral state
through the installed CLI and helper. It refused a stale observation without
sending input and recovered after a fresh capture. The mapping uses west=307
and north=308 per the [xpad driver aliases](https://github.com/torvalds/linux/blob/master/drivers/input/joystick/xpad.c).
Godot may report signed-stick center near 0.000015.

Owned-device removal was observed on normal stop and idle lifetime expiry.
Source checks also observed disconnect and SIGKILL removal. Live Debian
recognition, expiry during held input, human takeover, supervisor loss, Steam,
browser consumers and physical controllers need their own qualification. Windows
has no adapter in this route.

Before gameplay, check each face button's consumer index individually and
verify releases, axes, neutral, interruption and owned-device removal. Test
menu navigation and gameplay separately using the [game testing guide](game-testing.md).
