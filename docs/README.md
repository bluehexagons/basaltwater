# Basaltwater documentation

<picture>
  <source media="(prefers-color-scheme: dark)" srcset="brand/wordmark-dark.svg">
  <img src="brand/wordmark-light.svg" alt="Basaltwater" width="264" height="48">
</picture>

Start with [Try Basaltwater on a Debian VM](getting-started/getting-started.md)
for a guided first setup. The guides are grouped by the work they help you do;
each section index routes to its detailed pages.

[Search local guides and skills by task](agents/agent-skills.md#search-local-guidance)
to find a relevant section, command or flag.

## Browse by topic

| Topic | Start here |
| --- | --- |
| First setup and installation | [Getting started](getting-started/README.md) |
| CLI, machine types, and concise command help | [Reference](reference/README.md) |
| Coding agents, credentials, and agent services | [Agent systems](agents/README.md) |
| Debian and CachyOS desktops, WSL, and development | [Workstations](workstations/README.md) |
| Host operations, maintenance, networking, and Proxmox | [Operations](operations/README.md) |
| Shares, synchronization, backups, and storage recovery | [Storage](storage/README.md) |
| Deployments, web services, and applications | [Services](services/README.md) |
| Optional project-specific workflows | [Integrations](integrations/README.md) |
| Testing status, workflows, environments, and gaps | [Testing](testing/README.md) |
| Repository changes and coding-agent workflow | [Contributor guide](agents/contributing/README.md) |
| Current priorities, follow-up work, and release qualification | [Project plans](plans/README.md) |

## Project records

- [Security rollout](security-rollout.md) covers upgrades to existing setups.
- [Release qualification](release-qualification.md) tracks the v2.0 preview and
  stable release gate.
- [Migration guide](migration-guide.md) covers the completed rename and
  the remaining supported transition path for older installations.
- [Identity and visual assets](brand/README.md) documents the Basaltwater mark,
  palette, and reusable brand files.

The [root README](../README.md) introduces the project, supported targets, and
common capabilities. Examples in these guides use `basaltw` and placeholders;
keep private infrastructure and business details outside Git; see the
[documentation privacy rules](agents/project-standards.md#documentation-and-private-operational-state).

## Documentation conventions

Keep entrypoints short enough to scan before opening a procedure. Category
indexes route by task. Split long pages where a reader can choose a complete
procedure or reference without loading adjacent material. Keep prerequisites,
authority, and recovery boundaries with the procedure that needs them. When
moving a section, preserve incoming anchors and use direct links in new material.

Skill entrypoints carry triggers, prerequisites, and essential boundaries.
Ship optional procedures as relative references in the same bundle. Check
co-installation before linking to another bundle. See [skill maintenance](agents/agent-skill-maintenance.md).

Keep project documents short. Record the outcome, scope, decisions a future
reader needs, and acceptance. For active work, replace the current status,
remaining work and next action in place. When a project finishes, retain
operator instructions and durable contracts in their owning guides and retire
superseded plans and reports.

Use Git and the project changelog for history, GitHub issues for actionable
work, and private work records for run notes and raw evidence. Keep only the
verification summaries needed to interpret [coverage](plans/testing-coverage.md)
and the [exact release gate](release-qualification.md). Refer to installed
CLI help and the live provider catalog for current options.

Run `make docs-check` before committing link or command reference changes.
