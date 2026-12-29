# Commit and push selected work

## Inspect what would ship

Confirm the requested action, repository, remote, branch and destination.
Check `git status -sb`, `git diff`, `git diff --cached` and untracked files
in each affected checkout. Fetch the intended destination before comparing
history. Review earlier unpushed commits too. A push includes ancestors,
even if the latest commit contains only requested files.

## Publish selected changes and preserve unrelated edits

- With an otherwise clean index, stage specific paths or selected hunks.
  Review `git diff --cached --check` and the actual staged patch.
- With unrelated files staged, `git commit --only -- PATH ...` uses the
  **working tree** versions of the named tracked files. Use it only for
  whole files. Review those paths against HEAD first.
- If the same file contains unrelated staged or working edits, separate
  hunks in an isolated index or checkout. Confirm the exact patch and keep
  the original work available. Avoid sweeping resets, stashes or cleanup.
  When tests include local changes, verify the committed revision separately
  if those changes could affect the result.

Inspect the resulting commit, status and remaining staged diff. If a hook
changed files, check their contents before continuing.

## Verify a push

Review the outgoing log and net diff against the fetched destination.
For a new remote branch use the intended base. Check scope, tests, secrets,
generated files and contributor credit. If the branch diverged or includes
another person's unpublished work, reconcile the scope before pushing.
[Reviewing an old PR](../../basaltwater-pull-requests/references/refresh.md)

Use the explicit destination. After a push or lost acknowledgement, fetch
that ref again and use `git merge-base --is-ancestor COMMIT FETCHED_TIP`
to verify inclusion. An advanced branch can still contain the commit.
If the push starts CI, check the result for that commit. Say when a failure was
already on the branch.
Report the revision, destination, verification and anything left local.
Follow the session's [PR linking rules](t3-issue-to-pr.md) for affected PRs.
