# Create and control work

Choose the [scheduler, context and workspace](agent-task-ownership.md) first.
Use the task account. Check worker availability even if the panel loads.

## CLI or MCP

Start with a [tested JSON example](../../common/agent_skills/basaltwater-agent-tasks/references/recipes.md).
CLI accepts settings from a file or `-` on stdin (64 KiB). MCP takes `task`
with activation and request key alongside. Serialize prompts. Duplicate
keys, nonfinite numbers and excessive nesting fail.

```bash
basaltw agent tasks capabilities --json
basaltw agent tasks create task.json --draft --request-key project-checks --json
basaltw agent tasks show TASK_ID --json
```

- **Draft** is the default. `run TASK_ID` runs once without activating
  recurrence. `--run-now` queues immediately and activates repeats.
  `--schedule` activates at `start_at` or after the first interval.
- **Timing** — a deferred one-off needs `start_at` (Unix seconds or ISO with
  timezone). Overdue starts catch up once. A manual run consumes a one-time
  schedule. To reschedule a finished one-off set a future time and resume.
  Repeats follow elapsed intervals from first run. A Once goal uses its
  continuation interval. Event triggers omit `start_at`.
- **Uncertain response** — retry the same creation mode, key and settings.
  The key lasts for the saved task's lifetime in this account. If the
  original digest is missing, inspect the returned `id` with `show`.
- **Update** — `update TASK_ID JSON_FILE` changes supplied fields, preserving
  activation and usage. A persistence change marks a context reset for next
  preparation. Failed writes preserve the checkpoint.

## Access and host checks

| Setting | Effect |
| --- | --- |
| `mode: "inspect"` | Read only. Existing directory, including home. |
| `mode: "workspace"` | Write in the selected workspace. `network` enables command networking. `temporary_files` allows temporary writes. Both default off. |
| `web_search` | Independent of command network in either mode. Default `disabled`. Other options are `cached` and `live`. |
| `writable_directories` | Up to eight extra existing account-owned paths in workspace mode, reapplied on resume. Excludes home-wide grants, shared writable paths, symlinks and private stores. |
| `operator_requirements` | Up to eight prerequisite lines. Resolve before launch. Saving a draft keeps them. **Approve once** records confirmation of the displayed follow-up checklist and clears those blockers. |

For writes in an existing directory choose a specific project. Avoid home
or any overlap with `.ssh`, `.codex`, `.agents`, `.config` or
`.local/state/basaltwater`, including ancestors. Creation, update and
prelaunch enforce this. Older unsafe tasks remain listed but fail before
preparation. Correct an unbound draft with CLI or MCP. For a bound task
create a safe replacement and pause the original. Managed private directories
can use home as source. Fixed storage operations target home without Codex.

- **Service review** uses a fresh `run-directory` with command network for
  loopback and service sockets, no temporary grants. Keep diagnostics
  read-only. Run `agent doctor` for relevant capabilities. Missing access
  leaves service state unknown. Node probes need no temp access or downloads.
- **Storage review** uses inspection and `storage_operation: "review"` for
  [host evidence](storage-cleanup.md) before model launch. Cancellation
  between collection and launch retains evidence and skips the provider.
- **Repair** needs exact targets, changes, verification and rollback.
  Follow [privilege approvals](privilege-approvals.md) for root actions.

The runner selects read-only or a fresh Codex workspace profile with matching
legacy settings. Named-profile allowlists can block launch. It sets account
`HOME`, `CODEX_HOME`, runtime directory, D-Bus address and `SYSTEMCTL_FORCE_BUS=1`
in provider and shell overrides. Standard D-Bus avoids private manager PID
checks across namespaces. Preserve administrator policy and shell filters.

## Receipts and recovery

```bash
basaltw agent tasks list --history-limit 5 --json
basaltw agent tasks history TASK_ID --limit 40 --json
basaltw agent tasks receipt TASK_ID RUN_ID --json
```

Read `schema_version`, `ok` and failure `issue`. Lists omit prompts, wake
payloads and output by default. Use `--full` for detail or `--history-limit 0`
for tasks alone. On `output_truncated` follow history IDs to the receipt for
settings, checkpoint, output and evidence. Keep log paths private.

- `pause` prevents future runs. `cancel` stops queued or running work.
  Check effects before `resume`. [Controls](../../common/agent_skills/basaltwater-agent-tasks/references/scheduling.md#follow-progress)
- `reset-context` clears an idle checkpoint and session binding. Files,
  source binding and evidence remain. Changing an established conversation
  or managed workspace's source or workspace needs a new task.
- `delete` removes the control. Retain the ID for receipts and history.
  Account-owned context and files remain. Missing receipts fail without
  creating storage or starting work.

## Agents panel

Dashboard summaries read saved state. Open **Tasks** for follow-ups and
**Run history** (`/agents?view=history`) for receipts. Finished one-offs
move to **Completed one-time tasks** unless pinned. At capacity the oldest
eligible finished, unpinned one-off can lose its control. Drafts, active
work, goals and schedules are retained.

Templates open forms. **Host maintenance review** and ordinary templates
default to Once. **Daily maintenance checks** prepares recurrence.
Saved tasks and **Reuse run settings** keep old permissions. For restricted
checks follow the panel's current template link, review and submit a new
task and pause the old schedule. Copying settings never transfers a session.
