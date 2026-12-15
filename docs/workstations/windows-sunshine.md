# Native Windows Sunshine streaming

Sunshine can provide the same Moonlight desktop-streaming role as Basaltwater's
CachyOS setup. Windows uses the vendor's `SunshineService` at boot rather than
a systemd user service at graphical login. It does not need WSL or a second
scheduled copy of `sunshine.exe`.

Run the standard installer as the intended Windows account. A fresh setup
requires a [provider selection](windows-tool-selection.md#review-selections-from-a-checkout).
This example selects Codex.

```powershell
& ([scriptblock]::Create((irm https://raw.githubusercontent.com/bluehexagons/basaltwater/main/install.ps1))) -Profile agent_windows -AgentTool codex -Node -Python -Sunshine
```

Append `-Plan` to preview without installing packages or changing services.
On an existing workstation, omit `-AgentTool codex` to keep your saved
providers without adding Codex. Alternatively, use
`basaltw refresh --sunshine` after updating Basaltwater. The installer
saves the selection, so subsequent `basaltw refresh` runs update and reconcile
Sunshine along with the other selected tools. Older saved states without a
Sunshine field default to false; existing selections are retained.

The command installs or updates the exact
`LizardByte.Sunshine` WinGet package, enables automatic startup for its service,
starts it and waits up to 30 seconds for the running state. An already pending
start uses the same bounded wait; stopping or paused services require manual
resolution before retrying. Package installation can request UAC. If service
configuration still needs administrator rights, setup uses the Windows
system-directory service controller to enable or start `SunshineService`.
Each required operation can prompt for UAC while account setup continues
under the intended user. Cancelling UAC or a failed service configuration
stops setup for an explicit resume.
A missing service or failed start stops setup.
The vendor installer owns its service files and
firewall rules. Basaltwater does not replace existing settings, credentials,
pairings, encoder choices or application lists, or configure router forwarding.
Review installer feature/driver choices. Switching an existing EXE installation
to MSI may require a manual uninstall first; follow the vendor's
[Windows installation instructions](https://docs.lizardbyte.dev/projects/sunshine/latest/md_docs_2getting__started.html).

Inspect service readiness without elevation or configuration changes:

```powershell
basaltw doctor --json
```

When Sunshine is selected, the `sunshine` check fails if its service is absent,
stopped or not automatic. Doctor checks the other saved selections too.
A running service establishes process/startup readiness only. Open
`https://localhost:47990` locally, create credentials if this is a first install,
and enter the Moonlight PIN through Sunshine's administration UI. Keep the web
interface private; inspect Windows firewall profiles/rules for the intended
network before connecting. Basaltwater never collects the password or PIN.

### Moonlight shows the host offline

Compare the saved address in Moonlight with the address of the Windows
adapter on the client's LAN. DHCP can assign a new address after a reconnect.

```powershell
Get-NetIPConfiguration | Select-Object InterfaceAlias, IPv4Address
Get-NetTCPConnection -State Listen -LocalPort 47989
```

Port 47989 is the default HTTP port Moonlight uses to query Sunshine. Check
the configured port if you use a custom port range. On the same LAN, use
Moonlight's **Add PC** with the current address. If Sunshine's host identity
and certificates are unchanged, Moonlight can reuse the existing pairing.

### Verify streaming

Verify a stream from a Moonlight client: select Desktop, check the intended
monitor and GPU, change resolution/scaling, play audio, and test keyboard,
mouse and any gamepad. Windows capture needs an active display on the capturing
GPU; a headless machine may need a suitable display or dummy plug. RDP sessions,
locked desktops, UAC prompts, suspend/resume and display changes require separate
qualification. Check driver and license requirements before selecting optional
virtual input drivers; Basaltwater does not install or license them separately.
See Sunshine's [setup and input guidance](https://docs.lizardbyte.dev/projects/sunshine/latest/md_docs_2getting__started.html).

To pause hosting, stop `SunshineService` in Services as an administrator. To keep
it stopped across boots, change its startup type to Manual. Applying this setup
again enables and starts it. This machine-wide service can outlive account
logoff, unlike CachyOS's graphical-session service. Successful startup does not
establish logged-out or headless streaming support.

The offline suite mocks package/service operations, including unelevated setup,
missing services, installer failure, stopped/manual startup and pending-start
timeouts. Fresh package installation, firewall behavior, boot recovery and actual Moonlight streaming
remain live qualification tasks; they were not exercised on the reference PC.
