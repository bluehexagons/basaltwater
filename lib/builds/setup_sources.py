"""Prepare pinned HTTPS setup sources without running repository code."""

from __future__ import annotations

from contextlib import contextmanager, nullcontext
from copy import deepcopy
from dataclasses import dataclass
import hashlib
import os
import re
import shutil
import signal
import stat
import subprocess
import sys
import tempfile
import threading
import time
from typing import BinaryIO, Iterator, Mapping, Sequence
from urllib.parse import urlsplit

from lib.atomic_io import parse_json
from lib.builds.go import root_go_minimum
from lib.builds.source import (
    CommandRunner, DEFAULT_SOURCE_LIMITS, MAX_MANIFEST_BYTES, SourceLimits,
    create_source_snapshot_with_tags,
)
from lib.builds.commands import command_timeout
from lib.nginx_validation import validate_nginx_path
from lib.deploy_utils import parse_deploy_spec, parse_repository_source, public_udp_enabled
from lib.project_manifest import MANIFEST_FILENAME, Manifest, parse_manifest, resolve_public_udp
from lib.builds.manifest import required_tools
from lib.builds.source_credentials import controller_https_credentials
from lib.diagnostic_redaction import redact_diagnostic_text
from lib.github_api import (
    git_rejected, github_git_config, github_git_url, missing_github_credential,
    rejected_github_credential, resolve_github_credential,
)
from lib.setup_directories import directory_fd
from lib.setup_rules.deployments import validate_deploy_specs
from lib.validation import validate_filesystem_path
from lib.validators import validate_host


MAX_PLANS = 16
_POLL_SECONDS = 0.1
_MAX_ERROR_BYTES = 4096
_MAX_ERROR_TEXT = 400
_MAX_LISTED_REFS = 8
_REVISION = re.compile(rb"(?:[0-9a-f]{40}|[0-9a-f]{64})\n\Z")
_LIMIT_EXEC = """\
import os, resource, sys
requested = int(sys.argv[1])
_, hard = resource.getrlimit(resource.RLIMIT_FSIZE)
bound = requested if hard == resource.RLIM_INFINITY else min(requested, hard)
resource.setrlimit(resource.RLIMIT_FSIZE, (bound, bound))
os.execvpe(sys.argv[2], sys.argv[2:], os.environ)
"""


@dataclass(frozen=True)
class PreparedSource:
    """One destination and its explicitly declared, pinned source input."""

    destination: str
    manifest: Manifest
    source: dict[str, str]
    source_path: str
    build_tools: tuple[str, ...] | None = None
    minimum_go: str | None = None
    tags_sha256: str | None = None


class SourceCleanupUncertain(RuntimeError):
    """Source subprocesses may remain; retain the host lease for inspection."""


class GitCommandFailed(ValueError):
    """One Git step failed; ``detail`` is its bounded, redacted error output."""

    def __init__(self, step: str, returncode: int, detail: str = "", *, rejected: bool = False) -> None:
        self.returncode = returncode
        self.detail = detail
        self.rejected = rejected
        if returncode < 0:
            try:
                outcome = f"was stopped by {signal.Signals(-returncode).name}"
            except ValueError:
                outcome = f"was stopped by signal {-returncode}"
            if returncode == -signal.SIGKILL:
                outcome += "; check the controller for memory exhaustion"
        else:
            outcome = f"failed with exit status {returncode}"
        super().__init__(f"Git {step} {outcome}" + (f": {detail}" if detail else ""))


@contextmanager
def _naming(destination: str) -> Iterator[None]:
    """Say which of several deployments a preparation failure belongs to."""
    try:
        yield
    except TimeoutError as exc:
        raise TimeoutError(f"{destination}: {exc}") from exc
    except ValueError as exc:
        raise ValueError(f"{destination}: {exc}") from exc


