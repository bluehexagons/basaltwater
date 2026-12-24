from __future__ import annotations

import os
import grp
import ipaddress
import pwd
import shlex
import re
import stat
import tempfile
from collections.abc import Iterator
from contextlib import contextmanager
from typing import Any, Optional, cast

from common.storage_steps import assert_declared_storage_mount
from lib.atomic_io import write_text_atomic
from lib.config import SetupConfig
from lib.machine_state import can_manage_firewall
from lib.mount_utils import is_path_under_mnt, get_mount_ancestor
from lib.remote_utils import run, is_package_installed, is_service_active, missing_packages
from lib.setup_directories import directory_fd
from lib.ufw_ingress import verify_live_ufw_ingress
from lib.setup_rules.storage import validate_samba_share_specs
from lib.systemd_values import quote_unit_value
from lib.validators import validate_username
from smb.unix_accounts import is_share_identity


SMB_CONF_PATH = "/etc/samba/smb.conf"
MANAGED_SHARES_BEGIN = "# BEGIN basaltwater managed Samba shares"
MANAGED_SHARES_END = "# END basaltwater managed Samba shares"
SAMBA_FIREWALL_COMMENT_PREFIX = "basaltwater Samba 445/tcp source"
SAMBA_FAIL2BAN_JAIL_PATH = "/etc/fail2ban/jail.d/samba-auth.local"
SAMBA_FAIL2BAN_FILTER_PATH = "/etc/fail2ban/filter.d/samba-auth.conf"
SAMBA_REMOVED_GLOBAL_SETTINGS = ("null passwords",)
SAMBA_PASSWORD_SETTINGS = {"unix password sync": "no", "pam password change": "no"}


def parse_share_credentials(
    credential_specs: Optional[list[list[str]]]
) -> dict[str, str]:
    credentials: dict[str, str] = {}
    if not credential_specs:
        return credentials

    for credential_spec in credential_specs:
        if not credential_spec or len(credential_spec) < 2:
            raise ValueError(
                f"Credential spec requires: username password (got: {credential_spec})"
            )

        username = credential_spec[0].strip()
        password = credential_spec[1].strip()
        if not username:
            raise ValueError("Credential username must not be empty")

        credentials[username] = password

    return credentials


def _service_is_enabled(service: str) -> bool:
    result = run(f"systemctl is-enabled {shlex.quote(service)}", check=False, capture_output=True)
    return result.returncode == 0 and (getattr(result, "stdout", None) or "").strip() == "enabled"


def install_samba(config: SetupConfig) -> None:
    if missing := missing_packages(("samba", "samba-common-bin")):
        os.environ["DEBIAN_FRONTEND"] = "noninteractive"
        run(["apt-get", "install", "-y", "-qq", *missing])

    if not _service_is_enabled("smbd"):
        run("systemctl enable smbd")
    if not is_service_active("smbd"):
        run("systemctl start smbd")

    print("  ✓ Samba installed/updated and service started")


def _samba_firewall_status(kind: str) -> str:
    result = run(
        f"ufw status {kind}", check=False, capture_output=True,
        env={**os.environ, "LC_ALL": "C"},
    )
    if result.returncode != 0 or not isinstance(result.stdout, str):
        raise RuntimeError(f"Could not inspect Samba firewall policy (ufw status {kind})")
    if not re.search(r"^Status: active\s*$", result.stdout, re.MULTILINE):
        raise RuntimeError("Samba firewall policy requires active UFW; run base firewall setup first")
    return result.stdout


def _obsolete_samba_rules(status: str, desired_comments: set[str], *, restricted: bool) -> list[int]:
    """Select managed stale rules and the exact legacy broad port allows."""
    numbers = []
    for line in status.splitlines():
        match = re.match(r"^\[\s*(\d+)\]\s*(.*)", line.strip())
        if not match:
            continue
        rule, _, comment = match[2].partition("#")
        comment = comment.strip()
        stale = (
            comment.startswith(SAMBA_FIREWALL_COMMENT_PREFIX)
            and comment not in desired_comments
        )
        legacy = re.fullmatch(
            r"(139(?:/tcp)?|445/tcp)\s+(?:\(v6\)\s+)?ALLOW IN\s+Anywhere(?: \(v6\))?\s*",
            rule.strip(),
        )
        if stale or (legacy and (legacy[1].startswith("139") or restricted)):
            numbers.append(int(match[1]))
    return numbers


