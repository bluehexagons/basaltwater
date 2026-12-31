# CI and packaging

See [local checks](checks.md) for the usual edit/test loop. Workflows and Python
metadata are authoritative for current CI versions and dependency floors.

## Packaging checks

`make artifact-check` builds, installs and smoke-tests the wheel. The temporary
checkout includes a retired skill in `build/lib` and generated Python bytecode
in a skill directory. The check rejects either in the wheel. Each wheel build
uses a private staging directory so repeated local installs cannot repackage
files left behind by earlier builds. The check suppresses
successful build/install chatter and replays failed command output. The Linux
installed-CLI check includes offline desktop instruction paging, coordinate
mapping and durable run continuation/refusal with private temporary files.

## Release retries

The [release workflow](../../../.github/workflows/release.yml) generates notes
when a tag has no draft or published release. A retry keeps existing notes
while uploading the tested wheel, both installers and `SHA256SUMS`. The
tag-only attestation job has signing permissions and read-only repository
access. The publication job has no signing permissions. Both verify the exact
asset set against the package job's manifest digest. A failed lookup or
verification stops publication.

## Dependency advisories

The [daily monitoring task](../../operations/integration-monitoring.md#daily-procedure)
and manually dispatched Tests runs compare every declared Python
dependency minimum, including build and optional requirements, with
[PyPI release advisories](https://docs.pypi.org/api/json/#get-a-release).
The job also checks the versions and transitive dependencies selected by
pip for Linux Python 3.13 with the development, completion and visuals extras.
The gamepad extra requires a source build, so only its minimum is checked.
An active advisory or incomplete lookup fails this job. Review the affected
versions, update the requirement or resolution and rerun the check.

When no fixed release exists and Basaltwater does not use the affected code,
record the exact release, advisory ID and reason in `ACCEPTED_ADVISORIES` in
[`check_dependency_advisories.py`](../../../scripts/check_dependency_advisories.py).
The job prints each accepted advisory. An entry stops applying when PyPI lists
a fix or the version changes. Remove it when updating the requirement.

To reproduce in the development environment, use a temporary pip report.

```bash
report=$(mktemp)
python3 -m pip install --dry-run --ignore-installed --only-binary=:all: --report "$report" '.[dev,completion,visuals]' &&
  python3 scripts/check_dependency_advisories.py "$report"
rm -f "$report"
```

## Debian and runner compatibility

CI installs the `dev`, `completion` and `visuals` extras from `pyproject.toml`, so new
test dependencies such as Guacamole's aiohttp are included automatically.

Python 3.11 is the minimum supported interpreter. Branch and release CI both
check it, and release CI also checks Python 3.15. Keep this range aligned with `pyproject.toml` and the installer checks.
The build backend requires setuptools 84.2.1 or newer, and the development
extra requires aiohttp 3.14.5 or newer, excluding versions affected by the
[setuptools path traversal advisory](https://github.com/pypa/setuptools/security/advisories/GHSA-5rjg-fvgr-3xxf)
and [aiohttp security fixes](https://github.com/aio-libs/aiohttp/releases/tag/v3.14.4).
Target services use distribution-managed packages and their security updates.

Routine CI uses Python 3.13 and 3.11 in Debian Trixie. Branch and release test jobs run
[`scripts/run_debian_ci.py`](../../../scripts/run_debian_ci.py) on an
`ubuntu-24.04` hosted runner. The container installs Git LFS so the full suite
exercises [Gogs seeding and recovery](../../../tests/test_gogs_recovery.py)
with disposable local repositories and no server credentials. It also installs
the OpenSSH client, GnuPG and Nginx, so key checks, encrypted secret backups and
generated site configurations run against the real tools. After the main checks,
the Headscale administration tests run with Debian's own Python and protobuf
package, as they do on servers. CI skips tests that need FFmpeg (a 130 MB
download), PowerShell, private mount namespaces or a live Proxmox host. Run
those on an agent VM.

The Python and Node tool-cache binaries run inside
Trixie, so keep their runtime ABI compatible with its glibc; the wrapper checks
Python's `sqlite3`, `ssl` and `termios` imports before installing dependencies.
Ubuntu 26.04's tool-cache Python can require glibc 2.42 (including its
`termios` extension), which Trixie does not provide. Keep the Debian test host
on 24.04 until compatible Python builds are available or interpreter provisioning
is moved inside Debian. Branch CI separately builds, installs and smoke-tests
the wheel natively on Ubuntu 26.04 with Python 3.15, so current platform
packaging stays covered without mixing runtime ABIs. Release wheel packaging
uses `ubuntu-latest`; Debian release tests retain the compatible host.
Requalify the runtime imports inside Debian before changing that host image.
The wrapper tries
Docker's official Debian image from
[public ECR](https://gallery.ecr.aws/docker/library/debian), Google's
[Docker Hub cache](https://docs.cloud.google.com/artifact-registry/docs/pull-cached-dockerhub-images),
then Docker Hub, with a two-minute bound per pull. This keeps registry fallback
inside a runnable step; job-container initialization would fail before fallback.
The selected `actions/setup-python` interpreter and supported `actions/setup-node`
runtime are mounted read-only from the runner tool cache. Python creates a private
container venv; checks still run in Debian. Branch CI follows the latest
available patches on Node 24 and 26, and release CI follows Node 24. Only image
pulls fall back:
failed package installation, checks and coverage are never replayed. Cleanup
removes only that invocation's named container. An all-registry failure means
checks did not start. Inspect the failed step before changing application code.
The wrapper reports elapsed seconds and exit status for APT update/install,
venv creation, Python dependencies and checks. It uses the selected interpreter's
bundled pip and disables pip update notifications, avoiding a separate pip
upgrade/download before installing the declared dependencies. These timings
separate environment preparation from validation before considering caches.

Before the Debian wrapper starts, one Node 24 job in each workflow runs the
[panel asset check](checks.md#panel-typescript) on the hosted runner. Branch CI
uses the full validation job. Release CI uses the minimum Python version job.
Each installs the locked compiler with npm scripts disabled, builds into an
empty directory and checks the committed files and combined script.

`make check-ci` runs the Debian static, brand and wheel checks and executes
the full suite once with branch coverage. Run `make panel-check` separately
when working on the panel client. Do not also run
`make check` and `make coverage` for the same unchanged source: that repeats
the full suite. `make check` remains available for full verification without
coverage, and `make coverage` produces a standalone full-suite report. Fast
selections do not narrow `check-ci` or `coverage`.
On a larger allocation, `make -j2 check-ci` overlaps independent static/artifact
checks with the coverage run. Plain `make check-ci` stays serial. Local runs
can add [test workers](checks.md#use-several-workers) with `JOBS`. Each worker
writes its own coverage data and the target combines it. The settings
are in `pyproject.toml`. CI keeps one test process.
The Debian wrapper exposes `--check-jobs 1|2` (default `1`); hosted full and
release checks and the Python 3.11 job select `2`, while Node compatibility stays at `1`. This is a
native Make job limit within one invocation. It sets neither test workers nor
shared admission across invocations. The operator/outer runner owns the
allocation and concurrent runs. Use serial checks on constrained machines;
full validation is separate from the 1 GiB basic-development workload.
Wheel snapshots exclude live coverage databases and their SQLite side files,
but retain `.coveragerc`, so concurrent coverage cannot race their source copy.
Branch CI runs the complete covered suite and all static/artifact checks once
on Python 3.13 and Node 24. The Python 3.11 job runs `make check`, the same
checks without coverage. The Node 26 job runs only `make test SUITE=node`: generated OpenCode
hooks, Guacamole browser behavior, and the certificate-install UI. Keep this
selection in `run_tests.py` current when adding tests that execute JavaScript.
All three jobs retain the Debian environment and registry fallback. Release CI still
runs full checks at both supported Python version endpoints.

The Tests workflow runs on pushes to `main` or `master` and maintainer dispatches.
Keep recurring checks in Basaltwater or a T3 task instead of a GitHub schedule. GitHub's Actions policy restricts execution to maintainer and
administrator roles and the repository's allowed events. For pre-merge checks,
review the proposed changes and dispatch Tests from a trusted repository branch.
CI replaces obsolete runs for the same branch and event. The
[Windows workflow](checks.md#check-windows-changes) runs on pushes that change
Windows setup or the shared skills. The Tests workflow
summary reports results and elapsed time. Per-job JSON timing artifacts last 14 days.
The coverage run reports the ten slowest modules and tests; module totals reveal
accumulated fixture cost that individual timings can hide. Use
`make check-ci TIMINGS_JSON=/tmp/test-timings.json` to retain full local timings.
The output parent must already exist. Maintainers triage failures in Actions
before merging.
