# Build and CI

`basaltwater.json` declares CI steps, deployable components or both. For CI
alone, leave `components` empty.

```json
{
  "version": 1,
  "components": [],
  "ci": {
    "install": [{"argv": ["npm", "ci"]}],
    "build": [{"argv": ["npm", "run", "build"]}],
    "test": [{"argv": ["npm", "run", "check:ci"]}]
  }
}
```

For Node projects, inspect the root package's `suggested_checks` and
`skipped_write_or_watch` in `manifest survey --json`. Prefer a single
`check:ci` that checks formatting, lints, type-checks and runs native tests
once. Otherwise review the proposed `check` or individual scripts and the
separate test command. Keep write fixes and browser setup explicit.

## Rehearse a build

1. Preview with `basaltw manifest init --dry-run --json`. In a mixed
   repository try `--kind make` when Make owns the build. For Godot with one
   Web preset use `--kind godot-web` and check that the engine and Web
   templates match. For an unusual layout write the file from the
   [manifest guide](https://github.com/bluehexagons/basaltwater/blob/main/docs/agents/project-manifests.md#repository-owned-ci-workflows).
2. Review the proposal against the actual build.
   - An aggregate check must build and test everything intended, once.
   - Steps need install commands and lockfiles, literal `argv`, and no secrets.
     Use `directory` and `env` for locations and settings.
   - Component `output` paths must match the build. Never serve the repository
     root, credentials, caches or source by accident.
   - A component needs its own `build` hooks, even when CI runs the same commands.
   - Remove the site component if the project has no deployment.
   - A service also needs its listening address, health check, stored data and
     secret references. [Deployment guide](https://github.com/bluehexagons/basaltwater/blob/main/docs/services/deployments.md)
   - If a service declares `public_udp`, pass the port as `{{udp_PORT}}` so
     [several deployments can share a host](https://github.com/bluehexagons/basaltwater/blob/main/docs/services/deployments.md#several-deployments-of-one-server).
3. Save with `basaltw manifest init` and the same `--kind`. It never replaces
   an existing file. Then check it and preview the steps.

   ```bash
   basaltw manifest check --json
   basaltw manifest ci --dry-run --json
   ```

4. In a trusted checkout run `basaltw manifest ci --json`. It uses your
   environment and sends logs to stderr. `step_results` gives each step's
   status, time and exit code. `--stage test` repeats the tests alone.
5. After a [static web build](https://github.com/bluehexagons/basaltwater/blob/main/docs/agents/web-development.md)
   run `basaltw manifest check-output --component site` with the actual
   component name, or `--output dist --mount /guide/` with the intended mount.
   Add `--require-complete` when skipped documents must fail CI. Compare
   immutable URLs with `--previous DIRECTORY` when the prior build is available.
   `manifest check --json` supplies each static component's `check_output_argv`
   and `rehearse_argv`. The latter checks a snapshot on a private Nginx socket.

## Checks of a deployed project

Replace a scheduled CI job that watches a public site or service with
`live_checks`, and a manual release check with `release_check` on the service.
See [release and live checks](https://github.com/bluehexagons/basaltwater/blob/main/docs/services/release-and-live-checks.md).

```json
"live_checks": {"public": {"argv": ["node", "scripts/check-live.mjs"], "every": "1h"}}
```

For a static site, use `["basaltw", "manifest", "check-site", "https://example.com/"]`.
Run them with `basaltw manifest live-checks`. A machine that the user set up with
`--live-checks` also runs them on their schedule for its checked out projects.

## Before the first remote build

Local success says nothing about the worker. Compare the runtimes and tools
the steps need with what it supplies, especially Make, game engines, SDKs
and export templates. For pushes, check [signed webhook enrollment](https://github.com/bluehexagons/basaltwater/blob/main/docs/services/webhook-builds.md),
the repository and branch allowlists, and the exact committed revision. Keep
enrollment and secrets out of the repository. After an authorized deployment,
open the intended route and check a changed page.
