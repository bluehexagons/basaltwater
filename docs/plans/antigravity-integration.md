# Google Antigravity integration

## Status

Google moved consumer Gemini CLI access to Antigravity CLI (`agy`). Eligible
personal accounts can use free or paid plans. The account's entitlements
determine its quota and model catalog. Gemini Code Assist Standard and
Enterprise and separately billed API access have their own paths.
[Google's migration announcement](https://developers.googleblog.com/an-important-update-transitioning-gemini-cli-to-antigravity-cli/) · [Antigravity plans](https://antigravity.google/docs/plans)

Basaltwater supports opt-in [standalone CLI setup and version checks](../agents/agent-authentication.md#antigravity-cli)
on Debian agent profiles. Use [T3 setup and sign-in](../agents/t3-providers.md#provider-sign-in)
for Antigravity in T3 threads. Live account qualification is pending for both
paths.

## Initial scope

Setup preserves a working `agy` on the target user's PATH and runs Google's
installer as that user when the command is missing. Setup verifies the
resolved executable with `agy --version`. The opt-in survives saved replay,
and Antigravity alone satisfies Debian agent and T3 provider selection.
The installer uses Google's standard path, which T3 can also discover. T3
manages its own fallback runtime. Standalone updates and account state stay
with `agy`, with T3's sign-in and supported updates handled in T3.
[Google CLI installation](https://antigravity.google/docs/install/?tab=cli) · [T3 Antigravity provider](https://github.com/pingdotgg/t3code/blob/v0.1.15/docs/user/providers-antigravity.md)

## Google terms and Basaltwater scope

Google permits using the unmodified official Antigravity runtime through its
supported interfaces. This includes ACP, headless `agy -p`, and invoking it as
a tool or subagent from another harness. Section 6 prohibits using Antigravity
credentials or entitlements directly outside the official runtime, modifying
or bypassing the runtime, using it as a raw model proxy, and sharing, pooling,
or reselling individual entitlements across users.
[Antigravity terms](https://antigravity.google/terms/) · [Antigravity FAQ](https://antigravity.google/docs/faq/#can-i-use-antigravity-cli-headless-mode-from-another-harness-or-share-accounts)

Basaltwater's initial support covers attended terminal use, the existing T3
provider, and executable diagnostics. Basaltwater task workers, scheduled
prompts, cross-provider delegation, credential imports, Gemini API and
Enterprise provisioning are outside this implementation. Use native account,
model and quota controls for each session. [CLI command reference](https://antigravity.google/docs/cli/reference/)

## Acceptance

- Offline checks cover opt-in profile selection, dry runs, remote and saved
  replay, install-as-user and existing-executable cases, and version detection.
- In an attended disposable single-user Debian VM, install as the target user,
  sign in over SSH with an eligible account, run a Gemini turn in a synthetic
  repository, and confirm the chosen plan and quota in the native UI. Check
  the actual launch settings for an API or Cloud billing override, and keep
  Google One credit overage disabled for the test. Confirm a fresh SSH session
  can retrieve the credentials on `agent_vm_lite` without a desktop session.
  Select `default` mode and verify an edit approval and denial. Use `/logout`
  before retiring the VM. Keep raw auth output and account details outside Git.
  [SSH sign-in](https://antigravity.google/docs/ide/extensions/acp/#flags) · [Execution modes](https://antigravity.google/docs/cli/modes/)
- Qualify T3 separately on a supported environment. Verify both discovery of
  the standalone CLI and fallback to the managed runtime. Use T3's Google
  account sign-in, confirm the live Gemini catalog and a turn in Supervised
  mode, then sign out. Record exact versions and evidence type in the
  [coverage map](testing-coverage.md) after verification.
