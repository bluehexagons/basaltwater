# Deployment secret references

Target-owned [runtime bindings](../services/runtime-bindings.md) are implemented
for ordinary and prebuilt deployment. A project requests one binding ID per
service. Target authorization scopes the ID to an exact release root and
component. systemd reads the target's private environment file; its path and
values stay on the target. Keep literal environment settings public.

## Remaining qualification

Extend the [runtime bindings catalog](../testing/runtime-bindings.md) to full
selected-builder setup through a remote worker, interrupted activation and
power loss. Verify missing or revoked scope, failed rotation and retained
reconciliation. Preserve administrator-owned files and confirm that old
releases remain recoverable while their environment files are retained.

## Subsequent work

- Add a versioned store for managed runtime values only after defining value
  ownership, retrieval and recovery, keeping named login credentials separate.
  The proposed [brokered secret store](secret-store.md) is a candidate home.
- Inventory consumers without values. Rotate only affected components and
  retire a managed value only after its last consumer is gone.
- Decide missing-binding behavior for optional components before creating
  deployment effects.
- Treat any build-time inputs as separate explicit grants to trusted code.
  Use version references in build identity and keep values out of saved args,
  logs, process argv and artifacts. Prefer the [deployment ownership and
  rollback contract](../services/deployment-safety.md).
