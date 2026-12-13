# Project model policy and outcomes

Use this Linux workflow for [OpenAI selection](model-selection.md). The
parent owns the two non-secret project files in the primary checkout's
`.basaltwater/`. Linked worktrees resolve to that checkout. Stage only reviewed
policy and results if authorized. Keep installation state, private inventories,
prompts, source excerpts and credentials out of Git.

## Compare available settings

```bash
basaltw agent models init ~/repos/PROJECT --json
basaltw agent models recommend ~/repos/PROJECT visual_review --available SESSION_MODELS.json --json
```

Run `init` once. It refuses to overwrite `agent-models.json`. Compare an
existing policy with the [seed](../assets/agent-models.json) before editing.
For example, copy the `regression_design` task into older policies to track
test design separately from running named checks.
Supply the actual session's options in a private file, for example

```json
[
  {"id": "gpt-6.1-terra", "efforts": ["low", "medium", "high"]},
  {"id": "gpt-6.2-sol", "efforts": ["low", "medium", "high"]}
]
```

- Terminal Codex can use its `models_cache.json` when it represents the
  target interface. A public API list cannot establish worker access.
- For T3 use the target environment's structured `orchestrator_capabilities`
  payload. Scope `providers` to one child-capable Codex instance. Search and
  omitted results limit coverage. Verify the requested model separately.
  Use the selected `reasoningEffort` and set `serviceTier` to `default` where
  offered. Check inherited values before launch.
- Pass `--astra-reason` with a specific benefit to include Astra. The selector
  never launches workers. It excludes nonstandard tiers and unreviewed efforts.
  Null selection returns nonzero. Check live options and freshness first.

## Interpret a recommendation

- A task sets the minimum effort. Without proven results, consider the
  lowest supported effort meeting that minimum in the requested role.
  Luna and Terra can each fall back to Sol, then justified Astra. Sol can
  fall back to justified Astra. Check the actual tools and modalities.
  A model's `preferred: true` breaks provisional cost and effort ties.
- Pass [brief or guided instructions](session-context.md#choose-guidance-depth)
  from `selection.guidance`. Task `guidance` overrides model `guidance`.
  Missing settings give `unspecified`. Choose an appropriate brief yourself.
- Proven settings across roles and eligible efforts compete on cost per
  initial acceptance, including unsuccessful attempts. If any proven cost
  is missing, all use token estimates. The default threshold is three
  recent samples and 80% initial acceptance. This is a screening rule.
  Require stronger evidence for consequential work. Review sparse
  `trial_candidates` separately. When several provisional roles qualify,
  the lowest estimated cost wins, then the lower effort.
- Estimates use one Standard request with the task's expected input and
  output. Set both for the workload. A model's optional `long_context`
  supplies full-request rates strictly above `above_input_tokens`.
  `price_band: base_only` means no tier was supplied. Account separately
  for cache, tools, variable reasoning, multiple requests and subscription
  billing. Check capacity before sending a large request.

## Compare guidance depths

```bash
basaltw agent models recommend ~/repos/PROJECT visual_review --available SESSION_MODELS.json --guidance brief --json
basaltw agent models recommend ~/repos/PROJECT visual_review --available SESSION_MODELS.json --guidance guided --json
```

Each call filters evidence for all candidates at the requested depth,
overriding task and model defaults for that call. Check `guidance_override`
(`null` by default). Policy, history and token assumptions stay unchanged.
The chosen model or effort can differ. To test depth alone, hold both fixed,
use fresh sessions and score the first answers on the same private checks.
Confirm which instructions were read. Keep partial or unverifiable runs
in the trial notes. Report follow-ups separately.

## Record comparable results

```bash
basaltw agent models record ~/repos/PROJECT --task visual_review --model gpt-6.1-terra --effort medium --guidance guided --outcome accepted --validation 'Parent reproduced the clipping at the reported width' --json
basaltw agent models report ~/repos/PROJECT --json
```

Use `accepted` for a validated first result, `reworked` for corrections and
`failed` for unusable work or escalation. Record the next model separately.
Pass the actual `--guidance` to `record`. Omitting it uses project defaults,
even after a one-off recommendation. Log observed
`--attempts`, `--seconds`, `--rework-minutes` and `--cost-usd` across all
attempts for that outcome. Omit unknown measurements. Record zero only
when observed. Review known subtotals and sample counts for incomplete data.

`agent-model-results.json` keeps exact IDs, efforts, guidance, task classes
and evaluation versions separate. Older unlabelled runs remain unspecified.
Bump the task's `evaluation` for changed prompts, acceptance criteria,
platforms or harness behavior. Keep materially different tasks separate.

## Adapt to newly available models

1. Inspect `uncatalogued_models`, `stale_models` and `refresh_required`.
   Check release dates, official model cards, pricing tiers and the actual
   worker interface. An unknown ID may be newer or retired.
2. Add the exact ID after review. Choose a workload role from the seed,
   supported efforts, guidance, rates, official source and `verified_on`.
   Avoid inferring capabilities from names. Recheck after price, access
   or option changes and before the default 30-day expiry.
3. Compare a promising replacement on authorized representative work using
   the same fixture and criteria. Check correctness, time, retries and parent
   rework. Keep failures in the 90-day evidence window. Prefer the current
   generation unless a specific exception warrants retaining the incumbent.
   Report the reason. No Basaltwater release is needed for a new ID.
