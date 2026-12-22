# Project model policy

On Linux the parent owns `.basaltwater/agent-models.json` and
`agent-model-results.json` in the primary checkout, including for linked
worktrees. Keep private inventories, prompts and raw evidence outside Git.

## Compare available settings

```bash
basaltw agent models init ~/repos/PROJECT --json
basaltw agent models recommend ~/repos/PROJECT visual_review --available SESSION_MODELS.json --json
basaltw agent models recommend ~/repos/PROJECT review --available T3_CAPABILITIES.json --provider anthropic --json
basaltw agent models recommend ~/repos/PROJECT review --available T3_CAPABILITIES.json --provider google --json
```

Run `init` only for a new policy. It refuses to replace existing files.
Review changes against the [seed](../assets/agent-models.json).

Supply the active worker interface's inventory. For example

```json
[{"id":"claude-sonnet-5-6","efforts":["low","medium","high","xhigh"]}]
```

A representative Codex `models_cache.json` also works. For standalone
Antigravity, capture model slugs from the active CLI in a private temporary
file.

```bash
(
  inventory=$(mktemp) || exit
  trap 'rm -f -- "$inventory"' EXIT
  agy models > "$inventory" &&
    basaltw agent models recommend ~/repos/PROJECT review --agy-models "$inventory" --json
)
```

`--agy-models` selects Google and uses the efforts in the listed Gemini
slugs. For a native run, use the corresponding slug with `agy --model`,
such as `gemini-4-carbon-high`, and record the base ID and effort separately.

For T3 pass the JSON result from `orchestrator_capabilities`. When multiple
Codex, Claude, or Antigravity providers can run children, or a list mixes their
IDs, pass `--provider openai`, `--provider anthropic`, or `--provider google`.
When several instances use the same driver, pass
`--provider-instance INSTANCE_ID` with the exact `providerInstanceId` from
the intended instance. Check for truncated results and the reviewed options:
Codex `reasoningEffort` with `serviceTier` `default`,
Claude `effort` with `fastMode` `false`, or Antigravity `thought_level` (no
separate service-tier option). Partner models such as Claude IDs inside a T3
Antigravity catalog are skipped when `provider` is `google`; `--provider
anthropic` matches a child-capable `claudeAgent` instance. A public model list
alone cannot establish access.

## Interpret a recommendation

- Read `selection`. Null returns nonzero. Check tools, modality and inherited
  options. The selector launches nothing. It excludes nonstandard service.
  Include Astra or Fable only with a specific `--premium-reason`.
- `route` is the task's starting family and minimum effort for `provider`:
  the top-level pair for one provider, `routes` for the others. Fallbacks stay
  with that provider. Luna and Terra can each fall back to Sol, then
  justified Astra. Haiku falls back to Sonnet, Opus, then justified Fable.
  Helium and its predecessor Hydrogen substitute for each other, then fall
  back to Neon and Carbon (Carbon does not require `--premium-reason`).
- With sparse evidence, try the lowest supported effort meeting the task
  minimum.
  Compare estimated cost, then effort. `preferred` breaks provisional ties.
  `trial_candidates` have too few recent results to qualify.
- Proven settings across eligible roles and efforts compete on cost per
  initial acceptance, including failures. The default screen is three
  recent samples and 80% acceptance. Require more for consequential work.
  If any proven cost is missing, the comparison uses estimates throughout.
- Estimates cover one Standard API request at the task's expected token counts.
  Above `above_input_tokens`, `long_context` rates apply to the entire
  request. `base_only` means no tier supplied. For Antigravity, the Gemini
  Developer API rates give a comparison baseline. Check the active plan for
  quota, credits, and billing. Account for caching, tools, reasoning and retries
  when recording actual costs.

## Compare guidance depths

```bash
basaltw agent models recommend ~/repos/PROJECT visual_review --available SESSION_MODELS.json --guidance brief --json
basaltw agent models recommend ~/repos/PROJECT visual_review --available SESSION_MODELS.json --guidance guided --json
```

`--guidance` applies once. Otherwise task guidance takes precedence over
model guidance. Policy, history and token assumptions stay unchanged. Check
`guidance_override` and pass [selection.guidance](session-context.md#choose-guidance-depth).
For `unspecified`, start brief.

If selection changes, check `below_acceptance` for recent first passes,
sample count and required rate. Report any shortfall and note the temporary
override. Hold model and effort fixed for a matched trial.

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

Reports include older results, grouped by task, evaluation, exact ID, effort
and guidance. Unlabelled runs stay unspecified. Change `evaluation` when
the prompt, checks or environment change materially.

## Adapt to newly available models

Inspect `refresh_required`, `uncatalogued_models` and `stale_models`. Check
live options, release date, official model card, rates and
[data retention](https://github.com/bluehexagons/basaltwater/blob/main/docs/agents/agent-context-cost.md#moving-from-claude-55-to-56).
Add reviewed IDs with role, guidance, efforts, prices, source and
`verified_on`. Recheck before the 30-day default expiry. Compare the latest
generation with the incumbent on identical tasks, including failures in the
90-day default window. Retest effort too: results stay with their exact model
ID because one level can mean different work on each release. Move `preferred`
to the new ID so it leads untested choices. Record any reason for retaining
an older model.

An older policy without Anthropic or Google entries selects only the providers
it already defines and lists added IDs as uncatalogued. To add one, review the
seed's models for that provider and each task's `routes.anthropic` or
`routes.google`, then copy them. A Claude Code alias can move to a new release
before the catalog does.
