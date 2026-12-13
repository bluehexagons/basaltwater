# Readiness and updates

Select the relevant checks; these are alternatives, not a checklist to run in
full. Combine capabilities and explicit tools in one invocation when needed:

```bash
basaltw agent doctor --capability host --json
basaltw agent doctor --capability development --tool codex --json
basaltw agent doctor --all-capabilities --json
```

## Review a refresh

Compare `basaltw agent manifest . --capability skills --installation-context --json`
in a checkout with the [installation matrix](https://github.com/bluehexagons/basaltwater/blob/main/docs/agents/agent-skill-catalog.md).
Distinguish the invoked source, saved setup receipt, delivered files and the
active session's catalog. A newer developer checkout can report drift after
a successful setup. If only `t3_agent_skill` fails, check for missing new
references and the selected browser variant before troubleshooting the server.
Compare a fresh doctor result with the saved record.

- A healthy host can still have capacity warnings. Check home and root
  separately. For a large Playwright cache, preview
  `basaltw agent storage downloads --json`. If no bytes qualify, retain the
  protected builds and report headroom. [Storage review](../../basaltwater-vm-triage/references/storage-cleanup.md)
- If T3 is serving requests but cannot prevent sleep, verify current service
  evidence. The owner can decide whether the host needs sleep protection.
  Avoid restarting work or broadening permissions just to clear a warning.
  [Headless sleep policy](https://github.com/bluehexagons/basaltwater/blob/main/docs/agents/t3-service.md#sleep-inhibition-on-headless-hosts)

## Interpret capability checks

For managed browser checks, see [Playwright readiness](playwright.md).
Use the `browser` capability only on hosts where that integration is expected.
`--all-capabilities` requests every capability, including browser and T3.

The comprehensive check inventories every default terminal client but requires
only those currently installed. Use explicit `--tool` flags when an absent
client should make readiness fail; each selected tool is then required.
The development capability inventories Godot, Go, Node, and native game tooling
independently. An unselected toolchain is informational; a broken baseline is
unhealthy. `node_pnpm_missing` means the promised `--node` baseline is broken,
not that pnpm is optional. Rerun the saved setup to repair and verify Node,
npm, and pnpm together; do not install a separate package manager ad hoc.
For pnpm 12, a skipped native installer can leave a shell fallback that prints
a version in Bash but fails direct process launches with `Exec format error`.
Setup allows only pnpm's own install scripts and verifies direct execution;
update Basaltwater before rerunning setup to repair that state.

Debian `--game-dev` selects compilers, build/debug tools, and native dependency
headers without installing a desktop or distro SDL. The `native` inventory
reports that selection, fixed commands, and pkg-config modules. Missing SDL3 or
SDL3_image appears in `project_bootstrap_required`; build the project's required
versions rather than treating their absence as a broken host baseline.
See [project tooling](https://github.com/bluehexagons/basaltwater/blob/main/docs/agents/project-tooling.md)
for native bootstrap, repository Node versions, and capability limits.

## Update terminal agents

Preview terminal-agent updates before applying them as the account that owns
the installation. Apply an update only when the user requested it:

```bash
basaltw agent update --tool codex --dry-run
basaltw agent update --tool codex
basaltw agent doctor --last-record --json
```

`agent update` manages Codex, Claude Code, and OpenCode. It does not update
GitHub CLI, T3 Code, Basaltwater itself, managed skills, or system packages.
Refresh managed skills through saved setup on the relevant platform. Inspect
differing bundles and preserve personal changes before [reconciliation](https://github.com/bluehexagons/basaltwater/blob/main/docs/agents/agent-skill-maintenance.md#reconciliation-and-ownership).
`--last-record` reads saved evidence. Check its timestamp and `current_boot`.
Do not substitute a vendor updater unless the user requests it; the managed
path verifies the tool, retains one prior executable, rolls back a broken
update, and records redacted post-update readiness.

From a control system, add `HOST USER` to `doctor` or `update`. Run the remote
dry run first.
