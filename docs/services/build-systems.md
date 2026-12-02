# Choose and operate a build system

Managed SSH builds and signed GitHub push webhooks use one policy, input store,
durable worker, scratch space, limits, logs and artifact pipeline. There is no
second webhook executor. Optional GitHub Actions runners retain GitHub's vendor
runner protocol and share durable host capacity with the managed worker.

## Start with a selected builder

Use Debian 13 x86_64 VMs or hardware with native systemd. Bare `--build-server`
enrolls the selected Ed25519 SSH public companion for principal `deploy` with
wildcard projects (`*`) and installs Go, Node and Python automatically.
No `--build-project` is required. Repositories sharing a builder must be
mutually trusted. Optional `--build-project DOMAIN HTTPS_REPO` selects restrictive
grant mode; explicit `--build-host-policy FILE` supports custom authority.
Adding `--build-project` to a general builder removes the selected controller's
wildcard grant after successful project validation. Existing specific grants,
other principals and resource ceilings remain. Resource-only updates preserve
the existing project restrictions. Enrollment regeneration checks that the
current SSH public companion matches an existing principal.

The controller must reach both builder and target over SSH. Source and artifacts
pass through the controller; no inbound builder-to-target connection is needed.
A LAN builder can serve a LAN target or a cloud VPS. Keep the selected private
key and verified workspace host pins on the controller.

These fictional examples provision fresh VMs through registered node
`lab-node`, with VM image pool `image-pool` and disk pool `vm-pool`.
Substitute your pools, addresses and published sample repository; the repository
must contain a committed root `basaltwater.json`.

```bash
basaltw setup server_lite 192.0.2.20 buildadmin \
  --machine vm --provision-on lab-node --name build-local \
  --image-storage image-pool --storage root vm-pool 80G \
  --memory 4G --cores 4 --key "$HOME/.ssh/id_ed25519" \
  --build-server

basaltw setup server_web 192.0.2.30 buildadmin \
  --machine vm --provision-on lab-node --name web-local \
  --image-storage image-pool --storage root vm-pool 20G \
  --memory 1G --cores 2 --key "$HOME/.ssh/id_ed25519" \
  --build-on build-local \
  --deploy site.example.com https://github.com/example/site.git
```

