# Reuse one build across servers

The same website commit usually goes to a stage server and then to production.
Each `--build-on` deployment builds it again, which takes time and gives
production files that stage never ran. The controller should deliver the build
that stage already ran.

**Status:** written and tested offline, but not merged. The default test suite
passes with the change. Nothing has run on real servers yet.

## Outcome

Deploying a commit to a second server sends the first server's finished build,
without uploading source, waiting for the builder or building. This happens
automatically, without a separate promotion command. Setup and `--dry-run` say
whether each application reuses a build or needs a new one.

## Decisions

- **Automatic and optional.** A missing, expired, changed or unreadable build
  only means building again. `--rebuild` forces a new build.
- **Only on the controller.** It keeps the bundles of successful setups and
  gives a copy the new request's identity. Builder and target protocols stay the
  same. Each target still checks the bundle, its own grant, health and release
  checks. Kept bundles are as trusted as the controller account that owns them.
- **Same inputs.** The commit, manifest, builder, tool versions it reports,
  commands, environment, exports and platform must match. Builds cannot read
  their destination. A change that lets them must add it to this list.
- **Tags count by default,** because a build can read them. Deploying one tag to
  both servers reuses the build. A tag added after stage causes a new build
  unless the manifest sets `"build_reuse": "ignore-tags"`. `"never"` is for
  builds that fetch changing content.
- **Only after success.** A build becomes reusable once its whole setup succeeds.
  Applications in one deployment can share a build before that.
- **Bounded.** Builds stay for seven days and 4 GiB in total, and leave 8 GiB
  free. Only deployments from the same controller workspace share them.

## Known limits

- The builder must be reachable and have room for every application, even when
  all of them reuse a build, because any of them can fall back to building.
- The builder reports one Node version. A change to another installed version is
  not noticed until the kept build expires.
- Go 1.24 and later stamp the module version from tags. With `ignore-tags`, a
  reused binary reports the version from before the new tag.
- A reused release that the second target rejects stays reusable, because it
  works on the first. A retry sends it again unless `--rebuild` is added.
- Servers that build their own deployments do not benefit.

## Remaining work

1. **Merge.** Review the implementation, its tests and the operator and
   contributor guides as one change. Run the full checks with coverage.
2. **Qualify on real servers.** Use a disposable builder and two Debian targets:
   - Deploy a static site and a Go service to the first target, then the second.
     Compare the installed files and confirm that the builder got one request.
   - Add a tag between the two deployments, with and without `ignore-tags`.
   - Interrupt the copy and the upload, then finish with `--retry-build-setup`.
   - Damage a kept bundle and confirm that it is built again.
   - Make the second target reject the release. Confirm that it restores the
     previous one and that the first target is unaffected.
   - Record the time saved.
3. **Roll out.** Finish any interrupted setup with the version that started it.
   Then update the builder first, as for
   [any upgrade](../services/deployments-selected-builder.md#build-on-a-saved-builder).
   Set `build_reuse` in a project only after the controller and builder are
   updated, since older versions reject unknown manifest fields.
4. **Revisit after use.** Check whether seven days covers the usual time between
   stage and production, and how often only a tag prevents reuse.

## Acceptance

The second server installs the same files as the first without a second build.
Changing any listed input builds again. No reuse problem fails a deployment that
a new build would complete. An interrupted reuse resumes without a duplicate
build or activation.

When this is done, keep the behavior in the
[selected-builder guide](../services/deployments-selected-builder.md) and the
[delivery contract](../agents/contributing/build-delivery.md), record the run in
[test coverage](testing-coverage-delivery-and-panels.md), and remove this plan.
Controller, builder and target storage limits stay with
[conversion and storage](build-conversion-storage.md).