def _plans(deploy_specs: list[list[str]]) -> list[tuple[str, str, str | None, bool]]:
    if (not isinstance(deploy_specs, list) or not 1 <= len(deploy_specs) <= MAX_PLANS
            or any(not isinstance(item, list) or len(item) != 2
                   or any(not isinstance(value, str) for value in item)
                   for item in deploy_specs)):
        raise ValueError("Source preparation requires 1..16 standard deployment pairs")
    if any(len(targets) > MAX_PLANS * 4351 or len(source) > 5134
           for targets, source in deploy_specs):
        raise ValueError("Source preparation deployment pair exceeds its input limit")
    validate_deploy_specs(deploy_specs)
    plans = []
    for destinations, source in deploy_specs:
        url, ref = parse_repository_source(source)
        parsed = urlsplit(url)
        if (len(url) > 4096 or parsed.scheme != "https" or not parsed.hostname
                or not validate_host(parsed.hostname) or parsed.username is not None
                or parsed.password is not None or parsed.query or parsed.fragment
                or not parsed.path or parsed.path == "/"):
            raise ValueError("Build setup sources require HTTPS repositories without embedded credentials")
        # Also reject malformed/out-of-range ports before starting any process.
        if parsed.port is not None and not 1 <= parsed.port <= 65535:
            raise ValueError("Invalid HTTPS repository port")
        for raw in destinations.split(","):
            destination = raw.strip()
            domain, path = parse_deploy_spec(destination)
            if len(destination) > 4350 or domain is None or not validate_host(domain):
                raise ValueError("Build source destination requires a literal DOMAIN[/PATH]")
            validate_nginx_path(path)
            plans.append((destination, url, ref, public_udp_enabled(source)))
            if len(plans) > MAX_PLANS:
                raise ValueError("Source preparation supports at most 16 expanded destinations")
    return plans


class _Storage:
    """Observe aggregate private storage; this is not a filesystem reservation."""

    def __init__(self, root: str, limits: SourceLimits) -> None:
        self.root = root
        self.maximum = (limits.max_source_bytes + 2 * limits.max_history_bytes
                        + limits.max_snapshot_bytes + 2 * limits.max_metadata_bytes)
        self.entries = 4 * limits.max_entries + 128
        self.reserve = limits.max_metadata_bytes
        self.failure: Exception | None = None
        self.stopped = threading.Event()
        self._scan_lock = threading.Lock()

    def _scan(self, descriptor: int) -> Iterator[os.stat_result]:
        with os.scandir(descriptor) as entries:
            for entry in entries:
                try:
                    info = entry.stat(follow_symlinks=False)
                except FileNotFoundError:
                    continue
                yield info
                if stat.S_ISDIR(info.st_mode):
                    try:
                        child = os.open(entry.name, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW,
                                        dir_fd=descriptor)
                    except FileNotFoundError:
                        continue
                    try:
                        yield from self._scan(child)
                    finally:
                        os.close(child)
                elif not stat.S_ISREG(info.st_mode):
                    raise ValueError("Setup source storage contains a link or special file")

    def raise_if_failed(self) -> None:
        """Observe the monitor's latched failure without rescanning storage."""
        if self.failure is not None:
            raise self.failure

    def check(self, headroom: int = 0) -> None:
        # Boundary checks need a fresh scan, but must not compete with the
        # periodic monitor for the same tree and filesystem metadata.
        with self._scan_lock:
            self.raise_if_failed()
            size = count = 0
            with directory_fd(self.root) as descriptor:
                for info in self._scan(descriptor):
                    count += 1
                    size += max(info.st_size, info.st_blocks * 512)
                    if size > self.maximum or count > self.entries:
                        raise ValueError("Aggregate setup source storage exceeds its limit")
                capacity = os.fstatvfs(descriptor)
                if capacity.f_files and capacity.f_favail < 10000:
                    raise ValueError("Insufficient controller inodes during setup source preparation; need 10000 reserve")
            if size + headroom > self.maximum:
                raise ValueError("Aggregate setup source storage has insufficient headroom")
            if shutil.disk_usage(self.root).free < headroom + self.reserve:
                raise ValueError("Insufficient controller disk headroom for setup sources")

    def _watch(self) -> None:
        while not self.stopped.wait(_POLL_SECONDS):
            try:
                self.check()
            except FileNotFoundError:
                continue  # A temporary directory disappeared during the scan.
            except Exception as exc:
                self.failure = exc
                return

    @contextmanager
    def monitor(self) -> Iterator[None]:
        watcher = threading.Thread(target=self._watch, daemon=True)
        watcher.start()
        try:
            yield
            self.check()
        finally:
            self.stopped.set()
            watcher.join()
        if self.failure is not None:
            raise self.failure


