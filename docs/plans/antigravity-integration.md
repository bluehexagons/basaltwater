# Google Antigravity integration

## Status

Google moved consumer Gemini CLI access to Antigravity CLI (`agy`). Eligible
personal accounts can use free or paid plans. The account's entitlements
determine its quota and model catalog. Gemini Code Assist Standard and
Enterprise and separately billed API access have their own paths.
[Google's migration announcement](https://developers.googleblog.com/an-important-update-transitioning-gemini-cli-to-antigravity-cli/) · [Antigravity plans](https://antigravity.google/docs/plans)

Basaltwater supports opt-in [standalone CLI setup and version checks](../agents/agent-authentication.md#antigravity-cli)
on Debian agent profiles, CachyOS, Ubuntu WSL, and native Windows.
Use [T3 setup and sign-in](../agents/t3-providers.md#gemini-through-antigravity) for
Antigravity in T3 threads.

In an Ubuntu 24.04 x64 container, the WSL profile's target-user installer
installed `agy` 1.5.28. Saved selection replay reused the executable, and
the installed `basaltw agent doctor` reported its version. This verifies
Ubuntu userspace. Native WSL2, KDE, Windows 11 and standalone sign-in
remain separate acceptance checks.

## Signed-in T3 check

On 2026-12-14, after a Debian 13 amd64 setup rerun at `9efed8ec`, the
Basaltwater doctor passed its Antigravity CLI and T3 service checks. Both
live T3 Code 0.1.16 sessions ran the standalone `agy` 1.5.30 executable.
T3 reported `gemini-4-hydrogen-low` for all four completed turns.

- The first Supervised scratch thread returned a test phrase and used it
  correctly in a follow-up. The 15 skill names it listed matched the
  service user's manually configured Antigravity manifest.
- A second Supervised scratch thread returned the expected fresh response.
  Two successful file reads confirmed access to the installed T3 skill
  and its operations reference. Gemini identified the supported updater
  tools and the standalone diagnostic command.

Neither thread requested additional Google verification during this check.
The test used an existing sign-in and left it intact. It did not exercise
enrollment, sign-out, a service restart or signed-in runtime fallback.

In a follow-up coding task, Gemini wrote regression tests against a scratch
copy of the Antigravity version parser, reproduced two failures, edited
the parser and passed all six tests. T3 requested approval for both edits
and both test runs. A separate denied file creation left no file behind.
The tool reported the denial even though T3 marked the turn complete.

## Setup-managed skills

Setup now installs the platform's bundles directly in
`~/.gemini/config/skills` whenever Antigravity is selected. The manifest
used in the earlier signed-in check is no longer needed.

In disposable Linux homes, [T3 Code 0.1.16's discovery function](https://github.com/pingdotgg/t3code/blob/v0.1.16/apps/server/src/provider/Drivers/AntigravitySkills.ts)
found all 14 skills for an Antigravity-only Debian coding VM, 15 with
additional providers and Godot web, nine for CachyOS with T3 desktop,
and five for Ubuntu WSL. An unselected Antigravity catalog yielded none.
Repeating the mixed case with a pre-existing manifest for the shared
catalog still returned 15 distinct skills from the native directory.
These checks exercised setup's skill steps and T3 discovery offline.
In a subsequent check with live `agy` 1.5.32, however, a legacy
`~/.gemini/config/skills.json` still took precedence over
`~/.gemini/config/skills` and caused Antigravity to load Basaltwater skills
from the manifest target (`~/.agents/skills`). Check
`antigravity_manifest_present` in `basaltw agent manifest . --capability skills --json`
and remove or trim an unneeded legacy `skills.json`.
Live Gemini turns with the new delivery path alone remain to be qualified.

## Model recommendations

The project policy supports Gemini 4 Hydrogen, Neon, and Carbon. It reads the
child-capable T3 `antigravity` inventory and matches each model's `thought_level`
options. The starter policy's costs use Gemini Developer API rates as a
comparison baseline. T3 sign-in and the selected Antigravity plan determine
actual access, quota, and billing. See [project model policy](../../common/agent_skills/basaltwater-subagents/references/model-policy.md).

## Initial scope

Setup preserves a working `agy` on the target user's PATH and runs Google's
installer as that user when the command is missing. Setup verifies the
resolved executable with `agy --version`. The opt-in survives saved replay,
and Antigravity alone satisfies agent and T3 provider selection on the
profiles that install it.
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

Use the native account, model and quota controls for attended terminal
sessions. For T3 sessions and delegation, use the selected environment's
live capabilities. Credential setup for Gemini API and Enterprise stays
with Antigravity or T3. Basaltwater task workers remain Codex-only.
[CLI command reference](https://antigravity.google/docs/cli/reference/)

## Acceptance

- Offline checks cover opt-in profile selection, dry runs, remote and saved
  replay, install-as-user and existing-executable cases, and version detection.
- Qualify signed-out install, saved refresh, and executable discovery on
  CachyOS KDE, Ubuntu WSL2, and native Windows 11 x64. Verify fish and the KDE
  desktop or user service on CachyOS. Verify the distro user and T3 backend
  after a WSL restart. Verify a fresh PowerShell and T3 desktop session on
  native Windows.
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
