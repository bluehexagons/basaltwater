# Git access and authentication

This guide covers repository policy and HTTPS authentication for GitHub and
self-hosted Git servers. SSH login credentials are documented in
[SSH authentication](../operations/ssh.md).

## Declare the VM's Git policy

| `--git-access` | Intended behavior |
| --- | --- |
| `none` | No persistent authenticated Git access; public HTTPS clones still work |
| `read` | Repository work is intended to be read-only |
| `read-write` | Repository work may push changes |

This declaration controls Basaltwater behavior; it does not reduce the
provider token's permissions. Enforce least privilege at GitHub or the
self-hosted Git service.

Public repositories need no credential:

```bash
--git-access read \
--repo https://git.example.net/public/tools.git
```

`--repo` accepts an HTTPS repository URL without embedded credentials, a
query string, or a fragment. Use the authentication flows below for private
repositories; tokens in URLs can be exposed through command history and logs.

## GitHub

Basaltwater uses a credential on the first managed GitHub release lookup or
HTTPS source fetch, including public repositories. It checks `GH_TOKEN`,
`GITHUB_TOKEN`, then the current user's `gh auth token --hostname github.com`
in that order. Root-run refreshes and channel changes also try the saved
non-root setup account's login. The shell installer tries its target user's
login when run as root. These lookups run as the account that owns the login.
Repositories requested through `--repo` use the account that owns the
workspace. Setup can seed that account's login before cloning.
Windows uses the environment and the current user's GitHub CLI login.

For public reads, use a token with no added permissions or a fine-grained token
limited to public repository read access. The managed transports send the
token only to `https://api.github.com` for REST or `https://github.com/` for
Git, with redirects disabled. Unix clients use in-memory headers or mode-0600
temporary files that are removed after use. Windows REST headers stay in
process memory.

If no source resolves, Basaltwater warns once per run and uses anonymous
access. On HTTP 401 it names the rejected source and retries that request
anonymously once. Rate-limited requests keep their retry or backoff behavior.
`basaltw agent doctor --capability host` reports missing or rejected credentials.

A private GitHub repository configured on a setup target needs all of these:

- GitHub CLI selected by the profile or `--gh`;
- one GitHub auth source;
- `--git-access read` or `read-write`; and
- a token authorized for the repository.

```bash
--gh \
--git-access read \
--git-auth-file /run/secrets/agent-1/github-hosts.yml \
--repo https://github.com/example/private-project.git
```

