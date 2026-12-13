# Agent systems

Start with the work in front of you. For changes to Basaltwater itself use the
[contributor guide](contributing/README.md). For commands see the
[CLI index](../reference/README.md).

## Work in a project

| Task | Guide |
| --- | --- |
| Implement and verify a change | [Project development](../../common/agent_skills/basaltwater-project-development/SKILL.md) · [Frontend design](../../common/agent_skills/basaltwater-frontend-design/SKILL.md) |
| Choose a stack or change an architecture | [Design tradeoffs](../../common/agent_skills/basaltwater-project-development/references/architecture.md) · [Supported components](project-standards.md#select-supported-components) |
| Adopt project conventions and tooling | [Standards](project-standards.md) · [Adoption](../../common/agent_skills/basaltwater-project-adoption/SKILL.md) · [Builds and runtimes](project-tooling.md) |
| Find recipes, installed tools or deployment mappings | [Scoped environment reports](agent-environment.md) · [Tool inputs and outputs](agent-tool-inventory.md) |
| Diagnose missing or stale guidance | [Skills by platform](agent-skill-catalog.md) · [Session access](agent-skill-access.md) · [Refresh](agent-skill-maintenance.md) |
| Limit context and retain findings | [Context budgets](agent-context.md) · [Project memory](agent-memory.md) · [Handoffs](handoffs.md) |
| Divide work or schedule a follow-up | [Subagents](agent-subagents.md) · [Tasks and goals](agent-tasks.md) |
| Test a site or application | [Browser workflows](browser-workflows.md) · [Basaltwater browser tests](browser-testing.md) · [Desktop workflows](../workstations/workflows.md) |

## Set up or operate a machine

| Task | Guide |
| --- | --- |
| Select a profile | [Agentic VMs](agentic-vms.md) · [Machine types](../reference/machine-types.md) · [Workstations](../workstations/README.md) |
| Install or recover tools | [T3 Code](t3-code.md) · [Browser automation](browser-automation.md) · [Managed skills](agent-skills.md) |
| Configure access | [Agent security](agent-security.md) · [Authentication](agent-authentication.md) · [Credentials](credentials.md) · [Git access](git-access.md) |
| Request or administer elevated operations | [Privilege approvals](privilege-approvals.md) · [Broker reference](privilege-broker-reference.md) |
| Review capacity or recover a service | [Storage cleanup](storage-cleanup.md) · [Session retention](session-retention.md) · [Operations](../operations/README.md) |

## Day-two checks

From the controller, select the check needed for the Debian host. For local
checks omit `HOST USER`. CachyOS has [separate maintenance](../workstations/cachyos-maintenance.md).

```bash
basaltw agent doctor HOST USER --capability host --json
basaltw agent doctor HOST USER --all-capabilities --json
basaltw agent maintenance status HOST USER
```

`--all-capabilities` checks host, development, browser and T3, plus installed
terminal clients. Select individual capabilities on hosts without those
integrations. Require a client with `--tool codex`. For a deliberate
upgrade, preview `basaltw agent update HOST USER --tool codex --dry-run`
and repeat without `--dry-run` to apply. [T3 updates](t3-service.md#service-and-update-model),
saved setup for skill refresh and [maintenance holds](../operations/maintenance.md#agent-maintenance-holds)
are separate operations.

### Interpret host health

- Inspect both `disk` (home) and `disk.root_filesystem` for pressure.
  Readiness records retain both measurements without the home path.
  Usage follows `df`, rounding used / (used + available) up and excluding
  reserved blocks. Warning starts at 80% usage or below 4 GiB available.
  Critical starts at 90% or below 1 GiB. Unreadable capacity warns.
- Maintenance reflects loaded systemd state, including the uv update timer
  when installed. Default success without an observed main-process exit
  leaves `last_result` and `last_exit_status` null. Earlier service failures
  still count.
