"""Clone a GitHub workspace repository using the login account's credential."""

from __future__ import annotations

import argparse
from contextlib import redirect_stderr
from pathlib import Path
import shlex
import subprocess
import sys

if __package__ in {None, ""}:
    # Make the package available to the isolated login-user invocation.
    sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from lib.command_results import command_error
from lib.github_api import github_git_url, run_github_git
from lib.validation import validate_filesystem_path


def github_clone_command(url: str, destination: str) -> str:
    return shlex.join(["/usr/bin/python3", "-I", str(Path(__file__).resolve()), url, destination])


def clone_github_repository(url: str, destination: str, runner) -> subprocess.CompletedProcess[str]:
    if not github_git_url(url):
        raise ValueError("Expected a GitHub HTTPS repository URL")
    validate_filesystem_path(destination)
    return run_github_git(
        ["git", "clone", "--", url, destination], url, runner,
        check=False, capture_output=True, text=True,
    )


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("url")
    parser.add_argument("destination")
    args = parser.parse_args()
    # The parent relays credential warnings even if the clone succeeds.
    with redirect_stderr(sys.stdout):
        result = clone_github_repository(args.url, args.destination, subprocess.run)
    if result.returncode:
        print(command_error(result, "clone failed"), file=sys.stderr)
    return result.returncode


if __name__ == "__main__":
    raise SystemExit(main())
