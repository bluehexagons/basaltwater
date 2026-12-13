# Agent tool interface inventory

Use the [environment manifest](agent-environment.md) for this machine and the
[skill catalog](agent-skill-catalog.md) for installed workflows. Check the live
session for upstream tools, schemas and permissions. This page covers the v2
Basaltwater interfaces and the values to pass between them.

## Read a result

Use `--json` for a machine result. Machine-first commands already emit JSON.
For one-shot results inspect `schema_version`, then `ok`. On failure, branch
on `issue`, read `error` and check `stage` and `effect` before retrying a
mutation. A successful query can describe a failed job. Retain the original
handle when a wait times out or delivery is uncertain.

## Hand off a result

| Workflow | What the next operation needs |
| --- | --- |
| [Desktop input](../workstations/desktop-observations.md) | Find artifacts by `kind`. View the `screenshot` image and give the `capture_receipt` JSON path to the mapper. Preserve the literal `input_context_argv` and `input_argv`. Check [sequence receipts](../workstations/short-observation-sequences.md) for completed input even if the next capture failed. [Windows controls](../workstations/windows-desktop-native-controls.md) |
| [Supervised development](../workstations/debian-development.md) | Recover `tasks[].job.id` from `desktop develop list`. Reuse that ID for status, wait and logs. Inspect `job.state`, `child_exit_code` and cancellation separately. A partial cleanup can leave cancellation requested. [KDE](../workstations/cachyos-development-session.md) · [Windows](../workstations/windows-test-sessions.md) |
| [Visual checks](../workstations/visual-comparisons.md) and [recordings](../workstations/desktop-evaluation.md) | Select retained reports, images and manifests from `artifacts` on the producing host. Check evidence coverage and source truncation even when the full result was saved. |
| [Browser preview](browser-t3-preview.md) | For a T3 target, pass the resolver's nested `navigation` object. Confirm reachability from the tab runtime. Use fresh locators from that browser's snapshot. [Browser workflow](browser-workflows.md) · [Gateway](../services/internal-web-publishing.md) |
| [Scheduled tasks](agent-task-controls.md) | CLI create reads the task object from a file or stdin via `-`. MCP takes it under `task` with controls alongside it. Read the result from `structuredContent`. Both lists default to summaries. Follow the worker's task and run IDs to its receipt. [T3 schedules](agent-subagents.md) have separate handles. |
| [Workspace, models, memory and inbox](../reference/cli-agent-operations.md) | Keep the issuing account and checkout with each identifier. Retain the observed revision for edits and the live claim token for todo renewals and completion. |
| [Host diagnostics](../reference/cli-agent-diagnostics.md) | Use the returned artifact path for a saved report. For [privileged work](privilege-approvals.md#request-and-approve-an-action), keep the request ID and check the outcome. Admin status reports `latest.status`. |
| [Build and delivery](../reference/cli-project-workflows.md) | Use the project check arguments from the manifest. Match deployment evidence to the expected revision and health target. For publishing, hand the preparation `id` to upload and the returned `job.id` to run lookup. |
| [Output capture](../../common/agent_skills/basaltwater-project-development/references/tool-output.md) | Pass the `command_summary` path to the bounded reader. Capture forwards child status. The reader reports its own inspection status. |

## Streams and special cases

- Node exec and reservations forward the child streams and status. Reservations
  write their receipt to stderr. Software sync watch emits JSON lines.
- A disposable test instance can emit a ready line and stay in the foreground.
  Gateway URL and log commands retain text modes. Use bounded JSON log views
  where available, including [Windows refresh](../workstations/windows-install.md).
  [WSL scripts](../workstations/windows-wsl.md#manage-and-recover) use `-Json`.
- Credentials and pairing use protected or interactive channels. Project tools
  and [test suites](contributing/checks.md) own their output and exit codes.

## Shared contracts

See the [field definitions and acceptance cases](contributing/tool-interface-contracts.md)
when changing an interface. For older clients only, the
[pre-v2 observations](https://github.com/bluehexagons/basaltwater/blob/d5fe5b51a01d8baefd407114bf4bf8d605f01d15/docs/agents/agent-tool-inventory.md#pre-v2-inventory-and-observed-differences)
record the former output formats.
