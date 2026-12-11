"""GitHub release commit and archive-specific signed build provenance."""

from __future__ import annotations

from functools import partial
import re
from pathlib import Path
import shutil
import subprocess
from urllib.parse import quote, urlencode

from lib.agent_github import environment, github_cli_failure
from lib.atomic_io import parse_json
from lib.publishing_github import GitHubRetry, GitHubSignInRequired, ReleaseImportError, _metadata, _release_request
from lib.streamed_process import run_captured

_COMMIT = re.compile(r"[0-9a-f]{40}")


def release_provenance(home: Path, source: dict, project: dict, token: str) -> dict:
    repository, tag = source["repository"], source["tag"]
    private = bool(project.get("github_private"))
    try:
        path = f"/repos/{repository}/commits/{quote('refs/tags/' + tag, safe='')}"
        response, token = _release_request(home, private, partial(_metadata, path, timeout=7), token=token)
        commit = response.get("sha") if isinstance(response, dict) else None
        if not isinstance(commit, str) or not _COMMIT.fullmatch(commit):
            raise ReleaseImportError("GitHub did not resolve the release tag to a commit.")
    except (OSError, ValueError):
        if project.get("github_attest"):
            raise
        return {}
    provenance = {"commit": commit}
    if not project.get("github_attest") and project.get("github_workflow"):
        workflow = project["github_workflow"]
        query = urlencode({"head_sha": commit, "branch": tag, "status": "success", "per_page": 5})
        try:
            path = f"/repos/{repository}/actions/workflows/{workflow}/runs?{query}"
            response, _ = _release_request(home, private, partial(_metadata, path, timeout=7), token=token)
        except (OSError, ValueError):
            return provenance
        runs = response.get("workflow_runs") if isinstance(response, dict) and response.get("total_count") == 1 else None
        if isinstance(runs, list) and len(runs) == 1 and isinstance(runs[0], dict):
            run = runs[0]
            run_id = run.get("id")
            if (type(run_id) is int and 0 < run_id < 2**63 and run.get("head_sha") == commit
                    and run.get("head_branch") == tag and run.get("conclusion") == "success"):
                provenance["matched_run"] = run_id
    return provenance


def verify_archive(home: Path, archive: Path, source: dict, commit: str, workflow: str) -> list[str]:
    repository = source["repository"]
    env = environment(home)
    gh = shutil.which("gh", path=env["PATH"])
    if not gh:
        raise ReleaseImportError("Install GitHub CLI to verify the archive attestation.")
    # Resolve credentials when verification runs, including a keyring or a refreshable login.
    command = [gh, "attestation", "verify", str(archive), "--hostname", "github.com", "--repo", repository,
               "--source-digest", commit, "--format", "json", "--limit", "5"]
    if workflow:
        command.extend(["--signer-workflow", f"{repository}/.github/workflows/{workflow}"])
    message = "The archive attestation could not be verified for this repository, commit, and workflow."
    try:
        result = run_captured(command, timeout=180, max_bytes=2 * 1024 * 1024, cwd=str(home), env=env)
    except subprocess.TimeoutExpired:
        raise GitHubRetry("GitHub archive attestation verification timed out. Try preparing the build again.") from None
    except (OSError, subprocess.SubprocessError):
        raise ReleaseImportError(message) from None
    if result.returncode:
        diagnostic = result.stderr.encode("utf-8")
        if b'unknown command "attestation"' in diagnostic:
            raise ReleaseImportError("Update GitHub CLI on the VM to verify signed archive attestations.")
        issue = github_cli_failure(diagnostic)
        if issue == "rejected":
            raise GitHubSignInRequired("GitHub could not authenticate the attestation check. Check access under Git & credentials.")
        if issue in {"connection_failed", "tls_failed", "rate_limited"}:
            raise GitHubRetry("GitHub attestation verification could not reach the provider or was rate limited. Try again shortly.")
        raise ReleaseImportError(message)
    try:
        verified = parse_json(result.stdout)
        if not isinstance(verified, list) or not 1 <= len(verified) <= 5:
            raise ValueError("Missing verification result")
        run_pattern = re.compile(re.escape(f"https://github.com/{repository}/actions/runs/") +
                                 r"([1-9][0-9]{0,18}/attempts/[1-9][0-9]{0,8})", re.IGNORECASE)
        runs = set()
        for item in verified:
            verification = item["verificationResult"]
            certificate = verification["signature"]["certificate"]
            if (certificate["sourceRepositoryURI"].lower() != f"https://github.com/{repository}".lower()
                    or certificate["sourceRepositoryDigest"] != commit
                    or not any(subject.get("digest", {}).get("sha256") == source["sha256"]
                               for subject in verification["statement"]["subject"])):
                raise ValueError("Unexpected verified source or archive checksum")
            if match := run_pattern.fullmatch(certificate.get("runInvocationURI") or ""):
                runs.add(match[1])
        return sorted(runs)
    except (AttributeError, KeyError, TypeError, ValueError):
        raise ReleaseImportError(message) from None
