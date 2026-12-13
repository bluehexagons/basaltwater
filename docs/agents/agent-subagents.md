# Subagent workflows and model choices

The active harness decides whether delegation is available and authorized.
Use the [subagent skill](../../common/agent_skills/basaltwater-subagents/SKILL.md)
for briefing, ownership, review and integration. Open just the route you need.

| Task | Reference |
| --- | --- |
| Choose a provider, effort or service tier | [Workload and cost](../../common/agent_skills/basaltwater-subagents/references/model-selection.md#current-workload-choices) |
| Evaluate the project policy against a session inventory | [Recommendations and outcomes](../../common/agent_skills/basaltwater-subagents/references/model-policy.md) |
| Work in T3 or across linked environments | [T3 orchestration](../../common/agent_skills/basaltwater-subagents/references/t3-orchestration.md) |
| Create, adopt, integrate or remove an independent Linux worktree | [Managed lifecycle](../../common/agent_skills/basaltwater-subagents/references/lifecycle.md) |
| Brief a worker on another account or without history | [Session context](../../common/agent_skills/basaltwater-subagents/references/session-context.md) |
| Choose a scheduler or run a bounded goal | [Agent tasks](agent-tasks.md) |

## Match guidance to the assignment

One [skill entry point](agent-skill-maintenance.md) can serve several models
sharing an account. [Progressive disclosure](https://agentskills.io/specification#progressive-disclosure)
keeps essential constraints in that file and worked examples in references.
This works without detecting a running model, swapping shared files or
registering duplicate skills. A model can change during a session.

The selector returns `brief` or `guided` for reviewed settings. Pass the
[chosen depth](../../common/agent_skills/basaltwater-subagents/references/session-context.md#choose-guidance-depth)
with the worker's brief. Any provider can use either route directly.
Use brief instructions for well-specified work. Add a single example for
an unfamiliar procedure or missed check. Keep a named test separate from
designing a regression suite, and scripted checks separate from interpreting
screens. See the [matched trials and limitations](../testing/skill-trials.md)
and [compare depths without editing policy](../../common/agent_skills/basaltwater-subagents/references/model-policy.md#compare-guidance-depths).
Guidance changes no permissions, effort, deadlines or acceptance requirements.

[Codex subagent inheritance](https://learn.chatgpt.com/docs/agent-configuration/subagents)
depends on whether the model and effort were explicitly chosen. Check the
active tool's rules and verify effective settings. Use the newest available
model suitable for the job, including releases newer than the policy. Review
[pricing and context evidence](agent-context-cost.md#verified-pricing-boundaries)
before revising estimates.
