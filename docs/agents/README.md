# Agent systems

For Basaltwater changes use the [contributor guide](contributing/README.md).
For commands use the [CLI index](../reference/README.md).

## Work in a project

| Task | Start here |
| --- | --- |
| Build or review | [Development](../../common/agent_skills/basaltwater-project-development/SKILL.md) · [Design](../../common/agent_skills/basaltwater-frontend-design/SKILL.md) · [Architecture](../../common/agent_skills/basaltwater-project-development/references/architecture.md) |
| Resume or ship | [Catch up](../../common/agent_skills/basaltwater-catch-up/SKILL.md) · [Review code](../../common/agent_skills/basaltwater-code-review/SKILL.md) · [Pull requests](../../common/agent_skills/basaltwater-pull-requests/SKILL.md) |
| Adopt tooling | [Standards](project-standards.md) · [Adoption](../../common/agent_skills/basaltwater-project-adoption/SKILL.md) · [Runtimes](project-tooling.md) |
| Find tools or skills | [Search locally](agent-skills.md#search-local-guidance) · [Environment](agent-environment.md#scope-a-project-report) · [Interfaces](agent-tool-inventory.md) · [Catalog](agent-skill-catalog.md) · [Access](agent-skill-access.md) |
| Keep context | [Budgets](agent-context.md) · [Memory](agent-memory.md) · [Handoffs](handoffs.md) |
| Delegate or schedule | [Workers](agent-subagents.md) · [Tasks](agent-tasks.md) |
| Test applications | [Browser](browser-workflows.md) · [Panel tests](browser-testing.md) · [Desktop](../workstations/workflows.md) |

## Set up or operate a machine

- [VMs](agentic-vms.md) · [Profiles](../reference/machine-types.md) · [Workstations](../workstations/README.md)
- [T3](t3-code.md) · [Browser automation](browser-automation.md) · [Skills](agent-skills.md)
- [Security](agent-security.md) · [Login](agent-authentication.md) · [Credentials](credentials.md) · [Git](git-access.md)
- [Privilege requests](privilege-approvals.md) · [Stored secrets](secrets.md) · [Broker](privilege-broker-reference.md)
- [Storage](storage-cleanup.md) · [Sessions](session-retention.md) · [Operations](../operations/README.md)

## Day-two checks

For Debian run `basaltw agent doctor HOST USER --capability host --json`.
Omit `HOST USER` locally. [Check or update specific tools](../../common/agent_skills/basaltwater-agent-operations/references/readiness.md).
[CachyOS maintenance](../workstations/cachyos-maintenance.md) is separate.

### Interpret host health

- Inspect home (`disk`) and root (`disk.root_filesystem`). Like `df`, round
  used / (used + available) up. Warn at 80% or below 4 GiB available,
  critical at 90% or below 1 GiB. Unreadable capacity warns.
- Check loaded maintenance timers, including uv when installed. Without an
  observed main-process exit, default success leaves `last_result` and
  `last_exit_status` null. Earlier failures still count. After a reboot the
  saved result fills in, with `last_completed`, `reclaimed_bytes` and
  `deferred` reasons. See [saved results](../reference/cli-agent-diagnostics.md).
