# T3 project actions and session checks

Follow the active session's instructions and live schemas. For changes between
versions, use the [operator qualification records](https://github.com/bluehexagons/basaltwater/blob/main/docs/agents/t3-qualification.md#agent-workflow-integration).

## Establish the execution environment

Confirm the selected connection, provider account, shell, project and Git
checkout. The client OS can differ from the provider host. A shell `cd`
leaves the thread binding unchanged. Inspect each repository in a grouped
project and the destination when starting work from a thread group.

| Symptom | Check |
| --- | --- |
| Commands or skills missing | Compare the actual provider home and session catalog with the installed files. See [platform boundaries](t3-platforms.md) for Windows, WSL and managed services. |
| Guidance stale after setup | Wait for the completion worker. For an authorized reload use **Restart agent session** after the turn. Skip server restarts for a single session. |
| Provider seems disconnected | Check the original job and its private receipt before retrying. HTTP readiness alone cannot verify a terminal or authenticated turn. |
| Long command lost its output | For direct commands [retain a summary](tool-output.md#capture-and-inspect) in a known private directory. For supervised jobs keep the original handle. Dispatch can succeed before execution fails. |

### Context and permissions

Checkpoint before resetting context. Compaction retains a summary. Sending
`/clear` alone starts a fresh provider session while earlier history remains
visible. A side chat shares the parent folder and can retain earlier settings.
Check its own permissions before work. Use isolated worktrees for concurrent
edits. Bringing back a discussion leaves Git changes where they were made.

For private input follow the active secret tool's delivery instructions. Keep
one-use references, credentials and private files out of prompts and logs.
Optional provider integrations and text generators can use separate accounts,
billing and destinations for project data. Preserve existing choices.

## Project commands and worktree setup

Use `t3_project_read` when available. Inspect the selected environment before
changing settings. Project overrides can supersede environment preferences,
which can supersede repository `t3.json` defaults. Keep actions thin wrappers
around native project commands in the selected shell.

- `runOnWorktreeCreate: true` runs preparation. The default is asynchronous.
  Use `async: false` when the first turn needs installed dependencies. Check
  script permission, terminal output and completion. A worktree handoff can
  succeed with setup skipped.
- New worktrees start from committed inputs. Use distinct ports and output
  paths. Keep secrets in the project's private configuration. After cancellation,
  check the actual checkout and pending changes, especially with side chats.
- `worktreeSparsePatternsPath` selects a repository-relative non-cone pattern
  file from the target revision. Include the action script and its inputs.
  Sparse worktrees require Git 2.35+ and enable `extensions.worktreeConfig`.
  On a host with the Linux CLI, preflight the intended commit. Repeat
  `--require-file` for each dependency, then verify actual setup and project
  checks in a disposable T3 worktree.

```bash
basaltw manifest check-t3-worktree --ref REF --require-file PATH
```

### Multi-repository projects

Check **Settings → Projects → Repositories** and verify each checkout and base
commit. A missing base branch can select that repository's default. Files
outside repositories in a plain project folder can be links to shared originals.
Review and publish separately per repository.

Project actions and custom `worktreeLayout` use the project folder's `t3.json`.
Preflight sparse inputs per repository. Inspect referenced scripts too, since
approval of a layout command can survive a script change. Respect the host
policy and required access for agent-initiated layouts.
[Multi-repository projects](https://github.com/pingdotgg/t3code/blob/v0.1.12/docs/user/multi-repo-projects.md)

### Action lifecycle

- `autoOpenPreview` and `previewUrl` can open a tab. Check [runtime and origin](collaborative-preview.md)
  for requested browser work. A tab alone proves neither readiness nor automation access.
- `stopOnSettle` affects processes launched by that action. Check separately
  for provider shell commands. `runOnSettle` may repeat at each settlement.
  Reserve it for intentional, repeatable work. Inspect automatic settlement
  and retention before relying on long-lived jobs, ignored files or captures.
- Resume a stopped thread through its owner. Inspect the provider's current
  goal state first. Keep one scheduler per job. See [scheduling and recovery](../../basaltwater-subagents/references/t3-scheduling.md).

## Files and prompts

Verify file ownership and current contents before acting on quoted lines.
Check the route's attachment limit, including any reverse proxy, and upload
completion before retrying. Use [visual replies](t3-visual-replies.md) for
inline evidence and [issue to PR](t3-issue-to-pr.md) for tracked changes.
