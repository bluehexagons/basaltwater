"""Configure GitHub repositories to use a Gogs mirror and LFS endpoint."""

from __future__ import annotations

import os
import re
import shlex
import shutil
import ssl
import stat
import subprocess
import tempfile
from pathlib import Path
from urllib.parse import urlsplit

from lib.git_credentials import (
    MAX_GIT_CA_BUNDLE_BYTES,
    normalize_git_https_origin,
    validate_git_ca_pem,
)
from lib.types import JSONDict, NestedStrList, StrList
from lib.validation import (
    validate_filesystem_path, validate_git_ref_name, validate_no_control_characters,
)
from lib.validators import validate_username


_REMOTE_NAME_PATTERN = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]*$")
_REPOSITORY_PATH_PATTERN = re.compile(r"^/[A-Za-z0-9._-]+/[A-Za-z0-9._-]+$")
_REMOTE_FILESYSTEMS = {
    "9p",
    "afs",
    "ceph",
    "cifs",
    "fuse.rclone",
    "fuse.sshfs",
    "nfs",
    "nfs4",
    "smb2",
    "smb3",
    "sshfs",
}


def normalize_repository_url(value: str, *, label: str, github: bool = False) -> str:
    """Validate and normalize one credential-free HTTPS repository URL."""
    if not isinstance(value, str) or not value or value != value.strip():
        raise ValueError(f"{label} must be a non-empty HTTPS repository URL")
    validate_no_control_characters(value, label)
    parsed = urlsplit(value)
    if parsed.scheme.lower() != "https":
        raise ValueError(f"{label} must use https://")
    if (
        not parsed.netloc
        or parsed.username is not None
        or parsed.password is not None
    ):
        raise ValueError(f"{label} must not contain embedded credentials")
    if parsed.query or parsed.fragment:
        raise ValueError(f"{label} must not contain a query or fragment")

    origin = normalize_git_https_origin(f"https://{parsed.netloc}")
    if github and origin != "https://github.com":
        raise ValueError("GitHub repository URL must use https://github.com")

    path = parsed.path.rstrip("/")
    if path.endswith(".git"):
        path = path[:-4]
    if not _REPOSITORY_PATH_PATTERN.fullmatch(path):
        raise ValueError(
            f"{label} path must contain an owner and repository using safe characters"
        )
    if any(part in {".", ".."} for part in path.split("/")):
        raise ValueError(f"{label} path must not contain dot segments")
    return f"{origin}{path}.git"


def gogs_origin(url: str) -> str:
    """Return the HTTPS origin of a normalized Gogs clone URL."""
    parsed = urlsplit(url)
    if parsed.hostname == "github.com":
        raise ValueError("The Gogs endpoint must be on a separate host from GitHub")
    return f"https://{parsed.netloc}"


def validate_mirror_remote(name: str) -> None:
    if (
        not _REMOTE_NAME_PATTERN.fullmatch(name) or name == "origin"
        or ".." in name or name.endswith(".lock")
    ):
        raise ValueError("Gogs mirror remote must be a safe name other than 'origin'")


def validate_mirror_ref(name: str) -> str:
    """Allow published Git names beyond the narrower deployment naming policy."""
    try:
        return validate_git_ref_name(name)
    except ValueError:
        pass
    validate_no_control_characters(name, "Git reference")
    if not name or name.startswith("-") or len(name.encode("utf-8")) > 1024:
        raise ValueError("Invalid Git branch or tag name")
    result = subprocess.run(
        ["git", "check-ref-format", f"refs/heads/{name}"],
        capture_output=True, check=False, timeout=10,
    )
    if result.returncode:
        raise ValueError("Invalid Git branch or tag name")
    return name


def check_git_environment() -> None:
    """Keep Git writes, certificate checks and the recovery cache in scope."""
    for key in (
        "GIT_DIR", "GIT_WORK_TREE", "GIT_COMMON_DIR", "GIT_INDEX_FILE",
        "GIT_CONFIG", "GIT_SSL_NO_VERIFY", "GIT_SSL_CAINFO", "GIT_SSL_CAPATH",
        "GIT_OBJECT_DIRECTORY", "GIT_ALTERNATE_OBJECT_DIRECTORIES",
    ):
        if os.environ.get(key):
            raise ValueError(f"Unset {key} before running Gogs repository operations")


