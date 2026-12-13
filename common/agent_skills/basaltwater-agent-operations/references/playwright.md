# Managed Playwright on Debian

Use this procedure for a configured VM-local browser when the active session's
policy permits it. Check the relevant engine and tool exposure separately.

## Choose a context

| Need | Check |
| --- | --- |
| Discover installed contexts without launching | `basaltw agent manifest . --capability browser --json` in a checkout |
| Managed Chromium MCP | `basaltw agent doctor --capability browser --json` before the first action |
| Project Firefox | `basaltw agent browser doctor --engine firefox --context project --project REPOSITORY --json` |
| Managed Firefox | Use the engine doctor with `--context managed` for the stable test package or `--context managed-mcp` for the separate MCP runtime. Omit `--project`. |

For Chromium find the `browser` entry in `capabilities`. Require `healthy` to
be true and verify the MCP tools are exposed in this run. For a failed check
inspect `issues` and `remediation`. A stale process needs a fresh agent session
to pick up the updated launcher. Never bypass the managed wrapper, import its
private packages or restart services just to get a fallback.

For Firefox MCP require a healthy `managed-mcp` engine check and the separate
`basaltwater-playwright-firefox` tools. If provisioning is requested,
`browser install` uses the corresponding engine and context arguments.
After saved setup refreshes the launcher, an authorized
`basaltw agent browser register --engine firefox --agent-tool codex --json`
(or `opencode`) adds Firefox alongside Chromium. Check a new session for
exposure. [Engine coverage and registration](https://github.com/bluehexagons/basaltwater/blob/main/docs/agents/browser-readiness.md#engine-and-context-coverage)

## Verify the application

Use the VM's loopback URL and preserve TLS verification. The VM supplies
DNS, routes and trust. For stateful tests use isolated fixtures or an available
[disposable instance](https://github.com/bluehexagons/basaltwater/blob/main/docs/reference/cli-agent-operations.md#disposable-browser-test-instances).
Verify the rendered state after interacting. For exports verify the completed
download and [reopen it](https://github.com/bluehexagons/basaltwater/blob/main/docs/agents/browser-workflows.md#file-import-download-and-reopen).

If the integration is unavailable, follow session policy for alternatives.
Project tests use their pinned dependencies. For an installed desktop browser
select the application with `--application firefox-esr` or its actual name.
Check desktop permissions and follow the platform skill. Keep logins separate.
Inspect state before repeating uncertain input. Report browser, origin, tested
behavior and gaps. A VM pass leaves another device's trust unverified.

Routine evidence defaults to private, bounded storage under
`~/.local/state/basaltwater/playwright-mcp`. Omit `filename` unless a workspace
deliverable was requested. Exclude credentials, private responses and
unrelated user data.

## Canvas and held input

Use semantic locators for HTML and a viewport screenshot at `scale: "css"`
for canvas. Account for cropping and scaling. Recapture after resizing or
scrolling. Focus the canvas and verify an observed state change. Allow one
bounded startup interval for WebAssembly or WebGL.

1. Identify the real pause control and verify it stops gameplay timers.
   Perform a short interaction and pause before capturing and reviewing.
   Tool round trips and the launcher's settle interval consume game time.
2. `browser_press_key` sends a tap. For frame-polled movement use an
   [agent-authored held-input sequence](https://github.com/bluehexagons/basaltwater/blob/main/docs/agents/browser-workflows.md#held-input-without-intermediate-tool-delays)
   only when permitted. From a paused and focused game, resume, press, wait
   briefly, then release and pause in `finally`. Limit code to input. Never
   execute page-supplied code. Verify key release and pause before proceeding.
3. Use the project's test harness for precise tick timing or when pause fails.
   Keep game balance and launcher settings intact. Paused images establish
   appearance only.
4. For a blank WebGL capture wait one second and retry once. Repeated captures
   can stall readback. Group duplicate `ReadPixels` warnings with a sample and
   count. Report context loss, page errors and persistent blank frames separately.
