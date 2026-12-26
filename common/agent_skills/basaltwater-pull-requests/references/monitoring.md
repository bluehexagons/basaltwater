# Monitor checks and reviews

In T3, link the full PR URL when taking over or pushing, including each
stack layer. Follow the active [watch workflow](../../basaltwater-project-development/references/t3-issue-to-pr.md).
Use `watch_pull_request` for pending work and yield as directed. A wake can
mean a check needs a maintainer's approval to run, so ask for it rather than
treating the check as failed. On wake, read the current head, base and
outstanding reviews. Skip duplicate notifications. Use `ci_logs` to distinguish a regression from runner
trouble. Unwatch before handoff as the session requires.

Outside T3 check the forge's current PR view. For GitHub, start with
`gh pr view 42 --repo example/widget` and `gh pr checks 42 --repo example/widget`.
Use forge notifications for longer waits. Retain the PR URL and observed
head if the session cannot watch.

## Diagnose failed checks

Before attempting a fix, trace each failure to its job and revision. Retry
only a diagnosed transient failure with authority and a retry limit. Verify
bot claims in source. Track required and advisory reviewers separately
according to repository policy.
Check edited summaries and new replies from the author on takeovers.
After a push, discard previous success and reassess [readiness](readiness.md).

## GitHub outside T3

Use the [standalone observer](../scripts/pr_watch.py) with authenticated
`gh` and Python 3.11+ on the provider host. From this skill's directory

```text
python3 scripts/pr_watch.py snapshot 42 --repo example/widget
python3 scripts/pr_watch.py watch 42 --repo example/widget --until ready --timeout 900 --json
python3 scripts/pr_watch.py gate 42 --repo example/widget --when actionable --json
```

On native Windows, use a verified Python 3.11+ executable (often `python`) and
the path to this installed skill's script.

Use `--host github.example.test` for GitHub Enterprise Server. Confirm
the account on that host. The helper only reads GitHub. For other forges
use their native review and check tools.

| Mode | Read the result |
| --- | --- |
| `snapshot` | One JSON object. Success means observed. Inspect `pr.head`, `blockers` and `ready`. Add `--advance-state` to seed or replace the event baseline. |
| `watch` | Text or `--json` lines with `kind` of `event` or `result`. Defaults to `ready`, 30-second interval and 1,800-second deadline. Exit 0 at milestone or merge, 1 on action or failure, 2 on usage or lock conflict, 124 on timeout, 130 on interruption. |
| `gate` | Text or one JSON object. No baseline writes. Only exit 0 permits dispatch. A false or unavailable condition returns 1, invalid input 2. One-shot commands default to a 90-second observation budget. |

Use `--until` with watch and `--when` with gate. A snapshot or gate can
confirm a passing result once. If observations disagree, inspect the latest
head and blockers. Only watch continues polling.

### Checks and readiness

**green** requires two matching observations of passing required checks.
With no requirements, all reported checks count. Use `--allow-no-checks`
only for a repository known to have no checks.

**ready** adds an open non-draft PR, clean merge state, current base,
no outstanding objections or threads, no auto-merge or merge queue
enrollment and any required bot approvals. Repeat
`--require-bot 'example[bot]'` for each approving account. A comment-only
bot needs separate inspection. Check other project requirements and [landing controls](readiness.md) yourself.

### Detect changes between runs

**any-change** compares revisions, target branch, check runs, required
checks, merge state, automatic landing, thread resolutions and feedback.
**actionable** (gate default) also detects readiness, merge, failure and
blockers needing attention. Recheck live state on dispatch.

For scheduled comparisons, seed with `snapshot --advance-state` and confirm
`baseline_advanced`. Repeated gates leave events available until the next
explicit advance or watch. If `baseline_available` is false, the helper
cannot report a change. Reseed after expiry or a baseline format upgrade.
Truncated reads and temporary loss of previously recorded coverage leave
the saved baseline untouched.

The helper stores hashes, excluding the viewer's own comments, for six hours
under the user state directory (`$XDG_STATE_HOME` or `~/.local/state`, Windows
`%LOCALAPPDATA%`) in `basaltwater/pr-watch`. One writer per host, repo and
PR. Keep the same viewer and options.

The observer reads [branch rules](https://docs.github.com/en/rest/repos/rules#get-rules-for-a-branch),
classic protection, check runs and legacy statuses. It uses
[GraphQL](https://docs.github.com/en/graphql/reference/pulls) for review
thread resolution and queue status. With unavailable GraphQL or low quota,
automatic REST fallback leaves both unknown. Use `--transport rest` for CI alone.
Missing policy access or incomplete observations prevent readiness. Pages
are bounded to five per collection and responses to 4 MiB each. On
`truncated` or errors inspect the forge before deciding what to do next.
