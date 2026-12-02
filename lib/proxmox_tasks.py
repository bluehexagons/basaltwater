"""Verified native Proxmox tasks shared by provisioning and management."""

from __future__ import annotations

import json
import re
import shlex
import subprocess
from typing import Protocol

from lib.validation import validate_positive_integer


class ProxmoxTaskError(Exception):
    """A native task failed, or its final outcome could not be established."""

    def __init__(self, message: str, *, uncertain: bool = True) -> None:
        super().__init__(message)
        self.uncertain = uncertain


class _TaskRunner(Protocol):
    def __call__(
        self, command: str, *, timeout: int
    ) -> subprocess.CompletedProcess[str]: ...


def parse_guest_task_id(stdout: str, task_type: str, vmid: int) -> str:
    """Read the matching task ID after any synchronous pvesh worker logs."""
    lines = stdout.strip().splitlines()
    upid = json.loads(lines[-1]) if lines else None
    if not isinstance(upid, str) or not re.fullmatch(
        rf"UPID:[^:\s/]+:[0-9A-Fa-f]+:[0-9A-Fa-f]+:[0-9A-Fa-f]+:{re.escape(task_type)}:{vmid}:[^:\s/]+:",
        upid,
    ):
        raise ValueError("no valid native task ID")
    return upid


def read_task_exit_status(upid: str, run: _TaskRunner) -> str:
    """Read a final status from the local task with the exact requested ID."""
    status_command = shlex.join([
        "pvesh", "get", f"/nodes/localhost/tasks/{upid}/status",
        "--output-format", "json",
    ])
    result = run(f"timeout --kill-after=10s 30s {status_command}", timeout=50)
    if result.returncode != 0:
        raise ValueError((result.stderr or result.stdout or "no output").strip())
    task = json.loads(result.stdout)
    if not isinstance(task, dict) or task.get("upid") != upid:
        raise ValueError("missing or mismatched task status")
    exit_status = task.get("exitstatus")
    if task.get("status") != "stopped" or not isinstance(exit_status, str) or not exit_status.strip():
        raise ValueError("native task has no final outcome")
    return exit_status


def vm_disk_resize_command(vmid: int, volume: str, size: str) -> str:
    """Build the native resize request for an absolute disk size."""
    vmid = validate_positive_integer(str(vmid), "VMID")
    if not re.fullmatch(r"[a-z][a-z0-9-]*", volume):
        raise ValueError(f"Invalid disk name: {volume!r}")
    if not re.fullmatch(r"[0-9]+[KMGT]", size) or int(size[:-1]) == 0:
        raise ValueError(f"Invalid absolute disk size: {size!r}")
    # qm resize lacks the CLI task-exit callback, so a failed worker can exit
    # zero. pvesh exposes the same API's task ID for explicit verification.
    return shlex.join([
        "pvesh", "set", f"/nodes/localhost/qemu/{vmid}/resize",
        "--disk", volume, "--size", size, "--output-format", "json",
    ])


def resize_vm_disk(
    vmid: int, volume: str, size: str, run: _TaskRunner
) -> None:
    """Resize once and require a matching, stopped native task with status OK.

    Unknown outcomes must preserve the guest for inspection. Only a verified
    final task failure sets ``ProxmoxTaskError.uncertain`` to false.
    """
    command = vm_disk_resize_command(vmid, volume, size)
    label = f"qm resize {vmid} {volume} {size}"
    recovery = (
        "Inspect the Proxmox task log and disk state before retrying; "
        "the resize was not replayed."
    )
    # The watchdog starts after SSH authentication; transport timeouts also
    # exceed it in unattended sessions without changing interactive auth policy.
    try:
        result = run(f"timeout --kill-after=10s 3600s {command}", timeout=3660)
    except (OSError, subprocess.TimeoutExpired) as exc:
        raise ProxmoxTaskError(
            f"{label} completion is uncertain: {exc}. {recovery}"
        ) from exc
    if result.returncode != 0:
        raise ProxmoxTaskError(
            f"{label} failed; completion may be uncertain: "
            f"{(result.stderr or result.stdout or '').strip() or 'unknown error'}. {recovery}"
        )
    try:
        upid = parse_guest_task_id(result.stdout or "", "resize", vmid)
    except ValueError as exc:
        raise ProxmoxTaskError(
            f"{label} completion is uncertain: no valid native task ID. "
            f"{(result.stderr or '').strip()} {recovery}"
        ) from exc
    try:
        exit_status = read_task_exit_status(upid, run)
    except (OSError, subprocess.TimeoutExpired, ValueError) as exc:
        raise ProxmoxTaskError(
            f"{label} completion is uncertain for task {upid}: {exc}. {recovery}"
        ) from exc
    if exit_status != "OK":
        raise ProxmoxTaskError(
            f"{label} failed: task {upid}: {exit_status}. {recovery}",
            uncertain=False,
        )