def _verify_samba_firewall(sources: list[str]) -> None:
    """Check effective defaults and all inbound allows affecting SMB."""
    from security.security_steps import _ufw_destination_allows_tcp

    status = _samba_firewall_status("verbose")
    if not re.search(r"^Default:\s+(?:deny|reject)\s+\(incoming\)", status, re.MULTILINE):
        raise RuntimeError("Samba firewall policy requires a deny or reject incoming default")
    if not sources:
        return
    networks = [ipaddress.ip_network(source, strict=False) for source in sources]
    for line in status.splitlines():
        match = re.match(r"^(.+?)\s+(?:ALLOW|LIMIT) IN\s+(.+?)(?:\s+#.*)?$", line.strip())
        if not match or not _ufw_destination_allows_tcp(match[1], 445):
            continue
        source = match[2].removesuffix(" (v6)").strip()
        if source == "Anywhere":
            source = "::/0" if "(v6)" in line else "0.0.0.0/0"
        try:
            allowed = ipaddress.ip_network(source, strict=False)
        except ValueError as exc:
            raise RuntimeError(f"Could not verify Samba UFW rule: {line.strip()}") from exc
        if allowed.is_loopback:
            continue
        if not any(allowed.version == desired.version and allowed.subnet_of(desired) for desired in networks):
            raise RuntimeError(f"Samba firewall still permits an unrequested source: {line.strip()}")
    verify_live_ufw_ingress({("tcp", 445): sources}, run)


def configure_samba_firewall(config: SetupConfig) -> None:
    if not can_manage_firewall(config.machine_type):
        print("  ✓ Skipping Samba guest firewall (container host must enforce access)")
        return

    sources = config.effective_samba_sources()
    # Inspect before adding anything. Inactive UFW cannot enumerate saved
    # rules, and reload alone does not establish that filtering is active.
    _samba_firewall_status("numbered")
    desired_comments: set[str] = set()
    if sources:
        for source in sources:
            comment = f"{SAMBA_FIREWALL_COMMENT_PREFIX} {source}"
            desired_comments.add(comment)
            result = run(
                "ufw allow from "
                f"{shlex.quote(source)} to any port 445 proto tcp "
                f"comment {shlex.quote(comment)}",
                check=False,
                capture_output=True,
            )
            if result.returncode != 0:
                raise RuntimeError(
                    f"Failed to restrict Samba to access source {source}"
                )
    else:
        result = run(
            "ufw allow 445/tcp comment 'Samba SMB'",
            check=False,
            capture_output=True,
        )
        if result.returncode != 0:
            raise RuntimeError("Failed to add Samba firewall rule for TCP 445")

    # UFW groups IPv4 before IPv6. Adding an IPv4 rule can renumber existing
    # IPv6 entries, so enumerate again after additions before deleting by index.
    status = _samba_firewall_status("numbered")
    stale_numbers = _obsolete_samba_rules(status, desired_comments, restricted=bool(sources))
    for number in sorted(stale_numbers, reverse=True):
        result = run(f"ufw --force delete {number}", check=False, capture_output=True)
        if result.returncode != 0:
            raise RuntimeError(f"Failed to remove obsolete Samba firewall rule {number}")

    reload_result = run("ufw reload", check=False, capture_output=True)
    if reload_result.returncode != 0:
        raise RuntimeError("Failed to reload UFW after Samba rule reconciliation")
    final_status = _samba_firewall_status("numbered")
    if _obsolete_samba_rules(final_status, desired_comments, restricted=bool(sources)):
        raise RuntimeError("Obsolete Samba firewall rules remain after reconciliation")
    comments = {line.partition("#")[2].strip() for line in final_status.splitlines() if "#" in line}
    if not desired_comments <= comments:
        raise RuntimeError("Requested Samba firewall rules are missing after reconciliation")
    _verify_samba_firewall(sources)
    if sources:
        print(
            "  ✓ Firewall restricts Samba (445/tcp) to "
            + ", ".join(sources)
        )
    else:
        print("  ✓ Firewall configured for Samba (445/tcp)")