Initial `--build-on SAVED_BUILDER --deploy DOMAIN HTTPS_REPO` generates exact
target authority from the complete manifests and builds through the SSH core.
It reserves applications, builds, stages verified bundles and activates under
release guards. A builder failure does not fall back to a target build.
Existing hosts require administrative SSH access and verified pins first.
See [deployment restrictions](deployments.md#build-on-a-saved-builder) and
[sample manifests](../examples/builds/README.md).

Selected-builder setup and deploy reuse SSH connections for the run, including
while polling builds and delivering artifacts. You can use the default
managed SSH rate limit, or declare trusted administration addresses with
`--ssh-access-source` to restrict SSH ingress.

## Update and reconcile

Use `basaltw patch web-local --deploy site.example.com HTTPS_REPO` to update
saved source, then `basaltw deploy web-local --yes` for later saved deployments.
Retain exact request IDs, guards and receipts after an uncertain result.
See [policy updates and recovery](build-operations.md).

Repeating `setup` for the same saved server profile preserves omitted build,
runner and webhook role selections, their public policies and webhook HTTPS
mode. Existing restricted build grants remain restricted. Explicit options
replace the corresponding saved values; `--no-build-server` also disables
inherited webhook intake. Registration tokens and webhook credentials are never
copied from saved configuration; installed credentials follow their existing
retention rules. When changing the setup profile on an enrolled builder,
select `--build-server` on a compatible profile to keep its existing enrollment
and reselect any other roles you use. Before switching to a profile without
managed builder support, such as `server_github_runner` or `server_proxmox`,
run the saved builder setup with `--no-build-server`. A `--build-on` target
resolves the saved builder profile in the controller workspace.

## Optional intake

Add `--github-runner` to `server_lite` or `server_web` for Actions jobs.
The dedicated `server_github_runner` remains a runner-only convenience profile
using the same installer. See [registration](github-runner.md).
Add [signed webhook builds](webhook-builds.md) for workflow-free build/test artifacts.
Webhooks do not deploy targets, publish releases or create status checks.

For a combined host, select `--build-server --github-runner` on the same
`server_lite` or `server_web` setup and provide the runner scope and allowlist.
Add the webhook configuration from its guide to that same setup. These roles
can also be enabled separately; installing tools does not enable an intake role.

Selected Debian 13 native qualification covers registered-runner conversion,
mixed-role capacity, nested builds/cancellation, maintenance drain, saved rerun
and reboot. A [fault follow-up](../testing/evidence.md#shared-host-crash-and-scratch-follow-up)
adds selected guardian/worker process loss, inspected recovery and bounded
scratch exhaustion. A separate [fresh-host pass](../testing/evidence.md#fresh-provider-bootstrap-and-shared-host)
covers normal cloud-image provisioning, combined setup and real build artifacts.
See the [dated evidence](../testing/evidence.md#shared-debian-build-and-ci-host)
for tested revisions and remaining public-ingress, event and fault boundaries.

### Managed builds inside Actions

An Actions workflow can synchronously submit a managed build to its own host
using `BuildHostClient`. The client discovers its actual managed runner process
and requests an exact-request capacity handoff. The independent managed worker
uses that parent's existing slot. Other queued requests remain excluded from
the borrowed slot. Remote builders use their own capacity normally.

The workflow still needs its own restricted build SSH key, verified host pin
and current project grant. Runner identity grants no build or deployment
authority. Do not place a controller administrator key, target credentials or
runtime secrets on the runner. Workflow environment variables cannot bypass
capacity. A same-host client without a verified guardian fails before upload.

Parent termination cancels the managed build and capacity remains held until
its owned execution has stopped. Uncertain cleanup retains recovery evidence.
Nested request evidence is private, bounded and retained beside the configured
state root as `<state-root>-runner-leases`; it is not automatically deleted.
Upgrade the installed client and host together before using this path.

## Shared capacity and maintenance

The fixed lock is `/var/lib/basaltwater-build-coordinator/slot.lock`,
mode `0660`, owned by `root:basaltwater-builds`. The coordinator's `drain`
marker blocks new work. Runtime activation acquires and retains the drain before
code replacement through the entire full setup, including package operations.
Scheduled APT updates and restart checks defer while build capacity is busy.
Scheduled reboot grace periods retain a drain. Shared boot recovery removes
only a valid previous-boot reboot drain when the capacity lease is empty.
To cancel a scheduled reboot explicitly, run
`sudo /usr/bin/python3 /opt/basaltwater/common/service_tools/auto_restart_if_needed.py --cancel`.
Cancellation confirms `shutdown -c` before releasing that reboot drain;
uncertain build leases and other maintenance drains remain for inspection.
An Actions job waits at most 60 seconds for capacity, then is refused;
the webhook queue and worker retry until capacity is free.
Normal runner-guard exit clears its lease only when no cgroup orphans remain.
Crashes, guardian failures and remaining cgroup orphans retain the lease.
Root must inspect processes, cgroups and retained lease evidence before clearing it;
never blindly delete the lease or lock.

## Inspect capacity and retain evidence

Use a separate root administration shell on the builder:
```bash
sudo /usr/bin/python3 -I /opt/basaltwater/common/service_tools/build_host.py --inspect-capacity
sudo /usr/bin/python3 -I /opt/basaltwater/common/service_tools/build_host.py --inspect-retention REQUEST_ID
```
Add `--request-id REQUEST_ID` to `--inspect-capacity` to check whether an
interrupted submission left an input or job record. Terminal settlement reduces
the logical charge while keeping the source, log, artifact and job record.
The builder worker settles verified terminal jobs after they finish and revisits
older reservations during idle time. Manual settlement, pruning and bundle
release use current revisions. See [retention](../agents/contributing/build-retention.md)
and [capacity operations](build-operations.md#choose-maintenance-by-the-exhausted-resource).

## Migrate retired installations

The `cicd` command, `--cicd`, `--app-server` and `--deploy-target` are retired,
as are the old executor, `webhook_manager` and `deploy_admin` flows.
Setup refuses `/etc/basaltwater/cicd` or old sudoers/unit evidence.

1. Stop webhook intake and Actions assignment; finish or explicitly stop jobs.
2. Preserve configuration, credentials, logs and recovery evidence privately
   outside Git. Disable `webhook-receiver.service`, `cicd-executor.service`
   and `cicd-executor.path`.
3. Revoke old rsync sudo and SSH deployment grants, including the legacy
   `/etc/sudoers.d/deploy-nginx` authority for
   `/usr/local/sbin/basaltwater-deploy-admin`. Inspect any local rsync grants
   separately; do not assume this is the only installed rule.
4. Archive old configuration outside its active path, then run new setup.
   Migration does not automatically delete user data.

### Upgrade a legacy Actions runner

Rerun your normal runner setup to upgrade it. Setup takes the legacy runner's
job lock, checks that only the listeners remain, and stops the idle services
before replacing the runtime. It waits up to 60 seconds for jobs to finish.
If a job still holds the runner after that, retry setup when the job completes.
The normal runner installation step brings the service back online using the
existing registration and workspace. An assignment arriving during the stop
may need a retry in GitHub.

For very old units without a verifiable job lock, or if setup cannot confirm
the systemd state, inspect the named units on the runner host:

```bash
sudo systemctl list-units --all 'basaltwater-github-runner*.service' --no-pager
sudo systemctl show --property=Id,LoadState,ActiveState,SubState \
  'basaltwater-github-runner*.service'
```

For a manual stop, pause new assignments and let jobs finish, then use
`sudo systemctl stop UNIT`. Confirm it shows `ActiveState=inactive` or
`ActiveState=failed`. A multi-repository installation can have separate
`basaltwater-github-runner-ID.service` units alongside the default one. If
setup reports an error after stopping an idle runner, correct the error
and rerun the same setup to finish the upgrade and start the service.

### Convert a dedicated runner to a combined builder

Let active jobs finish. From the same controller workspace, use the existing
guest address, setup user and Proxmox selection. Repeat the runner scope,
allowed users, labels and any panel, access and notification options you use.
This example reuses the saved guest sizing, disk and network settings.

```bash
basaltw setup server_lite 192.0.2.20 buildadmin \
  --machine vm --provision-on lab-node \
  --build-server --github-runner \
  --ci-repository example/private-project --ci-allowed-user alice --ci-label debian-ci \
  --web-panel --ssl --access-source 192.0.2.0/24 \
  --restart-if-needed --wait-for-restart
```

Automatic builder enrollment uses the selected SSH identity's Ed25519 public
companion. Setup reuses the installed runner registration for the same scope and
labels and the installed panel password for the same setup user. Verify that the
runner is online and idle in GitHub before resuming assignments.

For a replacement VM, use a new guest address and name, supply the provisioning
options in the [fresh builder example](#start-with-a-selected-builder), and add
`--web-panel-password` and `--ci-register-with-gh` for initial panel and runner
setup. See [runner operation and recovery](github-runner-operations.md).
