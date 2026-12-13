---
name: basaltwater-deploy-smoke
description: Preflight and verify an authorized test deployment from a managed coding VM.
metadata:
  managed-by: basaltwater
---

# Deployment smoke checks

## Preflight

Identify the requested environment, revision or artifact, deployment manifest
and saved setup. Check each involved checkout. Preserve unrelated work and
isolate builds that would include it. Run the application's documented checks
and a deployment dry run where supported. Check infrastructure changes in
their owning repository.

Use `basaltw agent doctor --capability host --json` for host prerequisites.
Include T3 only when the deployment depends on that service. For a development
preview, use the gateway skill. Keep production actions outside a test rollout.

## Verify the deployed service

Use the project's deployment command. For a service exposing its revision
in a response header, [deployment receipts](https://github.com/bluehexagons/basaltwater/blob/main/docs/reference/cli-agent-operations.md#deployment-receipts)
can run a release switch, restart named units and record HTTPS results. Check
the requested effects before invoking a switch or restart.

| Layer | Evidence |
| --- | --- |
| Service | Correct unit, running revision and startup outcome |
| Loopback | Health endpoint status and expected commit |
| Intended HTTPS route | Exact path, trusted TLS and revision through the proxy |
| User workflow | Rendered state and a small set of interactions when in scope |

Follow the session's browser policy and installed browser guidance. Record the
actual browser host. A T3 server tab can use the same network as VM-local
Playwright. Report client reachability separately. Continue independent checks
if browser coverage is unavailable.

## Failure handoff

Protect the last known-good release. Report the failing layer, status and
revision. Keep relevant logs and support bundles private. Omit credentials,
response bodies and personal infrastructure from shared summaries. Reconcile
any partial switch or migration before retrying. Do not reset a checkout,
rotate credentials or repeat a destructive migration as incidental recovery.