def parse_share_spec(
    share_spec: Optional[list[str]],
    credentials: Optional[dict[str, str]] = None,
    *,
    require_passwords: bool = True,
) -> dict[str, Any]:
    if not require_passwords and credentials:
        raise ValueError("Access-only share changes must not include credentials")
    if not share_spec or len(share_spec) < 4:
        raise ValueError("Share spec requires: access_type share_name paths users")
    
    access_type = share_spec[0]
    if access_type not in ["read", "write"]:
        raise ValueError(f"Invalid access type: {access_type}. Must be 'read' or 'write'")
    
    share_name = share_spec[1]
    paths_str = share_spec[2]
    users_str = share_spec[3]
    
    paths = [p.strip() for p in paths_str.split(',') if p.strip()]
    if len(paths) > 1:
        raise ValueError("Samba shares support exactly one path; create one --share per directory")
    
    users: list[dict[str, str]] = []
    for user_spec in users_str.split(','):
        user_spec = user_spec.strip()
        if not user_spec:
            continue
        if not require_passwords:
            if ':' in user_spec:
                raise ValueError("Access-only share changes require usernames without passwords")
            username, password = user_spec, ""
        elif ':' in user_spec:
            username, password = user_spec.split(':', 1)
        elif credentials and user_spec in credentials:
            username = user_spec
            password = credentials[user_spec]
        else:
            raise ValueError(
                f"Missing credential for share user: {user_spec}. "
                "Use 'username:password' or provide --credential USERNAME PASSWORD"
            )
        users.append({'username': username.strip(), 'password': password.strip()})
    
    return {
        'access_type': access_type,
        'share_name': share_name,
        'paths': paths,
        'users': users
    }


def validate_samba_share_credentials(config: SetupConfig) -> None:
    if not config.samba_shares:
        return

    credentials = parse_share_credentials(config.share_credentials)
    for share_spec in config.samba_shares:
        parse_share_spec(share_spec, credentials)


def create_samba_user(username: str, password: str) -> None:
    if not validate_username(username):
        raise ValueError("Invalid Samba username")
    safe_username = shlex.quote(username)
    
    if _share_identity(username) is None:
        run(f"useradd -M -s /usr/sbin/nologin -p '!' -K UID_MIN=1000 -K UID_MAX=65533 -- {safe_username}")
        if _share_identity(username) is None:
            raise RuntimeError(f"Could not verify new Samba Unix account: {username}")
        print(f"  Created system user: {username}")
    
    result = run(f"pdbedit -L {safe_username}", check=False)
    if result.returncode != 0:
        run(
            f"smbpasswd -a -s {safe_username}",
            input_data=f"{password}\n{password}\n",
        )
        print(f"  Created Samba user: {username}")
    else:
        run(
            f"smbpasswd -s {safe_username}",
            input_data=f"{password}\n{password}\n",
        )
        print(f"  Updated Samba user password: {username}")
    
    run(f"smbpasswd -e {safe_username}")


def _share_identity(username: str) -> pwd.struct_passwd | None:
    try:
        account = pwd.getpwnam(username)
    except KeyError:
        return None
    if account.pw_name != username or not is_share_identity(account):
        raise ValueError(f"Samba share user must be a regular, unprivileged Unix identity: {username}")
    return account


def _mount_id(descriptor: int) -> int:
    with open(f"/proc/self/fdinfo/{descriptor}", encoding="ascii") as info:
        for line in info:
            if line.startswith("mnt_id:"):
                return int(line.partition(":")[2])
    raise RuntimeError("Cannot determine mount boundary for Samba permission reconciliation")


def _reconcile_share_permissions(path: str, gid: int, *, writable: bool) -> None:
    """Change only pinned files and directories on the share root's mount."""
    skipped = 0

    def walk(descriptor: int) -> None:
        nonlocal skipped
        info = os.fstat(descriptor)
        if info.st_dev != root_device or _mount_id(descriptor) != root_mount:
            skipped += 1
            return
        directory = stat.S_ISDIR(info.st_mode)
        if not directory and not stat.S_ISREG(info.st_mode):
            return
        pinned = f"/proc/self/fd/{descriptor}"
        mode = stat.S_IMODE(info.st_mode) | stat.S_IRGRP
        if directory or mode & 0o111:
            mode |= stat.S_IXGRP
        if directory:
            mode |= stat.S_ISGID
        mode = mode | stat.S_IWGRP if writable else mode & ~stat.S_IWGRP
        if info.st_gid != gid:
            os.chown(pinned, -1, gid)
            if not directory:
                mode &= ~((stat.S_ISUID | stat.S_ISGID) & ~os.stat(pinned).st_mode)
        # chown can clear set-ID bits even when the calculated mode matched.
        if info.st_gid != gid or mode != stat.S_IMODE(info.st_mode):
            os.chmod(pinned, mode)
        if directory:
            with os.scandir(pinned) as entries:
                for entry in entries:
                    try:
                        child = os.open(entry.name, os.O_PATH | os.O_NOFOLLOW | os.O_CLOEXEC,
                                        dir_fd=descriptor)
                    except FileNotFoundError:
                        continue
                    try:
                        walk(child)
                    finally:
                        os.close(child)

    with directory_fd(path, create=True) as root:
        root_device = os.fstat(root).st_dev
        root_mount = _mount_id(root)
        walk(root)
    if skipped:
        print(f"  Skipped {skipped} nested mount point(s) below {path}")


