# Project tooling and game publishing

[Documentation index](command-line.md)

## Project manifests and Node runtimes

These commands operate on local project files and toolchains without selecting
a saved host. Paths default to the current directory.

### Survey a project

`manifest survey [REPOSITORY]` reports which optional Basaltwater files a Git
checkout has and whether they still match the project. It reads files, asks Git
about paths and runs no project code. A subdirectory selects its whole checkout.
Findings leave the exit status at 0, because the survey itself succeeded. A
path outside Git returns 2.

With `--json`, `items` has one entry for each file:

| `name` | File | Findings include |
| --- | --- | --- |
| `instructions` | `AGENTS.md` and Claude Code's files | Links to missing files, `CLAUDE.md` without an `@AGENTS.md` import |
| `build` | `basaltwater.json` | The problems `manifest check` reports, built output that Git would add |
| `recipes` | `basaltwater-agent.json` | Artifact directories that Git does not ignore |
| `t3` | `t3.json` | Missing icon or sparse pattern file |
| `publishing` | `.basaltwater/publishing.json` | Default builds that Testing does not cover, private records that Git would add |
| `cleanup` | `.basaltwater/cleanup.json` | Generated directories that hold tracked files |
| `node` | `.node-version` or `.nvmrc`, only with a `package.json` | No pinned version, a pin that `basaltw node` does not support or that breaks `engines` |

- `status` is `configured`, `absent`, `invalid` or `not checked out`. The last
  means that Git tracks the file and this checkout lacks it, as in a sparse worktree.
- `git` is `tracked`, `untracked` or `ignored`.
- `add_when` says when an absent file is worth adding. `next_argv` is a literal
  command for the next step. `detected_kind` is the kind that `manifest init` would infer.
- `missing_tools` names programs that CI steps or recipes need and this
  machine's `PATH` lacks. It is not a finding, since a worker can supply them.
- `unlisted_output` names ignored top-level directories that the cleanup policy
  does not cover, without dependencies, caches, and editor or agent settings.

CI steps, component hooks, recipes, T3 actions and cleanup scripts are checked
for package scripts and source files that do not exist. The check skips what it
cannot resolve by reading, such as shell expansion, a Windows path, another
workspace package, a submodule or a command after `cd`. A missing file that Git
ignores counts as build output.

### Prepare and check a manifest

`manifest init` proposes a version 1 `basaltwater.json` from project metadata
without executing project scripts. `--dry-run` previews the proposal; normal
initialization writes it only when no manifest exists. Existing manifests are
validated and preserved. Review inferred commands, outputs, service settings,
and routes before committing the proposal. `--kind` accepts `auto`, `node-site`,
`node-package`, `node-service`, `go-service`, `full-stack`, `static`, `make`,
`godot-web`, or `publishing`.
`manifest validate` checks an existing manifest without modifying it. Both
subcommands support JSON output.