def trusted_ca_path(repository: str, path: str) -> str:
    """Accept a durable, operator-supplied PEM outside version-controlled files."""
    source = Path(path).expanduser().resolve()
    validate_filesystem_path(str(source), must_exist=True)
    if source.is_relative_to(repository) and not source.is_relative_to(
        Path(repository) / ".git"
    ):
        raise ValueError("Keep the trusted CA outside the worktree or under .git")
    if not source.is_file() or source.stat().st_size > MAX_GIT_CA_BUNDLE_BYTES:
        raise ValueError("Expected a regular CA bundle of at most 1 MiB")
    try:
        pem = validate_git_ca_pem(source.read_text(encoding="ascii"))
        ssl.create_default_context(cadata=pem)
    except (ValueError, ssl.SSLError) as exc:
        raise ValueError("Expected a PEM bundle containing only trusted certificates") from exc
    return str(source)


def _run(
    command: StrList,
    *,
    timeout: int = 60,
    env: dict[str, str] | None = None,
) -> subprocess.CompletedProcess[str]:
    result = subprocess.run(
        command,
        check=False,
        capture_output=True,
        text=True,
        timeout=timeout,
        env=env,
    )
    if result.returncode != 0:
        # Git diagnostics may quote a credential-bearing URL from existing config.
        raise RuntimeError(f"{command[0]} operation failed (exit {result.returncode})")
    return result


def _git(repository: str, arguments: StrList) -> subprocess.CompletedProcess[str]:
    return _run(["git", "-C", repository, *arguments])


def _probe_worktree(repository: str, arguments: StrList) -> subprocess.CompletedProcess[str]:
    # Even "lfs env" initializes storage. Status can run clean filters and
    # refresh the index, including during an offline preview or a failed setup.
    with tempfile.TemporaryDirectory(prefix="basaltwater-lfs-probe-") as storage:
        env = os.environ.copy()
        count = int(env.get("GIT_CONFIG_COUNT") or "0")
        env.update({
            "GIT_CONFIG_COUNT": str(count + 1),
            f"GIT_CONFIG_KEY_{count}": "lfs.storage",
            f"GIT_CONFIG_VALUE_{count}": storage,
            "GIT_OPTIONAL_LOCKS": "0",
            "GIT_NO_LAZY_FETCH": "1",
            "GIT_TERMINAL_PROMPT": "0",
        })
        return _run(["git", "-C", repository, *arguments], env=env)


def _validate_transport(repository: str, url: str) -> None:
    """Check the effective destination without opening a network connection."""
    resolved = _git(repository, ["ls-remote", "--get-url", url]).stdout
    if resolved.removesuffix("\n") != url:
        raise ValueError("Remove the matching Git URL rewrite before configuring this clone")
    result = subprocess.run(
        ["git", "-C", repository, "config", "--bool", "--get-urlmatch", "http.sslVerify", url],
        check=False, capture_output=True, text=True, timeout=60,
    )
    if result.returncode == 1:
        return
    if result.returncode != 0 or result.stdout.strip() != "true":
        raise ValueError("Enable Git HTTPS certificate verification before configuring this clone")


def _read_git_config_values(
    repository: str,
    key: str,
    *,
    config_file: str | None = None,
    all_values: bool = False,
) -> list[str]:
    """Read config without confusing an absent key with a failed query."""
    arguments = ["config"]
    if config_file is not None:
        arguments.extend(["--file", config_file])
    arguments.extend(["--null", "--get-all" if all_values else "--get", key])
    result = subprocess.run(
        ["git", "-C", repository, *arguments],
        check=False,
        capture_output=True,
        text=True,
        timeout=60,
    )
    if result.returncode == 1:
        return []
    if result.returncode != 0:
        raise RuntimeError(
            "Could not inspect Git LFS endpoint configuration; "
            "the git config query failed"
        )

    values = result.stdout.split("\0") if result.stdout else []
    if values and values[-1] == "":
        values.pop()
    if not values or (not all_values and len(values) != 1):
        raise RuntimeError(
            "Could not inspect Git LFS endpoint configuration; "
            "the git config query returned invalid or ambiguous data"
        )
    return values


def _git_config_target(repository: str) -> str:
    """Return and validate the repository config file local writes update."""
    result = _git(repository, ["rev-parse", "--git-path", "config"])
    output = result.stdout
    if not output.endswith("\n") or output.count("\n") != 1:
        raise RuntimeError("Could not determine the repository Git config target")
    path = output[:-1]
    if not path:
        raise RuntimeError("Could not determine the repository Git config target")
    if not os.path.isabs(path):
        path = os.path.join(repository, path)
    path = os.path.abspath(path)
    if any(ord(character) < 32 or ord(character) == 127 for character in path):
        raise ValueError("Repository Git config target contains control characters")
    _validate_config_target(path)
    return path


