# Pull request, review and catch-up skills

[All four catalogs](../agents/agent-skill-catalog.md) now include
[pull requests](../../common/agent_skills/basaltwater-pull-requests/SKILL.md),
[code review](../../common/agent_skills/basaltwater-code-review/SKILL.md) and
[catch-up](../../common/agent_skills/basaltwater-catch-up/SKILL.md).
The six universal skills include interface metadata and support implicit
selection. [Maintenance and validation](../agents/agent-skill-maintenance.md)

[Theo’s tstack](https://github.com/t3dotgg/tstack/tree/b4260d887cf22bd26617cdf86847138577d46414/skills)
informed the separation of authoring, watching, reviewing and resuming work.
Basaltwater groups related procedures under task descriptions, uses the live
model catalog and leaves merge, publication and cleanup authority with the
user. Repository preferences belong outside managed bundles.

## Standalone GitHub watcher

Bundle a standalone Python 3.11+ stdlib script, `scripts/pr_watch.py`, using
read-only bounded `gh` calls for GitHub and GitHub Enterprise Server. Its
interfaces follow the [tool contract](../agents/contributing/tool-interface-contracts.md).

| Command | Behavior |
| --- | --- |
| `watch` | Wait with a deadline and one writer lock. Emit real events in text or JSONL and a terminal result. Exit 0 on milestone/merge, 1 on failure or required action, 2 on invalid input or lock conflict, 124 on deadline, and 130 on interruption. |
| `snapshot` | Return one JSON object. Read-only by default. Explicit state advancement acquires the writer lock. |
| `gate` | Read-only condition check for automation. Exit 0 only when the selected condition holds, 1 when it fails or is unavailable, and 2 on invalid input. |

Use a private atomic state directory keyed by forge, repository and PR. A
missing or stale record cannot fabricate new events. Validate inputs before
creating state. Clamp subprocess time, output and pagination. Strip control
characters from displayed excerpts and keep authentication material private.

Merge readiness requires stable results on the current head, applicable
ruleset and branch-protection checks, known required bot outcomes,
resolved reviews, current base and an eligible draft state. Treat unavailable
or truncated observations as unknown; don't infer cleared review threads from
REST. Use both check runs and legacy statuses in REST fallback. Track author
and viewer separately so a takeover still sees the author's replies.

## Delivery and acceptance

1. Add the watcher and its tool inventory entry. Test each command with
   mocked `gh`, state immutability for gates, duplicate writers on Linux and
   Windows, push stability, rate limits, REST/GraphQL coverage, missing checks,
   truncation, base divergence and action-required outcomes.
2. Exercise fresh setup and upgrade, collision refusal, installed resource
   modes and fresh provider skill discovery. Trial conceptual drift requiring
   rework, constrained review of a real defect, and handoff to a teammate
   without closing shared issues. Verify one disposable PR with native
   watcher modes and a side-effect-free T3 schedule gate.
