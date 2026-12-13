# Pricing evidence and context limits

[Context guide](agent-context.md) · [Override scope and approval](agent-context-overrides.md)

## Subscription and effective context limits

Check the model's native capacity, the active client and account window, and
the configured compaction target separately. Allow space for reasoning and
output. A large attachment, tool result or compaction request can exceed the
target. Check actual usage before increasing it.

Identify the billing route first. For a subscription check included usage and
credit terms. For an API or gateway check the exact provider, model, service
tier, region and treatment of cached input. Use the current terms for that
route when explaining cost. A provider's API table cannot establish a
subscription charge. [Model selection](agent-subagents.md)

## Managed defaults

The [setup policy](../../common/agent_context_steps.py) defines the following
defaults. Check [existing user preferences](agent-context-usage.md#what-setup-installs-and-configures)
and effective client settings before relying on them.

| Tool | Managed target | Interpretation |
| --- | --- | --- |
| Codex | `model_auto_compact_token_limit = 240000`, scope `"total"` | Counts the inherited prefix too. Native capacity stays unset and smaller model limits can still apply. |
| Claude Code | `autoCompactWindow` of 100,000 with `CLAUDE_AUTOCOMPACT_PCT_OVERRIDE` set to `"80"`. Sonnet 5.5 and Opus 5.5 have 200,000 windows. | Around 80,000 or 160,000 where the client supports proactive compaction. Check `/autocompact` and `/context` for aliases and older clients. |
| OpenCode | Up to 240,000 input tokens for reviewed OpenAI IDs with matching base rates. Otherwise up to 80,000 for eligible models. | Native input, context capacity and pricing tiers can reduce the target further. |

### OpenCode hook

The [provider hook](../../lib/opencode_context.py) in
`~/.config/opencode/plugins/basaltwater-context.js` works on OpenAI and
Anthropic text models already available after authentication. It adjusts
input limits in memory, leaving model availability, total capacity and
output limits intact. It makes no independent catalog or provider request.

- Explicit per-model `limit` settings or `compaction.auto: false` take
  precedence. Automatic compaction defaults on when unset.
- When input, output or cache rates rise at a reported context tier, the
  hook bounds input to 80% of the earliest such threshold. A reported
  `experimentalOver200K` increase caps input at 160,000. The client's own
  buffer can compact earlier. Unrecognized tier metadata fails explicitly.
- Setup checks for OpenCode 1.x from 1.19.0. Review a new major version's
  provider API before enabling it. Update through the owning package manager
  or `basaltw agent update --tool opencode` for a managed user installation.
- The private `.basaltwater-context-state.json` journal tracks ownership.
  Editing or removing the plugin opts out of managed refresh. Check custom
  config homes and plugin loading separately. Reload the provider backend
  for changed metadata or plugin code.

## Verified pricing boundaries

The [2026-11-17 review](https://github.com/bluehexagons/basaltwater/blob/d5fe5b51a01d8baefd407114bf4bf8d605f01d15/docs/agents/agent-context-cost.md#verified-pricing-boundaries)
records the model IDs, rates and thresholds used for that policy decision.
Treat these as historical evidence. The code's `_REVIEWED_OPENAI` entries
are comparison values for the OpenCode hook. Recheck provider terms for any
new cost estimate.

## Keeping pricing guidance current

1. Check `POLICY_VERIFIED_ON` and `POLICY_REVIEW_DAYS` in the setup policy.
   A future date or one more than seven days old triggers an advisory.
   Time alone changes no budgets. Reinstalling or fetching a new catalog
   cannot advance the review date.
2. Verify all reviewed IDs against the official [OpenAI API pricing](https://openai.com/api/pricing/),
   [Codex subscription terms](https://learn.chatgpt.com/docs/pricing) and
   [Anthropic pricing](https://platform.claude.com/docs/en/about-claude/pricing).
   Record dated evidence including thresholds, cache rates, input/output
   capacity, aliases and billing route. Recheck fallback headroom too.
3. Check the applicable [Codex controls](https://learn.chatgpt.com/docs/config-file/config-reference),
   [Claude settings](https://code.claude.com/docs/en/settings-reference#autocompactenabled),
   [Claude overrides](https://code.claude.com/docs/en/env-vars),
   [OpenCode schema](https://opencode.ai/config.json) and
   [provider implementation](https://github.com/anomalyco/opencode/blob/v1.19.0/packages/opencode/src/provider/provider.ts).
   Update code, tests, evidence and review date together only after verification.
4. Run `tests.test_agent_context` and `tests.test_agent_context_plugin`
   with Node.js available, then the [normal checks](contributing/checks.md).
   Use the relevant setup to reconcile unchanged owned settings. Verify the
   actual provider lifecycle and effective settings in the new session.
