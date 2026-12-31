"""Check how a deployed site is cached, compressed and answered at its public address."""

from __future__ import annotations

import argparse
from dataclasses import dataclass, field
import hashlib
import http.client
import re
import secrets
import socket
import ssl
import time
from urllib.parse import quote, urljoin, urlsplit
import zlib

from lib.nginx_validation import immutable_asset
from lib.tool_results import exception_issue, exit_status, failure, from_report, write_result
from lib.validation import validate_network_port, validate_no_control_characters
from lib.validators import validate_host
from lib.web_resources import PageFiles, css_files, godot_files

MAX_PAGES = 20
MAX_ASSETS = 200
_MAX_TEXT = 4 * 1024 * 1024
_MAX_BODY = 64 * 1024 * 1024
_TEXT = re.compile(r"text/|(?:application|image)/(?:\S+\+)?(?:javascript|json|xml)\b")
_HEX_DIGEST = re.compile(r"[.-](?=[a-f]*\d)(?=\d*[a-f])[0-9a-f]{8,64}(?:\.chunk)?\.\w+$", re.IGNORECASE | re.ASCII)
# esbuild writes eight capitals and digits. Vite's base64 mixes cases, unlike a
# capitalized word or a date.
_SHORT_DIGEST = re.compile(r"[.-](?:(?=[A-Z]*\d)(?=\d*[A-Z])[A-Z\d]{8}|(?=[\w-]*[a-z])[\w-](?=[\w-]*[A-Z])[\w-]{7})\.\w+$", re.ASCII)
# A content hash as a query value, such as style.css?v=3f2a9c1b, also gives changed files a new address.
_QUERY_DIGEST = re.compile(r"(?:^|[&=])(?=[a-f]*\d)(?=\d*[a-f])[0-9a-f]{8,64}(?:&|$)", re.IGNORECASE | re.ASCII)
_JS = re.compile(r"(?:(?:text|application)/(?:x-)?(?:java|ecma)script|text/(?:javascript1\.[0-5]|jscript|livescript))")
_HOUR = 3600
_MONTH = 30 * 24 * _HOUR

# Severity, what was seen and what to do, in the order they are reported.
_ISSUES = {
    "page_unavailable": ("error", "Page did not return HTML with status 200", "Check the address, the route and the active release."),
    "page_mismatch": ("error", "The first page differs from the expected build", "Check the active release, cached HTML and edge transformations."),
    "asset_unavailable": ("error", "Page refers to a file that did not return status 200", "Rebuild and redeploy the site, then check the file's path and case."),
    "module_type": ("error", "Module did not return JavaScript", "Serve module scripts with a JavaScript MIME type."),
    "stylesheet_type": ("error", "Stylesheet did not return CSS", "Serve stylesheets with Content-Type text/css."),
    "asset_served_as_html": ("error", "Page refers to an asset that returned HTML", "Check that the asset shipped and that its route does not fall back to a page."),
    "missing_file_served": ("error", "Missing script did not return 404", "Old browser tabs would receive this response as code. Redeploy to regenerate the routes."),
    "missing_file_kept": ("error", "Browsers keep the 404 for a missing script", "Remove the edge rule that caches it, or a later release may stay broken."),
    "page_kept": ("error", "Browsers may show an old page for over an hour after a release", "Send Cache-Control: no-cache for HTML. At Cloudflare set Browser Cache TTL to Respect Existing Headers."),
    "fixed_name_kept": ("warning", "Browsers keep a file whose name does not change with its contents", "Add a fingerprint to the name or send Cache-Control: no-cache."),
    "fingerprint_rechecked": ("warning", "Fingerprinted file is checked again on every visit", "Use a fingerprinted name under _immutable/ and redeploy with a current Basaltwater."),
    "edge_not_cached": ("warning", "Cloudflare did not keep a long-lived file", "Make the fingerprinted directory eligible for cache in a cache rule."),
    "uncompressed": ("warning", "Text file is served without compression", "Compress this content type at the origin or the edge."),
}