Supported sources are `--git-auth active`, `--git-auth-file PATH`,
`--git-auth-token TOKEN`, `--git-auth-credential NAME`,
`--agent-auth-file gh PATH`, or the interactive token prompt. Select exactly
one. The active source seeds the active account's token from `hosts.yml` or
asks the controller's GitHub CLI for its stored token. Run setup as the
controller user to access that user's keyring.
GitHub CLI logins with expiring OAuth credentials stay on the machine where
you sign in. For a publishing VM, sign in on the VM from **Git & credentials**.
If setup itself needs private repository access, seed a per-VM token with
`--git-auth-credential` or `--git-auth-file`. See
[GitHub CLI authentication](https://docs.github.com/en/github-cli/github-cli/authenticating-with-github-cli#using-expiring-refreshable-tokens).

A file source may contain the active `github.com` account's `hosts.yml` entry
with a host-level `oauth_token`, or a one-line token. Basaltwater keeps the
active token and basic GitHub host settings. Authenticated GitHub setup
currently supports `github.com`. Use the managed origin flow below for another
HTTPS Git server.

To give each VM its own classic or fine-grained access token, save it with a
hidden prompt and select the named credential:

```bash
basaltw credentials set agent-1-github --service github --destination 10.23.0.50

basaltw setup agent_vm 10.23.0.50 agent --codex \
  --git-access read --git-auth-credential agent-1-github \
  --repo https://github.com/example/private-project.git
```

`NAME` is a workspace credential name, independent of the GitHub username.
Only that name is saved in the controller's setup configuration and reconstructed
command. Controller reruns resolve its current token from the same workspace.
A missing credential stops setup before target changes. A matching
`--credential NAME TOKEN` may supply or update the workspace value during setup.

Alternatively, use `--git-auth-token TOKEN` for transient command-line input,
or put a one-line token in a protected file and use `--git-auth-file PATH`.
Direct token values are omitted from saved setups and summaries, but your shell
and process list may still expose them. Explicit sources replace the profile's
active-controller-auth default without requiring controller-local `gh`.

Basaltwater stages tokens directly as a private `hosts.yml` entry, avoiding
`gh auth login --with-token` and its classic-token scope requirements. Fine-grained
tokens remain limited to the repositories and permissions selected at GitHub;
choose Contents read access for cloning and Contents write access for pushing,
as described in [GitHub's token permission guide](https://docs.github.com/en/authentication/keeping-your-account-and-data-secure/managing-your-personal-access-tokens#pre-filling-fine-grained-personal-access-token-details-using-url-parameters).
Other `gh` operations may require additional permissions. See the
[GitHub CLI authentication guidance](https://cli.github.com/manual/gh_auth_login)
for its fine-grained token limitations. `--git-access` never expands or reduces
the token's provider-side permissions.

On initial setup, Basaltwater appends a missing GitHub host entry without
removing other hosts. It preserves an existing selected entry on ordinary
reruns. When authentication succeeds, it runs `gh auth setup-git`.

Use `basaltw agent auth set HOST USER --tool gh ...` for deliberate
replacement. See [Agent authentication](agent-authentication.md) for status,
rotation, and file portability.

## Commit identity on each VM

Agent setup installs Git before applying credentials and copies the controller's
global `user.name` and `user.email` into missing target fields. This works even
when no GitHub credentials or agent configuration are copied. Only those two
public values are transferred; the complete `.gitconfig` stays on the controller.
Existing target identity is retained. An authenticated GitHub account can fill
remaining missing fields, including a GitHub noreply email when needed.

Set a different identity for a VM during setup or patch:

```bash
basaltw patch HOST USER --git-name 'VM Author' --git-email author@example.net
```

These explicit values replace the selected global fields and are saved in the
VM's controller configuration for reruns. A repository's own identity still takes
precedence. `--git-identity none` disables automatic controller/GitHub identity
seeding; explicit `--git-name` and `--git-email` remain supported. If neither the
controller nor GitHub supplies a complete identity, setup reports the missing
configuration instead of inventing an author or failing an otherwise usable VM.

The web panel's **Git & credentials** page edits the VM account's commit identity.
On HTTPS panels it starts GitHub CLI browser sign-in or saves, replaces, and
removes a manually managed GitHub token.
Panel edits apply immediately; explicit controller overrides still apply on
future setup reruns. See [web-panel account settings](../services/web-panel.md#git-and-credential-settings).

## Self-hosted HTTPS and Git LFS

Save the password in the workspace store, then bind its username to one exact
HTTPS origin:

```bash
basaltw credentials set agent-git --service git --destination https://10.23.0.40:3000

basaltw setup agent_vm 10.23.0.50 agent --codex \
  --git-access read-write \
  --git-credential https://10.23.0.40:3000 agent-git \
  --git-ca-certificate https://10.23.0.40:3000 \
    ssh://gitadmin@10.23.0.40/etc/nginx/ssl/10.23.0.40.crt \
  --git-lfs \
  --repo https://10.23.0.40:3000/team/project.git
```

`HTTPS_ORIGIN` contains only `https://`, a host or IP, and an optional port.
Paths, embedded credentials, HTTP, queries, and fragments are rejected. The
credential name must match the Git server username. Prefer a separate
least-privilege account for each VM or trust boundary.

The optional CA source can be a controller-local PEM bundle or an SSH URL.
Local files must be regular, non-symlink, at most 1 MiB, and not group/world
writable. SSH sources use strict host-key checking and non-interactive `sudo`
when required. Enroll and verify an unknown SSH host key first:

```bash
basaltw ssh-key enroll 10.23.0.40
```

Never bypass a trust failure with `http.sslVerify=false`.

The target receives a URL-scoped Git include and a mode-`0600` credential-store
file below `~/.config/basaltwater/git/`. The scoped helper leaves GitHub's `gh`
helper intact. Standard HTTPS and Git LFS use the same origin credential.
The store contains plaintext passwords or tokens; the hardened Codex and
Claude Code policies deny reads of `~/.config/basaltwater/git/credentials`. Helper filenames are
shell-quoted before Git config escaping, including for homes containing spaces.

Setup writes and removes this configuration as the selected target account,
using system Git and the account's standard global configuration. It refuses
mounts at or below the managed Git directory before changing files or the
Git include.

Updating the workspace password and rerunning setup rotates the managed
origin. Remove every Basaltwater-managed Git credential and private CA setting
with:

```bash
basaltw patch 10.23.0.50 agent --no-git-credentials
```

Removal rejects symlinks and directories owned by another user throughout the
managed path before changing the include. Cleanup stays anchored to opened
directories so a concurrent pathname replacement cannot redirect deletion.
It retains the empty managed directory to avoid removing a concurrent replacement.

## Troubleshooting

| Symptom | Check |
| --- | --- |
| Private GitHub clone fails | `gh` selection, one auth source, token repository access, and `--git-access` |
| Active GitHub source is missing | Install and authenticate `gh` on the controller, or use a protected file |
| Self-hosted authentication fails | Exact origin scheme/host/port, matching workspace credential name, and server account permissions |
| Private CA fails | Source path, SSH host-key enrollment, non-interactive remote access, and the origin match |
| Git LFS fails while Git works | Confirm `--git-lfs` and that the same managed origin covers the LFS URL |

Keep tokens outside shell history and repositories. Use separate credentials
when VMs need independent scopes, audit identities, or revocation. See the
[Credentials overview](credentials.md) and
[Agent authentication](agent-authentication.md).
