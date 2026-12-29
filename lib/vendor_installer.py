"""Declared vendor-channel policy and provenance for downloaded installers."""

from __future__ import annotations

import argparse
import hashlib
import json
import os
from pathlib import Path
import pwd
import re
import shlex
import signal
import stat
import sys
import tempfile
import time
import urllib.parse

if __package__ in {None, ""}:
    # Isolated script execution excludes lib/ from standard-library lookup.
    # Add only the trusted source root so package imports work from any cwd.
    sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from lib.atomic_io import read_regular_file, write_json_atomic
from lib.github_api import curl_github_status, github_curl
from lib.release_management import check_github_rate_limit, validate_release_sha256_digest
from lib.remote_utils import CommandExecutionError, run
from lib.validation import validate_filesystem_path


# Selecting these tools accepts their vendor-managed channel, including payloads
# fetched by the installer. Administrators can pin the first-stage script.
PIN_DIRECTORY = Path("/etc/basaltwater/installer-pins")
POLICIES = {
    "codex": ("https://chatgpt.com/codex/install.sh", "sh", "vendor-rolling"),
    "claude": ("https://claude.ai/install.sh", "bash", "vendor-rolling"),
    "opencode": ("https://opencode.ai/v2/install", "bash", "vendor-rolling"),
    "antigravity": ("https://antigravity.google/cli/install.sh", "bash", "vendor-rolling"),
    "uv": ("https://astral.sh/uv/install.sh", "sh", "vendor-rolling"),
    "nvm": ("https://api.github.com/repos/nvm-sh/nvm/releases/latest", "bash", "vendor-stable-rolling-node-lts"),
}
MAX_INSTALLER_BYTES = 4 * 1024 * 1024
_CODEX_INSTALLER_FALLBACK_URL = "https://raw.githubusercontent.com/openai/codex/main/scripts/install/install.sh"
_NVM_INSTALLER_ROOT = "https://raw.githubusercontent.com/nvm-sh/nvm"
_NVM_TAG = re.compile(r"v[0-9]{1,5}\.[0-9]{1,5}\.[0-9]{1,5}")


def _policy(tool: str) -> tuple[str, str, str]:
    try:
        return POLICIES[tool]
    except KeyError as exc:
        raise ValueError("Installer has no accepted channel policy") from exc


def installer_command(tool: str) -> str:
    _policy(tool)
    return shlex.join(["/usr/bin/python3", "-I", os.path.abspath(__file__), tool, "--accept-vendor-channel"])


def _state_directory() -> Path:
    # Setup supplies a dedicated HOME when installing for a locked service
    # account. Keep provenance beside that inventory, rather than /nonexistent.
    uid = os.geteuid()
    home = Path(os.environ.get("HOME") or pwd.getpwuid(uid).pw_dir)
    if not home.is_absolute():
        raise ValueError("Installer home must be absolute")
    local_state = home / ".local/state"
    root = Path("/var/lib/basaltwater/installer-provenance") if uid == 0 else local_state / "basaltwater/installers"
    validate_filesystem_path(str(root), must_exist=False)
    for path in reversed((root, *root.parents)):
        if path.is_symlink():
            raise ValueError(f"Unsafe installer state directory: {path}")
    if uid != 0:
        # Set each new directory's mode explicitly, even under a group-writable umask.
        local_state.parent.mkdir(parents=True, exist_ok=True, mode=0o755)
        local_state.mkdir(exist_ok=True, mode=0o755)
        root.parent.mkdir(exist_ok=True, mode=0o700)
    root.mkdir(parents=True, exist_ok=True, mode=0o700)
    info = root.stat()
    if info.st_uid != uid or info.st_mode & 0o077:
        raise ValueError("Installer provenance directory must be private and owned by the executing user")
    return root


def _installer_pin(tool: str) -> str | None:
    """Read the optional administrator pin for this allowlisted tool."""
    path = PIN_DIRECTORY / f"{tool}.sha256"
    try:
        path.lstat()
    except FileNotFoundError:
        return None
    from lib.privilege_policy import protected_path

    protected_path(str(path))
    digest = read_regular_file(str(path), max_bytes=128, label="Installer pin").decode("ascii").strip()
    return validate_release_sha256_digest("sha256:" + digest)


def record_installer(tool: str, path: str, *, effective_url: str | None = None) -> tuple[str, dict]:
    """Persist the latest attempt per tool before executing any downloaded bytes."""
    source, _, policy = _policy(tool)
    resolved = effective_url or source
    parsed = urllib.parse.urlsplit(resolved)
    if parsed.scheme != "https" or not parsed.hostname or parsed.username or parsed.password:
        raise ValueError("Installer download must remain on HTTPS without URL credentials")
    fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
    with os.fdopen(fd, "rb") as stream:
        if not stat.S_ISREG(os.fstat(stream.fileno()).st_mode):
            raise ValueError("Installer must be a regular file")
        content = stream.read(MAX_INSTALLER_BYTES + 1)
    if not content or len(content) > MAX_INSTALLER_BYTES:
        raise ValueError("Installer is empty or exceeds 4 MiB")
    record = dict(schema_version=1, tool=tool, policy=policy, source=source,
                  effective_url=resolved, observed_sha256=hashlib.sha256(content).hexdigest(),
                  bytes=len(content), uid=os.geteuid(), recorded_at=time.time(), status="downloaded")
    state_path = str(_state_directory() / f"{tool}.json")
    expected = _installer_pin(tool)
    if expected is not None:
        record["expected_sha256"] = expected
        if record["observed_sha256"] != expected:
            record["status"] = "rejected"
            write_json_atomic(state_path, record)
            raise ValueError(f"{tool} installer does not match the administrator's SHA-256 pin")
    write_json_atomic(state_path, record)
    print(f"  {tool}: accepted {policy}; SHA-256 {record['observed_sha256']}; provenance {state_path}", file=sys.stderr)
    return state_path, record


