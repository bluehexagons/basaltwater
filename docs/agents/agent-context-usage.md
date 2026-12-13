# Scope agent context

## Reduce context growth

Read applicable instructions and choose [one workflow](agent-skill-catalog.md).
For long references locate headings with `rg -n '^#{1,3} ' FILE`, then
read the relevant range. Follow repository rules for full reads before edits.

- [Discovery](agent-environment.md#scope-a-project-report) — request a capability
  or one app, e.g. `basaltw agent manifest . --application blender --json`.
- [Logs](../../common/agent_skills/basaltwater-project-development/references/tool-output.md#capture-and-inspect)
  — pass the `command_summary` path to `read_output.py`. Check child exit and
  scan limits before interpreting absent matches.
- [Desktop](../workstations/desktop-automation.md#keep-observation-output-small)
  — narrow by PID, role or root. Saving the full result preserves scan gaps.
- [Handoff](handoffs.md) — checkpoint objective, revision, decisions, objections
  and responses, outstanding issues, job IDs, checks and evidence paths.
  Give [authorized workers](agent-subagents.md) ownership and acceptance checks.
  One worker controls a shared desktop.

Check effective session settings. For [comparisons](agent-skill-access.md#instruction-footprint)
match task and provider settings. Record observed reads and tokens when available.

## What setup installs and configures

VM and workstation profiles select GitHub CLI. Select providers with
`--codex`, `--claude` or `--opencode`. Configuration precedes managed T3
startup. Preserve model, effort, login, permissions and existing context
policy, including smaller limits, larger budgets and disabled compaction.

| Platform | Defaults |
| --- | --- |
| Debian and other shared profiles selecting these tools | Codex in `/etc/codex/config.toml`. Refresh owned Claude/OpenCode preferences after payload seeding. |
| `agent_cachyos` | Desktop account only. Custom `CODEX_HOME` is rejected. |
| `server_wsl` | Selected Linux user. Native Windows remains separate. |

Check custom homes, gateways, client and project overrides, organization
policy and running sessions separately. Default homes are `~/.codex`,
`~/.claude` and `~/.config/opencode`.

### Local ownership

For local Codex or Claude files without a context policy, setup records
managed paths and hashes in adjacent `.CONFIG_FILENAME.basaltwater-context.json`.
Refresh updates unchanged owned preferences and retires obsolete model entries.
Edits or deletion detach the entire file's policy. Matching an old default
never establishes ownership.

Invalid records or config stop replacement. A lock serializes writers and a
pending digest covers interrupted replacement. Codex preserves content outside
the marked root TOML block. Claude JSON reformats only on change. OpenCode
JSON/JSONC stays untouched. Explicit model `limit` objects override the hook.

Only the operator can opt back in. After review remove just the context
settings and adjacent ownership record or the legacy OpenCode limits, then
rerun setup. Preserve credentials, MCP servers and other settings.
[Budgets and overrides](agent-context.md)
