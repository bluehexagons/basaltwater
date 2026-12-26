# Contributor quick reference

## Types and key files

| Need | Location |
| --- | --- |
| JSON and collection aliases | [`lib/types.py`](../../../lib/types.py): `JSONDict`, `StrList`, `MaybeStr`, `StepFunc` |
| Initial setup configuration | [`lib/config.py`](../../../lib/config.py): `SetupConfig` |
| Periodic-operation configuration | [`lib/runtime_config.py`](../../../lib/runtime_config.py): `RuntimeConfig` |
| CLI arguments | [`lib/arg_parser.py`](../../../lib/arg_parser.py); software flags in [`lib/software_options.py`](../../../lib/software_options.py) |
| Local bootstrap | [`lib/orchestrator_bootstrap.py`](../../../lib/orchestrator_bootstrap.py), [`install.sh`](../../../install.sh) |

## Validation

| Input | Use |
| --- | --- |
| Paths, package names, sizes and network values | [`lib.validation`](../../../lib/validation.py) |
| Rules that compare setup settings with each other | [`lib.setup_rules`](../../../lib/setup_rules/), one module per feature |
| Hosts, IP addresses, usernames | [`lib.validators`](../../../lib/validators.py) |

Validate before remote or system mutations.
`prepare_validated_runtime_config()` must validate feature settings before
staging or replacing the target runtime. Remote argument serialization must
preserve explicit opt-outs, including `--no-web-interface` and
`--no-device-pairing`, so profile defaults cannot re-enable them on the target.
Identity validators match the complete input, reject control-character suffixes,
and accept ASCII IPv4 digits only. Hostnames may have one terminal DNS root dot;
repeated terminal dots and names longer than 253 characters are rejected.

## Shared helpers

Look here before writing a small helper; a private copy drifts from the others.

| Need | Use |
| --- | --- |
| Error text of a failed command | [`lib.command_results.command_error()`](../../../lib/command_results.py) |
| Literal text in a systemd unit | [`lib.systemd_values.quote_unit_value()`](../../../lib/systemd_values.py), `quote_exec_argument()` for commands |
| Restart a service when code it loaded changes | [`lib.source_revision.source_revision()`](../../../lib/source_revision.py), written into its unit |
| JSON without duplicate keys | [`lib.atomic_io.parse_json()`](../../../lib/atomic_io.py), `read_json_file()` |
| Home of the running account, containment | [`lib.user_paths`](../../../lib/user_paths.py) |
| Home of the setup user | [`lib.remote_utils.get_user_home()`](../../../lib/remote_utils.py) |
| Saved SSH user and key of a host | [`lib.cache.saved_ssh_login()`](../../../lib/cache.py) |
| Build IDs, digests, owners and slugs | [`lib.builds.values`](../../../lib/builds/values.py) |
| Sizes, times and checks in Proxmox output | [`lib.proxmox.format`](../../../lib/proxmox/format.py) |

## Capability helpers

```python
from lib.machine_state import (
    can_manage_firewall,
    can_manage_swap,
    can_modify_kernel,
    can_restart_system,
    is_container,
    is_hardware,
    is_vm,
)
```

Use the helper for the operation, not a generic container check.

## Setup composition

[Add an option or step](common-changes.md#add-a-setup-option-or-step) lists
the files that change together.

`PluginDefinition` registrations in `plugins/` select setup steps. Composition
plugins own `step_builder` functions; capability plugins supply shared
extensions or custom steps. Extend the owning plugin path rather than adding a
second dispatcher.
Optional Gogs and Antistatic services use the shared server capability
extensions on both server and workstation profiles. Test the generated step
plan as well as argument parsing when exposing an option on another profile.

## Repository areas

| Area | Location |
| --- | --- |
| Core libraries | [`lib/`](../../../lib/) |
| Agents, tasks and workspaces | [`lib/agent/`](../../../lib/agent/) |
| Build hosts, artifacts and targets | [`lib/builds/`](../../../lib/builds/) |
| Headscale, Proxmox, publishing | [`lib/headscale/`](../../../lib/headscale/), [`lib/proxmox/`](../../../lib/proxmox/), [`lib/publishing/`](../../../lib/publishing/) |
| Rules between setup settings | [`lib/setup_rules/`](../../../lib/setup_rules/) |
| User setup and CLI tools | [`common/`](../../../common/) |
| Desktop and RDP | [`desktop/`](../../../desktop/) |
| Firewall and SSH | [`security/`](../../../security/) |
| Nginx and TLS | [`web/`](../../../web/) |
| Samba | [`smb/`](../../../smb/) |
| Rsync and par2 | [`sync/`](../../../sync/) |
| Application deployment | [`deploy/`](../../../deploy/) |

For edit workflow and tests, see the [contributor guide](README.md).

## Execution and persistent state

Use the strict default of `lib.remote_utils.run()` for required mutations.
`check=False` returns a result for probes, optional work or verified installers;
inspect or verify it before treating the operation as successful. Timeouts raise
in either mode. By default, commands run in an isolated process group with a
one-hour default timeout; pass a positive `timeout` to shorten it or `None` only for an
intentionally unbounded command. Timeout cleanup terminates the group and bounds
output collection, including when a detached child retains a pipe. Cleanup can
add up to two five-second grace periods. Keyboard interruption also terminates
the isolated group before cancellation propagates. A detached process that
creates its own session needs caller-specific supervision. Use `interactive=True`
for inherited terminal input/output, or `preserve_terminal=True` when SSH must
read authentication from `/dev/tty` while its output is captured or stdin carries
a payload. These modes retain the caller's session, so cleanup targets only the
immediate child. Resolve SSH batch mode once and preserve the terminal only for
interactive authentication; keep automation isolated and bounded.

Use `lib.remote_utils.missing_packages()` for Debian package bundles. It validates
the names and observes the bundle with one bounded `dpkg-query`, preserving
unknown-state errors. Query again after installation; package observations must
not be cached across mutations. Shared development bundles use
`common.common_steps._install_tool_packages()` for that before/after contract.

Inventory direct calls without running setup code:

```bash
python3 scripts/audit_command_contracts.py --unchecked
python3 scripts/audit_command_contracts.py --json
```

The report describes syntax and result consumption; it does not prove correct
return-code handling. Review dynamic policies and wrappers separately.

Use `lib.atomic_io` for atomic persistent writes and bounded, regular-file JSON
reads. Distinguish missing state from corrupt/unsupported state; preserve the
latter and raise an actionable path-specific error. Use
`lib.operation_state` at durable operation boundaries and
`lib.unit_transaction.replace_units()` / `remove_units()` for managed systemd
replacement and grouped removal. Pass timers/paths before their service when
removing a group; both operations share a lock and recovery marker.
Snapshots protect files and activation state, not arbitrary application data.
See the [transaction safety reference](transaction-safety.md) and
[operator recovery guide](../../operations/transaction-recovery.md).

Commands load what they need on first use so that they start quickly. Declare a
module's rarely needed names with `lib.lazy_imports.lazy_names()`; tests patch
them like ordinary imports.

Use `lib.setup_directories.directory_fd()` for privileged directory ownership
and mode changes on service-owned paths. It opens each path component without
following symlinks; apply `os.fchown()` and `os.fchmod()` to its descriptor.
Use `check_directory_path()` to reject existing unsafe components before
starting a group of mutations. The descriptor check remains necessary when
creating or opening the directory because its owner can change paths later.
