# T3 Code platform boundaries

Use the selected environment's installed version and live controls. A desktop
package update, an updated skill bundle, and a verified provider turn are
separate observations. These source-reviewed workflows still need native
Windows/WSL and CachyOS client qualification.

## Desktop command installation

Basaltwater installs the native Windows desktop, not a separate npm `t3` CLI.
For policy diagnostics, first inspect `Get-Command t3` and `t3 --version` in
PowerShell. To expose the desktop's bundled command, choose **Settings → About
→ t3 command** and use **Add to PATH** if needed. Open a new terminal. An
existing npm command is preserved, so verify which version resolves.
Do not install a second runtime merely to make `t3 policy show` available.

Run `t3 policy show` as the account running the intended server. It compares
installed policy with what that server loaded; a client reconnect does not
reload policy. For CachyOS's isolated web environment, use its
[managed CLI and data directory](https://github.com/bluehexagons/basaltwater/blob/main/common/agent_skills/basaltwater-cachyos-t3code/references/web-service.md)
rather than the desktop command. Keep policy output in private evidence.

Contract: [bundled command](https://github.com/pingdotgg/t3code/blob/v0.1.17/docs/user/install.md#the-t3-command).

## Desktop app network and tray

From 0.1.18 the desktop app listens on the machine's private LAN and Tailscale
addresses while T3 Connect is on, over plain HTTP, so signed-in devices can
connect directly.

- **Windows** asks whether to allow T3 Code through the firewall. Allow it on
  private networks only. Decline to keep every connection in T3 Connect.
- **CachyOS** uses the workstation firewall. Only sources selected at setup can
  reach the port.

Closing the last window stops the local server and its agents. The owner can
turn on **Settings → Labs → Keep running in tray** to keep them running until
**Quit**. Linux needs a desktop with a system tray. CachyOS refresh still
restarts the app. Windows refresh cannot, and asks you to choose **Quit** from
the tray icon and reopen T3 Code.

If a service already uses the same T3 home, the app offers **Turn off and open**.
That turns off the app's own local environment and leaves the service running.

Contract: [desktop access](https://github.com/pingdotgg/t3code/blob/v0.1.18/docs/user/remote-access.md),
[one server per home](https://github.com/pingdotgg/t3code/blob/v0.1.18/docs/user/background-service.md#use-the-desktop-app-on-the-same-computer).

## Windows background service

Upstream 0.1.10 supports a per-user Windows service through Task Scheduler,
including remote updates. It starts at sign-in and stops at sign-out; a locked
screen retains the session. Basaltwater still installs the packaged desktop
and manages its graceful refresh. Do not run `t3 up` or `t3 service install`
as an incidental desktop repair: a service changes lifecycle and may contend
for the same data home. A deliberate migration needs an explicit runtime/data
choice and native login/logout/update qualification. See the
[upstream service guide](https://github.com/pingdotgg/t3code/blob/v0.1.10/docs/user/background-service.md).

## Windows policy and Ubuntu WSL

If `wsl.exe` sees Ubuntu but T3 does not, [check loaded policy](#desktop-command-installation)
with the administrator. Managed, invalid or unreadable Windows policy blocks
desktop WSL. Preserve policy. Reinstalling or adding a WSL service
cannot lift that restriction.

On an unmanaged desktop select the distro under **Settings → Sharing &
access**. T3 provisions its own runtime. Allow extra time after app updates.
As the intended Ubuntu user run `basaltw agent manifest . --capability skills --json`
in the Linux checkout. Check provider login and enabled skills there.

An independently authorized server inside WSL reads the distro's
`/etc/t3code/policy.json`, not Windows registry/file policy. Deploying a Linux
policy does not enable the managed Windows desktop's WSL integration.
Basaltwater's `server_wsl` profile does not provision that independent service.

Contracts: [WSL connection](https://github.com/pingdotgg/t3code/blob/v0.1.17/docs/user/install.md#windows-subsystem-for-linux),
[policy boundary](https://github.com/pingdotgg/t3code/blob/v0.1.17/docs/user/managed-policy.md#what-a-policy-does-not-cover),
and [availability check](https://github.com/pingdotgg/t3code/blob/v0.1.7/apps/desktop/src/wsl/DesktopWslEnvironment.ts).

## Debian systemd configuration paths

Upstream 0.1.7 discovers the user manager's persistent configuration directory
from its D-Bus `UnitPath`, falling back to an absolute `XDG_CONFIG_HOME` or
`~/.config`. The manager's directory can differ from the invoking shell's.
Basaltwater's Debian drop-in, reconciliation records, log wrapper and diagnostics
currently require the default `~/.config/systemd/user` directory.
Setup checks the manager's paths before changing T3 configuration or invoking
its installer. A relocated or unverified directory stops reconciliation.

Before setup/refresh on a machine with relocated user configuration, inspect
both the loaded unit and the manager's search paths as the service account:

```bash
systemctl --user show t3code.service --property=FragmentPath --value
busctl --user --json=short get-property org.freedesktop.systemd1 \
  /org/freedesktop/systemd1 org.freedesktop.systemd1.Manager UnitPath
```

If the unit or persistent configuration root is relocated, retain its files
and pause Basaltwater T3 reconciliation for that installation until path support
is added. Copying a unit into the default directory does not change the manager's
configuration root. This limitation concerns Debian's upstream service adapter;
CachyOS owns a separate service and uses its platform-specific reference.

Contract: [upstream manager discovery](https://github.com/pingdotgg/t3code/blob/v0.1.7/apps/server/src/cloud/bootService.ts).
