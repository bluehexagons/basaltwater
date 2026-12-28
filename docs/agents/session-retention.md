# Agent session retention

Use this guide when old agent sessions, logs, or captured media are taking
space. Session data can be both private and the only record of unfinished work;
start with bounded metadata and app-owned inventories.

## Find candidates

Start with the metadata-only host inventory:

```bash
basaltw agent storage inspect --json
basaltw agent storage inspect --path /absolute/path/to/one/relevant/directory --json
```

Use allocated and apparent bytes, age, owner UID, file counts, and largest
children to choose a small set of candidates. These are estimates: age does not
prove disuse, allocated bytes do not equal reclaimable space, and overlapping
parent/child totals must not be added. Report measured metadata when useful,
without inspecting private session database contents. Codex session history may
appear in `~/.codex/thread_history_1.sqlite`; T3 state may use
`~/.t3/userdata/statev2.sqlite` or `state.sqlite`, with SQLite WAL/SHM files.
Treat these as owner-app state, not files to edit or manually remove.

The guarded release and numbered T3 rotation retention in `lib/agent/storage.py`
are already wired into maintenance. They are bounded retention mechanisms,
not a general session-purge interface. `basaltw agent storage inspect` reports
candidates; it does not delete them.

## Classify with the owner app

For each selected candidate, use the owning app's session/task inventory to
check its age, status, owner, and available archive or resume controls. Confirm
whether it is active, scheduled, shared, or a dependency of work that may
resume. A filename or old timestamp alone is not a retention decision.

For Basaltwater tasks, distinguish context modes before proposing cleanup:

- `fresh` starts a new conversation each run; retained session history does
  not make this task resume them automatically.
- `checkpoint` starts a new conversation from saved findings and next steps.
- `conversation` resumes the exact recorded Codex session and retains its
  session binding.
- `reset-context` clears the checkpoint and session binding while retaining
  workspaces and receipts. Deleting a task removes its saved control but keeps
  its context, evidence, and files.

