---
name: basaltwater-browser-testing
description: Choose T3 preview, managed Playwright or a desktop browser on Debian.
metadata:
  managed-by: basaltwater
---

# Browser testing

Follow active session policy and tool schemas. Pick one permitted route.

- [T3 preview](../basaltwater-project-development/references/collaborative-preview.md) for collaboration, private routes or Chrome host issues.
- [Playwright](../basaltwater-agent-operations/references/playwright.md) for repeatable checks. Require a healthy context and exposed tools. See [canvas input](../basaltwater-agent-operations/references/playwright.md#canvas-and-held-input).
- [Desktop](references/desktop-browser.md) for native dialogs and integration. Honor pause.
- [Page measurements](https://github.com/bluehexagons/basaltwater/blob/main/docs/agents/browser-automation.md#compare-a-working-page) for a visible ready state and a repeatable action on disposable data.

For permitted fallback use configured tools or existing tests. Preserve TLS
and loopback binding. Inspect uncertain effects before retrying. Report
browser host, origin, observed behavior and gaps.