def _get_veto_dirs_for_share(share_path: str, config: SetupConfig) -> list[str]:
    """Determine which internal directories should be hidden from a Samba share.
    
    Checks scrub specs to find database directories that are subdirectories of
    the share path. These should be hidden from Samba clients via veto files.
    
    Args:
        share_path: The primary path of the Samba share
        config: SetupConfig with scrub_specs
        
    Returns:
        List of directory basenames to veto (e.g. ['.pardatabase'])
    """
    veto_dirs: list[str] = []
    
    if not config.scrub_specs:
        return veto_dirs
    
    normalized_share = os.path.normpath(share_path)
    
    for spec in config.scrub_specs:
        if len(spec) < 2:
            continue
        scrub_dir = os.path.normpath(spec[0])
        db_path = spec[1]
        
        # Only relevant if the scrub directory matches or is under the share path
        if scrub_dir != normalized_share and not scrub_dir.startswith(normalized_share + '/'):
            continue
        
        # Resolve relative database path against the scrub directory
        if not db_path.startswith('/'):
            resolved_db = os.path.normpath(os.path.join(scrub_dir, db_path))
        else:
            resolved_db = os.path.normpath(db_path)
        
        # Check if the resolved database path is under the share path
        if resolved_db.startswith(normalized_share + '/'):
            # Extract the directory basename relative to share
            relative = os.path.relpath(resolved_db, normalized_share)
            # Only veto top-level directories within the share
            top_level = relative.split('/')[0]
            if top_level and top_level not in veto_dirs:
                veto_dirs.append(top_level)
    
    return veto_dirs


def _prepare_samba_share(
    config: SetupConfig,
    share_config: dict[str, Any],
    *,
    provision_users: bool = True,
) -> tuple[str, str]:
    """Provision one share's users, group, path, and return its config section."""

    share_name = cast(str, share_config["share_name"])
    access_type = cast(str, share_config["access_type"])
    primary_path = cast(list[str], share_config["paths"])[0]
    users = cast(list[dict[str, str]], share_config["users"])

    if is_path_under_mnt(primary_path):
        mount_ancestor = get_mount_ancestor(primary_path)
        if not mount_ancestor:
            raise RuntimeError(
                f"Share path {primary_path} is under /mnt but no mounted filesystem found. "
                f"Is the drive mounted?"
            )
    group_name = f"smb_{share_name}_{access_type}"
    safe_group = shlex.quote(group_name)

    result = run(f"getent group {safe_group}", check=False)
    if result.returncode != 0:
        run(f"groupadd {safe_group}")
        print(f"  Created group: {group_name}")

    if provision_users:
        for user_info in users:
            create_samba_user(user_info['username'], user_info['password'])

    member_list = ",".join(user_info["username"] for user_info in users)
    run(f"gpasswd -M {shlex.quote(member_list)} {safe_group}")
    print(f"  Reconciled {len(users)} member(s) in group {group_name}")

    _reconcile_share_permissions(primary_path, grp.getgrnam(group_name).gr_gid, writable=access_type == "write")

    print(f"  Set {'write' if access_type == 'write' else 'read-only'} permissions on {primary_path}")

    section_marker = f"[{share_name}_{access_type}]"

    share_lines = [
        section_marker,
        f"   comment = {share_name} ({access_type})",
        f"   path = {primary_path}",
        f"   valid users = @{group_name}",
        "   browseable = yes",
        f"   read only = {'yes' if access_type == 'read' else 'no'}",
    ]

    if access_type == "write":
        share_lines.append(f"   write list = @{group_name}")

    share_lines.extend([
        f"   create mask = {'0644' if access_type == 'read' else '0664'}",
        f"   directory mask = {'0755' if access_type == 'read' else '0775'}",
        f"   force group = {group_name}",
    ])

    # Veto internal directories that should not be visible to Samba clients.
    # Detect scrub database directories that fall within this share's path.
    veto_dirs = _get_veto_dirs_for_share(primary_path, config)
    if veto_dirs:
        # Samba's `veto files` syntax uses the first character as the
        # separator and matches against the on-disk filename verbatim
        # (with `*`/`?` globbing). Use the actual directory names from
        # disk; do not synthesise a leading dot, which would otherwise
        # make patterns like `.subdir` fail to match a directory named
        # `subdir`.
        veto_pattern = "/" + "/".join(veto_dirs) + "/"
        share_lines.append(f"   veto files = {veto_pattern}")
        share_lines.append("   delete veto files = no")
        print(f"  Hiding internal directories from share: {', '.join(veto_dirs)}")

    return group_name, "\n".join(share_lines) + "\n"