def _read_git_config_origins(
    repository: str,
    key: str,
) -> list[tuple[str, str]]:
    """Read each effective config value with its source, without leaking errors."""
    result = subprocess.run(
        [
            "git",
            "-C",
            repository,
            "config",
            "--includes",
            "--null",
            "--show-origin",
            "--get-all",
            key,
        ],
        check=False,
        capture_output=True,
        text=True,
        timeout=60,
    )
    if result.returncode == 1:
        return []
    if result.returncode != 0:
        raise RuntimeError(
            "Could not inspect Git remote URL configuration; "
            "the git config query failed"
        )

    fields = result.stdout.split("\0") if result.stdout else []
    if fields and fields[-1] == "":
        fields.pop()
    if not fields or len(fields) % 2:
        raise RuntimeError(
            "Could not inspect Git remote URL configuration; "
            "the git config query returned invalid data"
        )
    entries = list(zip(fields[::2], fields[1::2]))
    if any(not origin for origin, _value in entries):
        raise RuntimeError(
            "Could not inspect Git remote URL configuration; "
            "the git config query returned invalid data"
        )
    return entries


def _config_origin_path(origin: str, repository: str) -> str | None:
    """Resolve a file origin for comparison with the writable local config."""
    if not origin.startswith("file:"):
        return None
    path = origin[len("file:") :]
    if not path or any(
        ord(character) < 32 or ord(character) == 127 for character in path
    ):
        raise RuntimeError(
            "Could not inspect Git remote URL configuration; "
            "the git config query returned invalid data"
        )
    if not os.path.isabs(path):
        path = os.path.join(repository, path)
    return os.path.normcase(os.path.abspath(path))


def _git_worktree_config_enabled(repository: str) -> bool:
    """Check whether Git reads a per-worktree config file for this repository."""
    result = subprocess.run(
        [
            "git",
            "-C",
            repository,
            "config",
            "--local",
            "--includes",
            "--bool",
            "--null",
            "--get-all",
            "extensions.worktreeConfig",
        ],
        check=False,
        capture_output=True,
        text=True,
        timeout=60,
    )
    if result.returncode == 1:
        return False
    if result.returncode != 0:
        raise RuntimeError(
            "Could not inspect repository Git config; "
            "the worktree config query failed"
        )

    values = result.stdout.split("\0") if result.stdout else []
    if values and values[-1] == "":
        values.pop()
    if not values or any(value not in {"true", "false"} for value in values):
        raise RuntimeError(
            "Could not inspect repository Git config; "
            "the worktree config query returned invalid data"
        )
    return values[-1] == "true"


def _read_local_git_config_names(
    repository: str,
    pattern: str,
    *,
    scope: str,
) -> list[str]:
    """Read matching local config names without returning their values."""
    if scope not in {"--local", "--worktree"}:
        raise ValueError("Unsupported Git config scope")
    result = subprocess.run(
        [
            "git",
            "-C",
            repository,
            "config",
            scope,
            "--includes",
            "--null",
            "--name-only",
            "--get-regexp",
            pattern,
        ],
        check=False,
        capture_output=True,
        text=True,
        timeout=60,
    )
    if result.returncode == 1:
        return []
    if result.returncode != 0:
        raise RuntimeError(
            "Could not inspect repository Git config; "
            "the remote-name query failed"
        )

    names = result.stdout.split("\0") if result.stdout else []
    if names and names[-1] == "":
        names.pop()
    expression = re.compile(pattern, re.IGNORECASE)
    if not names or any(not expression.match(name) for name in names):
        raise RuntimeError(
            "Could not inspect repository Git config; "
            "the remote-name query returned invalid data"
        )
    return names


def _has_local_remote_definition(
    repository: str,
    remote: str,
    *,
    worktree_config_enabled: bool,
) -> bool:
    """Check local and enabled worktree config, including their includes."""
    scopes = ["--local"]
    if worktree_config_enabled:
        scopes.append("--worktree")
    pattern = rf"^remote\.{re.escape(remote)}\."
    for scope in scopes:
        if _read_local_git_config_names(repository, pattern, scope=scope):
            return True
    return False


