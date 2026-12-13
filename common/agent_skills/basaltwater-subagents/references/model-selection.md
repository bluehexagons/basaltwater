# Cost-aware subagent selection

Check the active delegation interface and provider account. Respect the
requested model, billing route and project rules. Report unavailable choices.
Never enable overages, switch providers or silently downgrade. A listed model
can still lack child access, tools or a required option.

## Current workload choices

Look for the **latest available generation for the job**, even if it shipped
after these files. Check release notes and live options by exact ID. Keep an
older setting for a pin, missing capability, access limit or measured advantage.
Record why and what would change the decision.

| Work | Starting point for a trial | What to check |
| --- | --- | --- |
| Classification, extraction, named checks | Small model, medium effort, guided | Supply exact acceptance criteria and check omissions |
| Screen interpretation or desktop navigation | Visual model, medium, guided | Check each capture separately, target identity and recovery |
| Design regression tests or implement a scoped change | General coding model, medium, brief | Try a plausible faulty implementation and a valid alternative |
| Cross-cutting code or substantive review | General coding model, high, brief | Adjacent callers, failures and counterexamples |
| Ambiguous design, research or diagnosis | Strong reasoning model, high, brief | Independent evidence and a concrete advantage |

Use `bounded_test` for specified cases and `app_validation` for scripted
checks. Use `regression_design` when the worker must find missing cases.
Use `visual_review` when success depends on reading the screen. For a
matched screenshot pair, try a brief assignment with the reference identity
and required checks. Reserve live navigation for a worker with the right tools.

Try low effort for repetitive work with reliable checks. Increase to high or
`xhigh` for a hard dependency, competing hypotheses or expensive mistakes.
First fix missing evidence, tools and unclear instructions. More reasoning
cannot restore them. Match [guidance depth](session-context.md#choose-guidance-depth)
to observed needs separately from effort.

## Check settings and cost

- Read the actual option names, defaults and inheritance rules. Codex can
  inherit parent effort when no model was specified. A model change can reset
  effort. Claude Code, its API and a hosting tool may each default differently.
  Verify the worker's effective options and Standard service.
- Compare accepted results, retries, elapsed time, allowance and parent rework.
  Count the cost of repeated history for every worker. Keep unobserved costs
  unknown. Check credit terms, remaining allowance and reset time before
  considering additional spend.
- For specific current examples see [dated rates, context and effort](https://github.com/bluehexagons/basaltwater/blob/main/docs/agents/agent-context-cost.md#verified-pricing-boundaries).
  Recheck the relevant provider and surface before relying on a dated rate.

## OpenAI selector defaults

On Linux, `basaltw agent models` compares a supplied inventory with project
policy. The [starter policy](../assets/agent-models.json) maps the rows above
to Luna, Terra, Sol, Sol and Astra roles. Astra needs `--astra-reason`.
Use the [pilot results](https://github.com/bluehexagons/basaltwater/blob/main/docs/testing/skill-trials.md)
to design [project trials](model-policy.md#compare-guidance-depths).
Handle other providers directly through their own interfaces.
