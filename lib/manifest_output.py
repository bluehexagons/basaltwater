"""Check a static build's local dependencies without serving it or running a build."""

from __future__ import annotations

from dataclasses import dataclass
import os
from pathlib import Path
import posixpath
import stat
from urllib.parse import quote, unquote, urljoin, urlsplit

from lib.nginx_validation import validate_nginx_path
from lib.tool_results import exception_issue, exit_status, failure, from_report, write_result
from lib.validation import validate_filesystem_path, validate_no_control_characters
from lib.web_resources import PageFiles, css_files


_MAX_TEXT = 4 * 1024 * 1024
_MAX_TOTAL = 32 * 1024 * 1024
_MAX_ENTRIES = 10000


@dataclass(frozen=True)
class StaticOutput:
    root: Path
    directory: str
    mount: str
    spa: bool


def _inventory(root: Path, output: str):
    """Open only existing entries below a pinned directory, never a path from HTML."""
    parts = Path(output).parts
    if not hasattr(os, "O_NOFOLLOW") or os.scandir not in os.supports_fd:
        raise ValueError("Static output inspection requires directory descriptor support.")
    flags = os.O_RDONLY | os.O_NOFOLLOW | os.O_DIRECTORY
    files, documents, skipped = set(), {}, []
    entries = total = 0

    def scan(directory, prefix, depth):
        nonlocal entries, total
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
                    fd = os.open(child.name, flags, dir_fd=directory)
                    try:
                        scan(fd, name + "/", depth + 1)
                    finally:
                        os.close(fd)
                    continue
                if not stat.S_ISREG(info.st_mode) or info.st_nlink != 1:
                    raise ValueError(f"Remove links or special files from the build: {name}")
                files.add(name)
                if not name.lower().endswith((".html", ".htm", ".css")):
                    continue
                limit = min(_MAX_TEXT, _MAX_TOTAL - total)
                if info.st_size > limit:
                    skipped.append(name)
                    continue
                fd = os.open(child.name, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK, dir_fd=directory)
                with os.fdopen(fd, "rb") as stream:
                    current = os.fstat(fd)
                    if not os.path.samestat(info, current) or current.st_nlink != 1:
                        raise ValueError("Static output changed during inspection.")
                    data = stream.read(limit + 1)
                if len(data) > limit:
                    skipped.append(name)
                    continue
                total += len(data)
                documents[name] = data.decode("utf-8-sig", "replace")

    directory = os.open(root, flags)
    try:
        for part in parts:
            child_dir = os.open(part, flags, dir_fd=directory)
            os.close(directory)
            directory = child_dir
        scan(directory, "", 0)
    finally:
        os.close(directory)
    return files, documents, skipped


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


def check_output(repository: str, *, component: str | None = None, output: str | None = None,
                 mount: str | None = None, require_complete: bool = False, spa: bool = False) -> dict:
    site = select_output(repository, component=component, output=output, mount=mount, spa=spa)
    prefix, output = site.mount, site.directory
    files, documents, skipped = _inventory(site.root, output)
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
    summary = {"output": output, "mount": prefix, "files": len(files), "documents_checked": len(documents),
               "references_checked": checked, "coverage_complete": not skipped, "skipped": sorted(skipped)[:50],
               "skipped_count": len(skipped), "findings": findings, "errors": errors, "warnings": warnings}
    return from_report(summary, ok=not errors and not (require_complete and skipped),
                       issue="invalid_output" if errors else "incomplete_coverage",
                       error="Repair the listed build references." if errors else "Reduce the size of skipped documents.")


def run_output_command(args) -> int:
    try:
        result = check_output(args.repository, component=args.component, output=args.output, mount=args.mount,
                              require_complete=args.require_complete, spa=args.spa)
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
        print(f"{result['files']} files, {result['errors']} errors, {result['warnings']} warnings, "
              f"{result['skipped_count']} skipped documents")
        for name in result["skipped"]:
            print(f"Skipped {name} due to the size limit.")
    if not result["ok"]:
        print(result["error"])