def _managed_share_group(section: str) -> Optional[str]:
    """Return the managed group for a Basaltwater-generated share section."""

    header_match = re.match(r"(?m)^[ \t]*\[([^\]\r\n]+)\]", section)
    if not header_match:
        return None
    section_name = header_match.group(1)
    expected_group = f"smb_{section_name}"
    settings = dict(
        (key.lower(), value.strip())
        for key, value in re.findall(
            r"(?m)^[ \t]*([^#;=\r\n]+?)[ \t]*=[ \t]*([^\r\n]*)$",
            section,
        )
    )
    if (
        settings.get("valid users") == f"@{expected_group}"
        and settings.get("force group") == expected_group
    ):
        return expected_group
    return None


def _remove_managed_share_sections(content: str) -> tuple[str, set[str]]:
    """Remove current and legacy basaltwater-managed share sections."""

    managed_groups: set[str] = set()
    block_pattern = re.compile(
        r"(?ms)^[ \t]*" + re.escape(MANAGED_SHARES_BEGIN) + r"[ \t]*\r?\n"
        r".*?^[ \t]*" + re.escape(MANAGED_SHARES_END) + r"[ \t]*(?:\r?\n|\Z)"
    )
    for block in block_pattern.findall(content):
        for section in re.findall(r"(?ms)^[ \t]*\[[^\]\r\n]+\].*?(?=^[ \t]*\[|\Z)", block):
            group_name = _managed_share_group(section)
            if group_name:
                managed_groups.add(group_name)
    content = block_pattern.sub("", content)

    section_pattern = re.compile(r"(?ms)^[ \t]*\[[^\]\r\n]+\].*?(?=^[ \t]*\[|\Z)")

    def remove_legacy(match: re.Match[str]) -> str:
        group_name = _managed_share_group(match.group(0))
        if not group_name:
            return match.group(0)
        managed_groups.add(group_name)
        return ""

    return section_pattern.sub(remove_legacy, content).rstrip(), managed_groups


def _require_existing_samba_users(share_configs: list[dict[str, Any]]) -> None:
    """Check every account before an access-only edit changes any share."""
    usernames = sorted({user["username"] for share in share_configs for user in share["users"]})
    for username in usernames:
        account = _share_identity(username)
        if account is None:
            raise ValueError(f"Share user has no Unix account: {username}")
        result = run(
            f"pdbedit -L -u {shlex.quote(username)}", check=False, capture_output=True,
            env={**os.environ, "LC_ALL": "C"},
        )
        # pdbedit may succeed with no matching record. Match both name and UID,
        # without requesting the password-hash listing (-w).
        if (result.returncode != 0 or not isinstance(result.stdout, str)
                or not any(line.split(":", 2)[:2] == [username, str(account.pw_uid)]
                           for line in result.stdout.splitlines())):
            raise ValueError(f"Share user has no matching Samba account: {username}")


def preflight_samba_shares(
    config: SetupConfig, *, preserve_accounts: bool = False, **_: Any,
) -> list[dict[str, Any]]:
    """Validate every declaration, mount and existing access-only account."""

    if preserve_accounts:
        validate_samba_share_specs(config.samba_shares, config.share_credentials, require_passwords=False)
    else:
        validate_samba_share_specs(config.samba_shares, config.share_credentials)
    credentials = parse_share_credentials(config.share_credentials)
    share_configs = [
        parse_share_spec(share_spec, credentials, require_passwords=not preserve_accounts)
        for share_spec in config.samba_shares or []
    ]

    if not os.path.exists(SMB_CONF_PATH):
        raise RuntimeError("Samba is not installed; run setup with --samba first")

    for share_config in share_configs:
        for share_path in cast(list[str], share_config["paths"]):
            if share_path != "/" + os.path.normpath(share_path).lstrip("/"):
                raise ValueError(f"Samba share path must be normalized: {share_path}")
            if os.path.realpath(share_path) != os.path.abspath(share_path):
                raise RuntimeError(f"Refusing symlinked Samba share path: {share_path}")
            assert_declared_storage_mount(config, share_path)
            if is_path_under_mnt(share_path) and not get_mount_ancestor(share_path):
                raise RuntimeError(f"No mounted filesystem found for Samba share: {share_path}")
    if preserve_accounts:
        _require_existing_samba_users(share_configs)
    else:
        for username in sorted({user["username"] for share in share_configs for user in share["users"]}):
            _share_identity(username)
    return share_configs


