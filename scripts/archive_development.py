"""Preview or apply a reviewed, account-local development evidence plan."""

from __future__ import annotations

import argparse
from dataclasses import dataclass
from datetime import date
import fcntl
import hashlib
import json
import os
from pathlib import Path
import re
import shutil
import stat
import subprocess
import sys
import tempfile
import time
from typing import BinaryIO
import zipfile

if __package__ in {None, ""}:
    sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from lib.agent_storage_inventory import _local, _mounts
from lib.cleanup_paths import process_uses_path, remove_checked_path
from lib.setup_directories import directory_fd
from lib.validation import validate_filesystem_path


AGE = 14 * 86400
MEDIA = {".png", ".jpg", ".jpeg", ".webp", ".pfm"}
REPORTS = {".md", ".txt", ".log", ".json", ".jsonl", ".ndjson", ".csv", ".html", ".pdf"}
PROTECTED = re.compile(r"handoff|finding|checkpoint|deliverable|release|credential|secret|private.key", re.I)
TEXTURE = re.compile(r"/cache/material-textures/(256|512|1024)-(?:[0-9]|1[0-3])\.rgba$")
ARCHIVE_NAME = re.compile(r"\d{4}-\d\d-\d\d-[a-f0-9]{16}\.zip")


@dataclass(frozen=True)
class Item:
    name: str
    action: str
    info: os.stat_result


@dataclass(frozen=True)
class PriorHighlight:
    name: str
    archive: str
    sha256: str
    info: os.stat_result


def _group(name: str) -> Path:
    """Only fixed evidence layouts are eligible, even with a malformed plan."""
    validate_filesystem_path(name)
    path = Path(name)
    parts = path.parts
    if (path.is_absolute() or str(path) != name or "\\" in name or PROTECTED.search(name)
            or any(part.startswith(".") and (i != 0 or part != ".local") for i, part in enumerate(parts))
            or set(parts) & {"src", "source", "assets", "node_modules", "vendor", "worktrees"}):
        raise ValueError("Protected or unsafe evidence path")
    if re.fullmatch(r"Pictures/basaltwater/desktop-\d{19}-[a-f0-9]{8}\.png", name):
        return path.parent
    if (path.suffix.lower() not in MEDIA | REPORTS and not re.fullmatch(r"uploads-\d+\.bin", path.name)
            and not (name.startswith("repos/") and TEXTURE.search(name))):
        raise ValueError("Unsupported evidence format")
    if re.fullmatch(r"\.local/state/game-testing/evidence/[A-Za-z]+-R[T]?\d{3,}/.+", name):
        return Path(*parts[:5])
    if (len(parts) >= 7 and parts[0] == "repos" and parts[2:4] == ("local-artifacts", "projects")
            and re.fullmatch(r"\d{4}-\d\d-\d\d-[\w.-]+", parts[4])
            and parts[5] in {"captures", "hardware-captures", "comparisons", "reports", "tmp"}):
        return Path(*parts[:5])
    raise ValueError("Outside supported evidence directories")


def _check_group(root: Path, selected: set[Path], mounts: dict[str, str], cutoff: float,
                 *, desktop: bool) -> None:
    """Check unlisted siblings too. Desktop captures span unrelated sessions."""
    if process_uses_path(str(root)):
        raise ValueError("Evidence still in use")
    pending = [root]
    remaining = 250_000
    while pending:
        directory = pending.pop()
        with directory_fd(str(directory)) as fd, os.scandir(fd) as entries:
            for entry in entries:
                remaining -= 1
                if remaining < 0:
                    raise ValueError("Evidence group exceeds the scan limit")
                path = directory / entry.name
                if str(path) in mounts or entry.name == ".git":
                    raise ValueError("Mount or nested checkout in evidence group")
                info = entry.stat(follow_symlinks=False)
                if stat.S_ISLNK(info.st_mode):
                    target = os.readlink(entry.name, dir_fd=fd)
                    if Path(os.path.abspath(directory / target)) in selected:
                        raise ValueError("Selected evidence is a link target")
                elif stat.S_ISDIR(info.st_mode):
                    if not desktop:
                        pending.append(path)
                elif not desktop and info.st_mtime >= cutoff:
                    raise ValueError("Recent activity elsewhere in this run or project")


