# Local contributor checks

Start with the [development environment](README.md#standard-checks).
Fish uses `source .venv/bin/activate.fish`.

## Run tests

| Need | Command |
| --- | --- |
| Edit loop with smoke tests | `make check-fast` |
| Edit loop for one area | `make check-fast SUITE=web` |
| Several areas, tests only | `make test SUITE="web network"` |
| Modules that match a pattern | `make test TEST='test_publishing*'` |
| One module, class or test | `make test TEST=tests.test_gogs_steps.TestGogsNginx` |
| Everything before a push | [`make check-ci`](#run-the-full-check) |

`make check-fast` also checks syntax, suite ownership, documentation and package
metadata. It omits brand examples and the wheel build. `SUITE` and `TEST`
selections combine without repeats. Choose every affected area. Shared
configuration, validators, plugin composition and test infrastructure need
the full check. `python3 run_tests.py --list-suites` shows names and sizes.
A guessed suite name reports which modules cover that area.

A failed run ends with a command that repeats the failed tests. Test output is
discarded by default. `TEST_ARGS="--show-output"` prints its last 256 Ki
characters on failure and says when earlier output was omitted. Use
`make test-verbose` for live, complete output.

### Use several workers

The default is one process (`JOBS=1`), which is appropriate for most agent VMs.
Check `basaltw agent context` or `basaltw agent resources --json` before adding
workers: stay serial on hosts with `<= 4` CPUs, `<= 8 GiB` effective RAM or
cgroup memory limit, less than 4 GiB available RAM, or elevated memory/CPU
pressure.

`JOBS=auto` selects a conservative worker count from current CPU, RAM, cgroup
limits and pressure (staying at `1` on constrained hosts). Explicit `JOBS=N`
(`1`–`32`) works with `check-fast`, `test`, `check`, `coverage` and `check-ci`;
for multi-module runs on constrained hosts, `run_tests.py` automatically
reduces `JOBS` to the host's recommended headroom unless `--force-jobs` is
passed in `TEST_ARGS`. The runner imports every selected module first, then
forks the workers. Each module stays in one worker, and a worker runs many
modules in turn. If a test fails only with several workers, rerun it alone and
then with `JOBS=1` to look for state shared between modules. Live tests and
verbose output use one process.

### Run the full check

```bash
make check-ci
```

This runs the static, brand and wheel checks and the complete suite with
coverage in one process, keeping memory and CPU usage predictable on agent VMs.
On a dedicated larger host (`> 4` CPUs, `> 8 GiB` effective memory limit and
low pressure), `make -j2 check-ci JOBS=auto` overlaps independent static/artifact
checks with safe parallel test workers. [CI](ci.md) runs the suite in one
process, so it still catches state that leaks from one module to the next.

A local pass does not guarantee a CI pass. CI runs as root in a small container,
so a test that relies on your machine's type, account or tools can fail there.
In tests, set `machine_type` instead of leaving it to detection. After a push,
check the runs for that commit and fix a failure before pushing more work:

```bash
gh run list --commit "$(git rev-parse HEAD)"
```

### Check Windows changes

The Tests workflow does not run the Windows suites. The separate
[Windows workflow](../../workstations/windows-wsl.md#run-windows-ci) runs them
when a push to `main` changes `install.ps1`, `windows/`, the shared skills or the
Windows media helper. Start it yourself for another branch, or after you change
other Python code that the native suite runs:

```bash
gh workflow run windows.yml --ref main -f suite=native
```

- On Windows 11, run the same suites before you push. The default runs up to six
  at once, or one at a time on a small host. `-Suite` accepts names and wildcards:

  ```powershell
  powershell.exe -NoProfile -ExecutionPolicy Bypass -File .\windows\tests\Run-NativeTests.ps1 -Suite Cli,Development*
  ```

- Each suite runs in its own process, and one failure does not stop the others.
  Add a suite by creating `windows/tests/Run-NAMETests.ps1`.
- The runner uses Windows PowerShell 5.1 and an earlier Python than branch CI.
  Calls that need Python 3.13 fail there and on Debian 12.
- PowerShell 7 on Linux can parse the scripts and run some fixtures. Some 5.1
  behavior differs. For example, `Out-String` wraps long lines and can split a
  JSON name. Read records with `ForEach-Object { "$_" }` before `ConvertFrom-Json`.

### Check Blender on each platform

After you change how setup installs Blender, or the `agent blender` checks,
push and start the [manual Blender workflow](../../../.github/workflows/blender-manual.yml):

```bash
gh workflow run blender-manual.yml --ref main
```

Each job starts from a clean hosted system and installs the current release with
setup's own code:

- **Debian 12, Debian 13 and CachyOS** run
  [`qualify_blender.py`](../../../scripts/qualify_blender.py) in a container. It
  renders on the CPU, exports and imports a compressed glTF file and inspects it.
  On Debian it also replaces the older Debian package.
- **Windows Server** runs
  [`Qualify-Blender.ps1`](../../../windows/tests/Qualify-Blender.ps1). It renders
  on the CPU, repeats setup and upgrades from an earlier version.

Both scripts install and remove real software, so run them only on a disposable
machine without Blender. They do not cover a desktop window, a GPU, the Debian
update timer or a full CachyOS setup.

### Check the minimum Python

[Branch CI](ci.md#debian-and-runner-compatibility) runs the suite on Python 3.13
and on 3.11, the minimum. To check a recent standard library feature before you
push, run the affected modules on 3.11. Portable builds from `uv` omit the
`fcntl` OFD lock constants, so build retention tests fail there for that reason
alone.

### Measure and maintain the suite

`make suite-check` finds test modules that no suite selects. Fast and full
checks run it first. `python3 scripts/test_inventory.py` also reports duplicate
names in one scope, with both line numbers, and structural counts. Add `--json`
for module ownership, overlaps and candidate sleep or process sites to review.
It never imports tests.

`TEST_ARGS="--durations 20"` lists slow tests and modules.
`run_tests.py --timings-json /tmp/test-timings.json` exports result counts and
every test duration, including on test failure. Per-case time includes `setUp`,
`tearDown` and cleanups. Suite elapsed time also includes class and module
fixtures and runner overhead. With several workers it is wall-clock time, so it
can be shorter than the sum of the cases. Discovery is excluded. The JSON contains test IDs and counts, without output or tracebacks.

### Environment and fixture boundaries

The installer suite reads and executes the published download and quick-start
examples. When moving them, update the source paths in
[`tests/test_install_script.py`](../../../tests/test_install_script.py) and run
`make test TEST=tests.test_install_script` with fish on `PATH`.

Use the project's environment rather than installing development dependencies
into CachyOS's or Debian's system Python.

`make dev-check` reports the selected Python executable and missing development
modules before tests start. Fast checks, test targets and coverage run it
automatically. It checks module discoverability, not installed version ranges;
install the declared extras to resolve those ranges. It never installs packages.
Standalone compilation and documentation checks still need only the standard
library; direct `run_tests.py` selections remain available for such focused checks.

`make compile` excludes managed `cachyos-t3` application payloads, `node_modules`,
build/output/cache trees, egg metadata and virtual environments (including custom
names containing `pyvenv.cfg`). It skips symlinks instead of compiling external
trees. Syntax errors in maintained source still fail the command. No Git metadata
is required, so the same boundary works in a source archive.

The Python documentation checks also run on native Windows with Python 3.11+
from the repository root (use `python3` instead of `python` where appropriate):

```text
python scripts/check_cli_docs.py
python scripts/check_doc_links.py
python scripts/check_agent_skills.py
python -m unittest tests.test_cli_docs tests.test_doc_links
```

Use `python scripts/check_agent_skills.py --json` to rank entrypoints by size
and see each bundle's Markdown reference bytes. [Skill maintenance](../agent-skill-maintenance.md)
covers installer and command checks.

These offline checks need only the standard library. The
[native Windows suite](../../../windows/tests/Run-NativeTests.ps1) also runs
both documentation test modules. Direct `unittest` avoids
the POSIX imports in the shared test runner. The CLI checker reads actual
root parser registrations without importing the Linux controller. It follows
imported builders and local helper functions, includes literal names and aliases,
and ignores nested commands. Nonliteral names/aliases, conditional registration,
loops or other unsupported uses of root subparsers fail with a source location;
extend the checker when introducing a new registration pattern. Existing alias
exemptions remain explicit in the checker. POSIX tests also compare the static
result with the runtime parser. These commands do not establish native Windows
support for the Linux controller, full test suite or Make targets; full checks
still require the documented Debian environment.

## Panel TypeScript

The installed panel serves committed JavaScript. Python development, panel
startup and wheel creation work without a TypeScript toolchain. For browser
code changes, use Node 24 or 26 and run these commands at the checkout root.

```bash
npm ci --prefix panel-client --ignore-scripts --no-audit --no-fund
make panel-build
make panel-check
```

The package's `check:ci` runs oxfmt in check mode for the web report viewer
and Chromium page checker, oxlint on the panel sources, tests and page checker,
then a clean TypeScript build and Node tests. Use `npm --prefix panel-client test`
to rerun the DOM tests on compiled files. `npm --prefix panel-client run format`
edits only the two sources covered by the formatter. Add new entry points
to both format scripts as you introduce them.

Edit `panel-client/src/*.ts`. Run `make panel-watch` alongside `make panel-dev`
for automatic compilation and reload. Use `make panel-typecheck` for diagnostics
without changing outputs. The local compiler needs its platform-specific
optional dependency. Avoid global compilers and npm installs on target VMs.

Keep entry points self-contained in immediately invoked functions. The panel
loads them as classic scripts, so avoid runtime imports, exports and shared
globals. Keep manual controls usable when JavaScript is unavailable. Validate
network data and DOM element types before enabling enhanced controls.

Stage the corresponding `common/service_tools/panel_assets/*.js` with each
source change. Remove obsolete outputs when renaming files. Run
`make panel-check` after staging new paths. It compares a clean compilation
against the output directory and Git file list without rewriting the checkout.
The check parses each script and the combined Python response as classic
JavaScript. It verifies that a renderer loads every entry point and that the
wheel check requires the same files. Branch and release CI run it separately
from the Python suites.

See the [entry point map](../../plans/web-panel-typescript.md#browser-entry-points)
for which script owns each feature. When adding a script, include it in the
appropriate Python renderer and the [wheel check](../../../scripts/check_wheel_artifact.py).
Exercise the rendered page with `make browser-test` so the browser enforces the
actual content security policy. Finish builds before starting the browser
suite. Its fixture reads the script and policy at startup, while tests can
render new fragments in separate Python processes. Rebuilding during a run
can mix two script versions and trigger an integrity failure.

## Browser development

First-party Chromium/Firefox application checks are a separate developer-machine
command: `make browser-test`. They are never dependencies of `check-ci` and do
not install browser payloads. Follow [browser qualification](../browser-testing.md)
for prerequisites, private evidence, the disposable Guacamole boundary, and the
separate native Firefox ESR release check. Keep fast unit/service/render checks
in CI. When creating project instructions, document browser targets and the
local intensive test command in its agent/contributor guidance; projects can
explicitly choose another CI policy when their needs justify it.

After changing approval or Secrets routes, their headers or the panel's Nginx
rules, run `python3 tests/browser/isolation.py` and again with `--page secrets`.
It needs Nginx, Node and the managed Playwright browsers, and
[attacks these pages from a hostile panel](../privilege-broker-policy.md#trust-boundaries).

For interactive panel edits, run `make panel-dev` in the activated environment.
It serves the production handlers on loopback with sample scenarios, simulated
host actions, private temporary state and automatic source/browser reload.
Use `PANEL_ARGS="--scenario degraded"` for failure states or `PANEL_ARGS="--https"`
for transport-sensitive forms. `PANEL_ARGS="--surface pairing"` opens device
enrollment and the native T3 handoff; `approval`, `desktop`, and `console` select
the other specialized panels with the same reset/reload workflow. Desktop and
Console require reviewed Guacamole assets and enable HTTPS automatically.
See the [local panel workflow](../browser-testing.md#develop-the-web-panel-locally)
for scenario/reset controls, supported simulated actions and certificate trust.
For a focused browser check use
`make browser-test BROWSER_ARGS="--engine chromium --grep 'panel development'"`;
filtered results do not count as full application qualification.
