# Workstation tooling follow-up

Existing workstation workflows include [capability and provenance reports](../agents/agent-environment.md),
[managed skill comparison](../agents/agent-skills.md), native task receipts on
CachyOS and Windows, and [project-owned visual assertions](../workstations/visual-comparisons.md).
Use the [workstation testing catalog](testing-coverage.md) for coverage and the
[workflow guides](../workstations/workflows.md) for execution.

## Remaining work

- **CachyOS desktop input:** qualify a backend with trustworthy foreground
  identity immediately before injection on Wayland. Preserve existing session,
  age and control guards. Perform physical input, IME and audio checks against
  the intended application using [native input QA](../workstations/native-input-qa.md).
- **Windows desktop input:** native SDL and WinForms fixtures cover selected
  scan-code, modifier and text input. Extend [game testing](windows-game-testing.md)
  to the consuming applications, real lock/reconnect and physical takeover.
  Consider a project recipe adapter only when a concrete workflow needs it.
  Reuse the existing guardian and recipe format.
- **Native QA follow-up:** qualify actual game audio, optional speech output,
  virtual-controller neutralization and ownership-safe run closeout only for
  workflows with a concrete use case. See [private QA tooling](../workstations/native-qa-evidence.md).
  Keep physical, application and transport evidence distinct.

Project recipes and raw artifacts stay in the consuming project or private
evidence. Hardware acceptance requires observed behavior in the intended
environment. Use the [handoff templates](../agents/handoffs.md) for the current
checkpoint, owned processes and remaining verification.
