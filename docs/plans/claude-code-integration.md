# Claude Code integration

Opt-in setup installs Claude Code, manages selected skills and settings, and
reports native authentication metadata. Attended Full access turns in T3 have
been verified with native subscription sign-in. Use [Claude Code setup](../agents/agent-authentication.md#claude-code-attended-testing),
[T3 provider guidance](../agents/t3-providers.md#claude-code-through-t3), and
the [T3 baseline](../agents/t3-qualification.md#verified-baseline).

## Remaining qualification

- On a disposable single-user setup, verify attended terminal sign-in and a
  coding turn using the intended account and billing mode. Confirm a fresh
  session after setup refreshes skills and settings.
- In T3 Supervised mode, test an approved edit, denied action and cancellation.
  Check the selected local provider instance and `CLAUDE_CONFIG_DIR`. Record
  native terminal and T3 outcomes independently.
- Keep OAuth on the target account and use the credential importer only for
  authorized transfers. Check API-key precedence and the intended billing
  source before account-backed tests. [Anthropic legal and compliance](https://code.claude.com/docs/en/legal-and-compliance) · [API key precedence](https://support.claude.com/en/articles/12304248-manage-api-key-environment-variables-in-claude-code)

## Experimental task gate

`--experimental-claude-tasks` saves explicit opt-in to future restricted
integration. `--no-experimental-claude-tasks` revokes it. The gate is separate
from `--claude`; every task entry point currently executes Codex only.

Any added executor needs a supported, authorized authentication and billing
route, explicit provider selection and fail-closed validation across CLI,
API, MCP, panel and worker. Keep consumer OAuth out of unattended jobs.
Preserve permission checks, deadlines, cancellation, cost bounds and recovery
receipts. Initial experimental qualification is offline only.
[Anthropic consumer terms](https://www.anthropic.com/legal/consumer-terms) · [Anthropic commercial terms](https://www.anthropic.com/legal/commercial-terms)
