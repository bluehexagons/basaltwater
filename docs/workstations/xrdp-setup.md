# Set up XRDP

[Topic index](xrdp.md)

## Set up XRDP

Use Debian 13 Trixie for managed XRDP desktops. Setup uses Debian's signed
Trixie backports for [XRDP](https://packages.debian.org/trixie-backports/xrdp)
and [xorgxrdp](https://packages.debian.org/trixie-backports/xorgxrdp).
The backports include the xorgxrdp capture fixes and the XRDP local session
startup and listener behavior used by Basaltwater. On Debian 13, setup requires
at least XRDP 0.10.8 and xorgxrdp 0.10.5. Debian 12's XRDP packages are below
the 0.10 minimum for local session startup.

Setup reuses an existing official backports source and gives only these two
packages priority over the base suite. It installs a missing Xorg server
using ordinary Debian package selection before simulating the XRDP
transaction. The simulation rejects package removals and changes to core
packages such as `libc6`, `systemd`, and `xserver-xorg-core`. The install
omits recommended extras such as the PipeWire XRDP module, keeps modified
package configuration files, and then reapplies the managed configuration.

Rerun workstation setup to migrate from the former Sid source. APT repair
disables and backs up that source. APT keeps a newer installed package until
backports offer an upgrade. Use `--refresh-packages` on setup to refresh
signed metadata, the XRDP pair, and supporting desktop packages, or inspect
the installed version and next candidate with `apt-cache policy xrdp xorgxrdp`.

Trixie backports `0.10.8-1~bpo13+1` fixes pre-login issues that affect XRDP
`0.10.7` and completes the fixes for CVE-2026-81171 and GHSA-q78h-v6gv-p36p.
After logging out of the managed desktop, rerun the saved Basaltwater setup
to apply the update to older Trixie machines. Use the normal APT candidates
so APT retains a newer installed xorgxrdp revision. Verify the active services
and a fresh login after rollout. Keep direct RDP restricted to trusted sources.

A disposable Trixie amd64 container with XRDP `0.10.8-1~bpo13+1`, xorgxrdp
`1:0.10.5-2~bpo13+1` and FreeRDP `3.15.0+dfsg-2.1+deb13u3` passed pinned-TLS
login, software rendering, keyboard input and reconnect to the same Xorg
session using the generated XRDP configuration and an xterm session.
[XRDP release notes](https://github.com/neutrinolabs/xrdp/releases/tag/v0.10.8) ·
[Debian backport changelog](https://metadata.ftp-master.debian.org/changelogs/main/x/xrdp/xrdp_0.10.8-1~bpo13+1_changelog) ·
[Debian security tracker](https://security-tracker.debian.org/tracker/CVE-2026-81171)

For a remote target, provide the Unix account password through a secret source:

```bash
basaltw setup workstation_dev 10.0.0.25 agent \
  --desktop xfce --rdp --password "$RDP_PASSWORD" \
  --lan-access
```

For local setup of an existing non-root desktop account, reuse its password
without placing it in process arguments:

```bash
sudo "$(command -v basaltw)" setup workstation_dev localhost "$USER" \
  --control-plane --desktop xfce --rdp --rdp-existing-password
```

`--rdp-existing-password` is local-only. It cannot be combined with
`--password`, does not create or change the account password, and is rejected
when the account does not already exist. When a terminal prompt is available,
an empty password for a local setup is treated as this reuse mode; provisioned
guests must receive a new password.

Restrict all managed services to several explicit networks with one flag:

```bash
--access-source 10.0.0.0/24 100.64.0.0/10
```

Add `--rdp-source IP_OR_CIDR` when a source should reach RDP without being
added to the generic policy; RDP uses the union of both lists. Without either
kind of source, XRDP remains reachable through the globally rate-limited rule.
Use `--rdp-bind-address IP` to bind the listener to one local IPv4 or IPv6
address. Direct RDP defaults to `0.0.0.0`, the IPv4 wildcard. An IPv6 wildcard
(`::`) can also accept IPv4 on dual-stack builds. Setup verifies the actual
listener and its unprivileged `xrdp:xrdp` identity before enabling it at boot.
With XRDP 0.10.5 and newer, a managed systemd drop-in starts the frontend
with that identity. Older packages use the runtime identity in `xrdp.ini`.
The firewall reconciles rules tagged `basaltwater RDP` and leaves unrelated
UFW rules in place.
This reconciliation also runs for `server_lite --rdp`, before starting XRDP.

Client idle-disconnect and channel controls:

```bash
--rdp-idle-timeout 3600
--no-rdp-clipboard
--rdp-drive-redirection
--rdp-audio
```

File copy and paste uses the clipboard channel, including when drive redirection
is disabled. `--no-rdp-clipboard` disables clipboard transfer, including file
copy and paste. `--rdp-drive-redirection` separately mounts drives or directories
shared by the client. Setup installs `fuse3` when either channel is enabled.
Receiving clipboard files and exposing redirected drives require a working
FUSE mount on the desktop host.

Session-count and disconnect-cleanup flags are removed. Old saved values are
migrated to the fixed policy, with warnings for nondefault behavior changes.
The viewer's keyboard and pointer input reset its idle timer. Agent input in the
shared desktop leaves the viewer's timer running. A viewer can reconnect to the
same desktop and applications after an idle disconnect. Logout ends desktop
applications. Keep independent long-running work in SSH, tmux, or supervised
agent services.
