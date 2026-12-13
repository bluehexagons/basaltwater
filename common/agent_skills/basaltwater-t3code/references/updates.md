# Managed T3 service updates

For Debian's per-user `t3code.service`, select one update path. CachyOS and
Windows have [separate lifecycles](../../basaltwater-project-development/references/t3-platforms.md).

- **Server only**. Use the connected client's **Update server** action or
  the native updater below. Verify `t3 --version` and the managed home first.
  If another installation owns `t3`, use
  `~/.local/bin/basaltwater-t3code-pairing-provider` in its place.
- **Managed setup and skills**. Rerun saved setup or [refresh](#refresh-from-a-t3-terminal).
  Setup resolves stable `t3@latest` and queues a final reload even when the
  runtime is unchanged. `basaltw agent update` updates terminal agents only.

Check active turns, terminals, open questions and workflow runs. Arrange the
interruption and preserve a consistent private recovery copy including SQLite
sidecars and attachments. For legacy V1 data, finish the
[pre-v2 migration](https://github.com/bluehexagons/basaltwater/blob/main/docs/agents/t3-service.md#orchestration-v2-thread-migration)
before upgrading Basaltwater.

```bash
t3 update --channel stable CLIENT_VERSION
basaltw agent doctor --capability t3code --wait-for-t3-startup
```

Replace `CLIENT_VERSION` with the exact compatible stable version. Omit it only
when both sides should use the latest stable release. Noninteractive updates
can stage without restarting. Check the running version and pending marker.
Use `t3 service restart` at the arranged time when activation was deferred.
Keep database, policy and downgrade refusals intact. Even native Connect or
auth commands can migrate an offline database. Confirm version and readiness
before using them.

## Launcher recovery

If the managed CLI is unavailable or the client requires a newer service
launcher, rerun the saved Basaltwater setup command. When an existing V2
database is present, setup checks its migration history before changing the
service and installs the exact stable build that passed. This also covers
reinstalling a missing unit. For direct launcher recovery, set `T3_RELEASE`
below to a stable version that already opened this database successfully.
This installation path can restart the service; arrange the
interruption first. Nightly and preview builds are used only for isolated
forward-compatibility testing. For launcher recovery:

```bash
T3_RELEASE=CLIENT_VERSION
T3_NPM_SHIM="$HOME/.local/share/basaltwater/t3-npm/bin"
env -u npm_config_dangerously_allow_all_scripts \
  -u NPM_CONFIG_DANGEROUSLY_ALLOW_ALL_SCRIPTS \
  -u npm_config_allow_scripts \
  -u NPM_CONFIG_ALLOW_SCRIPTS \
  PATH="$T3_NPM_SHIM:$PATH" \
  CC=gcc \
  CXX=g++ \
  npm_config_strict_allow_scripts=false \
  npm_config_foreground_scripts=true \
  npx --yes --package="t3@$T3_RELEASE" -c \
  'env -u npm_config_allow_scripts \
    -u NPM_CONFIG_ALLOW_SCRIPTS \
    -u npm_config_dangerously_allow_all_scripts \
    -u NPM_CONFIG_DANGEROUSLY_ALLOW_ALL_SCRIPTS \
    t3 service install'
basaltw agent doctor --capability t3code --wait-for-t3-startup
```

The doctor validates the selected runtime; use its separate `--fix` only for
an authorized repair. Do not pass
`--allow-downgrade` or restore older application data over a newer database
without release-specific upstream recovery instructions.

For a standalone archive, preserve the complete release tree including
`lib/libatomic.so.1` and the matching `.install-complete` marker. Restore
a damaged runtime from the matching release and rerun setup. Never fabricate
the marker or use host npm to rebuild against a different Node. For older
npm-backed installations, keep the scoped shim above. See [runtime repair](https://github.com/bluehexagons/basaltwater/blob/main/docs/agents/t3-service.md#runtime-updates-and-recovery)
for retained candidates and stop requirements.

During startup, allow up to 30 minutes. The doctor waits for three healthy
checks on one service invocation. Verify the invocation and boot log even
after updater failure. A migration may already be running. Keep the same
database and check the original job before trying another update or restart.
Never start a second foreground server on the managed port.

## Release tracks and archive layout

Check the installed launcher and selected runtime against the
[versioned qualification records](https://github.com/bluehexagons/basaltwater/blob/main/docs/agents/t3-qualification.md#agent-workflow-integration).
The client track, staged version and running service can differ. Leave
`runtime/.restart-pending` for the launcher. Preserve the selected track.
Basaltwater targets stable. Active runtime selection requires a recognized
layout and valid version. Repair and cleanup also require a reviewed protocol.

Check `t3 policy show` as the service user for installed versus loaded policy.
Validate changes with `t3 policy check policy.json` before authorized deployment.
Preserve administrator locks, mirrors and access restrictions. Linux reads
`/etc/t3code/policy.json`. Policy changes need an arranged restart. A mode
ceiling applies to provider launches through T3 and leaves independent CLIs
outside its control. See the [policy guide](https://github.com/pingdotgg/t3code/blob/v0.1.7/docs/user/managed-policy.md).

## Service environment and maintenance

The upstream launcher reads `service.env` under its T3 home at startup. Values
override inherited environment values except `PATH`, `T3CODE_HOME`,
`T3_BOOT_SERVICE_UNIT` and `T3_SERVICE_LAUNCHER_CONTEXT`. Inspect its relevant
non-secret keys when managed host/port behavior differs from the systemd
drop-in: `T3CODE_HOST` and `T3CODE_PORT` there can override the inherited
Basaltwater values. Keep the configured bind/source allowlist consistent;
do not copy the file into diagnostics or remove unrelated owner settings.
An explicit `T3CODE_HOST` takes precedence over upstream's LAN setting.
Changes require an arranged service restart, not merely selecting a version.

For Debian's managed service, `basaltw agent doctor --capability t3code` requires
the `service_environment` check. It uses the selected runtime's Node dotenv
parser to compare persisted bind overrides with the managed drop-in and reports
only conflicting key names. Missing files or matching settings pass. Files that
cannot be inspected safely, including symlinks and files larger than 1 MiB,
remain unverified. Reconcile conflicts privately before an arranged restart.
`--fix` preserves the file and skips runtime repair and service restart until
this check passes; `--wait-for-t3-startup` also skips its long wait on failure.

**Settings → Maintenance → Reclaim** is offline database repair: it stops
agents and the server, rebuilds the database and restarts it. Arrange downtime
and a private recovery copy first. Free-space requirements include about twice
the live data across the temporary directory and the database filesystem, plus
WAL growth/headroom. Use native `t3 doctor --dry-run --base-dir PATH` to inspect
another environment. Native `t3 doctor --fix` runs recommended repairs and can
stop a matching installed service; it is different from `basaltw agent doctor
--fix`. A manually started server or desktop must be stopped first. Never add
reclamation or legacy-database deletion to routine cache cleanup. Preserve
custom base directories and migration compatibility blocks. Source:
[service environment and repair](https://github.com/pingdotgg/t3code/blob/v0.1.8/docs/user/background-service.md).

## Refresh from a T3 terminal

On Debian with systemd service management, run
`sudo /opt/basaltwater/basaltwater.py refresh`. It queues a root-owned service
before upgrading source or applying setup. The job survives closure of a local
T3 terminal or an SSH connection from another T3 environment. Exit 0 confirms
dispatch. The command prints its private log under
`/var/log/basaltwater-refresh/` and a `systemctl show` command for the final
`Result` and `ExecMainStatus` before dispatch. If dispatch fails or times out,
inspect the same unit and log before retrying. The final T3 reload is a separate
completion job. Use the receipt path and journal command printed in that log,
then run `basaltw agent doctor --capability t3code`. Dry runs and OCI refresh without
service management stay in the foreground; OCI does not host managed T3.

The final T3 completion worker records `status` and `issue` in a private
per-request JSON receipt. The transient unit unloads on success and remains
visible in systemd on failure. A `ready` receipt confirms local service
readiness. Check reconnection from the desktop client and verify an
authenticated provider turn. `superseded` means a later setup replaced the saved
configuration. `service_environment_unready` means the worker found conflicting
bind settings in `service.env` or could not safely inspect the file. Inspect
the file privately before retrying. If the worker has exited and the receipt
is still nonterminal, check the journal before starting a replacement refresh. See
[Restart and reconnect](https://github.com/bluehexagons/basaltwater/blob/main/docs/agents/t3-service.md#restart-and-reconnect).
