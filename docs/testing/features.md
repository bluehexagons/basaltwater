# Feature availability by platform

| Capability | Debian / Proxmox | CachyOS | Native Windows | Ubuntu WSL |
| --- | --- | --- | --- | --- |
| Server setup, services and deployment | [Available](debian.md#debian-guests-and-services) | Outside workstation profile | Outside native profile | Separate build/agent profile |
| Coding agents and tools | [Available](debian.md#debian-guests-and-services) | [Experimental](cachyos.md) | [Experimental](windows.md#native-windows-11) | [Separate Linux environment](windows.md#ubuntu-wsl) |
| Desktop workflows | [Debian XFCE/RDP](debian.md#debian-guests-and-services) | [KDE native desktop](cachyos.md) | [Native desktop](windows.md#native-windows-11) | Linux GUI requires its own evidence |
| Builds and CI | [Builder and runner](debian.md#debian-guests-and-services) | Project-owned development tools | [Runner available; managed build host planned](windows.md#native-windows-11) | [Selected build/agent tooling](windows.md#ubuntu-wsl) |
| Proxmox host and guest operations | [Available on Proxmox](debian.md#proxmox-host-and-guest-operations) | Outside profile | Outside profile | Outside profile |

A test result applies to the specific platform, role and scope exercised.
Use the [testing index](README.md) for observations and
[release qualification](../release-qualification.md) for exact-candidate gates.
