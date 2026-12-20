# Windows game testing facilities

Windows supports supervised disposable test sessions, keyboard and mouse
input leases, owned-child diagnostics, bounded GPU-window capture, optional
process pacing and process-audio capture. The [native testing guide](../workstations/windows-testing.md)
and [evidence guide](../workstations/windows-evidence.md) describe their
qualification. Projects own readiness signals, assertions and replay recipes.
Basaltwater owns OS observation, delivery and cleanup.

## Remaining qualification

- **Input and observation:** exercise multi-key overlap and timed
  transitions in SDL and frame-polled game state, and pointer wheel/drags
  in the consuming game. Compare application effects with sent events and
  lease timing. Check partial delivery, cancellation, fullscreen geometry
  change, focus loss, physical takeover and watchdog loss. The native WinForms
  probe has a narrower fixture scope. Follow
  [lease and probe instructions](../workstations/windows-held-input.md#evidence-and-qualification).
- **Monitoring during input:** run the native observation suite and capture
  during active and settling leases with cold and warm workers. These captures
  must not grant an observation ID. Verify expiry during startup, uncertain
  release and watchdog retirement, and fresh authority after confirmed cleanup.
  See [warm worker operation](../workstations/windows-worker.md).
- **Capture and performance:** repeat GPU capture on the target game across
  monitor/DPI, resize, fullscreen and supported color configurations. Qualify
  PresentMon/ETW permission, observed intervals, workload hitch and overhead in
  the intended account. Access denial is a failed trace. Validate loss and
  timestamp alignment against project markers before making latency claims.
- **Device and audio recovery:** qualify owned-process capture with unrelated
  audio excluded on the target. Physical display, sound, input-device
  disconnect/reconnect and network streaming require their own observations.
  Keep firmware, desktop routing and display-global settings outside the
  fixture.

Keep the [supervised task](../workstations/windows-test-sessions.md) and
[diagnostic](../workstations/windows-diagnostics.md) ownership contracts.
Profile use and readiness must be verified by the project. Uncertain cleanup
retains the profile and reservation. Close run evidence only after owned
processes and input leases settle.