def _stop(process: subprocess.Popen[bytes]) -> None:
    for sig in (signal.SIGTERM, signal.SIGKILL):
        try:
            os.killpg(process.pid, sig)
        except ProcessLookupError:
            pass
        except OSError as exc:
            raise SourceCleanupUncertain("Cannot stop the source process group") from exc
        try:
            process.wait(timeout=2)
        except subprocess.TimeoutExpired:
            pass
        except OSError as exc:
            raise SourceCleanupUncertain("Cannot confirm source process termination") from exc
    try:
        process.wait(timeout=2)
        # Reaping the leader alone does not prove its descendants have exited.
        for _ in range(20):
            try:
                os.killpg(process.pid, 0)
            except ProcessLookupError:
                return
            time.sleep(0.05)
    except (OSError, subprocess.TimeoutExpired) as exc:
        raise SourceCleanupUncertain("Source process cleanup requires inspection") from exc
    raise SourceCleanupUncertain("Source process group cleanup requires inspection")


def _git_step(command: Sequence[str]) -> str:
    """Return the Git subcommand after its global options."""
    arguments = iter(command[1:])
    for argument in arguments:
        if argument in {"-c", "-C"}:
            next(arguments, None)
        elif not argument.startswith("-"):
            return argument
    return "command"


def _error_detail(errors: BinaryIO) -> str:
    """Describe the end of Git's error output in one line without credentials."""
    size = errors.seek(0, os.SEEK_END)
    errors.seek(max(0, size - _MAX_ERROR_BYTES))
    raw = errors.read(_MAX_ERROR_BYTES)
    if size > _MAX_ERROR_BYTES:
        # Redaction needs whole lines; the first one may have lost its start.
        raw = raw.partition(b"\n")[2]
    text = redact_diagnostic_text(raw.decode("utf-8", errors="replace"))
    text = " ".join("".join(char if char.isprintable() else " " for char in text).split())
    return text if len(text) <= _MAX_ERROR_TEXT else "…" + text[1 - _MAX_ERROR_TEXT:]


def _run(
    command: Sequence[str], *, cwd: str, env: Mapping[str, str],
    input_data: bytes | None, timeout: float, max_output_bytes: int,
    file_size_limit: int | None, storage: _Storage,
) -> bytes:
    """Bound Git time/output/files under the caller's active storage monitor."""
    if os.name != "posix" or not sys.executable:
        raise NotImplementedError("Bounded setup source preparation requires POSIX Python")
    selected = max(file_size_limit or 0, max_output_bytes, 1)
    # A fresh isolated interpreter sets limits before exec. Python preexec_fn
    # would be unsafe while the storage monitor thread is running.
    launch = [sys.executable, "-I", "-S", "-c", _LIMIT_EXEC, str(selected), *command]
    # Keep the spool named so aggregate scans account for its allocated blocks.
    # A zero output bound follows CommandRunner's discard-stdout contract.
    output_context = (tempfile.NamedTemporaryFile(prefix=".git-output-", dir=storage.root)
                      if max_output_bytes > 0 else nullcontext(None))
    # Inspect GitHub clone errors in bounded memory for 401. Never spool or
    # report messages from a clone that could use private credentials.
    cloning = _git_step(command) == "clone"
    classify_rejection = cloning and env.get("GIT_CONFIG_GLOBAL", os.devnull) != os.devnull and any(
        github_git_url(argument) for argument in command
    )
    error_context = (nullcontext(None) if cloning
                     else tempfile.NamedTemporaryFile(prefix=".git-errors-", dir=storage.root))
    with output_context as output, error_context as errors:
        process = subprocess.Popen(
            launch, cwd=cwd, env=dict(env),
            stdin=subprocess.PIPE if input_data is not None else subprocess.DEVNULL,
            stdout=output if output is not None else subprocess.DEVNULL,
            stderr=subprocess.PIPE if classify_rejection else errors or subprocess.DEVNULL,
            start_new_session=True, umask=0o077,
        )
        deadline = time.monotonic() + timeout
        diagnostic = b""
        clone_errors = process.stderr if classify_rejection else None
        try:
            if clone_errors is not None:
                os.set_blocking(clone_errors.fileno(), False)
            first = True
            while True:
                storage.raise_if_failed()
                if output is not None and output.tell() > max_output_bytes:
                    raise ValueError("Git setup source output exceeds its limit")
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    raise TimeoutError(f"Git {_git_step(command)} timed out")
                try:
                    interval = min(_POLL_SECONDS, remaining)
                    if clone_errors is not None:
                        diagnostic = (diagnostic + clone_errors.read1(65536))[-_MAX_ERROR_BYTES:]
                        process.wait(timeout=interval)
                        diagnostic = (diagnostic + clone_errors.read1(65536))[-_MAX_ERROR_BYTES:]
                    else:
                        process.communicate(input=input_data if first else None, timeout=interval)
                    break
                except subprocess.TimeoutExpired:
                    first = False
            if process.returncode != 0:
                raise GitCommandFailed(_git_step(command), process.returncode,
                                       _error_detail(errors) if errors is not None else "",
                                       rejected=git_rejected(diagnostic.decode("utf-8", errors="replace")))
            if output is None:
                return b""
            output.seek(0)
            result = output.read(max_output_bytes + 1)
            if len(result) > max_output_bytes:
                raise ValueError("Git setup source output exceeds its limit")
            return result
        except BaseException:
            _stop(process)
            raise
        finally:
            if clone_errors is not None:
                clone_errors.close()


