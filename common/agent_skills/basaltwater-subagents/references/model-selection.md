# Choose a worker

Check the live child interface for model IDs, capabilities, effort, tier
and inheritance. Respect user choices and project policy. Report missing
access. Never silently downgrade, change providers or enable overages.

## Current workload choices

Start **brief**. Give the outcome, constraints and proof required. Add
[one example](session-context.md#choose-guidance-depth) for a known gap
or unfamiliar procedure. Keep effort and guidance separate.

| Assignment | OpenAI start | Claude start | Gemini start | Verify |
| --- | --- | --- | --- | --- |
| Classification, extraction, routine docs, named tests or scripted app checks | Luna medium | Haiku medium | Helium medium | Format, omissions and exact expected results |
| Interpret screens or navigate a desktop | Terra medium | Sonnet medium | Neon medium | Target identity, state and recovery |
| Design regression tests or implement a scoped change | Sol medium | Sonnet medium | Neon medium | A counterexample and a valid alternative |
| Cross-cutting change or substantive review | Sol high | Opus medium, review high | Neon high, review Carbon high | Adjacent callers and failure paths |
| Ambiguous design, research or diagnosis | Astra high | Fable high | Carbon high | Independent evidence worth the additional cost |

Use `bounded_test` for named cases, `regression_design` for finding gaps.
Use `visual_review` when a scripted check (`app_validation`) cannot settle
the question. Try low effort with reliable independent checks. Increase
effort for competing explanations or expensive mistakes after checking
inputs and tools. [Trial limits](https://github.com/bluehexagons/basaltwater/blob/main/docs/testing/skill-trials.md)

## Check settings and cost

Prefer the latest suitable generation, including models newer than these
files. Keep older ones for pins, missing capabilities, access limits or a
measured advantage. Verify effective settings after a switch.

Compare first-pass acceptance, retries, time and parent rework. Count
repeated context for every worker. Check the actual billing route and
remaining allowance. Leave unobserved costs unknown.
[Rates and limits](https://github.com/bluehexagons/basaltwater/blob/main/docs/agents/agent-context-cost.md#verified-pricing-boundaries)

On Linux, compare the [starter policy](../assets/agent-models.json) with
the live inventory using [project recommendations](model-policy.md). Pass
`--provider` when multiple OpenAI, Claude, or Antigravity providers can run
workers. Astra and Fable need `--premium-reason`; Gemini 4 Carbon does not.
Check other providers directly.

## Launch a Claude worker

In Claude Code, pass `selection.family` as the Agent tool's `model` alias
and `selection.effort` as its `effort`. Set both: the session's effort does
not carry over to another model. An alias in the parent's family runs the
parent's version. Otherwise it runs the client's current one, Opus or Sonnet
5.6 from 2.1.354 on most providers. When `selection.model` is another
version, such as a proven 5.5, set the full `model` ID and `effort` in a
`.claude/agents` definition. `CLAUDE_CODE_SUBAGENT_MODEL_FORCE` or an
`availableModels` allowlist can still replace the model. Check `/tasks` and
record the ID that ran. [Subagent models](https://code.claude.com/docs/en/sub-agents#choose-a-model)
· [Alias versions](https://code.claude.com/docs/en/model-config#model-aliases)

Through T3, give the `claudeAgent` provider the exact ID and its `effort`
option. Leave `fastMode` off where offered, which bills at a higher rate,
and leave `ultrathink` and `ultracode` unset unless requested.

## Launch a Gemini / Antigravity worker

In the Antigravity CLI, pass `--model` and `--effort` (`low`, `medium`, `high`,
or `xhigh`, labeled `Extra` in the UI) or a suffixed model ID such as
`--model gemini-4-neon-xhigh`. Gemini 4 Carbon stops at `high`. Dual-model
Orchestrator entries (`gemini-pro-orchestrator*`) configure planner and
executor effort inside `/model`; standalone `--effort` and `/effort` do not
apply to them. [Antigravity models](https://antigravity.google/docs/models)
· [Antigravity subagents](https://antigravity.google/docs/subagents)

Through T3, give the `antigravity` provider the exact model ID and its
`thought_level` option. T3 exposes no separate service-tier option for
Antigravity.
