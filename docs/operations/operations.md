# Saved configuration operations

Basaltwater stores setup arguments, host metadata, credentials, run status, and
history under the active workspace. These commands operate on saved
configurations without requiring a new setup command line each time.

## Inspect saved hosts

```bash
basaltw list
basaltw list production
basaltw info production
basaltw list --json
basaltw info --compact
basaltw cmd production
basaltw cmd production --last-success
basaltw cmd production --last-success --multiline > production.review
```

`list` filters by host, friendly name, or tag. `info` shows configuration and
last-run status. `cmd` reconstructs a safe, redacted setup command; webhook
targets and credential-bearing Git URLs from older saved configurations become
placeholders in terminal output. `list --json` emits recognized metadata and
sanitized setup arguments, including the same placeholders. Invalid cache
records stop the inventory with an error.

### Review a collection of setup commands

By default, `cmd` uses the current saved configuration, which can include a
failed attempt or edits since the last run. Use `--last-success` to reconstruct
each matching host's latest completed, successful setup or patch. The filter
uses today's saved hosts, names and tags. The command comes from the run
record, so its labels and account can differ from today's.

`--multiline` writes just the redacted commands, with shell continuations and
one option per line. Check the exit status before using the file. If a host
has no successful run, `--last-success` exits nonzero and prints no commands.
Write to a fresh review file, since shell redirection truncates the destination
before the command starts. Review addresses, credential references and
placeholders before copying commands into your private collection. Passwords
and one-time sign-in inputs need to be supplied separately.

On Debian, `setup --dry-run` and `patch --dry-run` compare the resulting
replayable command with that same successful run. A plus adds an option, a
minus drops one and a tilde marks a value change with the values hidden.
This compares controller history for the same address in this workspace.
It cannot detect live drift or distinguish a replacement VM at a reused
address. An unchanged command may still do work. Removing a selection
can leave installed software in place.

Saved setup lookups and batch filters use the name and tags in the setup
arguments, falling back to older display metadata when those fields are
absent. A host that disagrees with its generated cache filename stops the
operation. Setup cache and Proxmox registry writes check the serialized
size against the 1 MiB read limit before replacing the previous file.

Saved setup caches, machine/setup state, and deployment-target readers reject
malformed JSON, wrong record shapes, unsafe file types, and unreadable files.
Versioned readers accept legacy unversioned records and version 1; unsupported
versions fail without overwriting data. Reads are capped at 1 MiB. Only missing
files receive defaults. Cache inventories stop on invalid records rather than
silently omitting hosts, and saves refuse to overwrite invalid existing cache
or machine/setup state.

Proxmox host registries apply the same bounded, regular-file read contract and
refuse ordinary saves over malformed or incompatible records. Cached facts and
connection fields retain their declared types. An explicit removal of a named
incompatible Proxmox record remains available after recovery review. Shared JSON
readers reject duplicate object keys and nonfinite numbers; writers refuse
nonfinite values before replacing the existing file.

Proxmox host names and addresses must identify a single registration.
`probe-cluster` saves all discovered nodes together. If names and addresses
point to conflicting registrations, the registry stays unchanged. For older
registries, inspect `basaltw proxmox hosts` and use a unique name or address
for removal. Both the CLI and the Proxmox shell require `add --replace` to
overwrite a registration. The shell checks that the selected record is
still current before guest commands. Run `use <name>` after changing the
active registration or probing a cluster through an unrecognized seed
address. A single-host probe discards its results if the registration
changes while the probe runs.

Recovery errors name the affected path without printing its contents. The file
stays in place as a guard against accidental fresh setup. Restore a verified
backup, or explicitly move the file to a private quarantine location after
reviewing the target's actual state and deciding that fresh configuration is
appropriate. Do not delete state merely to suppress an error.

## Patch and redeploy

Tool and profile selection accepts the documented per-tool
[third-party installer channels](../reference/installer-policy.md). Installer provenance is
recorded privately before downloaded code executes.

Local and SSH setup execution has a four-hour deadline, including the SSH
upload. Set `BASALTWATER_SETUP_TIMEOUT` to a positive number of seconds to
override it on the controller. Source preparation occurs before this budget.
Output streams during upload and execution; a stalled input or inherited output
pipe cannot suppress the deadline. Timeout/cancellation terminates the local
process group. The SSH command also uses a target-side `timeout` with a
ten-second kill grace, so loss of the controller does not leave setup unbounded.
Already completed changes and work detached into separate services are not
rolled back. Inspect the target and its operation marker before retrying.