def _zip_index(bundle: zipfile.ZipFile) -> dict:
    names = bundle.namelist()
    if len(names) > 25_002 or len(set(names)) != len(names):
        raise ValueError("Unexpected prior archive members")
    if not {"README.md", "manifest.json"} <= set(names):
        raise ValueError("Missing prior archive README or manifest")
    if any(bundle.getinfo(name).file_size > 16 * 1024**2 for name in ("README.md", "manifest.json")):
        raise ValueError("Oversized prior archive index")
    if not bundle.read("README.md").decode().strip():
        raise ValueError("Missing prior archive progress notes")
    records = json.loads(bundle.read("manifest.json"), object_pairs_hook=_unique)
    if not isinstance(records, dict):
        raise ValueError("Invalid prior archive manifest")
    expected = {"README.md", "manifest.json"}
    for source, record in records.items():
        _group(source)
        if not isinstance(record, dict) or record.get("action") not in ("highlight", "archive", "discard"):
            raise ValueError("Invalid prior archive disposition")
        if record["action"] != "discard":
            expected.add(f"{record['action']}/{source}")
    if expected != set(names):
        raise ValueError("Prior archive members do not match its manifest")
    return records


def _same_file(before: os.stat_result, after: os.stat_result) -> bool:
    return os.path.samestat(before, after) and before.st_ctime_ns == after.st_ctime_ns


def _prior_highlights(home: Path, supplied: dict, required: set[Path],
                      mounts: dict[str, str]) -> list[PriorHighlight]:
    by_archive: dict[str, list[str]] = {}
    groups = set()
    for source, archive in supplied.items():
        group = _group(source)
        if group not in required or group in groups or not isinstance(archive, str) or not ARCHIVE_NAME.fullmatch(archive):
            raise ValueError("Expected one prior highlight from a published ZIP for each discard-only project")
        groups.add(group)
        by_archive.setdefault(archive, []).append(source)
    if groups != required:
        raise ValueError("Each run or project needs a reviewed highlight")
    if not supplied:
        return []

    root = home / "Archives" / "development"
    if not _local(str(root), mounts) or str(root) in mounts or str(root.parent) in mounts:
        raise ValueError("Prior highlights require local archives")
    proofs = []
    with directory_fd(str(root)) as directory:
        info = os.fstat(directory)
        if info.st_uid != os.geteuid() or info.st_mode & 0o077:
            raise ValueError("Expected a private archive directory")
        for archive, sources in sorted(by_archive.items()):
            if str(root / archive) in mounts:
                raise ValueError("Refusing a mounted prior archive")
            fd = os.open(archive, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK, dir_fd=directory)
            with os.fdopen(fd, "rb") as stream:
                info = os.fstat(fd)
                if (not stat.S_ISREG(info.st_mode) or info.st_uid != os.geteuid()
                        or info.st_mode & 0o077 or info.st_nlink != 1):
                    raise ValueError("Expected an account-private prior archive")
                with zipfile.ZipFile(stream) as bundle:
                    records = _zip_index(bundle)
                    for source in sorted(sources):
                        record = records.get(source, {})
                        if record.get("action") != "highlight" or os.path.lexists(home / source):
                            raise ValueError("Prior highlight missing or its original still exists")
                        member = f"highlight/{source}"
                        digest = record.get("sha256")
                        if (not isinstance(digest, str) or not re.fullmatch(r"[a-f0-9]{64}", digest)
                                or bundle.getinfo(member).file_size != record.get("bytes")):
                            raise ValueError("Invalid prior highlight metadata")
                        with bundle.open(member) as content:
                            if _digest(content) != digest:
                                raise ValueError("Prior highlight checksum mismatch")
                        proofs.append(PriorHighlight(source, archive, digest, info))
                if not _same_file(info, os.stat(archive, dir_fd=directory, follow_symlinks=False)):
                    raise ValueError("Prior archive changed during verification")
    return proofs


