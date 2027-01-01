# Deploy through a saved builder

[Documentation index](deployments.md)

## Build on a saved builder

Add `--build-on SAVED-BUILDER` to build supported manifest deployments on an
enrolled saved builder and deliver verified artifacts to the target. Omitting
the selection keeps the existing build-on-target flow for ordinary deployments.
Selected Debian Node/static/Go flows have native coverage, including saved
revision updates, SQLite backups, UDP and retained refresh. Consult the
[coverage map](../plans/testing-coverage.md) for the tested boundaries; a dry run
does not establish that a particular deployment will succeed.
The [real project qualification](../testing/build-projects.md) additionally
covers a React/Vite manifest with separate deployment and CI commands.

Enroll the builder with `--build-server`, which automatically installs Go, Node
and Python and grants wildcard projects. Optionally restrict enrollment with
`--build-project DOMAIN[/PATH] HTTPS_URL` for each destination.
Initial `--build-on` setup generates matching target grants
from its deployment manifests, using the selected SSH public companion. No
enrollment files are required; see the [two-command provisioning example](../examples/builds/homelab-build-test.md).
Custom `--build-host-policy FILE` and `--build-target-policy FILE` remain available.

For an already enrolled builder named `builds` and an existing remote target:

Provision root setup access for the selected target key separately before this
command. Typed enrollment grants forced-command transport access and installs
no root key; preflight and setup use root with the same selected identity file.

```bash
basaltw setup server_web web.example.com deploy --machine vm \
  --key /home/controller/.ssh/web_ed25519 \
  --build-on builds \
  --deploy app.example.com 'https://github.com/example/app.git#tag=v1' \
  --dry-run
```

Review the preflight, then repeat without `--dry-run` to apply. Use the same
workspace that holds the saved builder and enrolled host keys. Selection matches
the entire saved host, friendly name or tag case-insensitively and requires one
unique record; host matches have no priority over names or tags. Ambiguous,
missing or unenrolled builders refuse. Basaltwater validates the selected
builder's setup. Selection can proceed past retired fields in an unrelated
setup when its host, name and tags are readable. A chosen builder's failure
never falls back to another builder or to building on the target.

During setup, Basaltwater prints the selected builder and target, then the build
request ID and queue or running state for each application. It reports artifact
download, verification, staging, and activation. If a stage takes more than
about 15 seconds, setup prints an elapsed-time update. Use the request ID to
correlate a setup failure with the builder's job record.

The builder preflight reads logical admission capacity over pinned administrative
SSH and checks the managed worker and shared slot when it can load the installed
worker modules. It refuses a confirmed stopped worker, host drain, or interrupted
lease before target enrollment. An occupied slot can serve queued
requests as it comes free. During a prolonged queue wait, setup samples the
worker and capacity again. It stops delivery if the worker is down or an
interrupted lease requires recovery. The queued request is retained for retry.
GitHub's runner status covers Actions jobs and can show idle while the managed
worker is down or a maintenance drain is present.

The controller reuses authenticated SSH connections during setup and delivery,
so `--build-on` works with the default managed SSH rate limit. If you choose
to restrict SSH ingress, use `--ssh-access-source` with the controller's
address as seen by the target and repeat it for other administrators.
Preflight checks that the selected access policy includes the controller.

Both endpoints require managed Debian 13 x86_64 enrollment and an explicit VM or
hardware machine type. The target must be remote and use `server_lite` or
`server_web`. Initial target enrollment is generated unless an explicit policy
or saved enrollment is present. Repeating the same profile with `--build-on`
and replaying a saved deployment both reuse that enrollment. Use
`--build-target-auto` to update it from the complete deployment set. Explicit
resource limits alongside `--build-on` also update the generated grants. Builder
and target project IDs derive from the same destination, so use
matching domains and paths in `--build-project` and `--deploy`. The controller needs
existing private SSH identity files, their Ed25519 public companions and its
workspace `known_hosts`. Each selected public key must match an enrollment
principal; typed SSH accounts come from that enrollment. The selected key on
each host must also authorize root SSH for storage preflight and, on the target,
for setup. Credentials remain on the controller. See the contributor
[selection contract](../agents/contributing/build-selection.md)
for exact identity, permissions and trust requirements.

