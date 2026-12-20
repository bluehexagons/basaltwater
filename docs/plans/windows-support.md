# Native Windows build hosts

Proposed after the [shared Debian build host](cicd-manifest-reuse.md). The
existing [Windows workstation](../workstations/windows.md) is independent.
Start with one current Windows 11 x64 VM and replace the unused WSL-backed
runner path after the native one is qualified. Windows is outside the current
[stable release gate](../release-qualification.md).

## Delivery

1. **Native backend.** Reuse the typed SSH build transport, build policy and
   request/artifact records. Implement PowerShell setup and Windows process
   and ACL adapters. Qualify host/account authorization, typed requests and
   protected job records before adding entry points. An unavailable worker
   fails safely; SSH must not run work inline. Start with a dedicated
   non-admin build account and a login worker, then prove unattended startup
   separately. Treat login, lock, disconnect, logoff and reboot as distinct.
2. **Package-only targets and first workload.** Require explicit native
   commands, project-owned toolchain pins and exported files without a domain
   or Linux service component. Validate paths, reparse points, reserved names
   and case collisions. Record architecture, required DLLs and runtime files.
   Use a real software/game package and qualify installation/extraction
   offline from the checkout. Add a dedicated-server loopback smoke with
   verified teardown. Keep signing, publication, graphical tests and
   long-lived hosting separate.
3. **Compose runner, webhook and on-demand builds.** Use shared capacity across
   separately selected roles with separate credentials and writable state.
   Qualify nested Windows Job Object containment, waiting, cancellation,
   drain, policy changes and surviving children. Retain interrupted state;
   uncertain cleanup holds capacity. Preserve GitHub's upstream workflow
   authority.
4. **Optional panel.** Reuse the build status and artifact contract through
   authenticated HTTPS. Add bounded controls only after they work through
   the typed controller interface. Use native collectors, ACLs and existing
   authorization, CSRF and private token handoff. Keep panel restarts
   independent of builds.

Native acceptance covers missing or corrupt tools/artifacts, full disk,
interrupted writes, exact job restart/recovery, denied identities and live
GitHub workflow authorization. Select tools under the intended worker account
and keep build readiness separate from interactive desktop readiness.