def _environment(home: str) -> dict[str, str]:
    return {
        "PATH": os.defpath, "HOME": home, "XDG_CONFIG_HOME": home,
        "LANG": "C", "LC_ALL": "C", "TMPDIR": home,
        "GIT_CONFIG_NOSYSTEM": "1", "GIT_CONFIG_SYSTEM": os.devnull,
        "GIT_CONFIG_GLOBAL": os.devnull, "GIT_ATTR_NOSYSTEM": "1",
        "GIT_TERMINAL_PROMPT": "0", "GIT_ASKPASS": "/bin/false",
        "SSH_ASKPASS": "/bin/false", "GIT_SSH_COMMAND": "/bin/false",
        "GIT_OPTIONAL_LOCKS": "0", "GIT_NO_REPLACE_OBJECTS": "1",
        "GIT_NO_LAZY_FETCH": "1", "GIT_LFS_SKIP_SMUDGE": "1",
        "GIT_PAGER": "cat",
    }


def _manifest(repository: str) -> tuple[Manifest, str]:
    path = os.path.join(repository, MANIFEST_FILENAME)
    try:
        descriptor = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
    except FileNotFoundError:
        raise ValueError(f"Build setup requires an explicit tracked {MANIFEST_FILENAME}") from None
    with os.fdopen(descriptor, "rb") as stream:
        if not stat.S_ISREG(os.fstat(stream.fileno()).st_mode):
            raise ValueError("Build setup manifest must be a regular file")
        content = stream.read(MAX_MANIFEST_BYTES + 1)
    if len(content) > MAX_MANIFEST_BYTES:
        raise ValueError("Build setup manifest exceeds its byte limit")
    # Parse the exact bytes being hashed, rather than reopening a mutable path.
    return parse_manifest(parse_json(content)), hashlib.sha256(content).hexdigest()


