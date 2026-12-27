"""Check a static build's local dependencies without serving it or running a build."""

from __future__ import annotations

from dataclasses import dataclass
import hashlib
import os
from pathlib import Path
import posixpath
import stat
from urllib.parse import quote, unquote, urljoin, urlsplit

from lib.nginx_validation import immutable_asset, validate_nginx_path
from lib.setup_directories import directory_fd
from lib.tool_results import exception_issue, exit_status, failure, from_report, write_result
from lib.validation import validate_filesystem_path, validate_no_control_characters
from lib.web_resources import PageFiles, css_files


_MAX_TEXT = 4 * 1024 * 1024
_MAX_TOTAL = 32 * 1024 * 1024
_MAX_ENTRIES = 10000
_MAX_HASH_BYTES = 512 * 1024 * 1024


@dataclass(frozen=True)
class StaticOutput:
    root: Path
    directory: str
    mount: str
    spa: bool
    snapshot: Path | None = None


@dataclass
class _Inventory:
    sizes: dict[str, int]
    documents: dict[str, str]
    skipped: list[str]
    immutable: dict[str, str]
    entries: dict[str, str]


def _inventory(site: StaticOutput, *, compare: bool, previous: bool = False) -> _Inventory:
    """Open only existing entries below a pinned directory, never a path from HTML."""
    if not hasattr(os, "O_NOFOLLOW") or os.scandir not in os.supports_fd:
        raise ValueError("Static output inspection requires directory descriptor support.")
    result = _Inventory({}, {}, [], {}, {})
    entries = total = hashed = 0

    def scan(directory, prefix, depth):
        nonlocal entries, total, hashed
        if depth > 32:
            raise ValueError("Static output exceeds 32 directory levels.")
        with os.scandir(directory) as children:
            for child in children:
                entries += 1
                if entries > _MAX_ENTRIES:
                    raise ValueError("Static output exceeds 10,000 entries.")
                name = prefix + child.name
                validate_filesystem_path(name)
                info = child.stat(follow_symlinks=False)
                if stat.S_ISDIR(info.st_mode):
                    fd = os.open(child.name, os.O_RDONLY | os.O_NOFOLLOW | os.O_DIRECTORY, dir_fd=directory)
                    try:
                        scan(fd, name + "/", depth + 1)
                    finally:
                        os.close(fd)
                    continue
                if not stat.S_ISREG(info.st_mode) or info.st_nlink != 1:
                    raise ValueError(f"Remove links or special files from the build: {name}")
                result.sizes[name] = info.st_size
                document = not previous and name.lower().endswith((".html", ".htm", ".css"))
                if document and info.st_size > min(_MAX_TEXT, _MAX_TOTAL - total):
                    result.skipped.append(name)
                    document = False
                fingerprint = compare and immutable_asset(site.mount + name)
                if not document and not fingerprint:
                    continue
                if fingerprint:
                    hashed += info.st_size
                    if hashed > _MAX_HASH_BYTES:
                        raise ValueError("Immutable files exceed the 512 MiB comparison limit per build.")
                fd = os.open(child.name, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK, dir_fd=directory)
                with os.fdopen(fd, "rb") as stream:
                    current = os.fstat(fd)
                    if not os.path.samestat(info, current) or current.st_nlink != 1 or current.st_ctime_ns != info.st_ctime_ns:
                        raise ValueError("Static output changed during inspection.")
                    if document:
                        data = stream.read(info.st_size + 1)
                        total += len(data)
                        result.documents[name] = data.decode("utf-8-sig", "replace")
                        if name in ("index.html", "index.htm"):
                            result.entries[name] = hashlib.sha256(data).hexdigest()
                        if fingerprint:
                            result.immutable[name] = hashlib.sha256(data).hexdigest()
                    else:
                        digest = hashlib.sha256()
                        remaining = info.st_size
                        while remaining and (chunk := stream.read(min(remaining, 1024 * 1024))):
                            digest.update(chunk)
                            remaining -= len(chunk)
                        result.immutable[name] = digest.hexdigest()
                    if stream.tell() != info.st_size or os.fstat(fd).st_ctime_ns != info.st_ctime_ns:
                        raise ValueError("Static output changed during inspection.")

    with directory_fd(str(site.snapshot or site.root / site.directory)) as directory:
        scan(directory, "", 0)
    return result