class SiteCheckError(RuntimeError):
    """The server sent something this check cannot read."""


@dataclass
class _Response:
    status: int
    headers: http.client.HTTPMessage
    text: str
    size: int
    sha256: str | None

    @property
    def content_type(self) -> str:
        return self.headers.get_content_type() if self.headers.get("Content-Type") else ""

    @property
    def lifetime(self) -> int:
        """Seconds a browser may reuse the response without asking."""
        directives = [item.strip().lower() for item in ",".join(self.headers.get_all("Cache-Control", [])).split(",")]
        if {"no-cache", "no-store"} & {item.partition("=")[0] for item in directives}:
            return 0
        ages = [item[8:].strip('"') for item in directives if item.startswith("max-age=")]
        return int(ages[0]) if ages and ages[0].isdecimal() else 0


class _UnixConnection(http.client.HTTPConnection):
    """Keep retries on the same private socket, with no DNS or TCP fallback."""

    def __init__(self, path: str) -> None:
        super().__init__("127.0.0.1")
        self.path = path

    def connect(self) -> None:
        self.sock = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        self.sock.settimeout(self.timeout)
        self.sock.connect(self.path)


class _Origin:
    """Reuse one direct connection, without a proxy, redirects or a request past the deadline."""

    def __init__(self, scheme: str, host: str, port: int | None, deadline: float, unix_socket: str | None) -> None:
        self.deadline = deadline
        if unix_socket is not None:
            self.connection = _UnixConnection(unix_socket)
        elif scheme == "https":
            self.connection = http.client.HTTPSConnection(host, port, context=ssl.create_default_context())
        else:
            self.connection = http.client.HTTPConnection(host, port)

    def _remaining(self) -> float:
        remaining = self.deadline - time.monotonic()
        if remaining <= 0:
            raise TimeoutError("The site check reached its time limit. Check fewer pages or raise --timeout.")
        return min(15, remaining)

    def get(self, target: str) -> _Response:
        try:
            return self._get(target)
        except Exception as exc:
            # Network errors do not say which request they belong to.
            exc.add_note(target)
            raise

    def _get(self, target: str) -> _Response:
        # A server may close an idle connection just as the next request leaves.
        for attempt in range(2):
            reused = self.connection.sock is not None
            try:
                self.connection.timeout = self._remaining()
                if self.connection.sock:
                    self.connection.sock.settimeout(self.connection.timeout)
                self.connection.request("GET", target, headers={
                    "Accept": "*/*", "Accept-Encoding": "gzip", "User-Agent": "basaltwater-site-check"})
                return self._read(self.connection.getresponse())
            except (http.client.RemoteDisconnected, ConnectionResetError, BrokenPipeError):
                self.connection.close()
                if attempt or not reused:
                    raise
            except BaseException:
                self.connection.close()
                raise
        raise AssertionError("unreachable")

    def _read(self, response: http.client.HTTPResponse) -> _Response:
        content_type = response.headers.get_content_type()
        encoding = response.headers.get("Content-Encoding", "identity").strip().lower()
        wanted = content_type in ("text/html", "text/css")
        if wanted and encoding not in ("identity", "gzip"):
            raise SiteCheckError("The server used a compression format that the request did not accept.")
        inflate = zlib.decompressobj(31) if encoding == "gzip" else None
        text, size = bytearray(), 0
        while chunk := response.read1(65536):
            size += len(chunk)
            if size > _MAX_BODY:
                raise SiteCheckError("A file is larger than the 64 MiB this check reads.")
            if wanted:
                text += inflate.decompress(chunk, _MAX_TEXT + 1 - len(text)) if inflate else chunk
                if len(text) > _MAX_TEXT:
                    raise SiteCheckError("A page or stylesheet is larger than the 4 MiB this check reads.")
            self._remaining()
        if response.length:
            raise SiteCheckError("The response ended before the advertised content length.")
        if wanted and inflate and (not inflate.eof or inflate.unused_data):
            raise SiteCheckError("Expected a complete, single gzip stream for the page or stylesheet.")
        digest = hashlib.sha256(text).hexdigest() if content_type == "text/html" else None
        return _Response(response.status, response.headers, text.decode("utf-8", "replace"), size, digest)