See [persistent agent tasks](agent-tasks.md#choose-context-and-workspace-persistence)
for task lifecycle details. Do not treat reset or task deletion as a disk
cleanup operation.

T3's exposed session tools support archive, unarchive, and settle. They do not
provide a delete operation or promise that archiving reclaims disk space. UI
archive changes discoverability/status; a move within the same filesystem
usually only changes a directory entry. Neither demonstrates freed bytes.
Report an unavailable owner-app removal operation as feedback instead of
substituting raw filesystem deletion, SQLite edits, or internal helpers.

T3 0.1.18 can shrink its own history. **Settings → Labs → Delete old tool calls**
is off by default. Once the database passes 1 GiB it permanently deletes tool
calls, their output and reasoning from subagents idle for 2 days and other
threads idle for 30. Messages, answers and failed steps stay. Turn it on only
when nobody needs that output as evidence, and export what must be kept first.
[T3 history cleanup](https://github.com/pingdotgg/t3code/blob/v0.1.18/docs/user/background-service.md)

### Inactive Codex sessions owned by T3

Join exact native Codex UUIDs to T3 provider bindings before classifying a
batch. Use the installed app's indexed metadata and current T3 owner status.
Measure inactivity from the latest actual turn, message, or native session
write. Settlement supports that assessment. A cleanup decision can use a
verified idle window without a manual retirement step for each thread.

Preserve sessions with active or pending work, pins, schedule bindings, or
work that still relies on their native context. For an idle thread's current
native binding, verify that its T3 conversation is readable and identify a
supported way to resume from the saved context. T3 may require a portable
restart or provider switch when a saved Codex binding fails. Keep sessions
whose necessary context cannot be reconstructed. Leave T3 threads,
worktrees, and durable artifacts under their existing lifecycle controls.

Check both T3 lineage and Codex dependencies. T3's `t3_thread_transfer`
status shows the context transfer and its target. Verify whether an
unfinished transfer has a surviving destination or run. A stale transfer
with a missing destination can be recorded for review without starting
a replacement turn. In Codex, distinguish independent fork history from
shared history and native spawned children. Shared history can block
deletion. Deleting a parent can also delete spawned children. Review the
entire affected group for activity and include any children in the exact
batch approval before deleting a parent.

Record the exact native UUIDs, observed inactivity, retained context, and
estimated bytes in a private batch plan. Obtain approval for the batch
or use an approved retention policy. Recheck activity, identity and
dependencies before removal. On versions that advertise `codex delete`,
use that native deletion control, then verify the saved files were removed
and the T3 conversation is still readable. Deleting native history
removes exact provider resume for that UUID. A portable continuation uses a
bounded portion of the saved conversation.
[Codex deletion checks](https://github.com/openai/codex/blob/rust-v0.180.0/codex-rs/thread-store/src/local/delete_thread.rs) · [T3 portable handoffs](https://github.com/pingdotgg/t3code/blob/v0.1.17/docs/user/portable-handoffs.md)

The opt-in [weekly workstation task](../workstations/cachyos-development-archive-task.md#idle-native-codex-sessions)
uses `scripts/cleanup_codex_sessions.py` for local T3-owned Codex history
with seven full days of inactivity. It groups native and T3 dependencies,
preserves groups with changing or unverified members, and invokes Codex on each
approved group in dependency order. The helper reads indexed state and
rollout headers only. The private journal records attempts and outcomes, and
the next application reconciles interrupted calls. An incompatible deletion
command or state schema defers native cleanup and leaves evidence cleanup available.

For an approved longer window, create a private plan with
`python3 -I scripts/cleanup_codex_sessions.py --retention-days 30 --plan PLAN`.
Applying `PLAN` uses the inactivity window saved in that plan and rechecks the
same session groups. The seven-day default continues to apply to plans that
omit the window.

### Other owner apps

Claude Code keeps transcripts, subagent logs and spilled tool output under
`~/.claude/projects`, and checkpoint snapshots under `~/.claude/file-history`.
At startup it deletes those older than `cleanupPeriodDays` (30 by default) and
keeps each project's `memory/` directory. To keep less, lower
`cleanupPeriodDays` in `~/.claude/settings.json`. To remove one project's
state, preview with `claude purge /absolute/project --dry-run`, then run it
without `--dry-run` after approval. Purge also removes that project's auto
memory and prompt history.

Antigravity CLI stores standalone conversations, artifacts, cache, logs, crash
dumps, and `conversation_summaries.db` (plus any `-wal`/`-shm` sidecars) under
`~/.gemini/antigravity-cli/`. T3 Code keeps a separate `GEMINI_HOME` per
Antigravity instance under `~/.t3/userdata/providers/antigravity/` (alongside
any legacy `~/.t3/userdata/antigravity-tmp/` directories and the shared
managed runtime under `~/.t3/tools/antigravity-acp/`). Use Antigravity's own
conversation commands instead of deleting or editing database files directly:

- `agy conversations list` (read-only; add `--sort age` or `--limit 0`)
- `agy conversations clean --older-than 30d --dry-run` (requires a filter such
  as `--older-than`, `--keep-recent`, or `--min-size`, or explicit IDs; skips
  active subtrees and keeps `brain/` artifacts intact)
- `agy conversations compact --dry-run` (shrinks idle databases `>= 10 MB`
  older than 10 minutes while saving restorable originals in
  `conversations_precompact/`; remove verified backups later with
  `--delete-backups`)

These `agy conversations` commands manage the standalone CLI directory under
`~/.gemini/antigravity-cli/`; T3 Code stores per-instance ACP histories under
`~/.t3/userdata/providers/antigravity/<id>/antigravity-acp/`, so manage T3
threads and sign-outs in T3 Code (keeping credentials private). To remove T3's
shared managed runtime, disable Antigravity instances and use **Remove
downloaded runtime** in T3 Code provider settings.

## Preserve useful context and evidence

When needed context is missing from durable records, export or checkpoint
the selected findings and record a short handoff with the project,
session/task identifier, relevant dates, artifact paths, pending work, and
next action. Keep the context needed to resume or reconstruct the work and
retain the source receipt or other provenance where available.

Treat screenshots and videos as timeline evidence. Preserve interesting
captures with their project and session/task reference, capture date, nearby
event or checkpoint, and original path. Put selected captures in an owned
archive with a small index so later reviewers can place them on the timeline.
Keep original media when it is the evidence; do not replace it with an
unattributed thumbnail or summary. Avoid copying unrelated private material.

## Approve and act

Prepare a short proposal with the exact owner-app item, observed metadata,
active/resume check, export or handoff path, retention period, expected effect,
and verification. Obtain explicit retention approval before removal. Remove
only through a verified, supported control in the owning application. If that
application exposes no removal operation, stop at archive/handoff and report
that supported deletion is unavailable. Never use `rm`, truncate files, edit
SQLite databases, or invoke internal retention helpers as a cleanup API.

After approved removal, recheck free space on the affected filesystem. Report
the measured before/after free space separately from item sizes; archive status
and same-filesystem moves do not establish reclaimed capacity.

## Project cleanup metadata

Inspect optional project cleanup metadata with:

```bash
basaltw agent storage project /absolute/repo --json
```

It reads `/absolute/repo/.basaltwater/cleanup.json` (or a custom path selected
by `--policy relative/path.json`) and describes configured
cleanup scripts as preview/apply argv, plus any agent archive instructions.
It is an inventory and proposal aid: it never executes those commands. Review
the target, preview, active-use checks, retention choice, and expected effect;
execution remains a separate explicitly approved action. Do not infer that a
configured apply command is safe merely because the inventory can display it.

Honor existing project layouts and cleanup systems first. For projects without
one, the inspector suggests a standard layout separating generated output,
review captures and curated archives; it creates nothing. See
[project cleanup conventions](project-cleanup.md) for that fallback and the
archive provenance workflow.

See [storage cleanup reviews](storage-cleanup.md) for bounded filesystem
inventory and follow-up review guidance.
