# Changes for projects

Check this list when updating a project's release guide, CI or T3 actions.
The [project tooling guide](project-tooling.md) links to the full workflows.

## 2026-12-27

- **Frontend checks.** Review the [Node script selection](project-manifests.md#repository-owned-ci-workflows)
  when initializing a project. The [TypeScript starter](../examples/frontend/README.md)
  includes a [browser plan](browser-automation.md#check-page-behavior) for
  keyboard, pointer and layout checks at three widths.

- **Static site caching.** Have the bundler write fingerprinted files to
  [`_immutable/`](../services/deployments-manifests.md#addresses-caching-and-headers),
  for example with Vite's `build.assetsDir`. Keep files with fixed names outside it.
  Browsers then reuse them without asking. Redeploy with a current Basaltwater.
- **Web builds.** Run `basaltw manifest check-output --component site` on
  the production output before publishing. Use `--previous dist-before`
  to catch changes to immutable assets, and set project-specific file and
  directory limits. [Rehearse a build](web-development.md) with
  `basaltw manifest rehearse --component site` on a private Nginx socket.
- **Delivery checks.** Pass each mount to
  [`basaltw manifest check-site URL`](../reference/cli-project-workflows.md#prepare-and-check-a-manifest)
  after deployment. Add `--require-complete` to reject skipped files. For
  static HTML, verify the first page with `--expect-sha256` and the build's
  `entry_sha256`.
- **Page loads.** Compare two builds with
  [`basaltw agent browser measure-page`](browser-automation.md#measure-a-page-load)
  using a visible `--ready` marker and an optional `--click` with `--outcome`.
  Regenerate baselines for version 3 before setting transfer limits.

## 2026-12-26

- **Release checks.** For builds produced by GitHub Actions, run
  [`basaltw manifest check --release TAG`](project-manifests.md#check-release-assets-locally)
  from the checkout with the publishing plan. Browser archives now get
  itch.io size, count, path and entry page checks. Keep paths relative
  and match filename case.
- **Browser playtests.** To try a build before an upload, prepare the
  individual web destination and use [Play this build](../workstations/publishing-review.md#play-a-prepared-browser-build).
  The publishing account needs the managed HTTPS gateway.
- **Performance.** Document the game's ready, pause and resume controls
  alongside [`basaltw agent browser profile-game`](browser-automation.md#measure-a-browser-game)
  so other contributors can repeat the same idle and play samples.

## 2026-12-18

- **Upload timing.** Remove instructions to wait for a separate upload
  approval. A [release step](../workstations/game-publishing.md#follow-and-repeat-a-project-release)
  uploads as soon as its files are prepared. Check visibility first.
  Scheduled preparation alone leaves uploads to the operator. Public text
  still needs human review, and Steam Default still uses Steamworks.