`manifest check` reviews CI stages, runtime selection, deployment exports and
GitHub release mappings. Either project file may stand alone. The check stays
offline unless you pass `--release v1.2.3`, which downloads and verifies
mapped attachments from the checkout’s GitHub origin. For local builds use
`--tag v1.2.3 --assets-dir dist` to inspect ZIP and tar.gz layouts.
Add `--checksums SHA256SUMS` to verify each mapped file against that list
in the assets directory. Use `--testing-only` with a tag to skip Default
eligibility during rehearsal. Run the full check before promotion.
Static components include their output, mount and SPA setting. Each has
`check_output_argv` and `rehearse_argv` arrays for use after the native build.
The suggestions appear even before an output directory exists. The check
never runs them.
`manifest init-publishing` requires `--itch` with repeated `--channel` mappings,
`--steam-app` with repeated `--depot` mappings, or both. Set `--testing-branch`
for Steam Testing and `--version-branch` for version branches. Preview with
`--dry-run`. See the
[project workflow](../agents/project-manifests.md#check-release-assets-locally).

`manifest ci --dry-run` previews explicit steps. In a trusted checkout,
`manifest ci` executes them with your environment and stops at the first
failure. Use `--stage` to run one stage alone. The total `--timeout` defaults
to 3600 seconds and accepts 1–14400. All three commands accept `--json`.
CI sends child output to stderr. JSON `step_results` records each attempted
stage and step with status, elapsed milliseconds and any exit code. A failed child returns 1 with its status
in `exit_code`, invalid input returns 2 and a timeout returns 124.

`manifest live-checks` runs the project's [live checks](../services/release-and-live-checks.md#live-checks)
with your environment. It runs every selected check, even after a failure, and
returns 1 if any failed. `--check NAME` selects one and `--dry-run` lists them.
`--scheduled` shows the last results of the checks scheduled on this machine
without running any, and returns 1 if one is failing.

After building, run `basaltw manifest check-output --component site` from the
repository or pass `--output dist --mount /guide/` for a standalone build.
This offline check reads HTML and CSS on Linux, including base URLs, responsive
images, imports and fonts. It never runs a build. Missing and miscapitalized
local files fail. References outside the mount warn because another component
can own them. Remote URLs and files requested by JavaScript need browser checks.
The output must stay under the repository with no links or special files.
The scan stops after 10,000 entries or 32 directory levels and lists skipped
documents over 4 MiB each or 32 MiB combined. JSON includes up to 50 examples
of findings and skipped documents. Use `--require-complete` with either output
or site checks to fail if size or asset limits cause incomplete coverage.

The offline report includes `total_bytes` and, when the root index was
read, `entry_sha256`. Rehearsal includes this report under `build`. Set `--max-total-bytes N`
or `--max-file-bytes N` to reject a larger directory or individual file.
These are raw sizes of all regular files, including source maps and files
loaded later. Use [page measurements](../agents/browser-automation.md#compare-a-working-page)
for actual network transfer.

Pass `--previous DIRECTORY` to compare against a separate, non-overlapping
previous build under the same repository, assuming the same mount. The old
build must contain HTML. It is inspected for file sizes and immutable assets
only. Each inventory can hash up to 512 MiB of immutable files. A changed
file at an unchanged immutable URL fails with `immutable_changed`. Give it a
new fingerprint and update its references. The `comparison` object includes
`change_bytes`, `immutable_checked`, `immutable_changed`, `immutable_removed`
and up to ten removed paths. Removals alone pass. Test existing tabs when
a previously available chunk disappears.

Use `manifest rehearse --component site` to check the built files against
Basaltwater's Nginx rules. For a standalone SPA use
`manifest rehearse --output dist --mount /app/ --spa --page /app/details`.
Both `check-output` and `rehearse` accept `--spa` with `--output` only.
A component supplies its own fallback setting. The mount is always checked.
Add up to 19 normalized page paths inside it with `--page`. Use paths without
queries or fragments. The static build must contain an index page.

Rehearsal needs Linux, Nginx and `/etc/nginx/mime.types`. It copies up to
512 MiB under a private temporary directory, requires complete offline and
HTTP checks, and removes its copy after stopping Nginx. HTTP uses a private
Unix socket. The command runs no build, browser or backend and opens no TCP
port. It stages only the selected site. Assets supplied by sibling routes
need a combined test. JSON includes the last `stage`, `build` and `delivery`
reports when available, and the staged HTML's `entry_sha256`.

`manifest check-site URL...` requests up to 20 deployed pages and the files they
load from the same address. It changes nothing and needs no checkout. Use the public
address so the check includes the CDN, or loopback HTTP for a local server.
Each successful HTML response includes a `sha256` of its uncompressed bytes.
Pass the rehearsal's `entry_sha256` to `--expect-sha256` to verify the **first**
URL against that entry. This comparison assumes byte-stable HTML. Edge
rewrites and dynamic content can legitimately change the result.

| `issue` | Severity | Meaning |
| --- | --- | --- |
| `page_unavailable` | Error | The page did not return HTML with status 200. Redirects are shown, not followed. |
| `page_mismatch` | Error | The first page differed from the expected HTML digest. |
| `asset_unavailable` | Error | A script, style, font, image or icon did not return status 200. |
| `asset_served_as_html` | Error | An asset returned an HTML page, often because of a fallback route. |
| `module_type` / `stylesheet_type` | Error | A module or stylesheet returned an incompatible content type. |
| `missing_file_served` | Error | A script that does not exist returned something other than 404. |
| `missing_file_kept` | Error | Browsers may keep that 404 for more than an hour. |
| `page_kept` | Error | Browsers may keep the page itself for more than an hour. |
| `fixed_name_kept` | Warning | A file without a fingerprint in its name or query may be kept for more than an hour. |
| `fingerprint_rechecked` | Warning | A fingerprinted file is checked again on every visit. |
| `edge_not_cached` | Warning | Cloudflare still did not have a long-lived file on the second request. |
| `uncompressed` | Warning | Text over 1400 bytes arrived without compression. |

Errors return 1. Warnings alone return 0, because names only suggest which files are
fingerprinted. In `pages`, `rechecked` counts the files that a repeat visit asks the
server about. The check reads page and stylesheet source without running scripts, so
it misses files that code loads later. It does request the engine and game files
that a Godot page names in its configuration. It probes a missing script in each requested directory and local base directory. It covers up to 200 files per site and sets
`coverage_complete` to `false` if it skips any. `--timeout` limits the whole check to
1–300 seconds (default 60). Verify layout and actions with
[`agent browser check-page`](../agents/browser-automation.md#check-page-behavior).
Measure loading in a browser with
[`agent browser measure-page`](../agents/browser-automation.md#measure-a-page-load).

`manifest check-t3-worktree` inspects the selected Git commit for T3 sparse
checkout settings. Use `--ref REF` to select a revision and repeat
`--require-file PATH` to check setup inputs. A committed `worktreeLayout` requires
checking a disposable T3 worktree. See the
[project worktree guide](../agents/project-manifests.md#t3-code-project-actions-and-worktrees).

`node status` reports the selected installed runtime, and `node env` prints a
quoted PATH export for shell activation. Selection honors an explicit
`--version`, project `.node-version` or `.nvmrc` pins, and package Node engine
requirements. `node exec` runs the command after `--` with that runtime while
retaining the current working directory; `--project` selects metadata rather
than changing directories. These commands do not download a missing runtime.
Use `--json` for one result from `node status`, `doctor`, `resolve`, or
`install`. `node env` prints a shell export, and `node exec` forwards the
child's streams and exit code. Neither accepts `--json`; input or selection
failures before dispatch are printed to standard error.
Selection requires `^24.22.1 || ^26.12.1`; unsupported pins and system runtimes
fail with guidance rather than running a project command.

`node resolve` prints an exact supported target for the project's pin and Node
engines, using the official release index for rolling aliases and partial pins.
It changes no runtime or NVM configuration. Deployment preparation uses it to
validate every project target before installing any toolchain.

`node install` explicitly installs the requested version or project pin through
managed NVM. On CachyOS it prepares missing user-local NVM on demand, without
requiring an earlier `--node-versions` selection or a full setup rerun.
Repeat `--package-manager NAME@VERSION` to install exact npm, pnpm,
or yarn versions for that runtime. See [Project tooling](../agents/project-tooling.md)
for selection precedence, supported ranges, initialization examples, and
per-runtime package-manager behavior.

## VM game publishing

Run storefront commands on the publishing VM as its publishing account. They
emit JSON and use VM-local sessions. Register builds and transfer shared ZIPs on
the hosts that hold those files.

```text
basaltw publish status|projects|jobs|runs
basaltw publish runs --id RUN_ID
basaltw publish project ID [REPOSITORY] butler OWNER/GAME:CHANNEL [--record PATH] [--hidden]
basaltw publish project ID [REPOSITORY] steamcmd APP_ID --depot DEPOT_ID --username ACCOUNT
basaltw publish complete REPOSITORY ARTIFACT_SUBDIRECTORY INTERNAL_BUILD_ID [--record PATH]
basaltw publish archive-complete DIRECTORY ZIP_FILENAME INTERNAL_BUILD_ID
basaltw publish archive-transfer SOURCE_DIRECTORY DESTINATION_DIRECTORY [--group GROUP]
basaltw publish build [--timeout SECONDS] EXPORT_DIRECTORY SMB_INBOX STREAM VERSION -- COMMAND [ARGS...]
basaltw publish build-local [--record PATH] [--timeout SECONDS] REPOSITORY ARTIFACT_SUBDIRECTORY VERSION -- COMMAND [ARGS...]
basaltw publish submit EXPORT_DIRECTORY SMB_INBOX STREAM VERSION
basaltw publish prepare PROJECT_ID
basaltw publish prepare PROJECT_ID --latest
basaltw publish prepare PROJECT_ID --tag TAG [--asset ARCHIVE_FILENAME]
basaltw publish upload ARTIFACT_ID [--wait [--timeout SECONDS]]
basaltw publish cancel RUN_ID
basaltw publish worker
basaltw publish schedule PROJECT_ID [--interval MINUTES] [--source completed|github]
basaltw publish job JOB_ID pause|resume|remove
basaltw publish job JOB_ID edit --interval MINUTES
basaltw publish draft PROJECT_ID JSON_FILE
basaltw publish export DRAFT_ID [--handoff]
basaltw publish remove-artifact ARTIFACT_ID
basaltw publish promote-itch ARTIFACT_ID DESTINATION_PROJECT
basaltw publish release RUN_ID [--branch BRANCH]
basaltw publish beta-prepare RUN_ID BRANCH
basaltw publish beta-promote RELEASE_ID
basaltw publish auth login|logout butler|steamcmd [--username ACCOUNT]
```

Pass the prepared artifact ID to `upload`. Use the returned `job.id` with `runs --id`
to read the run or with `cancel` to request cancellation. `job.state` describes
the observed run outcome and `job.native_state` preserves the publisher's state.
`--wait` observes completion for up to 600 seconds by default. Exit 124
returns the same handle with `issue: wait_timeout` while the worker continues.
The `projects`, `jobs` and `runs` list commands return named arrays.

`project` accepts `--build-root DIRECTORY` for an unpacked export or `--archive-root DIRECTORY`
for shared ZIPs. For managed SMB handoff, use `build` to run the recipe in the
current working directory, show its status in Publishing, and submit the export
on success. For an already completed export, use `submit`. For local exports,
`build-local` runs the recipe in the current working directory and writes status
alongside the selected completion record. The recipe timeout defaults to 7,200
seconds and accepts 1–86,400 seconds. Recipe output stays on the builder's
stderr. Recipe failures return the build job ID and, when available, the child
exit code. The storage host configured with `--publishing-inbox` verifies each
submitted ZIP and exposes it under `RELEASES/STREAM` for publishing preparation.
For manually managed ZIPs, run `archive-complete` after finishing the versioned ZIP
to write `publishing-archive.json`. Run `archive-transfer` on the storage host to
verify that ZIP, copy it into a local release directory, and advance the record.
With `--group`, it grants that local group read access. Use
`--github-repository OWNER/REPO` for release imports,
`--github-workflow FILENAME` to filter the panel's build jobs to a workflow
such as `release.yml` (pass an empty string to clear the filter),
`--github-asset ARCHIVE_FILENAME` for a `.zip` or `.tar.gz` filename, and
`--github-private` to require the VM's GitHub CLI login. Publishing uses that login
automatically when available and can read public releases anonymously otherwise.
A saved filename can use `{tag}` for the full tag or `{version}` to strip one leading `v`. Add
`--github-prerelease` to follow the prerelease track, `--github-unwrap` to strip
a single outer folder, and `--github-storage MOUNT_POINT` to retain the
compressed archives on a writable HDD or SMB mount. Omit `--github-storage`
to keep the saved mount or use the VM's setup default for a new destination.
Pass `--github-storage ""` to use local storage. Omit the repository
argument if the game has no local checkout. `prepare --latest` uses the
configured track (stable by default). `prepare --tag TAG` imports a specific
published release and uses the saved filename unless `--asset` is supplied.
Both commands return a preparation ID. Check `status` for the artifact or
failure. The import uploads nothing.
For a multi-depot Steam app, set the primary `--depot` and a comma-separated
`--extra-depots` list. Repeat `--github-depot-asset DEPOT_ID=FILENAME` for every
depot to enable scheduled preparation, `prepare --latest`, and `prepare --tag`.
Use the same `{tag}` and `{version}` placeholders as `--github-asset`.

`auth` requires a human non-root terminal and accepts no secret arguments.
Provider dialogue uses stderr, and the final JSON result uses stdout.
The HTTPS panel provides guided login and the only way to approve a post.
`draft` cannot import approval fields. `export --handoff` respects the
reviewed timing window and release gate; it never publishes remotely.
`schedule` prepares builds without uploading them and rejects another non-removed
job for the same project. Use `--source github` for GitHub releases or
`--source completed` for a local export or shared ZIP. The default is the
configured source, or `completed` when both are available. GitHub schedules
skip unchanged assets. `job edit` changes cadence without resuming or
accepting changed project settings. Pausing, editing or removing a schedule
invalidates its in-progress preparation. Removal keeps job/run history and
receipts. `--hidden` is for creating an itch.io channel; Butler rejects it for
existing channels.
Steam default/public release and rollback always use the manual Steamworks
handoff. Optional beta promotion requires a separately configured VM-local
publisher key and observed branch/build state. Live provider qualification
remains open. See [game publishing operations](../workstations/game-publishing-operations.md) for the completed-build
contract, preparation schedules, exact-text review, recovery and limits.
