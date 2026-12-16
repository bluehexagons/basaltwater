# Install and pair the managed server

[Documentation index](t3-code.md)

This guide covers T3 Code's server-side web interface on managed Debian
profiles. The retired desktop AppImage installation is not managed.

For an existing CachyOS KDE workstation, use the limited local profile described
in the [CachyOS guide](../workstations/cachyos.md). Choose the native `t3code-bin` package with
`--t3code-desktop` using the [desktop installer example](../workstations/cachyos-install.md#install-with-t3-code-desktop),
or the [managed web service](../workstations/cachyos.md#t3-code-web-service-host-locally-or-on-a-trusted-lan)
for loopback access, direct private-LAN pairing, and optional T3 Connect.
The two setup flags are mutually exclusive and can be switched on later runs;
each environment retains its own data.
The VM/server options below do not apply to `agent_cachyos`.

Use either the focused profile:

```bash
basaltw setup server_dev vm.example agent \
  --t3code-ready --codex \
  --web-panel --ssl --web-panel-password \
  --access-source 192.168.1.0/24
```

or select the interface and providers explicitly:

```bash
basaltw setup server_dev vm.example agent \
  --agent-tool gh \
  --codex \
  --web-interface t3code \
  --web-panel --ssl --web-panel-password \
  --git-access read-write \
  --access-source 192.168.1.0/24
```

Open the HTTPS web panel printed by setup and sign in as the setup user.
On the dashboard's **T3 Code** card, choose **Pair a device**. Use **Pair this
browser** to open and enroll the browser, or **Pair another device** to copy
a one-time link into a desktop or mobile app. The same actions are available
under **Agents → T3 Code**. See [device pairing](../services/device-pairing.md).

On a host without the main panel, enroll using the optional lightweight
[standalone portal](../services/device-pairing.md#configure-it) or generate a
one-time URL from the control system:

```bash
basaltw agent web pair vm.example agent
```

## Verify the installation

Debian queues the final T3 start or reload after configuring providers,
skills, saved state and notifications. A refresh can return before the service
is ready. Check its printed log, unit result and separate completion receipt.
See [restart and reconnect](t3-service.md#restart-and-reconnect) and
[refresh behavior](../reference/command-line.md#refresh-this-machine).

```bash
basaltw agent doctor vm.example agent --capability t3code --tool codex --json
```

Choose the selected provider. After completion, verify reconnection, an
authenticated provider turn and a terminal in the intended environment.
Check the [installed skills](agent-skill-catalog.md) and live session
separately. The service doctor does not launch a browser.

## Browser and workspace choices

For requested browser work follow the active session's tool and fallback rules.
Check the tab runtime. A server tab uses the host's network and trust store,
even when viewed remotely. Desktop tabs require desktop-capable tools.
Use [T3 port navigation](browser-t3-preview.md#collaborative-preview-and-private-networks)
for loopback development, [browser host preparation](browser-automation.md#t3-browser-host-preparation)
for Chrome issues and [managed HTTPS](../services/internal-web.md#forward-an-existing-loopback-service)
for links usable independently of T3.

For an independent terminal agent that needs managed Playwright, select the
capability during setup.

```bash
basaltw setup agent_code_vm vm.example agent --codex --browser-automation playwright
```

When Codex is selected, root-owned Codex defaults make direct CLI sessions use
auto-reviewed workspace access. They do not restrict explicit user or client
choices, so T3 can retain its upstream full-access default and users can select
other Codex permission modes. `--harden-agent` adds system requirements that
enforce the workspace boundary without an approval escalation path. When
Claude Code is selected, it also installs managed settings that sandbox Bash
and disable bypass permissions, so T3's full access mode cannot widen a Claude
session. Other provider CLIs keep their native permission model, and T3's
collaborative preview remains available. See
[Agentic coding security](agent-security.md).

Use T3's worktree mode for isolated T3 threads. Independent Linux jobs
use the [managed worktree lifecycle](../../common/agent_skills/basaltwater-subagents/references/lifecycle.md).
