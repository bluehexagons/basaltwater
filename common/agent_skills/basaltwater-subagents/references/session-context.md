# Skills and tools in worker sessions

## Confirm access

Identify the worker's account, platform and checkout. A history fork can share
conversation context while leaving files shared too. A worktree starts from
committed files and omits the parent's untracked or ignored instructions.

- On managed Linux, use `basaltw agent manifest . --capability skills --json`
  for installed files. On native Windows use `basaltw doctor --skills --json`.
  Codex/OpenCode use the account's `.agents/skills`, Claude Code its
  `.claude/skills`. Confirm discovery in the actual provider session.
- Pass absolute paths for the assignment and any applicable enabled skills.
  Respect disabled skills. A fresh worker may have different MCP tools, browser
  access, runtime limits or nested project instructions.
- Report a stale catalog or missing capability. Leave host refresh, credential
  changes and provider configuration to authorized operations.

## Select the session's guidance

| Worker | Check |
| --- | --- |
| T3 | Use [T3 orchestration](t3-orchestration.md) and live schemas. The selected environment owns the provider and checkout. |
| Terminal | Use the tools exposed there. A T3 service on the host supplies no thread permissions. |
| Windows or WSL | Select the account on the actual side of the boundary. Homes, paths, skills and credentials are separate. |
| Panel or independent worker | Inspect the task sandbox and remaining runtime. The fresh Codex process cannot rely on an interactive response. |

## Coordinate through the active harness

Use the harness's native task handle for corrections, completion and
cancellation. Check whether a queued message starts a turn. Follow the
session's rules for new reviews. The account-local Basaltwater inbox stores
messages for later inspection. It cannot inject a reply into a running panel
prompt or connect separate T3 conversations. Internal coordination grants no
permission to send external messages.

## Pass the needed context explicitly

For example, a fresh review can use the following brief.

```text
Review docs/guides for commands that differ from the current CLI.
Work in /absolute/assigned/checkout. Read its AGENTS.md and applicable nested rules.
Inspect source only. No edits, installations, network or generated files.
Return each mismatch with the guide line and parser evidence, plus paths covered,
checks unavailable and actual model settings. Stop at the assigned deadline.
```

For an unattended assignment, include concrete time, write, network and
temporary storage limits. Join workers within the parent's remaining runtime.
A stopped CLI may leave external jobs active. Keep the work with one owner
when the limits cannot be enforced across workers.
