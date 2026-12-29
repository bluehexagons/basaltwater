# GitHub runner operations and qualification

Use the [quick start](github-runner.md) for setup and registration. This reference
covers isolation, troubleshooting, replacement and live qualification.

## Installation details

The operator account is separate from `basaltwater-runner`. The service account
has a locked login shell, a dedicated non-root primary group, no supplementary
groups in the account database, no sudo and no Docker access. The systemd job
service explicitly grants `SupplementaryGroups=basaltwater-builds` to access the
shared coordinator lock; its job processes inherit that group. Docker is not
installed. Optional managed builds and webhook intake can
share host capacity on server_lite/server_web. Setup selects the latest
supported stable Linux x64 `actions/runner` release and checks GitHub's
published SHA-256 before extraction. Native runtime libraries and
CA certificates are installed from Debian packages. Provide outbound HTTPS
access to GitHub and its runner/action download endpoints.

The token crosses SSH in the private expiring setup payload, outside the
installed source archive. Registration runs unprivileged and receives the token
through a short-lived process environment. Registration diagnostics use volatile
`/run` storage and vendor output is discarded. Neither token nor local source path
is included in saved setup commands, configuration, unit files or logs. The
target token payload is removed on success and failure; remove your original
local token file after use. GitHub API credentials stay on the controller. The
runner-generated reconnect credentials remain readable by its service account
and root under the protected application directory.

Add `--dry-run` to inspect the controller plan without a token or target
mutation. A target-side dry run also verifies the Debian release and architecture.
Optional `--web-panel PORT` uses the existing authenticated panel installation
and TLS settings; see [web panel setup](web-panel.md).
The dedicated profile applies the Debian firewall, SSH hardening, Fail2ban,
security monitor and update policy before starting the runner or panel.
As on earlier dedicated runners, auditd stays outside this profile. Before
refreshing an older runner, verify key-based SSH and console recovery, allow
the controller with `--ssh-access-source` where needed and restrict management
listeners with `--access-source`. Review the restart policy for long jobs.

