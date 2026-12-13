# Basaltwater agent instructions

These rules cover the repository. The active session governs tools, permissions,
browser use and delegation. Open the guide for the task.

| Task | Start here |
| --- | --- |
| Change code, docs or checks | [Contributor guide](docs/agents/contributing/README.md) |
| Find operator commands or setup procedures | [Documentation index](docs/README.md) |
| Operate a managed VM or workstation | [Agent systems](docs/agents/README.md) |
| Change installed skills | [Catalog maintenance](docs/agents/agent-skill-maintenance.md) |
| Delegate or select a model | [Subagent workflows](docs/agents/agent-subagents.md) and the live catalog |

## Before editing

1. Run `git status -sb` and preserve unrelated worktree changes.
2. Read every target file completely before changing it.
3. Use `apply_patch` for edits and stage only files in scope.
4. Review `git diff --check` and the final diff before committing.

## Repository rules

- Keep secrets, private infrastructure and business details, and raw evidence
  outside Git. Use fictional examples. Specific private details require an
  explicit publication request. See [privacy](docs/agents/project-standards.md#documentation-and-private-operational-state)
  and [handoffs](docs/agents/handoffs.md).
- Use `from __future__ import annotations` in Python. Validate paths, packages
  and network/config values with `lib/validation.py`, hosts, IPs and usernames
  with `lib/validators.py`. Use the operation's machine capability helper.
  Reserve `can_modify_kernel()` for kernel changes.
- Update all callers, remove unused code and document changed patterns. Mock
  system calls and use temporary directories in tests. Follow the contributor
  guide's [setup boundaries](docs/agents/contributing/README.md#core-architecture).

## Task-specific workflows

For web apps, sites and browser games, [refresh the existing authorized preview](common/agent_skills/basaltwater-project-development/SKILL.md#keep-development-previews-current)
for this checkout. Verify a changed resource, preserve access and leave it
running. Share the exact verified managed HTTPS URL for another device.
Report missing access or refresh failures.

When asked to iterate, [review, improve and verify successive passes](common/agent_skills/basaltwater-project-development/SKILL.md#iterate-on-the-outcome).
When asked to commit or push, follow the [publication checks](common/agent_skills/basaltwater-project-development/SKILL.md#publish-authorized-work).
