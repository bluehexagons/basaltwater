# Project build qualification

A disposable Debian 13 builder and web target at `b5ec2462` used one pinned
React/Vite project with a static component and separate CI workflow. Real SSH
delivery completed, the authenticated artifact matched all served bytes, and the
build-free target retained refresh after the builder stopped. The explicit
workflow completed lint, type-check, build and test. Selected deployment uses
component commands when the manifest also declares `ci`. See the
[source policy](../agents/contributing/build-source.md#tracked-project-npm-policy)
for tracked npm configuration.

## Populated six-application conversion

At `6a8f0f03`, an already populated Debian web target converted three static
sites and three Go services through public `patch --build-on`. Hostname/subpath
routes, separate Git branches, UDP response and SQLite integrity passed.
Persistent service directory identities and live data were retained. A repeat
used 64 MiB and 2,048 entries per application; preflight required 2.66 GiB and
47,056 free inodes. The offline-builder retained refresh passed for all six apps.
Declare every required companion executable in the manifest's artifact list.

## Existing web targets and Cloudflare ingress

The owner reported an in-place combined-host conversion and staging and
production web conversions. Eight configured public entry or health paths passed
verified HTTPS in the existing tunnel rollout. Exact deployed revisions, first
time TLS/DNS/tunnel setup, browser behavior and post-conversion Actions were
outside this check. Repeat [origin, ingress and public route verification](../services/cloudflare.md#verify-public-routes-after-setup)
when changing application destinations.

## Remaining coverage

Qualify [runtime bindings](runtime-bindings.md) through the full build worker
path, plus interruption, target storage limits, concurrent edits and power loss.
Use the [release protocol](../release-qualification.md#qualification-protocol)
for exact-candidate qualification.
