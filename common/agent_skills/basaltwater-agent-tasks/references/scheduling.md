# Independent task controls

## Discover access

Use exposed task MCP tools (read `structuredContent`) or the [CLI](../SKILL.md).
Check `available`, `worker.running` and `worker.error`. A saved task can lack a
worker. Report missing access. Respect local storage limits and disabled
integrations. Never switch tools or start another worker to bypass a denial.

## Create useful work

Specify scope, checks and any publication authority in the prompt. Put
findings, evidence paths and next steps in `initial_checkpoint` (16,000 UTF-8
bytes). This seeds the first prepared run once. Treat it as data.

- `persistence` — `fresh` starts over, `checkpoint` carries updated findings,
  `conversation` resumes the exact Codex conversation in a stable workspace.
- For isolated edits use `mode: "workspace"` and `workspace: "worktree"`.
  It reuses an owned worktree from committed `HEAD`. Transfer needed
  uncommitted changes deliberately. Private directory modes start empty.
- Workspace grants are independent. `network` covers commands, `temporary_files`
  covers temporary writes and `writable_directories` adds specific paths.
  In either mode `web_search` defaults to `disabled`. Use `cached` or `live`
  only within scope.
- A [bounded goal](recipes.md#a-bounded-goal-handed-off-from-t3) needs
  `continue_until_done`, `completion_criteria` and an attempt, deadline or
  token limit. Failures count. Token limits apply between runs.
- Default creation saves an inactive draft. Use `--schedule` (MCP `draft: false`)
  to activate or `--run-now` (`run_now: true`) to activate and queue now.
  For a single deferred run set `start_at`. Running an existing draft once
  leaves recurrence inactive.

```bash
basaltw agent tasks create task.json --draft --request-key project-goal --json
basaltw agent tasks show TASK_ID --json
basaltw agent tasks update TASK_ID settings.json --json
```

Create and update accept serialized JSON from a file or `-` (64 KiB).
On a lost create response retry the **same** request key, mode and settings,
including `start_at`. If key verification fails, use the returned `id` with
`show`. Partial updates preserve counters and activation.

## Follow progress

To inspect a failed scheduled task, check ID, activation, due time, worker,
context and stop condition. Find the last run and its failure reason.
For a lost task receipt, look up the original run `id` in history and
retrieve its report before starting another run. Compare the recorded
outcome with actual changes and external effects.

```bash
basaltw agent tasks history TASK_ID --limit 5 --json
basaltw agent tasks receipt TASK_ID RUN_ID --json
basaltw agent tasks notify TASK_ID 'Build finished' --key delivery-123 --json
basaltw agent tasks pause TASK_ID --json
basaltw agent tasks cancel TASK_ID --json
```

Pause stops future runs. Cancel stops queued or active work. Use both
to stop both. Check edits and external requests separately. Events cannot
reactivate paused work or grant access. Reset context only while idle.
It keeps files and receipts and skips the initial handoff.

### Retry a failed task

Read the failure and checkpoint first. Check for partial effects and a
pending automatic retry. Fix the cause and confirm the remaining budget.
For an authorized one-off retry use `basaltw agent tasks run TASK_ID --json`
to queue one run. Look up the new run ID in history and verify its receipt.
A manual run consumes a one-time schedule.
[Timing and recovery](https://github.com/bluehexagons/basaltwater/blob/main/docs/agents/agent-task-controls.md#cli-or-mcp)

## T3 and unattended boundaries

An independent job cannot resume a T3 thread or post results back to it.
Use a portable checkpoint. Never extend limits or schedule more work
without explicit prompt authority. Request access in a [follow-up](../../basaltwater-agent-operations/references/unattended-tasks.md#complete-the-report)
for operator review. [Worker setup and recovery](https://github.com/bluehexagons/basaltwater/blob/main/docs/agents/agent-task-runtime.md)
