"""Software that setup installs when its flag is given.

Each entry defines one flag for the parser, the target command, the rerun
command, saved state and the summaries. `SetupConfig` declares the matching
field. The step that installs the software belongs to its plugin.
"""

from __future__ import annotations

from dataclasses import dataclass


@dataclass(frozen=True)
class SoftwareOption:
    flag: str
    field: str
    label: str
    help: str
    cachyos: bool = True  # Accepted by the agent_cachyos profile.
    cachyos_only: bool = False
    opt_out: bool = True  # Provides --no-FLAG to clear a saved choice.
    debian_source: str = ""  # Shown in the summary when the build is not obvious.


def _cachyos_only(flag: str, field: str, label: str, description: str) -> SoftwareOption:
    return SoftwareOption(flag, field, label, description, cachyos_only=True)


SOFTWARE_OPTIONS = (
    SoftwareOption("--go", "install_go", "Go", "Install latest Go version"),
    SoftwareOption(
        "--node", "install_node", "Node",
        "Install Node.js, npm and pnpm (native packages on CachyOS, NVM on Debian)",
    ),
    _cachyos_only(
        "--node-versions", "install_node_versions", "NVM for project Node versions",
        "Prepare user-local NVM for explicit project Node installs without changing shell defaults (agent_cachyos)",
    ),
    SoftwareOption(
        "--game-dev", "install_game_dev", "Game development tools",
        "Install native game build/debug tools, headers, captures, and Electron prerequisites (Debian or agent_cachyos)",
    ),
    SoftwareOption(
        "--python", "install_python", "Python",
        "Install Python tooling (python aliases and uv). For shell autocompletion, use the local completions installer script.",
    ),
    SoftwareOption(
        "--data-analysis", "install_data_analysis_tools", "Data analysis",
        "Install the larger Python data-analysis bundle (NumPy, pandas, "
        "SciPy, Matplotlib, and csvkit); also enables --python",
        cachyos=False,
    ),
    SoftwareOption(
        "--jupyterlab", "install_jupyterlab", "JupyterLab",
        "Install the Debian JupyterLab notebook environment and Python kernel",
        cachyos=False,
    ),
    SoftwareOption(
        "--av-tools", "install_av_tools", "AV tools",
        "Install ImageMagick, FFmpeg (including ffprobe), and ExifTool for "
        "image, audio, video, and metadata processing",
    ),
    # Debian records these as APT packages, which have no opt-out flag.
    SoftwareOption(
        "--audio-tools", "install_audio_tools", "Audio tools",
        "Install native audio processing and inspection clients (Debian or CachyOS KDE; preserves routing)",
        opt_out=False,
    ),
    SoftwareOption(
        "--gl-tools", "install_gl_tools", "OpenGL tools",
        "Install Mesa OpenGL diagnostics and API tracing tools",
    ),
    SoftwareOption(
        "--godot", "install_godot", "Godot",
        "Install the latest stable Godot Engine for graphical and headless use",
    ),
    _cachyos_only(
        "--sunshine", "install_sunshine", "Sunshine",
        "Install the native CachyOS Sunshine game-stream host package",
    ),
    _cachyos_only(
        "--moonlight", "install_moonlight", "Moonlight",
        "Install the native CachyOS Moonlight Qt game-stream client package",
    ),
    _cachyos_only(
        "--gaming", "install_gaming", "Gaming bundle",
        "Install CachyOS's native gaming libraries, launchers, and tools",
    ),
    _cachyos_only("--obs", "install_obs", "OBS Studio", "Install the native CachyOS OBS Studio package"),
    SoftwareOption(
        "--blender", "install_blender", "Blender",
        "Install the latest official Blender on Debian x86_64, or the native CachyOS package (graphical or headless use)",
        debian_source="latest official release",
    ),
    _cachyos_only("--kdenlive", "install_kdenlive", "Kdenlive", "Install the native CachyOS Kdenlive package"),
    SoftwareOption(
        "--krita", "install_krita", "Krita",
        "Install Krita for painting, sprites, and textures (Debian APT or native CachyOS package)",
    ),
    SoftwareOption(
        "--inkscape", "install_inkscape", "Inkscape",
        "Install Inkscape for SVG and vector asset editing (Debian APT or native CachyOS package)",
    ),
    _cachyos_only("--scribus", "install_scribus", "Scribus", "Install the native CachyOS Scribus package"),
    SoftwareOption(
        "--audacity", "install_audacity", "Audacity",
        "Install Audacity for audio touch-ups (Debian APT or native CachyOS package)",
    ),
    SoftwareOption(
        "--musescore", "install_musescore", "MuseScore",
        "Install MuseScore for score and MIDI inspection (Debian musescore3 or native CachyOS musescore package)",
        debian_source="Debian APT package",
    ),
    _cachyos_only("--ardour", "install_ardour", "Ardour", "Install the native CachyOS Ardour package"),
    _cachyos_only("--lmms", "install_lmms", "LMMS", "Install the native CachyOS LMMS package"),
    _cachyos_only("--freecad", "install_freecad", "FreeCAD", "Install the native CachyOS FreeCAD package"),
    _cachyos_only("--kicad", "install_kicad", "KiCad", "Install the native CachyOS KiCad package"),
    SoftwareOption(
        "--shotcut", "install_shotcut", "Shotcut",
        "Install Shotcut for short video edits (Debian APT or native CachyOS package)",
    ),
    SoftwareOption(
        "--gimp", "install_gimp", "GIMP",
        "Install GIMP for raster image touch-ups (Debian APT or native CachyOS package)",
    ),
    _cachyos_only(
        "--remmina", "install_remmina", "Remmina",
        "Install native CachyOS Remmina and common desktop plugins",
    ),
    _cachyos_only(
        "--sysadmin-tools", "install_sysadmin_tools", "Sysadmin tools",
        "Install native CachyOS sysadmin desktop and network tools",
    ),
    _cachyos_only(
        "--material-maker", "install_material_maker", "Material Maker",
        "Install Material Maker via reviewed AUR package (agent_cachyos only)",
    ),
    _cachyos_only(
        "--etcher", "install_etcher", "Balena Etcher",
        "Install Balena Etcher from the CachyOS repository (agent_cachyos only)",
    ),
    _cachyos_only(
        "--butler", "install_butler", "itch.io butler",
        "Install itch.io butler via reviewed AUR package (agent_cachyos only)",
    ),
    _cachyos_only(
        "--steamcmd", "install_steamcmd", "SteamCMD",
        "Install SteamCMD via reviewed AUR package; no login or publishing (agent_cachyos only)",
    ),
)


def selected_software(config: object) -> list[SoftwareOption]:
    """Return the entries a configuration turns on, in table order."""
    return [option for option in SOFTWARE_OPTIONS if getattr(config, option.field, None)]
