# December 2026 repository review

The 10 December review covered `0d8ef561` and followed representative paths
through the installer, controller and target setup, selected-builder delivery,
runner updates, deployment HTTPS, storage routines, Proxmox guest operations,
and workstation runtime selection. The first six findings were reproduced
locally with disposable files and simulated service or SSH failures. The pass
used Debian 13 and Python 3.13. Live host and exact-candidate qualification are
tracked in the [release matrix](release-qualification.md).

Commit `7b886b68` fixed two package setup issues during the review. Setup now
recognizes installed Debian packages marked `hold`. Certbot setup verifies
both packages, refreshes APT indexes only when packages are missing, and
propagates refresh and installation failures. The focused run passed 191 tests
covering package probes, certificate setup, and its deployment callers.

The starting revision passed `make check-ci`, which ran 11,267 tests with 28
skips and verified documentation, package metadata, brand assets, and a
fresh wheel installation.

## Runner update can strand an active listener

The scheduled updater closes the release transaction before restarting an
active GitHub runner. With `systemctl start` forced to fail, the previous
application and policy backup were removed, the policy recorded the new
version, and the next scheduled run skipped that instance because its version
was current. A transient start failure can leave the runner offline until
operator intervention. [Runner release replacement and updater](../web/github_runner_steps.py)

Keep the release rollback data through activation. On a startup failure, stop
the candidate before restoring files, restore the prior release and running
state, and retain recovery evidence if any of those steps fail. Cover both a
failed start and a listener that exits just after start. Pending registrations
should remain stopped through an update.

## Selected-builder retry stops at artifact download

After a build succeeds, delivery records `downloading` before fetching the
artifact and `verifying` before unpacking it. Simulated transfer and
verification failures both left a successful request and an unactivated
target reservation without an automatic retry. The retry loader recognizes
the adjacent build-wait and staging checkpoints and excludes these two phases.
[Delivery controller](../lib/build_delivery.py) · [Retry loader](../lib/build_setup_recovery.py)

Extend recovery to these pre-activation phases with the original request,
reservation, and artifact identity. Verify any retained bundle or unpacked
tree before reuse. Cover a lost connection before download publication, a
failure after publication, and a failed verification alongside already-staged
applications. Superseded or activated reservations should still block replay.

## Storage setup and routine management disagree on identity

Setup accepts a sync and a backup with the same endpoints and different
intervals. A simulated timer tick ran both declarations and saved a single
cadence entry, so the routines can overwrite each other's cadence and retry
history. The panel's routine inventory rejects the same configuration. It also
rejects distinct colon-containing path pairs that the timer already encodes
with distinct keys. Both cases were confirmed with synthetic declarations.
[Setup validation](../lib/setup_common.py) · [Routine inventory](../lib/storage_routines.py) · [Timer cadence](../sync/service_tools/storage_ops.py)

Use a shared endpoint identity rule at setup, scheduling, and routine review.
Define how existing duplicate declarations are reported and corrected before
changing scheduling. Preserve existing cadence and retry history for valid
routines.

## Deployment HTTPS can report success with incomplete name coverage

The deployment SSL step truncates its sorted certificate request at 100 names
and still renders every site, prints `SSL setup complete`, and returns success.
A 101-name fixture sent 100 names to the certificate installer and all 101 to
Nginx. A hostname omitted from the request can use a self-signed certificate
if it has no existing usable certificate. [Certificate setup](../web/ssl_steps.py) · [Nginx certificate selection](../lib/nginx_config.py)

Make certificate coverage explicit before changing routing. Reject an oversized
request early or manage multiple certificate groups, and verify usable trusted
coverage for each expected hostname before reporting success. Include generated
API hostnames in the coverage check.

## Proxmox health reports differ across SSH failures

After a running status and static IP are read, failed SSH commands for both
network probes leave their results unknown and produce `healthy: true` in
`proxmox health --json`. An SSH timeout during either probe can instead escape
the health collector and prevent the JSON report. The review reproduced both
outcomes through the provider CLI with simulated SSH results.
[Health collector](../lib/proxmox_manage.py) · [Proxmox CLI](../lib/proxmox_cli.py)

Distinguish an intentionally omitted probe from a probe whose transport failed.
Keep the structured result for bounded failures and document the health and
exit-status contract for an unavailable probe. Test `--no-ssh`, transport
failure, timeout, and a confirmed unreachable guest.

## Node selection trusts the NVM directory's version label

Selection filters installed NVM paths by their directory names. `node status`,
`node env`, and `node exec` use that choice directly. A fixture with an executable
reporting Node 18 in a directory named for a supported version passed normal
selection, while `node doctor` reported the actual mismatch and unsupported
runtime. A stale or partially repaired runtime can therefore run the project
under an incompatible Node version. [Node selection and diagnosis](../lib/node_toolchain.py)

Validate the actual executable selected for use with the existing bounded
version probe. Specify whether a mismatched candidate should fail or allow
selection of another compatible installation, and cover pinned versions,
ranges, and a matching PATH fallback.

## Follow-up review

The follow-up started at `dc7eb23a` and traced managed Git channels, saved
Debian and CachyOS refresh, GitHub-backed release installation, Steam publishing,
and maintenance notifications. Disposable Git repositories and temporary local
state reproduced the failures. No remote service or test guest was required.

### Failed channel state writes leave checkout and metadata out of sync

`basaltw channel CHANNEL` checks out the new commit before publishing the
channel selection. When the metadata write returned `ENOSPC`, the command
failed and the checkout stayed on the new commit. `basaltw channel` paired
that commit with the saved channel without flagging the mismatch. The next
`basaltw upgrade` used the saved channel and returned to the old commit.
[Channel state and checkout](../lib/channel_manager.py)

Bind source changes to a recoverable channel update. Retain the previous commit
and intended selection, make status show incomplete updates, and have upgrades
check the result before using the saved channel. Test errors before and after
the metadata rename and process interruption after checkout.

### Antistatic binary replacement can outlive its release receipt

The shared installer replaces the verified binary before saving its release tag
and digest. An injected `ENOSPC` on the receipt write left the new executable in
place with the old receipt. Selecting the release recorded in that receipt
then failed its digest check, even though the older release could otherwise be
downloaded. The Antistatic server and database both use this installer.
[Binary replacement and receipt](../lib/release_management.py) · [Antistatic callers](../game/antistatic_steps.py)

Retain the previous verified binary and record the pending replacement until
the binary and receipt agree. On recovery, verify each candidate against its
recorded digest before restoring or adopting it. Test interruption after
replacement and reselection of the previous release.

### Fixed during the follow-up

- Cleanup could emit a storage recovery notification and clear the previous alert
  when `findmnt` fell back to a partial inventory or a filesystem usage probe
  failed. Recovery now requires complete discovery and measurement. The job
  still reports pressure it observes during a partial scan.
  [Cleanup maintenance](../common/service_tools/cleanup_maintenance.py)
- Debian `refresh --dry-run` could print a successful plan while an unfinished
  setup marker would stop the real refresh. The preview now checks that marker
  and reports the blocker. A matching recovery record can still be previewed.
  [Debian refresh](../lib/refresh.py)