def _inspect(home: Path, plan: dict) -> tuple[list[Item], str, list[PriorHighlight]]:
    files = plan.get("files")
    supplied = plan.get("prior_highlights", {})
    routine = plan.get("routine_captures", {})
    if (set(plan) - {"notes", "files", "prior_highlights", "routine_captures"}
            or not isinstance(files, dict) or not 1 <= len(files) <= 25000
            or not isinstance(supplied, dict) or len(supplied) > len(files)
            or not isinstance(routine, dict) or len(routine) > len(files)
            or not isinstance(plan.get("notes"), str) or not plan["notes"].strip()):
        raise ValueError("Expected progress notes and 1 to 25000 reviewed files")
    if any(not isinstance(record, dict) or set(record) != {"producer", "reason"}
           or any(not isinstance(value, str) or not value.strip() or len(value) > 300
                  for value in record.values())
           for record in routine.values()):
        raise ValueError("Expected a reviewed producer and reason for each routine capture project")
    mounts = _mounts()
    cutoff = time.time() - AGE
    groups: set[Path] = set()
    highlights: set[Path] = set()
    retained_groups: set[Path] = set()
    routine_groups: set[Path] = set()
    repositories: set[Path] = set()
    items = []
    identities = []
    for name, action in sorted(files.items()):
        group = _group(name)
        path = home / name
        if action not in ("highlight", "archive", "discard"):
            raise ValueError("Unknown disposition")
        if action == "discard" and path.suffix.lower() not in MEDIA | {".bin", ".rgba"}:
            raise ValueError("Reports must be archived")
        if group.as_posix() in routine:
            if group.parts[0] != "repos" or action != "discard" or path.suffix.lower() not in MEDIA:
                raise ValueError("Routine capture batches must contain only dated project media discards")
            routine_groups.add(group)
        if action == "highlight":
            highlights.add(group)
        if action != "discard":
            retained_groups.add(group)
        groups.add(group)
        if group.parts[0] == "repos":
            repositories.add(home / group.parts[0] / group.parts[1])
        if not _local(str(path), mounts) or any(str(p) in mounts for p in (path, *path.parents) if p.is_relative_to(home) and p != home):
            raise ValueError("Refusing mounted evidence")
        with directory_fd(str(path.parent)) as parent:
            info = os.stat(path.name, dir_fd=parent, follow_symlinks=False)
        texture = TEXTURE.search(name)
        if texture and (action != "discard" or info.st_size != int(texture[1]) ** 2 * 4 + 36):
            raise ValueError("Expected a disposable generated texture cache entry")
        if (not stat.S_ISREG(info.st_mode) or info.st_uid != os.geteuid() or info.st_nlink != 1
                or info.st_mtime >= cutoff):
            raise ValueError("Evidence is recent, linked or not owned by this account")
        items.append(Item(name, action, info))
        identities.append((name, info.st_dev, info.st_ino, info.st_size, info.st_mtime_ns, info.st_ctime_ns))
    if {group.as_posix() for group in routine_groups} != set(routine):
        raise ValueError("Routine capture declarations must match selected projects")
    required = groups - highlights - routine_groups
    if required & retained_groups or any(group.parts[0] != "repos" for group in required):
        raise ValueError("Each run or project needs a reviewed highlight")
    proofs = _prior_highlights(home, supplied, required, mounts)
    for repo in repositories:
        result = subprocess.run(["/usr/bin/git", "-c", "core.fsmonitor=false", "-C", str(repo),
                                 "ls-files", "--", "local-artifacts/projects"],
                                capture_output=True, check=True, timeout=30)
        if result.stdout or result.stderr:
            raise ValueError("Cannot establish untracked project output")
    selected = {home / item.name for item in items}
    for group in groups:
        boundary = home / group.parts[0] / group.parts[1] if group.parts[0] == "repos" else home
        if any(os.path.lexists(p / ".git") for p in (home / group).parents if p != boundary and p.is_relative_to(boundary)):
            raise ValueError("Nested checkout in evidence")
        _check_group(home / group, selected, mounts, cutoff, desktop=group.parts[0] == "Pictures")
    inputs = [plan, identities]
    if proofs:
        inputs.append([(p.name, p.archive, p.sha256, p.info.st_dev, p.info.st_ino,
                        p.info.st_size, p.info.st_mtime_ns, p.info.st_ctime_ns) for p in proofs])
    token = hashlib.sha256(json.dumps(inputs, sort_keys=True).encode()).hexdigest()
    return items, token, proofs


def _digest(stream, output=None) -> str:
    digest = hashlib.sha256()
    while block := stream.read(1024 * 1024):
        digest.update(block)
        if output is not None:
            output.write(block)
    return digest.hexdigest()


def _write(home: Path, items: list[Item], notes: str, temporary: BinaryIO,
           proofs: list[PriorHighlight], routine: dict) -> None:
    records = {}
    by_group = {_group(proof.name): proof for proof in proofs}
    with zipfile.ZipFile(temporary, "w", compression=zipfile.ZIP_DEFLATED, compresslevel=3) as bundle:
        for item in items:
            path = home / item.name
            record = {"action": item.action, "bytes": item.info.st_size, "mtime_ns": item.info.st_mtime_ns}
            records[item.name] = record
            if item.action == "discard":
                group = _group(item.name)
                if proof := by_group.get(group):
                    record["prior_highlight"] = {"archive": proof.archive, "path": proof.name,
                                                 "sha256": proof.sha256}
                if review := routine.get(group.as_posix()):
                    record["routine_capture"] = review
                continue
            with directory_fd(str(path.parent)) as parent:
                fd = os.open(path.name, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK, dir_fd=parent)
                with os.fdopen(fd, "rb") as source:
                    if not os.path.samestat(item.info, os.fstat(fd)):
                        raise ValueError("Replaced source")
                    with bundle.open(f"{item.action}/{item.name}", "w", force_zip64=True) as out:
                        record["sha256"] = _digest(source, out)
        bundle.writestr("README.md", notes)
        bundle.writestr("manifest.json", json.dumps(records, sort_keys=True))
    with zipfile.ZipFile(temporary) as bundle:
        if json.loads(bundle.read("manifest.json")) != records or bundle.read("README.md").decode() != notes:
            raise ValueError("Archive index mismatch")
        for name, record in records.items():
            if "sha256" in record:
                with bundle.open(f"{record['action']}/{name}") as source:
                    if _digest(source) != record["sha256"]:
                        raise ValueError("Archived content mismatch")


