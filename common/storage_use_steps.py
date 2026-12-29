"""Keep tool caches and test captures on a VM data disk.

Every directory keeps its usual path. A bind mount supplies it from the data
disk, so tools and cleanup jobs need no configuration of their own.
"""

from __future__ import annotations

from dataclasses import dataclass
import os
import pwd
import stat

from common.storage_steps import _systemd_mount_unit, assert_declared_storage_mount
from lib.atomic_io import read_regular_file, remove_file_durable, write_text_atomic
from lib.cleanup_paths import process_uses_path
from lib.config import SetupConfig
from lib.remote_utils import is_dry_run, missing_packages, run
from lib.vm_storage import PLACED_ROOT, VMStorageMount, storage_uses

UNIT_DIR = "/etc/systemd/system"
UNIT_MARKER = "# Managed by Basaltwater --storage-use\n"
WAITING = ".before-storage-use"
# Go build results stay on the root disk: compilers rewrite them constantly.
# uv and pnpm caches stay because they hard-link files into projects.
# Build host files stay as well: retention records identify the exact files.
_HOME_DIRECTORIES = {
    "caches": (".cache/ms-playwright", ".npm", "go/pkg", ".local/share/containers"),
    "artifacts": (
        ".local/share/basaltwater/evidence",
        ".local/state/basaltwater/browser-tests",
        ".local/state/basaltwater/desktop-artifacts",
        ".local/state/basaltwater/desktop-evidence",
        ".local/state/basaltwater/development-artifacts",
        ".local/state/basaltwater/playwright-mcp",
    ),
}


@dataclass(frozen=True)
class _Directory:
    """One directory that a data disk can supply."""

    use: str
    path: str
    name: str
    owner: pwd.struct_passwd

    def on(self, mount: VMStorageMount) -> str:
        return mount.path + PLACED_ROOT + self.name

    def run(self, *command: str) -> None:
        """Work as the owner, so links in its home cannot redirect root."""
        run(["/usr/sbin/runuser", "-u", self.owner.pw_name, "--", *command], cwd="/")

    def create(self) -> None:
        self.run("/bin/sh", "-c", 'umask 077 && exec mkdir -p -- "$1"', "sh", self.path)

    def copy(self, source: str, destination: str) -> None:
        """Add files from ``source`` and keep any newer copy.

        rsync renames each finished file into place, so an interrupted copy
        never leaves a partial file that a later run would trust.
        """
        self.run("/usr/bin/rsync", "-aH", "--update", "--", source + "/", destination + "/")

    def discard(self, path: str) -> None:
        # Go marks downloaded modules read-only. Remove what the owner can, even
        # when files of another user are in the way.
        self.run("/bin/sh", "-c", 'chmod -R u+w -- "$1" 2>/dev/null; exec rm -rf --one-file-system -- "$1"',
                 "sh", path)

    def put_back(self, waiting: str) -> None:
        """Return the files set aside by a move that did not finish."""
        if os.path.lexists(self.path) and os.listdir(self.path):
            self.copy(waiting, self.path)
            self.discard(waiting)
        else:
            # A rename needs no space, and it can replace an empty directory.
            self.run("/usr/bin/mv", "--no-target-directory", "--", waiting, self.path)


def _directories(config: SetupConfig) -> list[_Directory]:
    account = pwd.getpwnam(config.username)
    return [
        _Directory(use, os.path.join(account.pw_dir, relative),
                   os.path.join("home", account.pw_name, relative), account)
        for use, paths in _HOME_DIRECTORIES.items() for relative in paths
    ]


def _make_source(directory: _Directory, source: str) -> None:
    """Create the disk directory below parents that only root can change."""
    os.makedirs(os.path.dirname(source), mode=0o755, exist_ok=True)
    try:
        os.mkdir(source, mode=0o700)
    except FileExistsError:
        info = os.lstat(source)
        if not stat.S_ISDIR(info.st_mode) or info.st_uid not in {0, directory.owner.pw_uid}:
            raise RuntimeError(f"{source} does not belong to {directory.owner.pw_name}") from None
    os.chown(source, directory.owner.pw_uid, directory.owner.pw_gid, follow_symlinks=False)


def _has_files(directory: _Directory) -> bool:
    """Return whether anything in a directory needs to move."""
    if not directory.path.endswith("/containers"):
        return bool(os.listdir(directory.path))
    # 'podman system reset' leaves empty directories, locks and one flag file.
    return any(not name.endswith(".lock") and name != ".has-mount-program"
               for _, _, files in os.walk(directory.path) for name in files)


def _obstacle(directory: _Directory, mount: VMStorageMount) -> str:
    """Return why existing files cannot move now, or an empty string."""
    if directory.path.endswith("/containers"):
        # Rootless images hold files of other user IDs, which a plain copy loses.
        return "it holds container storage. Run 'podman system reset' first if nothing in it is needed"
    if process_uses_path(directory.path, uid=directory.owner.pw_uid, include_open_files=True):
        return "it is in use. Stop the programs using it and run setup again"
    used = int(run(["/usr/bin/du", "-sx", "--block-size=1", "--", directory.path],
                   capture_output=True).stdout.split()[0])
    space = os.statvfs(mount.path)
    if used > space.f_bavail * space.f_frsize * 0.9:
        return f"its files do not fit on {mount.path}"
    return ""


def _unit_text(directory: _Directory, mount: VMStorageMount) -> str:
    return (
        f"{UNIT_MARKER}[Unit]\n"
        f"Description=Basaltwater {directory.use} on {mount.name}\n"
        f"RequiresMountsFor={mount.path}\n"
        "Before=local-fs.target\n\n"
        "[Mount]\n"
        f"What={directory.on(mount)}\n"
        f"Where={directory.path}\n"
        "Type=none\n"
        "Options=bind\n\n"
        "[Install]\n"
        "WantedBy=local-fs.target\n"
    )


