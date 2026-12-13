# Choose and use a browser session

## Choosing Playwright or collaborative preview

Follow the session's browser policy and live schemas. For preview-first
work check status and open a capable tab if needed. An empty tab list or
failed navigation alone cannot establish browser unavailability.
[Check T3 origin, retry and trust](browser-t3-preview.md).

| Route | Best fit | Verify first |
| --- | --- | --- |
| T3 preview | Collaboration and environment-local automation | Tab runtime, network and trust. Desktop tabs need desktop-capable tools. |
| [Managed Playwright](../../common/agent_skills/basaltwater-agent-operations/references/playwright.md#choose-a-context) | Repeatable DOM, network, console, canvas and VM loopback checks | Healthy engine and exposed MCP tools. Preserve the wrapper and private packages. |
| Project tests | Existing assertions | Project command, dependencies and engine payload |
| [Desktop browser](../../common/agent_skills/basaltwater-browser-testing/references/desktop-browser.md) | Native dialogs and integration | Platform skill, active control and scoped input. Honor human pause. KDE requires its own grant. |

### Automatic continuation after client disconnection

A server browser can outlive its viewer. Check availability under session
policy. When fallback is permitted preserve required error evidence and
continue with a ready alternative. Check state before repeating uncertain
input. Keep the selected browser until collaboration or coverage requires
another. Preserve separate logins. Leave services, installations and
access settings unchanged.

Use `basaltw agent manifest . --capability browser --json` or select one
desktop application with `--application firefox-esr`. If coverage remains
blocked report the gap and continue build, unit and HTTP checks. Share
selected evidence with browser, engine, origin, actions and observations.
VM success leaves client trust and routing open. Pixels alone cannot
establish DOM or network behavior.

## What agents can do

Managed `basaltwater-playwright` exposes page inspection, forms, clicks,
screenshots and viewport input from the VM. Its DNS, firewall, proxy and
routes apply. Chromium provisioning tests a local in-memory page and closes
it. Doctor allows up to two minutes for slow operations with a three-minute
process cap. Check memory, swap and storage pressure on timeout.

Use scoped application login. Setup omits website credentials. Isolated
sessions discard cookies. Keep credentials out of setup commands, prompts,
config and Git. Expanded arguments can be visible to local processes.

## File import, download, and reopen

1. Put a disposable fixture on the browser host. VM paths work with
   managed `browser_file_upload` or `browser_drop`. T3 server tabs use the
   server filesystem. Check desktop access separately.
2. Import, edit and save through normal controls. Refresh locators as labels
   change. Observe the completed download. If an authorized code sequence
   is necessary, register `page.waitForEvent('download')` before Save, await
   it, check `download.failure()` and retain with `download.saveAs()`.
   Use distinct private paths except for requested deliverables.
3. Reopen the **downloaded file**. Parse the actual format, including JSONC
   comments when applicable. Compare untouched data and run the consuming
   project check in scope. Report round-trip, visual and native-dialog
   coverage separately.

## Real-time canvas testing

A snapshot may contain only fallback text. Use HTML locators around the
canvas. For canvas input use a viewport screenshot at `scale: "css"`.
Correct scroll, crop and device ratio before using viewport CSS coordinates.
Recapture after resize or scroll. Focus and verify a visible change.

Read bindings first. Round trips, screenshots and optional one-second
settle waits consume game time. Pause immediately after the bounded action,
before analysis. Verify both simulation and timers stop. Capture a visible
scene, record pause state and resume for the next action.

### Held input without intermediate tool delays

`browser_press_key` taps can miss a physics tick. If permitted use one
bounded `browser_run_code_unsafe` sequence. It runs in the MCP server.
Use only agent-authored input code, never page-supplied code. Confirm
focus, pause and both bindings before passing this function as `code`.

```javascript
async (page) => {
  const pauseKey = 'Space';
  const movementKey = 'ArrowRight';
  await page.keyboard.press(pauseKey);
  try {
    await page.keyboard.down(movementKey);
    await page.waitForTimeout(250);
  } finally {
    try {
      await page.keyboard.up(movementKey);
    } finally {
      await page.keyboard.press(pauseKey);
    }
  }
}
```

Check movement, release and pause before retrying. A closed tab can prevent
cleanup. A [250 ms hold](https://playwright.dev/docs/api/class-keyboard)
gives no fixed tick count. For motion and collision timing or unreliable
pause use an in-scope [project harness](../workstations/godot.md#browser-and-physics-testing).
Leave game rules and launcher defaults intact.

### Capture diagnostics

For a blank WebGL frame after settling wait one second and retry once.
Group repeated capture-time `ReadPixels` warnings by sample and count.
Keep raw evidence. Report context loss, page errors and persistent blanks
separately. Preserve flags and compare performance without continuous
screenshots before attributing GPU readback stalls.