def maintain(home: Path, plan: dict, *, apply: str | None = None) -> dict:
    items, token, proofs = _inspect(home, plan)
    total = sum(i.info.st_size for i in items)
    retained = sum(i.info.st_size for i in items if i.action != "discard")
    result = {"preview": token, "files": len(items), "source_bytes": total,
              "archive_input_bytes": retained, "discard_files": sum(i.action == "discard" for i in items),
              "discard_bytes": total - retained,
              "source_allocated_bytes": sum(i.info.st_blocks * 512 for i in items),
              "discard_allocated_bytes": sum(i.info.st_blocks * 512 for i in items if i.action == "discard")}
    if apply is None:
        return result
    if apply != token:
        raise ValueError("Plan or evidence changed since preview")
    root = home / "Archives" / "development"
    mounts = _mounts()
    if not _local(str(root), mounts) or str(root) in mounts or str(root.parent) in mounts:
        raise ValueError("Archive requires local storage")
    with directory_fd(str(root), create=True, mode=0o700) as directory:
        info = os.fstat(directory)
        if info.st_uid != os.geteuid() or info.st_mode & 0o077:
            raise ValueError("Expected a private archive directory")
        fcntl.flock(directory, fcntl.LOCK_EX | fcntl.LOCK_NB)
        if shutil.disk_usage(root).free < retained + 2 * 1024**3:
            raise ValueError("Insufficient space for verification and 2 GiB reserve")
        final = root / f"{date.today()}-{token[:16]}.zip"
        with tempfile.TemporaryDirectory(dir=root) as stage:
            temporary = Path(stage) / "evidence.zip"
            # Keep the verified inode open through publication. A replacement
            # at the temporary pathname must never authorize removal.
            with temporary.open("x+b") as stream:
                os.fchmod(stream.fileno(), 0o600)
                _write(home, items, plan["notes"], stream, proofs, plan.get("routine_captures", {}))
                stream.flush()
                os.fsync(stream.fileno())
                verified = os.fstat(stream.fileno())
                if _inspect(home, plan)[1] != token:
                    raise ValueError("Sources changed during archiving")
                current = temporary.lstat()
                if not os.path.samestat(verified, current) or current.st_ctime_ns != verified.st_ctime_ns:
                    raise ValueError("Verified archive changed before publication")
                os.link(temporary, final, follow_symlinks=False)
                temporary.unlink()
                os.fsync(directory)
                published = final.lstat()
                if not os.path.samestat(verified, published) or published.st_mtime_ns != verified.st_mtime_ns:
                    raise ValueError("Published archive no longer matches verification")
        prior_by_group = {_group(proof.name): proof for proof in proofs}
        for item in items:
            path = home / item.name
            proof = prior_by_group.get(_group(item.name)) if prior_by_group else None

            def changed() -> bool:
                try:
                    return (not _same_file(published, final.lstat())
                            or not _same_file(item.info, path.lstat())
                            or bool(proof and not _same_file(proof.info, os.stat(
                                proof.archive, dir_fd=directory, follow_symlinks=False))))
                except FileNotFoundError:
                    return True

            if not remove_checked_path(str(path), item.info, uid=os.geteuid(), in_use=changed):
                raise ValueError(f"Cleanup interrupted. Verified archive retained at {final}")
    return {**result, "archive": str(final), "archive_bytes": published.st_size,
            "archive_allocated_bytes": published.st_blocks * 512}


def _unique(pairs: list[tuple]) -> dict:
    mapping = dict(pairs)
    if len(mapping) != len(pairs):
        raise ValueError("Duplicate plan keys")
    return mapping


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("plan", type=Path)
    parser.add_argument("--apply", metavar="PREVIEW_SHA256")
    args = parser.parse_args()
    try:
        if os.geteuid() == 0 or os.geteuid() != os.getuid():
            raise ValueError("Run as the desktop user")
        validate_filesystem_path(str(args.plan), must_exist=True)
        if not stat.S_ISREG(args.plan.lstat().st_mode) or args.plan.stat().st_size > 16 * 1024**2:
            raise ValueError("Expected a regular plan up to 16 MiB")
        plan = json.loads(args.plan.read_bytes(), object_pairs_hook=_unique)
        if not isinstance(plan, dict):
            raise ValueError("Expected a JSON object")
        print(json.dumps(maintain(Path.home(), plan, apply=args.apply)))
    except (OSError, ValueError, subprocess.SubprocessError, zipfile.BadZipFile) as exc:
        parser.error(str(exc))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
