# Choose a worker

Check the live child interface for model IDs, capabilities, effort, tier
and inheritance. Respect user choices and project policy. Report missing
access. Never silently downgrade, change providers or enable overages.

## Current workload choices

Start **brief**. Give the outcome, constraints and proof required. Add
[one example](session-context.md#choose-guidance-depth) for a known gap
or unfamiliar procedure. Keep effort and guidance separate.

| Assignment | OpenAI starting point | Verify |
| --- | --- | --- |
| Classification, extraction, routine docs, named tests or scripted app checks | Luna medium | Format, omissions and exact expected results |
| Interpret screens or navigate a desktop | Terra medium | Target identity, state and recovery |
| Design regression tests or implement a scoped change | Sol medium | A counterexample and a valid alternative |
| Cross-cutting change or substantive review | Sol high | Adjacent callers and failure paths |
| Ambiguous design, research or diagnosis | Astra high | Independent evidence worth the additional cost |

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

For OpenAI on Linux, compare the [starter policy](../assets/agent-models.json)
with the live inventory using [project recommendations](model-policy.md).
Astra needs `--astra-reason`. Check other providers directly.
