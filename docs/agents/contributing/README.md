# Contributor guide

Follow [repository rules](../../../AGENTS.md). For operating machines see
[agent systems](../README.md).

| Change | Guide |
| --- | --- |
| Command, setup option, test or panel page | [Files that change together](common-changes.md) |
| Workflows | [Skills](../agent-skill-maintenance.md) · [Delegation and models](../agent-subagents.md) |
| CLI, MCP or evidence | [Interface contracts](tool-interface-contracts.md) · [Helpers and validators](quick-reference.md) |
| Setup and services | [Build and activation](build-architecture.md) · [State and systemd transactions](transaction-safety.md) |
| Panel, tasks or publishing | [Implementation map](web-panel.md) |
| Verification | [Test design](test-design.md) · [CI and packaging](ci.md) · [Benchmarks](benchmarks.md) · [Troubleshooting](troubleshooting.md) |

## Core architecture

Import helpers from their owning `lib.*` module. Keep package initialization
limited to the Python version check. Put a module in the `lib` package of its
feature, and give a feature its own package once it has several modules.

| Owner | Responsibility |
| --- | --- |
| `basaltw setup` | Validate configuration. Stage ordinary target builds or coordinate an explicitly selected saved builder through [`lib.builds.setup`](../../../lib/builds/setup.py). |
| `plugins/` | Compose setup through builders and capability extensions. |
| `remote_setup.py` | Apply target changes through the plugin plan, including `plugins/post_setup.py`. |
| `bootstrap` / `self-setup` | Configure the local orchestration host via [`lib/orchestrator_bootstrap.py`](../../../lib/orchestrator_bootstrap.py). Installer options before `--setup` or `--local-setup` go here. |

Implement features in their owning package. Wire the builder or extension,
test it and update the operator reference. Automate prerequisite ordering.
Show routine setup with a few `setup` commands. Reserve `patch` and recovery
detail for service guides.

## Standard checks

Use an isolated environment. For a new one run

```bash
python3 -m venv .venv
.venv/bin/python -m pip install '.[dev,completion]'
source .venv/bin/activate
make check-fast
```

Exercise local edits with `python3 basaltwater.py` from the root.
[Check the launcher](troubleshooting.md#different-results-after-a-refresh)
if `basaltw` still runs an older wheel.

Use `make docs-check` for docs and `make check-fast SUITE=web` for a focused
web check. Focused checks skip other suites, the wheel and brand examples.
Run `make check-ci` before pushing to `main` or after a shared change. Check
host and cgroup headroom (`basaltw agent context` or
`basaltw agent resources --json`) before opting into parallel runs
(`make -j2 check-ci JOBS=auto`); stay serial on small or busy VMs
(`<= 4` CPUs, `<= 8 GiB` effective memory, or active memory/swap pressure).
[Suite selection, workers, Windows and browser checks](checks.md)
