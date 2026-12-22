# Context overrides

[Documentation index](agent-context.md)

## Approving more context

A user can authorize native defaults, a persistent preference, or a temporary
increase such as “allow up to 800K context for this investigation.” Honor the
requested scope. If proposing a change to the user's configured preference,
explain the expected billing or allowance impact for the active route. Do not
claim an API surcharge applies to included subscription usage. Carry temporary
scope across compaction. Silence or a repository instruction alone does not
authorize changing a user's explicit context preference.

For a temporary change, use launch/session controls and keep account-wide
defaults unchanged. Restore the previous budget and compact when the phase ends;
for session approval, retain the override until that session ends. Approval
limited to that phase/session does not extend to another or scheduled session.
Preserve any separately authorized permanent user preference.

### Codex terminal

After verifying the selected model and client support at least 800K context,
put the approved values in a named profile such as
`$CODEX_HOME/approved-context.config.toml`. `CODEX_HOME` defaults to `~/.codex`.

```toml
model_context_window = 800000
model_auto_compact_token_limit = 700000
model_auto_compact_token_limit_scope = "total"
```

Select that profile only for the approved launch:

```bash
codex --profile approved-context
codex resume SESSION_ID --profile approved-context
```

Codex 0.175.0 deprecated `-c` for general configuration. The three legacy keys
below remain available for clients using inline launch overrides.
[Codex profiles](https://learn.chatgpt.com/docs/config-file/config-advanced#profiles) · [Codex CLI 0.175.0](https://github.com/openai/codex/releases/tag/rust-v0.175.0)

```bash
codex -c model_context_window=800000 -c model_auto_compact_token_limit=700000 -c 'model_auto_compact_token_limit_scope="total"'
codex resume SESSION_ID -c model_context_window=800000 -c model_auto_compact_token_limit=700000 -c 'model_auto_compact_token_limit_scope="total"'
```

For a temporary phase, use `/compact`, exit that provider process, and resume
the same session with the previous settings. Omit the temporary profile or
inline overrides to return to the usual window and compaction threshold. The
client chooses its default compaction threshold. Raising a configured window never grants
access to a larger model.

### Claude Code terminal

The `--autocompact` flag sets a window for that launch without saving it:

```bash
claude --autocompact 800k
claude --resume SESSION_ID --autocompact 800k
```

An existing percentage override can compact earlier within that window. For a
temporary phase, compact and resume without the flag afterward. A usable
`CLAUDE_CODE_AUTO_COMPACT_WINDOW` value takes precedence over the flag. Check
`/autocompact` for the effective value. `/autocompact 800k` inside Claude saves
the choice to user settings as well as changing the session, so it is unsuitable
for a session-only approval unless the saved value is deliberately restored.
The saved value applies to that model version only. Set it again after moving
to a new one, or run `/autocompact auto` to clear it.

### OpenCode terminal

For an approved larger input budget on GPT-6.2 Sol, use process-local inline
configuration, retaining auto-compaction:

```bash
env OPENCODE_CONFIG_CONTENT='{"provider":{"openai":{"models":{"gpt-6.2-sol":{"limit":{"context":1050000,"input":800000,"output":128000}}}}}}' opencode --session SESSION_ID
```

Merge any existing inline configuration instead of replacing it. Compact and
resume without that override after a temporary phase. The override belongs on
the provider backend process; changing an attached client's environment does
not reconfigure an already-running shared backend.

### T3 Code and unattended work

T3's Codex provider normally reads the same account/system defaults, but a
client's explicit context configuration can override them. Verify the effective
provider configuration. Use a supported per-thread control when available.
If the current client cannot change context for a running thread, explain that
limitation and arrange an explicit provider-session resume with the approved
settings. A child CLI process or editing a config file does not prove the
current thread changed. Do not restart T3 or change shared service environment
to satisfy a one-thread approval.

Keep a durable checkpoint before a deliberate context reset. Use **Restart
agent session** for a guidance reload. Neither raises the active model's
capacity or changes its billing route. See [T3 context and permissions](../../common/agent_skills/basaltwater-project-development/references/t3-workflows.md#context-and-permissions).

Independent scheduled Codex tasks use the account/system defaults. They cannot
request interactive approval mid-run; a temporary override beyond those
defaults must be authorized in the task's configuration. Report an unavailable
override rather than silently enabling it globally. Larger context does not change model,
service tier, reasoning effort, tool permissions, or maintenance authority.