def _validate_remote_fetch_urls(
    repository: str,
    config_target: str,
    mirror_remote: str,
    github_url: str,
    gogs_url: str,
) -> None:
    """Reject inherited fetch URLs that differ from the selected destinations."""
    writable_config = os.path.normcase(os.path.abspath(config_target))
    expected_by_key = {
        "remote.origin.url": github_url,
        f"remote.{mirror_remote}.url": gogs_url,
    }
    for key, expected_url in expected_by_key.items():
        for origin, value in _read_git_config_origins(repository, key):
            origin_path = _config_origin_path(origin, repository)
            if origin_path == writable_config or value == expected_url:
                continue
            raise ValueError(
                f"Git fetch URL setting '{key}' has an inherited destination "
                "outside the intended repository; its value is not shown"
            )


def _validate_push_url_configuration(
    repository: str,
    config_target: str,
    mirror_remote: str,
    github_url: str,
    gogs_url: str,
    *,
    combined_push: bool,
) -> None:
    """Reject inherited push destinations that local replacement cannot remove."""
    writable_config = os.path.normcase(os.path.abspath(config_target))
    expected_by_key = {
        "remote.origin.pushurl": (
            {github_url, gogs_url} if combined_push else {github_url}
        ),
        f"remote.{mirror_remote}.pushurl": {gogs_url},
    }
    for key, expected_destinations in expected_by_key.items():
        for origin, value in _read_git_config_origins(repository, key):
            origin_path = _config_origin_path(origin, repository)
            if origin_path == writable_config or value in expected_destinations:
                continue
            raise ValueError(
                f"Git push URL setting '{key}' has an inherited destination "
                "outside the intended destinations; its value is not shown"
            )


def _normalize_lfs_endpoint(value: str) -> str | None:
    """Canonicalize a credential-free HTTPS LFS endpoint for comparison."""
    if not value or value != value.strip():
        return None
    try:
        validate_no_control_characters(value, "Git LFS endpoint")
        parsed = urlsplit(value)
        if (
            parsed.scheme.lower() != "https"
            or not parsed.netloc
            or parsed.username is not None
            or parsed.password is not None
            or parsed.query
            or parsed.fragment
        ):
            return None
        origin = normalize_git_https_origin(f"https://{parsed.netloc}")
    except (ValueError, UnicodeError):
        return None
    return f"{origin}{parsed.path.rstrip('/')}"


def _validate_lfs_endpoint_values(
    key: str,
    values: list[str],
    expected_endpoint: str,
) -> None:
    expected = _normalize_lfs_endpoint(expected_endpoint)
    for value in values:
        endpoint = _normalize_lfs_endpoint(value)
        if endpoint is None:
            raise ValueError(
                f"Git LFS endpoint setting '{key}' is invalid; its value is not shown"
            )
        if endpoint != expected:
            raise ValueError(
                f"Git LFS endpoint setting '{key}' conflicts with the intended "
                "Gogs endpoint; its value is not shown"
            )


def _validate_lfs_endpoint_configuration(
    repository: str,
    lfsconfig_path: str,
    mirror_remote: str,
    expected_endpoint: str,
    *,
    write_lfsconfig: bool,
) -> None:
    """Reject endpoint overrides that would route LFS away from this Gogs repo."""
    for key in ("lfs.url", "lfs.pushurl"):
        values = _read_git_config_values(repository, key)
        _validate_lfs_endpoint_values(key, values, expected_endpoint)

    for remote in dict.fromkeys(("origin", mirror_remote)):
        for setting in ("lfsurl", "lfspushurl"):
            key = f"remote.{remote}.{setting}"
            values = _read_git_config_values(repository, key)
            _validate_lfs_endpoint_values(key, values, expected_endpoint)

    if os.path.lexists(lfsconfig_path):
        # Only an explicit shared-file setup replaces an old download URL.
        download_urls = _read_git_config_values(
            repository,
            "lfs.url",
            config_file=lfsconfig_path,
            all_values=True,
        )
        if not write_lfsconfig:
            _validate_lfs_endpoint_values(
                ".lfsconfig lfs.url", download_urls, expected_endpoint
            )
        push_urls = _read_git_config_values(
            repository,
            "lfs.pushurl",
            config_file=lfsconfig_path,
            all_values=True,
        )
        _validate_lfs_endpoint_values(
            ".lfsconfig lfs.pushurl",
            push_urls,
            expected_endpoint,
        )


