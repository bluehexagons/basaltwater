# Publishing plans

`.basaltwater/publishing.json` maps GitHub release archives to itch.io and
Steam. It works without `basaltwater.json`. The publishing VM imports it from
the default branch. For releases from another Git host follow the
[completed build workflow](https://github.com/bluehexagons/basaltwater/blob/main/docs/workstations/game-publishing.md#start-with-another-git-host).

## Create a plan

Take the exact asset names from the release job. A workflow artifact alone is
not a release asset. Keep version and edition naming stable across releases.
Confirm the storefront pages and branches with the owner, and who can see
Testing. If a plan exists, edit it.

An itch.io browser game with a separate restricted page for Testing:

```bash
basaltw manifest init-publishing --itch studio/fable --testing-itch studio/fable-test \
  --channel 'web=fable-web-{version}.zip' --dry-run --json
```

A Steam project with two wrapped archives and version branches:

```bash
basaltw manifest init-publishing --steam-app 1000 --testing-branch canary \
  --depot '1001=fable-win-{version}.zip' --depot '1002=fable-linux-{tag}.tar.gz' \
  --unwrap --version-branch 'v{major}.{minor}.x' --stable-line 1.2 --dry-run --json
```

- Combine both storefronts in one command. Repeat `--channel` for desktop
  downloads. Use `--unwrap` only if each archive has one outer directory.
- With `--testing-branch` and no `--testing-itch`, the public itch.io page gets
  its own release step. The panel suggests itch.io, Testing, then Default,
  and each step can run on its own.
- For demos edit the [version 2 plan](https://github.com/bluehexagons/basaltwater/blob/main/docs/workstations/game-publishing.md#keep-publishing-mappings-in-the-repository).
  `publishing.languages` in `basaltwater.json` covers public posts only.

Review the destinations, then repeat without `--dry-run` to save the plan.
Check that [Git includes it](project-files.md#keep-private-state-out-of-git)
and still ignores private state.

## Rehearse a release

```bash
basaltw manifest check --tag v1.2.3 --assets-dir dist --json
```

Use the project's tag and output directory. Add `--checksums SHA256SUMS` if
that directory has a trusted list. Check `ok` and the resolved `release_assets`
for each stage and depot. For an existing GitHub release use
`basaltw manifest check --release v1.2.3 --json` instead. It reads the local
plan and checks the attachments on the checkout’s GitHub origin.

- For versions outside `stable_line` add `--testing-only`, then repeat without
  it before promotion.
- Testing must cover every Default build and depot. The version branch, Testing
  and Default share one Steam BuildID. Verify that the branch exists in Steamworks.
- Browser exports need a lowercase `index.html` at the prepared root and
  relative paths with matching case. Check the HTML5 limits, then
  [play the prepared build](https://github.com/bluehexagons/basaltwater/blob/main/docs/workstations/publishing-review.md#play-a-prepared-browser-build)
  when gateway exposure is authorized. A release step starts uploads after
  preparation. Use the individual destination for preparation alone.

On a publishing host, `basaltw agent manifest . --capability publishing --json`
lists its upload tools. It does not check their login.

## Hand over

After an authorized push, import the committed plan in the panel. Verify
storefront visibility and the first itch.io browser setup. Keep one build
through both stages. A saved plan authorizes no upload, access change, public
release or approval. Report local evidence separately from the worker, VM and
storefront checks that remain.
