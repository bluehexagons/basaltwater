# Connect an existing project to Basaltwater

Read the project instructions, release scripts, CI files and package metadata.
Check `basaltw manifest --help` for installed command support. If the installed
version lacks a helper, use the native commands and the linked schemas. Preserve
working automation. Make only the changes needed for the requested outcome.

| Goal | Repository inputs | Verification |
| --- | --- | --- |
| Test pushes | Root `basaltwater.json` with explicit `ci` steps and `components: []` for CI only | Run reviewed commands locally, then verify an authorized signed push on the worker |
| Deploy a site or service | Components, build hooks, output paths, runtime settings | Check the built tree or executable and verify the intended route after authorized deployment |
| Import GitHub releases | Release assets and optional `.basaltwater/publishing.json` on the default branch | Match filenames and destinations to the same release for Testing and Default |
| Publish from another Git host | Completed export or shared build ZIP and completion record | Verify the publishing VM can read the exact version and its record |

## Rehearse a build

1. If the root manifest exists, run `basaltw manifest validate --json` and
   `basaltw manifest check --json`. Otherwise preview with
   `basaltw manifest init --dry-run --json`. In a mixed repository, try
   `--kind make` when Make owns the build. Inspect targets and dependencies.
   Confirm that an aggregate check builds and tests everything intended.
   For Godot with one Web preset, try `--kind godot-web` and check that the
   installed engine and Web templates match. Review the `exports/web` path.
   Retain the site component only for projects that need deployment.
2. Save the reviewed proposal with `basaltw manifest init` and the same kind,
   or adapt the [manifest examples](https://github.com/bluehexagons/basaltwater/blob/main/docs/agents/project-manifests.md)
   for a custom layout. Use literal argv, step directories and nonsecret
   environment overrides. Include required install steps and lockfiles.
   A deployment needs its own build hooks even when explicit CI runs the same
   commands. Check output paths against actual build products. Avoid serving
   the repository root or exporting credentials, caches and source by accident.
   If a service declares `public_udp`, pass the port as `{{udp_PORT}}` so
   [several deployments can share a host](https://github.com/bluehexagons/basaltwater/blob/main/docs/services/deployments.md#several-deployments-of-one-server).
3. Inspect `basaltw manifest ci --dry-run --json`. In a trusted checkout run
   `basaltw manifest ci --json`. It runs with your environment. Logs go to
   stderr. Inspect `step_results` for stage, step, status, elapsed time and
   exit code. Use `--stage test` to repeat tests alone after prerequisites exist.
   Use a project's native checks if it has no explicit CI steps.
4. Record the runtime versions and required tools. Check what the managed
   worker supplies, especially Make, game engines, SDKs and export templates.
   Local success does not verify worker availability, a remote deploy, or
   [signed webhook enrollment](https://github.com/bluehexagons/basaltwater/blob/main/docs/services/webhook-builds.md).
   For a webhook, verify the repository and branch allowlists, signature setup
   and the exact committed revision. Keep enrollment and secrets off the repo.

## Rehearse publishing

Start with
`basaltw agent manifest . --capability development --capability publishing --json`.
Inspect `project_build` and `publishing.plan` when available. Run the offline
`check_argv` for existing plans and `ci_preview_argv` for explicit CI. Fix invalid plans in place. A configured plan says nothing
about credentials, storefront access or authorization to publish.
For GitHub, inspect the release job's actual asset names. A workflow artifact
alone is insufficient. Keep version and edition naming stable across releases.
Use a separate restricted Testing page or Steam beta branch. Skip generating a
plan when one exists. A starter for an itch.io browser game follows.

```bash
basaltw manifest init-publishing --itch studio/fable --testing-itch studio/fable-test \
  --channel 'web=fable-web-{version}.zip' --dry-run --json
```

For a Steam project with two wrapped archives and version branches, preview

```bash
basaltw manifest init-publishing --steam-app 1000 --testing-branch canary \
  --depot '1001=fable-win-{version}.zip' --depot '1002=fable-linux-{tag}.tar.gz' \
  --unwrap --version-branch 'v{major}.{minor}.x' --stable-line 1.2 --dry-run --json
```

Use the project's intended Steam branch names and confirm who can see
Testing. Use `--unwrap` only if each archive has one outer directory.
Review the normalized destinations and repeat without `--dry-run` to create
the plan. Combine both storefronts in one command. With `--testing-branch`
and no `--testing-itch`, the public itch.io page gets its own release step.
The panel lists itch.io, Testing and Default as a suggested order, and each
step can run on its own. Repeat `--channel` for desktop downloads. For demos, edit the
[version 2 plan](https://github.com/bluehexagons/basaltwater/blob/main/docs/workstations/game-publishing.md#keep-publishing-mappings-in-the-repository).
The root manifest's `publishing.languages` configures public communications
only. A GitHub publishing plan can stand alone.

```bash
basaltw manifest check --tag v1.2.3 --assets-dir dist --json
```

Use the project's tag and repository-relative output directory. Add
`--checksums SHA256SUMS` if that directory contains a trusted SHA-256 list.
Check `ok` and the resolved `release_assets` for each stage and depot. For
future lines outside `stable_line`, rehearse with `--testing-only`. Repeat
without it before promotion. The version branch, Testing and Default share
one Steam BuildID and are recorded separately. Verify the branch exists in Steamworks.
Inspect the packaged output and confirm
browser exports have a lowercase `index.html` at the prepared root. Check
relative asset paths and test browser play. For other Git hosts follow the
[completed build workflow](https://github.com/bluehexagons/basaltwater/blob/main/docs/workstations/game-publishing.md#start-with-another-git-host).

Check that Git includes the plan. If the project ignores `.basaltwater/`,
expose only the reviewed plan and keep private state ignored. When authorized,
review and import the committed plan in the panel. Confirm
Testing covers every intended Default build and Steam depot. Verify storefront
visibility and the first itch.io browser setup. Keep build identity fixed
through both stages. Project setup alone does not authorize uploads, access
changes, public releases or approvals. Report local evidence and outstanding
worker, VM and storefront checks separately.