def select_output(repository: str, *, component: str | None = None, output: str | None = None,
                  mount: str | None = None, spa: bool = False) -> StaticOutput:
    validate_filesystem_path(repository, must_exist=True)
    root = Path(repository).resolve(strict=True)
    if (component is None) == (output is None):
        raise ValueError("Select a static component or an output directory.")
    if component is not None:
        if spa:
            raise ValueError("Use --spa only with --output. Components declare their own fallback.")
        from lib.project_manifest import load_manifest

        manifest = load_manifest(str(root))
        site = next((c for c in manifest.components if c.name == component and c.type == "static"), None) if manifest else None
        if not site or not site.output:
            raise ValueError("Select a static component declared in basaltwater.json.")
        output = site.output
        spa = site.spa
        if mount is None:
            mount = site.path
    prefix = validate_nginx_path(mount if mount is not None else "/").rstrip("/") + "/"
    validate_filesystem_path(output)
    parts = Path(output).parts
    if os.path.isabs(output) or ".." in parts or len(parts) > 32:
        raise ValueError("Use a directory relative to the repository without '..'.")
    return StaticOutput(root, output, prefix, spa)


def validate_limits(max_total_bytes: int | None, max_file_bytes: int | None) -> None:
    if any(value is not None and (type(value) is not int or value < 0)
           for value in (max_total_bytes, max_file_bytes)):
        raise ValueError("Use nonnegative byte limits.")


def select_previous(site: StaticOutput, previous: str | None) -> StaticOutput | None:
    if previous is None:
        return None
    old = select_output(str(site.root), output=previous, mount=site.mount)
    before, after = Path(old.directory), Path(site.directory)
    if before.is_relative_to(after) or after.is_relative_to(before):
        raise ValueError("Select separate, non-overlapping directories for the two builds.")
    return old


def check_output(repository: str, *, component: str | None = None, output: str | None = None,
                 mount: str | None = None, require_complete: bool = False, spa: bool = False,
                 previous: str | None = None, max_total_bytes: int | None = None,
                 max_file_bytes: int | None = None) -> dict:
    validate_limits(max_total_bytes, max_file_bytes)
    site = select_output(repository, component=component, output=output, mount=mount, spa=spa)
    return inspect_output(site, previous=select_previous(site, previous), require_complete=require_complete,
                          max_total_bytes=max_total_bytes, max_file_bytes=max_file_bytes)


