# Static sites

Publication copies the detected output tree into a separate managed site
directory and atomically replaces the previous snapshot. The published site is
not a symlink to the checkout or its `dist` directory: editing, committing, or
running a build does not refresh an existing publication. When the requested
outcome includes the hosted site, publish again after the final source change
and build. A healthy pre-existing route can still be serving an older snapshot.

From a Vite or similar project with a build script:

```bash
basaltwater-web publish site
basaltwater-web site doctor NAME
basaltwater-web site verify NAME --project . --json
basaltwater-web site url NAME
```

Use `--project`, `--output`, or `--no-build` when auto-detection is not enough.
Select an existing custom build script without adding aliases:

```bash
basaltwater-web publish site NAME --project . --build-script build:web --output dist
```

Published sites are available beneath `/sites/USERNAME/NAME/` on shared HTTPS
port 8443. Static applications must therefore use relative assets or a build
base that includes that prefix; root-relative `/assets/...` URLs point outside
the site.

When `node_modules` is absent, publication installs dependencies before the
build. Both steps use the project's Node selection (`.nvmrc`, `.node-version`,
and package engines), without changing the account default or installing Node.
An unavailable runtime fails before either step; use `basaltw node doctor
--project .` to inspect it. `--no-build` needs no Node runtime.
The package manager follows the project's npm, pnpm, or Yarn declaration and
lockfiles; conflicting managers fail before project commands run. Existing
lockfiles use frozen/immutable installation with the appropriate Yarn version's
flags. Installation without a lockfile can create one; inspect Git status before
and after publishing and do not silently commit or discard it. Use `--no-install`
only when dependencies are already usable.

Some projects have a separate packaging or staging command: their build updates
runtime files but does not create the publishable tree. Run the project's
documented build and packaging commands first, then publish that exact output:

```bash
basaltwater-web publish site NAME --project . --output dist --no-build --no-install
basaltwater-web site verify NAME --project . --output dist --json
```

Replace `dist` with the project's staging directory. The gateway does not infer
an extra packaging step from a build script. Avoid publishing the checkout root
just because it contains an `index.html`; it can also contain development files
that the native packager deliberately excludes.

`site doctor` checks directory and root HTTP readiness. For freshness, use
`site verify NAME --project PATH --json` to compare the private receipt with
the publication, the recorded build output, and served HTTPS bytes. Pass
`--output DIR` to select another build directory inside the project. Hidden
path segments are checked on disk only and counted in `hidden_artifacts`.
Publication stages the receipt with the snapshot, recording the observed source
commit, dirty state, build mode, and artifact hashes. The mode-`0600` receipt is
not public site metadata. `--local-only` omits HTTPS coverage.

Verification changes no source, build, or publication. A missing legacy receipt
requires an authorized publication to create one; do not republish automatically
for a read-only check. Dirty or unavailable Git state leaves source provenance
unverified even when artifact bytes match. `--no-build` does not establish that
the output was built from the recorded source. Verification does not execute
JavaScript, follow client-side routes, or inspect service-worker caches.

URL fragments such as `#/README.md` stay in the browser. Verify the underlying
public resource separately. Use the active session's browser policy for rendered
checks. Identify which browser host encountered a trust issue before considering
[certificate enrollment](https://github.com/bluehexagons/basaltwater/blob/main/docs/services/client-ca-trust.md).
Keep TLS verification enabled. A server-side check covers the server's route
and trust only.

Remove a publication only when explicitly requested, using `basaltwater-web site
remove NAME --yes`.
