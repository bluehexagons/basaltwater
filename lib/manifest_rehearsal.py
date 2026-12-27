"""Rehearse a static release without executing project code or opening a network port."""

from __future__ import annotations

from contextlib import contextmanager
from dataclasses import replace
import http.client
import os
from pathlib import Path
import shutil
import socket
import subprocess
import sys
import tempfile
import time
import zlib

from lib.manifest_output import inspect_output, print_output_report, select_output, select_previous, validate_limits
from lib.manifest_site_check import MAX_PAGES, SiteCheckError, check_site, print_site_report
from lib.nginx_config import static_rehearsal_config
from lib.nginx_validation import validate_nginx_path
from lib.static_release import SnapshotLimits, snapshot_static_release
from lib.tool_results import exception_issue, exit_status, failure, success, write_result


_LIMITS = SnapshotLimits(entries=10000, depth=32, total_bytes=512 * 1024 * 1024)
_ORIGIN = "http://127.0.0.1"


@contextmanager
def _serve(root: Path, mount: str, spa: bool):
    # Do not search project or package-manager bin directories.
    nginx = shutil.which("nginx", path="/usr/sbin:/usr/bin:/sbin:/bin")
    if not nginx or not Path("/etc/nginx/mime.types").is_file():
        raise FileNotFoundError("Install Nginx and /etc/nginx/mime.types to rehearse a site.")
    config = root / "nginx.conf"
    config.write_text(static_rehearsal_config(str(root), mount, spa), encoding="utf-8")
    endpoint = str(root / "http.sock")
    with subprocess.Popen(
        [nginx, "-e", "stderr", "-p", str(root) + "/", "-c", str(config)],
        cwd=root, env={"PATH": os.defpath}, stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
    ) as server:
        try:
            deadline = time.monotonic() + 5
            while True:
                if server.poll() is not None:
                    raise SiteCheckError("Nginx could not start. Check the local installation and MIME table.")
                try:
                    with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as probe:
                        probe.settimeout(1)
                        probe.connect(endpoint)
                    break
                except (FileNotFoundError, ConnectionRefusedError):
                    if time.monotonic() >= deadline:
                        raise TimeoutError("Nginx did not open its private socket in time.") from None
                    time.sleep(.02)
            yield endpoint
        finally:
            if server.poll() is None:
                server.terminate()
                try:
                    server.wait(timeout=3)
                except subprocess.TimeoutExpired:
                    server.kill()


def rehearse(repository: str, *, component: str | None = None, output: str | None = None,
             mount: str | None = None, spa: bool = False, pages: tuple[str, ...] = (),
             previous: str | None = None, max_total_bytes: int | None = None, max_file_bytes: int | None = None) -> dict:
    """Check one bounded snapshot, then verify its entry and additional routes over HTTP."""
    stage = "selection"
    report = {}
    try:
        validate_limits(max_total_bytes, max_file_bytes)
        site = select_output(repository, component=component, output=output, mount=mount, spa=spa)
        old = select_previous(site, previous)
        if len(pages) >= MAX_PAGES:
            raise ValueError(f"Add at most {MAX_PAGES - 1} pages besides the mount.")
        paths = [site.mount]
        for path in pages:
            if not validate_nginx_path(path).startswith(site.mount):
                raise ValueError("Choose page paths within the selected mount.")
            if path not in paths:
                paths.append(path)
        report.update(output=site.directory, mount=site.mount, spa=site.spa)
        stage = "snapshot"
        if not sys.platform.startswith("linux") or not hasattr(os, "O_PATH"):
            return failure("unavailable", "Use Linux to rehearse static output.", stage=stage, **report)
        with tempfile.TemporaryDirectory(prefix="bw-site-", dir="/tmp") as directory:
            root = Path(directory).resolve()
            source = site.root / site.directory
            if root.is_relative_to(source):
                raise ValueError("Choose a build directory separate from temporary staging.")
            staged = root / "site"
            staged.mkdir()
            snapshot_static_release(str(source), str(staged), ["."], limits=_LIMITS)
            stage = "output"
            snapshot = replace(site, snapshot=staged)
            checked = inspect_output(snapshot, previous=old, require_complete=True,
                                     max_total_bytes=max_total_bytes, max_file_bytes=max_file_bytes)
            report["build"] = checked
            if not checked["ok"]:
                return failure(checked["issue"], checked["error"], stage=stage, **report)
            digest = checked["entry_sha256"]
            if digest is None:
                return failure("missing_page", "Include index.html or index.htm at the mount.", stage=stage, **report)
            report.update(entry=checked["entry"], entry_sha256=digest)
            stage = "nginx"
            with _serve(root, site.mount, site.spa) as endpoint:
                stage = "delivery"
                delivery = check_site([_ORIGIN + path for path in paths], unix_socket=endpoint,
                                      expect_sha256=digest, require_complete=True)
            # The synthetic HTTP origin is not a usable URL.
            for page in delivery["pages"]:
                page["url"] = page["url"].removeprefix(_ORIGIN)
            for finding in delivery["findings"]:
                finding["urls"] = [url.removeprefix(_ORIGIN) for url in finding["urls"]]
            report["delivery"] = delivery
            if not delivery["ok"]:
                return failure(delivery["issue"], delivery["error"], stage=stage, **report)
            return success(stage=stage, **report)
    except (OSError, ValueError, SiteCheckError, http.client.HTTPException, zlib.error) as exc:
        issue = "unavailable" if stage == "nginx" and isinstance(exc, FileNotFoundError) else exception_issue(exc)
        return failure(issue, str(exc) or type(exc).__name__, stage=stage, **report)


def run_rehearsal(args) -> int:
    result = rehearse(args.repository, component=args.component, output=args.output,
                      mount=args.mount, spa=args.spa, pages=args.page, previous=args.previous,
                      max_total_bytes=args.max_total_bytes, max_file_bytes=args.max_file_bytes)
    if args.json:
        return write_result(result)
    if "build" in result:
        print_output_report(result["build"])
    if "delivery" in result:
        print_site_report(result["delivery"], show_digests=False)
    elif not result["ok"] and result.get("build", {}).get("ok", True):
        print(f"{result['stage']}: {result['error']}")
    return exit_status(result)
