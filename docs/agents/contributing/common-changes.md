# Common changes

Find the files that have to change together. Read the closest existing example
before editing, then run the listed check while you work.

| Change | Also update | Check |
| --- | --- | --- |
| [Add a CLI command](#add-a-cli-command) | Lazy import, dispatch and the command reference | `make docs-check` |
| [Add a setup option or step](#add-a-setup-option-or-step) | Configuration, both generated commands, the plugin plan and the flag reference | `make check-fast SUITE="core deployment"` |
| Add a test module | A pattern in `TEST_SUITE_PATTERNS` in [run_tests.py](../../../run_tests.py) | `make suite-check` |
| Change a panel page or its CSS | [Generated scripts and brand examples](web-panel.md#verify-the-change) | `make panel-check brand-check` |
| Add or retire a skill | [Selecting catalogs and interface metadata](../agent-skill-maintenance.md#maintaining-the-catalog) | `make docs-check artifact-check` |
| Ship a template, asset or other data file | `package-data` in [pyproject.toml](../../../pyproject.toml) and the required paths in the [wheel check](../../../scripts/check_wheel_artifact.py) | `make artifact-check` |
| Move or rename a guide | Its index and every link or anchor that points to it | `make docs-check` |
| Replace a systemd unit or persistent state | The owning [transaction](transaction-safety.md) and its recovery case | `make check-fast SUITE=services` |

Focused selections skip the other suites, the wheel and the brand examples.
Before pushing to `main`, run the [full check](checks.md#run-the-full-check).

## Add a CLI command

For a top-level `basaltw` command edit [basaltwater.py](../../../basaltwater.py).

1. Put the parser builder and runner in the owning `lib` module. Add both to
   `_LAZY_IMPORTS` so other commands start without importing them.
2. Register the name with `_loader` in `create_basaltwater_parser()`. Use a
   literal name in straight-line code. The documentation check reads it
   without running the parser.
3. Dispatch it in `_dispatch_command()`.
4. Add the syntax to the [command reference](../../reference/command-line.md).
   The check fails if a top-level command is missing there.

Put agent commands under `basaltw agent` in [lib/agent/cli.py](../../../lib/agent/cli.py);
register delegated handlers in `_DELEGATED_COMMANDS` or a local handler in
`run_agent_command()`. Put gateway commands in
[basaltwater_web.py](../../../common/service_tools/basaltwater_web.py).
Follow the [interface contracts](tool-interface-contracts.md) for JSON output,
exit codes and retries. The shared parser already suggests similar commands
and options after a typing error.

## Add a setup option or step

Setup writes its options out twice: `remote_arguments()` for the target and
`setup_arguments()` for reruns, both in
[lib/setup_arguments.py](../../../lib/setup_arguments.py). An option missing
from one parses, then never reaches the target or disappears when the saved
setup runs again.

For a flag that installs one piece of software, add an entry to
[lib/software_options.py](../../../lib/software_options.py) and a matching
`install_`-prefixed `bool` field to `SetupConfig`. The entry provides the parser
flag, both commands, the saved value and the summaries. Continue with step 3.

1. Add any other flag to the feature helper called by `add_setup_arguments()`
   in [lib/arg_parser.py](../../../lib/arg_parser.py), or its owning package.
   Use `default=None` so that an omitted flag differs from an explicit choice.
   A patch keeps the saved value only when it can tell them apart. Name the
   setting in `_KEPT_WHEN_OMITTED` in [basaltwater.py](../../../basaltwater.py)
   if `from_args()` fills in a default.
2. In `SetupConfig` in [lib/config.py](../../../lib/config.py) add the field,
   validate it in `__post_init__()` and read it in `from_args()`. Write it in a
   shared section of [lib/setup_arguments.py](../../../lib/setup_arguments.py),
   or in the remote or setup section when the two differ. Add secrets and
   one-time values to the fields that `to_dict()` drops.
3. Append the step in the plugin that owns the profile or capability. To
   support `--steps`, list its name in the plugin's `custom_steps` and
   map it in `get_custom_step_functions()`. [Setup composition](quick-reference.md#setup-composition)
4. Make the step safe to repeat. Support dry run and the opt-out, and
   leave files that Basaltwater does not own alone.
5. Document the flag in the matching [setup reference](../../reference/cli-setup.md).

Test the parsed option, both generated commands and the step plan. Cover
the opt-out, a rerun and an existing setup saved before the option existed.
