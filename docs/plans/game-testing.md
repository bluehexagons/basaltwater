# Game-testing capability and qualification

Use the [game-testing procedure](../workstations/game-testing.md) for capture,
input, controller qualification, evidence and cleanup. The
[learning plan](game-testing-learning.md) owns generic records, perception and
conditional execution. The [next-cycle plan](game-testing-next-cycle.md) owns
consuming-project adoption. Keep real captures, inventories and timings private.

## Desktop observation follow-up

The [observation contract](../workstations/desktop-observations.md) provides
single-use capture receipts, explicit coordinate spaces and bounded expiry
(default 60 seconds, selectable 1–600 seconds). New captures, mutations and
control changes invalidate receipts. Failed captures and read-only queries
preserve their original age. The
[evaluation workflow](../workstations/desktop-evaluation.md) records input and
observation stages separately. Recorder rotation is manual. Review image meaning
separately from file integrity.

| Platform | Qualified scope and remaining work |
| --- | --- |
| Debian XFCE | Native Tk/Geany fixtures verified window and desktop capture, mapped clicks, single-use and age checks, geometry refusal, follow-up capture failure, paced multilingual input with application read-back, and manual evidence closeout. Supervised task/descendant cleanup passed through a fresh adapter process. Qualify the refreshed public supervisor route, display resize, RDP reconnect, human takeover and helper replacement. |
| CachyOS KDE | [Native small-control and sequence checks](game-testing-handoffs/next-cycle.md#cachyos-qualification) covered scaled views, crop mapping and second-capture failure. Qualify control takeover, portal loss, low recorder headroom, paced text and holds across the actual controller/display transition. |
| Windows | [Native WinForms and transport checks](windows-game-testing.md) cover selected receipts and gestures. Qualify mixed DPI, negative origins, monitor-token refusal, rectangle changes during PrintWindow and cold/warm worker timing with the supported native suite. |

Exercise a real expiry, a longer explicit age, delayed target probes crossing
the deadline, control/session replacement and the actual application effect when
qualifying another backend. Keep input acknowledgement and observed effect as
separate results.

### Remaining implementation

- Prototype persistent X11 input before enabling drag or holds on Debian. Track
  owned presses/releases and prove worker-death cleanup with an independent
  watchdog. Short [position presses](../workstations/desktop-automation.md#press-keys-by-position)
  queue their own releases and are available.
- Remove the separate Debian keymap for agent keys once the packaged xorgxrdp uses
  evdev numbering. The adapter already leaves such a session unchanged.
- Measure whether guarded comparison with a fresh observation can reuse plan
  intent safely. Require fresh authority and target mapping for every action.
- Qualify one planner/controller trial with immutable evidence, stale-advice
  rejection and measured coordination cost. Keep one controller responsible for
  live input.

## Bounded Linux virtual-pad adapter

The [adapter](../workstations/gamepad-qa.md) implements scoped Linux devices,
bounded input and cleanup under the existing human control policy. CachyOS
passed selected source-device and public-CLI inspector checks. Debian routing
has offline coverage.

Qualify each host/device mapping first in an inspector, then in a supported
game's safe menu and a short gameplay unit. Record actual effects and mixed-input
behavior, and exercise takeover, cancellation, watchdog neutralization,
worker loss, reconnect and owned-device removal. Debian live recognition and
broader platform/game coverage remain open.
