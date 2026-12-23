# Missing skills or stale documentation

## Where are skills installed?

Start with the provider on the execution host. A T3 client on Windows can
run a provider in Ubuntu WSL or on another machine. Compare the project,
account and actual home before inspecting files. Never assume the home of
the interactive shell is also the worker's home.

| Execution host | Inspect the managed catalog |
| --- | --- |
| Linux including Ubuntu WSL | `basaltw agent context --json` lists paths under `installed_guidance` without requiring a checkout. In a project use `basaltw agent manifest . --capability skills --installation-context --json` for comparison with the invoked source. |
| Native Windows | `basaltw doctor --skills --json` compares with the saved setup source. Use Windows paths and the Windows provider account. |

Use the selected provider's own catalog. Codex and OpenCode normally use
`.agents/skills`, Claude Code `.claude/skills` and Antigravity
`.gemini/config/skills` under that home. Search uses the catalog containing
the script. A hit describes files on disk. Check tool and service availability
separately. The [profile table](https://github.com/bluehexagons/basaltwater/blob/main/docs/agents/agent-skill-catalog.md)
lists which guides to expect for optional capabilities.

### Windows client with an Ubuntu WSL provider

Run inventory and search in the selected Ubuntu distribution as the provider
user. Check `id -un`, the checkout path and `~` there. A Windows PowerShell
terminal uses the Windows account's catalogs and Python. To update WSL's
Basaltwater source and skills, follow the installer resume flow in
[manage and recover](https://github.com/bluehexagons/basaltwater/blob/main/docs/workstations/windows-wsl.md#manage-and-recover).
`Manage-Wsl.ps1 refresh` reapplies the saved source revision.

## Diagnose a missing skill

1. **Absent or different files** — check the profile, provider selection,
   source revision and interrupted setup. Preserve personal files and edited
   resources. On Linux, preview with `basaltw agent skills refresh --dry-run`,
   then run it without `--dry-run` when a refresh is authorized. It copies from
   the source that runs it, so check the printed revision. Adding a skill, or
   any refresh on Windows, needs the platform installer from updated source.
   A CLI binary update alone leaves the bundles unchanged.
2. **Current files, missing in the session** — compare the actual provider
   home, overrides, policies and enabled skill list after initialization.
   Verify in a fresh session. For stale T3 guidance follow
   [session checks](../../basaltwater-project-development/references/t3-workflows.md#establish-the-execution-environment).
3. **Found by search, different behavior** — compare the cited lines with
   the file the provider loaded. Check the active tool's help and target
   account. Report which layer differs and any access gap.

[Provider-specific checks](https://github.com/bluehexagons/basaltwater/blob/main/docs/agents/agent-skill-access.md)
· [Refresh and collision recovery](https://github.com/bluehexagons/basaltwater/blob/main/docs/agents/agent-skill-maintenance.md#reconciliation-and-ownership)
