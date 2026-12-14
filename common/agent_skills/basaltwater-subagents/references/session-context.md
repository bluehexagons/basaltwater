# Worker sessions

## Confirm access

Check the actual worker account, platform, checkout and enabled tools.
A history fork can share files. A worktree omits uncommitted instructions.
An unattended worker may have no interactive help.

- Managed Linux — `basaltw agent manifest . --capability skills --json`
- Native Windows — `basaltw doctor --skills --json`. WSL has its own home.
- Codex and OpenCode use `.agents/skills`, Claude Code uses `.claude/skills`
  and Antigravity uses `.gemini/config/skills` under the provider account.
  Confirm discovery in the session. Respect disabled skills. Give absolute
  paths to enabled skills. Report missing access or stale files.

## Choose guidance depth

Pass `selection.guidance` when set. Keep scope, permissions, checks and
stop conditions the same at either depth.

- **Brief** — state the outcome, available evidence and acceptance checks.
- **Guided** — add one example or failure branch for a specific gap.
  Link the relevant section of `references/guided.md` when available.

Either depth can open a needed procedure. Check what the worker read.

## Pass the needed context explicitly

```text
Review /absolute/checkout/docs/guides against the CLI parser in that checkout.
Read applicable project instructions. Source inspection only. No writes or network.
Return each mismatch with guide and parser locations, areas covered and gaps.
Stop in ten minutes.
```

For a guided review, add a check such as “Follow one nested command through
its subparser. Confirm the required flags and the position of global options.”

## Coordinate through the active harness

Use its task handle for corrections, cancellation and completion. Check
whether a message starts a turn. The local inbox provides no live prompt
delivery. Use [T3 orchestration](t3-orchestration.md) only where available.
Respect the parent's runtime and storage limits. Reconcile surviving jobs
before retrying or handing off.
