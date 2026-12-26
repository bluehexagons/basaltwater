# Basaltwater agent instructions

Follow the active session for tools, permissions, browser use and delegation.

- **Contribute** · [Code, docs and checks](docs/agents/contributing/README.md) · [Installed skills](docs/agents/agent-skill-maintenance.md)
- **Operate** · [Commands and setup](docs/README.md) · [VMs and workstations](docs/agents/README.md)
- **Delegate or select models** · [Subagent workflows](docs/agents/agent-subagents.md) and the live catalog

For [local documentation search](docs/agents/agent-skills.md#search-local-guidance)
run `python3 common/agent_skills/basaltwater-docs/scripts/search.py --scope all "KEYWORDS"`.

## Before editing

Run `git status -sb`. Preserve unrelated changes. Read each target file
completely before editing it. Stage only in-scope files.
Review `git diff --check` and the final diff before committing.

Check host and cgroup capacity (`basaltw agent context` or
`basaltw agent resources --json`) before running parallel tests, builds, or
concurrent jobs. Stay serial (`make check-ci`, `JOBS=1`) on small, shared, or
memory-constrained VMs (`<= 4` CPUs, `<= 8 GiB` effective memory, or active
memory/swap pressure).

## Repository rules

- Use fictional examples. Keep secrets and raw evidence outside Git. Private
  infrastructure or business details need explicit publication authority.
  [Privacy](docs/agents/project-standards.md#documentation-and-private-operational-state) · [Handoffs](docs/agents/handoffs.md)
- In Python use `from __future__ import annotations`. Validate paths, packages
  and network/config values with `lib/validation.py`, hosts, IPs and usernames
  with `lib/validators.py`. Use the operation's capability helper.
  Reserve `can_modify_kernel()` for kernel changes.
- Keep plans concise and update status in place. Follow the
  [documentation conventions](docs/README.md#documentation-conventions).
- Respect [setup boundaries](docs/agents/contributing/README.md#core-architecture).
  Update callers, remove unused code and document changed patterns.
  Mock system calls and use temporary directories in tests.

## Task-specific workflows

For web apps, sites and browser games [refresh this checkout's existing authorized preview](common/agent_skills/basaltwater-project-development/SKILL.md#keep-development-previews-current).
Preserve access, verify a changed resource and leave it running. For another
device share the exact verified managed HTTPS URL. Report failures or missing access.

When asked to iterate, [review, improve and verify successive passes](common/agent_skills/basaltwater-project-development/SKILL.md#iterate-on-the-outcome).
For requested commits or pushes follow the [publication checks](common/agent_skills/basaltwater-project-development/SKILL.md#publish-authorized-work).
