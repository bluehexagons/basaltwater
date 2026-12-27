# CachyOS creative and publishing software

The options in [issue #106](https://github.com/bluehexagons/basaltwater/issues/106)
use the existing desktop account on the latest fully updated CachyOS KDE
workstation. The native package names and AUR recipes below were checked
against CachyOS and Arch package metadata on 2026-12-27. Installed versions
follow the enabled repositories and selected recipes.

Choose your software before the first setup. Add these flags after
`--local-setup agent_cachyos` in the [fish installer](cachyos-install.md#quick-start),
or preview the complete selection if you installed only the launcher:

```fish
basaltw setup agent_cachyos localhost --t3code-desktop --node --python --git-lfs --codex \
  --godot --material-maker --blender --gimp --inkscape --krita --remmina \
  --sunshine --moonlight --lan-access --etcher --butler --steamcmd --dry-run
```

Remove `--dry-run` to apply the selection. Package and AUR review prompts run
in the attached KDE terminal as your desktop account.

| Application | Flag | Installation and retained ownership |
| --- | --- | --- |
| Godot | `--godot` | Repository `godot` if the command is missing; retain existing PATH installation |
| Material Maker | `--material-maker` | AUR `material-maker-bin`; also retain an installed source-built `material-maker` |
| Blender | `--blender` | Repository `blender` plus `libdecor` for native Wayland support |
| GIMP | `--gimp` | Repository `gimp` (current GIMP 3, not a GIMP 2 compatibility setup) |
| Inkscape | `--inkscape` | Repository `inkscape` |
| Krita | `--krita` | Repository `krita`; no forced Qt version or Python-plugin extras |
| Audio editors | `--audacity`, `--ardour`, `--lmms` | Corresponding native repository packages |
| MuseScore | `--musescore` | Repository `musescore`; command is `mscore` |
| Video editors | `--shotcut`, `--kdenlive` | Corresponding native repository packages |
| Scribus | `--scribus` | Repository `scribus` |
| Engineering editors | `--freecad`, `--kicad` | Corresponding native repository packages |
| OBS | `--obs` | Repository `obs-studio`; no automatic capture or recording |
| Remmina | `--remmina` | Repository `remmina`, `freerdp`, `libvncserver`, `spice-gtk`, `gtk-vnc`, `libsecret` |
| Sunshine | `--sunshine` | Repository `sunshine`, `libva-utils`, and `libkscreen`; starts its user service and enables startup at KDE login |
| Moonlight | `--moonlight` | Repository `moonlight-qt`; command is `moonlight` |
| Balena Etcher | `--etcher` | CachyOS repository `etcher-bin`; command is `etcher` |
| itch.io butler | `--butler` | AUR `butler`; independent of `--godot` |
| SteamCMD | `--steamcmd` | AUR `steamcmd`, with repository `lib32-glibc` and `lib32-gcc-libs`; independent of `--gaming` |

Native dependencies follow the enabled repositories' priority, including CachyOS
optimized builds. Setup upgrades repository packages with `pacman -Syu` before
installing missing selections. Installed AUR software on this page stays with
its AUR helper. The separate [T3 desktop selection](cachyos-t3-maintenance.md#t3-desktop-updates)
checks for T3 updates through your AUR helper. Resolve reported mirror or
repository errors before retrying setup. Omitted or `--no-*` software flags stop
managing that selection; they do not uninstall packages or remove user data.
Successful selections are saved for `basaltw refresh`, and the doctor/receipt
records selected software metadata without launching a GUI or publisher.
For later software additions, see [saved setup maintenance](cachyos-refresh.md#upgrade-and-repeat-your-last-setup).

Desktop application selections also install Python GObject, AT-SPI,
GStreamer/base/PipeWire and GTK3 prerequisites for task-scoped automation,
plus `libkscreen` for bounded display wake requests.
These automation prerequisites do not start input/capture. The explicit Sunshine
selection starts the separate streaming host. The [native desktop guide](cachyos-desktop.md)
and managed `basaltwater-cachyos-desktop` skill cover autonomous application
editing, scripting, editable sources, exports and reopen/consumer checks.
Use `basaltw agent manifest --json` for installed applications and actual
launch arguments. Native UI work uses `basaltw desktop --native start`
with the owner's KDE portal consent, preserving the existing desktop.

## AUR review and existing installations

The three AUR options share T3 desktop's [helper](cachyos-install.md#prepare-an-aur-helper) and cache handling. Missing
packages use `shelly install aur PACKAGE` as the human user, with normal review,
build, and sudo prompts. Paru or yay is used only when Shelly is absent; setup
does not switch helpers after a failure, change AUR sources, suppress checksums,
or approve a package build for you. Review the PKGBUILD and dependencies. Installed
packages are retained without requiring an AUR helper. If an unmanaged executable
already exists but no supported package owns the installation, setup stops rather
than replacing it: omit the flag to retain its original manager, or migrate it
deliberately. [AUR troubleshooting](cachyos-diagnostics.md#aur-download-failures) also applies.
Already installed packages must also have a working executable path owned by
that package; missing commands and personal PATH shadows stop preflight.
Before installing a missing AUR package, setup confirms its absence in
`pacman -Qq`. If the inventory fails or disagrees with the package query,
inspect pacman's local database before retrying. This also applies to T3 desktop.

The reviewed recipes are [Material Maker binary](https://github.com/archlinux/aur/blob/material-maker-bin/PKGBUILD),
[Material Maker source](https://github.com/archlinux/aur/blob/material-maker/PKGBUILD),
[butler](https://github.com/archlinux/aur/blob/butler/PKGBUILD), and
[SteamCMD](https://github.com/archlinux/aur/blob/steamcmd/PKGBUILD).
Etcher is available directly from the [CachyOS repository](https://packages.cachyos.org/package/cachyos/x86_64/etcher-bin);
it does not need an AUR build or an unmanaged AppImage download.

## Application-specific checks

- Godot: install export templates matching the exact editor version using its
  Export Template Manager before exporting. The native editor flag does not
  install templates, .NET, Android SDKs, or the Debian-only `--godot-bundle`
  workflow. Test a small export before publishing. See the
  [Godot export guide](https://docs.godotengine.org/en/stable/tutorials/export/exporting_projects.html).
- Material Maker: the binary package carries its own engine/runtime; it does not
  require replacing the workstation's Godot version. Open a sample material and
  test rendering/export on the actual GPU.
- Blender, GIMP, Inkscape, Krita: preserve settings, plugins, projects, and existing
  GPU drivers. Blender's CUDA/HIP/OneAPI choices are hardware-dependent and are
  not automatically installed. Launch from KDE and test your normal file/render
  workflow; package presence alone is not functional qualification.
- Remmina: test the protocols you use and your desktop Secret Service integration.
  `libsecret` supplies the client plugin, not a newly configured credential store.
  Setup does not start a remote-desktop server or replace wallet settings. The
  included plugins follow the [Arch package dependencies](https://archlinux.org/packages/extra/x86_64/remmina/).
- Sunshine/Moonlight: review [LAN firewall policy](cachyos.md#optional-workstation-firewall)
  as part of the initial selection. Setup starts the packaged Sunshine unit and
  enables it at KDE login, creating its `sunshine.service` alias. Normal quit
  leaves it stopped for the session; an active service is retained on setup.
  On verified Intel-only VA-API hardware, setup fills an absent encoder setting
  with VA-API while Sunshine is stopped, preserving explicit settings.
  Set credentials locally, pair Moonlight,
  and test video, audio, and input. If a sleeping display prevents connection,
  [wake it before connecting](cachyos-streaming.md#sleeping-monitors-and-moonlight).
  Package-provided udev access rules are retained;
  Basaltwater does not add the user to `input`, apply capabilities, select GPU
  drivers, or grant capture permissions. See the
  [upstream setup guide](https://docs.lizardbyte.dev/projects/sunshine/latest/md_docs_2getting__started.html).
- Etcher: launch as the normal user and use its normal elevation prompt for a
  deliberately selected device. Setup never flashes a disk, grants blanket disk
  access, or installs an Electron `--no-sandbox` workaround.
- butler: authenticate locally with `butler login` and keep credentials private.
  Uploads remain deliberate project actions; setup does not run `butler push` or
  self-update a package-managed binary. See the [butler manual](https://itch.io/docs/butler/).
- SteamCMD: readiness checks package/executable ownership without running it,
  including `+quit`. The package wrapper's first run initializes user Steam state
  and downloads Valve updates. Run it as the desktop user, complete Steam Guard
  locally, and use the publisher account's own app/depot configuration. No login,
  EULA acceptance, credentials, upload, or Steam library modification is performed
  by Basaltwater. Setup resolves its 32-bit runtime libraries from the enabled
  repositories after the package upgrade. Current Arch/CachyOS provides them in
  core.

Setup readiness does not qualify live AUR builds, desktop rendering,
removable-media flashing, or authenticated publishing. Verify those workflows
explicitly before relying on them.
