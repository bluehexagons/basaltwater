# Basaltwater-managed worktrees

Use this workflow in a managed Linux account (Debian, CachyOS or Ubuntu WSL).
[T3 owns its bound worktrees](t3-orchestration.md#workspace-ownership-and-retention).
For an independent task, identify the primary checkout, integration branch and
authorized scope. The examples work in bash or fish.

## Prepare and assign

```bash
git -C ~/repos/PROJECT status -sb
basaltw agent workspace list ~/repos/PROJECT --json
basaltw agent workspace create ~/repos/PROJECT TASK --base HEAD --json
basaltw agent workspace status WORKTREE --json
```

- Use a distinct task name per editor. `HEAD` means the primary checkout's
  commit, excluding pending changes. Fetch first and use `--base origin/main`
  when the current remote branch is required. The default branch is
  `agent/TASK`. Use `--branch feature/NAME` for a new named branch.
- Retain the returned absolute `path`, `branch` and `base_commit`. Replace
  `WORKTREE` with that path. Run edits, Git, installs and tests there. Use
  `git -C WORKTREE` when needed. Keep a reviewer read-only if its commands
  cannot be directed to the assigned checkout.
- Assign one owner per path, especially lockfiles and generated output.
  Worktrees still share configuration, hooks, ports, caches and desktop.
  Coordinate shared resources and check host headroom before concurrent builds.

### Existing worktrees and related repositories

Inspect an existing secondary checkout under the managed root before adoption.
Supply `--root PATH` for a custom root. Adoption records ownership without
moving or cleaning files. Renamed branches require inspection and re-adoption.
For a multi-repository task, group by the same label to find owned paths.
Integration remains separate per repository.

```bash
basaltw agent workspace adopt WORKTREE --task TASK --json
basaltw agent workspace group TASK REPOSITORY RELATED_REPOSITORY --json
```

## Worker handoff

Validate and commit assigned changes within scope. Return the path, branch,
base and final commits, files, checks, concerns and effective model settings.
Leave integration, combined checks, publication and removal to the parent
unless explicitly assigned.

## Review, merge, and validate

Inspect the worktree and all outgoing commits. Preserve unrelated work. When
authorized, merge into the primary integration checkout and run combined
checks. Replace `agent/TASK` with the reported branch.

```bash
basaltw agent workspace status WORKTREE --json
git -C ~/repos/PROJECT log HEAD..agent/TASK --oneline
git -C ~/repos/PROJECT diff HEAD...agent/TASK
git -C ~/repos/PROJECT merge --no-edit agent/TASK
```

### If cherry-pick or squash was chosen

Managed removal checks ancestry against the primary checkout's current
`HEAD`. Fast-forward and normal merges preserve ancestry. A matching patch
or a merge only on the remote is insufficient. Keep the worktree until the
parent reviews and integrates the original branch. Inspect any conflicts and
retest. Never manufacture ancestry or force deletion to make cleanup pass.

## Cleanup

Stop owned jobs and preserve needed ignored output first. Git status can miss
both. Check `primary_branch`, `primary_head` and `merged_into_primary`.
Preview removal to check registration, root, ownership, branch and dirty or
untracked files too. Resolve a nonzero result using `issue` and `remediation`.
Proceed with removal only after the preview passes and cleanup is authorized.

```bash
basaltw agent workspace remove WORKTREE --dry-run --json
basaltw agent workspace remove WORKTREE --json
basaltw agent workspace list ~/repos/PROJECT --json
```
