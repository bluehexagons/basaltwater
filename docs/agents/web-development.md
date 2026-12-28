# Web development from build to release

Keep the project's native build and test commands usable on their own.
Use the same commands in [CI](project-manifests.md#repository-owned-ci-workflows),
agent recipes and T3 actions. Record the revision and the exact output
directory. Keep private URLs, reports and captures outside Git.

For new sites, the [Node 24 and TypeScript starter](../examples/frontend/README.md)
combines oxfmt, oxlint, strict types, Node tests and a static build. Adapt its
[acceptance plan](browser-automation.md#check-page-behavior) to cover the first
useful interaction with both keyboard and pointer before comparing performance.

## Check a build before serving it

From a fresh Basaltwater checkout, prepare the [development environment](contributing/README.md#standard-checks).
The source launcher uses this checkout even if the installed CLI is older.

```bash
source .venv/bin/activate
make check-fast SUITE=web
python3 basaltwater.py manifest check-output docs/examples/builds/ready-static --component site --require-complete
python3 basaltwater.py manifest check-output docs/examples/builds/spa-go --component site --require-complete
```

In your own project, use `basaltw manifest check` to see the commands for
each static component. Run the native production build first. With a current
CLI, use `basaltw manifest check-output --component site` or select a
standalone directory with `--output dist --mount /guide/`. Match the build's
base URL to its mount. A declared SPA needs `index.html` for fallback.
Resolve missing files and case mismatches at their referring HTML or CSS
file. Verify each outside-mount warning against the intended sibling route.

The [offline check](../reference/cli-project-workflows.md#prepare-and-check-a-manifest)
doesn't run project code or fetch remote URLs. Use `--json` for findings and
coverage. Add `--require-complete` in CI to reject skipped documents.
Exercise dynamic imports in a browser.

## Catch cache conflicts between releases

Keep a copy of the previous production output in an ignored directory
beside the new build. Compare builds for the same mount. For example,
a project with a 5 MiB build limit and a 1 MiB individual file limit can run

```bash
basaltw manifest check-output --output dist --previous dist-before \
  --max-total-bytes 5242880 --max-file-bytes 1048576 --require-complete
```

Choose limits from the project's own baseline. The check counts all files,
including lazy modules. A file that changed at an immutable URL can stay
stale for a year. Regenerate its name and every referring file. Removed
immutable paths are a signal to test a tab that started on the old release.
Use `--previous` and the same limits with `manifest rehearse` to check the
staged snapshot.

## Rehearse without publishing

For your own project, check the exact built directory with Linux and
Nginx. The first example uses a declared site. The second uses a standalone
SPA built for `/app/`. Choose the one that matches your build.

```bash
basaltw manifest rehearse --component site --page /about
basaltw manifest rehearse --output dist --mount /app/ --spa --page /app/details
```

The command snapshots the output, checks its references, then requests the
mount, deep links and assets through the deployment's static Nginx rules on
a private Unix socket. Inspect `stage` in the JSON report to distinguish
invalid paths, snapshot failures, build errors, missing Nginx and delivery
errors. Use a browser test for JavaScript, sibling APIs and user actions.

### Exercise two releases with the examples

Run `make web-rehearsal` from the Basaltwater checkout, or use its
`web-rehearsal` recipe or **Web release rehearsal** T3 action. This optional
check needs Linux, Nginx with its MIME table, OpenSSL, Go 1.23 or newer,
Node and [managed Chromium](browser-provisioning.md). It uses disposable
loopback listeners and temporary snapshots of the [examples](../examples/builds/README.md).
It leaves deployed routes and development previews alone.

| To repeat one check | What to inspect |
| --- | --- |
| `python3 -m unittest tests.browser.web_release` | Compare the selected image bodies at 320 and 1280 CSS pixels. Check keyboard navigation, reflow and a custom 404. Compare initial scripts with eager loading of the same details module. |
| Same release check, second build | The SPA at `/app/` must support deep links and Back. An API error, retry, delayed save and missing old module must preserve edits. Reload must show revised HTML, reuse unchanged assets and match the staged file hashes. |
| `python3 -m unittest tests.browser.page_measurement` | Check that a wrong module type, a missing import and a readiness timeout fail. An unchanged control must pass and added script bytes must exceed the selected limit. |

Adapt the [release test](../../tests/browser/web_release.py) and
[browser steps](../../tests/browser/web_release.cjs) to your own built files,
paths and disposable API. Keep the old tab open through the release switch.
A development server may rewrite paths or inject scripts. A published
snapshot stays fixed until replaced. A rehearsal uses generated Nginx
configuration and cannot establish how a deployed proxy or CDN behaves.

For the server-rendered panel, run a focused [browser check](browser-testing.md)
after building any changed [panel scripts](contributing/checks.md#panel-typescript).

```bash
make browser-test BROWSER_ARGS="--grep 'panel serves only|panel loads one|status polling pause|without scripts'"
```

In a fresh [local panel](browser-testing.md#develop-the-web-panel-locally)
session with caching enabled, open `/admin`, `/`, `/` again and `/publishing`.
Record transferred bytes for the versioned panel script at each step.
Check the repeat dashboard cache hit and the total across views. Separate
scripts save first-visit bytes but repeat some shared code across views.

## Decide whether an optimization helps

Choose a representative task, a minimum useful improvement and a limit on
attempts. Keep keyboard access, focus, retry and narrow-screen layout in
the acceptance checks. On a disposable copy of the field notes SPA, use
`--ready 'main[data-ready]'`, `--click 'a[data-route]'` and
`--outcome '#details h2'` from the editor. Each visit performs the click.
Adapt these selectors to the project and avoid actions with lasting effects.

[Compare two healthy builds](browser-automation.md#compare-a-working-page)
with the same scenario, browser, latency and run count. Compare first and
repeat visits separately. Look at sample counts and spread, bytes by type,
readiness and interaction time. Start with advisory byte and request limits.
Repeat the unchanged control before adding `--enforce`. Check `unmeasured`
and `budget.complete` before drawing conclusions. Keep timing advisory.

## Review reports in the panel

Save the JSON output of `manifest ci`, `manifest check-output`, `manifest rehearse`,
`manifest check-site`, `agent browser check-page` or `agent browser measure-page`
with `--json`. Keep each file private. In the [web panel](../services/web-panel-setup.md#inspect-web-reports),
open **Admin controls → Activity & diagnostics → Web reports**. The browser
reads selected files locally. Opening another set replaces the results.

Use `measure-page --baseline` when collecting the second build. The viewer
displays the CLI's paired deltas and budget decision from that report.
Two independent files have no paired comparison. A positive delta means the
metric increased. **Review** includes advisory limits and incomplete coverage.
**Failed** reflects a failing command. Check the original report for detailed
asset paths and URLs. The viewer summarizes saved output and cannot verify
which release is currently live.

## Verify the deployed release

After an authorized deployment verify a changed file against the intended
artifact. Check the exact HTTPS entry points and a deep link together,
for example with fictional routes

```bash
basaltw manifest check-site https://example.com/ https://example.com/app/ \
  https://example.com/app/details --require-complete
```

For byte-stable HTML, carry the rehearsal result from the build job into
the deployment check. Stop if either command fails. The digest checks the
first URL only. An unchanged entry page cannot prove that every asset or
backend changed. The example uses `jq`. The offline check also returns the
digest if the index was read.

```bash
digest=$(basaltw manifest rehearse --component site --json | jq -er 'select(.ok) | .entry_sha256') || exit 1
# After deploying that exact build to the authorized route
basaltw manifest check-site https://example.com/ --expect-sha256 "$digest" --require-complete
```

Check for MIME errors, missing files, fallback to HTML, compression and
cache warnings. Split the list if the asset limit skips files. Verify the API
and repeat the user task on the authorized route. Record any untested layers
separately from the local results.
