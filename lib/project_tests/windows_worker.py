"""Standalone Python 3.11+ worker, sent on stdin to the selected Windows account."""

from __future__ import annotations

import base64
import hashlib
import json
import ntpath
import os
from pathlib import Path, PureWindowsPath
import re
import shutil
import stat
import subprocess
import sys
import tempfile
import zipfile


def reserved(name: str) -> bool:
    if hasattr(ntpath, "isreserved"):
        return ntpath.isreserved(name)
    return PureWindowsPath(name).is_reserved()


def extract(archive: Path, destination: Path, expected: str, revision: str, version: str) -> Path:
    """Consume the verified bytes once, accepting flat CI and wrapped release ZIPs."""
    with archive.open("rb") as stream:
        if hashlib.file_digest(stream, "sha256").hexdigest() != expected:
            raise ValueError("CI archive digest mismatch")
        stream.seek(0)
        with zipfile.ZipFile(stream) as bundle:
            entries = bundle.infolist()
            if len(entries) > 50000 or sum(entry.file_size for entry in entries) > 8 * 1024**3:
                raise ValueError("Archive exceeds the package budget")
            for entry in entries:
                parts = entry.filename.removesuffix("/").split("/")
                if (any(part in ("", ".", "..") or part.endswith((" ", ".")) or
                        re.search(r'[\\<>:"|?*\x00-\x1f]', part) or reserved(part)
                        for part in parts) or stat.S_ISLNK(entry.external_attr >> 16)):
                    raise ValueError("Unsafe archive entry")
                path = destination.joinpath(*parts)
                if entry.is_dir():
                    path.mkdir(parents=True, exist_ok=True)
                    continue
                path.parent.mkdir(parents=True, exist_ok=True)
                with bundle.open(entry) as source, path.open("xb") as target:
                    shutil.copyfileobj(source, target)
    children = list(destination.iterdir())
    root = children[0] if len(children) == 1 and children[0].is_dir() else destination
    fields = (root / "version").read_text(encoding="utf-8").strip().split()
    if len(fields) != 3 or fields[:2] != [version, revision]:
        raise ValueError("CI package version or commit mismatch")
    if not (root / "libusb-1.0.dll").is_file():
        raise ValueError("CI package lacks libusb-1.0.dll")
    return root


def verify(project: Path, commit: str) -> dict:
    def git(*args):
        return subprocess.check_output(["git.exe", "-C", str(project), *args], timeout=30).decode().strip()
    if (Path(git("rev-parse", "--show-toplevel")).resolve() != project.resolve()
            or git("rev-parse", "HEAD") != commit or git("status", "--porcelain", "--untracked-files=all")):
        raise ValueError("Prepare a clean worker checkout at the exact requested commit")
    info = json.loads((project / "package.json").read_text(encoding="utf-8"))
    if info["name"] != "antistatic":
        raise ValueError("Expected the game checkout")
    return info


def develop(*args: str, timeout=60) -> dict:
    child = subprocess.run(["basaltw.exe", "desktop", "develop", *args], capture_output=True, timeout=timeout)
    result = json.loads(child.stdout.decode("utf-8-sig"))
    if child.returncode and result.get("ok"):
        raise RuntimeError("Inconsistent Windows supervisor response")
    return result


def supervise(report: dict, phase: str, args: list[str], seconds: int) -> dict:
    task = develop(*args)
    job = task.get("job", {})
    step = report["tasks"][phase] = {"id": job.get("id"), "state": job.get("state")}
    if not task.get("ok") or not re.fullmatch("[0-9a-f]{32}", step["id"] or ""):
        raise RuntimeError(f"Check develop list/status before retrying {phase}")
    print(f"{phase} task {step['id']}", file=sys.stderr, flush=True)
    result = develop("wait", step["id"], "--timeout", str(seconds + 90), timeout=seconds + 150)
    receipt = result.get("Receipt", {})
    step.update(state=result.get("job", {}).get("state"), exit_code=result.get("child_exit_code"))
    if (result.get("ok") is not True or result.get("WaitState") != "completed"
            or receipt.get("Id") != step["id"] or step["state"] != "succeeded" or step["exit_code"] != 0):
        raise RuntimeError(f"Check develop status/logs for {phase} task {step['id']} before retrying")
    return receipt


def desktop_evidence(session: dict) -> dict:
    if session["ReadyState"] != "ready" or session["ProfileCleanup"] != "removed":
        raise ValueError("Desktop readiness or cleanup unconfirmed")
    directory = Path(session["EvidencePath"])
    folders = list((directory / "artifacts").glob("desktop-*"))
    if len(folders) != 1:
        raise ValueError("Missing or ambiguous desktop evidence")
    launches = {}
    for label in ("first", "relaunch"):
        log = (folders[0] / (label + ".log")).read_text(encoding="utf-8")
        match = re.search(r"^Desktop renderer (\{.*\}) ", log, re.MULTILINE)
        capture = folders[0] / (label + ".png")
        if not match or not capture.stat().st_size:
            raise ValueError(f"Missing {label} renderer or capture")
        renderer = json.loads(match[1])
        if not renderer.get("renderer"):
            raise ValueError("Missing renderer identity")
        launches[label] = {"renderer": renderer, "capture": str(capture)}
    return {"evidence": str(directory), "launches": launches}


def execute(request: dict, report: dict, scratch: Path) -> None:
    project = Path(request["project"])
    commit = request["commit"]
    info = verify(project, commit)
    report.update(commit=commit, version=info["version"], tasks={})
    common = ["--project", str(project)]
    gate = ["node", "test:windows", *common, "--timeout", "7200"]
    plan = develop(*gate, "--dry-run")
    if not plan.get("ok") or not plan.get("Node"):
        raise ValueError("Cannot resolve the project's Windows Node runtime")
    node = report["node"] = plan["Node"]
    if request.get("artifact"):
        archive = Path(request["artifact"])
        package = extract(archive, scratch, request["sha256"], commit, info["version"])
        report.update(artifact=str(archive), sha256=request["sha256"])
    verify(project, commit)
    supervise(report, "gate", gate, 7200)
    verify(project, commit)
    session = supervise(report, "desktop", [
        "exec", *common, "--test-session", "--ready-timeout", "55", "--timeout", "150", "--track-children",
        "--", node, "scripts/windows-desktop-smoke.mjs",
    ], 150)["TestSession"]
    report.update(desktop_evidence(session))
    verify(project, commit)
    if request.get("artifact"):
        supervise(report, "package", [
            "exec", *common, "--timeout", "600", "--", node, "scripts/build/index.mjs",
            "smoke", "--source", str(package), "--engine",
        ], 600)
        verify(project, commit)


def main() -> None:
    report = {"ok": False}
    try:
        if os.name != "nt":
            raise ValueError("Requires a Windows worker")
        request = json.loads(base64.urlsafe_b64decode(sys.argv[1]))
        with tempfile.TemporaryDirectory(prefix="basaltwater-tests-") as scratch:
            execute(request, report, Path(scratch))
        report["ok"] = True
    except Exception as exc:
        report["error"] = str(exc)
    print(json.dumps(report))


if __name__ == "__main__":
    main()
