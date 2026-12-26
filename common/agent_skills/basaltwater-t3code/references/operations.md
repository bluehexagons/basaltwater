# T3 providers and sharing

[Service logs and direct pairing](service.md) · [Server updates](updates.md)

## Provider updates and records

For one requested provider use **Settings → Providers**. For Codex, Claude
Code or OpenCode you can also use `basaltw agent update HOST USER --tool TOOL`.
Sidebar **Update all** spans
connected environments. Preserve the installer, including mise. Refresh
discovery, confirm the selected binary and version and verify a turn.

```bash
basaltw agent doctor --tool codex --capability t3code --capability host --record
```

Only Basaltwater updates automatically maintain its readiness and rollback history.

`t3 usage limits` prints the cached quota and reset times as JSON without
refreshing a provider. An entry under `accessRequests` in `t3 usage tokens` or
`t3 usage cost` needs the owner to turn on **Show in Usage** for that provider.

## Claude Code through T3

Run `basaltw agent doctor --tool claude --capability t3code` on the project
environment. Compare the executable and version with **Settings → Providers
→ Claude Code** there. A healthy service can show models and still require
[sign-in](../../basaltwater-agent-operations/references/credentials.md#claude-code).
For a signed-out check stop before sending a message.

Basaltwater installs skills under `~/.claude/skills`. A custom config
directory changes the login, settings and skills that Claude sees.
Compare `basaltw agent manifest . --capability skills --json` in the checkout
with the selected instance and its `$` skill picker. After authorized sign-in,
verify a fresh Supervised thread can read this reference and inspect the tool
result. [Attended checks](https://github.com/bluehexagons/basaltwater/blob/main/docs/agents/t3-providers.md#claude-code-through-t3)

## OpenCode through T3

Run `basaltw agent doctor --tool opencode --capability t3code` on the project
environment. Compare the running service, executable and version with **Settings
→ Providers → OpenCode**. Leave Server URL empty for the local helper.
Full setup with `--opencode` handles the managed Linux 1.x to 2.x migration.
An ordinary CLI update stays on its channel and leaves skills unchanged.

- [Sign-in](../../basaltwater-agent-operations/references/credentials.md#opencode-console)
  and model access are separate. Refresh provider status after account
  changes. Confirm the exact Zen (`opencode/`) or Go (`opencode-go/`) route.
  Keep billing changes explicit.
- For an authorized test use a supervised scratch thread. Ask for a short
  response, then request the native `skill` tool for `basaltwater-t3code`.
  Check the tool output against the installed entrypoint. A model list alone
  cannot confirm a working turn.
- From a checkout run `basaltw agent manifest . --capability skills --json`.
  OpenCode 2 reads `~/.agents/skills` ahead of `~/.claude/skills`. A personal
  `~/.config/opencode/skills` entry, a project `.opencode/skills` bundle or an
  explicit skills source can override it. Check skill policies too. Preserve
  personal overrides. Reload a stale agent session after its turn finishes.

[Provider checks and recovery](https://github.com/bluehexagons/basaltwater/blob/main/docs/agents/t3-providers.md#opencode-through-t3)

## Antigravity through T3

Run `basaltw agent doctor --tool antigravity --capability t3code` on the project
environment and `basaltw agent auth status HOST USER --tool antigravity` from
the controller to check `agy`, its version (1.5.1+ required, 1.5.22+
recommended and needed for `agy usage`), and any override names or paths.
Compare with **Settings → Providers → Antigravity**. T3 prefers a compatible
`agy` on `PATH` and otherwise offers a shared managed runtime.

- [Sign-in](../../basaltwater-agent-operations/references/credentials.md#antigravity)
  in T3 is separate from standalone CLI login; each instance uses an isolated
  `GEMINI_HOME` (`agent auth set` does not accept `antigravity`). For a
  standalone account, check `agy login --status` when `agy help login` lists it,
  or sign in with `agy login --no-browser`. Graphical Debian setup leaves the
  store alone unless `--antigravity-keyring` is selected with `--antigravity`;
  with Secret Service, verify the
  [unlocked collection](https://github.com/bluehexagons/basaltwater/blob/main/docs/agents/agent-authentication.md#linux-keyring-for-antigravity).
- Basaltwater installs skills under `~/.gemini/config/skills`. Check
  `antigravity_manifest_present` in `basaltw agent manifest . --capability skills --json`:
  a `~/.gemini/config/skills.json` can shadow `~/.gemini/config/skills` in `agy`
  1.5. `basaltw agent skills refresh` removes one that Basaltwater generated.
  Leave a personal manifest to its owner. Restart the session after a change.
- Servers listed in `~/.gemini/config/mcp_config.json` add up to 10 seconds to
  session startup and stop Antigravity from generating thread titles or commit
  messages while present (T3 falls back to another ready provider).

[Provider checks and recovery](https://github.com/bluehexagons/basaltwater/blob/main/docs/agents/t3-providers.md#gemini-through-antigravity)

## Additional providers

- [Codex](https://github.com/pingdotgg/t3code/blob/v0.1.18/docs/user/providers-codex.md) — check the selected instance's version, workspace settings, login,
  model and client support, including image tools. CLI login changes leave
  managed ChatGPT (Standard speed) intact. An **Account folder** shares config
  and sessions but has its own login. A separate **Config folder** isolates
  sessions.
- [Antigravity](#antigravity-through-t3) — Gemini models and optional partner
  models through Google's Antigravity runtime.
- [GitHub Copilot](https://github.com/pingdotgg/t3code/blob/v0.1.18/docs/user/providers-copilot.md)
  — native from 0.1.18 and off by default. The owner installs `@github/copilot`.
  It uses the `gh` login unless it has its own. Decline unencrypted login
  storage unless the owner accepts it.
- [ACP](https://github.com/pingdotgg/t3code/blob/v0.1.18/docs/user/providers-acp.md) — **Settings → Providers → Add provider → More agents**.
  Registry agents own authentication and sandboxing. Local commands take
  literal arguments. Both run on the environment host. Verify negotiated
  v2 preview or v1 capabilities for model options and import. Basaltwater
  manages only selected CLIs.

## Attention alerts

[Settings → General → Notifications](https://github.com/pingdotgg/t3code/blob/v0.1.4/apps/web/src/components/settings/NotificationSettings.tsx)
offers separate thread and focused-app alerts. Both default off. Leave the
choice to the owner. Completion, failure, input and approval alerts require
an open client and, in browsers, HTTPS and permission. Scheduling, wakeups
and receipts are separate.

## Connect device approval

A Connect-discovered route still relies on Connect sign-in. For independent
access use **Pair directly** while connected and verify **Sharing & access**.
Check the direct session separately from relay health.

- Initial linking and relay configuration require `relay:configure` on 0.1.11.
  Basaltwater's standard client grant includes `relay:write` for existing
  preferences and unlinking.
- On 0.1.15+ with a healthy background service, run `t3 connect --for you@example.com`
  as the service account with the owner's verified address. The owner matches the
  private code in **T3 Connect** in the account menu, or in the desktop
  notification, before adding the machine. Use `t3 connect request status`
  or `t3 connect request cancel`. For older hosts or host sign-in see
  [headless linking and restart](https://github.com/bluehexagons/basaltwater/blob/main/docs/services/device-pairing.md#t3-connect-management).
- Before enabling [device approval](https://github.com/pingdotgg/t3code/blob/v0.1.10/docs/user/remote-access.md#approve-new-devices)
  update older clients and review trusted devices. The owner selects
  **Sharing & access → Require approval for new devices**. Approve only an
  initiated, matching code from an existing device or the host. Use
  `t3 auth connect-device list`, `t3 auth connect-device approve CODE` or
  `t3 auth connect-device revoke CODE`. If device approval is disabled,
  a revoked device can reconnect via the account. Direct pairing, OAuth
  and root approvals are separate.

## Outside agents

For an authorized [OAuth MCP client](https://github.com/pingdotgg/t3code/blob/v0.1.10/docs/user/outside-agents.md)
use **Sharing & access → Use T3 Code in another app (MCP)**. The client
needs a reachable `/mcp` endpoint. Use HTTPS or host loopback. A cloud agent
needs a public route such as Connect. Revoke unused grants in the same panel.

1. With Connect sign into hosted T3 as the linked account. Check the app,
   return address and grant. Approve only an initiated request. **Use a
   sign-in code instead** opens the environment's page. Older wizard codes
   are single-use for five minutes.
2. Code-free approval there needs access-management permission and starts
   at **Read only**. Wizard codes retain the chosen grant. Other codes may
   default to **Auto** or a policy ceiling. Supervised and higher can start,
   message and stop threads. [T3-Mode-Limit](https://github.com/pingdotgg/t3code/blob/v0.1.4/apps/server/src/mcp/McpInvocationContext.ts)
   (`<runtimeMode>/<interactionMode>`) can narrow OAuth only. Injected sessions ignore it.
3. Use **Read only** for discovery. Supply `projectId` or `threadId` explicitly,
   `allProjects: true` for environment-wide listing. For an authorized new
   thread use `t3_thread_launch` then `t3_thread_wait` or `t3_thread_read`.
   Delegation, interactive preview, secret and device tools require an agent
   in a T3 thread.

## Guest links

Review messages, attachments, reasoning and command output before sharing.
For one requested thread the owner enables [Guest links](https://github.com/pingdotgg/t3code/blob/v0.1.10/docs/user/guest-links.md)
in **Settings → Labs** on the Connect host. **Share with guest** grants one
browser 24 hours. The owner sends or dismisses guest messages and files.
**Stop sharing** revokes access.

## Linked environments

Use **Settings → Environments → Linked environments → Link** or
`t3_environment_link` for a requested machine. Older peers may need Labs.
Approve only the intended access. Keep codes out of chat and preserve TLS
and source restrictions. Setup creates no links.

The initiating server needs reachability and trust for the peer's `/mcp`.
It stores the credential. Link and caller modes both apply. Below full
access links modify only threads they started and skip project setup.
[Remote execution](../../basaltwater-subagents/references/t3-orchestration.md#linked-environments)

Compatible peers renew in use. After 30 days idle or with an older peer
[link again](https://github.com/pingdotgg/t3code/blob/v0.1.16/docs/user/remote-access.md#link-another-environment).
**Forget** removes the local credential. Revoke the peer grant in its
**Sharing & access**. Verify remote work separately even if access stops.