def reconcile_samba_shares(
    config: SetupConfig, *, preserve_accounts: bool = False, **_: Any,
) -> None:
    """Reconcile shares; access-only edits preserve passwords and account flags.

    The default setup path provisions accounts from resolved credentials.
    ``preserve_accounts`` instead accepts only bare, already provisioned users.
    Its account and mount preflight finishes before any share is changed.
    """
    share_configs = preflight_samba_shares(config, preserve_accounts=preserve_accounts)
    desired_groups: set[str] = set()
    sections: list[str] = []
    for share_config in share_configs:
        group_name, section = _prepare_samba_share(config, share_config, provision_users=not preserve_accounts)
        desired_groups.add(group_name)
        sections.append(section)

    with open(SMB_CONF_PATH, "r", encoding="utf-8") as file_obj:
        previous_content = file_obj.read()
    unmanaged_content, previous_groups = _remove_managed_share_sections(previous_content)

    managed_block = ""
    if sections:
        managed_block = (
            f"{MANAGED_SHARES_BEGIN}\n"
            + "\n".join(sections)
            + f"{MANAGED_SHARES_END}\n"
        )
    desired_content = unmanaged_content
    if managed_block:
        desired_content += ("\n\n" if desired_content else "") + managed_block
    elif desired_content:
        desired_content += "\n"

    # Local-fs ordering alone does not require nofail data mounts to succeed.
    # Keep smbd from exporting an underlying boot-disk directory at startup.
    paths = sorted({path for share in share_configs for path in share["paths"]})
    if config.samba_metadata_cache:
        paths.append(config.samba_metadata_cache)
    dropin = "/etc/systemd/system/smbd.service.d/basaltwater-storage.conf"
    with _validated_smb_config(SMB_CONF_PATH, previous_content, desired_content) as changed:
        if paths:
            content = "[Unit]\nRequiresMountsFor=" + " ".join(map(quote_unit_value, paths)) + "\n"
            run("install -d -m 0755 /etc/systemd/system/smbd.service.d")
            run(f"printf %s {shlex.quote(content)} > {shlex.quote(dropin)}")
        else:
            run(f"rm -f -- {shlex.quote(dropin)}")
        run("systemctl daemon-reload")
        if changed:
            run("systemctl reload smbd")

    if changed:
        print(f"  ✓ Reconciled {len(sections)} Samba share(s)")
    else:
        print(f"  ✓ {len(sections)} Samba share(s) already up to date")

    for obsolete_group in sorted(previous_groups - desired_groups):
        run(f"groupdel {shlex.quote(obsolete_group)}", check=False)


SAMBA_GLOBAL_HARDENED_SETTINGS: dict[str, str] = {
    # Pin to SMB3+ everywhere. SMB2 is allowed only by Vista/Server 2008.
    # Current Linux kernels, macOS, and Windows 8+ all speak SMB3.
    "server min protocol": "SMB3",
    "client min protocol": "SMB3",
    # Mandate signing and encryption to prevent tampering / sniffing on
    # the wire. Both are SMB3 features and should "just work" against
    # current Linux/macOS/Windows clients.
    "server signing": "mandatory",
    "client signing": "mandatory",
    "smb encrypt": "required",
    # Disable NetBIOS name service in Samba's configuration. The nmbd unit is
    # managed separately because package defaults can start it independently.
    "disable netbios": "yes",
    # Do not expose the legacy SMB-over-NetBIOS listener on TCP 139.
    "smb ports": "445",
    "workgroup": "WORKGROUP",
    "server string": "Samba Server",
    # Per-machine log files following the upstream `log.%m` template so
    # that the fail2ban `log.*` glob actually catches them; the previous
    # `%m.log` template produced names like `BUILDPC.log` that the glob
    # would not match.
    "log file": "/var/log/samba/log.%m",
    "max log size": "50",
    "log level": "1 auth:3",
    "security": "user",
    "map to guest": "Never",
    "guest account": "nobody",
    "restrict anonymous": "2",
    "obey pam restrictions": "yes",
    **SAMBA_PASSWORD_SETTINGS,
    # This cache contains disposable Samba TDB metadata, not share contents.
    # Keep an explicit default so clearing a custom SSD-backed path reliably
    # reconciles the service back to the distro location.
    "cache directory": "/var/cache/samba",
}


