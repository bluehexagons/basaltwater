---
name: basaltwater-code-review
description: Review a change for defects and regressions, triage review findings or recheck a fix against a specific diff.
metadata:
  managed-by: basaltwater
---

# Review a change

Pin repository, base and head. For a branch use the merge-base diff.
For local work include staged, unstaged and relevant untracked files.
Record exclusions and distinguish pre-existing behavior. Read changed
callers, contracts and tests. Trace a failing input and a valid neighbor.

Report concrete findings first, ordered by impact. Give file and line,
trigger, consequence and evidence. Separate uncertainty from verified
defects. If clean, state what was checked and residual risk. Keep a
review-only request read-only. Posting, fixing and approving on the forge
are separate actions.

Review directly unless delegation is authorized and useful. For repeat
reviews, requested panels or fixes use the [review loop](references/review-loop.md).
For PR state and public replies see [pull requests](../basaltwater-pull-requests/SKILL.md).
