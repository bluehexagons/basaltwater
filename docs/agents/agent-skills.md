# Managed agent workflow skills

[Find a skill by task and platform](agent-skill-catalog.md). For routine edits
start with the [project workflow](../../common/agent_skills/basaltwater-project-development/SKILL.md).

## Access from different sessions

Check the [provider account and loaded session](agent-skill-access.md) on the
[selected connection](../../common/agent_skills/basaltwater-project-development/references/t3-workflows.md#establish-the-execution-environment).

- Linux and WSL — `basaltw agent manifest . --capability skills --json` compares with the invoked source.
- Windows — `basaltw doctor --skills --json` compares with saved setup.
- Refresh — [review collisions and rerun setup](agent-skill-maintenance.md#reconciliation-and-ownership).
- Author or package a skill — [maintain and test the catalog](agent-skill-maintenance.md).
