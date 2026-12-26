"""Preview or apply a reviewed, account-local development evidence plan."""

from __future__ import annotations

import argparse
from dataclasses import dataclass
from datetime import date, datetime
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

from lib.agent.storage_inventory import _local, _mounts
from lib.cleanup_paths import process_uses_path, remove_checked_path
from lib.setup_directories import directory_fd
from lib.validation import validate_filesystem_path


AGE = 14 * 86400
GENERATED_AGE = 7 * 86400
SETTLED_AGE = 48 * 3600
THREAD_CHECK_AGE = 5 * 60
MAX_FILES = 25_000
# Each discarded frame repeats the producer and optional thread proof.
MAX_MANIFEST_BYTES = 32 * 1024**2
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


def _check_group(root: Path, protected: set[Path], mounts: dict[str, str], cutoff: float,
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
                    if Path(os.path.abspath(directory / target)) in protected:
                        raise ValueError("Selected evidence is a link target")
                elif stat.S_ISDIR(info.st_mode):
                    if not desktop:
                        pending.append(path)
                elif not desktop and info.st_mtime > cutoff:
                    raise ValueError("Recent activity elsewhere in this run or project")


def _zip_index(bundle: zipfile.ZipFile) -> dict:
    names = bundle.namelist()
    if len(names) > MAX_FILES + 2 or len(set(names)) != len(names):
        raise ValueError("Unexpected prior archive members")
    if not {"README.md", "manifest.json"} <= set(names):
        raise ValueError("Missing prior archive README or manifest")
    if (bundle.getinfo("README.md").file_size > 16 * 1024**2
            or bundle.getinfo("manifest.json").file_size > MAX_MANIFEST_BYTES):
        raise ValueError("Oversized archive index. Split new batches into smaller plans.")
    if not bundle.read("README.md").decode().strip():
        raise ValueError("Missing prior archive progress notes")
    records = json.loads(bundle.read("manifest.json"), object_pairs_hook=_unique)
    if not isinstance(records, dict) or len(records) > MAX_FILES:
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


def _timestamp(value: object) -> float:
    if not isinstance(value, str) or not re.fullmatch(r"\d{4}-\d\d-\d\dT\d\d:\d\d:\d\d(?:\.\d{1,6})?Z", value):
        raise ValueError("Expected a UTC retention timestamp")
    return datetime.fromisoformat(value).timestamp()


def _description(value: object) -> bool:
    return isinstance(value, str) and bool(value.strip()) and len(value) <= 300


def _generated_cutoffs(generated: dict, checks: dict, now: float) -> dict[str, float]:
    cutoffs = {}
    checked_threads = set()
    for group, review in generated.items():
        required = {"producer", "reason", "last_activity_at"}
        if (not isinstance(review, dict) or not required <= set(review)
                or set(review) - required - {"settled_thread"}
                or not all(_description(review[field]) for field in ("producer", "reason"))):
            raise ValueError("Expected reviewed generated output provenance and last activity")
        last_activity = _timestamp(review["last_activity_at"])
        age = GENERATED_AGE
        if "settled_thread" in review:
            proof = review["settled_thread"]
            if (not isinstance(proof, dict)
                    or set(proof) != {"thread_id", "run_id", "settled_at", "evidence_item_id"}
                    or not all(_description(proof[key]) for key in ("thread_id", "run_id", "evidence_item_id"))):
                raise ValueError("Expected exact thread, run and ownership evidence")
            checked_threads.add(proof["thread_id"])
            observation = checks.get(proof["thread_id"])
            if (not isinstance(observation, dict) or set(observation) != {
                    "checked_at", "settled", "settled_at", "latest_run_id", "latest_run_status",
                    "active_run_id", "pending_work"}
                    or observation["settled"] is not True or observation["active_run_id"] is not None
                    or observation["pending_work"] is not False or observation["latest_run_status"] != "completed"
                    or observation["latest_run_id"] != proof["run_id"]
                    or observation["settled_at"] != proof["settled_at"]
                    or not now - THREAD_CHECK_AGE <= _timestamp(observation["checked_at"]) <= now):
                raise ValueError("Require a fresh matching T3 check of the settled thread and its work")
            last_activity = max(last_activity, _timestamp(proof["settled_at"]))
            age = SETTLED_AGE
        cutoff = now - age
        if last_activity > cutoff:
            raise ValueError("Recent recorded project activity or settlement")
        cutoffs[group] = cutoff
    if checked_threads != set(checks):
        raise ValueError("Thread checks must match the requested settled threads")
    return cutoffs


def _inspect(home: Path, plan: dict, checks: dict) -> tuple[list[Item], str, list[PriorHighlight], set[Path]]:
    files = plan.get("files")
    supplied = plan.get("prior_highlights", {})
    routine = plan.get("routine_captures", {})
    generated = plan.get("generated_retention", {})
    if (set(plan) - {"notes", "files", "prior_highlights", "routine_captures", "generated_retention"}
            or not isinstance(files, dict) or not 1 <= len(files) <= MAX_FILES
            or not isinstance(supplied, dict) or len(supplied) > len(files)
            or not isinstance(routine, dict) or len(routine) > len(files)
            or not isinstance(generated, dict) or len(generated) > len(files)
            or set(generated) & set(routine) or not isinstance(checks, dict)
            or not isinstance(plan.get("notes"), str) or not plan["notes"].strip()):
        raise ValueError("Expected progress notes and 1 to 25000 reviewed files")
    if any(not isinstance(record, dict) or set(record) != {"producer", "reason"}
           or not all(_description(value) for value in record.values())
           for record in routine.values()):
        raise ValueError("Expected a reviewed producer and reason for each routine capture project")
    mounts = _mounts()
    now = time.time()
    cutoffs = _generated_cutoffs(generated, checks, now)
    groups: set[Path] = set()
    protected: set[Path] = set()
    highlights: set[Path] = set()
    retained_groups: set[Path] = set()
    routine_groups: set[Path] = set()
    generated_groups: set[Path] = set()
    repositories: set[Path] = set()
    items = []
    identities = []
    for name, action in sorted(files.items()):
        group = _group(name)
        path = home / name
        group_name = group.as_posix()
        cutoff = cutoffs.get(group_name, now - AGE)
        if action not in ("highlight", "archive", "discard"):
            raise ValueError("Unknown disposition")
        if action == "discard" and path.suffix.lower() not in MEDIA | {".bin", ".rgba"}:
            raise ValueError("Reports must be archived")
        if group_name in routine:
            if group.parts[0] != "repos" or action != "discard" or path.suffix.lower() not in MEDIA:
                raise ValueError("Routine capture batches must contain only dated project media discards")
            routine_groups.add(group)
        if group_name in generated:
            if group.parts[0] != "repos" or action != "discard":
                raise ValueError("Shorter retention requires discard-only dated project output")
            generated_groups.add(group)
        if action == "highlight":
            highlights.add(group)
        if action != "discard":
            retained_groups.add(group)
        groups.add(group)
        protected.update(parent for parent in (path, *path.parents) if parent.is_relative_to(home / group))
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
                or info.st_mtime > cutoff):
            raise ValueError("Evidence is recent, linked or not owned by this account")
        items.append(Item(name, action, info))
        identities.append((name, info.st_dev, info.st_ino, info.st_size, info.st_mtime_ns, info.st_ctime_ns))
    if {group.as_posix() for group in routine_groups} != set(routine):
        raise ValueError("Routine capture declarations must match selected projects")
    if {group.as_posix() for group in generated_groups} != set(generated):
        raise ValueError("Generated retention declarations must match selected projects")
    required = groups - highlights - routine_groups - generated_groups
    if required & retained_groups or any(group.parts[0] != "repos" for group in required):
        raise ValueError("Each run or project needs a reviewed highlight")
    proofs = _prior_highlights(home, supplied, required, mounts)
    for repo in repositories:
        result = subprocess.run(["/usr/bin/git", "-c", "core.fsmonitor=false", "-C", str(repo),
                                 "ls-files", "--", "local-artifacts/projects"],
                                capture_output=True, check=True, timeout=30)
        if result.stdout or result.stderr:
            raise ValueError("Cannot establish untracked project output")
    for group in groups:
        boundary = home / group.parts[0] / group.parts[1] if group.parts[0] == "repos" else home
        if any(os.path.lexists(p / ".git") for p in (home / group).parents if p != boundary and p.is_relative_to(boundary)):
            raise ValueError("Nested checkout in evidence")
        _check_group(home / group, protected, mounts, cutoffs.get(group.as_posix(), now - AGE),
                     desktop=group.parts[0] == "Pictures")
    inputs = [plan, identities]
    if proofs:
        inputs.append([(p.name, p.archive, p.sha256, p.info.st_dev, p.info.st_ino,
                        p.info.st_size, p.info.st_mtime_ns, p.info.st_ctime_ns) for p in proofs])
    token = hashlib.sha256(json.dumps(inputs, sort_keys=True).encode()).hexdigest()
    return items, token, proofs, protected