Setup credentials and argument files travel in a separate archive and are
staged under `/run/basaltwater-setup/payload-*` (directories 0700, files 0600).
The installed source tree contains only temporary links to that private lease.
Normal exit removes it; reboot clears `/run`. Each lease records its owner,
process ID and expiry (setup deadline plus one minute). Startup removes expired
leases only after acquiring their lock, leaving active setup untouched. Uploads
reject links, traversal, more than 10,000 entries, or over 64 MiB of payload data.
Local and SSH setup share target-side locks while replacing the runtime and
running setup. Local runtime code is copied beside the current installation
and activated by rename, preserving the old tree if staging fails. For managed
Git worktrees, uploaded deployment sources and setup payloads are staged beside
the installation and replaced with per-item backups. A failed activation
restores the previous items; incomplete recovery leaves the backup directory
named in the error for inspection. Runtime staging rejects links in the
controller source tree before changing permissions or uploading code.

The optional [restart after setup](../reference/command-line.md#restart-after-setup) checks
the target's reboot marker and restart capability. A detected Proxmox host
requires the guest and maintenance safety checks even when setup uses a
different profile, such as `custom_steps`. Local Proxmox restarts require the
explicit Proxmox maintenance workflow. Remote restart waits accept only a
valid kernel boot ID that differs from the pre-restart ID; malformed SSH
output cannot count as a successful reboot. Invalid machine state stops the
restart check and leaves the target running.

Deployment and gateway readiness requests use literal loopback addresses,
ignore proxy environment variables, and never follow redirects. Deployment
activation requires a local 2xx response from the configured health endpoint.

CI/CD jobs share a four-hour execution budget across checkout, install, build,
test and deployment. Each command uses the smaller of its own limit and the
remaining job time, with process-group cleanup on timeout. The executor's
systemd unit can drain multiple jobs without a shorter batch-wide timeout.
Timeout events include the stage and whether deployment had begun; completed
remote changes require inspection before retrying. Notification delivery uses
its own bounded network calls after execution ends.

Managed application, Antistatic, Gogs, CI/CD, storage-ops and maintenance timer units use
one serialized replacement transaction. Candidates are staged privately on the
unit filesystem and checked with `systemd-analyze verify` before atomic writes.
Failed writes, reloads or activation restore previous files, modes, ownership,
enablement and active state. Timer/path updates do not restart a running oneshot.
This restores unit configuration, not application data changed during startup.

A crash or failed rollback leaves `/etc/systemd/system/.basaltwater-unit-operation.json`
and blocks further replacements. Its `backup_dir` contains private `previous.json`
with the old unit text, metadata and activation states. After confirming the
original setup process has stopped, restore those files (remove units recorded
as null), reload systemd, and restore the recorded enabled/active states. Verify
the services before archiving the marker and backup privately; keep the stable
`.lock` file in place. Do not clear the marker merely to force a retry.

Use [transaction recovery](transaction-recovery.md) for phase-specific setup,
release and unit recovery. Completed operations retain a private last-result
record beside the marker, including phase history and the rollback outcome.

Package, service, and user probes have a 15-second deadline. A timeout or
unavailable probe raises an explicit unknown-state error and stops dependent
setup instead of treating the package, service, or user as absent. Repair the
reported command before retrying. These read-only probes also run in dry-run
mode; optional diagnostics must explicitly catch `ProbeError` if they can
continue without the answer.

`patch` defaults to the saved setup username, keeping panel login and
approval policy tied to the target account across different controllers.
It merges targeted options into the saved configuration and executes the
remote setup flow:

```bash
basaltw patch production --ssl --ssl-email admin@example.com
basaltw patch production --deploy api.example.com https://github.com/user/api.git
```

Settings you do not name keep their saved values. Use the opposite flag to turn
one off, for example `--no-blender`. Turning RDP off with `--no-rdp` also clears
its saved bind address, sources and redirection choices. `--dry-run` and
`--full-deploy` apply only to the patch that names them.

Use `deploy` to rerun saved configurations:

```bash
basaltw deploy production
basaltw deploy production --yes
```

Some capabilities have narrower fast paths. Use
[Samba share updates](../storage/samba-shares.md#fast-share-only-updates) to update Samba
without running unrelated setup work.

## Recall and reconstruction

```bash
basaltw recall example.com admin
basaltw recall example.com admin --key ~/.ssh/id_ed25519
basaltw reconstruct
```

`reconstruct` analyzes the current host; `recall` targets a remote host.
If the remote tool is missing, recall uploads source into an exclusively created
`/var/tmp/basaltwater-recall.*` directory and runs reconstruction there. It does not
replace or populate `/opt/basaltwater`. The remote command has a 60-second
deadline and a five-second termination grace; the local SSH process group has
a 120-second deadline. Remote hosts need `timeout`, `base64`, `tar`, and Python 3.
Connection/probe failures abort before upload. Normal completion, extraction
failure, and handled signals remove temporary source. A hard kill or power loss
may leave the temporary directory; inspect it after confirming the recall
process has stopped, then remove it. No installation activation needs rollback.

## Remove saved configurations

Removal affects controller state only. Installed software stays on the target.

For a machine that no longer exists, add `--retired`. It also removes the
machine's SSH host keys from the workspace and `~/.ssh/known_hosts`, and the
[network device](../services/headscale-management.md#ssh-authority-and-machine-enrollment)
it was enrolled as. Without the option, an interactive removal asks when any
remain. If the network server is unreachable, the setup stays so you can repeat
the command.

Both `rm` and `deploy` require a nonblank substring of a host, name
or tag, even with `--yes`. Review matches with `basaltw list <pattern>`.
Both commands stop if multiple matches refer to the same host.
If the selection changes during confirmation, `deploy` stops. Removal
checks each profile under its write lock and skips changed profiles.
A failed or partial removal returns a nonzero exit status.

```bash
basaltw rm old-server
basaltw rm old-server --yes
basaltw rm old-server --retired
```

## Interactive shell

```bash
basaltw shell
```

Useful commands include `list`, `info`, `cmd`, `new`, `setup`, `deploy`, `rm`,
`recall`, `workspace`, and `proxmox`. Startup commands can be placed in
`~/.basaltwaterrc`; history is stored at `~/.local/share/basaltwater/shell_history`.

`new` (also called `setup`) and `clone` create a saved profile only if the
destination host has none. The deployment prompt at the end of `new` applies
only to the host shown. The separate `deploy` command can match multiple hosts.

For `clone`, `rename`, `tag` and `untag`, identify a single saved setup by
its exact host, name or tag, ignoring case. Use the host if a tag is shared.
For example, `tag web.example.com staging api` adds two tags. Label edits
preserve the last run status and other saved settings.

## Testing

For source development, use the project venv and the
[contributor check workflow](../agents/contributing/README.md#standard-checks):

```bash
make check-fast
make check-fast SUITE=web
make test SUITE="web network" TEST_ARGS="--durations 20"
make check-ci
```

The fast target defaults to smoke tests and omits wheel build/install and brand
export checks. `check-ci` retains those checks and runs the full suite once with
coverage; it ignores focused `TEST`/`SUITE` selections. Use `make check` for a
full run without coverage. Live and external-network tests stay opt-in.

```bash
python3 -m unittest discover -s tests
./run_tests.py
./run_tests.py --suite smoke
./run_tests.py --jobs 4
./run_tests.py --list-suites
./run_tests.py --list-categories
./run_tests.py --durations 20
```

The default runner captures test stdout/stderr and reports only the unittest
failure or error report. Use `--show-output` when diagnosing a noisy failing
test; use `-v` when you deliberately want every test name and live task log.
File stems and `.py` extensions are case-insensitive, while dotted class and
method names retain Python's case rules. Both slash styles work for file paths.
Invalid selectors and modules without tests exit with a usage error instead of
reporting a successful empty run. `--durations` includes total test execution
time and the slowest cases.
Setup command echoes are also quiet by default because each setup step already
reports progress. Set `BASALTWATER_VERBOSE=1` to echo every command, and use a
setup dry run to validate the configuration and preview its handoff without
applying the target setup. It does not execute or enumerate every target-side
command. The dry-run plan and live progress use the same step sequence,
including deployment, Cloudflare, Samba, SMB mounts, storage operations, and
final state saving. A failure in any of these phases names its step in the
setup operation marker and failure notification.

Live Proxmox and other expensive tests are opt-in. See
[`tests/expensive_support.py`](../../tests/expensive_support.py) and
[Proxmox workflows](proxmox.md) for environment-specific requirements.