# Modern smbd (4.x) emits a single structured "Auth:" line for every
# authentication attempt that includes both the NT_STATUS_* result and
# `remote host [ipv4:<addr>:<port>]` / `[ipv6:[<addr>]:<port>]`. The
# filter targets only failure statuses so successful logins are not
# counted toward the ban threshold.
SAMBA_FAIL2BAN_FILTER = """[INCLUDES]
before = common.conf

[Definition]
_daemon = smbd
failregex = ^.*Auth: .*status \\[NT_STATUS_(?:WRONG_PASSWORD|NO_SUCH_USER|ACCOUNT_(?:DISABLED|LOCKED_OUT|RESTRICTION)|LOGON_FAILURE|ACCESS_DENIED)\\].*remote host \\[ipv[46]:?<HOST>(?::\\d+)?\\]
ignoreregex =

[Init]
journalmatch = _SYSTEMD_UNIT=smbd.service
"""


# 445/tcp only — port 139 is no longer opened by configure_samba_firewall.
SAMBA_FAIL2BAN_JAIL = """[samba-auth]
enabled = true
port = 445
protocol = tcp
filter = samba-auth
logpath = /var/log/samba/log.smbd
          /var/log/samba/log.*
backend = auto
maxretry = 5
bantime = 3600
findtime = 600
"""


@contextmanager
def _validated_smb_config(
    smb_conf: str,
    previous_content: str,
    desired_content: str,
    *,
    verify_password_policy: bool = False,
) -> Iterator[bool]:
    """Validate off-line, publish atomically, and restore on activation failure.

    The caller owns activation inside the context. Restoring the old bytes
    also makes a subsequent attempt retry validation and the Samba reload.
    Accounts, share permissions and the systemd drop-in are outside rollback.
    """
    if desired_content == previous_content:
        if verify_password_policy:
            _verify_password_policy(smb_conf)
        yield False
        return

    metadata = os.stat(smb_conf)
    with tempfile.NamedTemporaryFile(
        mode="w", encoding="utf-8", dir=os.path.dirname(smb_conf),
        prefix=".smb.conf-", suffix=".candidate",
    ) as candidate:
        candidate.write(desired_content)
        candidate.flush()
        os.fsync(candidate.fileno())
        result = run(
            f"testparm -s {shlex.quote(candidate.name)}",
            check=False, capture_output=True,
        )
        if result.returncode != 0:
            if result.stderr:
                print(f"  Error: {result.stderr[:200]}")
            raise RuntimeError("Samba configuration validation failed")
        if verify_password_policy:
            _verify_password_policy(candidate.name)

    attributes = dict(mode=stat.S_IMODE(metadata.st_mode), uid=metadata.st_uid, gid=metadata.st_gid)
    try:
        write_text_atomic(smb_conf, desired_content, **attributes)
        yield True
    except BaseException:
        # Include interruptions and post-rename sync errors: publication may
        # already have happened even when the atomic writer raises.
        write_text_atomic(smb_conf, previous_content, **attributes)
        raise


def _render_hardened_global_settings(
    content: str,
    settings: Optional[dict[str, str]] = None,
) -> str:
    """Update only the [global] section while preserving all share settings."""

    desired_settings = settings or SAMBA_GLOBAL_HARDENED_SETTINGS

    section_pattern = re.compile(
        r"(?ims)^(?P<header>[ \t]*\[global\][^\r\n]*)(?:\r?\n|$)"
        r"(?P<body>.*?)(?=^[ \t]*\[[^\]\r\n]+\][^\r\n]*(?:\r?\n|$)|\Z)"
    )
    match = section_pattern.search(content)
    hardened_lines = "".join(
        f"   {key} = {value}\n"
        for key, value in desired_settings.items()
    )

    if not match:
        return "[global]\n" + hardened_lines + "\n" + content

    body = match.group("body")
    # Samba 4.21 warns for the old `null passwords` setting even when it is
    # set to `no`. Authentication is already fail-closed through `map to
    # guest = Never`, so remove the obsolete option from managed globals.
    for key in (*desired_settings, *SAMBA_REMOVED_GLOBAL_SETTINGS):
        setting_pattern = re.compile(
            r"(?im)^[ \t]*" + r"[ \t]+".join(map(re.escape, key.split()))
            + r"[ \t]*=[^\r\n]*(?:\r?\n|$)"
        )
        body = setting_pattern.sub("", body)

    desired_section = match.group("header") + "\n" + hardened_lines + body
    return content[:match.start()] + desired_section + content[match.end():]


def _verify_password_policy(path: str) -> None:
    for key in SAMBA_PASSWORD_SETTINGS:
        result = run(
            f"testparm --suppress-prompt --parameter-name={shlex.quote(key)} {shlex.quote(path)}",
            check=False, capture_output=True, env={**os.environ, "LC_ALL": "C"},
        )
        if result.returncode != 0 or str(result.stdout).strip().lower() != "no":
            raise RuntimeError(f"Samba must have effective '{key} = no'; check local overrides")


