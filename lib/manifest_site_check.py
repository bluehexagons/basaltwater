"""Check how a deployed site is cached, compressed and answered at its public address."""

from __future__ import annotations

import argparse
from dataclasses import dataclass, field
from html.parser import HTMLParser
import http.client
import re
import secrets
import ssl
import time
from urllib.parse import quote, urljoin, urlsplit
import zlib

from lib.tool_results import exception_issue, exit_status, failure, from_report, write_result
from lib.validation import validate_network_port, validate_no_control_characters
from lib.validators import validate_host

MAX_PAGES = 20
MAX_ASSETS = 200
_MAX_TEXT = 4 * 1024 * 1024
_MAX_BODY = 64 * 1024 * 1024
_LINKS = {"stylesheet", "preload", "modulepreload", "icon"}
_TEXT = re.compile(r"text/|(?:application|image)/(?:\S+\+)?(?:javascript|json|xml)\b")
# Consume comments and unrelated strings whole, including embedded SVGs.
_CSS_FILES = re.compile(r"""/\*.*?\*/|(?<![\w-])url\(\s*(?:"([^"]*)"|'([^']*)'|([^\s"')]+))\s*\)
    |@import\s+(?:"([^"]*)"|'([^']*)')|"(?:\\.|[^"\\])*"|'(?:\\.|[^'\\])*'""",
    re.IGNORECASE | re.DOTALL | re.VERBOSE)
# A URL token can contain commas (including a data URI). A trailing comma or a
# comma after the descriptor separates candidates.
_SRCSET_URL = re.compile(r"([^\t\n\f\r ,][^\t\n\f\r ]*)(?:(?<=,)|[^,]*(?:,|$))")
_FRAMEWORK_FILES = re.compile(r"/(?:_astro|_nuxt|_next/static|_app/immutable)/.")
_IMMUTABLE_NAME = re.compile(r"/_immutable/[^?]+[.-][a-z0-9_-]{8,64}\.(?:js|mjs|css|wasm|woff2?|png|jpe?g|gif|webp|avif|svg)$",
                             re.IGNORECASE | re.ASCII)
_HEX_DIGEST = re.compile(r"[.-](?=[a-f]*\d)(?=\d*[a-f])[0-9a-f]{8,64}(?:\.chunk)?\.\w+$", re.IGNORECASE | re.ASCII)
# esbuild writes eight capitals and digits. Vite's base64 mixes cases, unlike a
# capitalized word or a date.
_SHORT_DIGEST = re.compile(r"[.-](?:(?=[A-Z]*\d)(?=\d*[A-Z])[A-Z\d]{8}|(?=[\w-]*[a-z])[\w-](?=[\w-]*[A-Z])[\w-]{7})\.\w+$", re.ASCII)
_HOUR = 3600
_MONTH = 30 * 24 * _HOUR