def _digest(stream, output=None) -> str:
    digest = hashlib.sha256()
    while block := stream.read(1024 * 1024):
        digest.update(block)
        if output is not None:
            output.write(block)
    return digest.hexdigest()


def _write(home: Path, items: list[Item], notes: str, temporary: BinaryIO,
           proofs: list[PriorHighlight], routine: dict, generated: dict) -> None:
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
                if review := generated.get(group.as_posix()):
                    record["generated_retention"] = review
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
        # Never publish a receipt the next run cannot reopen.
        if bundle.read("README.md").decode() != notes or _zip_index(bundle) != records:
            raise ValueError("Archive index mismatch")
        for name, record in records.items():
            if "sha256" in record:
                with bundle.open(f"{record['action']}/{name}") as source:
                    if _digest(source) != record["sha256"]:
                        raise ValueError("Archived content mismatch")


def maintain(home: Path, plan: dict, *, apply: str | None = None, thread_checks: dict | None = None) -> dict:
    checks = {} if thread_checks is None else thread_checks
    items, token, proofs, protected = _inspect(home, plan, checks)
    generated = plan.get("generated_retention", {})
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
                _write(home, items, plan["notes"], stream, proofs, plan.get("routine_captures", {}),
                       generated)
                stream.flush()
                os.fsync(stream.fileno())
                verified = os.fstat(stream.fileno())
                if _inspect(home, plan, checks)[1] != token:
                    raise ValueError("Sources changed during archiving")
                if checks:
                    _generated_cutoffs(generated, checks, time.time())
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
        rechecked: set[Path] = set()
        for item in items:
            path = home / item.name
            group = _group(item.name) if prior_by_group or generated else None
            proof = prior_by_group.get(group)
            if group is not None and group.as_posix() in generated and group not in rechecked:
                try:
                    cutoff = _generated_cutoffs(generated, checks, time.time())[group.as_posix()]
                    _check_group(home / group, protected, _mounts(), cutoff, desktop=False)
                except (OSError, ValueError) as exc:
                    raise ValueError(f"{exc}. Verified archive retained at {final}") from exc
                rechecked.add(group)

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


