# Choose a worker

Check the live child interface for model IDs, capabilities, effort, tier
and inheritance. Respect user choices and project policy. Report missing
access. Never silently downgrade, change providers or enable overages.

## Current workload choices

Start **brief**. Give the outcome, constraints and proof required. Add
[one example](session-context.md#choose-guidance-depth) for a known gap
or unfamiliar procedure. Keep effort and guidance separate.

| Assignment | OpenAI start | Claude start | Verify |
| --- | --- | --- | --- |
| Classification, extraction, routine docs, named tests or scripted app checks | Luna medium | Haiku medium | Format, omissions and exact expected results |
| Interpret screens or navigate a desktop | Terra medium | Sonnet medium | Target identity, state and recovery |
| Design regression tests or implement a scoped change | Sol medium | Sonnet medium | A counterexample and a valid alternative |
| Cross-cutting change or substantive review | Sol high | Opus medium, review high | Adjacent callers and failure paths |
| Ambiguous design, research or diagnosis | Astra high | Fable high | Independent evidence worth the additional cost |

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
`--provider` when both OpenAI and Claude can run workers. Astra and Fable
need `--premium-reason`. Check other providers directly.

## Launch a Claude worker

In Claude Code, pass `selection.family` as the Agent tool's `model` alias
and `selection.effort` as its `effort`. Set both: the session's effort does
not carry over to another model. A `.claude/agents` definition can instead
set a full `model` ID and `effort`. An alias in the parent's family runs the
parent's version, and `CLAUDE_CODE_SUBAGENT_MODEL_FORCE` or an
`availableModels` allowlist can replace the model. Check `/tasks` and record
the ID that ran. [Subagent models](https://code.claude.com/docs/en/sub-agents#choose-a-model)

Through T3, give the `claudeAgent` provider the exact ID and its `effort`
option. Leave `fastMode` off, which bills at a higher rate, and leave
`ultrathink` and `ultracode` unset unless requested.
