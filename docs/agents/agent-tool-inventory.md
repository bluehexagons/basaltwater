# Agent tool results

[Discover tools on the execution host](agent-environment.md) · [Check session access](agent-skill-access.md)
· [Interface contracts](contributing/tool-interface-contracts.md)

## Read a result

Request `--json` where supported. Check `schema_version` and `ok`, then
the job outcome. On failure read `issue`, `error`, `stage` and `effect`.
Keep the original ID after timeout. Reconcile uncertain effects before retrying.

## Hand off a result

| Workflow | Keep for the next operation |
| --- | --- |
| [Desktop](../workstations/desktop-observations.md) | Select artifacts by `kind`. View `screenshot`. Give the mapper the `capture_receipt` JSON path. Preserve literal `input_context_argv` and `input_argv`. If capture fails check [completed inputs](../workstations/short-observation-sequences.md). [Windows](../workstations/windows-desktop-native-controls.md) |
| [Development](../workstations/debian-development.md) | Reuse `tasks[].job.id` from `desktop develop list` for status, wait and logs. Check `job.state`, `child_exit_code` and pending cancellation after partial cleanup. [KDE](../workstations/cachyos-development-session.md) · [Windows](../workstations/windows-test-sessions.md) |
| [Visual checks](../workstations/visual-comparisons.md) · [Recordings](../workstations/desktop-evaluation.md) | Find retained reports and images in `artifacts` on the producing host. Check coverage and source truncation. |
| [Browser](browser-t3-preview.md) | Pass the resolver's `navigation` object for T3. Confirm tab origin and use fresh snapshot locators. For [another device](../../common/agent_skills/basaltwater-web-gateway/references/forwards.md#share-a-client-link) verify `client_url`. |
| [Scheduled tasks](agent-task-controls.md) | CLI takes settings, MCP wraps them in `task` and returns `structuredContent`. Save task and run IDs for receipts. [T3 schedules](agent-subagents.md) use separate handles. |
| [Workspace and memory](../reference/cli-agent-operations.md) | Record account, checkout and revision. Keep the live claim token for todo renewal and completion. |
| [Diagnostics](../reference/cli-agent-diagnostics.md) | Use the artifact path. For [privileged work](privilege-approvals.md#request-and-approve-an-action) keep request ID and check outcome. Admin status uses `latest.status`. |
| [Stored secrets](secrets.md) | Keep the secret's name, never its value. Pass `review_url` to the user and check `grants` before dependent work. |
| [Build and delivery](../reference/cli-project-workflows.md) | Use manifest check arguments. Match deployed revision and health target. Pass preparation `id` to upload and `job.id` to run lookup. |
| [Documentation search](agent-skills.md#search-local-guidance) | Browse with `--list` or search by task. Check `partial` on hits. Read `items[].path` from `line` through `end_line`. Check `coverage_complete` and pass `next_offset` as `--offset` for more matches. |
| [GitHub PR observer](../../common/agent_skills/basaltwater-pull-requests/references/monitoring.md#github-outside-t3) | Outside T3 use `snapshot` for `pr.head`, `ready` and `blockers`. A read-only `gate` permits dispatch only on exit 0. Watch emits events and a terminal result. |
| [Captured output](../../common/agent_skills/basaltwater-project-development/references/tool-output.md) | Pass the `command_summary` path. Capture forwards child status. The bounded reader reports inspection status. |

## Streams and special cases

- Node exec and reservations forward child streams and status. Reservation
  receipts go to stderr. Software sync watch emits JSON lines.
- Disposable instances can stay in the foreground after a ready line.
  Gateway URL commands emit text. Use `basaltwater-web routes --json` for data.
  Prefer bounded logs. [Windows refresh](../workstations/windows-install.md)
  · [WSL `-Json`](../workstations/windows-wsl.md#manage-and-recover)
- Keep pairing and credentials on protected channels. Project tools and
  [tests](contributing/checks.md) define their own output and exits.
