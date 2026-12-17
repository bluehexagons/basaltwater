# Subagent workflows and model choices

The active harness governs delegation. Start with the
[subagent skill](../../common/agent_skills/basaltwater-subagents/SKILL.md).

| Need | Reference |
| --- | --- |
| Model, effort or tier | [Workload choices](../../common/agent_skills/basaltwater-subagents/references/model-selection.md#current-workload-choices) · [Pricing and limits](agent-context-cost.md#verified-pricing-boundaries) |
| Policy, inventory and outcomes | [Project recommendations](../../common/agent_skills/basaltwater-subagents/references/model-policy.md) |
| T3 or linked environments | [T3 orchestration](../../common/agent_skills/basaltwater-subagents/references/t3-orchestration.md) |
| Independent Linux worktree | [Managed lifecycle](../../common/agent_skills/basaltwater-subagents/references/lifecycle.md) |
| Fresh worker or separate account | [Session context](../../common/agent_skills/basaltwater-subagents/references/session-context.md) · [Codex inheritance](https://learn.chatgpt.com/docs/agent-configuration/subagents) · [Claude Code subagents](https://code.claude.com/docs/en/sub-agents) · [Antigravity subagents](https://antigravity.google/docs/subagents) |
| Scheduling or bounded goals | [Agent tasks](agent-tasks.md) |

## Match guidance to the assignment

The [same skill](agent-skill-maintenance.md#one-skill-two-depths) works across
models. New policies start brief. Pass `selection.guidance` with the task.
For a missed flag or setting, show the exact command or object at the
decision point. Use guided for a recurring gap across steps. Keep permissions,
evidence and stop conditions identical. Existing policies retain their defaults.

[Compare depths without editing policy](../../common/agent_skills/basaltwater-subagents/references/model-policy.md#compare-guidance-depths)
· [Trial results and limits](../testing/skill-trials.md)
