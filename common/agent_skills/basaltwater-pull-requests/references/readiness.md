# Check merge readiness

For a stop-before-merge request, check auto-merge and merge queue enrollment
at the start and before each push. If either can land the change automatically,
pause publication until the risk is resolved with authority. Keep the PR open.
If the user raises a blocker, suspend landing, report the risk and use draft
status when authorized. Check whether draft status prevents required reviews.

## What is blocking this PR?

Separate failed checks, pending work, missing permissions and decisions
that need a maintainer. Link each blocker to the relevant run, review or
rule. For an inspection request, report the next safe action and stop.

1. Verify current base and head on the forge. Compare base ancestry even
   after a quiet watch. A clean textual merge can still be behind or obsolete.
   [Assess base changes](refresh.md) before updating.
2. Confirm the PR is open, eligible for review and free of conflicts.
   Check applicable rulesets, branch protection, required checks, approvals,
   required bot results and review threads. Verify results belong to the
   current head. Treat missing, stale or truncated evidence as unknown.
3. Report URL, verified head, test evidence and remaining decisions. Distinguish
   passing CI from permission to merge. For a separately authorized merge,
   recheck the head and base immediately before acting, use the forge's
   expected-head guard and normal policy, then verify the result. Never bypass
   protection. Queue admission still needs confirmation of the merge.

For a workflow that must retain an approval hold across sessions see
[durable T3 workflows](../../basaltwater-subagents/references/t3-scheduling.md#durable-workflows).