def download_installer(tool: str, directory: str) -> tuple[str, str, dict]:
    source = _policy(tool)[0]
    validate_filesystem_path(directory, must_exist=True)
    fd, path = tempfile.mkstemp(prefix=f".{tool}-installer-", suffix=".sh", dir=directory)
    os.close(fd)
    try:
        curl = [
            "/usr/bin/prlimit", f"--fsize={MAX_INSTALLER_BYTES}", "--",
            "curl", "-q", "--silent", "--proto", "=https", "--proto-redir", "=https",
            "--connect-timeout", "15", "--max-time", "120", "--max-filesize", str(MAX_INSTALLER_BYTES),
            "--output", path,
        ]
        download = [*curl, "--fail", "--show-error", "--location", "--write-out", "%{url_effective}", source]
        try:
            if tool == "nvm":
                result = github_curl([*curl, "--fail-with-body", source], run,
                                     check=False, capture_output=True, timeout=130)
                status, remaining, reset, retry_after = curl_github_status(result.stderr)
                if status in {"403", "429"}:
                    check_github_rate_limit("nvm-sh/nvm", status, remaining, reset, retry_after,
                                            Path(path).read_bytes().decode("utf-8", errors="replace"))
                if result.returncode or status != "200":
                    raise RuntimeError("Could not resolve the latest stable NVM release from GitHub")
            else:
                downloaded = run(download, capture_output=True, timeout=130)
        except CommandExecutionError as exc:
            if tool != "codex" or exc.returncode != 22:
                raise
            print("  codex: installer HTTP error; retrying the official GitHub source", file=sys.stderr)
            download[-1] = _CODEX_INSTALLER_FALLBACK_URL
            downloaded = run(
                download,
                capture_output=True,
                timeout=130,
            )
        if tool == "nvm":
            release = json.loads(Path(path).read_bytes())
            tag = release.get("tag_name") if isinstance(release, dict) else None
            if (not isinstance(tag, str) or not _NVM_TAG.fullmatch(tag)
                    or release.get("draft") is not False or release.get("prerelease") is not False):
                raise ValueError("NVM did not publish a valid stable release")
            download[-1] = f"{_NVM_INSTALLER_ROOT}/{tag}/install.sh"
            downloaded = run(
                download,
                capture_output=True,
                timeout=130,
            )
            if downloaded.stdout.strip() != download[-1]:
                raise ValueError("NVM installer did not come from the selected official tag")
        state_path, record = record_installer(tool, path, effective_url=downloaded.stdout.strip())
        return path, state_path, record
    except BaseException:
        os.unlink(path)
        raise


def install(
    tool: str,
    *,
    accept_vendor_channel: bool = False,
    non_interactive: bool = False,
    environment: dict[str, str] | None = None,
) -> int:
    if not accept_vendor_channel or tool not in POLICIES:
        raise ValueError("Explicit vendor-channel acceptance is required")
    source, shell, policy = _policy(tool)
    print(f"  Installing {tool} under {policy} policy from {source}")
    with tempfile.TemporaryDirectory(prefix="installer-", dir=_state_directory()) as directory:
        path, state_path, record = download_installer(tool, directory)
        environment = dict(os.environ if environment is None else environment)
        environment["CODEX_NON_INTERACTIVE"] = "1"
        if tool == "nvm":
            for override in ("NVM_SOURCE", "NVM_INSTALL_GITHUB_REPO", "NODE_VERSION"):
                environment.pop(override, None)
            environment["NVM_INSTALL_VERSION"] = record["effective_url"].split("/")[-2]
        if non_interactive:
            environment.update({
                "CI": "1",
                "NONINTERACTIVE": "1",
                "NON_INTERACTIVE": "1",
                "npm_config_yes": "true",
                "NPM_CONFIG_YES": "true",
            })
        try:
            run_kwargs = {
                "check": False,
                "env": environment,
                "timeout": 3600,
            }
            if non_interactive:
                # Keep an installer from blocking the setup terminal on a read.
                run_kwargs["input_data"] = ""
            if tool == "opencode":
                from lib.opencode_install import install_opencode

                code = install_opencode(path, environment, Path(state_path).parent)
            else:
                code = run([f"/bin/{shell}", path], **run_kwargs).returncode
            record.update(status="succeeded" if code == 0 else "failed", returncode=code)
            return code
        except BaseException:
            record.update(status="interrupted")
            raise
        finally:
            write_json_atomic(state_path, record)


def main() -> int:
    def interrupted(_signum, _frame):
        raise KeyboardInterrupt("Installer interrupted")

    signal.signal(signal.SIGTERM, interrupted)
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("tool", choices=POLICIES)
    parser.add_argument("--accept-vendor-channel", action="store_true")
    args = parser.parse_args()
    return install(args.tool, accept_vendor_channel=args.accept_vendor_channel)


if __name__ == "__main__":
    raise SystemExit(main())