@dataclass
class _Site:
    origin: str
    connection: _Origin
    findings: dict[str, list[str]]
    seen: dict[str, _Response | None] = field(default_factory=dict)
    skipped: set[str] = field(default_factory=set)
    # Files that Cloudflare had not kept yet when first requested.
    unproven: list[str] = field(default_factory=list)
    probed: set[str] = field(default_factory=set)

    def note(self, issue: str, target: str) -> None:
        if target not in (found := self.findings.setdefault(issue, [])):
            found.append(target)

    def local(self, links: list[str], base: str) -> list[str]:
        targets = []
        for link in links:
            try:
                parsed = urlsplit(urljoin(base, link.strip()))
                local = _origin(parsed) == self.origin
            except ValueError:
                continue
            if local and link.strip() and not link.strip().startswith("#"):
                targets.append(_target(parsed))
        return list(dict.fromkeys(targets))

    def check_asset(self, target: str) -> _Response | None:
        if target in self.seen:
            return self.seen[target]
        if len(self.seen) >= MAX_ASSETS:
            self.skipped.add(target)
            return None
        self.seen[target] = None
        response = self.connection.get(target)
        if response.status != 200:
            self.note("asset_unavailable", target)
            return None
        if response.content_type in ("text/html", "application/xhtml+xml"):
            self.note("asset_served_as_html", target)
            return None
        self.seen[target] = response
        fingerprinted = _fingerprinted(target)
        if fingerprinted and response.lifetime < _MONTH:
            self.note("fingerprint_rechecked", target)
        elif not fingerprinted and response.lifetime > _HOUR and not _QUERY_DIGEST.search(target.partition("?")[2]):
            self.note("fixed_name_kept", target)
        elif fingerprinted and response.headers.get("CF-Cache-Status", "HIT").upper() != "HIT":
            self.unproven.append(target)
        _check_compression(self, target, response)
        return response


def _origin(parsed) -> str:
    """Ignore letter case and a default port, as a browser does."""
    host = parsed.hostname or ""
    host = f"[{host}]" if ":" in host else host
    default = {"http": 80, "https": 443}.get(parsed.scheme)
    return f"{parsed.scheme}://{host}" + (f":{parsed.port}" if parsed.port not in (None, default) else "")


def _target(parsed) -> str:
    # Keep existing escapes and encode what a browser would, such as spaces.
    path = quote(parsed.path or "/", safe="/%:@!$&'()*+,;=~-._")
    return path + (f"?{quote(parsed.query, safe='/%:@!$&()*+,;=~-._?')}" if parsed.query else "")


def _fingerprinted(target: str) -> bool:
    path = target.partition("?")[0]
    # Advisory checks also recognize likely bundler names outside immutable routes.
    return immutable_asset(path) or any(pattern.search(path) for pattern in (_HEX_DIGEST, _SHORT_DIGEST))


def _check_compression(site: _Site, target: str, response: _Response) -> None:
    if (response.size > 1400 and _TEXT.match(response.content_type)
            and response.headers.get("Content-Encoding", "identity").strip().lower() == "identity"):
        site.note("uncompressed", target)


def _parse_url(value: str) -> tuple[str, str, str, int | None]:
    validate_no_control_characters(value, "Site URL")
    parsed = urlsplit(value)
    host = parsed.hostname or ""
    if (parsed.username is not None or parsed.fragment or "\\" in value or not (validate_host(host) or host == "::1")
            or not (parsed.scheme == "https" or parsed.scheme == "http" and host in {"127.0.0.1", "localhost", "::1"})):
        raise ValueError("Use HTTPS or loopback HTTP page addresses without credentials or fragments.")
    if parsed.port is not None:
        validate_network_port(parsed.port)
    return _origin(parsed), _target(parsed), host, parsed.port


