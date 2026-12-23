#!/usr/bin/env python3
"""Install Blender with setup's own code on a disposable Linux machine and use it.

Runs as root and changes installed packages. The manual Blender workflow supplies
a new container for each distribution.
"""

from __future__ import annotations

import argparse
import json
import os
from pathlib import Path
import platform
import pwd
import shutil
import subprocess
import sys
import tempfile

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from lib.config import SetupConfig

USER = "blendertest"
# Setup accepts these exports on every platform, so each Blender build must handle them.
ROUND_TRIP = """
import bpy, json, struct, sys
path = sys.argv[-1]
bpy.ops.export_scene.gltf(filepath=path, export_format="GLB", export_draco_mesh_compression_enable=True)
with open(path, "rb") as file:
    length = struct.unpack("<12xII", file.read(20))[0]
    document = json.loads(file.read(length))
assert "KHR_draco_mesh_compression" in document.get("extensionsRequired", []), "Export was not compressed"
bpy.ops.wm.read_factory_settings(use_empty=True)
bpy.ops.import_scene.gltf(filepath=path)
faces = sum(len(item.data.polygons) for item in bpy.data.objects if item.type == "MESH")
assert faces == 12, f"Expected the cube's 12 triangles; imported {faces}"
"""


def _config(profile: str) -> SetupConfig:
    return SetupConfig(host="localhost", username=USER, system_type=profile, machine_type="vm",
                       install_blender=True, harden_agent=False)


def _version() -> str:
    output = subprocess.run(["blender", "--version"], check=True, capture_output=True, text=True, timeout=60).stdout
    return output.partition("\n")[0].strip()


def _debian() -> None:
    from desktop.blender_steps import BLENDER_BINARY_LINK, install_blender, preflight_blender
    from lib.remote_utils import is_package_installed

    config = _config("agent_vm")
    preflight_blender(config)
    install_blender(config)
    version = _version()
    print("== Repeat setup with Debian's older package present", flush=True)
    subprocess.run(["apt-get", "install", "-y", "-qq", "--no-install-recommends", "blender"], check=True)
    install_blender(config)
    if is_package_installed("blender") or shutil.which("blender") != BLENDER_BINARY_LINK or _version() != version:
        raise RuntimeError("Setup did not replace Debian's Blender package")


def _cachyos() -> None:
    from common.cachyos_steps import cachyos_packages, install_missing_packages

    selected = _config("agent_cachyos")
    packages = cachyos_packages(selected)
    selected.install_blender = False
    added = [package for package in packages if package not in cachyos_packages(selected)]
    print(f"Packages that --blender adds: {', '.join(added)}", flush=True)
    install_missing_packages(added)


def _use_blender(directory: Path) -> None:
    """Run the agent checks and a compressed export as an ordinary account."""
    account = pwd.getpwnam(USER)
    os.chown(directory, account.pw_uid, account.pw_gid)
    script, model = directory / "round_trip.py", directory / "cube.glb"
    script.write_text(ROUND_TRIP, encoding="utf-8")
    script.chmod(0o644)
    user = ["runuser", "-u", USER, "--", "env", f"HOME={account.pw_dir}", "PYTHONDONTWRITEBYTECODE=1"]
    agent = [*user, sys.executable, str(ROOT / "basaltwater.py"), "agent", "blender"]
    for label, command in (
        ("CPU render", [*agent, "smoke", "--json"]),
        ("Compressed glTF export and import", [*user, "blender", "--background", "--factory-startup",
                                               "--python-exit-code", "1", "--python", str(script), "--", str(model)]),
        ("Asset inspection", [*agent, "inspect", str(model), "--json"]),
    ):
        print(f"== {label}", flush=True)
        result = subprocess.run(command, cwd=directory, stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
                                text=True, timeout=300)
        if result.returncode:
            print(result.stdout)
            raise RuntimeError(f"{label} failed with exit status {result.returncode}")


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--disposable", action="store_true", required=True,
                        help="Confirm that this machine can be discarded afterward")
    parser.parse_args()
    if os.geteuid() != 0:
        parser.error("run as root on a disposable machine")
    if shutil.which("blender"):
        parser.error("Blender is already installed; use a new machine")
    release = platform.freedesktop_os_release()
    install = {"debian": _debian, "cachyos": _cachyos}.get(release["ID"])
    if install is None:
        parser.error(f"no Blender setup to check on {release['ID']}")
    subprocess.run(["useradd", "--create-home", USER], check=True)
    print(f"== Install on {release['PRETTY_NAME']}", flush=True)
    install()
    with tempfile.TemporaryDirectory(prefix="basaltwater-blender-") as temporary:
        _use_blender(Path(temporary))
    print(json.dumps({"os": release["PRETTY_NAME"], "blender": _version(), "ok": True}))
    return 0


if __name__ == "__main__":
    sys.exit(main())
