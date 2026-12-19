# GitHub credentials by default

Hosts behind a shared public IP also share GitHub's anonymous request limit.
One host can exhaust that quota for setup, refresh and release checks across
the network. This plan makes authenticated access the default for managed
GitHub release lookups and source fetches, with a warning when anonymous
access is needed.

## Policy

- Use a credential on the first request. Never start anonymous and add a
  credential after a failure or rate limit.
- Anonymous access is allowed only when no credential resolves. The caller emits
  one clear warning per run naming the missing credential source, and readiness
  checks report the same condition.
- A credential that GitHub rejects (HTTP 401) is reported with an actionable
  message. That call continues anonymously once so a stale token cannot block an
  install. The warning stays visible and readiness checks flag the token.
- An authenticated rate limit (HTTP 403 or 429) keeps the existing
  `GitHubRateLimit` handling. Do not fall back to anonymous, which has a lower
  limit and spends the shared network allowance.
- Send a token only to `https://api.github.com` (REST) and
  `https://github.com/` (git). Never send it to another host, over HTTP or
  across a redirect.
- Never put a token in argv, logs, errors, saved setups or the repository.

## Credential sources

Resolve in this order and cache the result for the process:

1. `GH_TOKEN`
2. `GITHUB_TOKEN`
3. `gh auth token --hostname github.com` for the current user
4. When running as root, the setup account's login. Run
   `gh auth token --hostname github.com` as that account with privileges
   dropped and a clean environment (`HOME` set to its home), rather than reading
   its `hosts.yml` as root.

