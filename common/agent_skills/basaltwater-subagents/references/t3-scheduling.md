# T3 schedule migration and recovery

Use the active T3 instructions and tool schemas for native scheduling,
webhooks, goals, and PR watches. Use Basaltwater tasks for independent Codex
jobs with lifetime attempt, deadline, or token limits and execution receipts.
A Basaltwater job has its own context, permissions, and tools. Give each job
one owner. Claude's own `/loop` and cron jobs live in its process and end with
it, so use a T3 schedule for work that must survive a restart. T3 0.1.18 lists
those jobs as background work, and **Stop** ends them. See the [T3 scheduler contract](https://github.com/pingdotgg/t3code/blob/v0.1.10/packages/contracts/src/scheduledTask.ts)
and [project settings](https://github.com/pingdotgg/t3code/blob/v0.1.10/docs/user/project-settings.md)
for native controls.

## Verify time, context, and workspace

Recurring fixed-time schedules use the target environment's timezone. In
the client, **Once** uses the local timezone. Confirm the intended instant
with an explicit UTC offset when calling tools. Manual dispatch can leave a
one-time schedule pending, and an interrupted fixed-time slot can recover.
Inspect history, active work and the next run before retrying, pausing or
removing a task. Fresh-session tasks wait for the previous run's background work.
[Scheduled tasks](https://github.com/pingdotgg/t3code/blob/v0.1.17/docs/user/project-settings.md#scheduled-tasks-and-webhooks)

On 0.1.16, a timed task can have a **Gate script**. Inspect it on the
owning server before changing a schedule. It runs a shell command before
dispatch with a 60-second timeout. Only exit zero lets the timed run proceed.
**Run now** and webhooks bypass this check, so a manual run can do work
that the timer would skip. Keep the check free of side effects. Verify the
working directory inside it, since a missing bound worktree can cause a
retry in the project root.
[Scheduler implementation](https://github.com/pingdotgg/t3code/blob/v0.1.16/apps/server/src/scheduledTasks/ScheduledTaskService.ts#L1125-L1275)

A bound schedule follows the thread's provider, model, options, and modes at
dispatch. Review the schedule when those settings change. For unbound jobs,
inspect the saved workspace and provider settings in T3's task settings if
the tool summary omits them. Default worktrees use the repository's default
branch. Verify the workspace before relying on unpublished changes or
isolated writes.

Fresh-session runs need a self-contained prompt and durable checkpoint. On
T3 0.1.10, moving an already-bound task to a new retained fresh-session thread
requires two saves. Pause it, unbind it, and then enable fresh sessions.
Verify each save and the destination workspace before restoring the intended
enabled state. A prompt or cadence edit normally preserves the current
workspace. Inspect binding changes separately.

## Migrate an independent job

Identify the scheduler, job ID, trigger and next due time, active run,
required limits, and retained state. If the replacement supports the job's
requirements, pause the source and resolve any active work before enabling the
destination. Preserve the old run history and carry forward a bounded
checkpoint, so the first trigger can resume without duplicating prior effects.
A scheduling request alone does not authorize an immediate run.

## Webhooks and private secrets

Get signing secrets through the active private secret flow. Give the webhook
only the needed event fields, filters, and replay handling. Treat event
values as input data. Inspect T3's **Deliveries** before retrying downstream
work. A webhook URL can trigger work, so share it privately with the workflow
owner. Public callback reachability and offline delivery storage depend on
the owner's Connect settings. Retiring the schedule and removing the external
hook are separate operations.

For request and binding details, see the [MCP contract](https://github.com/pingdotgg/t3code/blob/v0.1.10/packages/contracts/src/orchestratorMcp.ts)
and [workspace preservation](https://github.com/pingdotgg/t3code/blob/v0.1.10/apps/server/src/mcp/OrchestratorMcpService.ts).

## Durable workflows

Enable Workflows under **Settings → Labs** on the environment
that owns the run. Use a scheduled task for a single prompt on a timer or
webhook. Use a workflow for authorized multi-step T3 work with saved results,
triggers, and explicit human decision points. Use the active instructions
for tool access and authorization. The run and its journal stay on the
starting server, including when an agent step targets a linked environment.

Keep workflow definitions and credentials private. Review the selected
provider, permissions, workspace and trigger before enabling a workflow.
Keep versions used by unfinished runs, reuse the idempotency key when retrying
the same start, and inspect the run and its open question before repeating a
signal. Completed step results survive restarts. Make external writes
retry-safe and verify uncertain effects before resuming an interrupted step.
Basaltwater's independent jobs continue to provide lifetime budgets and
receipts for host-owned work.

Give a run a subject with `subject(...)` or pass `{ subject }` from another
workflow. Open the item's workflow list or use
`t3 workflow list --subject URL_OR_THREAD_ID` on the owning environment. Results
can include runs that opened or touched the item. Confirm the run ID and
subject before signalling, resuming or cancelling it. Keep the start key
for retry deduplication.

Set `concurrency` to cap whole runs of one workflow across versions. Use
`within("pool-name", { limit: N }, ...)` to cap a section that shares a local
resource with other workflows. Use a consistent limit per pool name on that
server. A queued run is waiting for capacity. Inspect the pool and its
holders before retrying, including any run holding a place during a human
wait. Resume reacquires held places before execution continues. Keep pool
names distinct from capped workflow names, and release a place before
invoking a child that needs the same pool. Avoid nesting `within` calls
for the same pool.
[T3 Workflows](https://github.com/pingdotgg/t3code/blob/v0.1.17/docs/user/workflows.md)
· [Version-matched workflow authoring skill](https://github.com/pingdotgg/t3code/blob/v0.1.17/skills/t3-workflows/SKILL.md)

For planned maintenance, inspect executing steps separately from queued runs
and open human questions. Use a bounded hold for external work that outlives
the step that started it.
[Basaltwater maintenance holds](https://github.com/bluehexagons/basaltwater/blob/main/docs/operations/maintenance-holds.md#agent-maintenance-holds)
