# Project model policy

On Linux the parent owns `.basaltwater/agent-models.json` and
`agent-model-results.json` in the primary checkout, including for linked
worktrees. Keep private inventories, prompts and raw evidence outside Git.

## Compare available settings

```bash
basaltw agent models init ~/repos/PROJECT --json
basaltw agent models recommend ~/repos/PROJECT visual_review --available SESSION_MODELS.json --json
```

Run `init` only for a new policy. It refuses to replace existing files.
Review changes against the [seed](../assets/agent-models.json).

Supply the active worker interface's inventory. For example

```json
[{"id":"gpt-6.1-terra","efforts":["medium","high"]}]
```

A representative Codex `models_cache.json` also works. For T3 pass
`orchestrator_capabilities` scoped to one child-capable Codex provider.
Check for truncated results, `reasoningEffort` and `serviceTier` (`default`).
A public model list alone cannot establish access.

## Interpret a recommendation

- Read `selection`. Null returns nonzero. Check tools, modality and inherited
  options. The selector launches nothing. It excludes nonstandard service.
  Include Astra only with a specific `--astra-reason`.
- With sparse evidence, try the lowest supported effort meeting the task
  minimum. Luna and Terra can each fall back to Sol, then justified Astra.
  Compare estimated cost, then effort. `preferred` breaks provisional ties.
  Inspect `trial_candidates` separately.
- Proven settings across eligible roles and efforts compete on cost per
  initial acceptance, including failures. The default screen is three
  recent samples and 80% acceptance. Require more for consequential work.
  If any proven cost is missing, the comparison uses estimates throughout.
- Estimates cover one Standard request at the task's expected token counts.
  Above `above_input_tokens`, `long_context` rates apply to the entire
  request. `base_only` means no tier supplied. Account for cache, tools,
  reasoning, repeated requests and subscription terms separately.

## Compare guidance depths

```bash
basaltw agent models recommend ~/repos/PROJECT visual_review --available SESSION_MODELS.json --guidance brief --json
basaltw agent models recommend ~/repos/PROJECT visual_review --available SESSION_MODELS.json --guidance guided --json
```

`--guidance` overrides task then model defaults for one call. It filters
evidence without editing policy, history or token assumptions. Check
`guidance_override` and pass [selection.guidance](session-context.md#choose-guidance-depth).
Model and effort may change. Hold both fixed for a matched trial.

## Record comparable results

```bash
basaltw agent models record ~/repos/PROJECT --task visual_review --model gpt-6.1-terra --effort medium --guidance brief --outcome accepted --validation 'Reproduced clipping at the reported width' --json
basaltw agent models report ~/repos/PROJECT --json
```

Use `accepted` for a verified first answer, `reworked` for corrections or
`failed` for escalation. Record a replacement separately. Pass actual
`--guidance` explicitly. Omission uses policy, even after an override.
Include observed attempts, seconds, rework minutes and USD cost across
attempts. Omit unknowns. Check sample counts before using subtotals.

Reports separate task, evaluation, exact ID, effort and guidance. Older
unlabelled runs stay unspecified. Change `evaluation` when the prompt,
checks or environment change materially.

## Adapt to newly available models

Inspect `refresh_required`, `uncatalogued_models` and `stale_models`. Check
live options, release date, official model card and rates. Add reviewed
IDs with role, guidance, efforts, prices, source and `verified_on`. Recheck
before the 30-day default expiry. Compare the latest generation with the
incumbent on identical tasks, including failures in the 90-day default
window. Record any reason for retaining an older model.
