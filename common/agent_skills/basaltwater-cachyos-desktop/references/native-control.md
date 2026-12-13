# KDE Wayland control

Use `basaltw desktop --native` as the logged-in KDE user. Bare commands
target Debian XRDP. Check `status` before acting.

## Human control and shutdown

- `status.agent_control` must be `enabled`. With `human-override` or `disabled`
  observe only. No launch, input or semantic change. A running helper and a
  saved grant cannot authorize input. After layout changes renew monitor
  selection with the owner and verify a fresh capture.
- Relinquish the action loop before handoff. `basaltw desktop --native handoff`
  opens the human control window even when blocked or stopped. Check visibility.
  [Opening the window](https://github.com/bluehexagons/basaltwater/blob/main/docs/workstations/desktop-control.md#handoff-is-not-a-permission-change)
  changes neither ownership nor permission. In-flight calls can finish.
- Only the operator changes permission there. **Take control** lasts 15 minutes
  by default or indefinitely. Timed override returns to enabled at its original
  deadline. Indefinite override and **Disable agents** persist until changed.
  State survives helper restarts, logout and reboot. [Persistent control](https://github.com/bluehexagons/basaltwater/blob/main/docs/workstations/desktop-control.md)
- Leave the desktop and control state intact between tasks. Close only owned
  disposable instances after saving. `stop` closes the helper and portal,
  retaining grants and apps. Stop, revoke and window closure leave permission
  unchanged. Never bypass revocation.

## Observe, act, verify

Use [input and capture recipes](native-control-recipes.md).
Confirm app, focus, document, mode and geometry. Keep sources, exports and
useful verification logs with the project. For [missing or stuck keys](native-control-recipes.md#missing-or-stuck-physical-keys)
stop input and inspect before retrying.

## Start or diagnose consent

1. `doctor` checks sockets and imports without consent prompts. For missing
   dependencies use workstation setup. The helper uses a private same-user
   socket. Other programs under the account share that trust boundary.
2. An authorized `start` requests owner approval for one monitor, keyboard
   and pointer or reuses a running approved session. Wait for `running`.
   Declined, cancelled or incomplete consent means no control.
3. During `initializing` inspect `portal_stage`. At `awaiting-consent` KDE
   accepted Start. `consent_expires_in` tracks the two-minute response limit,
   separate from session lifetime. `display_power` samples DPMS before the
   prompt. Prompt visibility remains unknown.
4. Check `consent` for attempt, stage and outcome. Response 1 means cancelled,
   2 another failure. On timeout inspect `status`. The helper closes the
   request. Retry only with an explicit start. When stopped check
   `last_portal_stage`, `last_failure` and the private runtime `helper.log`.

## Persistence and lifetime

For RemoteDesktop v2, owner opt-in via `start --remember` requires KDE
persistence approval. Later starts may prompt again. `restore_attempted`
and `grant_saved` leave success unverified. Plain `start` preserves opt-in
and control state even when a fresh prompt is needed.

Private single-use tokens live under `~/.local/state/basaltwater/native-desktop`
(0700 directory, 0600 file). `consent.token_disposition` describes that
attempt. `consumed` keeps an identifier only for revocation, including after
interruption. `saved` or `replacement-saved` records a new token. Check
current `grant_saved` before reuse. Owner `revoke` closes control and removes
its portal entries, record and opt-in even while stopped. Check `revoked` and
retry reported store errors before requesting temporary access.

There is no login autostart or default lifetime. Portal revocation, bus or
session socket loss ends control. `start --session-seconds SECONDS` accepts
60–28800. On a running, enabled, unexpired backend use
`renew --generation GEN --seconds SECONDS` (default 0 removes the limit).
Permission stays separate. After expiry start again, confirm the generation,
obtain any required approval and recapture.

## Sleeping displays

Inspect native `doctor` → `checks.display_power` or CachyOS `session.display-power`
without waking. XWayland and unlock state cannot confirm power. Partial
coverage stays unknown. Sleep can freeze or black out an active capture.

Only with enabled control, `basaltw desktop --native wake` requests
`kscreen-doctor --dpms on` (libkscreen, ten seconds) even before helper
startup. It sends no input or portal request. Wait briefly and inspect
a fresh capture. If needed check `kscreen-doctor --dpms show`,
`kscreen-doctor -o` and helper status before considering a restart.
Leave unlocking, physical power, output changes and idle policy to the owner.

[Moonlight](https://github.com/bluehexagons/basaltwater/blob/main/docs/workstations/cachyos-streaming.md#sleeping-monitors-and-moonlight)
· [Native limits and qualification](https://github.com/bluehexagons/basaltwater/blob/main/docs/workstations/cachyos-desktop.md)