Setup seeds a `gh` login only for the configured non-root setup account
(`lib/agent_git_settings.py` operates only in that account's owned home).
Basaltwater does not create a root login, so root-run paths (`refresh`,
`channel_manager` mutation, system `install.sh`) would be anonymous without
source 4. Source 4 is therefore the main route for those paths, not an edge
case.

Find the account without new configuration:

- `refresh` and `channel_manager`: the saved setup's `username`. When it is
  `root`, setup used the `basaltwater-web-panel` requester for the privilege
  broker, which has no login. In that case there is no source and the warning
  applies.
- `install.sh`: `TARGET_USER`, which comes from `SUDO_USER` and is already
  passed to the setup run.
- Skip source 4 when the account is missing, has no login, or its home fails the
  ownership and symlink checks in `lib/agent_git_settings.py`.

Recommend a token with no permissions (or a fine-grained token limited to
public repository read access) for the setup account. The calls only read
public data, so a narrow token gives the full rate limit with little exposure.

### Why not a dedicated non-root account

The token is already held by a non-root account, and root reads it through the
privilege-dropped lookup above. A further dedicated account would add nothing:
root can read any token, and the exposure comes from token breadth, which a
narrow token addresses directly.

## Mechanisms

### REST (api.github.com)

New `lib/github_api.py` resolves the credential and applies it.

- curl callers pass the header through a 0600 temporary file (`-H @file`) that
  is removed afterward. urllib callers set the header in memory.
- The helper adds the header only when the URL host is `api.github.com` over
  HTTPS. Other URLs pass through unchanged.
- It exposes the resolved source name (never the value) for warnings.

### Git (github.com)

A credential helper runs only after a 401, so public repositories would stay
anonymous. Send the credential proactively instead.

- Write a 0600 temporary git config with
  `[http "https://github.com/"] extraHeader = Authorization: Basic <base64 of x-access-token:TOKEN>`.
  This extends the pattern in `lib/build_source_credentials.py`.
- Scope by URL prefix so the header applies only to github.com. Redirects stay
  disabled (`http.followRedirects=false`) so it cannot follow a redirect to
  another host.
- Isolated paths keep `GIT_CONFIG_NOSYSTEM=1` and every hardening flag in
  `trusted_git_command` and `source_git()`, and point `GIT_CONFIG_GLOBAL` at the
  temporary file instead of `/dev/null`. The file contains only the header.
- Plain-git paths keep the user's configuration and include the temporary
  header file through `-c include.path=<file>`. Git 2.47.3 loads that file
  alongside the existing global config. The plain Git paths narrow the header
  to the effective GitHub repository URL.
- `trusted_git_command` returns an argv, so add a context manager that yields
  the config path and let callers pass it in. Do not embed the token in the
  returned command.
- Keep `HOME` or `GH_CONFIG_DIR` available to the token lookup. `env -i` drops
  `HOME`, so resolve the token before entering the isolated environment.

### Windows

Add `windows/GitHubApi.Common.ps1` with `Get-GitHubApiHeaders`. It uses the same
source order, with `gh auth token --hostname github.com` when `gh` exists.
Pass the token only as an in-process `-Headers` value. Never set environment
variables, because `GitHubRunner.Common.ps1` and `Start-GitHubRunner.ps1`
deliberately strip `GH_TOKEN` and `GITHUB_TOKEN` from runner child processes.
`install.ps1` is a standalone bootstrap, so it carries a small inline copy.

## Inventory

| Surface | Today | Change |
| --- | --- | --- |
| `lib/release_management.py` `_request_releases` | Anonymous curl | REST helper header file |
| `scripts/check_guacamole_release.py` `read_url` | Anonymous urllib | REST header for the API URL only; `.sha256` download stays as is |
| `web/homebox_steps.py` `_request_json` | Anonymous urllib | REST header when not `local` and host is `api.github.com` |
| `lib/vendor_installer.py` nvm lookup | Anonymous | REST helper; verify the installer subprocess can import `lib` |
| `lib/runtime_source.py` `trusted_git_command` | Anonymous, isolated | Proactive scoped header, flags kept |
| `lib/refresh.py:173`, `lib/channel_manager.py` `_run_git` | Through `trusted_git_command` | Inherit; pass the config context |
| `install.sh` `source_git()` | Anonymous, isolated | Same header; temp file with `umask 077` and cleanup trap |
| `install.sh` non-system path, `lib/setup_common.py` clones | Plain git, anonymous for public repos | Proactive header, github.com scope only |
| `lib/build_setup_sources.py` `clone_repository` | Anonymous first, credentials on failure | Invert for github.com URLs: credentials first. Keep anonymous-first for other hosts, which may be private or self-hosted |
| `install.ps1:346`, `windows/Setup-GitHubRunner.ps1:62`, `windows/Capture.Pacing.ps1:46` | Anonymous `Invoke-RestMethod` | Windows header helper |
| Already authenticated | `lib/setup_releases.py`, `lib/agent_github.py`, `lib/publishing_github.py` and related `gh api` callers | No change |

Out of scope: asset downloads (`github.com/.../releases/download`, archives,
`raw.githubusercontent.com`). They are not REST calls and redirect to other
hosts, where a token must not follow. Gogs and other self-hosted forges are
unrelated.

## Tests

Mock token sources, runners and system calls. Use temporary directories and
fictional repositories.

- `tests/test_github_api.py` (new): source order, the privilege-dropped lookup
  for the setup account when running as root (and its skip conditions),
  host and scheme restriction, cache, and that the token appears in neither
  argv nor logs.
- Release checks: header file used, URL last in argv, temp file removed.
  Update `tests/test_release_management.py:260`.
- Git: every hardening flag still present, `GIT_CONFIG_GLOBAL` points at a file
  containing only the scoped header, no token in argv, helper absent when no
  credential, 401 handling, and no anonymous fallback on authenticated rate
  limit. Cover `test_runtime_source`, `test_refresh`, `test_channel_manager`,
  `test_install_script`, `test_install_bootstrap_sources` and the build-source
  tests.
- Credentials-first ordering in `clone_repository`, including that non-GitHub
  hosts remain anonymous-first.
- Homebox, guacamole and vendor installer lookups.
- Windows: update the `Invoke-RestMethod` mocks in
  `windows/tests/Run-CaptureTests.ps1` and `tests/test_github_runner_windows.py`
  for `-Headers`, and confirm runner child environments still carry no token.

Finish by running the suites above, lint and `git diff --check`, and report
failures as they are.

## Documentation

Update [Git access](../agents/git-access.md) and
[Credentials](../agents/credentials.md) with the source order, the two allowed
hosts, the missing-credential warning, that root-run paths use the setup
account's login, and the narrow-token recommendation. Remove this plan's status line when the work ships.

## Acceptance

- With a credential present, no GitHub request in the inventory is sent
  anonymously, including public clones and release lookups.
- With none present, each run prints one warning and the readiness checks
  report the gap.
- A token never reaches a non-GitHub host, argv, a log or a saved file.
- Authenticated rate limits do not fall back to anonymous access.
