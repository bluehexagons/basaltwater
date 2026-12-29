# Credential rotation

Inspect credential status from the controller. Start a login only when the
user requested authentication or recovery:

```bash
basaltw agent auth status HOST USER --json
basaltw agent auth login HOST USER
```

`basaltw agent auth login` handles Codex only. It defaults to a separate
ChatGPT subscription session on the target.
Use the session's approved private channel for device authorization. The
user completes sign-in. Keep codes out of chat and evidence.
`--open-browser` optionally opens the page on the controller. The controller
needs no Codex installation. API-key mode requires `--method api-key` and
warns that API usage is separately billed, outside the ChatGPT subscription.
Use a hidden prompt, protected `--api-key-file`, or `--api-key-stdin`; never
print secrets or put them in arguments or repositories.

Setup with `--agent-auth login` preserves or renews target credentials and
starts device authorization when recovery is needed from an interactive
terminal. Unattended setup reports the required login command. Daily and
boot maintenance continue to renew the target's own file-backed session.
Credential pulling is removed; do not share rotating subscription tokens
between VMs. `auth set` remains for explicit file imports for other tools,
including `--tool gh --file PATH` for a dedicated token.

Managed GitHub requests use the owning account's available credentials by
default. Check the target account and workspace before fixing a missing or
rejected credential. [GitHub credential sources](https://github.com/bluehexagons/basaltwater/blob/main/docs/agents/git-access.md#github)

For `--agent-config active` review [configuration exclusions](https://github.com/bluehexagons/basaltwater/blob/main/docs/agents/agent-authentication.md#non-secret-agent-configuration).
Check any skipped provider or permission settings on the target. Keep
secrets out of personal scripts, MCP arguments and instructions before copying.

## Claude Code

Run `claude auth status --json` privately as the target user. Match
`configDirectory` to the intended instance. Exit 1 with `loggedIn: false`
is expected before sign-in. Doctor checks installation and standard credential
file presence. Keep account details out of reports.

For requested login use T3's Claude Code provider settings or
`claude auth login` on the target. Keep codes in the originating prompt.
Check the account and billing route with `/status` before a test turn.
Use the [attended procedure](https://github.com/bluehexagons/basaltwater/blob/main/docs/agents/agent-authentication.md#claude-code-attended-testing).

## Antigravity

`basaltw agent auth status HOST USER --tool antigravity` inspects non-secret
environment, settings, admin-settings, BYOK-secrets, and T3 instance overrides
by name and path; `agent auth set` does not accept `antigravity`. For standalone
login state run `agy login --status` as the target user over SSH (keep output
private). For requested terminal login run `agy login --no-browser` as the
target user. T3 Code uses a separate isolated `GEMINI_HOME` per Antigravity
instance; check or complete its sign-in in T3 provider settings. See
[Antigravity CLI](https://github.com/bluehexagons/basaltwater/blob/main/docs/agents/agent-authentication.md#antigravity-cli).

## OpenCode Console

Check `opencode auth list --standalone` as the provider user on OpenCode 2.
For requested browser sign-in run
`opencode auth login opencode --method device --standalone`. The user approves
the matching code on the Console. Keep credentials private. Confirm the
saved login with `basaltw agent doctor --tool opencode`.

Free Zen models can work signed out. An expired API key can block them.
With authorization use `opencode auth logout opencode --standalone` to
select just that account before reconnecting. An expired key needs replacement
if API-key access is required. Leave other accounts intact. After migration
the database is authoritative and the old `auth.json` can be stale. Never
copy the database or export credentials to diagnose access.

## Private input in T3 sessions

When the active T3 tool supports it, use `request_secret` for needed private
input. Its default returns a one-use `secretRef` for a tool that accepts that
field, such as a webhook signature. For an authorized shell CLI, request
`delivery: "file"` and pass the returned owner-only file to its supported
credential-file/stdin interface. Read the value inside the consuming command
only if required; never print it, enable shell tracing, or place it in command
arguments. Do not copy it into chat, prompts, evidence, or source control.

Check the returned status. Declined, cancelled or timed-out input provides
no credential. Use a new request ID for an authorized retry. Check the live
schema for supported delivery methods and expiry. Keep temporary paths out of
durable prompts. To avoid asking again, [save the file](secrets.md#save-what-you-create). Arrange account-owned credentials for unattended work.
