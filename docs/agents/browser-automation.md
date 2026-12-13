# Agent browser automation

## Choosing Playwright or collaborative preview

[Follow session policy](browser-workflows.md#choosing-playwright-or-collaborative-preview).
Check where the browser runs. Verify private routes and trust there.

For [file tests](browser-workflows.md#file-import-download-and-reopen) reopen the result.

### Real-time canvas testing

Check [input timing and capture](browser-workflows.md#real-time-canvas-testing).

### Held input without intermediate tool delays

Use a [bounded sequence](browser-workflows.md#held-input-without-intermediate-tool-delays)
for repeatable gestures.

## Installed components and agent configuration

[Managed Playwright](browser-provisioning.md#installed-components-and-agent-configuration)
pairs MCP with a matching Chromium build for Codex and OpenCode.
`--browser` selects a separate interactive browser and profile.

## T3 browser host preparation

[Prepare the host](browser-t3-preview.md#t3-browser-host-preparation) · [Check private URLs](browser-t3-preview.md#diagnose-private-urls)

## Verification

[Check engine readiness](browser-readiness.md#verification), cache freshness and operating limits.
