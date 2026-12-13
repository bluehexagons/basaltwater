# Choose the task owner and persistence

## Choose the scheduling owner

| Need | Owner |
| --- | --- |
| A T3 conversation, provider or webhook | [Native T3 scheduling](../../common/agent_skills/basaltwater-subagents/references/t3-scheduling.md) under the active session's rules. Verify environment, timezone, branch and inherited settings. Use the PR watcher for requested PR monitoring. |
| Independent Codex runs, lifetime goal limits or receipts | [Basaltwater controls](agent-task-controls.md) through the panel, CLI or task MCP as the task account. These share local state. |
| Approved host cache operation | [Fixed host executor](storage-cleanup-evidence.md#host-evidence-and-approved-cache-operations) without a model |

Use one scheduler and its controls. Authorize the cadence as well as the
action. [Attention alerts](../../common/agent_skills/basaltwater-t3code/references/operations.md#attention-alerts)
do not wake tasks. T3 thread tools, browser state and replies stay in T3.
[Hand off findings](agent-task-handoffs.md#hand-off-current-work-from-t3-or-a-terminal-agent)
explicitly.

## Choose context and workspace persistence

Select these independently for a Basaltwater task.

| `persistence` | Next run |
| --- | --- |
| `fresh` | Start over from the prompt (ordinary default). Retaining history alone never resumes it. |
| `checkpoint` | Start fresh with the latest findings (CLI goal default). |
| `conversation` | Resume the exact retained session with current scope. A missing session fails. Requires a stable workspace. |

| `workspace` | Execution directory |
| --- | --- |
| `existing` | Selected source directory (default) |
| `worktree` | Reuse an owned worktree from committed `HEAD`, without fetching or copying pending changes |
| `directory` | Reuse an initially empty private directory |
| `run-directory` | New empty directory each run. Incompatible with `conversation`. |

Provisioning needs workspace mode. The prompt receives source and execution
paths. Replaced sources, missing managed directories and failed ownership
checks stop work for review. [Worktree cleanup](../../common/agent_skills/basaltwater-subagents/references/lifecycle.md)
is separate.

Current editing templates stop for unrelated changes in shared checkouts.
In a persistent task worktree compare unfinished edits with the checkpoint
before continuing. Older saved prompts keep their own instructions.
