# Review and recheck fixes

## Choose a budget

Use one reviewer for a focused change. Agree on a round cap before
repeating work (two rounds usually allow a review and a recheck).
Honor the user's time, cost and provider constraints. For an authorized
panel, use independent briefs on the same revision. Split perspectives
such as recovery, compatibility and user behavior. Check the
[live model choices](../../basaltwater-subagents/references/model-selection.md)
and repository preferences. Report unavailable choices. Avoid silent substitutions.

## Brief each reviewer

Give the goal, base and head IDs, diff scope, known constraints, checks
already run and remaining budget. Ask for read-only evidence. Include
uncommitted files in the supplied patch when a separate checkout would
miss them. In T3 use a fresh reviewer per round by default, with the
original brief, prior findings, objections and latest diff.
[Worker context](../../basaltwater-subagents/references/session-context.md)

## Resolve findings by evidence

Keep IDs across rounds. For example, **R1 · blocker · queue.py:42** —
retry after a lost acknowledgement enqueues twice. Reproduce with a
dropped response, verify the stored job count and check an independent
submission. Record severity, evidence and disposition for each finding.

Check the source yourself, consolidate duplicates and resolve disagreements
with a counterexample or targeted test. Wait for concurrent reviews before
editing. For authorized fixes, change only the necessary paths. Separate
proof run now from regression tests worth keeping under project policy.
Recheck the original symptom, nearby behavior and diff size.

Record the reviewed head, scope, tests, remaining IDs and verdict
(approve, changes needed or incomplete). A changed head needs a fresh
assessment. At the cap report unresolved risks and stop. A local verdict
never submits a forge review.
