# Project build qualification

A disposable Debian 13 builder and web target at `b5ec2462` used one pinned
React/Vite project with a static component and separate CI workflow. Real SSH
delivery completed, the authenticated artifact matched all served bytes, and the
build-free target retained refresh after the builder stopped. The explicit
workflow completed lint, type-check, build and test. Selected deployment uses
component commands when the manifest also declares `ci`. See the
[source policy](../agents/contributing/build-source.md#tracked-project-npm-policy)
for tracked npm configuration.

## One build on two targets

Testing started at `6edf4b38` with a disposable controller, a saved builder
and two web targets, all on Debian 13. The project wrote a random value into
the static page on each build and compiled a Go service. The builder recorded
one successful job for the first two deployments. The installed page and
binary had identical hashes across targets. HTTPS with certificate verification
returned the installed page and the expected service response on both.

- Adding a tag after the first deployment triggered a new build by default.
  With `build_reuse` set to `ignore-tags`, deploying a new tag reused both
  files. Both dry runs predicted the builder activity.
- A saved `deploy --rebuild` took 51.97 seconds. Repeating it without
  `--rebuild` took 15.59 seconds and saved 36.38 seconds in this trial.
  Changing one byte of the cached bundle triggered a successful fresh build.
- Interrupting the controller copy and then the SSH upload exposed two
  recovery defects. The target fix in `cad46c9f` allowed a matching short
  upload to finish. The CLI fix in `f31dd870` let saved deployments enter
  recovery. Retrying preserved the request, operation and generation. The
  target finished the same partial file with no duplicate build or activation.
- A reused service that returned HTTP 503 only on the second target caused
  that target to restore the prior page and binary. HTTPS checks confirmed
  the first target continued serving the new release. Retrying the patch
  after correcting the branch deployed the next commit.

The lab retained the interrupted attempts while testing the fixes. A second
pass from a clean export of `f31dd870` updated the builder first, deployed one
fresh build to both targets and repeated both interruptions. The final retry
completed the original reservation without another builder job. See the
[upgrade procedure](../services/deployments-selected-builder.md#build-on-a-saved-builder).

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
