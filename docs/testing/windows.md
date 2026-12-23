# Windows and WSL testing status

The experimental [Windows 11 profile](../workstations/windows.md) prepares an
existing x86-64 account. Use the
[native qualification procedure](../workstations/windows-qualification.md) and
[status legend](README.md#status-legend).

## Native Windows 11

| Area | Verified scope | Remaining qualification |
| --- | --- | --- |
| Setup and tools | All 28 doctor checks passed on a prepared account at `03e4e245`. Five installed skill bundles were verified on the earlier `5f549204` fixture. | Fresh installer, package/UAC, startup and recovery. Tool presence and bundle delivery describe installed state. |
| T3 desktop | A native Codex session used shell tools and completed repository work. Login task and executable were present. | Actual login startup, terminal UI, pairing/Connect, other providers and relaunch/reboot. |
| Tasks | Public native launcher and limited interactive Scheduler preserved argv, workdir and environment. Flooded output retained the final marker, independent wait returned 124 while work continued and final failure returned the settled receipt. Real Node/npm, MSVC and headless Godot workloads passed. Checkout timeout/cancel checks verified descendant exit and retirement before completion. | Further logoff, reconnect, reboot and concurrent interruption cases. |
| Desktop | WinForms UIA, raw input and guarded mapping passed selected cold/warm and held-input cases. Partial scans survived disappearing elements. Scoped source SDL window capture and hidden-then-destroyed close passed. | Mixed DPI, negative origins, secure desktop, advisory focus and broader provider/platform interruption checks. |
| Capture and media | Synthetic D3D11 capture verified pixel phases, geometry, DPI and timestamped lossless output. Timeout/caller-loss watchdog and process-scoped audio isolation and cancellation passed. FFmpeg discovery accepted the current executable after a stale saved path. | Physical display/audio, hardware input, actual gameplay formats and PresentMon pacing with ETW trace permission. See [evidence procedures](../workstations/windows-evidence.md). |
| Project packages and exports | Selected native C++/Node and Godot projects verified builds and extracted startup under their own QA plans. | Broader projects, clean-machine gaming packages, fresh templates and manual presentation. |
| Sunshine and runner | Installed Sunshine service was present. Native runner has offline setup coverage. | Fresh firewall/pairing/streaming, scoped registration, real jobs, cancellation and reboot. |

The native PowerShell 5.1 suite covers PowerShell 7 and native process fixtures with
explicit POSIX-only skips. It passed on a hosted Windows Server runner at
`3f0b0a58`, including `-Blender` selection, refresh and version discovery with
simulated packages. The real [Blender check](../agents/contributing/checks.md#check-blender-on-each-platform)
passed there at the same commit. It installed Blender 5.3.1 from WinGet, repeated
setup, rendered on the CPU and upgraded from 5.2.3, leaving one version. Windows 11,
its administrator prompt and GPU rendering remain untested for Blender. Use the
[native baseline](../workstations/windows-qualification.md#verified-baseline)
to choose checks. Managed native build hosts remain proposed.

## Ubuntu WSL

The [WSL profile](../workstations/windows-wsl.md) prepares a separate Linux
build/agent environment. Offline setup and recovery fixtures pass. Qualify a
fresh distribution and resume, actual Linux workloads, native T3 connection with
provider/terminal/restart, and a real runner job using the selected distro.