def inspect_output(site: StaticOutput, *, previous: StaticOutput | None, require_complete: bool,
                   max_total_bytes: int | None, max_file_bytes: int | None) -> dict:
    prefix, output = site.mount, site.directory
    inventory = _inventory(site, compare=previous is not None)
    files, documents, skipped = inventory.sizes, inventory.documents, inventory.skipped
    total_bytes = sum(files.values())
    folded = {name.casefold(): name for name in sorted(files)}
    findings = []
    errors = warnings = checked = 0

    def note(issue, source, path, hint, *, warning=False):
        nonlocal errors, warnings
        if warning:
            warnings += 1
        else:
            errors += 1
        if len(findings) < 50:
            findings.append({"issue": issue, "severity": "warning" if warning else "error",
                             "source": source, "path": path[:512], "remediation": hint[:512]})

    if site.spa and "index.html" not in files:
        note("missing_page", output, "index.html", "Include index.html at the root for SPA fallback.")
    elif not any(name.lower().endswith((".html", ".htm")) for name in files):
        note("missing_page", output, "index.html", "Build the site or select the directory containing HTML.")
    comparison = None
    if previous is not None:
        old = _inventory(previous, compare=True, previous=True)
        if not any(name.lower().endswith((".html", ".htm")) for name in old.sizes):
            raise ValueError("The previous output must contain HTML.")
        before, after = old.immutable, inventory.immutable
        kept = before.keys() & after.keys()
        changed = sorted(name for name in kept if before[name] != after[name])
        removed = sorted(before.keys() - after.keys())
        old_bytes = sum(old.sizes.values())
        comparison = {"output": previous.directory, "total_bytes": old_bytes,
                      "change_bytes": total_bytes - old_bytes, "immutable_checked": len(kept),
                      "immutable_changed": len(changed), "immutable_removed": len(removed),
                      "removed_examples": removed[:10]}
        for name in changed:
            note("immutable_changed", output, name, "Change the fingerprint and update all references to this file.")
    if max_total_bytes is not None and total_bytes > max_total_bytes:
        note("output_too_large", output, output, f"Build has {total_bytes} bytes. Limit is {max_total_bytes}.")
    if max_file_bytes is not None:
        for name in sorted(files):
            if files[name] > max_file_bytes:
                note("file_too_large", output, name, f"File has {files[name]} bytes. Limit is {max_file_bytes}.")
    for source, content in sorted(documents.items()):
        base = prefix + quote(source)
        if source.lower().endswith(".css"):
            references = css_files(content)
        else:
            page = PageFiles(content, include_embeds=True)
            base = urljoin(base, page.base or "")
            references = page.links
        for href, kind in dict.fromkeys(references):
            link = href.strip().replace("\\", "/")
            if not link or link.startswith("#"):
                continue
            parts = urlsplit(urljoin(base, link))
            if parts.scheme or parts.netloc:
                continue
            path = unquote(parts.path, errors="strict")
            validate_no_control_characters(path, "Asset path")
            normalized = posixpath.normpath(path)
            if normalized != prefix.rstrip("/") and not normalized.startswith(prefix):
                note("outside_mount", source, path, "Check the build base or verify the sibling route separately.", warning=True)
                continue
            checked += 1
            target = normalized[len(prefix):]
            if kind == "page":
                directory = target + "/" if target else ""
                if any(directory + name in files for name in ("index.html", "index.htm")):
                    continue
                if not path.endswith("/") and any(target + suffix in files for suffix in (".html", ".htm")):
                    continue
            if target not in files or path.endswith("/"):
                match = folded.get(target.casefold())
                if match and match != target:
                    note("wrong_case", source, target, f"Match the spelling of {match}.")
                else:
                    note("missing_asset", source, target, "Include the file or correct the reference.")
    entry = next((name for name in ("index.html", "index.htm") if name in files), None)
    summary = {"output": output, "mount": prefix, "files": len(files), "documents_checked": len(documents),
               "total_bytes": total_bytes, "entry": entry, "entry_sha256": inventory.entries.get(entry),
               "references_checked": checked, "coverage_complete": not skipped, "skipped": sorted(skipped)[:50],
               "skipped_count": len(skipped), "findings": findings, "errors": errors, "warnings": warnings,
               "output_truncated": (len(findings) < errors + warnings or len(skipped) > 50
                                    or bool(comparison and comparison["immutable_removed"] > 10))}
    if comparison is not None:
        summary["comparison"] = comparison
    return from_report(summary, ok=not errors and not (require_complete and skipped),
                       issue="invalid_output" if errors else "incomplete_coverage",
                       error="Resolve the listed build errors." if errors else "Reduce the size of skipped documents.")


def run_output_command(args) -> int:
    try:
        result = check_output(args.repository, component=args.component, output=args.output, mount=args.mount,
                              require_complete=args.require_complete, spa=args.spa, previous=args.previous,
                              max_total_bytes=args.max_total_bytes, max_file_bytes=args.max_file_bytes)
    except (ValueError, OSError) as exc:
        result = failure(exception_issue(exc), str(exc))
    if args.json:
        return write_result(result)
    print_output_report(result)
    return exit_status(result)


def print_output_report(result: dict) -> None:
    for finding in result.get("findings", []):
        print(f"{finding['severity']} in {finding['source']} ({finding['path']}) — {finding['remediation']}")
    if "files" in result:
        print(f"{result['files']} files, {result['total_bytes']} bytes, {result['errors']} errors, {result['warnings']} warnings, "
              f"{result['skipped_count']} skipped documents")
        if result["output_truncated"]:
            print("Showing a limited set of examples. Counts cover all findings.")
        if result["entry_sha256"]:
            print(f"{result['entry']} SHA-256 {result['entry_sha256']}")
        if old := result.get("comparison"):
            print(f"Change {old['change_bytes']:+} bytes, {old['immutable_checked']} immutable paths compared.")
            if old["immutable_removed"]:
                print(f"{old['immutable_removed']} immutable paths removed. Check an open tab across the upgrade.")
        for name in result["skipped"]:
            print(f"Skipped {name} due to the size limit.")
    if not result["ok"]:
        print(result["error"])