def prepare_setup_sources(
    deploy_specs: list[list[str]], destination: str, *,
    limits: SourceLimits = DEFAULT_SOURCE_LIMITS,
    runner: CommandRunner | None = None,
    credential_runner: CommandRunner | None = None,
    expected_revision: str | None = None,
) -> list[PreparedSource]:
    """Prepare 1..16 HTTPS plans under an existing empty owned 0700 root.

    The caller owns this directory's lifecycle on success and failure. No build,
    cache, SSH, LFS or submodule operation is performed. GitHub uses the shared
    credential resolver. Other HTTPS origins try controller helpers after an
    anonymous failure. ``runner`` provides the source-snapshot runner contract.
    A mocked runner requires an explicit credential_runner for controller helpers.
    """
    if not isinstance(limits, SourceLimits):
        raise ValueError("Source limits must use SourceLimits")
    plans = _plans(deploy_specs)
    if expected_revision is not None and (
            len(plans) != 1 or not re.fullmatch(r"[0-9a-f]{40}", expected_revision)):
        raise ValueError("A pinned event requires one source and a complete Git revision")
    if not isinstance(destination, str):
        raise ValueError("Source preparation destination must be a text path")
    validate_filesystem_path(destination, must_exist=True)
    root = os.path.abspath(destination)
    with directory_fd(root) as descriptor:
        info = os.fstat(descriptor)
        if info.st_uid != os.geteuid() or stat.S_IMODE(info.st_mode) != 0o700:
            raise ValueError("Source preparation destination must be caller-owned mode 0700")
        if os.listdir(descriptor):
            raise ValueError("Source preparation destination must be empty")

    storage = _Storage(root, limits)
    # One aggregate budget across every clone, checkout, snapshot and temporary.
    storage.check()
    home = os.path.join(root, "home")
    template = os.path.join(root, "empty-template")
    os.mkdir(home, 0o700)
    os.mkdir(template, 0o700)
    environment = _environment(home)
    deadline = time.monotonic() + limits.command_timeout_seconds * (1 + len(plans))
    clone_credentials: str | None = None

    def bounded_runner(command, *, cwd, env, input_data, timeout,
                       max_output_bytes, file_size_limit=None):
        storage.check()
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            raise TimeoutError("Setup source preparation timed out")
        # Apply these even to the snapshot backend's isolated metadata commands.
        safe_command = [command[0], "-c", f"core.hooksPath={template}",
                        "-c", "core.fsmonitor=false", "-c", "core.attributesFile=/dev/null",
                        "-c", "credential.helper=", "-c", "credential.interactive=false",
                        "-c", "core.askPass=/bin/false", "-c", "protocol.allow=never",
                        "-c", "protocol.https.allow=always", "-c", "http.followRedirects=false",
                        "-c", "gc.auto=0", "-c", "maintenance.auto=false", *command[1:]]
        safe_env = dict(environment)
        if clone_credentials is not None and "clone" in command:
            safe_env["GIT_CONFIG_GLOBAL"] = clone_credentials
        # The backend uses this validated pinned attribute source for built-in conversions.
        if "GIT_ATTR_SOURCE" in env:
            safe_env["GIT_ATTR_SOURCE"] = env["GIT_ATTR_SOURCE"]
        kwargs = dict(cwd=cwd, env=safe_env, input_data=input_data,
                      timeout=command_timeout(min(timeout, remaining)),
                      max_output_bytes=max_output_bytes,
                      file_size_limit=file_size_limit or limits.max_history_bytes)
        if runner is None:
            result = _run(safe_command, storage=storage, **kwargs)
        else:
            result = runner(safe_command, **kwargs)
        storage.check()
        if not isinstance(result, bytes) or len(result) > max_output_bytes:
            raise ValueError("Git setup source returned invalid or oversized output")
        return result

    def git(repository: str, args: Sequence[str], maximum: int = 4096) -> bytes:
        return bounded_runner(["git", "-C", repository, *args], cwd=repository,
                              env=environment, input_data=None,
                              timeout=limits.command_timeout_seconds,
                              max_output_bytes=maximum)

    def clone_repository(url: str, repository: str) -> None:
        # Bare clone retains exact refs/heads and refs/tags, including
        # a literal branch named HEAD; no ambiguous remote alias lookup.
        clone = ["clone", "--bare", "--no-checkout", "--no-recurse-submodules",
                 f"--template={template}", "--", url, os.path.join(repository, ".git")]
        def clone_with(config: str | None) -> None:
            nonlocal clone_credentials
            clone_credentials = config
            try:
                git(repository, clone, 0)
            finally:
                clone_credentials = None

        def clear_partial_clone() -> None:
            partial = os.path.join(repository, ".git")
            if os.path.exists(partial):
                shutil.rmtree(partial)

        if github_git_url(url):
            credential = resolve_github_credential()
            if not credential:
                missing_github_credential()
            try:
                with github_git_config(credential, directory=home) as config:
                    clone_with(config)
            except GitCommandFailed as exc:
                if not credential or not (exc.rejected or git_rejected(exc.detail)):
                    raise
                rejected_github_credential(credential)
                clear_partial_clone()
                clone_with(None)
        else:
            try:
                clone_with(None)
            except ValueError:
                try:
                    if runner is not None and credential_runner is None:
                        raise ValueError("Mocked clone has no credential runner")
                    storage.check(limits.max_history_bytes + limits.max_source_bytes)
                    remaining = command_timeout(min(limits.command_timeout_seconds,
                                                    deadline - time.monotonic()))
                    with controller_https_credentials(
                        url, home, timeout=remaining, runner=credential_runner,
                    ) as credential_file:
                        clear_partial_clone()
                        clone_with(credential_file)
                except SourceCleanupUncertain:
                    raise
                except Exception:
                    raise ValueError(
                        "HTTPS clone failed; configure a noninteractive controller global Git "
                        "credential helper with access to this repository. Credentials remain "
                        "on the controller; SSH, URL-embedded credentials and redirects are unsupported."
                    ) from None
        git(repository, ["config", "--local", "core.bare", "false"])

    def missing_ref(url: str, repository: str, ref: str) -> str:
        namespace, name = ref.removeprefix("refs/").split("/", 1)
        kind, plural = ("branch", "branches") if namespace == "heads" else ("tag", "tags")
        message = f"{kind} {name!r} was not found in {url}"
        try:
            raw = git(repository, ["for-each-ref", f"--count={_MAX_LISTED_REFS + 1}",
                                   "--sort=-creatordate", "--format=%(refname:strip=2)",
                                   f"refs/{namespace}"], 65536)
        except GitCommandFailed:
            return message
        names = ["".join(char if char.isprintable() else "?" for char in line)
                 for line in raw.decode("utf-8", errors="replace").split("\n") if line]
        if not names:
            return f"{message}, which has no {plural}"
        listed = ", ".join(names[:_MAX_LISTED_REFS])
        return f"{message}; its newest {plural}: {listed}" + (
            ", …" if len(names) > _MAX_LISTED_REFS else "")

    def pin(url: str, repository: str, ref: str | None) -> str:
        revision_spec = "HEAD"
        if ref is not None:
            # Even refs/... names undergo rev-parse's DWIM fallback.
            # Verify the exact namespace, then peel only its object ID.
            try:
                object_raw = git(repository, ["show-ref", "--verify", "--hash", ref], 80)
            except GitCommandFailed as exc:
                if "not a valid ref" not in exc.detail:
                    raise
                raise ValueError(missing_ref(url, repository, ref)) from exc
            if _REVISION.fullmatch(object_raw) is None:
                raise ValueError("Git did not return a full explicit ref object ID")
            revision_spec = object_raw[:-1].decode("ascii")
        try:
            raw = git(repository, ["rev-parse", "--verify", revision_spec + "^{commit}"], 80)
        except GitCommandFailed as exc:
            if ref is not None or "Needed a single revision" not in exc.detail:
                raise
            raise ValueError(f"{url} has no commit on its default branch; "
                             "select one with #branch=NAME or #tag=NAME") from exc
        if _REVISION.fullmatch(raw) is None:
            raise ValueError("Git did not return a full pinned commit")
        return raw[:-1].decode("ascii")

    repositories: dict[str, str] = {}
    selections: dict[tuple[str, str | None], str] = {}
    snapshots: dict[tuple[str, str], tuple[Manifest, dict[str, str], str, tuple[str, ...], str | None, str]] = {}
    prepared = []
    with storage.monitor():
        for target, url, ref, public_udp in plans:
            if url not in repositories:
                repository = os.path.join(root, f"repository-{len(repositories)}")
                with _naming(target):
                    storage.check(limits.max_history_bytes + limits.max_source_bytes)
                    os.mkdir(repository, 0o700)
                    clone_repository(url, repository)
                repositories[url] = repository
                # Freeze every selection before any detached checkout changes HEAD.
                for selecting, selected_url, selected_ref, _udp in plans:
                    if selected_url == url and (url, selected_ref) not in selections:
                        with _naming(selecting):
                            selections[url, selected_ref] = pin(url, repository, selected_ref)
            repository = repositories[url]
            revision = selections[url, ref]
            with _naming(target):
                if expected_revision is not None:
                    # The signed event chooses an exact commit already present in this
                    # repository's fetched history, even if the branch has advanced.
                    actual = git(repository, ["rev-parse", "--verify", expected_revision + "^{commit}"], 80)
                    if actual != (expected_revision + "\n").encode("ascii"):
                        raise ValueError("Signed event commit is unavailable in fetched history")
                    revision = expected_revision
                key = (url, revision)
                if key not in snapshots:
                    storage.check(limits.max_source_bytes)
                    git(repository, ["checkout", "--no-recurse-submodules", "--detach", "--force",
                                     revision])
                    manifest, manifest_digest = _manifest(repository)
                    tools = tuple(required_tools(manifest, source_path=repository))
                    storage.check(limits.max_snapshot_bytes + limits.max_history_bytes)
                    path = os.path.join(root, f"source-{len(snapshots)}.snapshot")
                    source, tags = create_source_snapshot_with_tags(
                        repository, path, limits=limits, runner=bounded_runner,
                    )
                    if (source["revision"] != revision
                            or source["manifest_sha256"] != manifest_digest):
                        raise ValueError("Pinned snapshot and parsed manifest identity differ")
                    minimum_go = root_go_minimum(repository) if "go" in tools else None
                    snapshots[key] = manifest, source, path, tools, minimum_go, tags
                manifest, source, path, tools, minimum_go, tags = snapshots[key]
                # Consumers can render a manifest without mutating another destination's input.
                selected = resolve_public_udp(deepcopy(manifest), public_udp)
            prepared.append(PreparedSource(target, selected, dict(source), path, tools, minimum_go, tags))
    return prepared
