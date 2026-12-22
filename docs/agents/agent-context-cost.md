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
| Claude Code | `autoCompactWindow` of 100,000 with `CLAUDE_AUTOCOMPACT_PCT_OVERRIDE` set to `"80"`. Sonnet and Opus 5.5 and 5.6 have 200,000 windows. | Around 80,000 or 160,000 where the client supports proactive compaction. Check `/autocompact` and `/context` for aliases and older clients. |
| OpenCode | Up to 240,000 input tokens for reviewed OpenAI IDs with matching base rates. Otherwise up to 80,000 for eligible models. | Native input, context capacity and pricing tiers can reduce the target further. |

### OpenCode hook

The [provider hook](../../lib/opencode_context.py) in
`~/.config/opencode/plugins/basaltwater-context.js` works on OpenAI and
Anthropic text models already available after authentication. It adjusts
input limits in memory, leaving model availability, total capacity and
output limits intact. It makes no independent catalog or provider request.

- The 2.x provider transform edits native templates before OpenCode applies
  explicit model limits. It skips templates with no usable context capacity
  and leaves compaction settings, Zen and Go untouched. The legacy 1.x hook
  skips explicit limits and models with automatic compaction disabled.
- When input, output or cache rates rise at a reported context tier, the
  hook bounds input to 80% of the earliest such threshold. A reported
  `experimentalOver200K` increase caps input at 160,000. The client's own
  buffer can compact earlier. Unrecognized tier metadata fails explicitly.
