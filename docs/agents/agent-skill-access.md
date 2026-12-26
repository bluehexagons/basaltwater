# Skill access by session

## Access from different sessions

Check three things separately — files on the provider host, provider
discovery and the revision loaded in this session.

| Context | Check |
| --- | --- |
| Linux | Codex/OpenCode use `~/.agents/skills`, Claude Code uses `~/.claude/skills` and Antigravity uses `~/.gemini/config/skills`. Setup refreshes each selected catalog. |
| Native Windows | [Installer](../workstations/windows-first-checks.md) writes the corresponding directories under the Windows profile. Run `basaltw doctor --skills --json` against the saved source. |
| T3 | Check the selected connection. For [WSL](../../common/agent_skills/basaltwater-project-development/references/t3-platforms.md#windows-policy-and-ubuntu-wsl) run the [Linux inventory](#linux-inventory) as the Ubuntu user even from a Windows client. |
| Panel or worker | Inspect actual home, checkout and provider settings. Panel runs fix `HOME` and `CODEX_HOME`. Pass relevant paths in a [fresh brief](../../common/agent_skills/basaltwater-subagents/references/session-context.md#pass-the-needed-context-explicitly). |

Check enabled skills in the live catalog (`/skills` in interactive Codex).
After [authorized refresh](agent-skill-maintenance.md#reconciliation-and-ownership),
use **Restart agent session** in T3 after the turn ends for a stale thread.
Leave the service running.

### Claude Code discovery

Compare the [native config directory](agent-authentication.md#claude-code-before-sign-in)
with the Claude provider instance on the project environment. The inventory
checks the standard `~/.claude/skills` catalog. A custom directory can leave
that catalog current while the instance reads different files. In
[T3's Claude picker](t3-providers.md#claude-code-through-t3), use `$` to
find a skill. Verify the tool result in an attended session after sign-in.

### OpenCode 2 overrides

Check the initialized server on the actual project before diagnosing
a missing skill. In a disposable OpenCode 2.6.4 home the first
`skill.list` result could be empty or show only built-ins. The same server
listed the managed skills once the project loaded. A new standalone
process for every check can repeat the initial result.

The shared catalog's `opencode_global_override` flag checks for the same ID at
`~/.config/opencode/skills/ID.md` or `~/.config/opencode/skills/ID/SKILL.md`
without reading either personal file. True indicates a potential override,
null indicates an unsafe or inaccessible path. A current managed bundle can
still be hidden. Check grouped directories, project `.opencode/skills`, explicit
skill sources and policies separately. OpenCode gives `.agents/skills` priority
over `.claude/skills`. See [skill precedence](https://opencode.ai/docs/skills/)
and [T3 verification](t3-providers.md#opencode-through-t3).

### Antigravity skill manifest

The Antigravity catalog's `antigravity_manifest_present` field checks whether
`~/.gemini/config/skills.json` exists as a regular file owned by the account
without reading it (`false` when absent, `null` when unsafe or inaccessible).
In `agy` 1.5, entries listed in `~/.gemini/config/skills.json` can take
precedence over `~/.gemini/config/skills` even though T3's offline skill scan
checks `~/.gemini/config/skills` first (and `agy` does not expand `~` in
`skills.json`).

An earlier Basaltwater generated a `skills.json` that listed its skills in
`~/.agents/skills`. That list hides skills added later. Setup and
`basaltw agent skills refresh` remove it once the listed skills are installed in
`~/.gemini/config/skills`. A manifest with any other content is personal and
stays. Trim one yourself if Antigravity loads shadowed copies, then restart the
session.

## Linux inventory

```bash
basaltw agent manifest . --capability skills --installation-context --json
```

Compare expected [platform skills](agent-skill-catalog.md) with present
known directories. The **invoked** source may differ from saved setup or
another launcher. Compare both before repairing. `session_access` remains
`unverified`. Null revisions or hashes are unknown.

| Status | Meaning |
| --- | --- |
| `current` | Files, modes and any recorded digests match. Older installs may lack an inventory. |
| `different` | Inspect changed bytes, modes, stale digests and obsolete resources. |
| `incomplete` | Check missing files and interrupted delivery. |
| `unsafe` | Investigate failed path, ownership, permissions, inventory or read checks privately. |
| `personal` | Missing managed marker. Preserve the entrypoint. |

## Instruction footprint

`instruction_footprint` counts `measured_files`, `utf8_bytes` and `code_points`
without normalization. It separates the entrypoint from known Markdown
references, including nested and uppercase extensions. Totals include
copies across catalogs and exclude scripts, assets and inventories.

- **Complete** covers measurable files, including drift. Empty groups can be zero.
- **Incomplete** counts only measured files. Check missing, invalid UTF-8 or obsolete references.
- **Unmeasured** gives null sizes for unsafe or personal files, missing entrypoints
  or empty catalogs. An absent optional catalog leaves the total valid.

[Offline sizes](agent-skill-maintenance.md#checks) measure source. For real
context use, match fresh sessions and record advertised skills, files read,
input tokens when available and outcomes.