def _managed_unit(unit: str) -> str | None:
    path = os.path.join(UNIT_DIR, unit)
    try:
        text = read_regular_file(path, max_bytes=8192).decode("utf-8")
    except FileNotFoundError:
        return None
    if not text.startswith(UNIT_MARKER):
        raise RuntimeError(f"Refusing to replace an unmanaged mount: {path}")
    return text


def _start(directory: _Directory, source: str, unit: str, text: str) -> None:
    write_text_atomic(os.path.join(UNIT_DIR, unit), text, mode=0o644)
    run(["systemctl", "daemon-reload"])
    run(["systemctl", "enable", "--quiet", "--now", unit])
    if not os.path.samefile(directory.path, source):
        raise RuntimeError(f"{directory.path} is not supplied by {source} after mounting")


def _remove_unit(unit: str, path: str) -> bool:
    """Unmount a directory and forget its unit, unless a program is using it."""
    run(["systemctl", "stop", unit], check=False)
    if os.path.ismount(path):
        return False
    run(["systemctl", "disable", "--quiet", unit], check=False)
    remove_file_durable(os.path.join(UNIT_DIR, unit))
    run(["systemctl", "daemon-reload"])
    return True


def _stop(unit: str, text: str) -> bool:
    """Return a directory to the root disk and leave its files on the data disk."""
    fields = dict(line.split("=", 1) for line in text.splitlines() if "=" in line)
    if not _remove_unit(unit, fields["Where"]):
        print(f"  ! Left {fields['Where']} on the data disk: it is in use. "
              "Stop the programs using it and run setup again")
        return False
    print(f"  {fields['Where']} uses the root disk again. Its earlier files remain in {fields['What']}")
    return True


def _place(directory: _Directory, mount: VMStorageMount) -> None:
    path, source, waiting = directory.path, directory.on(mount), directory.path + WAITING
    unit, text = _systemd_mount_unit(path), _unit_text(directory, mount)
    current = _managed_unit(unit)
    if current is not None and current != text:
        if not _stop(unit, current):
            return
        current = None
    placed = os.path.isdir(source) and os.path.isdir(path) and os.path.samefile(path, source)
    if not placed:
        if os.path.realpath(path) != path or os.path.ismount(path):
            print(f"  ! Left {path} in place: it already points to another location")
            return
        if os.path.lexists(waiting):
            directory.put_back(waiting)
        directory.create()
        occupied = _has_files(directory)
        if occupied and (reason := _obstacle(directory, mount)):
            print(f"  ! Left {path} on the root disk: {reason}")
            return
        _make_source(directory, source)
        if occupied:
            directory.copy(path, source)
            directory.run("/usr/bin/mv", "--no-target-directory", "--", path, waiting)
    if not placed or current is None:
        try:
            directory.create()
            _start(directory, source, unit, text)
        except (OSError, RuntimeError):
            # Tools need the files at their usual path until a later run succeeds.
            if _remove_unit(unit, path) and os.path.lexists(waiting):
                directory.put_back(waiting)
            raise
        print(f"  {path} is stored on {mount.path}")
    if os.path.lexists(waiting):
        try:
            # Include files written while the first copy was running.
            directory.copy(waiting, path)
            directory.discard(waiting)
        except (OSError, RuntimeError):
            print(f"  ! Could not remove the earlier copy of {path}. "
                  f"Delete {waiting} as root once nothing in it is needed")


def _make_shared_directory(config: SetupConfig, mount: VMStorageMount) -> None:
    """Give the login account one directory for its own large files."""
    account = pwd.getpwnam(config.username)
    path = os.path.join(mount.path, account.pw_name)
    try:
        os.mkdir(path, mode=0o700)
    except FileExistsError:
        info = os.lstat(path)
        if info.st_uid == account.pw_uid or not stat.S_ISDIR(info.st_mode):
            return
        # An interrupted run can leave an empty directory to root.
        if info.st_uid != os.geteuid() or os.listdir(path):
            print(f"  ! {path} belongs to another account, so {account.pw_name} cannot keep large files there. "
                  f"If its files are meant for {account.pw_name}, change their owner")
            return
    os.chown(path, account.pw_uid, account.pw_gid, follow_symlinks=False)
    print(f"  {path} is available to {account.pw_name} for large files")


def configure_storage_uses(config: SetupConfig) -> None:
    """Place the selected directories, and return the others to the root disk."""
    if config.storage_uses is None:
        return
    uses = storage_uses(config)
    if is_dry_run():
        for use, mount in uses.items():
            print(f"  [DRY-RUN] Would keep {use} on {mount.path}")
        if not uses:
            print("  [DRY-RUN] Would keep caches and artifacts on the root disk")
        return
    if uses and missing_packages(["rsync"]):
        run(["apt-get", "install", "-y", "-qq", "rsync"])
    for mount in {mount.name: mount for mount in uses.values()}.values():
        assert_declared_storage_mount(config, mount.path)
        _make_shared_directory(config, mount)
    for directory in _directories(config):
        try:
            if directory.use in uses:
                _place(directory, uses[directory.use])
                continue
            unit = _systemd_mount_unit(directory.path)
            current = _managed_unit(unit)
            if current is not None:
                _stop(unit, current)
        except (OSError, RuntimeError) as exc:
            # One unusual directory must not keep the rest of setup from running.
            print(f"  ! Could not change where {directory.path} is stored: {exc}")