The runner profile rejects other workloads, deployments, tunnels, file sharing,
storage jobs and maintenance agents. Enabling its panel does not install
maintenance-agent services. Optional privilege approvals belong to the separate
operator account; see [host administration](github-runner.md#host-administration).
Use server_lite/server_web with --github-runner for composed workloads.

## Job identity and gate

The authoritative policy is root-owned
`/etc/basaltwater/github-runner.json`. Change the allowlist by repeating setup
with the **complete** desired `--ci-allowed-user` set and the same scope, group and
labels. An existing registration needs no new token for an allowlist change.
The panel displays this policy read-only. Setup applies scope, group and label
changes by retiring the previous credentials to a root-only recovery directory
and registering the desired configuration. Without a usable token it stays
pending; register later through setup or the HTTPS panel. Remove any retired
runner entry from GitHub's runner settings. A credential-free pending installation
can change scope directly.
Setup acquires the shared maintenance drain before publishing policy or stopping
the listener. Busy or uncertain capacity blocks the update and retains the drain
for inspection; finish trusted jobs before explicitly completing maintenance.

| Event | Identity required |
| --- | --- |
| `push` | GitHub actor and webhook sender must match an allowed human user; deleted refs are denied |
| `workflow_dispatch` | GitHub actor and webhook sender must match an allowed human user |
| `pull_request` | PR author and the matching actor/sender must all be allowed human users; only `opened`, `reopened`, `synchronize`, with head and base in the same private repository |

Repository names and user logins compare without case sensitivity. The hook
requires a private repository payload matching the configured repository or
organization (including an organization-type repository owner) and
the `github.com` server context. Commit author names/emails grant no access.
Missing, malformed or mismatching identities, forks, public repositories, bots,
reruns (`GITHUB_RUN_ATTEMPT` other than `1`) and every other event are denied.
This includes `pull_request_target`, schedules, workflow/repository dispatch
events other than manual `workflow_dispatch`, and `workflow_run`.

The root-owned `ACTIONS_RUNNER_HOOK_JOB_STARTED` hook executes on the host before
workflow steps. Any denial, unreadable event/policy, Python startup failure or
telemetry write failure kills the parent `Runner.Worker`. This also prevents
steps with `if: always()` from running after a denied gate. The listener remains
available for later jobs; GitHub may describe a denial as a lost job worker.
The service refuses startup if critical policy/application files become
non-root-owned, writable by another account, symlinked, unreadable, or the wrong
file type, or if its binaries cannot execute as the service account.

The application and hook live outside job-writable paths. The service uses a
read-only system view with writes limited to
`/var/lib/basaltwater-github-runner`, private temporary storage and the shared
`/var/lib/basaltwater-build-coordinator/slot.lock` file in `ReadWritePaths`, with
no privilege escalation. In-place runner self-update is disabled to keep the application and
hook environment immutable to jobs.

This is a local guard after GitHub assigns a job. It does not hold jobs for
approval, change GitHub queue policy, or authorize PRs. GitHub's
[hook ADR](https://github.com/actions/runner/blob/v2.338.0/docs/adrs/1751-runner-job-hooks.md)
explicitly excludes security-policy guarantees. Action downloads and runner
setup can occur before the hook. Keep workflow changes and repository access
trusted and complete the qualification below before sending jobs here.

## Health and panel

```bash
sudo systemctl status basaltwater-github-runner.service
sudo systemctl is-enabled basaltwater-github-runner.service
sudo -u basaltwater-runner /usr/bin/python3 -I /opt/basaltwater/common/service_tools/github_runner_gate.py --check
sudo journalctl -u basaltwater-github-runner.service --since today
```

The `--check` entry point safely validates the local installation without
running a job hook or submitting a GitHub job. A successful check exits zero.
It requires an enabled, registered runner: a pending installation is expected
to fail this readiness check while its service stays inactive and disabled.

After registration, the service is enabled at boot and restarts its listener after failure. Local
`active` status proves only that the service runs. Confirm **Idle/Online** in
GitHub's repository runner settings and inspect `_diag` output under
`/var/lib/basaltwater-github-runner/diag` for connectivity problems.

Additional repository instances use a stable ID derived from `OWNER/REPO`:
applications under `/opt/basaltwater-github-runner/instances/ID`, data under
`/var/lib/basaltwater-github-runner/instances/ID`, and policies/hooks under
`/etc/basaltwater/github-runner/instances/ID`. Their services are
`basaltwater-github-runner-ID.service`. Inspect all with
`systemctl list-units 'basaltwater-github-runner*.service'`; use `--instance ID`
with the safe `--check` command. Existing single-runner paths remain valid.

Every listener stays online. After identity approval, the pre-job hook waits on
the shared `/var/lib/basaltwater-build-coordinator/slot.lock` inode. A separate process
holds that lock until its worker exits, including action post steps and normal
cleanup. Crashes, guardian failures and cgroup orphans retain the lease and
require root inspection before clearing it. Service shutdown also stops queued
hooks and lock holders; it does not establish that the lease is safe to clear.
Do not remove or replace the lock while any runner runs.
The hook waits at most 60 seconds before refusing the job.
Same-host managed builds can borrow only the parent's authenticated exact-request
lease; see [nested builds](build-systems.md#managed-builds-inside-actions).
GitHub shows an assigned waiting job as running, and its timeout includes this
wait. Action downloads/setup may overlap before the hook; workflow steps are
serialized. Cross-repository order is not guaranteed. All instances share the
same account and are for mutually trusted repositories.

The Debian panel's **GitHub runner** page appears when the fixed policy and
unit are installed. **Load runner status** reads repository, labels, allowlist,
installed version, local service state, boot enablement and up to 100 recent gate
decisions. It never reads runner credentials or webhook payloads. The outcome
file is runner-writable operational telemetry, not an independent audit trail.
Collection errors remain visible; opening the page collects nothing until you
press Load. Registration state and organization/group scope are shown alongside
the service state. The existing agent template **Review GitHub Actions failures**
serves a different purpose.

For panel registration, install with `--web-panel 443 --ssl` and the existing
panel password/TLS options. Sign in as the operator, open **GitHub runner**, and
press **Load runner status**. A pending runner shows a link to the configured
repository or organization's GitHub runner settings. Copy only the registration
token following `--token` in GitHub's configuration command, paste it into
**One-time registration token**, and press **Register runner**. Success returns
to refreshed status and enables that runner service. For multiple repositories,
the panel offers one pending scope at a time; follow its link and register each
in turn. A rejected or expired token
clears the field; obtain a fresh token for the same scope and retry. After a
timeout or interrupted request, refresh status first: registration may already
have completed. If registered but inactive, repeat tokenless setup to repair
service activation. Partial credentials show **Recovery required** and require
the procedure below. Already registered runners have no registration form.

The POST requires authenticated HTTPS, a CSRF token and an 8 KiB bounded form.
Nginx streams the body without temporary request files. The unprivileged panel
sends only the token over `/run/basaltwater-github-runner-registration.sock`.
A socket-activated root helper checks the kernel-supplied panel UID and registers
only the existing root-owned pending policy under the same lock as setup. It
accepts no paths, commands or policy changes. Requests and responses stay in
memory, core dumps and helper output are disabled, and the helper returns only
a fixed result. Tokens never enter the durable approval broker, panel state,
saved configuration, URLs, logs or response pages. Removing the panel or
configuring it without HTTPS removes the helper socket and service template.
Setup and socket removal fail fast while registration holds the runner lock;
refresh status and retry after that attempt finishes.
Registration credential errors produce warnings and let the rest of setup,
including requested restarts, complete. Refresh status before retrying after
an interrupted registration. Panel policy editing and lifecycle controls remain deferred.

## Updates, deregistration and recovery

The Debian runner follows the stable supported `2.x` release series. Rerun setup
to enroll an existing host in `auto-update-github-runner.timer`, which checks
daily and defers while shared build capacity or the runner is busy.
GitHub's in-process updater is disabled on Debian because it runs as the workflow
account. The separate Basaltwater update service keeps the application root-owned
and uses [official runner releases](https://github.com/actions/runner/releases).

Setup and the timer validate the saved policy and protected installation, verify
the download checksum and check the staged listener's version before replacing
application files. The version check runs as the runner account and discards its
temporary diagnostics from `/run` before publication. Registration credentials,
workspaces, diagnostics and other repository instances stay in place. A
registered runner needs no new token, and a pending runner stays pending.
Multiple repositories share one release download during each run.

Sign in to `gh` on the controller to [share authenticated release
checks](../operations/maintenance-timers.md#github-release-checks) across
setups. This works independently of `--ci-register-with-gh` and requires
no GitHub API credential in the runner child environment. Scheduled checks
use the host's [GitHub credential sources](../agents/git-access.md#github),
with up to two hours of randomized delay after 04:30.

If GitHub rate limits the release check or a temporary outage persists, repeat
setup warns and keeps each installed version while applying configuration
changes. Every requested instance must pass the local installation checks and
meet the supported minimum version. A new installation or required upgrade
needs a successful lookup. Retry after the reported reset time or let the
daily timer check for updates. Invalid release metadata and checksum failures
still stop setup.

Inspect scheduled checks with `journalctl -u auto-update-github-runner.service`.
Rerun setup to request an upgrade during a planned maintenance window.

When GitHub announces a runner deadline, compare each installed listener's
version with the eligibility policy for its registered repository or
organization. Check the version shown by **Load runner status** or the local
`Runner.Listener --version` in that instance's application directory. The
latest public release and the version GitHub offers for a registration scope
can differ during rollout. A running listener can still be ineligible for jobs
after its version's deadline. [GitHub runner software updates](https://docs.github.com/en/actions/reference/runners/self-hosted-runners#runner-software-updates)

Drain jobs before rerunning setup. If publication fails during setup, rollback
restores the prior release and policy and leaves the listener stopped for a
setup retry. On a scheduled update, an active registered listener must stay
running through two systemd checks with the same PID. A failed start or early
exit triggers a checked stop and restores the previous release, policy, and
running listener, subject to the minimum supported runner version. After a
successful rollback, the updater checks the remaining instances and reports
the failure to systemd. If the rollback leaves a recovery journal, that update
pass stops and preserves the journal for inspection.

Process death or failed restoration retains a root-only
`.basaltwater-release-recovery-*` backup under the affected application and a
`release-recovery.json` or `release-activation.json` journal in its hook directory.
Both journals block jobs and setup changes. The activation journal allows the
listener's startup check once the application and policy agree. Stop the
affected service before inspecting the journal and backup. Match the live and
backed-up application entries to the recorded prior entries and restore the
prior policy before clearing the journal, or use the quarantine procedure below.
Keep recovery evidence root-only.

Setup handles ordinary scope/group/label replacement automatically. Use this
manual procedure for lost registration, damaged installations or inspection. With
multiple repositories, stop all runner services first: the original application
and data directories also contain the additional instances. Quarantine their
policy/hook tree `/etc/basaltwater/github-runner/` as well, and remove each retired
runner entry in GitHub. Restore the complete desired repository list on setup.

1. Stop assigning jobs to this runner and let any trusted job finish. Stop and
   disable `basaltwater-github-runner.service` as root.
2. Remove the runner in the repository or organization's **Settings → Actions → Runners**. This
   revokes its GitHub registration without copying an API credential onto the
   host. A replacement uses a fresh one-hour registration token, not a removal
   token or PAT.
3. Quarantine the old `/opt/basaltwater-github-runner` application,
   `/etc/basaltwater/github-runner.json` policy and
   `/var/lib/basaltwater-github-runner` data under a root-only recovery directory.
   Retain diagnostics if needed. Treat the application archive as secret because
   it contains reconnect credentials. Do not reuse workspace contents after a
   suspected compromise.
4. Rerun setup with the reviewed Basaltwater revision, full scope/group/allowlist/
   label settings, and `--ci-register-with-gh` or a fresh registration token file.
   The dedicated account can remain; setup refuses accounts with unexpected privileges or home/shell.
5. Verify service boot enablement, GitHub connectivity and the smoke/gate checks
   before restoring traffic. Delete the root-only quarantine when recovery no
   longer needs it.

An interrupted install is deliberately preserved for inspection. Another setup
run retires partial credentials and leaves registration retryable. A pending
installation with no credentials can retry registration through the panel. An application
without a valid managed policy is refused; quarantine it before retrying.
If registration completed in GitHub before local installation failed, remove
that stale GitHub entry first. A failed allowlist/service reconfiguration leaves
the runner stopped or failing its preflight; inspect the managed unit recovery
marker and [transaction recovery](../operations/transaction-recovery.md) before
retrying. A unit rollback does not undo policy or GitHub registration changes.

For full removal, perform steps 1–3, then remove the main unit and every
`basaltwater-github-runner-ID.service` unit and reload systemd.
Remove `/etc/basaltwater/github-runner/` only after the
service is gone. Remove an installed panel with `--disable-web-panel` through
setup; this also stops and removes its registration socket and service template.
If removing units manually, stop and disable
`basaltwater-github-runner-registration.socket`, stop its active
`basaltwater-github-runner-registration@*.service` instances, and remove both
managed unit files before reloading systemd. Remove the dedicated account only
when no process uses it.

## Qualification

On a disposable, clean Debian 13 x86-64 VM and a private test repository:

Start with tokenless setup, verify **Pending registration**, inactive service
and disabled boot enablement, and reboot to confirm it stays pending. Try an
expired/rejected token, then register with a fresh token through setup. Repeat
setup without a token and verify the same GitHub runner identity is preserved.
Test `--ci-register-with-gh` with a permitted controller login and with missing
or denied credentials; failed token requests must leave the target pending.
Repeat pending registration through the authenticated HTTPS panel, including
rejected/expired tokens, an interrupted request and fresh-token retry. Verify
HTTP, unauthenticated, bad-CSRF and oversized requests cannot register a runner;
inspect logs, setup state and request storage for token leakage. Confirm the
runner account cannot connect to the registration socket, concurrent setup and
panel registration cannot race, and panel removal stops the helper instances.
Run the checks below for both scopes. For organization scope use two private
repositories in the organization and one outside it; verify GitHub group access
selection independently, and reject cross-repository PR heads even within the
organization. Record live evidence before claiming qualification.

For personal repositories, configure at least two with repeated `--ci-repository`
flags. Start jobs in both; verify their workflow steps never overlap, including
post steps. Cancel a waiting job and confirm normal cleanup allows later jobs
to acquire the slot. Terminate an active worker, stop a service, and exercise
guardian failure and orphan cases; confirm retained leases block later jobs
until root inspects processes and cgroups and safely clears the lease. Confirm
denied jobs never run a canary. Test
reordered setup flags, removing/re-adding a repository, registration permission
failure for only one scope, and sequential panel registration. With bad `gh`
credentials, verify the rest of setup and requested restart still complete.

1. Install without Docker; confirm only the dedicated account owns job data,
   has no supplementary groups in the account database, while systemd job
   processes receive `basaltwater-builds` and can write the shared lock file.
   Confirm jobs cannot write the policy/application/hook or
   access an operator's home, and have no sudo or Docker socket access.
2. Confirm the runner is online. Reboot and confirm it returns online with the
   service enabled. Copy this Docker-free workflow into the private test
   repository's `.github/workflows/runner-qualification.yml` on its default
   branch, then create a `runner-qualification` branch from it:

   ```yaml
   name: Debian runner smoke
   on:
     workflow_dispatch:
     push:
       branches: [runner-qualification]
     pull_request:
       branches: [runner-qualification]
       types: [opened, reopened, synchronize]
   permissions: {}
   jobs:
     smoke:
       runs-on: [self-hosted, Linux, X64, debian-ci]
       timeout-minutes: 5
       steps:
         - name: Smoke canary
           if: always()
           run: |
             test "$(id -un)" = basaltwater-runner
             grep -q '^ID=debian$' /etc/os-release
             printf 'RUNNER_SMOKE_STEP_EXECUTED\n'
   ```

3. Dispatch the workflow, push to `runner-qualification`, and open/update a
   same-repository PR targeting that branch. For every supported trigger,
   deliver allowed and denied actors; for PRs also
   vary the author independently. Confirm denied jobs never print the canary,
   including `always()` steps and action pre/post steps. Test malformed/missing
   identities offline with `make test TEST=tests.test_github_runner`; also run
   the deployed hook against bounded malformed event fixtures in a disposable
   worker process. Never invoke a failing hook from an administrator's shell:
   its denial contract kills its parent.
4. Verify public/fork/bot/unsupported-event/rerun rejection, unreadable or invalid
   policy, missing Python/gate, telemetry failure and restored service recovery.
   Confirm workflow environment cannot override the hook or identity context.
5. Load the panel as the separate operator. Check configured policy, failed and
   successful service states, allowed/denied/malformed outcomes and empty or
   corrupt history. Confirm there are no echoed credentials, payloads or policy-edit
   controls. Repeat after the documented upgrade and re-registration procedure.

Offline tests validate identity rules, protected credential staging, service
configuration and a disposable worker/canary boundary. Selected native tokenless
checks are supplemented by actual CLI registration, allowed manual dispatch,
denied rerun/drain, nested builds/cancellation and registered reboot on the
[shared host](../testing/evidence.md#shared-debian-build-and-ci-host).
The separate [event follow-up](../testing/evidence.md#real-github-event-follow-up)
adds allowed real pushes and same-repository PRs, with a denied PR action
executing no workflow steps. Organization/group, registered multi-repository,
additional actor/author denial cases, fork/bot delivery, panel/expired-token
cases and other process-loss/cleanup-acknowledgement timings still need their
own live evidence. Selected guardian and managed-worker SIGKILL checks now confirm
retained capacity, inspected recovery and a later successful real workflow;
see the [fault evidence](../testing/evidence.md#shared-host-crash-and-scratch-follow-up).
The checklist
above is broader than that selected pass; production qualification remains open.

See [capacity and migration](build-systems.md) before upgrading old runner units.