def check_site(urls: list[str], *, timeout: int = 60, require_complete: bool = False,
               expect_sha256: str | None = None, unix_socket: str | None = None) -> dict[str, object]:
    """Fetch pages and their own files as a visitor would and report delivery problems."""
    if type(timeout) is not int or not 1 <= timeout <= 300:
        raise ValueError("Use a time limit of 1 to 300 seconds.")
    if not 1 <= len(urls) <= MAX_PAGES:
        raise ValueError(f"Check 1 to {MAX_PAGES} pages at a time.")
    if expect_sha256 is not None and not re.fullmatch("[0-9a-fA-F]{64}", expect_sha256):
        raise ValueError("Use a 64-digit hexadecimal SHA-256 for the first page.")
    pages = [_parse_url(url) for url in urls]
    if unix_socket is not None and any(origin != "http://127.0.0.1" for origin, *_ in pages):
        raise ValueError("Rehearsal pages must use the local origin.")
    deadline = time.monotonic() + timeout
    sites: dict[str, _Site] = {}
    findings: dict[str, list[str]] = {}
    reports = []
    try:
        for index, (origin, target, host, port) in enumerate(pages):
            if origin not in sites:
                sites[origin] = _Site(origin, _Origin(urlsplit(origin).scheme, host, port, deadline, unix_socket), {})
            site = sites[origin]
            response = site.connection.get(target)
            report = {"url": origin + target, "status": response.status, "assets": 0, "rechecked": 0}
            reports.append(report)
            if 300 <= response.status < 400 and response.headers.get("Location"):
                report["redirect"] = response.headers["Location"]
            if response.status != 200 or response.content_type != "text/html":
                site.note("page_unavailable", target)
                continue
            report["sha256"] = response.sha256
            if index == 0 and expect_sha256 is not None and response.sha256 != expect_sha256.lower():
                site.note("page_mismatch", target)
            if response.lifetime > _HOUR:
                site.note("page_kept", target)
            _check_compression(site, target, response)
            files = PageFiles(response.text)
            base = urljoin(origin + target, files.base or "")
            targets: dict[str, set[str]] = {}
            queue = []

            def discover(references, source):
                for link, kind in references:
                    for path in site.local([link], source):
                        if path not in targets:
                            targets[path] = set()
                            queue.append(path)
                        targets[path].add(kind)

            discover(files.links, base)
            for name, size in godot_files(response.text):
                if size <= _MAX_BODY:
                    discover([(name, "asset")], base)
                else:
                    site.skipped.update(site.local([name], base))
            for asset in queue:
                loaded = site.check_asset(asset)
                if loaded and loaded.content_type == "text/css":
                    discover(css_files(loaded.text), origin + asset)
            # Check all uses, even when an earlier preload already fetched the URL.
            for asset, kinds in targets.items():
                loaded = site.seen.get(asset)
                if not loaded:
                    continue
                if "module" in kinds and not _JS.fullmatch(loaded.content_type):
                    site.note("module_type", asset)
                if "stylesheet" in kinds and loaded.content_type != "text/css":
                    site.note("stylesheet_type", asset)
            checked = [site.seen[asset] for asset in targets if asset in site.seen]
            report.update(assets=len(checked), rechecked=sum(item is not None and not item.lifetime for item in checked))
            # Applications sharing an origin can have different fallback rules.
            directory = urljoin(origin + target, ".")
            for prefix in dict.fromkeys(site.local([directory, urljoin(base, ".")], directory)):
                if prefix in site.probed:
                    continue
                site.probed.add(prefix)
                # A fresh name shows what an old tab gets for code that a release removed.
                missing = prefix + f"_immutable/check-{secrets.token_hex(8)}.js"
                answer = site.connection.get(missing)
                if answer.status != 404:
                    site.note("missing_file_served", missing)
                elif answer.lifetime > _HOUR:
                    site.note("missing_file_kept", missing)
        for site in sites.values():
            # Cloudflare stores a file while answering the first request for it.
            for target in site.unproven:
                if site.connection.get(target).headers.get("CF-Cache-Status", "").upper() != "HIT":
                    site.note("edge_not_cached", target)
    finally:
        for site in sites.values():
            site.connection.connection.close()
    for origin, site in sites.items():
        for issue, targets in site.findings.items():
            findings.setdefault(issue, []).extend(origin + target for target in targets)
    listed = [{"issue": issue, "severity": severity, "summary": summary, "remediation": remediation,
               "count": len(findings[issue]), "urls": findings[issue][:20]}
              for issue, (severity, summary, remediation) in _ISSUES.items() if issue in findings]
    errors = [item for item in listed if item["severity"] == "error"]
    skipped = sum(len(site.skipped) for site in sites.values())
    return from_report({"pages": reports, "findings": listed, "assets_skipped": skipped, "coverage_complete": not skipped},
                       ok=not errors and not (require_complete and skipped),
                       issue=errors[0]["issue"] if errors else "incomplete_coverage",
                       error=errors[0]["summary"] + "." if errors else "Check fewer pages to cover skipped assets.")