def _activate_password_policy(previous: str, desired: str, *, full_setup: bool) -> None:
    with _validated_smb_config(SMB_CONF_PATH, previous, desired, verify_password_policy=True):
        if full_setup:
            run("systemctl disable --now nmbd")
        # An interrupted publication can leave the file hardened while the
        # running daemon still uses the old policy, including existing sessions.
        run("systemctl restart smbd")


def harden_samba_password_policy() -> None:
    """Bring share-only updates to the same password policy as full setup."""
    with open(SMB_CONF_PATH, encoding="utf-8") as stream:
        previous = stream.read()
    desired = _render_hardened_global_settings(previous, SAMBA_PASSWORD_SETTINGS)
    _activate_password_policy(previous, desired, full_setup=False)


def configure_samba_global_settings(config: SetupConfig) -> None:
    smb_conf = SMB_CONF_PATH
    cache_path = config.samba_metadata_cache or "/var/cache/samba"
    settings = dict(SAMBA_GLOBAL_HARDENED_SETTINGS)
    settings["cache directory"] = cache_path

    assert_declared_storage_mount(config, cache_path)
    run(
        "install -d -m 0750 -o root -g root -- "
        f"{shlex.quote(cache_path)}"
    )
    
    if not os.path.exists(smb_conf):
        run(f"touch {shlex.quote(smb_conf)}")
    
    with open(smb_conf, 'r') as f:
        content = f.read()
    
    desired_content = _render_hardened_global_settings(content, settings)
    _activate_password_policy(content, desired_content, full_setup=True)
    print("  ✓ Updated global Samba configuration with security hardening")



def configure_samba_fail2ban(config: SetupConfig) -> None:
    jail_path = SAMBA_FAIL2BAN_JAIL_PATH
    filter_path = SAMBA_FAIL2BAN_FILTER_PATH

    if not can_manage_firewall(config.machine_type):
        removed_managed_config = False
        for path in (jail_path, filter_path):
            if not os.path.exists(path):
                continue
            try:
                os.remove(path)
                removed_managed_config = True
            except OSError as exc:
                print(f"  ⚠ Could not remove container-inapplicable {path}: {exc}")

        if removed_managed_config and is_package_installed("fail2ban"):
            result = run(
                "systemctl try-restart fail2ban",
                check=False,
                capture_output=True,
            )
            if result.returncode != 0:
                print("  ⚠ Could not unload the old Samba fail2ban jail")
        print("  ✓ Samba fail2ban skipped (container cannot enforce firewall bans)")
        return

    # Older versions of this tool wrote /etc/fail2ban/jail.d/samba.local and
    # /etc/fail2ban/filter.d/samba.conf. The latter clobbered the distro
    # filter shipped by the fail2ban package (a dpkg conffile), which is
    # both rude and confusing on upgrades. Remove the legacy files so the
    # distro-shipped samba filter is restored on next package install.
    legacy_files = [
        "/etc/fail2ban/jail.d/samba.local",
        "/etc/fail2ban/filter.d/samba.conf",
    ]
    for path in legacy_files:
        if os.path.exists(path):
            try:
                os.remove(path)
            except OSError:
                pass

    if not is_package_installed("fail2ban"):
        os.environ["DEBIAN_FRONTEND"] = "noninteractive"
        run("apt-get install -y -qq fail2ban")

    # Modern smbd (4.x) emits a single structured "Auth:" line for every
    # authentication attempt that includes both the NT_STATUS_* result and
    # `remote host [ipv4:<addr>:<port>]` / `[ipv6:[<addr>]:<port>]`. The
    # filter targets only failure statuses so successful logins are not
    # counted toward the ban threshold.
    fail2ban_samba_filter = SAMBA_FAIL2BAN_FILTER

    # 445/tcp only — port 139 is no longer opened by configure_samba_firewall.
    fail2ban_samba_jail = SAMBA_FAIL2BAN_JAIL

    os.makedirs("/etc/fail2ban/filter.d", exist_ok=True)
    os.makedirs("/etc/fail2ban/jail.d", exist_ok=True)

    with open(filter_path, "w") as f:
        f.write(fail2ban_samba_filter)

    with open(jail_path, "w") as f:
        f.write(fail2ban_samba_jail)

    if not _service_is_enabled("fail2ban"):
        run("systemctl enable fail2ban")
    run("systemctl restart fail2ban")

    print("  ✓ fail2ban configured for Samba (5 failed attempts = 1 hour ban)")
