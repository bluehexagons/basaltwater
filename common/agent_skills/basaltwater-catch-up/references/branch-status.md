# What changed on this branch?

Identify the intended checkout with `git worktree list` and `git status -sb`.
Record `git rev-parse HEAD`. A tracking branch can be the published copy of
the feature. Confirm the actual integration base from the PR or project.
Use verified commit IDs for `BASE` and `CHECKPOINT` below. Say when the
comparison relies on local refs whose freshness is unknown.

| Question | Evidence |
| --- | --- |
| What is still local? | Compare `git diff --cached --stat` and `git diff --stat`. Inspect relevant untracked paths from status separately. |
| What would this branch contribute? | `git diff --stat BASE...HEAD` starts at the merge base. Read the relevant patch and tests. |
| What moved upstream? | `git log --left-right --oneline BASE...HEAD` shows base-only commits on the left and branch-only commits on the right. Look for replacement work on both sides. |
| What changed since the handoff? | Check `git merge-base --is-ancestor CHECKPOINT HEAD`. On success inspect `git log --oneline CHECKPOINT..HEAD` and `git diff CHECKPOINT HEAD`. |

If the checkpoint is no longer an ancestor, check for a rebase or another
writer. Missing history or an unknown checkpoint leaves the comparison
incomplete. [Compare the old and new series](../../basaltwater-pull-requests/references/refresh.md)
when both survive. Never reset the checkout to reconstruct history.

Report what shipped, what remains local, the last tested revision and what
still needs verification. A commit alone establishes neither publication
nor deployment. Keep a status request read-only.