def _validate_config_target(path: str) -> None:
    if not os.path.lexists(path):
        return
    mode = os.lstat(path).st_mode
    if stat.S_ISLNK(mode) or not stat.S_ISREG(mode):
        raise ValueError(
            f"Repository configuration target must be a regular file: {path}"
        )


def _check_lfs_hooks(repository: str, config_target: str) -> None:
    """Keep Git LFS installation local and detect conflicts before server setup."""
    # --local scopes Git config, but Git LFS still honors a shared core.hooksPath.
    hooks = Path(config_target).with_name("hooks")
    for setting in _read_git_config_values(repository, "core.hooksPath"):
        if Path(repository) / setting != hooks:
            raise ValueError("Git LFS setup requires this clone's own Git hooks directory")
    if hooks.is_symlink() or (hooks.exists() and not hooks.is_dir()):
        raise ValueError("Expected a local Git hooks directory without redirection")
    existing = []
    for name in ("pre-push", "post-checkout", "post-commit", "post-merge"):
        hook = hooks / name
        if os.path.lexists(hook):
            info = hook.lstat()
            if not stat.S_ISREG(info.st_mode) or info.st_nlink != 1:
                raise ValueError(f"Expected a regular, unshared Git {name} hook")
            existing.append(hook)
    if not existing:
        return

    # Let the installed LFS version recognize its own older scripts. It may
    # update several hooks before rejecting a conflict, so use copies only.
    with tempfile.TemporaryDirectory(prefix="basaltwater-lfs-hooks-") as scratch:
        env = {k: v for k, v in os.environ.items() if not k.startswith("GIT_")}
        env.update(GIT_CONFIG_NOSYSTEM="1", GIT_CONFIG_GLOBAL=os.devnull, GIT_ALLOW_PROTOCOL="file")
        git = ["git", "-C", scratch]
        _run([*git, "init", "--quiet", "--template="], env=env)
        copies = Path(scratch) / ".git" / "hooks"
        copies.mkdir(exist_ok=True)
        for hook in existing:
            shutil.copyfile(hook, copies / hook.name)
        try:
            _run([*git, "lfs", "update"], env=env)
        except RuntimeError:
            raise ValueError("Check existing Git hooks with 'git lfs update --manual' before setup") from None


def _validate_tracking_patterns(patterns: StrList) -> StrList:
    normalized: StrList = []
    for pattern in patterns:
        if not isinstance(pattern, str) or not pattern or pattern != pattern.strip():
            raise ValueError("Git LFS tracking patterns must be non-empty")
        validate_no_control_characters(pattern, "Git LFS tracking pattern")
        if pattern.startswith("-"):
            raise ValueError("Git LFS tracking patterns must not start with '-'")
        if pattern not in normalized:
            normalized.append(pattern)
    return normalized