# Severity, what was seen and what to do, in the order they are reported.
_ISSUES = {
    "page_unavailable": ("error", "Page did not return HTML with status 200", "Check the address, the route and the active release."),
    "asset_unavailable": ("error", "Page refers to a file that did not return status 200", "Rebuild and redeploy the site, then check the file's path and case."),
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


class _Origin:
    """Reuse one direct connection, without a proxy, redirects or a request past the deadline."""

    def __init__(self, scheme: str, host: str, port: int | None, deadline: float) -> None:
        self.deadline = deadline
        self.connection = (http.client.HTTPSConnection(host, port, context=ssl.create_default_context())
                           if scheme == "https" else http.client.HTTPConnection(host, port))

    def _remaining(self) -> float:
        remaining = self.deadline - time.monotonic()
        if remaining <= 0:
            raise TimeoutError("The site check reached its time limit. Check fewer pages or raise --timeout.")
        return min(15, remaining)

    def get(self, target: str) -> _Response:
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
        return _Response(response.status, response.headers, text.decode("utf-8", "replace"), size)


class _PageFiles(HTMLParser):
    """Collect the files that a page asks for, including every responsive image size."""

    def __init__(self) -> None:
        super().__init__()
        self.base = ""
        self.links: list[str] = []

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        values = {name: value for name, value in attrs if value}
        if tag == "base" and not self.base:
            self.base = values.get("href", "")
        elif tag == "link":
            relations = set(values.get("rel", "").lower().split())
            if _LINKS & relations and values.get("as", "").lower() not in ("fetch", "document"):
                self.links.append(values.get("href", ""))
        elif tag in ("script", "img"):
            self.links.append(values.get("src", ""))
        elif tag == "video":
            self.links.append(values.get("poster", ""))
        if tag in ("img", "source", "link"):
            srcset = values.get("srcset", values.get("imagesrcset", ""))
            self.links.extend(match[1].rstrip(",") for match in _SRCSET_URL.finditer(srcset))


@dataclass
class _Site:
    origin: str
    connection: _Origin
    findings: dict[str, list[str]]
    seen: dict[str, _Response | None] = field(default_factory=dict)
    skipped: set[str] = field(default_factory=set)
    # Files that Cloudflare had not kept yet when first requested.
    unproven: list[str] = field(default_factory=list)
    probed: bool = False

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
        elif not fingerprinted and response.lifetime > _HOUR:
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
    return any(pattern.search(path) for pattern in (_FRAMEWORK_FILES, _IMMUTABLE_NAME, _HEX_DIGEST, _SHORT_DIGEST))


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


def check_site(urls: list[str], *, timeout: int = 60) -> dict[str, object]:
    """Fetch pages and their own files as a visitor would and report delivery problems."""
    if type(timeout) is not int or not 1 <= timeout <= 300:
        raise ValueError("Use a time limit of 1 to 300 seconds.")
    if not 1 <= len(urls) <= MAX_PAGES:
        raise ValueError(f"Check 1 to {MAX_PAGES} pages at a time.")
    pages = [_parse_url(url) for url in urls]
    deadline = time.monotonic() + timeout
    sites: dict[str, _Site] = {}
    findings: dict[str, list[str]] = {}
    reports = []
    try:
        for origin, target, host, port in pages:
            if origin not in sites:
                sites[origin] = _Site(origin, _Origin(urlsplit(origin).scheme, host, port, deadline), {})
            site = sites[origin]
            response = site.connection.get(target)
            report = {"url": origin + target, "status": response.status, "assets": 0, "rechecked": 0}
            reports.append(report)
            if 300 <= response.status < 400 and response.headers.get("Location"):
                report["redirect"] = response.headers["Location"]
            if response.status != 200 or response.content_type != "text/html":
                site.note("page_unavailable", target)
                continue
            if response.lifetime > _HOUR:
                site.note("page_kept", target)
            _check_compression(site, target, response)
            files = _PageFiles()
            files.feed(response.text)
            base = urljoin(origin + target, files.base)
            targets = site.local(files.links, base)
            for asset in targets:
                loaded = site.check_asset(asset)
                if loaded and loaded.content_type == "text/css":
                    # Extending the list also checks nested imports and fonts.
                    links = ["".join(match) for match in _CSS_FILES.findall(loaded.text)]
                    targets.extend(item for item in site.local(links, origin + asset)
                                   if item not in targets)
            checked = [site.seen[asset] for asset in targets if asset in site.seen]
            report.update(assets=len(checked), rechecked=sum(item is not None and not item.lifetime for item in checked))
            if not site.probed:
                site.probed = True
                # A fresh name shows what an old tab gets for code that a release removed.
                missing = _target(urlsplit(urljoin(origin + target, f"_immutable/check-{secrets.token_hex(8)}.js")))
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
                       ok=not errors, issue=errors[0]["issue"] if errors else "", error=errors[0]["summary"] + "." if errors else "")


def add_site_check_arguments(parser: argparse.ArgumentParser) -> None:
    parser.add_argument("urls", nargs="+", metavar="URL", help=f"Page to check over HTTPS or loopback HTTP (up to {MAX_PAGES})")
    parser.add_argument("--timeout", type=int, default=60, help="Total time in seconds (1–300, default 60)")
    parser.add_argument("--json", action="store_true", help="Write one JSON result instead of a text report")


def run_site_check_command(args: argparse.Namespace) -> int:
    try:
        result = check_site(args.urls, timeout=args.timeout)
    except (OSError, ValueError, SiteCheckError, http.client.HTTPException, zlib.error) as exc:
        result = failure(exception_issue(exc), str(exc) or type(exc).__name__)
    if args.json:
        return write_result(result)
    for page in result.get("pages", []):
        details = (f"redirects to {page['redirect']}" if "redirect" in page else
                   f"{page['assets']} files, {page['rechecked']} checked again on each visit")
        print(f"{page['url']}: status {page['status']}, {details}")
    for item in result.get("findings", []):
        print(f"\n{item['severity'].capitalize()}: {item['summary']} ({item['count']})")
        for url in item["urls"][:5]:
            print(f"  {url}")
        if item["count"] > 5:
            print(f"  and {item['count'] - 5} more")
        print(f"  {item['remediation']}")
    if result.get("assets_skipped"):
        print(f"\n{result['assets_skipped']} files were not checked. Check fewer pages at a time.")
    if "pages" not in result:
        print(f"Error: {result['error']}")
    elif not result["findings"]:
        print("\nNo delivery problems found.")
    return exit_status(result)
