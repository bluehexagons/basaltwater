# Skill access by session

[Installation matrix](agent-skill-catalog.md) · [Refresh and ownership](agent-skill-maintenance.md#reconciliation-and-ownership)

## Access from different sessions

Diagnose three independent questions. Does this account have the files?
Does the provider advertise the skill? Did this session read that revision?

| Launch context | Where to check |
| --- | --- |
| Linux terminal or `codex exec` | Codex/OpenCode use `~/.agents/skills`. Claude Code uses `~/.claude/skills`. Setup writes only selected catalogs. Mixed installs have independent copies. |
| T3 Code | The provider account on the selected connection. A Windows client connected to WSL uses the distribution's Linux account. |
| Native Windows | The installer writes `.agents\skills` under the user profile and adds `.claude\skills` when Claude is selected. See [Windows inventory](../workstations/windows-first-checks.md). |
| Panel prompt | The runner fixes `HOME` and `CODEX_HOME` for a fresh process. It has no interactive T3 thread tools. |
| Worker | Its actual home, checkout and provider configuration. Pass only relevant paths in a [fresh brief](../../common/agent_skills/basaltwater-subagents/references/session-context.md#pass-the-needed-context-explicitly). |

Check the live provider catalog (`/skills` in interactive Codex), including
disabled skills. A long-running session may need a reload after installation.
For T3 use **Restart agent session** after the turn ends when authorized.
A service restart is unnecessary for a single thread's guidance.

## Linux inventory

```bash
basaltw agent manifest . --capability skills --json
```

The manifest compares present, known Basaltwater directories to the **invoked**
source. Compare missing names against the installation matrix. It leaves
personal catalogs outside those names, provider configuration and credentials
alone. `session_access` stays `unverified`.

| Status | Interpretation |
| --- | --- |
| `current` | Compared files, delivery modes and any recorded digests match. Older installations can lack an inventory. |
| `different` | Bytes, modes or inventory differ. Check local edits, stale digests and obsolete resources before refresh. |
| `incomplete` | Missing files or unfinished delivery. Inspect setup completion. |
| `unsafe` | A path, owner, permission, inventory or read failed validation. Inspect the reported location privately. |
| `personal` | The entrypoint lacks the managed marker. Preserve it. |

Per-skill `provenance` includes bundle and comparison hashes when measurable.
A missing hash or null revision remains unknown. The manifest cannot recover
a loaded session revision from a file comparison.

## Instruction footprint

`instruction_footprint` separates `entrypoint` from `references` at skill,
catalog and overall levels. Each group records `measured_files`, `utf8_bytes`
and `code_points` without newline or Unicode normalization. Only known
Markdown under `references/` counts, including nested files and `.MD`.
Scripts, assets, inventories, text contents and individual reference paths
stay out of the report.

- **Complete** means the files were measurable, even for a different revision.
  A known empty group has zero bytes.
- **Incomplete** includes missing files, invalid UTF-8 or obsolete recorded
  references outside the source comparison. Totals include measured files only.
- **Unmeasured** applies to unsafe or personal bundles, empty catalogs and
  references without an entrypoint. Unknown sizes are null. An absent optional
  catalog does not invalidate the overall total. Copies in two catalogs count twice.

For actual context use, compare fresh sessions with identical prompts, project,
provider and settings. Record the advertised skills, files opened and input
tokens when available. Compare outcomes before interpreting usage. For source
sizes before installation use the [offline check](agent-skill-maintenance.md#checks).
