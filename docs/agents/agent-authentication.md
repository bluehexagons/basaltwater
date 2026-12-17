# Agent authentication

Basaltwater manages Codex authentication through `agent auth login`. ChatGPT
subscription login is the default; API-key authentication is an explicit option.
Each VM owns its renewable session. The controller needs Python and SSH, but
does not need Codex, stored subscription credentials, or a graphical desktop.

## Authorize Codex on a target

From the controller, run:

```bash
python3 basaltwater.py agent auth login 192.168.0.44 agent
```

The command starts Codex's device authorization flow on the target and prints
a URL and one-time code. Open that URL in a browser on any trusted device and
enter the code. Device authorization must be enabled for your ChatGPT account
or workspace. Add `--open-browser` to open the page on the controller when a
browser is available. This still uses device authorization and does not require
a callback port or SSH tunnel. Fully unattended subscription sign-in is not
supported: the provider requires the account holder to authorize the device.

The target needs a recent Codex version with device-code app-server support.
The 0.175.0 schema still exposes device-code login. An offline check exercised
app-server initialization, config writes, and the unauthenticated account read
used by the login and maintenance helpers. Add `--key PATH` or `--port PORT`
for SSH settings. Host-key enrollment follows the usual strict SSH policy.
The target does not need an existing Basaltwater installation for this command.
[Codex CLI 0.175.0](https://github.com/openai/codex/releases/tag/rust-v0.175.0)

Authorization stages credentials privately on the target, then atomically
replaces `~/.codex/auth.json` with mode `0600`. It sets the user's
`cli_auth_credentials_store` to `file`, preserving unrelated TOML settings.
Cancellation, rejection, and timeout preserve the previous credential;
concurrent changes to credentials or config stop replacement. If installing
the credential fails, the command restores the previous config, preserving
its permissions and any config file replaced concurrently by another process.
The command waits at most 15 minutes for authorization and returns status 3 if
it cannot complete. Subscription tokens never cross SSH to the controller.
The controller sends its current login helper over SSH, so updating the
controller checkout also updates this command's target-side login logic.
An SSH disconnect cancels an incomplete authorization; normal completion stops
the disconnect watcher before the helper exits.

### Setup and recovery

`agent_vm_lite`, `agent_vm`, `agent_workstation`, and `agent_code_vm` default to
`--agent-auth login` when Codex is selected. Other Codex-enabled profiles can
select it explicitly. `--agent-auth active` has been removed; replace it with
`--agent-auth login` in existing commands.

Setup first retains or renews the target credential. If authorization is
needed and setup was launched from a terminal, it prints a device code and
continues after you authorize. This also recovers a copied session whose
refresh token was already used elsewhere. When input or output is redirected,
setup fails with the controller login command instead of waiting for a human.
Run that command and rerun setup. `--agent-auth none` disables this profile
default. A healthy existing API-key credential is also retained.

Credential pulling has been removed. An existing VM's subscription session
cannot serve as a reusable source of independent sessions for other VMs.
Authorize each target independently; do not copy rotating refresh tokens.

### Optional API-key authentication

**API-key usage is billed separately through the OpenAI API; it does not use
your ChatGPT subscription allowance.** Basaltwater prints this notice before
collecting an API key and never switches to API billing automatically.

```bash
# Hidden terminal prompt:
python3 basaltwater.py agent auth login 192.168.0.44 agent --method api-key

# A mode-0600 file owned by the controller user:
python3 basaltwater.py agent auth login 192.168.0.44 agent \
  --method api-key --api-key-file /run/secrets/agent-openai-key

# Or pass a secret-manager output stream with --api-key-stdin.
```

Keys travel through SSH stdin and are never command arguments or saved setup
values. A successful API-key login confirms storage, not provider acceptance
or available billing quota; it does not issue a billable model request.
Run subscription login again to switch back to your ChatGPT account.

See OpenAI's [authentication guide](https://learn.chatgpt.com/docs/auth) for
account requirements and billing modes.

## Claude Code before sign-in

Run `basaltw agent doctor --tool claude` on the target. The CLI can be
healthy with `credential: false`. To check the native login privately, run
`claude auth status --json` as the intended user. Exit 1 with
`loggedIn: false` is the expected signed-out result. An error without
that JSON needs investigation. On Claude Code 2.1.268+ compare
`configDirectory` with the selected T3 instance. Avoid publishing the JSON
because it can include account details.
[Claude CLI reference](https://code.claude.com/docs/en/cli-reference)

For installation or connectivity issues run `claude doctor` from a trusted,
empty directory. It reads local settings without prompting and can contact
Anthropic's API and sign-in endpoints. Inspect the installation result
separately from account-dependent policy and Remote Control checks.

The Linux installer creates a new `~/.claude` with mode `0700`, including
when a capability delivers skills first. Existing directory modes are
preserved. Review permissions on an older installation before signing in.
See [T3 discovery](t3-providers.md#claude-code-through-t3) for the
service and skill checks.

## Claude Code attended testing

Select Claude explicitly; no coding provider is installed by default:

```bash
basaltw setup agent_vm HOST USER --claude --dry-run
basaltw setup agent_vm HOST USER --claude
basaltw agent auth status HOST USER --tool claude --json
```

As the account holder, open a terminal on the target as the intended user and
run `claude auth login`. If the command directs you to `/login`, run it inside
`claude`. Over SSH, open the link from the terminal in a local browser and
paste the one-time code back into the Claude Code prompt. Keep codes in that
prompt and OAuth sessions on their originating host. [Claude CLI reference](https://code.claude.com/docs/en/cli-reference) · [SSH sign-in help](https://support.claude.com/en/articles/14554922-claude-code-user-faq)

Run `claude auth status --text` in the target terminal to check the native
login. In Claude Code 2.1.318 or later, the `Sign-in` line shows the expected
end date when known. Run the check with the same `CLAUDE_CONFIG_DIR` as the
intended session. Use `/status` inside `claude` to confirm the account and
billing route before an attended turn in a synthetic repository. For a
subscription-only test, clear API credentials and profile, federation, cloud,
or endpoint overrides from the actual process environment and settings, and
disable plan usage credits for the test account. Exercise a read, one small
edit, approval, cancellation, and a new session after setup refreshes skills
and settings. Run
`claude auth logout` when retiring the disposable environment.
[Claude authentication](https://code.claude.com/docs/en/authentication) · [Plan usage credits](https://support.claude.com/en/articles/12429409-manage-usage-credits-for-paid-claude-plans)

Basaltwater auth status inventories the standard credential file and reports
the names of nonempty Claude credential, endpoint, config-directory, profile,
federation, cloud-platform and policy-folder overrides visible to its remote
SSH process. It also lists other sources that can replace the native login:

- credential and provider variables and settings such as `apiKeyHelper` in the
  selected `settings.json` and `/etc/claude-code` managed settings
- variables in `~/.t3/service.env`, the `t3code` user unit and its drop-ins,
  and `~/.config/environment.d`
- enabled T3 Claude instances with such variables, a custom config directory
  or launch arguments, and that directory's `settings.json`

`basaltw agent doctor --tool claude` reports the same files as a warning
without changing the tool's health. Both checks report only names and paths.
A source that cannot be parsed is listed as unreadable. Project settings,
server-managed settings, launch-argument contents and key helper output are
not inspected. A valid login can use a different path or credential store.
Keep native status output with account details private.
[Claude environment variables](https://code.claude.com/docs/en/env-vars) · [Claude settings](https://code.claude.com/docs/en/settings) · [Claude Code through T3](t3-providers.md#claude-code-through-t3)

Basaltwater's `agent auth login` command remains Codex-specific. Saved and
scheduled tasks remain Codex-only. Test Claude in an attended terminal
or T3 thread.

### Experimental task opt-in

Setup accepts `--experimental-claude-tasks` separately from `--claude`. The
flag records a saved opt-in for restricted Claude task integrations; it does
**not** enable a Claude executor in this release. Claude remains unavailable
for saved and unattended tasks, including in executor choices, with or without
the flag. Normal patches retain the choice; use
`--no-experimental-claude-tasks` to revoke it.

When opted in, every setup summary (including dry runs and saved reruns) warns
that support is **highly experimental and untested with live Claude**, with
basic offline code tests only. Any future executor needs a route Anthropic
permits for that use. Claude Console API usage is metered separately and can
draw from eligible monthly API credits. Live unattended or API-billed testing
requires a separate decision and budget.
See the [integration plan](../plans/claude-code-integration.md#experimental-task-gate).

## Antigravity CLI

To use `agy` in a terminal on a Debian agent host, select Antigravity during
setup. Setup reuses a working executable or runs Google's installer as the
target user. Native sign-in runs after setup, in the target user's terminal.

```bash
basaltw setup agent_vm_lite HOST USER --antigravity
basaltw agent doctor HOST USER --tool antigravity
```

For a standalone status check run `agy help login` first. On 1.5.31,
`agy login --status` checks the terminal account without starting login.
It can report a missing keyring and fall back to local storage. Check the
final login result separately from the T3 provider status. Keep the output
private and review the storage choice before signing in.

Over SSH, run `agy login --no-browser` as the target user, open the URL in your
browser, and paste Google's one-time code into the same terminal. Run `agy`
to start a session. If the command is missing in an already open shell, start
a fresh login shell or use the path reported by doctor. Doctor checks the
binary and version. Use the native UI to verify sign-in and inspect `/usage`.
[CLI installation and auth](https://antigravity.google/docs/install) · [CLI troubleshooting](https://antigravity.google/docs/cli/troubleshooting/#authorize-keyring-permissions)

To check for overrides that can redirect billing or sign-in without exposing
values, run `basaltw agent auth status HOST USER --tool antigravity` or
`basaltw agent doctor --tool antigravity`. Both leave credentials as managed
natively and unverified (run `agy login --status` in the target terminal for
the standalone login, and check T3 Code provider settings separately because T3
runs each Antigravity instance with its own `GEMINI_HOME` and isolated file
storage, setting `AGY_ACP_FORCE_FILE_STORAGE=1` and a placeholder
`SSH_CONNECTION` for `oauth-personal` when unset so profiles do not share one
keyring entry). Omitting `--tool` from `agent auth status` continues to check
only `gh`, `codex`, `claude`, and `opencode`.

The Antigravity source check lists names and paths only and does not change
doctor health. It reports:

- known auth or routing variables such as `GEMINI_API_KEY`,
  `GOOGLE_APPLICATION_CREDENTIALS`, and `AGY_LLM_GATEWAY_*` in the current
  process environment, `~/.t3/service.env`, the `t3code` user unit and its
  drop-ins, and `~/.config/environment.d`. The process is the local CLI
  for a local doctor check and the SSH command for remote auth status.
- active `modelProvider`, `gcp`, `useG1Credits`, `customModelsConfig`, and
  `sandboxProxy` keys in `antigravity-cli/settings.json`, plus `enableAdc` in
  `config/config.json` (under `GEMINI_HOME` or `~/.gemini`)
- whether `/etc/antigravity/admin_settings.json` is configured (non-empty) and
  whether `~/.config/antigravity/byok-secrets.json` exists (without reading it)
- enabled T3 `antigravity` instances with matching environment variable names,
  a non-default `authMethod`, a configured `apiKey` or GCP project/location, a
  custom `binaryPath`, or `customModels`

Unparseable, oversized, or non-regular files are reported as unreadable.
Setup also removes these Google and Antigravity auth/routing variables from the
environment passed to local setup or the SSH transport.

### Linux keyring for Antigravity

By default, `--antigravity` leaves system credential storage alone. The CLI
can still discover an existing keyring or fall back to local files. On a
graphical Debian agent (including `--rdp`), opt in to provisioning with
`--antigravity --antigravity-keyring`. For an existing Antigravity setup
use `basaltw patch HOST USER --antigravity-keyring`. An unrelated patch
preserves this choice. Use `--no-antigravity-keyring` on a patch to stop
provisioning. Removing Antigravity from the setup also clears the opt-in.
Selecting it again requires a fresh opt-in for keyring provisioning. These
changes leave installed packages, providers and stored tokens intact.

With the opt-in, setup checks for a Secret Service provider. Where one is missing, setup installs
`gnome-keyring`, `libpam-gnome-keyring` and `dbus-user-session`. It also fills
missing login support for an existing GNOME Keyring installation. The
`libsecret` library alone supplies only the client. Setup leaves an alternative
provider in place and skips installation if it cannot inspect an existing
user bus. Headless setups leave credential storage to the operator.

Start a fresh password-authenticated desktop session as the account that
runs `agy`. Debian's XRDP and LightDM login hooks can unlock the login
keyring with the matching password. An SSH key, automatic login or lingering
T3 service has no login password to supply. Setup never creates an empty
password, unlocks the keyring or moves existing tokens.
[GNOME login integration](https://wiki.gnome.org/Projects/GnomeKeyring/Pam)

Check the same session before signing in. The first command checks for a
running or activatable service. The second reads the lock state of the
default collection without requesting any secrets.

```bash
busctl --user list | grep -F org.freedesktop.secrets
busctl --user get-property org.freedesktop.secrets /org/freedesktop/secrets/aliases/default org.freedesktop.Secret.Collection Locked
agy login --status
```

Expect `b false` for an unlocked collection. If the collection is missing
or locked, use the desktop's keyring manager before continuing. Check for
file fallback separately from a signed-out result. Recheck after reboot
if you plan to work over SSH before any desktop login.

### Standalone sessions and T3

For standalone work that must survive automatic restart windows, set a
[maintenance hold](../operations/maintenance-holds.md#agent-maintenance-holds)
before starting the session. `basaltw agent context` and `basaltw agent manifest`
include `agy` when it is on PATH. If you installed it in a custom directory,
run `agy --version` from your login shell.

Antigravity manages its terminal credentials and native updates. If you only
need Antigravity for T3 threads, use the [T3 provider setup](t3-providers.md#provider-sign-in)
with its separate sign-in. Basaltwater's task worker and auth-file importer
have no Antigravity integration. [Antigravity scope and qualification](../plans/antigravity-integration.md)

See [CachyOS setup](../workstations/cachyos-install-options.md#antigravity-setup),
[Ubuntu WSL setup](../workstations/windows-wsl.md), and
[native Windows tool selection](../workstations/windows-tool-selection.md)
for the corresponding standalone setup and version checks.

## Supported files

| Tool | Target path |
| --- | --- |
| GitHub CLI (`gh`) | `~/.config/gh/hosts.yml` |
| Codex | `~/.codex/auth.json` |
| Claude Code | `~/.claude/.credentials.json` |
| OpenCode | `~/.local/share/opencode/auth.json` for initial seeding or legacy 1.x |

OpenCode 2 imports the initial seed into its private database. Setup skips
the seed when `opencode.db` already exists. After conversion the old file can
be stale and `agent auth set` refuses file rotation. Run
`opencode auth login opencode --method device --standalone` on the target
and approve the code in your browser to connect your OpenCode account.
A saved login alone does not establish Go access. Keep the database local.
It also contains session history.

These are the standard Linux target paths used by Basaltwater. An explicit
source file changes where Basaltwater reads credentials, not the target path.
Claude file rotation refuses a different `CLAUDE_CONFIG_DIR` visible to the
remote SSH process before writing anything. For a custom Claude home,
authenticate in the intended provider session and verify it with `/status`.

Selecting an agent tool does not create authentication. Select tools with
`--codex`, `--claude`, or `--opencode` and choose credentials separately:

```bash
--agent-tool gh --codex --opencode \
--agent-auth login
```

## Credential sources

Authentication defaults are independent for each provider:

| Provider | Default on agent VM profiles | Override |
| --- | --- | --- |
| Codex | Target-owned subscription login | `--agent-auth none`, explicit `--agent-auth-file codex PATH`, or `agent auth login --method api-key` |
| GitHub CLI | Active GitHub credentials on `agent_code_vm`; unselected on the other Debian agent profiles | `--git-auth active\|none`, `--git-auth-file PATH`, `--git-auth-token TOKEN`, `--git-auth-credential NAME`, or interactive token input |
| Claude Code | Native sign-in by the account holder on the target | Explicit `--agent-auth-file claude PATH` for files authorized for transfer |
| OpenCode | No automatic credential import | `--agent-auth-file opencode PATH`, or authenticate on the target |

Codex login and another provider's file import can be combined:

```bash
basaltw setup agent_vm HOST USER --codex --opencode \
  --agent-auth login --agent-auth-file opencode /run/secrets/opencode.json \
  --git-access read --git-auth active
```

A file overrides only its provider's default. An explicit Codex login and
Codex file import together are rejected. Removing Codex from the selected
tools disables its default login. `--agent-auth none` controls Codex login;
it does not disable explicitly selected provider files or GitHub credentials.

### Active GitHub credentials

`--git-auth active` reads GitHub credentials from the invoking controller user,
or the original user under `sudo`. Coding-agent active credential copying has
been removed, including `agent auth set --active` for Codex, Claude, and
OpenCode; that rotation option is limited to `--tool gh`.

For `gh`, Basaltwater uses the selected `hosts.yml` token. If GitHub CLI stores
the token in an operating-system keyring, Basaltwater asks the authenticated
controller-local `gh` command for it. This GitHub-specific flow is independent
of Codex subscription authorization.

### Specified files

Explicit files work when the controller has no local agent installation or
when each VM has a separate identity:

```bash
--git-auth-file /run/secrets/agent-1/hosts.yml
--agent-auth-file codex /run/secrets/agent-1/codex-auth.json
--agent-auth-file opencode /run/secrets/agent-1/opencode-auth.json
```

`--agent-auth-file` is repeatable. A source must be a regular non-symlink file,
must not be group- or world-writable, and must be no larger than 4 MiB. The
controller does not need the corresponding agent executable.

Named workspace credentials support a separate classic or fine-grained token
per VM. Use `basaltw credentials set vm-1-github --service github --destination vm-1.example` for a hidden prompt, then
`--git-auth-credential vm-1-github`. Only the name persists on the controller;
each rerun resolves its token from the selected workspace. `--git-auth-token
TOKEN` is transient command-line input. Both override GitHub's active-auth
profile default and use the same private `hosts.yml` payload as token files.
See [Git access](git-access.md) for examples and token permission guidance.

Do not combine sources for GitHub. GitHub authentication
must come from exactly one of `--git-auth`, `--git-auth-file`,
`--git-auth-token`, `--git-auth-credential`, `--agent-auth-file gh`, or the
interactive token prompt.

### Interactive setup

`--interactive` can prompt for tools, Git policy, auth sources, non-secret
configuration, and optional pairing. Hidden prompts keep tokens and passwords
out of process arguments. Automation should use protected files. Dry-run mode
does not prompt for or stage credentials.

## Explicit credential imports, status, and rotation

Explicit file imports install missing selected credentials at the
canonical path with mode `0600`. Ordinary reruns preserve existing mutable
credentials. The narrow
exception is a Codex target marked `refresh_required`, `refresh_due`, or
`expires_soon`: a staged, unambiguously current source may replace it. Setup
therefore consumes a supplied current credential before an overdue target's
access token expires, without requiring a separate `agent auth set` command.

If both files need renewal and the supplied ChatGPT refresh token differs from
the target's, setup first attempts to renew the supplied credential in a private,
temporary home on the target VM. It uses the target user's Codex executable and
installs the result only after successful renewal and a fresh metadata check.
Failure preserves the existing target credential. A target that becomes current
during the attempt is also preserved. Temporary files are removed afterward.
This applies to `--agent-auth-file codex PATH`;
the controller does not need Codex installed. Identical refresh tokens are not
tested as a separate recovery source.

Recovery accepts the runtime's managed `agent_payload` link into its private
setup workspace. It validates that workspace's location, ownership, and
permissions before reading; symlinks inside the payload or in credential
destinations remain rejected. Setup recreates the link on each run and removes
the uploaded payload afterward, so no manual link repair is needed.

Renewal rotates the staged session for use on the target. It does not update the
controller's copy or synchronize credentials with the source VM. Reusing that
session concurrently on another machine can invalidate its older copies.

Use `agent auth set` for every other intentional replacement:

```bash
basaltw agent auth status 192.168.0.41 agent-1 --json
basaltw agent auth set 192.168.0.41 agent-1 \
  --tool codex --file /run/secrets/agent-1/codex-auth.json
basaltw agent auth set 192.168.0.41 agent-1 --tool gh --active
```

Status reports installation, presence, ownership, permissions, age, and safe
Codex freshness metadata without displaying file contents, tokens, or account
IDs. Rotation replaces the selected target atomically. Inspect status before
replacing a credential.

## Portability and sharing

| Tool | Guidance |
| --- | --- |
| `gh` | A `hosts.yml` with an embedded token is portable. A keyring-only file is not; use authenticated `gh` on the source controller or a protected token file. |
| Codex | `auth.json` is file-backed, but ChatGPT OAuth state is renewable per machine. Do not use copies concurrently. Prefer independent login or a dedicated automation credential. |
| Claude Code | Sign in natively on each target for Claude.ai subscriptions. The file importer remains available for files authorized for transfer under the applicable terms. [Anthropic credential rules](https://code.claude.com/docs/en/legal-and-compliance#authentication-and-credential-use) |
| OpenCode | The JSON file can be copied, but use separate provider identities when independent revocation and audit are required. |

Sharing a static token means every VM has the token's full scope, provider
audit logs show the same identity, and one revocation affects every copy. Use
least-privilege, per-VM credentials where practical.

## Non-secret agent configuration

`--agent-config active` copies settings, instructions, skills, rules, aliases,
and extensions for selected tools. It excludes auth files and `gh` `hosts.yml`.
A setting that selects a keyring backend does not make a portable credential
file appear. Missing configuration is skipped.

For Codex, setup parses `config.toml` before transfer. It warns and skips
the entire file when it detects provider or login overrides, credential
fields, HTTP headers, embedded MCP environments or shell environment
assignments. Set up the intended provider and review permissions on the
target. A malformed file stops staging. [Codex configuration reference](https://developers.openai.com/codex/config-reference/)

Codex and OpenCode settings with URL fields containing user information,
query strings or fragments stay on the controller. Configure those endpoints
on the target. Review tokens embedded in URL paths and command arguments
yourself before copying.

Copied directories exclude `.env`, `.env.*`, `.npmrc`, `auth.json`,
`.credentials.json` and `hosts.yml` at every depth. Setup leaves Codex's
built-in `.system` skills and Basaltwater-managed bundles in the selected
skill catalogs to the target installers. It also removes known controller
Codex, GitHub and Google credential and configuration overrides from the
environment passed to local setup or the SSH transport.

For OpenCode, setup copies global JSON and JSONC settings, `AGENTS.md`,
agents, modes, commands, skills, themes, tools and personal plugins.
The transfer skips managed skill bundles under `~/.config/opencode/skills`
so old controller copies cannot override the refreshed shared catalog.
Check [personal overrides](agent-skill-access.md#opencode-2-overrides) on existing targets.
Generated dependencies, package files, managed context plugin state,
`auth.json`, `.npmrc` and `.env` files stay on the controller. Check custom
plugin dependencies on the target. Setup skips a settings file and warns
when it detects credential fields, headers, provider endpoints, TLS settings,
identity overrides or embedded environment settings.
It removes OpenCode key, auth, server password and
config overrides from the setup transport environment. Use the
[target sign-in and model checks](t3-providers.md#opencode-through-t3)
for Zen and Go. Legacy OpenCode file rotation replaces the entire
provider map, including unrelated accounts.

When copying Claude configuration, setup warns and skips the entire
`settings.json` if it detects a credential helper, forced login, a known
Claude account or endpoint override, or a credential-like environment key.
This keeps the target's existing settings intact. Review any skipped
permissions on the target before starting a session. The setup command
also drops known Claude authentication overrides from the environment
it passes to the local setup process or SSH transport.

This check cannot identify arbitrary secrets in hooks, plugins, instructions
or other copied files. Review the controller configuration before sharing it.
Omit `--agent-config active` for a clean attended test. Basaltwater installs
managed skills and context defaults independently.

T3 Code uses the target-side Claude Code login for its Claude provider. T3's
managed Antigravity provider has its own sign-in. Pairing state stays with the
T3 server. Browser cookies, website sessions, and T3-managed provider logins
are outside this copying flow. [T3 provider setup](t3-providers.md#provider-sign-in)

## Codex maintenance

Codex-enabled VMs receive a non-root daily maintenance timer with an additional
check after boot. It asks Codex to refresh file-backed ChatGPT authentication
only when safe metadata reports stale or uncertain state. It does not refresh
API-key auth.

The eight-day refresh interval is a local maintenance threshold, not a token
expiry date. When the cached access token has a future expiry, an overdue
refresh is reported as `refresh_due`: maintenance still attempts renewal, but
the age alone does not fail agent-update readiness. Expired tokens, or overdue
credentials with no readable expiry, remain `refresh_required`. These local
metadata checks do not establish whether the provider has revoked a token.

An explicit setup rerun performs the same bounded freshness check once after
installing or configuring Codex, before the managed agent update. This gives a
dormant VM a chance to renew its cached login before setup records post-update
readiness.

If Codex authentication fails:

```bash
basaltw agent doctor HOST USER --tool codex --capability host --json
basaltw agent auth status HOST USER --tool codex --json
```

Inspect `codex-auth-maintenance.service` when the timer is present. If the file
is invalid, lacks required refresh state, or remains stale after provider
rejection, run `basaltw agent auth login HOST USER` or rerun setup with
`--agent-auth login` from a terminal.

Maintenance explicitly selects file storage for its child Codex process and
checks the private credential file after the request, even when the selected
model provider returns no account. A newly current file counts as successful
renewal; a returned account alone does not. The user's Codex configuration is
not rewritten.

Transient refresh failures receive one automatic retry within the service's
two-minute timeout. Vendor stderr is drained in bounded memory, reduced to
fixed failure categories, and never copied into Basaltwater logs. Recognized
terminal failures (`refresh_token_expired`, `refresh_token_reused`,
`refresh_token_invalidated`, `invalid_grant`) are not retried. Setup with
`--agent-auth login` starts a fresh authorization after failed renewal; other
setup modes show sanitized maintenance output directly. If no usable replacement was supplied
and the provider has rejected the refresh credential, unattended renewal is
not possible; repeating the same rejected credential cannot repair it.

Maintenance also distinguishes `account_read_rpc_error` (with a numeric JSON-RPC
code when available), `no_account_returned`, `unexpected_account_type`, and
`invalid_account_response`. These account-response categories do not by themselves prove that
the provider rejected a refresh token. Provider response messages and account
contents are deliberately omitted from logs. A successful earlier timer run
may simply have occurred before the local refresh threshold; an inactive
oneshot service with exit status zero is normal.

## Security and lifecycle

- Keep sources in protected directories outside repositories.
- Credential source paths and payloads are not stored in setup history.
- Setup removes transient staged copies after success or failure.
- Use separate identities for separate revocation and audit boundaries.
- Revoke provider-side credentials when a VM retires or may be compromised.
- Do not distribute one renewable Codex ChatGPT session to concurrent VMs.

See [Credentials overview](credentials.md), [Git access](git-access.md), and
[Agentic coding security](agent-security.md).
