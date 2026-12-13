# Cost-aware subagent selection

Use the active session's model catalog and delegation interface. If they
differ, only settings supported by both can run. Respect the user's selection,
provider constraints and existing project policy. Keep an unavailable choice
explicit. Never switch billing routes, enable overages or substitute a provider
to satisfy an automated recommendation.

## Current workload choices

Match the worker to its assignment. A large project can have a small extraction
task. A short change to shared state can require substantive review.

| Assignment | Evidence to seek |
| --- | --- |
| Extraction, classification, named checks | Test a low-cost setting on bounded inputs with a deterministic acceptance check. |
| Cross-file implementation, integration or review | Prefer settings with demonstrated first-pass correctness on comparable work. Include the cost of parent corrections. |
| Visual or specialist work | Check required modalities and tools. Compare actual renders, artifacts or end-to-end results on a representative task. |
| New model or higher effort | Identify an unmet need, run an authorized bounded comparison and record failures as well as successes. |

## Subscription cost and performance

Check the selected account's route, available allowance, reset window and
whether the requested model needs paid credits. Prefer included usage when
available. Compare accepted outcomes, elapsed time, retries, allowance and
parent rework under the same conditions. Keep costs unknown without telemetry.
API estimates and subscription use have different units. See the
[dated pricing and context evidence](https://github.com/bluehexagons/basaltwater/blob/main/docs/agents/agent-context-cost.md)
when pricing matters. Verify the relevant provider's terms before relying
on a dated rate.

## OpenAI selector defaults

On supported Linux installations, `basaltw agent models` compares project
policy with a **supplied** session inventory. It can neither discover nor
launch workers. Inspect the project's actual policy before relying on the
[starter policy](../assets/agent-models.json). Its task families are:

- Luna at `medium` for bounded classification, documentation and checks.
- Sol at `high` for coding and substantive review.
- Astra at `high` for specialist work with a specific `--astra-reason`.

The selector supports these OpenAI roles only. Keep other families and
providers outside its ranking. Verify exact IDs, efforts, service tiers and
freshness. A null selection needs inspection. Never advance a verification
date merely to clear a stale result.

Use Standard service by default. Keep explicit higher-cost exceptions outside
the selector's standard-service records. Check the worker's effective settings
including inheritance. When the interface requires a fresh context, send a
[bounded brief](session-context.md#pass-the-needed-context-explicitly).

See [project policy and outcomes](model-policy.md) for inventory formats,
recommendations, recording, evaluation thresholds and new-model trials.