Use the same Basaltwater release or clean source revision on the controller,
builder and target. Different preview commits can report the same package
version. Finish interrupted setups with the version that started them.
During an upgrade, update the builder first, then update the target through
setup. Add `build_reuse` to manifests only once the controller and builder
both understand it. Older versions reject unknown fields.

The preflight warns if it cannot load the expected worker modules
on the builder; that warning means worker status was not checked. The separate
builder capacity inspection is still required. The import probe does not compare
version numbers, so the absence of a warning does not establish that they match. Compare
[installation and source context](../agents/project-manifests.md#installed-cli-and-source-context)
or [channel and snapshot provenance](../getting-started/installation-upgrades.md#channels-and-upgrades)
on the controller and hosts. Unknown or dirty source metadata cannot establish
that their files match, and receipts do not establish what a service has loaded.

If setup reports that a component's `runtime is not approved`, the manifest at
the selected revision no longer matches the saved grant. The error names the
destination and changed settings. Review the manifest change, then rerun with
`--build-target-auto`. A `conflicting public UDP ports` error means two services
on the target declare the same listener. Add `&public-udp=off` to the source of
every deployment except the owner, then rerun with `--build-target-auto`. See
[several deployments of one server](deployments.md#several-deployments-of-one-server).

The builder parses the manifest again before building. A mismatched builder can
refuse a field or template that the controller accepts. The request then fails
as `build_failed`; its log may give the reason. Update the builder to the
controller's release or revision, then retry.

If setup cannot open a verified SSH connection, use the endpoint and reason
in the error to check the workspace host pin, network access or key enrollment.
The managed connection checks the selected private key locally first. If the
private file and its `.pub` companion were replaced independently, restore the
matching key pair or update the enrollment explicitly.
For a passphrase-protected key, run `ssh-add /path/to/selected_key` in the same
controller session before setup. OpenSSH can use the local agent to sign with
that exact key. A successful administrator login uses a separate account from
the `bw-build-*` or `bw-target-*` account. For authentication failures or early
disconnects, check the SSH server log around the attempt with
`sudo journalctl -u ssh --since '10 minutes ago'` on the affected host.

Source must be an HTTPS repository with an explicit, committed
`basaltwater.json`. Default HEAD, `#branch=NAME` and `#tag=NAME` are pinned to
complete commit IDs; each accepts the `public-udp=off` option. The controller
clones with history and tags in a private workspace and verifies snapshot and manifest identity; it does not use ambient
Git configuration for checkout, redirects, LFS, submodules or inferred
manifests. GitHub clones use the [controller's GitHub credential](../agents/git-access.md#github)
on the first attempt. Other HTTPS origins try anonymous access first and
consult the controller's configured noninteractive global Git credential
helper if needed. Credentials are used during clone only and stay on the controller.

A preparation failure starts with the destination it belongs to. A branch or tag
that no longer exists is named with the repository's newest ones. Correct that
`--deploy` source, or remove the destination if it is retired. Any other Git
failure reports the step, its exit status or signal and Git's redacted reason.
Clone failures omit Git's output because cloning can use private credentials.

There are 1–16 application destinations per setup. Each manifest's
complete component/route map must match exactly one application granted to the
selected target principal, and the builder must grant its project, platform and
runtimes.

Supported manifests contain ready static output (including SPA), shell, Node or
Python static builds, or self-contained native services. Explicit
`build_runtimes`, including `[]`, overrides the ordinary deployment's shared
source marker inference. Otherwise the controller and worker infer tools from
the same pinned checkout. Export serving files through `artifacts`; `output`,
`binary`, or an exec-only service's literal release executable supplies the
default export when `artifacts` is omitted. Ready static output needs no runtime
declaration. For example, a Python static
build can declare:

```json
{
  "version": 1,
  "build_runtimes": ["python"],
  "components": [{
    "name": "site",
    "type": "static",
    "domain": "{{domain}}",
    "build": "python3 scripts/build.py",
    "output": "dist",
    "artifacts": ["dist"]
  }]
}
```

Services require a literal `binary` export or an `exec` command starting with
`{{release_dir}}/relative/executable`. The verified executable must be a
self-contained x86-64 ELF executable. The default binary command receives
`HOST=127.0.0.1` and `PORT`; manifests can instead declare arguments and
`runtime_env`, with matching exact runtime grants in the target policy.
Automatic and explicitly granted fixed ports, canonical health paths, managed
working directories, SQLite backups and public UDP declarations are supported.
Persistent data remains in the ordinary deployment's shared directory when
the same target root and component names are retained.
Services may request a target-owned `runtime_binding` ID, with a matching target
runtime grant and a separately provisioned private file. See
[runtime secret bindings](runtime-bindings.md) for setup, rotation and recovery.

A ready SPA and Go API can share one application and release bundle:

```json
{
  "version": 1,
  "build_runtimes": ["go"],
  "components": [
    {
      "name": "site", "type": "static", "domain": "{{domain}}",
      "path": "/", "output": "public", "artifacts": ["public"], "spa": true
    },
    {
      "name": "api", "type": "service", "domain": "{{domain}}",
      "path": "/api", "port": "auto", "health": "/health",
      "build": "mkdir -p bin && CGO_ENABLED=0 go build -trimpath -o bin/api .",
      "binary": "bin/api", "artifacts": ["bin/api"]
    }
  ]
}
```

This example assumes a Go module at the repository root and committed frontend
assets in `public`. SPA deep links use the frontend fallback; `/api` requests
retain their prefix and query when proxied, and API errors remain API responses.
The target policy must authorize both components as one complete application.
A separately authorized application can retain a neighboring route such as
`/neighbor` on the same domain. This example does not build an npm frontend.

The selected-builder flow refuses Godot/interpreter services, `env_file`,
unmanaged working or database paths, alternate proxy settings and publishing
workflows. A manifest may also declare `ci`, but deployment runs only its
component build commands; CI install/build/test steps require a separate workflow
build. CI-only manifests cannot be deployed.
Environment grants are literal administrator-approved configuration;
do not put secrets in manifests or policy drafts. It also refuses target
Go, Node and Godot installation flags, build-host and legacy app-server roles,
network activation and custom setup steps. SSL and Cloudflare settings are
installed through administrative setup and retained separately from artifact
authority. Cloudflare with SSL retains an HTTP origin without an ACME redirect;
direct SSL uses the shared certificate and nginx helpers. Delivery reuses valid
installed certificates; new certificate issuance waits for final profile setup
to configure web ingress. Until that succeeds, routes without a certificate use
HTTP. `--python`
remains a profile option that installs Python tooling and uv; a Python static
build needs Python on the builder, not that target flag. The broader manifest
examples below describe ordinary target builds; they do not expand this bounded
scope.

The controller checks sources, grants, tools and limits before minimally
enrolling the target. It also checks retained-artifact capacity when the
installed target runtime can supply that observation, as described below.
Enrollment preserves the saved profile. It reserves all applications before
submitting builds, stages every verified artifact before the first activation,
then activates sequentially.
The final full profile runs in artifact mode under exclusive target maintenance,
checking exact installed releases and current completed admissions before its
first profile mutation. It omits reenrollment. Several activations and profile
application are separate durable boundaries, so the entire setup is not atomic.

The target retains artifact mode and installed release evidence, without the
builder reference or builder credentials. Local `basaltw refresh` reconciles
retained descriptors and bundles without fetching application source, contacting
a builder or invoking a compiler. Missing, unsafe or unavailable inputs refuse
with controller deployment guidance. Patches preserve omitted builder selection;
`--no-build-on` clears the controller's selection and artifact mode.

To update a saved selected-builder deployment from v1 to v2:

```bash
basaltw patch web.example.com --deploy app.example.com 'https://github.com/example/app.git#tag=v2'
```

The patch deploys and saves the change; no subsequent `deploy` is needed to
finish it. Use `basaltw deploy web.example.com --yes` later to replay the saved
selection. `deploy` matches saved hosts, names and tags before validating the
matched profiles, so unrelated retired setup fields can stay in the workspace.
The patch replaces the source for the named destination, preserving
omitted sibling destinations and the saved builder. Subsequent saved deployments
use v2.
Comma-separated destinations are updated individually. Domain case, a final DNS
dot, an omitted root slash and trailing path slashes are normalized for matching;
path case remains significant. Identical repeated selections collapse, while
different sources for the same normalized destination within one patch are
rejected before source preparation or transport. These rules also apply when
explicitly selecting or switching builders in the patch. Ordinary target builds,
including a patch with `--no-build-on`, retain their existing full-pair merge
behavior; artifact mode or enrollment alone does not enable replacement.

Dry runs clone and pin sources in disposable local storage and perform read-only
SSH capability/platform probes using existing trust. They never bootstrap,
reserve, submit builds, stage, activate or save setup state. Storage preflight
uses each application's maximum artifact bytes and entry count. It includes
space for every bundle and live release plus the temporary copies needed for
one application at a time. During apply, a filesystem or logical staging
shortfall on an eligible installed target triggers one cleanup pass before
bootstrap or delivery. Setup uses the failing filesystems' byte and inode targets
and the proposed staging quota. It can reclaim disposable caches and retire
proven superseded bundles without waiting for the daily grace period. Current
bundles and unfinished operations remain protected. Setup measures capacity
again and reports any remaining shortfall. A busy or unavailable installation
can defer cleanup. Dry runs and builder capacity checks are read-only.

The daily timer's default free-space target is 1536 MiB. If delivery still
refuses, preview [host storage maintenance](../storage/host-maintenance.md#preview-and-apply)
on the target with the reported thresholds. Use `--pressure` for system
caches, `--payloads` for eligible retained build bundles, and `--account`
for the setup account's caches.

The builder also needs logical headroom and input and job slots for every new
request. [Terminal reservation settlement](build-systems.md#inspect-capacity-and-retain-evidence)
reclaims unused logical charges while retaining the build payloads. The target
needs a payload record slot for every application and enough logical byte
headroom for the whole deployment. Setup normally reads the retained charges
over pinned root SSH and compares them with the proposed enrollment limits
before enrollment or build submission. The estimate uses each request's maximum
bundle and expanded size. If the installed target cannot load the expected
modules before its update, setup warns that this logical check was skipped.
It still checks filesystem space and inodes, and stops on a measured shortfall
after any eligible cleanup. Staging enforces the enrollment limits under the
store lock against actual bundle sizes. If staging refuses for lack of capacity,
address the shortage and use `--retry-build-setup` to reuse completed builds. A
successful import is not a version comparison; verify the matching source
independently.
Completed bundle retirement frees payload record slots and releases most of
each reservation. If protected payloads still fill the store, review
`--build-max-bytes` and `--build-max-records`. See the
[capacity guide](build-operations.md#choose-maintenance-by-the-exhausted-resource).

If a generated policy exceeds the target's available storage, check the expected
build outputs before lowering their limits with
`--build-target-auto --build-limit artifact_bytes BYTES
--build-limit artifact_entries COUNT --dry-run`. Each limit applies to every
application, and builds that exceed it fail. Non-dry attempts
retain private inputs under `<workspace>/build-setups/HOST-HASH`. Each new attempt
first [archives older ones](../agents/contributing/build-setup-history.md#automatic-retention):
the three newest stay complete for up to seven days, and the rest keep their
receipts and request records without sources or bundles. An unfinished setup's
attempt is never archived. This does not free builder or target slots. On failure or an uncertain
response, preserve the durable guard, pinned sources, prepared inputs, delivery
receipts and exact request/operation IDs. Staging can retry the same upload once
after a target storage check and cleanup. Other uncertain mutations, including
final profile application, retain their guards for reconciliation. An existing
saved profile is replaced only after a
successful conversion, builder switch or return to target builds. The controller
saves the applied selection before clearing the build journal. Failed runs
are recorded in history. While the controller journal is unfinished, ordinary
`setup`, `patch` and `deploy` from that workspace refuse to apply changes to
that target, including `patch --no-build-on`. See [controller setup](../agents/contributing/build-setup.md),
[source preparation](../agents/contributing/build-setup-sources.md) and
[planning](../agents/contributing/build-setup-plan.md) for detailed contracts.

If an initial conversion stopped in `bootstrapping` before enrollment, add
`--resume-build-bootstrap` to the original `setup` command with `--build-on`
and run it from the same controller workspace. Use the same configuration and
builder. Basaltwater checks the retained requests and source snapshots and
probes the target over its existing SSH pin. It resumes the same attempt if
delivery has yet to start and the target has no pending setup, enrollment or
conversion snapshot. It skips guest provisioning and uses the retained sources,
request IDs and idempotency keys for delivery. If any check refuses, retain the
journal and inspect the reported state before continuing.

### Reuse one build on several servers

When a `--build-on` setup succeeds, the controller keeps its bundles. A later
deployment of the same commit, such as production after stage, delivers a copy
of that bundle. It skips the source upload, the builder queue and the build, so
production gets the files that ran on stage. Destinations of one deployment that
need the same build also share it. Setup names the deployment that made a reused
build, and `--dry-run` says whether each application would reuse a build or need
a new one.

No setup is needed. A build is reused when all of these match:

- the commit, its `basaltwater.json` and the Git tags it can reach
- the builder and its reported versions of the tools this build needs
- the build commands, environment, exported files and platform

Everything else about a deployment stays separate. Each target checks the bundle
against its own grant, runs its own health and release checks, and can roll back
by itself. Builds cannot read their destination, so a build that needs different
content for stage and production must get it at run time.

**Tag after testing on stage.** A new tag changes what a build can read, for
example through `git describe`, so by default the tagged commit is built again.
Setup says when only the tags differ. If the site's build does not use tags, set
this at the top level of its `basaltwater.json`:

```json
"build_reuse": "ignore-tags"
```

Then deploy a branch to stage, tag the commit you confirmed, and deploy the tag
to production:

```bash
basaltw patch stage.example.com --deploy stage.example.com 'https://github.com/example/site.git#branch=main'
git tag v2 && git push origin v2
basaltw patch www.example.com --deploy www.example.com 'https://github.com/example/site.git#tag=v2'
```

Tag the commit that stage runs. If the branch moved on after the stage
deployment, `git tag v2` on its newest commit selects a different build.

**Tag before stage.** Deploy the same tag to both servers. The tags match, so
production reuses the stage build without a setting.

To build again anyway, add `--rebuild` to `setup`, `patch` or `deploy`. The new
build replaces the kept one after the deployment succeeds. Use it when a build
fetches something that changed, such as content from an API. Sites that always
fetch content while building can set `"build_reuse": "never"`. See the
[manifest field](deployments-manifests.md#reuse-of-finished-builds).

The builder reports one Node version. If you update a different installed
version that this project selects, use `--rebuild` to pick up the change.
The builder must still be reachable and have room for the build, because a kept
build that fails verification is built again. If a server rejects a reused
release, `--retry-build-setup` sends the same build unless you add `--rebuild`.

Kept builds stay in `<workspace>/build-cache` for up to seven days from the
deployment that built them. The oldest go first when they exceed 4 GiB together
or leave less than 8 GiB free. Only deployments from the same controller workspace
can reuse them, and deleting the directory only costs a new build. A kept build
that is missing, changed or unreadable is built again.

### Retry a build or stage on the same target

Add `--retry-build-setup` to the original `setup --build-on` command in the same
controller workspace. Use the Basaltwater release or source revision that
started the setup and keep the original target, builder and setup options.
Recovery remembers an original `--rebuild` request. Adding it on retry skips
the cache for applications still awaiting a build. An upload already in
progress always resumes with its original bundle.

For an interrupted wait, setup checks the original build ID and picks up the
queued, running, or completed build. A delivery that stopped after its
reservations, before it used the builder, continues from there. If the wait
stops because the worker is down or an interrupted lease requires recovery,
address the builder condition first. After an interrupted upload, setup
resends the bundle. The target checks any partial file against the start of
the upload before appending the remaining bytes and verifying the full bundle.
Both paths preserve the original request IDs, operation
IDs and generations, and reuse any acknowledged stages. Setup can renew expired
reservations after confirming that all are still desired and unactivated. A
superseding admission, an unfinished activation, a mismatched partial file or
ambiguous publication requires inspection. A remaining storage shortage is reported
with the guard still in place so the command can be rerun after capacity is
available.

For a failed, expired, or cancelled build, setup verifies the terminal job and
the target's recorded admissions before switching to a replacement. If delivery
stopped during submission, the builder's administrative probe must confirm the original request has neither
a retained input nor a job. Update the builder if it lacks this probe. Basaltwater
checks the replacement sources and capacity before cancelling the previous
admissions. Re-pinning can pick up a newer commit on the same branch.
The retry uses the existing guest, enrollment and conversion state. If a
cancellation reply is lost, rerun the command to verify its outcome and
continue. An unfinished activation, a superseding admission, or a submission
with retained builder input or job evidence still requires inspection.

If a new release fails its health or [release check](release-and-live-checks.md#release-checks),
the target restores the previous release and cancels that admission. Once the
target confirms this, the same option builds and delivers the current commit.
`deploy` and `patch` also accept `--retry-build-setup`, so a saved setup can be
retried with `basaltw deploy HOST --retry-build-setup`. Use the command that
failed. If the rollback itself could not be verified, inspection is still
required.

Builder retention is separate from these controller workspaces and target
releases. See [builder capacity and maintenance](build-systems.md#inspect-capacity-and-retain-evidence)
for local-root capacity inspection, exact-revision settlement, source/log
pruning and successful bundle release. Administrators can run these actions
through normal root or sudo SSH sessions; forced-command transport contexts
are rejected. They never reclaim input/history slots. Downloading a bundle does
not release its retention.
Use the [operations guide](build-operations.md) to add sites, update saved policy
snapshots or distinguish logical quota, physical storage and record exhaustion.

Staging failures report the target operation ID when a typed request started.
`artifact_byte_limit` and `artifact_record_limit` identify target logical
limits. `storage_exhausted` identifies a filesystem capacity or quota error.
The target removes that attempt's partial files. Free enough space, then rerun
with `--retry-build-setup`.

For a bounded offline view of an unfinished controller build setup, use the
release or source revision that started it from the controller checkout or
installed environment, as the evidence owner. Give the original absolute
journal path:

```bash
python3 -B -m lib.builds.setup_recovery --journal /absolute/workspace/build-setups/HOST-HASH/setup.json
```

Keep `-B` (or set `PYTHONDONTWRITEBYTECODE=1` at startup): ordinary Python package
imports can create bytecode caches before this module starts. The inspector
requires existing protected evidence and idle locks, reads only fixed associated
metadata, and emits at most 64 KiB for at most 16 applications. It reports original
replay identities, known admission IDs and locally saved acknowledgements or
unresolved intents, with unknown IDs left `null`. It always reports remote state
as `unobserved` and payload contents as `unverified`; a saved completion does not
clear an unfinished guard or prove current target state. Unsafe, malformed,
conflicting or missing required evidence refuses without repair. This command
does not contact hosts, inspect payloads, resume, reset, retry or delete anything.
See the [offline inspection contract](../agents/contributing/build-setup.md#offline-unfinished-setup-inspection)
for permissions, read limits, output and refusal semantics.
