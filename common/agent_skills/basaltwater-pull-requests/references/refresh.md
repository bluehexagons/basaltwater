# Refresh an old branch or take over a PR

Read the original goal, latest discussion and newer commits on both sides.
Confirm who owns the branch, who can push and whether another contributor is
still working. Compare the merge base, incoming changes and outgoing patch.
Check renamed APIs, new invariants, replacement features and test coverage.

- **Rework** if assumptions changed. For example, a branch that adds retries
  may apply cleanly after retries moved into a shared client. Trace both
  layers and propose the smallest change that avoids multiplying attempts.
  Hold the old patch back.
- **Retire** if another change already meets the goal. Cite the replacement.
  [Hand off safely](../../basaltwater-catch-up/SKILL.md). Leave closure to an
  explicit request and preserve any shared issue.
- **Refresh** if the design still fits. Preserve dirty work. Use an isolated
  checkout if needed, respecting the workspace owner. Record the old base,
  tip and remote branch SHA before an authorized rebase. Compare
  `git range-diff OLD_BASE..OLD_TIP NEW_BASE..NEW_TIP` and repeat relevant checks.

Keep original authorship and verified co-author trailers, including on squash.
Check the source PR again for new contributions. For an authorized rewrite
use an explicit destination and `--force-with-lease=refs/heads/BRANCH:EXPECTED_SHA`.
A failed lease calls for comparison with the new work. Never refresh the
expectation blindly. Verify the remote head and [monitor anew](monitoring.md).
