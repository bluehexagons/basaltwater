---
name: basaltwater-deploy-smoke
description: Preflight and verify an authorized test deployment from an agent VM.
metadata:
  managed-by: basaltwater
---

# Test deployment

## Preflight

Match target, revision, manifest and saved setup. Inspect all involved
checkouts. Isolate builds from unrelated edits. Run native checks and
a supported dry run. Check infrastructure in its own repo and host
prerequisites with `basaltw agent doctor --capability host --json`.
Include T3 only for a dependency. Use the gateway skill for previews.

With `--build-on`, use the same release or clean source revision on controller,
builder and target; update the builder first. Import warnings can mean target
logical staging capacity or builder worker status was not checked. A measured
filesystem shortfall stops setup if it remains after any eligible cleanup.
Review the [selected-builder preflight](https://github.com/bluehexagons/basaltwater/blob/main/docs/services/deployments-selected-builder.md#build-on-a-saved-builder).
Saved grants cover each service's runtime settings. If setup says a runtime is
not approved, review the manifest change. Rerun with
`--build-target-auto` when updating the grant is authorized. For a public UDP
port conflict, choose the owner and
[turn the listener off elsewhere](https://github.com/bluehexagons/basaltwater/blob/main/docs/services/deployments.md#several-deployments-of-one-server).

## Verify the deployed service

Use the project's command. [Deployment receipts](https://github.com/bluehexagons/basaltwater/blob/main/docs/reference/cli-agent-operations.md#deployment-receipts)
can switch releases and restart units. Confirm authority for those effects.
Keep production separate.

Check each layer independently.

1. Unit startup and running revision.
2. Loopback health and revision.
3. Exact HTTPS path, trusted TLS and proxied revision. For a static site run
   `basaltw manifest check-site URL...` with each intended mount and a deep
   link. For byte-stable HTML use `--expect-sha256` with the build's
   `entry_sha256` for the first URL. Check MIME types, caching and missing
   files. Report skipped assets.
   Separate [local rehearsals](https://github.com/bluehexagons/basaltwater/blob/main/docs/agents/web-development.md)
   from deployed results.
4. User interaction under session browser rules. Name the browser host.
   A server tab and VM-local Playwright may share a network. Report client
   access separately and continue other checks if the browser is unavailable.

## Failure handoff

Protect the working release. Report failing layer, status, revision and
gaps. Keep logs, bodies and credentials private. Reconcile partial switches
and migrations before retrying. Avoid incidental resets, credential changes
and destructive replays.
