# GitHub Runner on shared build hosts

Debian runner setup and [shared-host composition](cicd-manifest-reuse.md) are
implemented. Selected registration, dispatch, denied rerun and drain, nested
build cancellation and registered reboot are covered in the
[coverage map](testing-coverage.md). See [runner operation](../services/github-runner-operations.md)
for the current setup and lifecycle.

GitHub owns remote scheduling, labels/groups, log and cancellation controls.
Basaltwater validates local job policy and coordinates capacity. Persistent
colocated workloads share a trust boundary. Keep registration, reconnect
and management credentials confined to their separate owners.

## Remaining qualification

- Exercise actual events, organization and runner-group scope, and registration
  expiry, failure and re-enrollment. Confirm a denied or malformed job executes
  no workflow steps, including unconditional steps.
- Exercise conversion and rerun with mixed roles, authorization changes while
  waiting, worker loss and surviving children. Recheck policy after acquiring
  capacity and release the slot only after owned work stops. Nested builds
  require coordinator validation.
- Confirm running registration after restart and reboot, and verify all roles
  drain before planned maintenance. Keep remote queue behavior separate from
  local bounded waiting and drain.

[Native Windows build hosts](windows-support.md) and untrusted workloads
require separate process, isolation and permissions qualification.
