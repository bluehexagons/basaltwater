# Network, workstation, and agent test coverage

[Coverage index](testing-coverage.md)

## Current coverage

| Area | Selected coverage | Remaining qualification |
| --- | --- | --- |
| Headscale and Unbound | Debian enrollment and revocation, private HTTPS portal, direct and owned-relay transfers, guarded DNS, reboots and selected adoption/recovery. | Public ACME, ARM64, native non-Debian clients, broader migrations and off-host recovery. [Headscale tests](../testing/headscale.md) |
| Debian desktop | Clean XFCE/RDP setup, rerun/reboot, selected concurrent human/peer starts, keyboard/clipboard, resize, reconnect and frontend/tunnel-loss preservation. | Additional clients and races, desktop crash, interrupted setup and administrator rollback. Unavailable window metadata leaves absence unknown. [XRDP guide](../workstations/xrdp.md) |
| Browsers and kiosk | Debian native and Flatpak browser selection and bounded filter checks. Virtual kiosk component runs cover boot, keyboard, VT switching, restart and removal. | Desktop supervisor, AppArmor interactions, physical kiosk seat, additional clients and network/interruption cases. [Browser testing](../agents/browser-testing.md) |
| CachyOS desktop | Selected native application, game, capture and T3/Codex workflows. Automated coverage for the T3 refresh relaunch correction. | Verified automatic T3 relaunch, fresh setup and AUR update, physical audio/input and package/application acceptance. [CachyOS tests](../testing/cachyos.md) |
| Windows | Selected installed desktop/task discovery and native job execution. Source checks cover WinForms input, D3D11 capture and bounded synthetic process audio. | Fresh installer recovery, T3 relaunch, physical takeover, mixed display modes, privileged PresentMon and WSL. [Windows tests](../testing/windows.md) |
| Offline media | Native Debian, Windows and CachyOS CPU analysis/production, selected integrated Intel VA-API paths and CachyOS Kdenlive/MLT rendering. | Physical media, sustained workloads, HDR, additional hardware and full setup/refresh. [Media guide](../workstations/media-analysis.md) |
| Agent setup and T3 | Selected fresh/replayed Debian setup, installed skills and Codex enrollment. Signed-in provider turns and runtime discovery are tracked by provider. | More profiles, signed-in runtime fallback, restarts and credential persistence. [T3 qualification](../agents/t3-qualification.md) |
| Agent tasks, approvals and Admin | Live bounded Luna work and controlled worker recovery, separate HTTPS approvals, saved/temporary package operations and a controlled failing maintainer hook with approved recovery. | Longer provider work, physical write failures, distribution packages, broader interruption and native browser flows. |
| Setup security and swap | Debian native jail ordering and failed-initramfs retry. Selected native AppArmor and zram service/device refusal and repair. | Runtime jail failures, full AppArmor/kernel lifecycle, native zswap controls, hibernation and power loss. [Security plan](security-configuration.md) |
| Security event retention | Native Debian readers cover fixture rotation, explicit leading gaps and durable cursor/gap history. Native SSH collection distinguishes accepted authentication from failures. | Continuous daemon behavior, custom or interior rotations, and power loss. [Authentication hardening](../services/authentication-hardening.md) |
