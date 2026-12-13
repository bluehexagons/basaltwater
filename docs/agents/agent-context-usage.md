# Scope agent context

[Documentation index](agent-context.md)

## Reduce context growth

| Source of growth | Smaller input |
| --- | --- |
| Startup | Read applicable instructions. Select the [skill for this platform](agent-skill-catalog.md) and follow just the relevant procedure. |
| Machine inventory | Use [scoped discovery](agent-environment.md#scope-a-project-report), such as `basaltw agent manifest . --application blender --json`. |
| Build or test logs | [Capture output](../../common/agent_skills/basaltwater-project-development/references/tool-output.md#capture-and-inspect) and pass the `command_summary` path to `read_output.py`. Check the child exit and scan limits before interpreting missing matches. |
| Desktop trees | Use a PID, role or observed root and [save the full result](../workstations/desktop-automation.md#keep-observation-output-small). An incomplete scan remains incomplete on disk. |
| Handoffs | Keep a [checkpoint](handoffs.md) with the objective, revision, decisions, unresolved issues, job IDs, validation and evidence paths. Carry prior objections and responses into repeat reviews. |

For [authorized delegation](agent-subagents.md), give each worker explicit
ownership and acceptance checks. Only one worker controls a shared desktop.
For a context comparison, keep the task and provider settings constant and
[measure observed usage](agent-skill-access.md#instruction-footprint).
Use the active session's settings when checking the effective window.

## What setup installs and configures

Agent VM and workstation profiles select GitHub CLI. Choose one or more
providers explicitly with `--codex`, `--claude`, or
`--opencode`. Vendor installers and the managed updater supply the
CLIs; provider configuration is reconciled before a selected T3
Code interface starts. Model selection, reasoning effort, authentication, and
permissions retain their existing configuration.

| Setup | Context configuration |
| --- | --- |
| Debian agent profiles and other profiles selecting these tools | Codex defaults in `/etc/codex/config.toml`; owned Claude/OpenCode defaults refreshed after payload seeding |
| Local `agent_cachyos` | Owned defaults refreshed in the desktop user's provider files, before starting T3; no system-wide policy |
| Ubuntu `server_wsl` | Owned defaults refreshed in the selected Linux user's provider files; Windows-native providers have separate configuration |

Existing user context policies are preserved, including larger budgets,
disabled auto-compaction (including Claude's native `autoCompactEnabled`
setting), and smaller custom model limits. For a local Codex or
Claude file without such a policy, setup installs defaults and records ownership
beside it in
`.CONFIG_FILENAME.basaltwater-context.json`. This private record contains only
context-field paths and hashes, never credentials or copies of configuration.
Later setup/refresh runs update unchanged owned preferences, retire obsolete
owned model entries, and retain unrelated provider settings. Edits or deletions
to context preferences detach the entire file's policy from managed refresh;
restoring the old numeric value does not silently reclaim ownership.

Invalid configuration or ownership records fail without replacing provider
configuration. A lock prevents concurrent setup writers, and a pending digest
allows recovery when setup stops before or after a configuration replacement.
Claude JSON is reformatted only when its defaults change. OpenCode JSON/JSONC
files are left byte-for-byte unchanged. Codex uses a marked root-level TOML block
and retains the remaining file, including comments and MCP/profile tables.

Earlier installations have no ownership record. Matching a previous default
is insufficient evidence of ownership: setup preserves that untracked policy
and reports that managed refresh is disabled. To opt back in, review and remove
only the provider's context settings and its adjacent ownership record, then
rerun setup. For legacy OpenCode settings, explicit model `limit` objects also
take precedence over the new provider hook: review and remove only those old
limits to opt into its budgets. Keep credentials, model selection, MCP servers,
and other settings.
This is an explicit operator choice; agents must not erase user preferences to
make a refresh succeed.

These paths describe the default provider homes: `~/.codex`, `~/.claude`, and
`~/.config/opencode`. Custom homes, gateways, organization policies, project
settings, client overrides, and sessions already running need separate
verification. CachyOS setup rejects a custom `CODEX_HOME`.
