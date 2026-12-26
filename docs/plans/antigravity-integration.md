# Google Antigravity integration

Opt-in [standalone Antigravity CLI setup](../agents/agent-authentication.md#antigravity-cli)
works with Debian agent profiles, CachyOS, Ubuntu WSL and native Windows
selections. Setup installs as the target user when needed and checks the
resolved `agy` version. Native setup and sign-in qualification varies by
platform.

## Signed-in T3 check

Selected Debian Supervised T3 turns passed with the standalone executable and
an existing Google sign-in, including reading installed skill references,
approval of scratch edits/tests and denial of a file creation. The check
used a manually configured skills manifest. Setup now delivers the selected
skills directly to `~/.gemini/config/skills` and removes the manifest an
earlier version generated. A personal `skills.json` can still take precedence
in `agy`; inspect `antigravity_manifest_present` in the skills manifest report
before interpreting discovery.

## Remaining qualification

- Exercise installation, saved refresh and discovery on native Ubuntu WSL2
  after restart, CachyOS KDE and fish, and native Windows 11 x64. Check T3 from
  the intended backend account.
- Verify attended SSH sign-in on a disposable Debian agent VM, the intended
  plan/quota and absence of unintended billing overrides. Exercise approval
  and denial in a scratch checkout and log out before retiring the VM.
- In [T3](../agents/t3-providers.md#gemini-through-antigravity), qualify
  signed-in skill discovery and a turn using the native skills directory
  alone. Qualify the managed runtime fallback and service restart separately.

Use the unmodified official runtime and the account holder's supported
sign-in. Account entitlements determine access and billing. Basaltwater task
workers remain Codex-only. [Antigravity terms](https://antigravity.google/terms/) · [CLI reference](https://antigravity.google/docs/cli/reference/)
