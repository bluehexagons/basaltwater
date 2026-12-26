# Changes for projects

Check this list when updating a project's release guide, CI or T3 actions.
The [project tooling guide](project-tooling.md) links to the full workflows.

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
