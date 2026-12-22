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

Setup leaves compaction and input limits to each client and provider unless
an operator configured them. Refresh retires unchanged settings and plugins
that previous Basaltwater versions owned. Check the actual session and account;
provider defaults and available windows can differ from model API capacity.

| Tool | Effective default | Where to check |
| --- | --- | --- |
| Codex | Model and client choose the auto-compaction threshold. | Inspect effective config and the selected model's client window. |
| Claude Code | Client chooses the compaction window and threshold. | Run `/autocompact` and `/context`; model aliases and account limits can differ. |
| OpenCode | Provider input limits and the client's compaction buffer apply. | Inspect provider and OpenCode configuration, including explicit model limits. |

Existing running processes can retain old configuration. Reload or resume the
provider session using its supported controls; a separate CLI does not prove
an existing T3 thread changed. For migration ownership and custom preferences,
see [setup and ownership](agent-context-usage.md#local-ownership).

## Verified pricing boundaries

Reviewed **2026-12-13 UTC**. Use these figures to audit the
[starter estimates](../../common/agent_skills/basaltwater-subagents/assets/agent-models.json)
and cost estimates. Recheck live access and prices on a new release.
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
  compaction target separately. Keep included usage, credits and USD billing separate.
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
Native compaction can cross these pricing boundaries; larger conversations can
also consume more tokens even when per-token rates stay flat.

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

Check the official [OpenAI API pricing](https://openai.com/api/pricing/),
[Codex subscription terms](https://learn.chatgpt.com/docs/pricing),
[Anthropic pricing](https://platform.claude.com/docs/en/about-claude/pricing),
[Gemini API pricing](https://aistudio.google.com/docs/pricing) and
[Antigravity models](https://antigravity.google/docs/models) when advising on
cost or updating the model catalog. Record the review date and billing route;
provider pricing changes do not automatically change a client's compaction.