def add_site_check_arguments(parser: argparse.ArgumentParser) -> None:
    parser.add_argument("urls", nargs="+", metavar="URL", help=f"Page to check over HTTPS or loopback HTTP (up to {MAX_PAGES})")
    parser.add_argument("--timeout", type=int, default=60, help="Total time in seconds (1–300, default 60)")
    parser.add_argument("--expect-sha256", metavar="HEX", help="Require this SHA-256 of the first page's uncompressed HTML")
    parser.add_argument("--require-complete", action="store_true", help="Fail if the asset limit skips files")
    parser.add_argument("--json", action="store_true", help="Write one JSON result instead of a text report")


def run_site_check_command(args: argparse.Namespace) -> int:
    try:
        result = check_site(args.urls, timeout=args.timeout, require_complete=args.require_complete,
                            expect_sha256=args.expect_sha256)
    except (OSError, ValueError, SiteCheckError, http.client.HTTPException, zlib.error) as exc:
        request = f" ({exc.__notes__[0]})" if getattr(exc, "__notes__", None) else ""
        result = failure(exception_issue(exc), (str(exc) or type(exc).__name__) + request)
    if args.json:
        return write_result(result)
    print_site_report(result)
    return exit_status(result)


def print_site_report(result: dict, *, show_digests: bool = True) -> None:
    for page in result.get("pages", []):
        details = (f"redirects to {page['redirect']}" if "redirect" in page else
                   f"{page['assets']} files, {page['rechecked']} checked again on each visit")
        print(f"{page['url']}: status {page['status']}, {details}")
        if show_digests and "sha256" in page:
            print(f"  HTML SHA-256 {page['sha256']}")
    for item in result.get("findings", []):
        print(f"\n{item['severity'].capitalize()}: {item['summary']} ({item['count']})")
        for url in item["urls"][:5]:
            print(f"  {url}")
        if item["count"] > 5:
            print(f"  and {item['count'] - 5} more")
        print(f"  {item['remediation']}")
    if result.get("assets_skipped"):
        print(f"\n{result['assets_skipped']} files were not checked. Check fewer pages at a time.")
    errors = [item for item in result.get("findings", []) if item["severity"] == "error"]
    if "pages" not in result:
        print(f"Error: {result['error']}")
    elif errors:
        # Live checks report the last line, so it names the problem and its address.
        others = sum(item["count"] for item in errors) - 1
        print(f"\nFailed: {errors[0]['summary']}: {errors[0]['urls'][0]}" + (f" and {others} more" if others else ""))
    elif not result["findings"] and result["coverage_complete"]:
        print("\nNo delivery problems found.")
