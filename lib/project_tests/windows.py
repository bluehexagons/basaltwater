"""Pass literal settings and the packaged, standalone adapter to an authorized SSH worker."""

from __future__ import annotations

import base64
import json
from pathlib import Path, PureWindowsPath
import re
import subprocess
import uuid

from lib.atomic_io import parse_json, write_json_atomic
from lib.agent.task_context import private_directory
from lib.tool_results import from_report
from lib.validation import validate_filesystem_path
from lib.validators import validate_host


def dispatch_windows(args) -> dict:
    if not validate_host(args.worker) or not re.fullmatch("[0-9a-f]{40}", args.commit):
        raise ValueError("Use a configured SSH host name and full lowercase Git commit")
    if (args.artifact is None) != (args.sha256 is None) or (
            args.sha256 is not None and not re.fullmatch("[0-9a-f]{64}", args.sha256)):
        raise ValueError("Supply --artifact with its trusted lowercase --sha256 digest")
    for path in [args.project] + ([args.artifact] if args.artifact is not None else []):
        validate_filesystem_path(path)
        if not re.fullmatch(r"[A-Za-z]:[\\/][^:]+", path) or ".." in PureWindowsPath(path).parts:
            raise ValueError("Expected an absolute local drive path on the worker")
    request = {k: getattr(args, k) for k in ("commit", "project", "artifact", "sha256")}
    payload = base64.urlsafe_b64encode(json.dumps(request).encode()).decode()
    home = Path.home()
    root = private_directory(str(home), home / ".local/state/basaltwater/windows-tests", create=True)
    path = root / (uuid.uuid4().hex + ".json")
    child = subprocess.run(
        ["ssh", "-T", "-oBatchMode=yes", "-oStrictHostKeyChecking=yes", "-oConnectTimeout=15",
         args.worker, "python.exe", "-I", "-", payload],
        input=Path(__file__).with_name("windows_worker.py").read_bytes(), stdout=subprocess.PIPE, timeout=9000,
    )
    if child.returncode:
        raise RuntimeError("Windows transport failed. Inspect develop list on the worker before retrying.")
    report = parse_json(child.stdout)
    if not isinstance(report, dict):
        raise ValueError("Invalid worker report")
    result = from_report({**report, "worker": args.worker, "report": str(path)},
                         ok=report.get("ok") is True and report.get("commit") == args.commit,
                         issue="windows_failed", error="Worker did not confirm the requested revision")
    write_json_atomic(str(path), result)
    return result
