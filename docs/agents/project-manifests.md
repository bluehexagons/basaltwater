# Project setup and manifests

[Documentation index](project-tooling.md)

## Related checkouts and host roles

CachyOS and Debian profiles support native game, Godot and asset-authoring
workflows. Choose the profile for the actual OS and the checks the project needs.
Debian also supports Basaltwater's managed build, publication and server roles;
CachyOS supplies native KDE development and hardware playtesting. A host doctor
establishes prerequisites; each repository owns its validation gates. See the
[development comparison](../workstations/cachyos-game-development.md#comparable-development-checks)
for distinct hardware/software evidence.

Both profiles clone primary repositories under `~/repos` by default. Set
`--agent-workspace /absolute/path` to choose another root. Keep related
checkouts as siblings only when the project's scripts expect that layout.
Discover the actual paths before using `../NAME`. Managed worktrees can live
elsewhere: use `git worktree list` and explicit source-root options where
supported. Each worktree needs its own ignored dependencies and build products.

Repeated `--repo HTTPS_URL` options clone missing repositories. Existing
checkouts must match the requested origin; a trailing `.git` or slash does not
change that identity. Different owners, hosts, or transports remain distinct.
Setup preserves existing branches and worktree contents without pulling,
resetting, installing project dependencies, or running repository scripts.
Adding a checkout to T3 Code is a separate operation in the selected desktop
or web environment; use its Add project UI or supported project CLI with the
absolute checkout path. Preserve application state and register each checkout
once. The development checkout of Basaltwater and its managed installed source
are separate; `basaltw upgrade` updates the installed CLI on its chosen channel.

See [CachyOS game tooling](../workstations/cachyos-game-development.md) and
[Debian native tooling](project-native-builds.md#debian-native-game-development) for host bundles.
Optional project layouts and release commands belong in the
[integration guides](../integrations/README.md).

## T3 Code project actions and worktrees

Use the repository's `t3.json` to share actions through T3 Code's project
Actions settings. In a Linux checkout, Basaltwater's actions invoke `make check-fast` and
`make check-ci` using the checkout's `.venv` when present. Install development
dependencies using the [contributor guide](contributing/README.md) first.

Projects that benefit from sparse worktrees can set `worktreeSparsePatternsPath`
to a committed non-cone sparse-checkout pattern file. Check the revision you
intend to start from, and repeat `--require-file` for tracked files needed by
worktree setup, project instructions, and the affected area.

```bash
basaltw manifest check-t3-worktree --ref HEAD \
  --require-file AGENTS.md --require-file scripts/worktree-setup.sh --json
```

The command reads committed Git objects and reports the commit, `full` or
`sparse` status, and the pattern path if configured. It checks the sparse
field independently of the rest of the T3 project schema. For sparse
inclusion checks, use a Git version with `sparse-checkout check-rules`.
The command writes no Git or worktree configuration and runs no project
scripts. Run it for each selected Git repository and its actual base revision
when using T3 0.1.12 multi-repository projects. A plain project folder can have
its own live `t3.json` and custom `worktreeLayout` commands. The preflight reads
only the selected repository's committed file and refuses a declared custom
layout. Verify the project's selected repositories, any shared paths, and the
setup result in a disposable T3 worktree.
[Upstream multi-repository projects](https://github.com/pingdotgg/t3code/blob/v0.1.12/docs/user/multi-repo-projects.md)

For Antistatic, run `basaltw manifest check-t3-worktree --antistatic --json`
in the selected game checkout to check all three repositories at their
current revisions. Use the [shared test runner](shared-project-tests.md)
for checkout selection, queued gates, encounter evidence and Windows checks.

## Initialize a manifest

[Survey the project](../reference/cli-project-workflows.md#survey-a-project) first
to see which files exist and which kind this command would infer.

`manifest init [REPOSITORY]` inspects project files without executing scripts,
installing dependencies, or contacting a deployment target. It writes a
version 1 `basaltwater.json` only when no manifest exists. Existing manifests
are validated and preserved; malformed files, symlinks, and retired `infra.json`
files fail instead of being replaced. `--dry-run` prints the proposal without
writing. `--json` includes the inferred kind, proposal, review guidance, and
documentation link for coding agents.

| Structure | Default proposal |
| --- | --- |
| Vite, Astro, Create React App, Angular, or SvelteKit package | Static output, usually `dist/`; CRA uses `build/` |
| Express, Fastify, Koa, Next, Nuxt, or Nest package with `start` | Node service using its package manager's start command |
| Other Node package, including Electron applications | CI workflows without deployment components |
| Go module with one root or `cmd/*` main package | Built executable and loopback service |
| Go or Node server plus `frontend/`, `client/`, or `web/` site | API service plus static frontend |
| `index.html` at root, `public/`, `static/`, or `html/` | Ready static site |
| Make project with conventional targets | CI only, using the project's existing targets |
| Godot project with one Web preset and no other detected build system | Headless release export, HTML entry check and a `godot-web` site |

Override inference with `--kind node-site`, `node-package`, `node-service`,
`go-service`, `full-stack`, `static`, `make`, `godot-web`, or `publishing`. Conflicting package-manager declarations
or multiple Go main packages require explicit review. Custom layouts need a
hand-written manifest.

Use `--kind make` to prefer Make in a mixed project. Automatic detection checks
Make after Node, Go and static sites. The initializer reads the first GNUmakefile, makefile or Makefile
without invoking Make or expanding variables and includes. It prefers a single
`check-ci` or `ci` target. Otherwise it selects `build` when available, followed by
`check` or `test`. Verify prerequisites and add any missing steps. Make, export
tools and SDKs must already be available to the worker.

`--kind godot-web` reads the Web preset name from `export_presets.cfg`
without launching the editor. Review the preset, import settings and
`exports/web` directory. Use matching Godot and Web template versions on the
build machine. The generated test checks for a nonempty `index.html`. Add
game-specific checks and verify browser play separately. For storefront-only
CI, keep the `ci` section and set `components` to `[]`.

Inference is a starting point. Review the actual build output, framework
adapter/SSR settings, commands, routes, and base URL. For example, SvelteKit
needs a static adapter to be served as static files; use a service manifest for
SSR. Configure service arguments, executable/PATH, loopback binding, health
checks, secrets, and persistent state using the [deployment guide](../services/deployments.md).
The generated Go environment is a suggestion: verify that the server honors
those variables. API and frontend hostnames/base URLs also need review. Commit
the reviewed manifest so developers and CI use the same decisions.

## Check public services

Declare checks of a deployed service or site in `live_checks` instead of a
scheduled CI job. Basaltwater can run them on an interval from a machine that
stays on. A service can also reject its own bad releases with `release_check`.
See [release and live checks](../services/release-and-live-checks.md).

## Project browser tests

Projects made with Basaltwater own their UI compatibility. Declare the supported
engines, locked Playwright version, local browser command, and fast CI command
in the project's README and agent/contributor instructions. Use pinned Chromium
as a useful primary baseline and add Playwright Firefox explicitly when Firefox
support is intended. Native Firefox ESR and an unknown connected preview are
separate targets; a discovered browser or successful runtime doctor does not
prove application compatibility.

Prefer intensive cross-browser suites on developer machines and keep CI on fast
unit/service/render checks. Projects can document a different policy when their
cost or release requirements justify it. For example, a project with the
corresponding package scripts might document:

```bash
npm ci
npm run check             # Fast CI gate, no browser payload download
npm run test:browser      # Local Chromium + Firefox application checks
```

These are project-owned script names, not commands Basaltwater generates.
Install payloads explicitly with that project's locked Playwright CLI; preserve
its package manager and lockfile, and do not borrow an unrelated managed browser
runtime. Bound workers using the developer machine's available memory and CPU,
retain failure evidence privately, use synthetic credentials and disposable
services, and keep certificate verification enabled. Record each engine's
version and outcomes separately. [Basaltwater's own local suite](browser-testing.md)
illustrates this split without introducing a global browser-support manifest
field. Hosted upstream apps retain their own support policy.

## Repository-owned CI workflows

The optional `ci` object defines `install`, `build`, and `test` as ordered
arrays of literal commands. Each command has `argv`, optional repository-relative
`directory`, and optional `env`. Shell operators are ordinary arguments;
invoke a reviewed shell script explicitly when shell behavior is needed.

```json
{
  "version": 1,
  "components": [],
  "ci": {
    "install": [{ "argv": ["npm", "ci"] }],
    "build": [{ "argv": ["npm", "run", "build"] }],
    "test": [{ "argv": ["npm", "run", "check"] }]
  }
}
```

An empty `components` array requires a CI workflow or publishing metadata and cannot be
deployed as a website. The initializer honors npm/pnpm/yarn declarations and
lockfiles and uses `build` or `compile`. An explicit `check:ci` is the complete
test gate. Otherwise the initializer selects `check`, or one existing script
per row in the first three groups below. It then adds one test script.

| Group | Script names in priority order |
| --- | --- |
| Format | `format:check`, `fmt:check`, `check:format` |
| Lint | `lint:ci`, `lint`, `check:lint` |
| Types | `typecheck`, `type-check`, `check:types`, `types:check` |
| Tests | `test:ci`, `test`, `test:unit`, `test:node` |

`manifest survey` lists declared tools and suggested checks for the root package.
Both commands skip obvious write and watch flags and oxfmt without `--check`.
Review scripts, wrappers and lifecycle hooks before running them. Use `check:ci`
to avoid duplicate suites or interactive tests. Existing manifests stay unchanged.
The [Node starter](../examples/frontend/README.md) shows one complete gate.

Run these commands from the project root after saving the manifest.

```bash
basaltw manifest check
basaltw manifest ci --dry-run
# After reviewing the commands, scripts and dependencies in a trusted checkout
basaltw manifest ci
basaltw manifest ci --stage test --timeout 600 --json
```

`check` reads the working tree, including uncommitted files. It reports stage
counts, build runtimes inferred or declared, component build hooks and export
paths. It checks the worker's combined explicit CI command limits and reports
programs missing from the local PATH before installation. It skips lookup for
explicit paths and steps with their own PATH. It lists each service's public
UDP ports and points out a literal port that would prevent
[several deployments on one host](../services/deployments.md#several-deployments-of-one-server). Confirm
worker capabilities, actual output paths, service settings and the pinned
commit separately. `validate` remains the schema check for `basaltwater.json`.

`ci` runs the explicit steps in install, build, test order. A selected stage
runs alone. Each command starts in its declared directory with the caller's
environment plus step overrides. It can modify files, access credentials or
use the network. This is a local rehearsal without VM isolation or managed
runtime provisioning. Preview shows argv and environment variable names,
so keep secrets out of arguments. With `--json`, stdout contains one result
and stderr carries progress and child output. The first failure stops the run.
Each entry in `step_results` gives the stage, one-based step, elapsed time in
`elapsed_ms`, status (`passed`, `failed`, `timeout` or `error`) and any exit code.
Local CI requires explicit steps and never falls back to component shell hooks.

Generated deployment components also receive their own install/build hooks
for direct deployment. CI uses the explicit `ci` stages, avoiding a second run
of those hooks. Older manifests without `ci` use component hooks during the CI
build stage. Signed webhook builds require a committed manifest and run these
literal commands through the core policy, source store and worker. They produce
build/test artifacts only, without automatic target deployment, status checks
or release publishing. See [signed webhook builds](../services/webhook-builds.md)
for signed pinned pushes, allowlists and optional Cloudflare ingress.

## Check release assets locally

Use this separate workflow when the publishing VM will consume GitHub release
archives. Start with the names produced by the release build. For example,
the following generates a full-game plan for two itch.io pages.

```bash
basaltw manifest init-publishing --itch studio/fable --testing-itch studio/fable-test \
  --channel 'web=fable-web-{version}.zip' --channel 'linux=fable-linux-{tag}.tar.gz' --dry-run
```

For Steam, map a different archive to each depot. This example removes one
outer folder from both archives, rehearses on an existing beta branch, and
reserves Default for the 1.2 line. The version branch for v1.2.3 is v1.2.x.

```bash
basaltw manifest init-publishing --steam-app 1000 --testing-branch canary \
  --depot '1001=fable-win-{version}.zip' --depot '1002=fable-linux-{tag}.tar.gz' \
  --unwrap --version-branch 'v{major}.{minor}.x' --stable-line 1.2 --dry-run --json
```

You can combine the two storefronts in one command. Match archive patterns
to share a build across storefronts. With `--testing-branch` and no
`--testing-itch`, itch.io gets its own release step, listed before Steam.
Steps can run in any order. Omit both for Default only. Use `--unwrap` only when **every** archive has a
single outer directory. Review the JSON and repeat without `--dry-run` to
create `.basaltwater/publishing.json`. Existing plans are preserved. Edit the
[version 2 plan](../workstations/game-publishing.md) for demos or different
folder layouts on itch.io. A standalone plan needs no root manifest.

```bash
basaltw manifest check --tag v1.2.3
basaltw manifest check --tag v1.2.3 --assets-dir dist --json
basaltw manifest check --tag v1.2.3 --assets-dir dist --checksums SHA256SUMS
basaltw manifest check --release v1.2.3 --json
basaltw manifest check --tag v1.3.0 --testing-only
```

The first command resolves filenames and checks Testing coverage for Default.
With `--assets-dir`, the Steam example expects `dist/fable-win-1.2.3.zip` and
`dist/fable-linux-v1.2.3.tar.gz`. The directory must be repository-relative.
The checker uses the importer's ZIP metadata and streaming GNU or ustar
tar.gz checks. It validates paths, entry types, size limits and wrapping,
including lowercase `index.html` at the prepared root of browser builds.
Omitting `unwrap` assumes no unwrapping locally. Confirm VM settings separately.

For browser channels the checker applies [itch.io’s HTML5 limits](https://itch.io/docs/creators/html5)
after unwrapping (1,000 files, 240 characters per path, 500 MB total and
200 MB per file, using decimal MB). It reads up to 2 MiB of the entry page
to check common script, media and stylesheet paths for leading slashes,
missing files and incorrect case. Test runtime requests, CSS dependencies,
module imports and gameplay in a browser.

Use `--release TAG` instead of the local file options to check one published
release or prerelease on the checkout’s GitHub `origin`. It uses the **local**
plan, reads the saved GitHub CLI login when available and downloads each
distinct mapped attachment once into temporary storage. The publishing
importer requires an uploaded asset with a matching size and SHA-256 digest.
Use `--testing-only` with either source to limit the mappings.

The optional SHA-256 list lives in the archive directory. Use `sha256sum`
format with plain filenames and one digest per mapped file. Compare against
a trusted list. The check never extracts or runs project files and does
not execute HTML or JavaScript. In JSON, `release_assets`
identifies the provider, stage (`itch`, `testing`, `live` for Default, or `advanced`),
edition, destination and resolved file. Steam rows include app, depot and
branch. File checks add sizes and file counts. Digest checks add `sha256` and
`checksum_verified`.

The last command checks only Testing for a future release while the stable
line still limits Default. It requires a Testing track. Run the full check
again before promotion. Checks stay offline unless you use `--release`. Commit the reviewed plan on the default branch for panel import.
Verify the actual release assets, branch access and storefront visibility
separately. These commands never upload files or approve publication.

## Publishing language declarations

Version 1 accepts `publishing.languages` for public communications. Missing
settings default to English only. For English and Spanish use
`{"publishing":{"languages":{"source":"en","supported":["en","es"]}}}`
in a complete manifest. Additional validated language tags are accepted;
English/Spanish workflows have structural tests, with live provider rendering
still requiring qualification. These settings do not assert in-game localization.

`basaltw manifest init --kind publishing` creates a metadata-only game manifest
with `components: []`. Edit and commit language settings in the repository;
the panel reads them without changing the manifest. Credentials, schedules and
human approvals stay in private VM state. Older Basaltwater versions reject
the extension and need upgrading. See [VM game publishing](../workstations/game-publishing.md)
for uploads, translations and review.

## Installed CLI and source context

Use `basaltw agent manifest --installation-context --capability installation
--json` to compare the invoked CLI with the managed source. Default roots are
the existing account's `~/.local/share/basaltwater` on CachyOS and
`/opt/basaltwater` on other managed hosts. A custom installation can pass
`--managed-source /absolute/source`, which also requests this context.
Neither flag changes a launcher, checkout, setup record or service.

`installation_context` keeps invoked/managed provenance, source-activation
and copied-snapshot receipts, and CachyOS's last successful setup receipt
separate. `same_revision` compares full known commit IDs only: true means the
recorded revisions agree, false means they differ, and null means evidence
is unavailable. Dirty/unknown worktree state remains in the source records;
revision agreement does not verify identical files or a completed setup.
Code-only upgrades can legitimately differ from the last setup revision.
An intentional developer launcher is retained even when its checkout differs.

On CachyOS, the optional view also observes the managed T3 web unit's state and
invocation through the existing owned user bus. It never starts a bus/service,
reads logs or command arguments, or infers loaded code from installed files.
The service source remains null without a revision receipt; desktop T3 is a
separate application and is not qualified by this unit observation. Other hosts'
running-service and last-successful-setup context remain unobserved here.
Unknown/older receipt schemas, unsafe files and missing revisions stay unknown;
saved setup arguments and private paths are omitted from source context.
