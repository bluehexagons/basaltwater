# Operate selected-builder deployments

Use this guide after [enrolling a builder and deploying a target](build-systems.md#start-with-a-selected-builder).
Run controller commands from the same Basaltwater workspace that holds those
saved setups, SSH identities and verified host pins. Builder maintenance runs
through a separate root or sudo administration session.

## Switch an existing source-built target

Use a separate enrolled builder; do not add the build-server role to a small
web target. Both hosts must be Debian 13 x86_64 VMs or physical machines with
working administrative SSH. These commands operate from the controller's
original workspace, where the target setup and verified SSH host keys are saved.
Replace the example hosts, user and key before running them.

If the builder is not enrolled yet, configure an already reachable host:

```bash
basaltw setup server_lite build.example.com deploy --machine vm \
  --key /home/controller/.ssh/id_ed25519 \
  --build-server --dry-run
```

Review and repeat without `--dry-run`. This enrolls wildcard project authority
for that controller key and installs the managed toolchains. See
[builder enrollment](build-systems.md#start-with-a-selected-builder) for
restrictive per-project grants and fresh VM provisioning.

Before converting the target:

- Check every saved site's committed root `basaltwater.json`. Node static
  builds and self-contained Go services are supported; a running Node service
  cannot use this delivery flow. Inferred ordinary deployments need explicit
  manifests first. Preserve destination paths and component names, and compare
  generated deployment roots with the installed roots before applying.
- Review the complete release file list. A prebuilt release contains the
  declared artifacts. With no explicit `artifacts`, Basaltwater exports the
  static output or the service executable. If a service also needs assets,
  migration files, or a companion administration executable, list those paths
  together with the executable in the component's `artifacts`.
- Check exact Node and package-manager pins on the builder before converting.
  A supported version can still be absent from the installed inventory.
  Controller dry-run checks authenticated tool availability and the Go minimum
  declared in a root workspace or module when using the builder's default Go
  environment. The supervised build checks each project's exact Node and
  package-manager pins. See the
  [managed Node inventory](#install-an-additional-node-version).
- Back up persistent data, saved setup state and serving configuration. Keep
  other setup/deployment controllers idle. Activation restarts affected services;
  the complete multi-application switch is not atomic.
- Schedule a maintenance window for separate applications sharing a domain.
  Before converting a source-built target, preflight checks enabled Basaltwater
  Nginx sites on the domains being published against the complete planned
  route set. Include every existing path on those domains or retire it through
  source-built setup first. The enabled Nginx configuration for a shared domain
  continues serving while its replacement routes are incomplete. Activation
  publishes that domain once every existing path has a replacement. Preserve
  the existing release roots, static output paths, and service ports for routes
  that still use the existing configuration during the switch.
- Check physical bytes and inodes on the controller, builder and target. The
  target retains bundles and also needs extraction/staging space beside the
  live release. Its default 8 GiB retained-storage ceiling is a logical bound,
  not allocated disk space or a promise that a small disk can accommodate it.
  Selected-builder preflight observes bytes and inodes on all three hosts,
  grouping overlapping allocations by filesystem, including temporary mounts
  and installed custom role roots. It budgets the complete stage-all cohort
  using declared ceilings and leaves the default setup and deployment free-space
  minimums after the new bundles and live trees are installed. If the target
  is short on space or inodes, the refusal reports the affected filesystems
  and the required and available amounts. For generated grants, review the release sizes and file counts,
  then use `--build-target-auto` with `--build-limit artifact_bytes BYTES`
  and `--build-limit artifact_entries COUNT` in another dry run.
  These observations are not reservations and do not
  qualify a live conversion. See [capacity limits](#choose-maintenance-by-the-exhausted-resource).

With `--cloudflare`, setup adds qualified component hostnames from the releases
it activates and carries over the tunnel's saved managed and manual selections
for enabled Nginx HTTP origins. If a legacy tunnel state only
records discovered routes, preflight stops before enrollment and prints
instructions for setting an explicit `--hostname` list. Preflight also checks
the saved tunnel's origin records, firewall policy and credentials file.
Creating a first tunnel during conversion requires an interactive terminal.
Verify configured HTTPS routes before and after conversion with the
[origin, ingress, and public HTTPS checks](cloudflare.md#verify-public-routes-after-setup).

To reuse your full setup script, add `--build-on` and `--dry-run`. Use `patch`
to reuse the saved target profile and its complete deployment set:

```bash
basaltw patch web.example.com deploy --machine vm \
  --build-on build.example.com --no-node --no-go \
  --dry-run
```

The explicit negative toolchain flags clear previously saved installation
requests; they do not uninstall runtimes. Use the target's existing setup user
explicitly; an omitted user defaults to the controller's current username.
If you change the target's SSH source list, repeat `--ssh-access-source` for
every administration source that needs access. An explicit list replaces the
saved list. The selected target key must also authorize root setup.
Omitted deployment destinations remain selected, and the command rebuilds
**every saved site**. If a repository URL or selector changes, append its
`--deploy DOMAIN[/PATH] HTTPS_URL` pair; this replaces that destination's saved
source. Initial target grants are generated automatically. An already enrolled
target needing changed grants additionally requires `--build-target-auto`.

After reviewing preflight and the backups, repeat the target patch without
`--dry-run`. Verify all routes, service health and persistent data before
considering old build caches or installed toolchains separately. Existing
runtimes and build accounts are retained; this switch alone does not reclaim
their disk space. Later saved deployments use:

```bash
basaltw deploy web.example.com --yes
```

For target-side maintenance, `sudo /usr/bin/python3 -I /opt/basaltwater/basaltwater.py refresh`
updates the installed Basaltwater source and reconciles the installed releases
from retained bundles, including when the builder is offline. Check the
printed systemd job result before treating refresh as complete.

Before first enrollment, the target saves private, bounded evidence at
`/var/lib/basaltwater/build-conversion.json`: enrolled roots/routes, existing
persistent-directory device/inode/UID/GID identities, Nginx site configuration
and relevant service unit files. Symlink destinations are retained without
reading their external targets. Limits are 256 files and 4 MiB of file contents;
oversized or unsafe configuration refuses before enrollment. This is
configuration evidence, not a database backup or executable rollback.
The final profile rechecks expected completed releases, captured route bindings
and existing data-directory identities under target maintenance before marking
the snapshot complete. A pending snapshot blocks another bootstrap and target
payload cleanup; preserve it for reconciliation. A completed snapshot remains
the original one-time conversion evidence, rather than being replaced by later
deployments. Database contents and arbitrary unmanaged routes still require
operator verification.

On failure, preserve the printed attempt/journal and inspect the actual target
state using the [recovery procedure](#diagnose-a-refusal). Do not retry blindly,
delete guards or use `--no-build-on` as a rollback. The
[populated Debian conversion](../testing/build-projects.md#populated-six-application-conversion)
verified six applications, their routes, and persistent data under a
maintenance window. The [later rollout](../testing/build-projects.md#existing-web-targets-and-cloudflare-ingress)
recorded public HTTPS through an existing Cloudflare tunnel. Crash recovery
and first-time tunnel setup remain separate qualification cases.

## Add a site or change its grants

An ordinary source revision update needs no new policy when its complete
routes, service settings, exports and required tools still fit the existing
grants. Use the [revision update procedure](build-systems.md#update-and-reconcile).
A restrictive builder grant or changed target authority needs policy
updates first; wildcard builder enrollment needs no per-project addition. For generated enrollments, declare the new project on the
builder, then explicitly regenerate the target grants while adding the site:

```bash
basaltw patch builds --build-project docs.example.com 'https://github.com/OWNER/docs.git#tag=v1'
basaltw patch web.example.com --build-target-auto \
  --deploy docs.example.com 'https://github.com/OWNER/docs.git#tag=v1'
```

The builder patch preserves unrelated projects, keys and principals; an
already enabled builder needs no repeated `--build-server`. Managed builder
setup installs Go, Node and Python; project grants restrict which of those
runtimes a build may use. Jobs cannot install host toolchains. The installer
refuses an active worker instead of stopping it.

A shared builder can declare projects for different targets in one command,
even when those servers use the same fixed route, service port, public UDP port
or default deployment root. Each project is checked independently using the
shared manifest planner. Each target still checks its complete deployment set
and refuses collisions within that server. Duplicate builder project IDs remain
invalid. Retired webhook installations require the explicit
[migration procedure](build-systems.md#migrate-retired-installations) first.

The target patch generates grants from the complete merged saved deployment
set, including omitted siblings, then rebuilds and deploys that complete set.
It preserves unrelated grants, existing principals, unmodified limits and
retained-storage settings. Generated application IDs and default roots remain
stable; preserve manifest component names to retain their data identities.
Automatic regeneration refuses a conflicting custom root or
project identity; use an explicit policy update for custom enrollments.
For changed routes or runtime settings, repeat `--build-project` for the
affected builder destination and `--build-target-auto` on the target.
No flag implicitly grants new authority on a different server.
Explicit `--build-target-auto` also re-enables previously disabled target
enrollment after successful generation; it conflicts with `--no-build-target`.

### Generated policy limits

Use repeatable `--build-limit RESOURCE INTEGER` alongside `--build-project`
or `--build-target-auto` to set generated ceilings. Supported resources are
`memory_bytes`, `cpu_percent`, `scratch_bytes`, `artifact_bytes`,
`artifact_entries`, `timeout_seconds` and `log_bytes`. Defaults and protocol
request caps are described in [policy ceilings](build-policy-drafts.md).
Target grants use only the artifact byte and entry ceilings. Overrides apply
to the projects or applications regenerated by that command; other ceilings
on existing grants are preserved.

`--build-max-records N` and `--build-max-bytes BYTES` set the current role's
retained-storage bounds during generation. New enrollments default to 128
builder input records or target payload slots and 64 GiB builder or 8 GiB
target storage. Patches preserve saved values unless overridden. These flags
accept integers and the shared policy
validators enforce bounds. For example, append
`--build-limit memory_bytes 2147483648 --build-max-records 256` to a builder
project command. Resource ceilings remain bounded by protocol request defaults.

### Custom policy files

A saved setup contains the decoded enrollment document. Editing an original
JSON file does not update the saved setup or either server. Explicitly pass
the reviewed replacement envelope to `patch` to apply and save it.

For enrollments originally generated by `prepare_build_policies.py`:

1. Keep all controllers idle and reconcile any unfinished deployment before
   changing authority. Preserve the current enrollment files and saved setups.
2. From the root of a Basaltwater checkout, generate drafts in a **new** private
   directory, including the existing destinations that must remain authorized
   and the new destination:

   ```bash
   python3 scripts/prepare_build_policies.py \
     --builder-key /home/controller/.ssh/build_ed25519.pub \
     --target-key /home/controller/.ssh/web_ed25519.pub \
     --output-dir /home/controller/policies-next \
     --deploy app.example.com 'https://github.com/OWNER/app.git#tag=v2' \
     --deploy docs.example.com 'https://github.com/OWNER/docs.git#tag=v1'
   ```

3. Review both complete envelopes against the current authority. They replace
   their respective enrollment, rather than adding individual grants. Retain
   other principals, keys, projects and applications still needed. A builder
   shared by several targets needs the union of their project grants; a target
   receives only its own applications. Preserve existing IDs, deployment roots,
   component names and capacity settings. The draft utility supports at most
   16 destinations and one principal; it does not merge existing enrollments.
4. Apply the builder envelope first. Include `--build-server` when supplying a
   builder policy, even on an existing builder:

   ```bash
   basaltw patch build.example.com --build-server \
     --build-host-policy /home/controller/policies-next/builder-enrollment.json
   ```

   Managed builder setup installs Go, Node and Python automatically; a policy
   grant does not let a job install host toolchains. Setup refuses an active
   worker instead of stopping it; inspect a refusal before trying again.
5. Preflight the target with its replacement envelope and new destination:

   ```bash
   basaltw patch web.example.com \
     --build-target-policy /home/controller/policies-next/target-enrollment.json \
     --deploy docs.example.com 'https://github.com/OWNER/docs.git#tag=v1' \
     --dry-run
   ```

   Repeat without `--dry-run` after reviewing the result. The patch retains
   omitted sibling destinations and the saved builder. It rebuilds the complete
   saved deployment set and applies the full profile; it is not an enrollment-only
   operation. Include any changed existing source selector in the patch too:
   generating a draft from `#tag=v2` does not update that saved selector.

Handwritten or template-based enrollments may use different application/project
IDs from generated drafts. Update their existing grant maps instead of replacing
them with newly generated IDs. Removing a grant revokes future transport
authority; it is not an application removal or data migration procedure.
Policy changes do not clear admission history or recover an uncertain deployment.

## Upgrade and restart a build host safely

Rerun your normal builder setup, `patch`, or `refresh` to upgrade a managed
build host. Coordinated workers (including installations from before the
`lib.builds` package move) drain through shared host capacity; when upgrading
across that package move, setup stops idle pre-move build services under the
maintenance drain and starts them on the new runtime. If they cannot all be
stopped, setup starts them again and leaves the source unchanged. For an older worker that
predates shared build capacity, builder setup and `refresh` verify the managed
unit and job ledger, wait up to 60 seconds for active builds to finish, and
stop the idle worker under its job lock before replacing source. If a build is
still running, a running claim remains, a non-builder setup is run without
reconciling the build host, or the unit, ledger, or systemd state cannot be
verified, setup refuses before replacing source without stopping a busy worker.
In those cases, preserve job evidence, let builds finish, and stop
`basaltwater-build-host.service` through an administrator session before
retrying. Setup reenables the managed worker after installing its coordinated
implementation.

An explicit ordinary-host restart runs as a named target-side systemd job. It
reacquires the setup maintenance lock and idle build capacity after setup,
then persists a reboot drain before requesting reboot. If a build has started,
the job refuses reboot; retry when idle. Setup prints the job name; inspect
`journalctl -u UNIT.service --no-pager` for a refusal. With
`--wait-for-restart`, a failed job makes the command fail promptly. Without
waiting, successful dispatch only confirms that the job was queued.
Reboot intent remains drained if the reboot request fails or its outcome is
uncertain. Use the existing reboot cancellation or confirmed boot recovery
procedure; do not delete coordinator markers to reopen intake. Proxmox's
explicit restart retains its graceful guest shutdown and evacuation checks.
For a provisioned VM with pending hardware changes, setup also acquires idle
capacity inside the guest and persists its reboot drain before asking Proxmox
to restart it. `--shutdown` uses the same guest preparation before graceful
poweroff. A busy or unreachable guest prevents either power request. Failed or
uncertain provider requests retain a distinct external-power drain. Inspect
the provider's task state before arranging the power operation administratively;
a confirmed subsequent boot clears the previous-boot intent. Local
`shutdown -c` cannot cancel provider tasks and preserves this external drain.

### Recover an interrupted build lease

Setup reports an interrupted lease when the shared capacity lock is free and
the interrupted-work marker remains. Keep the existing drain in place. Run
this from the updated, trusted Basaltwater checkout on the controller. It uses
the administrative SSH connection and stages the committed recovery code in a
temporary directory on the builder. Recovery can run before setup upgrades
the installed runtime.

```bash
git archive --format=tar.gz HEAD common lib |
  ./basaltwater.py ssh build.example.com -u root -- bash -ec '
    stage=$(mktemp -d)
    trap "rm -rf -- \"\$stage\"" EXIT
    tar -xzf - -C "$stage" --no-same-owner --no-same-permissions
    /usr/bin/python3 -I -B "$stage/common/service_tools/build_capacity_recovery.py" --arm-interrupted-lease
  '
```

If the command reports that recovery is armed, reboot the builder in a
maintenance window and rerun the original setup from the updated controller
checkout. Setup checks the new boot ID and rechecks the builder state before
clearing the marker on the existing inode. The builder stays drained until
setup finishes. The command preserves queued requests, terminal job records,
and their artifacts.

If the worker died during a build, the command refuses and names the build that
still has a running claim. Inspect that build's log and services. A reboot can
start `basaltwater-build-host.service` again while the builder is still drained.
On the drained builder, stop that worker service if it is active. If the
interrupted build's `basaltwater-build-REQUEST_ID.service` is still active, stop
that unit too after confirming its request ID.

Run the same command with `--settle-interrupted-build REQUEST_ID` in place of
`--arm-interrupted-lease`. Settlement confirms both services have no processes
left, deletes the build's verified scratch and records the job as `uncertain`.
This gives up that build and preserves its log. Then arm lease recovery as above.

If the filesystem holding the job ledger is full, free space there and retry
settlement. The build can still have a running claim after its scratch is gone,
because recording the terminal result requires a ledger write. Investigate
unexpected scratch contents or a changed identity before removing anything by
hand. If arming reports ambiguous accounting evidence, inspect the job ledger
directory. Place a dedicated filesystem mount above that directory so entries
such as `lost+found` stay outside the ledger directory.

### Install an additional Node version

Builder setup provisions supported Node release lines with the npm supplied by
each new runtime. Setup's package refresh also updates npm on the default LTS
runtime. A project with an exact `packageManager` declaration still requires
that version in its chosen runtime.

Run this on the enrolled builder during an idle maintenance window. Substitute
the exact Node and npm versions reviewed for your project. This uses the managed
tool inventory and holds shared capacity while changing it.

```bash
sudo /usr/bin/python3 -I - 24.22.2 npm@11.18.0 <<'PY'
import os
import subprocess
import sys

source = "/opt/basaltwater"
sys.path.insert(0, source)
from lib.builds.coordinator import maintenance
from lib.project_build_tools import BUILD_NODE_HOME, BUILD_NVM_DIR

with maintenance():
    os.umask(0o022)
    subprocess.run(
        ["/usr/bin/python3", "-I", source + "/basaltwater.py", "node", "install",
         "--project", BUILD_NODE_HOME, "--version", sys.argv[1],
         "--package-manager", sys.argv[2]],
        cwd=BUILD_NODE_HOME, check=True,
        env={"HOME": BUILD_NODE_HOME, "NVM_DIR": BUILD_NVM_DIR,
             "USER": "root", "LOGNAME": "root", "PATH": "/usr/bin:/bin", "LANG": "C.UTF-8"},
    )
PY
```

An installation failure leaves the host drained for inspection. Review the
error and complete the maintenance operation before starting new builds.
Regular builder setup preserves additional installed versions.

## Choose maintenance by the exhausted resource

These limits are independent. Free filesystem space does not establish logical
quota or record capacity, and reclaiming logical charges does not erase history.

| Reported limit | Where it lives | Appropriate action |
| --- | --- | --- |
| Builder logical bytes | Builder input reservations and retained payloads | The worker settles verified terminal reservations automatically. [Inspect logical capacity](build-systems.md#inspect-capacity-and-retain-evidence) if admission still refuses. Pruning and bundle release remove payloads. |
| Builder input records | Builder enrollment | Check worker rotation and the retention window. [Raise the saved builder input limit](#raise-the-builder-input-limit) if builds within that window need more slots. |
| Builder live job records | Builder job ledger | Check worker rotation. If the live ledger is still full, select an enrolled builder with enough record headroom. |
| Target retained bytes | Target staging store | Preview/apply [role-aware payload collection](../storage/host-maintenance.md#managed-build-payloads); current bundles and uncertain operations remain pinned. |
| Target payload records | Target staging store | Completed bundle retirement frees payload slots. Setup attempts collection when a new deployment needs the slots. |
| Target history records | Target staging, admission and release stores | The stores retain replay identities under independent limits. Reconcile exhausted history capacity administratively. |
| Controller active attempts | Controller `build-setups/HOST-HASH` | Setup and daily user maintenance [archive older attempts](../agents/contributing/build-setup-history.md#automatic-retention). If setup still refuses, check the ownership and permissions of the directory it names. |
| Physical bytes or inodes | Each host's filesystem | Inspect that filesystem and retain required evidence. Logical settlement and controller archival do not promise physical reclamation. |

The policy draft defaults are 128 builder input records and 128 target artifact
payload slots. A six-application deployment uses six of each. The builder's
idle worker rotates verified terminal jobs after seven days, removes their
source, logs and bundles, and retains their receipts in a private archive.
The 128-slot limit covers jobs inside that window and records held for
reconciliation. Targets reuse payload slots after retirement and retain compact replay
records under a separate history limit. Other targets, failed attempts and
independent history limits can reduce headroom. The controller archives its own
older attempts for each target.
See [policy ceilings and request limits](build-policy-drafts.md) when sizing jobs.

Upgrade the builder through its [managed setup](#upgrade-and-restart-a-build-host-safely)
to enable rotation. Update controllers alongside it so they accept submission
sequence numbers above 4,096. Use `--inspect-capacity` to observe live slot
headroom and `jobs.archived_records`. Preserve the job archive alongside the
live ledger in builder backups. Archived receipts remain queryable, while
downloading an old builder bundle or log requires that it still be retained.
Target copies already staged remain available through their own retention rules.

### Raise the builder input limit

Use [`--inspect-capacity`](build-systems.md#inspect-capacity-and-retain-evidence)
on the builder. Add the number of applications in the deployment to
`inputs.retained_slots` to get the minimum new input limit. Check that
`jobs.record_headroom` also covers the deployment. The input limit can be
raised to 4,096. Choose a supported value with room for upcoming builds.

For example, if 125 of 128 input records are retained, a six-application
deployment needs a limit of at least 131. In the controller workspace with
the saved builder setup and pinned SSH keys, preview a patch during an idle
maintenance window. Substitute the builder host and its existing setup user.

```bash
basaltw patch build.example.com deploy --build-max-records 256 --dry-run
```

Apply the reviewed builder patch by repeating it without `--dry-run`.
The capacity flag preserves saved grants and retained records. Verify the
new input headroom and rerun the original target command with `--dry-run`
before applying the deployment.

## Archive completed controller attempts

Older attempts are [archived automatically](../agents/contributing/build-setup-history.md#automatic-retention)
without their sources and bundles. Archive one by hand to keep it complete for
longer.

Start with the retained attempt directory printed on successful setup. Its last
path component is the attempt ID; its parent contains the host's `setup.json`.
Use those original absolute paths, including after an archive rename.
Run from the controller checkout, without sudo, as the owner of that workspace:

```bash
python3 -B -m lib.builds.setup_history \
  --journal /absolute/workspace/build-setups/HOST-HASH/setup.json \
  --attempt ATTEMPT_ID
```

Review the identities and copy the returned revision into a separate request:

```bash
python3 -B -m lib.builds.setup_history \
  --journal /absolute/workspace/build-setups/HOST-HASH/setup.json \
  --attempt ATTEMPT_ID --archive --expected-revision SHA256
```

This renames the attempt to `archived-ATTEMPT_ID`, freeing one controller slot.
It preserves payloads, receipts and historical absolute paths and consumes the
same disk space. Inspect or retry an archive using the same original journal,
attempt ID and revision; never replay paths retained inside an archive.
An unfinished host setup guard refuses archival, even for another attempt.
Older attempts qualify only when their retained evidence proves final setup
success. No files or guards are deleted. See the [archival contract](../agents/contributing/build-setup-history.md)
for exact proof, locking and interruption rules.

## Collect completed controller payloads

Automatic retention removes older payloads. To free a recent attempt's space
sooner, run as the workspace owner using the original journal and attempt ID, before
or after archival:

```bash
python3 -B -m lib.builds.controller_storage \
  --journal /absolute/workspace/build-setups/HOST-HASH/setup.json \
  --attempt ATTEMPT_ID
python3 -B -m lib.builds.controller_storage \
  --journal /absolute/workspace/build-setups/HOST-HASH/setup.json \
  --attempt ATTEMPT_ID --apply --expected-revision SHA256
```

Review exact paths, owner, allocated bytes and revision before apply. Only a
proven successful completed attempt qualifies. The collector removes its
`sources` tree and exact delivered bundle/verified-extraction paths derived
from validated receipts. Prepared metadata, completion proof, receipts and all
recovery IDs remain. Metadata payload paths become historical and are never
automatically replayed. Archive separately to free the active attempt slot.
Neither action frees builder/target record slots.

Apply rechecks the revision under controller resource, setup and delivery locks,
persists private `payload-retirement.json` before unlink, and syncs deletion.
Interrupted apply can resume only with the original revision. Mounted trees,
symlinks, hardlinks, foreign ownership, changed files or unfinished operations
refuse.
Ordinary preparation failures before remote mutation now remove their own
temporary attempt; uncertain source-process cleanup retains it for inspection.

## Diagnose a refusal

| Symptom | Next check |
| --- | --- |
| Builder selection is missing or ambiguous | Use an exact unique saved host, name or tag in the original controller workspace. Fresh bare `--build-server` enrolls wildcard project authority. |
| SSH identity or host verification fails | Check the selected private key, its enrolled Ed25519 `.pub` companion, root setup authorization and workspace host pins. Load passphrase-protected keys into the controller's SSH agent before setup. See [selection requirements](../agents/contributing/build-selection.md). |
| Controller SSH source is rejected | Use the source address observed by this target in `--ssh-access-source`; a cloud VPS usually sees a public egress or VPN address. |
| Application match or runtime grant fails | Compare the pinned manifest's entire component/route/runtime map with the target envelope, and its project/tools with the installed builder grant. Regenerate and review authority only when needed. |
| Build tool or selected Node/package-manager version is unavailable | Provision a supported matching builder toolchain, then inspect its observed capabilities. Jobs cannot install host toolchains; target tool flags do not repair the builder. |
| Setup reports a failed build with a request ID | Use the printed command to read the end of that request's private log on the builder. Git history and runtime selection failures can occur before project commands run. If the log is empty, inspect `journalctl -u basaltwater-build-REQUEST.service` on the builder with the reported request ID. After correcting a confirmed build failure, rerun the original setup with `--retry-build-setup` so Basaltwater can verify the retained state and retry on the enrolled target. |
| A rerun reports `submission_unconfirmed` | Rerun the same setup with `--retry-build-setup`. Basaltwater checks that the interrupted request has no job or retained input on the builder and that none of the recorded target admissions have started activation. Recovery then uses the existing target enrollment with a new delivery attempt. |
| Setup stopped during target staging | Rerun the original setup with `--retry-build-setup`. Basaltwater verifies the original reservations and retained bundle and can renew expired reservations and check storage before continuing. [Retry steps](deployments-selected-builder.md#retry-a-build-or-stage-on-the-same-target) |
| Setup reports `release_rejected` | The new release failed its health or [release check](release-and-live-checks.md#with---build-on) and the previous one is in service. Read the printed target journal, push a fix, then rerun the same command with `--retry-build-setup`. |
| A deployment failed or its reply was lost | Preserve the guard, attempt directory, pinned sources, request/admission IDs and receipts. Use the offline inspector below, then inspect actual remote state before operator reconciliation. |
| Setup completed but a Cloudflare hostname returns 404 | Compare the loopback response, tunnel rule and public URL using the [public route checks](cloudflare.md#verify-public-routes-after-setup). If the managed hostname is missing from ingress, rerun the setup that declares it. |
| Archive reports `revision_changed` or `busy` | Inspect again after the cooperating operation finishes; use the current revision only after review. Do not delete locks or bypass a setup guard. |

For an unfinished controller setup, inspection is separate from completed-history
archival:

```bash
python3 -B -m lib.builds.setup_recovery \
  --journal /absolute/workspace/build-setups/HOST-HASH/setup.json
```

The inspector contacts no host and reports remote state as `unobserved` and
payload contents as `unverified`. It does not resume, reset, cancel or clear
anything. Neither a new deployment ID nor `--no-build-on` is a recovery action.
Handled controller failures retain private `failure.json` with a phase and fixed
failure category alongside preflight `storage.json` observations. Raw exception
or command output is excluded. Missing diagnostics never negate an unfinished
guard; preflight observations do not prove current free space.
The [coverage map](../plans/testing-coverage.md) records the live and automated
checks and the remaining tunnel setup, ACME, crash and power-loss cases.
