"""Local agent executable lookup and diagnostic subprocesses."""

from __future__ import annotations

from dataclasses import dataclass
import os
import shutil
import subprocess

from lib.antigravity import DISABLE_AUTO_UPDATE, parse_version as parse_antigravity_version
from lib.streamed_process import CommandOutputLimitError, run_captured


AGENT_SYSTEM_PATH = os.pathsep.join(
    ("/usr/local/sbin", "/usr/local/bin", "/usr/sbin", "/usr/bin", "/sbin", "/bin")
)


@dataclass(frozen=True)
class ProbeResult:
    output: str = ""
    issue: str | None = None


def run_probe(argv: list[str], *, timeout: float = 10, max_bytes: int = 256 * 1024,
              env: dict[str, str] | None = None, cwd: str = "/",
              input_data: bytes | None = None) -> ProbeResult:
    """Cap stdout and wall time, discard stderr, and terminate the probe group."""
    try:
        result = run_captured(argv, timeout=timeout, max_bytes=max_bytes, env=env, cwd=cwd,
                              input_data=input_data, capture_stderr=False)
    except CommandOutputLimitError:
        return ProbeResult(issue="probe_output_limit")
    except subprocess.TimeoutExpired:
        return ProbeResult(issue="probe_timeout")
    except OSError:
        return ProbeResult(issue="probe_unavailable")
    return ProbeResult(issue="probe_failed") if result.returncode else ProbeResult(output=result.stdout)


def tool_path(tool: str, home: str) -> str | None:
    search_path = os.pathsep.join(
        (
            os.path.join(home, ".local", "bin"),
            os.path.join(home, ".opencode", "bin"),
            AGENT_SYSTEM_PATH,
        )
    )
    return shutil.which("agy" if tool == "antigravity" else tool, path=search_path)


def tool_version(tool: str, path: str) -> str | None:
    environment = None
    if tool == "antigravity":
        environment = {**os.environ, DISABLE_AUTO_UPDATE: "true"}
    try:
        result = subprocess.run(
            [path, "--version"],
            check=False,
            capture_output=True,
            text=True,
            errors="replace" if tool == "antigravity" else None,
            timeout=10,
            env=environment,
        )
    except (OSError, subprocess.TimeoutExpired):
        return None
    if tool == "antigravity":
        return parse_antigravity_version(result.stdout, result.stderr) if result.returncode == 0 else None
    output = (result.stdout or result.stderr).strip()
    return output.splitlines()[0] if result.returncode == 0 and output else None


def run_check(
    command: list[str],
    *,
    environment: dict[str, str] | None = None,
    cwd: str | None = None,
    timeout: float = 15,
) -> subprocess.CompletedProcess[str]:
    """Return command output for local inspection, with a deadline."""
    try:
        return subprocess.run(
            command,
            check=False,
            capture_output=True,
            text=True,
            timeout=timeout,
            env=environment,
            cwd=cwd,
        )
    except (OSError, subprocess.TimeoutExpired):
        return subprocess.CompletedProcess(command, 1, "", "")
