# Provision managed Playwright

[Documentation index](browser-automation.md)

## Provisioning

Select at least one compatible agent and request the provider explicitly:

```bash
basaltw setup workstation_dev 10.23.0.50 agent \
  --provision-on pve1 --name agent-1 \
  --image-storage local \
  --memory 4G --balloon-min 1G --storage root local-lvm 32G \
  --agent-tool opencode,gh,codex \
  --browser-automation playwright \
  --node --go --rdp --password "$RDP_PASSWORD" \
  --rdp-source 10.23.0.0/24 --rdp-source 10.24.0.0/24
```

The address, registered Proxmox host and storage names are fictional examples;
replace them for your environment. The `--password` option passes its value in
a command-line argument. A shell variable keeps the literal value out of shell
history, but process inspectors may still see the expanded argument. Run setup from a trusted controller and
never put literal credentials in a saved or committed command.

`--browser-automation playwright` currently requires `--agent-tool codex`
or `--agent-tool opencode`. It registers the managed
`basaltwater-playwright` MCP server
only for the compatible tools selected by that setup. GitHub CLI, Claude Code,
and T3 Code do not receive a browser integration. The browser capability owns
its root-owned Node.js dependency, so `--node` is not required unless projects on
the VM also need the user-managed Node.js development environment.

The interactive setup flow offers the same choice after agent selection. A
saved setup command retains the provider choice, so a later full setup restores
the browser capability without retaining any browser or website credentials.
An agent setup that omits the option also refreshes Node, Playwright and the
launchers for a complete managed browser installation. An explicit
`--no-browser-automation` suppresses that reconciliation.
For an explicit `--steps` setup, include `install_browser_automation` after
installing the selected compatible agent; it is available as a registered
custom step as well.

Compatible agent setups install `basaltwater-playwright-testing` when this is
the only browser capability. A VM that also provisions T3 Code receives the
combined `basaltwater-browser-testing` skill instead. Setup removes a stale
Basaltwater-managed browser variant when that capability combination changes;
see [Managed agent workflow skills](agent-skills.md).

## Installed components and agent configuration

Setup resolves the current stable npm release of two independently managed packages:

- `@playwright/test` under `/opt/basaltwater-playwright-stable`
  for engine doctors and Basaltwater's application suite (`--context managed`).
- `@playwright/mcp` under `/opt/basaltwater-playwright` for MCP clients
  (`--context managed-mcp`). It uses the Playwright dependency declared
  by that MCP release, which may be a prerelease.

Setup verifies package versions and registry integrity metadata, installs native
browser dependencies, and downloads each runtime's matching Chromium build into
the target user's Playwright cache. Setup tests browser startup, interaction,
and rendering before activating a new release. If the prior release has Firefox
installed, setup downloads and checks the new Firefox payload as well.
Setup puts the verified package in its permanent release directory before
running Playwright's installer. This keeps the user's browser cache registration
valid after staging ends. A refresh repairs a missing or mismatched registration
through the installer even when the Chromium executable is already present.
Only a successful smoke test switches the `current` link. Managed installs
disable Playwright's own garbage collection. Full user-cache maintenance
protects the active and preceding release of both runtimes and checks other
consumers before retiring superseded downloads. Previous package directories
stay available, but older releases may need a fresh browser download. Preview
[download retention](storage-cleanup-caches.md#browser-and-node-downloads) with
`basaltw agent storage downloads --json`. The root-owned package
installs use isolated npm configuration with lifecycle scripts disabled.
Both use the latest supported Node LTS from `/opt/basaltwater-node/current`.
The [service runtime installer](../../lib/service_node.py) verifies each Linux
x86_64 or aarch64 archive against the selected release's official SHA-256 manifest.
Setup installs the Debian runtime libraries before executing that interpreter.
Setup verifies root ownership, permissions and the interpreter version before
installing or reusing browser packages. The distro interpreter is left to the
distribution; writable user NVM installations never run these privileged tasks.
The setup marker is written only after the matching Chromium executable is
present and executable, so a stale marker cannot suppress a required browser
download.

The managed launchers are:

- `/usr/local/bin/basaltwater-playwright-mcp` for MCP clients;
- `/usr/local/bin/basaltwater-playwright-doctor` for a local smoke test.

Codex registration is performed through `codex mcp`; OpenCode's existing JSON
or JSONC configuration is merged atomically. JSONC comments and formatting are
normalized during the rewrite, while configuration values are preserved. If
`--agent-config active` copied a config,
the browser registration is applied afterward, so the explicit setup choice
owns the `basaltwater-playwright` entry while preserving unrelated settings and
MCP servers.
Malformed target configuration is rejected. Symlinked, hard-linked, or
non-regular target files are rejected before their contents are read or merged.
Unterminated block comments and comments splitting a JSON token are treated as
malformed; registration leaves that file unchanged instead of repairing it
into a potentially different configuration.

The MCP launcher resolves the Chromium executable from the activated
Playwright package and passes that
path explicitly to MCP. It does not rely on MCP's default Chrome channel. The
launcher always starts Chromium in headless, isolated mode and enables
Playwright's bounded vision capability. Each MCP
connection receives a temporary browser profile; cookies and login state do not
persist between sessions. This avoids profile locking between simultaneous
agents and prevents one task from silently inheriting another task's browser
session. Use the normal desktop browser over RDP when a durable, human-managed
browser profile is required.

The managed MCP configuration at `/opt/basaltwater-playwright/mcp-config.json`
and the direct smoke test disable Chromium's `NativeNotifications` feature.
Headless browser startup therefore avoids activating the display-dependent
XFCE notification daemon on the user's service bus. This does not disable
notifications in the interactive desktop browser or modify the desktop session.
Rerunning setup refreshes the configuration and launchers; existing MCP sessions
pick it up when they next restart.

Generated snapshots, console captures, screenshots, and other MCP evidence
default to the private
`~/.local/state/basaltwater/playwright-mcp` directory instead of the current
project. The launcher applies a 256 MiB output ceiling so older evidence is
evicted without dirtying or filling active Git worktrees. An agent may still
name an explicit output file when the evidence belongs in a requested
deliverable. Omit `filename` for routine evidence: Playwright resolves unnamed
artifacts below the private output directory and returns their paths, while an
explicit name deliberately resolves in the active workspace.
