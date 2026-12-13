# Managed CachyOS T3 web service

Use the existing desktop account. Setup does not enable lingering. The service
follows the login session and stores web history and credentials under
`~/.local/share/basaltwater/cachyos-t3/data`. Older units and desktop use
`~/.t3`. No automatic migration occurs.

## Verify activation

```fish
systemctl --user status basaltwater-cachyos-t3.service --no-pager
journalctl --user -u basaltwater-cachyos-t3.service -n 100 --no-pager
```

Inspect the printed completion unit and its journal for the final result. Queue acceptance
only confirms dispatch. Unknown HTTP routes can return the frontend.
Verify a terminal and authenticated provider turn in the selected environment.
For missing providers check unit PATH, configured binary and account login.

Managed logging filters startup tokens, pairing URLs and QR rows.
Redact application and provider output. Never log pairing credentials.

## Pair or connect

Default bind is `127.0.0.1:3773`. For approved LAN access choose a stable
private IPv4 with `--web-interface-host` at setup. Review
[SSH and firewall defaults](../../basaltwater-cachyos-workstation/SKILL.md).
Enabling SSH can select LAN access automatically without changing the bind.
Open the printed one-time URL in the
browser or desktop client. The bare address shows a pairing form.

```fish
set -l t3_root "$HOME/.local/share/basaltwater/cachyos-t3"
"$t3_root/bin/t3" pair --base-dir "$t3_root/data"
```

For Connect keep loopback and skip port forwarding. Use the scoped CLI.
`t3 connect --for EMAIL` can install a separate upstream service.
Complete browser sign-in before the arranged restart.

```fish
set -l t3_root "$HOME/.local/share/basaltwater/cachyos-t3"
"$t3_root/bin/t3" connect link --base-dir "$t3_root/data"
systemctl --user restart basaltwater-cachyos-t3.service
"$t3_root/bin/t3" connect status --base-dir "$t3_root/data"
```

Compatible signed-in clients connect automatically. Manage each in
**Settings → Environments**. Use the same base directory for host
`connect unlink` or `connect logout`.

## Update and recover

Use [refresh](https://github.com/bluehexagons/basaltwater/blob/main/docs/workstations/cachyos-refresh.md)
to keep saved host, port and workspace options. Direct npm installs bypass
staging. Setup validates the CLI, native PTY shell, unit and existing V2 web
database while the current service stays available. After saved state and
notifications a detached worker rechecks compatibility, activates the
candidate and checks HTTP. Reload can disconnect local and remote terminals.

Finish active work first. Saved threads can continue on a new message.
Automatic continuation depends on **Continue threads after server update**.
Queued turns need Resume. Approvals can lapse.

- Success retains current and previous releases and the stable `bin/t3` link.
- Failed activation restores runtime and unit. Database migrations remain.
  If the previous runtime cannot verify compatibility, recovery leaves the
  service disabled. Preserve both releases, data and `.activation` snapshots.
  [Inspect the journals](https://github.com/bluehexagons/basaltwater/blob/main/docs/workstations/cachyos-t3-maintenance.md)
  and retry with a compatible runtime.
  External changes to the unit or CLI link stop recovery for manual review.
- For an authorized persistent stop use
  `systemctl --user disable --now basaltwater-cachyos-t3.service`.
  Refresh can reactivate a saved web selection.

## Resource pressure

The [unit priorities](https://github.com/pingdotgg/t3code/blob/v0.1.6/apps/server/src/cloud/bootService.ts)
include CPU/IO weights 1000, `MemoryLow=1536M`, `OOMScoreAdjust=100` and
OOM avoidance. `OOMPolicy=continue` lets a helper die without stopping the
unit. Server exit still follows restart policy. Check ancestor cgroup
grants, controller delegation and T3's lower-priority agent slices and
aggregate limits. Weights reserve no capacity. Avoid `t3 service protect`,
which targets upstream `t3code.service`.
