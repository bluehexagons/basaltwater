"""Mount validation utilities for checking if paths are on mounted filesystems."""

from __future__ import annotations
import os
import signal
import subprocess
import sys
import tempfile
from typing import Optional


_MOUNT_PROBE_TIMEOUT_SECONDS = 15
_SMB_PROBE_IO_TIMEOUT_SECONDS = 15
_SMB_PROBE_TERMINATION_GRACE_SECONDS = 1


def _run_mount_command(
    command: list[str],
    *,
    check: bool = False,
    text: bool = False,
) -> subprocess.CompletedProcess:
    """Run a fixed mount probe within a bounded diagnostic window."""

    return subprocess.run(
        command,
        capture_output=True,
        check=check,
        text=text,
        timeout=_MOUNT_PROBE_TIMEOUT_SECONDS,
    )


def is_path_under_mnt(path: str) -> bool:
    """Check if path is under /mnt directory."""
    return path == '/mnt' or path.startswith('/mnt/')


def get_mount_ancestor(path: str) -> Optional[str]:
    """Find the mount point ancestor of a path.
    
    Returns the path itself if it's a mount point, or the closest
    parent directory that is a mount point. Returns None if
    no mount point found.
    """
    current = path
    while current and current != '/':
        try:
            result = _run_mount_command(['mountpoint', '-q', current])
        except (OSError, subprocess.TimeoutExpired):
            return None
        if result.returncode == 0:
            return current
        current = os.path.dirname(current)
    return None


def is_path_mounted(path: str) -> bool:
    """Check if a path or its parent directories are on a mounted filesystem.
    
    Args:
        path: Path to check
        
    Returns:
        True if path is on a mounted filesystem, False otherwise
    """
    return get_mount_ancestor(path) is not None


def validate_smb_connectivity(path: str, *, writable: bool = True) -> bool:
    """Test actual SMB functionality for mounted paths.
    
    Args:
        path: Path to test (should be SMB mount)
        writable: Require writes for destinations; sources may be read-only.
        
    Returns:
        bool: True if SMB connectivity is working, False otherwise
    """
    if not is_path_mounted(path):
        print(f"Path is not mounted: {path}")
        return False
    
    # Check if this looks like an SMB mount
    try:
        result = _run_mount_command(
            ['findmnt', '-n', '-o', 'FSTYPE', '--target', path],
            text=True,
            check=True,
        )
        fstype = (result.stdout or '').strip()
        if fstype not in ['cifs', 'smb3', 'smb2']:
            print(f"Path {path} is not an SMB mount (type: {fstype})")
            return False
    except (OSError, subprocess.CalledProcessError, subprocess.TimeoutExpired):
        print(f"Could not determine filesystem type for {path}")
        return False
    
    # SMB metadata calls can block in the kernel even after the mount table
    # checks above succeeded. Isolate them in a child so a timeout can stop the
    # probe without leaving an uncancellable thread in the caller.
    try:
        if not _run_smb_filesystem_probe(path, writable=writable):
            print(f"SMB connectivity test failed for {path}")
            return False
        print(f"SMB connectivity test passed for {path}")
        return True
        
    except (OSError, IOError, ValueError) as e:
        print(f"SMB connectivity test failed for {path}: {e}")
        return False


def _run_smb_filesystem_probe(path: str, *, writable: bool) -> bool:
    """Run SMB file operations in a supervised process, never an uncancellable thread."""
    process = subprocess.Popen(
        [sys.executable, '-I', os.path.abspath(__file__), '--smb-probe-worker',
         path, '1' if writable else '0'],
        stdin=subprocess.DEVNULL,
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
    )
    try:
        return process.wait(timeout=_SMB_PROBE_IO_TIMEOUT_SECONDS) == 0
    except (subprocess.TimeoutExpired, KeyboardInterrupt) as interruption:
        timed_out = isinstance(interruption, subprocess.TimeoutExpired)
        previous = signal.pthread_sigmask(signal.SIG_BLOCK, {signal.SIGINT, signal.SIGTERM})
        try:
            try:
                process.terminate()
            except OSError:
                # A failed signal does not prove that the child exited.
                pass
            try:
                process.wait(timeout=_SMB_PROBE_TERMINATION_GRACE_SECONDS)
            except subprocess.TimeoutExpired:
                try:
                    process.kill()
                except OSError:
                    pass
                # A process in uninterruptible kernel I/O may not exit
                # promptly after SIGKILL. Keep supervising it until it does.
                while True:
                    try:
                        process.wait()
                        break
                    except KeyboardInterrupt:
                        continue
        finally:
            # Any pending stop signal is delivered after this probe is gone.
            signal.pthread_sigmask(signal.SIG_SETMASK, previous)
        if not timed_out:
            raise
        print(
            f"SMB connectivity test timed out after {_SMB_PROBE_IO_TIMEOUT_SECONDS}s for {path}; "
            "probe worker exited, but a temporary file may remain if CIFS I/O prevented cleanup"
        )
        return False


def _probe_writable_directory(path: str) -> None:
    """Probe an exclusively created temporary file, never a user's filename."""
    descriptor, probe = tempfile.mkstemp(prefix='.basaltwater-probe-', dir=path)
    try:
        with os.fdopen(descriptor, 'w+') as stream:
            stream.write('mount test')
            stream.flush()
            stream.seek(0)
            if stream.read() != 'mount test':
                raise ValueError('Mount probe content mismatch')
    finally:
        os.unlink(probe)


def _smb_probe_worker(path: str, *, writable: bool) -> int:
    """Child entry point for bounded writable and directory-listing checks."""
    def interrupt(_signum, _frame):
        raise InterruptedError('SMB probe interrupted for teardown')

    signal.signal(signal.SIGTERM, interrupt)
    try:
        if writable:
            _probe_writable_directory(path)
        with os.scandir(path) as entries:
            next(entries, None)
    except (OSError, IOError, ValueError, InterruptedError):
        return 1
    return 0


if __name__ == '__main__' and len(sys.argv) == 4 and sys.argv[1] == '--smb-probe-worker':
    sys.exit(_smb_probe_worker(sys.argv[2], writable=sys.argv[3] == '1'))
