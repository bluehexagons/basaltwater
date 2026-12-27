# Project manifests and runtimes

Inspect the checkout without changing host setup. When updating project
instructions, check [Changes for projects](project-changes.md).

```bash
basaltw manifest survey
basaltw manifest init --dry-run
basaltw manifest validate --json
basaltw manifest ci --dry-run
```

The [survey](../reference/cli-project-workflows.md#survey-a-project) lists the
project's Basaltwater files, their problems and the next command for each.
For a new [manifest](project-manifests.md#initialize-a-manifest) review the
preview before `basaltw manifest init`. Validate the file and inspect project
commands before `basaltw manifest check` or [local CI](project-manifests.md#repository-owned-ci-workflows).

- [Node](project-runtimes.md#select-a-project-node-version) — `basaltw node status --json`,
  `basaltw node doctor --json` and `basaltw node exec -- npm test`.
- [Python](project-runtimes.md#python-tooling-installation-checks) · [Native tools and limits](project-native-builds.md)
  · [Older baselines and container storage](project-container-builds.md)
- [Web builds, release rehearsal and performance](web-development.md) · [Browser checks](project-manifests.md#project-browser-tests)
- [GitHub release assets](project-manifests.md#check-release-assets-locally)
  · [Installed CLI provenance](project-manifests.md#installed-cli-and-source-context)
