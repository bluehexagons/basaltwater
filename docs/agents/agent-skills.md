# Managed agent workflow skills

Find the relevant [skill by task and platform](agent-skill-catalog.md).
Read its entrypoint and follow the link for the current operation. A routine
code edit can start with the [project workflow](../../common/agent_skills/basaltwater-project-development/SKILL.md)
without a machine inventory.

## Access from different sessions

For missing or stale guidance, run the check on the **provider host** as the
account doing the work.

| Platform | Inspect | Compared with |
| --- | --- | --- |
| Debian, CachyOS, Ubuntu WSL | `basaltw agent manifest . --capability skills --json` | Invoked Basaltwater source |
| Native Windows | `basaltw doctor --skills --json` | Saved installation source |

Check [session discovery and footprint](agent-skill-access.md) separately.
For T3, confirm the [selected connection and checkout](../../common/agent_skills/basaltwater-project-development/references/t3-workflows.md#establish-the-execution-environment).

## Installed skills

See the [installation matrix](agent-skill-catalog.md) for shared skills,
platform additions and browser selection.

## Reconciliation and ownership

Rerun the appropriate setup from reviewed source to refresh installed skills.
Check [collisions and interrupted refreshes](agent-skill-maintenance.md#reconciliation-and-ownership)
before retrying.

## Maintaining the catalog

Use the [authoring and validation guide](agent-skill-maintenance.md) when
changing skill content, packaging or installation.