- Setup checks the [plugin API](https://opencode.ai/docs/migrate-v1/#plugins)
  by CLI version. The 2.x hook requires 2.5.1 or later. The 1.x hook remains
  available for legacy installations from 1.19.0. Use full Linux setup for
  the [major upgrade](../reference/cli-setup-services.md#opencode-upgrade).
- The private `.basaltwater-context-state.json` journal tracks ownership.
  Editing or removing the plugin opts out of managed refresh. Check custom
  config homes and plugin loading separately. Reload the provider backend
  for changed metadata or plugin code.

## Verified pricing boundaries

Reviewed **2026-12-13 UTC**. Use these figures to audit the
[starter estimates](../../common/agent_skills/basaltwater-subagents/assets/agent-models.json)
and OpenCode comparison values. Recheck live access and prices on a new release.
The [December 11 Codex release](https://learn.chatgpt.com/docs/changelog)
added GPT-6.3 Astra to its bundled defaults. A harness can carry a different
catalog and a project can retain a proven earlier choice.

### OpenAI

Figures per million text tokens in **input / cached input / output** order.
The first column links to API model limits. The last two columns use distinct
billing systems. [API Standard pricing](https://developers.openai.com/api/docs/pricing)
and [Codex credits](https://learn.chatgpt.com/docs/pricing#token-rates) exclude
plan-specific adjustments here.

| Exact model | Short API request, USD | Standard Codex credits |
| --- | --- | --- |
| [GPT-6.3 Astra](https://developers.openai.com/api/docs/models/gpt-6.3-astra) | 8 / 0.40 / 40 | 200 / 10 / 1,000 |
| [GPT-6.2 Sol](https://developers.openai.com/api/docs/models/gpt-6.2-sol) | 2 / 0.10 / 10 | 50 / 2.5 / 250 |
| [GPT-6.1 Terra](https://developers.openai.com/api/docs/models/gpt-6.1-terra) | 1 / 0.05 / 5 | 25 / 1.25 / 125 |
| [GPT-6 Luna](https://developers.openai.com/api/docs/models/gpt-6-luna) | 0.10 / 0.01 / 0.50 | 2.5 / 0.25 / 12.5 |

For older clients and proven project settings, [6.2 Astra](https://developers.openai.com/api/docs/models/gpt-6.2-astra)
and [6.1 Sol](https://developers.openai.com/api/docs/models/gpt-6.1-sol) match
their respective successors here. [6 Astra](https://developers.openai.com/api/docs/models/gpt-6-astra)
uses 10 / 1 / 50 USD and 250 / 25 / 1,250 credits.

- These API models list 1,050,000 total and 128,000 maximum output tokens.
  Above **272,000 input tokens**, the entire API request uses twice the input
  and cache rates and 1.5 times the output rate. A 272,001-token Sol prompt
  with 1,000 output tokens and no cache costs about $1.103 versus $0.554 at
  272,000. Check cache writes and other speeds separately.
- [Codex defaults](https://learn.chatgpt.com/docs/models) are 272,000 for
  GPT-6.3 Astra and 500,000 for GPT-6.2 Sol. Both support a configured
  maximum of 872,000. Inspect the selected client's actual window and
  compaction target separately. The managed 240,000 target can trigger
  earlier on either. Keep included usage, credits and USD billing separate.
  The API threshold alone cannot predict the subscription meter.
- [OpenAI's selection guide](https://developers.openai.com/api/docs/guides/model-selection)
  recommends Sol at medium effort for ordinary API work, Luna for repeatable
  tasks, Terra for visual navigation and Astra for complex design or diagnosis.
  Check supported values per client. The [6.3 API](https://developers.openai.com/api/docs/guides/latest-model)
  treats persistent reasoning separately from fixed effort. A picker may
  present both in one list. Preserve explicit choices and review time limits
  and cost before a long run.

### Anthropic

Opus and Sonnet 5.6 reviewed **2026-12-21 UTC**. Claude Code requires
[version 2.1.354 or later](https://code.claude.com/docs/en/model-config)
for these models; aliases and availability depend on the provider and account.
Refresh unchanged managed settings through setup and check the effective window
in the provider session. Existing project model policies need the new catalog
entries copied after review; setup does not replace them.

[API models](https://platform.claude.com/docs/en/models/overview) list 1M
context and 128K maximum output for these versions. [Global API rates](https://platform.claude.com/docs/en/about-claude/pricing)
in the same USD order include cache reads. Check cache duration and write
rates separately.

| Model | USD per million | Candidate use |
| --- | --- | --- |
| Fable 5.2 | 8 / 0.20 / 40 | Hard long-running work after an Opus trial falls short |
| Opus 5.6 | 4 / 0.20 / 20 | Trial for complex implementation and verification |
| Sonnet 5.6 | 2 / 0.10 / 10 | Trial for routine engineering with latency constraints |
| Opus 5.5 | 4 / 0.20 / 20 | Complex implementation and verification |
| Sonnet 5.5 | 2 / 0.10 / 10 | Routine engineering with latency constraints |
| Haiku 5.5 | 0.10 / 0.01 / 0.50 | Frequent classification or extraction |

Haiku 5.5 rises to 0.50 / 0.05 / 2.50 above **100,000 prompt tokens**,
including cache reads and writes. The other listed models have flat context pricing.
The 80,000 fallback allows headroom below the Haiku boundary. Fable retains
the conservative fallback pending a client-specific window change.

[API effort](https://platform.claude.com/docs/en/build-with-claude/effort)
defaults to high for Fable 5.2 and Sonnet 5.5, medium for both 5.6 models,
Opus 5.5 and Haiku 5.5.
[Claude Code](https://code.claude.com/docs/en/model-config) can send its
own medium setting. Check the actual runtime. Try high when
verification or ambiguous edge cases dominate. The [project selector](../../common/agent_skills/basaltwater-subagents/references/model-policy.md)
routes task classes to these families with `--provider anthropic`.

### Gemini

Reviewed **2026-12-16 UTC**. Check the selected provider and Antigravity plan
separately. The [Gemini API](https://aistudio.google.com/docs/pricing) quotes
Standard USD per million tokens, again in input / cached / output order. Output
includes thinking. These API models share a 1,048,576-token input and output
window; in [Antigravity](https://antigravity.google/docs/models), Gemini 4 Neon
uses up to a 512K context window. Check streaming and long-decode limits
separately. Hydrogen offers a free tier in Google AI Studio (check its data-use
terms); Carbon has no free tier.

| Model | USD per million | API thinking and trial use |
| --- | --- | --- |
| [Carbon](https://aistudio.google.com/docs/models/gemini-4-carbon) | 4 / 0.20 / 20 | Medium default, high for hard reasoning |
| [Neon](https://aistudio.google.com/docs/models/gemini-4-neon) | 3 / 0.15 / 15 | High default, medium for interactive coding |
| [Hydrogen](https://aistudio.google.com/docs/models/gemini-4-hydrogen) | 1.50 / 0.075 / 7.50 | High default, low for latency-sensitive work |

[Thinking levels](https://aistudio.google.com/docs/thinking) differ even within
Gemini 4. Neon and Hydrogen expose `xhigh` (`Extra` in the Antigravity UI)
while Carbon tops out at `high`. Google's automatic
[Argon to Carbon transition](https://aistudio.google.com/docs/models/gemini-4-argon)
took effect on December 15, 2026; record the resolved model when comparing
outcomes across an alias change. Starting January 12, 2027, Gemini API cache
writes on Gemini 4 models bill at 1.25x the service tier's base input rate with
a default 5-minute minimum TTL for the 95% (0.05x) read discount (unless opted
out per request). The [project selector](../../common/agent_skills/basaltwater-subagents/references/model-policy.md)
routes task classes to these families with `--provider google`.

## Keeping pricing guidance current

1. Check `POLICY_VERIFIED_ON` and `POLICY_REVIEW_DAYS` in the setup policy.
   A future date or one more than seven days old triggers an advisory.
   Time alone changes no budgets. Reinstalling or fetching a new catalog
   cannot advance the review date.
2. Verify all reviewed IDs against the official [OpenAI API pricing](https://openai.com/api/pricing/),
   [Codex subscription terms](https://learn.chatgpt.com/docs/pricing),
   [Anthropic pricing](https://platform.claude.com/docs/en/about-claude/pricing),
   [Gemini API pricing](https://aistudio.google.com/docs/pricing) and
   [Antigravity models](https://antigravity.google/docs/models).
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