def _read_input(path: Path, *, private: bool = False) -> dict:
    validate_filesystem_path(str(path), must_exist=True)
    with directory_fd(str(path.absolute().parent)) as parent:
        fd = os.open(path.name, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK, dir_fd=parent)
        with os.fdopen(fd, "rb") as stream:
            info = os.fstat(fd)
            if not stat.S_ISREG(info.st_mode) or info.st_size > 16 * 1024**2:
                raise ValueError("Expected a regular input up to 16 MiB")
            data = stream.read(16 * 1024**2 + 1)
    if len(data) > 16 * 1024**2:
        raise ValueError("Expected a regular input up to 16 MiB")
    mapping = json.loads(data, object_pairs_hook=_unique)
    if not isinstance(mapping, dict):
        raise ValueError("Expected a JSON object")
    if (private or "generated_retention" in mapping) and (
            info.st_uid != os.geteuid() or info.st_mode & 0o077 or info.st_nlink != 1):
        raise ValueError("Shorter retention requires account-private inputs")
    return mapping


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("plan", type=Path)
    parser.add_argument("--apply", metavar="PREVIEW_SHA256")
    parser.add_argument("--thread-checks", type=Path, help="fresh private T3 observations for settled batches")
    args = parser.parse_args()
    try:
        if os.geteuid() == 0 or os.geteuid() != os.getuid():
            raise ValueError("Run as the desktop user")
        plan = _read_input(args.plan)
        checks = _read_input(args.thread_checks, private=True) if args.thread_checks else None
        print(json.dumps(maintain(Path.home(), plan, apply=args.apply, thread_checks=checks)))
    except (OSError, ValueError, subprocess.SubprocessError, zipfile.BadZipFile) as exc:
        parser.error(str(exc))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
