# Debian T3 updates

Select one owner. [Other platforms](../../basaltwater-project-development/references/t3-platforms.md)
have separate lifecycles.

- **Server only** — use **Update server** in the client or the native
  updater below. Verify the managed home and `t3 --version`. If shadowed,
  use `~/.local/bin/basaltwater-t3code-pairing-provider`.
- **Skills only** — `basaltw agent skills refresh` as the T3 account. The
  service keeps running. Restart the agent session afterwards.
- **Setup and skills** — rerun saved setup or [refresh](#refresh-from-a-t3-terminal).
  Setup resolves stable `t3@latest` and queues a reload even for an unchanged
  runtime. `basaltw agent update` handles terminal agents only.

Arrange downtime for turns, terminals, questions and workflow runs.
Keep a consistent private recovery copy including SQLite sidecars and
attachments, with enough space for it separately from the launcher's snapshot.
If setup refuses a legacy T3 data layout, preserve it and consult the
[transitional release's recovery guide](https://github.com/bluehexagons/basaltwater/blob/v2.0.0-rc.7/docs/agents/t3-service.md#orchestration-v2-thread-migration).

```bash
basaltw agent doctor --capability t3code
df -h "$HOME/.t3/runtime" "$HOME/.t3/userdata/statev2.sqlite"
```

Use the managed T3 home and resolved V2 database path if they differ from
these defaults. Allow space for the download and extracted release on the
runtime filesystem and for SQLite writes on the database filesystem. For
**Update server** from 0.1.16, the launcher stores its trial snapshot under
`runtime/db-backup`. If copy-on-write cloning is unavailable, the launcher
requires 105% of the combined database, WAL and SHM sizes plus 256 MiB free
after the target runtime is staged. Check available space before downloading
if the filesystems are close to full.
[T3 Code 0.1.16 launcher space check](https://github.com/pingdotgg/t3code/blob/v0.1.16/apps/server/src/serviceLauncher.ts#L421)

```bash
t3 update --channel stable CLIENT_VERSION
basaltw agent doctor --capability t3code --wait-for-t3-startup
```

Supply the exact compatible release. Omit it only for latest stable on
both ends. Check running and pending versions. If activation was deferred,
use `t3 service restart` at the arranged time and rerun doctor with startup
wait. Verify the running service reports the requested version. A healthy
service can still be running the previous version. Even auth and Connect
commands can migrate an offline database.

On a machine that is nearly always on, the background service downloads
releases for its track in advance. Other machines download when you update.
For Basaltwater-managed provider CLIs, use the managed update workflow to
preserve its package and version rules. T3's opt-in **Automatically update
provider CLIs** setting is for environments where T3 owns those updates.
[T3 update guide](https://github.com/pingdotgg/t3code/blob/v0.1.18/docs/user/updating.md)

Allow 30 minutes for startup. Doctor requires three healthy checks on the
same invocation. After any error inspect the original job, invocation and
boot log for migration progress. Keep the database. Never launch another
server on the port or bypass policy, migration or downgrade refusals.

## Old running launcher

**Update server** replaces the server but leaves the old launcher running until
the service restarts. From 0.1.18, T3 refuses the next update from the app if
that launcher is older than the 0.1.17 stable release, because a rollback could
damage the database. Nothing has changed when it refuses.

- If the message gives a `t3 service restart` command, finish active work, run
  it on the server and update again.
- Otherwise rerun saved Basaltwater setup. It checks the database, installs the
  current launcher and restarts the service.
- Setup and the manual `t3 update` make no database backup. First stop the
  service from a terminal outside T3 and copy `statev2.sqlite` with its `-wal`
  and `-shm` files. T3 also asks for this route when a large database could
  outlast the launcher's time limit.

[T3 recovery steps](https://github.com/pingdotgg/t3code/blob/v0.1.18/docs/user/updating.md#update-refused-old-service-launcher)

## Launcher recovery

Rerun saved setup for a missing unit, unavailable CLI or obsolete launcher.
With V2 data, setup verifies migration history and installs the exact stable
build that passed. For direct recovery choose a stable `T3_RELEASE` that
already opened this database. Installation can restart the service.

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

Reserve `--fix` for approved repairs. Downgrades and restoring older data
require release-specific upstream recovery guidance.

## Release tracks and archive layout

Compare launcher, staged runtime, running service and client against
[verified baseline](https://github.com/bluehexagons/basaltwater/blob/main/docs/agents/t3-qualification.md#verified-baseline).
Preserve track and `runtime/.restart-pending`. Use preview builds only for
isolated tests. Selection needs a recognized layout and valid version.
Repair and cleanup also require a reviewed protocol.

Restore the matching complete archive including `lib/libatomic.so.1` and
`.install-complete`. Rerun setup. Never fabricate markers or rebuild against
another Node. Keep the scoped shim above for npm releases.
[Retained candidates and stop requirements](https://github.com/bluehexagons/basaltwater/blob/main/docs/agents/t3-service.md#runtime-updates-and-recovery)

Compare installed and loaded policy with `t3 policy show` as service user.
Validate `t3 policy check policy.json` before authorized deployment to
`/etc/t3code/policy.json` and arrange restart. Preserve locks, mirrors and
access restrictions. [Mode ceilings](https://github.com/pingdotgg/t3code/blob/v0.1.7/docs/user/managed-policy.md)
apply to T3 launches only.

## Service environment and maintenance

- **Bind mismatch** — the launcher reads `service.env` in its T3 home at
  startup. It overrides inherited values except `PATH`, `T3CODE_HOME`,
  `T3_BOOT_SERVICE_UNIT` and `T3_SERVICE_LAUNCHER_CONTEXT`. Check `T3CODE_HOST`
  and `T3CODE_PORT` against the drop-in and source allowlist. Explicit host
  wins over LAN. Preserve unrelated settings. Keep the file private.
- **Failed `service_environment`** — doctor uses the runtime's Node dotenv
  parser and reports conflicting key names only. The check accounts for the
  UTF-8 byte order mark that 0.1.17 strips before reading bind settings.
  Missing or matching files pass. Unsafe files, symlinks and files over 1 MiB
  remain unverified.
  Resolve privately before restart. Basaltwater `--fix` preserves the file
  and skips runtime repair and restart. Startup wait is skipped too.
- **Database** — T3 returns freed space in the background. Databases from
  older releases need one **Settings → Maintenance → Reclaim** first. It stops
  agents and the server, rebuilds and restarts. Arrange downtime, backup and
  about twice the live size across temp and database filesystems plus WAL
  headroom.
  Inspect another environment with `t3 doctor --dry-run --base-dir PATH`.
  Native `t3 doctor --fix` can stop a matching installed service. Stop
  manual servers or desktop first. Preserve custom data roots and migration
  blocks. Keep reclamation and old database deletion out of cache cleanup.
  [Upstream maintenance](https://github.com/pingdotgg/t3code/blob/v0.1.18/docs/user/background-service.md)

## Refresh from a T3 terminal

On managed Debian, `sudo /opt/basaltwater/basaltwater.py refresh` queues a
root service that survives terminal or SSH closure. Dry runs and unmanaged
OCI refresh stay in the foreground. OCI has no managed T3.

1. Exit 0 confirms dispatch. Check the printed unit's `Result` and
   `ExecMainStatus` and private log in `/var/log/basaltwater-refresh/`
   even after timeout. Reconcile the same job before retrying.
2. For the separate final reload follow the log's receipt and journal
   command. Check `status` and `issue`. Success unloads the transient unit,
   failure retains it. For a nonterminal receipt after exit read the journal.
   `superseded` means newer setup replaced the configuration.
   `service_environment_unready` means conflicting or unreadable bind settings.
3. `ready` covers local service only. Run `basaltw agent doctor --capability t3code`,
   [reconnect](https://github.com/bluehexagons/basaltwater/blob/main/docs/agents/t3-service.md#restart-and-reconnect)
   and verify an authenticated provider turn.
