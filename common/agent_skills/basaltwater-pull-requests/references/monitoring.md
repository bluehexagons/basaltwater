# Monitor checks and reviews

In T3, link the full PR URL when taking over or pushing, including each
stack layer. Follow the active [watch workflow](../../basaltwater-project-development/references/t3-issue-to-pr.md).
Use `watch_pull_request` for pending work and yield as directed. On wake,
read the current head, base and outstanding reviews. Skip duplicate
notifications. Use `ci_logs` to distinguish a regression from runner
trouble. Unwatch before handoff as the session requires.

Outside T3 check the forge's current PR view. For GitHub, start with
`gh pr view 42 --repo example/widget` and `gh pr checks 42 --repo example/widget`.
Use forge notifications for longer waits. Retain the PR URL and observed
head if the session cannot watch.

Trace each failure to its job and revision. Retry only a diagnosed transient
failure with authority and a retry limit. Verify bot claims in source. Track
required and advisory reviewers separately according to repository policy.
Check edited summaries and new replies from the author on takeovers.
After a push, discard previous success and reassess [readiness](readiness.md).
