# Current checkpoints and handoffs

Use one small current checkpoint for a task. Replace its current state as work
progresses. Include the owner, revision, unresolved state and next action. Link
the canonical evidence when an earlier observation affects that action. Use
Git revisions to recover older tracked instructions, decisions or handoffs.
See [local project memory](agent-memory.md) for private,
revision-checked notes shared across Git worktrees. Other platforms can keep the
same format in their task tracker or an external private file. No new service or
fixed repository directory is required.

Keep operational checkpoints, exact evidence paths, endpoints and job handles
in private tracking or local state outside Git. For tracked handoff summaries,
use repository-relative paths and sanitized results; omit personal infrastructure
and raw diagnostics. See [documentation privacy](project-standards.md#documentation-and-private-operational-state).

Copy the [checkpoint template](templates/checkpoint.md), then choose a handoff:

| Template | Use |
| --- | --- |
| [Implementation](templates/implementation-handoff.md) | Deliver changes, commands and remaining work |
| [Visual review](templates/visual-review.md) | Evaluate captures and assets against named requirements |
| [Hardware acceptance](templates/hardware-acceptance.md) | Record actual platform/GPU/display/input observations |

Keep observed results, proposed work and unverified checks separate. Record the
tested commit and dirty state explicitly; a current checkout revision is not
necessarily the revision that passed. Include exact evidence paths and job
handles, not entire logs. Recheck live task state on resumption; historical PIDs
are not authority to signal a process. Follow [workflow routes](../workstations/workflows.md)
for commands and [project standards](project-standards.md) for ownership.

Before handoff, record active or uncertain commands even when no application
window appeared. Include task ID/unit or provider job handle, last observed
state/time, owner, log path and the owning tool's status/cleanup command. State
`none` only after checking. A lost acknowledgment or client timeout does not
establish that a mutation failed or a process stopped.

## Close out one-off operations

Use a project-owned tool for recurring operations. Remove a completed one-off
script from active instructions and cite the applied revision and outcome when
they matter to follow-up. If the script must remain executable, document its
purpose and current replacement, and enforce input and revision checks in the
tool. Recheck those prerequisites before any authorized replay.