def configure_github_gogs_repository(
    repository: str,
    github_url: str,
    gogs_url: str,
    *,
    mirror_remote: str = "gogs",
    track_patterns: StrList | None = None,
    combined_push: bool = True,
    write_lfsconfig: bool = False,
    ca_cert: str | None = None,
    keyring_user: str | None = None,
    dry_run: bool = False,
) -> JSONDict:
    """Configure one clean local repository for GitHub, Gogs, and Gogs LFS."""
    root = os.path.realpath(os.path.abspath(os.path.expanduser(repository)))
    validate_filesystem_path(root, must_exist=True, check_writable=True)
    if not os.path.isdir(root):
        raise ValueError(f"Repository path must be a directory: {root}")
    github = normalize_repository_url(
        github_url,
        label="GitHub repository URL",
        github=True,
    )
    gogs = normalize_repository_url(gogs_url, label="Gogs repository URL")
    if github == gogs:
        raise ValueError("GitHub and Gogs repository URLs must be different")
    origin = gogs_origin(gogs)
    validate_mirror_remote(mirror_remote)
    ca_path = trusted_ca_path(root, ca_cert) if ca_cert is not None else None
    if keyring_user is not None and not validate_username(keyring_user.lower()):
        raise ValueError("Provide a valid Gogs account with --username")
    patterns = _validate_tracking_patterns(track_patterns or [])
    check_git_environment()

    discovered_root = _git(root, ["rev-parse", "--show-toplevel"]).stdout.strip()
    if os.path.realpath(discovered_root) != root:
        raise ValueError("Repository path must be the root of a Git worktree")
    if _probe_worktree(root, ["status", "--porcelain", "--untracked-files=all"]).stdout.strip():
        raise ValueError("Repository worktree must be clean before configuration")

    filesystem = _run(
        ["findmnt", "-n", "-o", "FSTYPE", "--target", root]
    ).stdout.strip().lower()
    if not filesystem:
        raise RuntimeError(f"Could not determine the filesystem for {root}")
    if filesystem in _REMOTE_FILESYSTEMS or filesystem.startswith("nfs"):
        raise ValueError(f"Repository worktree must use local storage, not {filesystem}")

    for target_name in (".lfsconfig", ".gitattributes"):
        _validate_config_target(os.path.join(root, target_name))

    lfs_url = f"{gogs}/info/lfs"
    lfsconfig_path = os.path.join(root, ".lfsconfig")
    config_target = _git_config_target(root)
    _check_lfs_hooks(root, config_target)
    for url in (github, gogs, lfs_url):
        _validate_transport(root, url)
    for remote in ("origin", mirror_remote):
        for setting in _read_git_config_values(root, f"remote.{remote}.mirror"):
            if setting.lower() not in {"false", "no", "off", "0"}:
                raise ValueError("Disable Git mirror mode before configuring explicit pushes")
    _validate_push_url_configuration(
        root,
        config_target,
        mirror_remote,
        github,
        gogs,
        combined_push=combined_push,
    )
    _validate_remote_fetch_urls(
        root,
        config_target,
        mirror_remote,
        github,
        gogs,
    )
    worktree_config_enabled = _git_worktree_config_enabled(root)
    origin_defined = _has_local_remote_definition(
        root,
        "origin",
        worktree_config_enabled=worktree_config_enabled,
    )
    mirror_defined = _has_local_remote_definition(
        root,
        mirror_remote,
        worktree_config_enabled=worktree_config_enabled,
    )
    _validate_lfs_endpoint_configuration(
        root,
        lfsconfig_path,
        mirror_remote,
        lfs_url,
        write_lfsconfig=write_lfsconfig,
    )
    _git(root, ["lfs", "version"])
    _probe_worktree(root, ["lfs", "env"])
    actions: NestedStrList = [["lfs", "install", "--local"]]
    actions.append(
        ["config", "--replace-all", "remote.origin.url", github]
        if origin_defined
        else ["remote", "add", "origin", github]
    )
    actions.append(
        ["config", "--replace-all", f"remote.{mirror_remote}.url", gogs]
        if mirror_defined
        else ["remote", "add", mirror_remote, gogs]
    )
    actions.append(["config", "--replace-all", "remote.origin.pushurl", github])
    if combined_push:
        actions.append(["config", "--add", "remote.origin.pushurl", gogs])
    if write_lfsconfig:
        actions.append(
            ["config", "--file", lfsconfig_path, "--replace-all", "lfs.url", lfs_url]
        )
    else:
        for key, value in (
            ("lfs.url", lfs_url),
            ("lfs.pushurl", lfs_url),
            ("lfs.remote.autodetect", "false"),
            ("lfs.remote.searchall", "false"),
        ):
            actions.append(["config", "--local", "--replace-all", key, value])
    if ca_path:
        for setting, value in (("sslCAInfo", ca_path), ("sslVerify", "true")):
            actions.append(
                ["config", "--local", "--replace-all", f"http.{origin}/.{setting}", value]
            )
    if keyring_user:
        key = f"credential.{origin}"
        # Reset the inherited helper list before selecting the desktop keyring.
        actions.extend([
            ["config", "--local", "--replace-all", f"{key}.helper", ""],
            ["config", "--local", "--add", f"{key}.helper", "libsecret"],
            ["config", "--local", "--replace-all", f"{key}.username", keyring_user],
            ["config", "--local", "--replace-all", f"{key}.useHttpPath", "false"],
        ])
    actions.append(
        ["config", "--replace-all", f"remote.{mirror_remote}.pushurl", gogs]
    )
    actions.extend(["lfs", "track", pattern] for pattern in patterns)

    if not dry_run:
        for arguments in actions:
            _git(root, arguments)

    return {
        "repository": root,
        "filesystem": filesystem,
        "github_url": github,
        "gogs_url": gogs,
        "lfs_url": lfs_url,
        "mirror_remote": mirror_remote,
        "combined_push": combined_push,
        "write_lfsconfig": write_lfsconfig,
        "ca_cert": ca_path,
        "track_patterns": patterns,
        "dry_run": dry_run,
        "actions": [shlex.join(["git", "-C", root, *arguments]) for arguments in actions],
    }
