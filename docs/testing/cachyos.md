# CachyOS testing status

The experimental [CachyOS profile](../workstations/cachyos.md) prepares an
existing x86-64 KDE workstation. Use the [status legend](README.md#status-legend)
for evidence labels.

| Area | Verified scope | Remaining qualification |
| --- | --- | --- |
| Setup and T3 | Prepared-workstation refresh and doctor passed. At `4ec834cb`, packaged T3 completed refresh handoff and a live Codex tool turn. | Fresh setup, repeat relaunch, login autostart, slow-backend interruption, pairing/Connect and terminal UI. T3 web service startup has separate component coverage. |
| Godot and SDL graphics | Native Wayland NVIDIA Godot Forward+, Compatibility and Mobile renderer checks; selected menus, gameplay, settings and saves. Antistatic ran on Intel Arc OpenGL and separately matched deterministic llvmpipe references. | Other GPUs, HDR, target-device/exported renderer behavior, hardware input, pacing and audible audio. Engine audio-meter samples qualify modelled application gain changes only. |
| Blender | At `3f0b0a58`, a [container check](../agents/contributing/checks.md#check-blender-on-each-platform) installed the packages that `--blender` selects. Blender 5.3.1 rendered on the CPU, exported and imported a Draco-compressed glTF file and passed asset inspection. | Full setup and refresh with `--blender`, native Wayland window, touch-up and save on KDE, and GPU rendering. |
| Development and export | Supervised status/wait/stop, retained failures, scoped worktree creation and clean removal passed. At `d8e35ee9`, a disposable Godot 4.7.2 project passed deterministic software-rendered checks and matching-template Linux x86-64 export/startup. | Larger projects, alternate worktree roots and bindings, concurrent edits, logoff/reboot and worker interruption. |
| Capture, timed input and recorder | Selected native monitor capture, display wake and stale refusal passed. Evidence retained bounded events and attached in-run tasks. Compare [conditional acceptance](conditional-cachyos.md) and the [small-control/observation cases](../plans/game-testing-handoffs/next-cycle.md#cachyos-qualification). | Live permission changes across other cases, locked/disconnected outputs, acquisition failures, long sessions, and changed monitor/scaling layouts. |
| Sunshine and browser | Enabled Sunshine service reported H.264 and HEVC NVENC. Arch certificate enrollment passed in userland probes. | Moonlight pairing, actual video/audio/input and reconnect, and live desktop/browser trust. Managed Playwright remains deferred. |

## Keyboard and task inventory

Native Godot fields received physical brackets, Ctrl+A and Shift+W on
XWayland and Wayland. Bracket physical codes differed across backends despite
correct text. Helper status tracked injected modifiers and cleared them on
release. Global hardware state, other layouts and committed Unicode/IME remain
unqualified. Time-scoped lookup and automatic recorder attachment correctly
found an owned in-session task despite a truncated global listing.

## Prepare a current native test

Inspect the checkout, installed CLI, skill bundles and running helper separately.
Use the [CachyOS refresh guide](../workstations/cachyos-refresh.md#upgrade-and-repeat-your-last-setup)
and [desktop preflight](../workstations/desktop-evaluation.md#compact-read-only-preflight).
Record the source, installed versions and pending handoff. Use the
[shared T3 baseline](../agents/t3-qualification.md#stable-feature-baseline) to
select relevant provider and terminal checks.
