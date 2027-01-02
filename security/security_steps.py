"""Security hardening steps."""

from __future__ import annotations

import glob
import ipaddress
import json
import os
import re
import shlex
import shutil
import stat
import time
from pathlib import Path
from urllib.parse import quote

from common.build_ssh_admission import (
    SSH_ADMISSION_LOCK_DIR,
    admission_content,
    build_host_recovery_groups,
    cleanup_legacy_ssh_admission_lock,
    managed_transport_groups,
    ssh_admission_lock,
)
from lib.atomic_io import write_json_atomic, write_text_atomic
from lib.audit_rules import audit_permission_syscalls
from lib.auth_failure_bans import reconcile_fail2ban_jails
from lib.command_results import command_error
from lib.maintenance_systemd import batch_maintenance_timers, configure_maintenance_timer
from lib.kernel_restart import install_kernel_restart_hook
from lib.config import SetupConfig
from lib.maintenance_defaults import APT_LOCK_OPTIONS, JOURNAL_MAX_USE
from lib.machine_state import (
    STATE_DIR,
    auditd_managed_system_type,
    can_manage_auditd,
    can_manage_firewall,
    can_manage_mdns,
    can_manage_system_services,
    can_modify_kernel,
    can_restart_system,
    is_container,
    is_hardware,
    is_vm,
)
from lib.remote_utils import is_dry_run, missing_packages, run
from lib.ufw_ingress import verify_live_ufw_ingress
from lib.validation import (
    validate_filesystem_path,
    validate_network_ip,
    validate_network_ip_or_cidr,
)
from lib.validators import validate_ip_address, validate_username

_JOURNAL_CONF_DIR = "/etc/systemd/journald.conf.d"
_JOURNAL_CONF_FILE = f"{_JOURNAL_CONF_DIR}/basaltwater.conf"
_SSHD_DROPIN_DIR = "/etc/ssh/sshd_config.d"
_SSH_ADMISSION_LOCK_DIR = SSH_ADMISSION_LOCK_DIR
_SSHD_CONFIG = "/etc/ssh/sshd_config"
_SSHD_DROPIN_FILE = f"{_SSHD_DROPIN_DIR}/00-basaltwater-hardening.conf"
_LEGACY_SSHD_DROPIN_FILE = f"{_SSHD_DROPIN_DIR}/99-basaltwater-hardening.conf"
_SSHD_RUNTIME_DIR = "/run/sshd"
_SSHD_ENVIRONMENT_FILE = Path("/etc/default/ssh")
_SSH_MATCH_REQUIRED = {
    "passwordauthentication": {"no"},
    "kbdinteractiveauthentication": {"no"},
    "challengeresponseauthentication": {"no"},
    "pubkeyauthentication": {"yes"},
    "permitrootlogin": {"prohibit-password", "without-password"},
    "authenticationmethods": {"publickey"},
    "permitemptypasswords": {"no"},
    "x11forwarding": {"no"},
    "disableforwarding": {"yes"},
    "permituserrc": {"no"},
    "allowgroups": set(),
    "denygroups": set(),
    "allowusers": set(),
    "denyusers": set(),
}
_SYSCTL_HARDENING_FILE = "/etc/sysctl.d/99-security-hardening.conf"
_FAIL2BAN_SSHD_JAIL = "/etc/fail2ban/jail.d/sshd.local"
_FAIL2BAN_XRDP_JAIL = "/etc/fail2ban/jail.d/xrdp.local"
_FAIL2BAN_XRDP_FILTER = "/etc/fail2ban/filter.d/xrdp.conf"
_FAIL2BAN_MANAGED_MARKER = "# Managed by Basaltwater\n"
_FAIL2BAN_LEGACY_XRDP_JAIL = """[xrdp]
enabled = true
port = 3389
protocol = tcp
filter = xrdp
logpath = /var/log/xrdp-sesman.log
           /var/log/xrdp.log
maxretry = 3
bantime = 3600
findtime = 600
"""
_AUDIT_RULES_FILE = "/etc/audit/rules.d/99-basaltwater.rules"
_FAILLOCK_CONF = "/etc/security/faillock.conf"
_PAM_FAILLOCK_PROFILE = "/usr/share/pam-configs/faillock-basaltwater"
_PAM_COMMON_AUTH = "/etc/pam.d/common-auth"
_ISSUE_BANNER = "Authorized access only. All activity is monitored and logged.\n"
_SECURITY_MONITOR_SCRIPT = "/opt/basaltwater/security/service_tools/security_monitor.py"
_SECURITY_MONITOR_STATE = os.path.join(STATE_DIR, "security_monitor_state.json")
_SSH_RULE_COMMENT_PREFIX = "basaltwater SSH"
_LEGACY_CLOUDFLARE_SSH_COMMENT_PREFIX = "basaltwater cloudflare ssh"
_RDP_RULE_COMMENT_PREFIX = "basaltwater RDP"
_WEB_RULE_COMMENT_PREFIX = "basaltwater web TCP"
_MDNS_RULE_COMMENT_PREFIX = "basaltwater mDNS UDP"
_PROXMOX_MANAGEMENT_COMMENT_PREFIX = "basaltwater access source"
_UFW_NUMBERED_RULE_RE = re.compile(r"^\[\s*(\d+)\]")
_UFW_PARSED_RULE_RE = re.compile(
    r"^\[\s*(\d+)\]\s+(.+?)\s+(ALLOW|DENY|REJECT|LIMIT)\s+(IN|OUT|FWD)\s+(.+?)\s*$"
)
_PAM_AUTH_LINE = re.compile(r"^-?auth\s+(\[[^\]]+\]|\S+)\s+(\S+)(?:\s+(.*))?$")
_APPARMOR_USERNS_PROFILE = "/etc/apparmor.d/unprivileged_userns"
_APPARMOR_PROFILES_PATH = "/sys/kernel/security/apparmor/profiles"
_APPARMOR_USERNS_RESTRICTION = (
    "/proc/sys/kernel/apparmor_restrict_unprivileged_userns"
)
_APT_GET = f"apt-get {shlex.join(APT_LOCK_OPTIONS)}"


def _service_is_enabled(service: str) -> bool:
    """Return True only when systemd confirms persistent enablement."""
    result = run(
        f"systemctl is-enabled {shlex.quote(service)}",
        check=False,
        capture_output=True,
    )
    return result.returncode == 0 and (getattr(result, "stdout", None) or "").strip() == "enabled"


def _service_is_active(service: str) -> bool:
    """Return True only when systemd reports the unit active."""
    result = run(
        f"systemctl is-active {shlex.quote(service)}",
        check=False,
        capture_output=True,
    )
    return result.returncode == 0 and (getattr(result, "stdout", None) or "").strip() == "active"


def _parse_ufw_numbered(stdout: str) -> list[tuple[int, str, str, str, str]]:
    """Parse numbered UFW rules into (number, to, action, source, comment)."""
    entries: list[tuple[int, str, str, str, str]] = []
    for line in stdout.splitlines():
        body, has_comment, raw_comment = line.partition("#")
        match = _UFW_PARSED_RULE_RE.match(body.strip())
        if not match:
            continue
        number = int(match.group(1))
        to_spec = match.group(2).strip()
        action = f"{match.group(3)} {match.group(4)}"
        from_spec = match.group(5).strip()
        comment = raw_comment.strip() if has_comment else ""
        entries.append((number, to_spec, action, from_spec, comment))
    return entries


def _ufw_has_matching_source_rule(
    entries: list[tuple[int, str, str, str, str]],
    *,
    port: int,
    proto: str,
    action: str,
    source: str,
    comment: str,
) -> bool:
    if not entries:
        return False
    expected_net = ipaddress.ip_network(source, strict=False)
    expected_to = {f"{port}/{proto}", f"{port}/{proto} (v6)"}
    expected_action = f"{action} IN"
    for _number, to_spec, rule_action, from_spec, rule_comment in entries:
        if rule_comment != comment or rule_action != expected_action or to_spec not in expected_to:
            continue
        try:
            rule_net = ipaddress.ip_network(from_spec.removesuffix(" (v6)").strip(), strict=False)
        except ValueError:
            continue
        if rule_net.version == expected_net.version and rule_net == expected_net:
            return True
    return False


def _ufw_has_broad_rule(
    entries: list[tuple[int, str, str, str, str]],
    *,
    port: int,
    proto: str,
    actions: tuple[str, ...],
) -> bool:
    if not entries:
        return True
    targets = {f"{port}/{proto}", str(port)}
    if port == 22 and proto == "tcp":
        targets.update({"OpenSSH", "ssh"})
    for _number, to_spec, rule_action, from_spec, _comment in entries:
        if rule_action not in actions:
            continue
        if from_spec.split()[0] != "Anywhere":
            continue
        if to_spec.removesuffix(" (v6)").strip() in targets:
            return True
    return False


def _ufw_has_global_rule(
    entries: list[tuple[int, str, str, str, str]],
    *,
    port: int,
    proto: str,
    action: str,
    comment: str,
) -> bool:
    if not entries:
        return False
    expected_action = f"{action} IN"
    has_v6_rules = any("(v6)" in to_spec or "(v6)" in from_spec for _, to_spec, _, from_spec, _ in entries)
    matched_v4 = False
    matched_v6 = False
    for _number, to_spec, rule_action, from_spec, rule_comment in entries:
        if rule_comment != comment or rule_action != expected_action:
            continue
        if to_spec.removesuffix(" (v6)").strip() != f"{port}/{proto}":
            continue
        if from_spec == "Anywhere":
            matched_v4 = True
        elif from_spec == "Anywhere (v6)":
            matched_v6 = True
    return matched_v4 and (matched_v6 or not has_v6_rules)


def _run_ufw(command: str, *, check: bool = False):
    """Run one UFW command without printing routine success messages."""

    return run(command, check=check, capture_output=True)


def _ufw_failure(message: str, result: object) -> RuntimeError:
    """Include captured UFW diagnostics when a required mutation fails."""

    detail = (
        getattr(result, "stderr", None)
        or getattr(result, "stdout", None)
        or ""
    ).strip()
    return RuntimeError(f"{message}: {detail}" if detail else message)


def _apparmor_userns_restriction_enabled() -> bool:
    """Return whether AppArmor mediates unprivileged user namespaces."""
    try:
        with open(_APPARMOR_USERNS_RESTRICTION, "r", encoding="utf-8") as setting:
            return setting.read().strip() == "1"
    except OSError:
        return False


def _apparmor_userns_profile_loaded() -> bool:
    """Return whether the unprivileged_userns profile is already loaded."""
    try:
        with open(_APPARMOR_PROFILES_PATH, "r", encoding="utf-8") as profiles:
            return any(
                line.startswith("unprivileged_userns ") or line.strip() == "unprivileged_userns"
                for line in profiles
            )
    except OSError:
        return False


def _ensure_browser_automation_userns_profile(*, force_reload: bool = True) -> bool:
    """Load Debian's capability-stripping profile for browser sandboxes.

    AppArmor 4 can transition otherwise-unconfined applications into the
    ``unprivileged_userns`` profile when they create a user namespace.  This
    supports browsers downloaded by Playwright and similar tools without a
    broad attachment rule over user-writable cache directories.
    """
    if not _apparmor_userns_restriction_enabled():
        return True
    if not os.path.isfile(_APPARMOR_USERNS_PROFILE):
        print(
            "  ⚠ AppArmor restricts user namespaces but its compatibility "
            "profile is missing"
        )
        return False
    if not force_reload and _apparmor_userns_profile_loaded():
        return True

    result = run(
        f"apparmor_parser -r -W {shlex.quote(_APPARMOR_USERNS_PROFILE)}",
        check=False,
    )
    if result.returncode != 0:
        print(
            "  ⚠ Could not load AppArmor's unprivileged-user-namespace "
            "profile; browser automation sandboxes may not start"
        )
        return False
    return True


def create_remoteusers_group(config: SetupConfig) -> None:
    """Create remoteusers group for SSH and RDP access control."""
    result = run("getent group remoteusers", check=False)
    group_exists = result.returncode == 0
    
    if not group_exists:
        run("groupadd remoteusers")
    
    result = run("id -nG root | grep -qw remoteusers", check=False)
    if result.returncode != 0:
        run("usermod -aG remoteusers root")
        print("  ✓ remoteusers group created and root user added")
    else:
        print("  ✓ remoteusers group already exists with root user")


def _rdp_firewall_rules(config: SetupConfig) -> list[tuple[str, str]]:
    """Return validated UFW comment/command pairs for the requested RDP policy."""
    sources = [
        validate_network_ip_or_cidr(source, "RDP source")
        for source in config.effective_rdp_sources()
    ]
    if not sources:
        comment = f"{_RDP_RULE_COMMENT_PREFIX} global"
        return [(comment, f"ufw limit 3389/tcp comment {shlex.quote(comment)}")]

    rules: list[tuple[str, str]] = []
    for source in sources:
        comment = f"{_RDP_RULE_COMMENT_PREFIX} source {source}"
        rules.append(
            (
                comment,
                "ufw limit from "
                f"{shlex.quote(source)} to any port 3389 proto tcp "
                f"comment {shlex.quote(comment)}",
            )
        )
    return rules


def _remove_stale_managed_rules(
    comment_prefix: str | tuple[str, ...],
    desired_comments: set[str],
    *,
    numbered_stdout: str | None = None,
) -> bool:
    """Remove obsolete comment-tagged rules in descending UFW order."""
    if numbered_stdout is None:
        result = run("ufw status numbered", check=False, capture_output=True)
        stdout = getattr(result, "stdout", None)
        if result.returncode != 0 or not isinstance(stdout, str):
            raise _ufw_failure("Could not inspect obsolete managed firewall rules", result)
    else:
        stdout = numbered_stdout

    prefixes = (comment_prefix,) if isinstance(comment_prefix, str) else comment_prefix
    stale_rule_numbers: list[int] = []
    for line in stdout.splitlines():
        if "#" not in line:
            continue
        comment = line.split("#", 1)[1].strip()
        if not any(comment == prefix or comment.startswith(f"{prefix} ") for prefix in prefixes):
            continue
        if comment in desired_comments:
            continue
        match = _UFW_NUMBERED_RULE_RE.match(line.strip())
        if match:
            stale_rule_numbers.append(int(match.group(1)))

    for rule_number in sorted(stale_rule_numbers, reverse=True):
        deleted = _run_ufw(f"ufw --force delete {rule_number}")
        if deleted.returncode != 0:
            raise _ufw_failure(
                f"Could not remove obsolete managed firewall rule {rule_number}", deleted
            )
    return bool(stale_rule_numbers)


def _configure_rdp_firewall(
    config: SetupConfig,
    *,
    existing_entries: list[tuple[int, str, str, str, str]] | None = None,
    numbered_stdout: str | None = None,
    prune: bool = True,
) -> bool:
    """Apply RDP rules without removing broad access before replacements exist."""
    rules = _rdp_firewall_rules(config)
    has_restricted_sources = bool(config.effective_rdp_sources())
    entries = existing_entries or []
    mutated = False

    if not has_restricted_sources:
        comment = rules[0][0]
        if _ufw_has_global_rule(entries, port=3389, proto="tcp", action="LIMIT", comment=comment) and not any(
            to_spec.removesuffix(" (v6)").strip() in {"3389/tcp", "3389"}
            and from_spec.split()[0] == "Anywhere"
            and rule_comment != comment
            for _, to_spec, rule_action, from_spec, rule_comment in entries
            if rule_action in {"ALLOW IN", "LIMIT IN"}
        ):
            if not prune:
                return False
            return _remove_stale_managed_rules(
                _RDP_RULE_COMMENT_PREFIX,
                {comment},
                numbered_stdout=numbered_stdout,
            )
        # A legacy untagged limit rule is indistinguishable from the desired
        # global rule to UFW. Replace it so future reruns can reconcile by tag.
        _run_ufw("ufw delete allow 3389/tcp")
        _run_ufw("ufw delete limit 3389/tcp")
        mutated = True

    sources = [
        validate_network_ip_or_cidr(source, "RDP source")
        for source in config.effective_rdp_sources()
    ]
    for index, (comment, command) in enumerate(rules):
        if has_restricted_sources and _ufw_has_matching_source_rule(
            entries, port=3389, proto="tcp", action="LIMIT", source=sources[index], comment=comment,
        ):
            continue
        result = _run_ufw(command)
        if result.returncode != 0:
            if not has_restricted_sources:
                # Preserve the pre-existing reachability contract if tagging
                # the replacement global rule unexpectedly fails.
                _run_ufw("ufw limit 3389/tcp")
            raise _ufw_failure(
                "Failed to install the requested RDP firewall rule",
                result,
            )
        mutated = True

    if has_restricted_sources:
        # Replacements are active before broad legacy access is removed.
        if _ufw_has_broad_rule(entries, port=3389, proto="tcp", actions=("ALLOW IN", "LIMIT IN")):
            _run_ufw("ufw delete allow 3389/tcp")
            _run_ufw("ufw delete limit 3389/tcp")
            mutated = True

    if not prune:
        return mutated
    pruned = _remove_stale_managed_rules(
        _RDP_RULE_COMMENT_PREFIX,
        {comment for comment, _command in rules},
        numbered_stdout=None if mutated else numbered_stdout,
    )
    return mutated or pruned


def clear_disabled_rdp_firewall(config: SetupConfig) -> None:
    """Remove owned direct RDP ingress even while UFW is inactive."""
    if config.enable_rdp or not can_manage_firewall(config.machine_type):
        return
    if is_dry_run():
        print("  [DRY-RUN] Would remove managed direct RDP firewall rules")
        return
    if not shutil.which("ufw"):
        return
    status = _run_ufw("ufw status numbered")
    if status.returncode != 0 or not isinstance(getattr(status, "stdout", None), str):
        raise _ufw_failure("Could not verify UFW before removing direct RDP rules", status)
    if "Status: active" in status.stdout:
        _remove_stale_managed_rules(
            _RDP_RULE_COMMENT_PREFIX, set(), numbered_stdout=status.stdout
        )
        return

    saved = _run_ufw("ufw show added")
    if saved.returncode != 0:
        raise _ufw_failure("Could not inspect saved UFW rules", saved)
    for line in saved.stdout.splitlines():
        if not line.startswith("ufw limit ") or f" comment '{_RDP_RULE_COMMENT_PREFIX} " not in line:
            continue
        rule = shlex.split(line)
        if rule[-2] != "comment" or not rule[-1].startswith(f"{_RDP_RULE_COMMENT_PREFIX} "):
            continue
        deleted = _run_ufw(shlex.join(["ufw", "--force", "delete", *rule[1:]]))
        if deleted.returncode != 0:
            raise _ufw_failure("Could not remove a saved direct RDP rule", deleted)


def _verify_ssh_firewall_peer(config: SetupConfig) -> None:
    """Reject a source policy that would prevent the setup peer reconnecting."""
    sources = [
        validate_network_ip_or_cidr(source, "SSH source")
        for source in config.effective_ssh_sources()
    ]
    connection = os.environ.get("SSH_CONNECTION", "")
    if not connection:
        return

    fields = connection.split()
    if len(fields) != 4:
        raise RuntimeError("Cannot verify the current SSH peer before changing the firewall")
    if fields[3] != "22":
        raise RuntimeError("Managed SSH firewall rules require the target SSH listener on TCP 22")
    if not sources:
        return
    try:
        peer = ipaddress.ip_address(validate_network_ip(fields[0], "SSH setup peer"))
    except ValueError as exc:
        raise RuntimeError(
            "Cannot verify the current SSH peer before changing the firewall"
        ) from exc
    networks = [ipaddress.ip_network(source, strict=False) for source in sources]
    if not any(peer in network for network in networks):
        raise RuntimeError(
            f"Refusing firewall changes: current SSH peer {peer} is outside "
            f"the requested access sources ({', '.join(sources)}). "
            f"Use --ssh-access-source {peer}/{peer.max_prefixlen} for SSH only. "
            f"Add --access-source {peer}/{peer.max_prefixlen} to the setup command "
            "to cover all managed services. "
            "--lan-access infers the target's LAN; a routed controller needs "
            "an explicit access source."
        )


def _configure_ssh_firewall(
    config: SetupConfig,
    *,
    existing_entries: list[tuple[int, str, str, str, str]] | None = None,
    numbered_stdout: str | None = None,
    prune: bool = True,
) -> bool:
    """Allow trusted SSH sources or rate-limit unrestricted SSH access."""

    sources = [
        validate_network_ip_or_cidr(source, "SSH source")
        for source in config.effective_ssh_sources()
    ]
    entries = existing_entries or []
    mutated = False
    if not sources:
        has_v6 = any("(v6)" in to_spec or "(v6)" in from_spec for _, to_spec, _, from_spec, _ in entries)
        has_v4_limit = any(
            to_spec == "22/tcp" and action == "LIMIT IN" and from_spec == "Anywhere"
            for _, to_spec, action, from_spec, _ in entries
        )
        has_v6_limit = any(
            to_spec.removesuffix(" (v6)").strip() == "22/tcp"
            and action == "LIMIT IN"
            and from_spec == "Anywhere (v6)"
            for _, to_spec, action, from_spec, _ in entries
        )
        if not (entries and has_v4_limit and (has_v6_limit or not has_v6)):
            result = _run_ufw("ufw limit ssh")
            if result.returncode != 0:
                raise _ufw_failure(
                    "Failed to install the requested SSH firewall rule",
                    result,
                )
            mutated = True
        if not prune:
            return mutated
        pruned = _prune_managed_ssh_rules([], numbered_stdout=None if mutated else numbered_stdout)
        return mutated or pruned

    for source in sources:
        comment = f"{_SSH_RULE_COMMENT_PREFIX} trusted source {source}"
        if _ufw_has_matching_source_rule(
            entries, port=22, proto="tcp", action="ALLOW", source=source, comment=comment,
        ):
            continue
        result = _run_ufw(
            "ufw allow from "
            f"{shlex.quote(source)} to any port 22 proto tcp "
            f"comment {shlex.quote(comment)}"
        )
        if result.returncode != 0:
            raise _ufw_failure(
                "Failed to install the requested SSH firewall rule",
                result,
            )
        mutated = True
    if _ufw_has_broad_rule(entries, port=22, proto="tcp", actions=("ALLOW IN", "LIMIT IN")):
        for broad_rule in ("allow ssh", "limit ssh", "allow 22/tcp", "limit 22/tcp"):
            _run_ufw(f"ufw delete {broad_rule}")
        mutated = True
    if not prune:
        return mutated
    pruned = _prune_managed_ssh_rules(sources, numbered_stdout=None if mutated else numbered_stdout)
    return mutated or pruned


def _prune_managed_ssh_rules(
    sources: list[str], *, numbered_stdout: str | None = None
) -> bool:
    desired = {f"{_SSH_RULE_COMMENT_PREFIX} trusted source {source}" for source in sources}
    # An equivalent legacy rule may retain its comment when UFW skips duplicates.
    desired.update(
        f"{_LEGACY_CLOUDFLARE_SSH_COMMENT_PREFIX} {ipaddress.ip_network(source, strict=False)}"
        for source in sources
    )
    return _remove_stale_managed_rules(
        (_SSH_RULE_COMMENT_PREFIX, _LEGACY_CLOUDFLARE_SSH_COMMENT_PREFIX),
        desired,
        numbered_stdout=numbered_stdout,
    )


def _prune_managed_web_ports(
    config: SetupConfig,
    desired_comments: set[str],
    *,
    numbered_stdout: str | None = None,
) -> bool:
    """Defer changes to any applied Cloudflare origin rules until activation."""
    if config.enable_cloudflare:
        from web.cloudflare_firewall import setup_origin_rule

        if numbered_stdout is None:
            status = _run_ufw("ufw status numbered")
            if status.returncode != 0 or not isinstance(status.stdout, str):
                raise _ufw_failure("Could not inspect managed web firewall rules", status)
            numbered_stdout = status.stdout
        for line in numbered_stdout.splitlines():
            _rule, separator, comment = line.partition("#")
            if separator and setup_origin_rule(line, comment.strip()):
                desired_comments.add(comment.strip())
    return _remove_stale_managed_rules(
        _WEB_RULE_COMMENT_PREFIX, desired_comments, numbered_stdout=numbered_stdout
    )


def _configure_managed_web_ports(
    config: SetupConfig,
    *,
    existing_entries: list[tuple[int, str, str, str, str]] | None = None,
    numbered_stdout: str | None = None,
    prune: bool = True,
) -> tuple[list[int], bool]:
    """Reconcile basaltwater-managed TCP web ports."""

    ports = config.effective_web_ports()
    if config.enable_cloudflare:
        from web.cloudflare_firewall import ORIGIN_PORTS

        status = run("ufw status verbose", check=False, capture_output=True, env={**os.environ, "LC_ALL": "C"})
        stdout = status.stdout or ""
        if status.returncode != 0 or not re.search(r"^Status: (?:active|inactive)\s*$", stdout, re.MULTILINE):
            raise _ufw_failure("Could not verify the Cloudflare origin firewall before web setup", status)
        if "Status: active" in stdout and not re.search(
            r"^Default:\s+(?:deny|reject)\s+\(incoming\)", stdout, re.MULTILINE,
        ):
            raise RuntimeError("Cloudflare origin setup requires a deny or reject incoming UFW default")
        ports = [port for port in ports if port not in ORIGIN_PORTS]
    entries = existing_entries or []
    mutated = False
    desired_comments: set[str] = set()
    for port in ports:
        sources = [
            validate_network_ip_or_cidr(source, "web port source")
            for source in config.effective_web_port_sources(port)
        ]
        if sources:
            for source in sources:
                comment = f"{_WEB_RULE_COMMENT_PREFIX} {port} source {source}"
                desired_comments.add(comment)
                if _ufw_has_matching_source_rule(
                    entries, port=port, proto="tcp", action="ALLOW", source=source, comment=comment,
                ):
                    continue
                result = _run_ufw(
                    "ufw allow from "
                    f"{shlex.quote(source)} to any port {port} proto tcp "
                    f"comment {shlex.quote(comment)}"
                )
                if result.returncode != 0:
                    raise _ufw_failure(
                        f"Failed to install web firewall rule for TCP {port}",
                        result,
                    )
                mutated = True
            # Replacements are active before the old broad rule is removed.
            if _ufw_has_broad_rule(entries, port=port, proto="tcp", actions=("ALLOW IN",)):
                _run_ufw(f"ufw delete allow {port}/tcp")
                mutated = True
        else:
            comment = f"{_WEB_RULE_COMMENT_PREFIX} {port}"
            desired_comments.add(comment)
            if _ufw_has_global_rule(
                entries, port=port, proto="tcp", action="ALLOW", comment=comment,
            ):
                continue
            result = _run_ufw(
                f"ufw allow {port}/tcp comment {shlex.quote(comment)}"
            )
            if result.returncode != 0:
                raise _ufw_failure(
                    f"Failed to install web firewall rule for TCP {port}",
                    result,
                )
            mutated = True

    if not prune:
        return ports, mutated
    pruned = _prune_managed_web_ports(
        config, desired_comments, numbered_stdout=None if mutated else numbered_stdout
    )
    return ports, mutated or pruned


def _configure_mdns_firewall(
    config: SetupConfig,
    *,
    existing_entries: list[tuple[int, str, str, str, str]] | None = None,
    numbered_stdout: str | None = None,
    prune: bool = True,
) -> bool:
    """Allow Avahi's local-network multicast traffic through UFW."""

    if not (config.enable_mdns or config.clear_mdns):
        return False

    if config.enable_mdns and not can_manage_mdns():
        print(
            "  ✓ Skipping mDNS firewall rule "
            "(OCI containers cannot run a target system service)"
        )
        return False

    if not config.enable_mdns:
        if not prune:
            return False
        return _remove_stale_managed_rules(
            _MDNS_RULE_COMMENT_PREFIX, set(), numbered_stdout=numbered_stdout
        )

    entries = existing_entries or []
    comment = _MDNS_RULE_COMMENT_PREFIX
    mutated = False
    if not _ufw_has_global_rule(
        entries, port=5353, proto="udp", action="ALLOW", comment=comment,
    ):
        result = _run_ufw(
            f"ufw allow 5353/udp comment {shlex.quote(comment)}"
        )
        if result.returncode != 0:
            raise _ufw_failure("Failed to install the mDNS firewall rule", result)
        mutated = True
    if not prune:
        return mutated
    if not mutated and numbered_stdout is not None:
        pruned = _remove_stale_managed_rules(
            _MDNS_RULE_COMMENT_PREFIX, {comment}, numbered_stdout=numbered_stdout
        )
    else:
        pruned = _remove_stale_managed_rules(_MDNS_RULE_COMMENT_PREFIX, {comment})
    return mutated or pruned


def _source_restricted_firewall_status(config: SetupConfig, *, include_rdp: bool) -> bool:
    """Require a filtering default before relying on source-specific allows."""
    if not (config.effective_ssh_sources() or (include_rdp and config.effective_rdp_sources())
            or any(config.effective_web_port_sources(port) for port in config.effective_web_ports())):
        return False
    result = run("ufw status verbose", check=False, capture_output=True, env={**os.environ, "LC_ALL": "C"})
    stdout = getattr(result, "stdout", None)
    if result.returncode != 0 or not isinstance(stdout, str) or "Status: active" not in stdout:
        raise _ufw_failure("Could not verify source-restricted firewall policy", result)
    if not re.search(r"^Default:\s+(?:deny|reject)\s+\(incoming\)", stdout, re.MULTILINE):
        raise RuntimeError(
            "Source-restricted firewall policy requires a deny or reject incoming default. "
            "Review ufw status verbose and the server's required services before rerunning setup."
        )
    return True


def _ufw_destination_allows_tcp(destination: str, port: int) -> bool:
    """Match numeric verbose UFW destinations, including ranges and profiles."""
    destination, _, interface = destination.partition(" on ")
    if interface == "lo":
        return False
    destination = destination.split(" (", 1)[0].strip()
    protocol = re.search(r"/([a-z][a-z0-9]*)$", destination)
    if protocol:
        if protocol[1] != "tcp":
            return False
        destination = destination[:protocol.start()]
    if destination == "Anywhere":
        return True
    try:
        network = ipaddress.ip_network(destination, strict=False)
    except ValueError:
        pass
    else:
        return not network.is_loopback
    address, separator, ports = destination.rpartition(" ")
    if separator:
        try:
            network = ipaddress.ip_network(address, strict=False)
        except ValueError as exc:
            raise RuntimeError(f"Could not verify UFW destination: {destination}") from exc
        if network.is_loopback:
            return False
    else:
        ports = destination
    for item in ports.split(","):
        if not re.fullmatch(r"[0-9]+(?::[0-9]+)?", item):
            raise RuntimeError(f"Could not verify UFW destination: {destination}")
        first, _, last = item.partition(":")
        if int(first) <= port <= int(last or first):
            return True
    return False


def _firewall_ssh_context(config: SetupConfig) -> tuple[str, str] | None:
    fields = os.environ.get("SSH_CONNECTION", "").split()
    if config.effective_ssh_sources() and len(fields) == 4:
        return fields[0], fields[2]
    return None


def _preflight_source_restricted_firewall(config: SetupConfig, *, include_rdp: bool) -> bool:
    verified_status = _source_restricted_firewall_status(config, include_rdp=include_rdp)
    peer = _firewall_ssh_context(config)
    if peer is not None and not is_dry_run():
        verify_live_ufw_ingress({("tcp", 22): config.effective_ssh_sources()}, run,
                               peer=peer, families=(ipaddress.ip_address(peer[0]).version,),
                               before_changes=True)
    return verified_status


def _inspect_active_ufw_rules() -> tuple[list[tuple[int, str, str, str, str]], str | None]:
    """Read active numbered UFW rules once to skip no-op mutations."""
    result = run("ufw status numbered", check=False, capture_output=True)
    stdout = getattr(result, "stdout", None)
    if result.returncode != 0 or not isinstance(stdout, str):
        return [], None
    return _parse_ufw_numbered(stdout), stdout


def _prune_enabled_firewall_rules(
    config: SetupConfig, *, web_ports: list[int] | None, include_rdp: bool
) -> None:
    """Prune saved rules that UFW could not enumerate while it was inactive."""
    status = _run_ufw("ufw status numbered")
    stdout = getattr(status, "stdout", None)
    if status.returncode != 0 or not isinstance(stdout, str):
        raise _ufw_failure("Could not inspect obsolete managed firewall rules", status)
    numbered_stdout: str | None = stdout

    if _prune_managed_ssh_rules(config.effective_ssh_sources(), numbered_stdout=numbered_stdout):
        numbered_stdout = None
    desired: dict[str, set[str]] = {}
    if web_ports is not None:
        desired[_WEB_RULE_COMMENT_PREFIX] = {
            f"{_WEB_RULE_COMMENT_PREFIX} {port}" + (f" source {source}" if source else "")
            for port in web_ports for source in (config.effective_web_port_sources(port) or [""])
        }
    if include_rdp:
        desired[_RDP_RULE_COMMENT_PREFIX] = {comment for comment, _command in _rdp_firewall_rules(config)}
    if config.clear_mdns or (config.enable_mdns and can_manage_mdns()):
        desired[_MDNS_RULE_COMMENT_PREFIX] = {_MDNS_RULE_COMMENT_PREFIX} if config.enable_mdns else set()
    for prefix, comments in desired.items():
        if prefix == _WEB_RULE_COMMENT_PREFIX:
            deleted = _prune_managed_web_ports(config, comments, numbered_stdout=numbered_stdout)
        else:
            deleted = _remove_stale_managed_rules(prefix, comments, numbered_stdout=numbered_stdout)
        if deleted:
            numbered_stdout = None


def _verify_source_restricted_firewall(
    config: SetupConfig,
    *,
    web_ports: list[int],
    include_rdp: bool,
    status_already_verified: bool = False,
) -> None:
    """Verify new connections against the ordered live filter tables."""
    restricted_ports: dict[tuple[str, int], list[str]] = {}
    if config.effective_ssh_sources():
        restricted_ports["tcp", 22] = config.effective_ssh_sources()
    for port in web_ports:
        if sources := config.effective_web_port_sources(port):
            restricted_ports["tcp", port] = sources
    if include_rdp and config.effective_rdp_sources():
        restricted_ports["tcp", 3389] = config.effective_rdp_sources()
    if not restricted_ports or is_dry_run():
        return
    if not status_already_verified:
        _source_restricted_firewall_status(config, include_rdp=include_rdp)
    verify_live_ufw_ingress(restricted_ports, run, peer=_firewall_ssh_context(config))


def _verify_new_firewall(config: SetupConfig, *, web_ports: list[int] | None, include_rdp: bool) -> None:
    try:
        _prune_enabled_firewall_rules(config, web_ports=web_ports, include_rdp=include_rdp)
        _verify_source_restricted_firewall(config, web_ports=web_ports or [], include_rdp=include_rdp)
    except RuntimeError as exc:
        if _firewall_ssh_context(config) is not None:
            result = _run_ufw("ufw --force disable")
            if result.returncode != 0:
                raise _ufw_failure("Could not restore the previously inactive UFW firewall", result) from exc
            raise RuntimeError(f"Restored the previously inactive UFW firewall. {exc}") from exc
        raise


def configure_firewall(config: SetupConfig) -> None:
    if not can_manage_firewall(config.machine_type):
        print("  ✓ Skipping firewall configuration (machine cannot enforce firewall policy)")
        return
    _verify_ssh_firewall_peer(config)
    result = run("ufw status 2>/dev/null | grep -q 'Status: active'", check=False)
    firewall_active = result.returncode == 0

    preflight_status_verified = False
    existing_entries: list[tuple[int, str, str, str, str]] = []
    numbered_stdout: str | None = None
    if firewall_active:
        preflight_status_verified = _preflight_source_restricted_firewall(
            config, include_rdp=config.enable_rdp
        )
        existing_entries, numbered_stdout = _inspect_active_ufw_rules()
    if not firewall_active:
        if missing_packages(("ufw",)):
            os.environ["DEBIAN_FRONTEND"] = "noninteractive"
            run(f"{_APT_GET} install -y -qq ufw")
        for command in ("ufw default deny incoming", "ufw default allow outgoing"):
            policy_result = _run_ufw(command, check=True)
            if policy_result.returncode != 0:
                raise _ufw_failure("Failed to configure firewall defaults", policy_result)
    mutated = _configure_ssh_firewall(
        config,
        existing_entries=existing_entries,
        numbered_stdout=numbered_stdout,
        prune=firewall_active,
    )
    if config.enable_rdp:
        mutated = _configure_rdp_firewall(
            config,
            existing_entries=existing_entries,
            numbered_stdout=None if mutated else numbered_stdout,
            prune=firewall_active,
        ) or mutated
    web_ports, web_mutated = _configure_managed_web_ports(
        config,
        existing_entries=existing_entries,
        numbered_stdout=None if mutated else numbered_stdout,
        prune=firewall_active,
    )
    mutated = mutated or web_mutated
    mutated = _configure_mdns_firewall(
        config,
        existing_entries=existing_entries,
        numbered_stdout=None if mutated else numbered_stdout,
        prune=firewall_active,
    ) or mutated

    if firewall_active:
        _verify_source_restricted_firewall(
            config,
            web_ports=web_ports,
            include_rdp=config.enable_rdp,
            status_already_verified=preflight_status_verified and not mutated,
        )
        if web_ports:
            print(
                "  ✓ Firewall already active; web ports reconciled: "
                + ", ".join(str(port) for port in web_ports)
            )
        else:
            print("  ✓ Firewall already configured")
        return

    result = _run_ufw("ufw --force enable")
    if result.returncode != 0:
        if is_container():
            print("  ⚠ Firewall could not be enabled (container may lack capabilities)")
        else:
            raise RuntimeError("Firewall could not be enabled (check command output)")
        return

    _verify_new_firewall(config, web_ports=web_ports, include_rdp=config.enable_rdp)
    ssh_policy = (
        "SSH source-restricted"
        if config.effective_ssh_sources()
        else "SSH rate-limited"
    )
    if web_ports:
        print(
            f"  ✓ Firewall configured ({ssh_policy}; web TCP ports: "
            + ", ".join(str(port) for port in web_ports)
            + ")"
        )
    elif config.enable_rdp:
        if config.effective_rdp_sources():
            print(
                f"  ✓ Firewall configured ({ssh_policy}; RDP source-restricted)"
            )
        else:
            print(
                f"  ✓ Firewall configured ({ssh_policy}; global RDP rate-limited)"
            )
    else:
        print(f"  ✓ Firewall configured ({ssh_policy})")


def _remove_managed_xrdp_jail() -> bool:
    if not os.path.isfile(_FAIL2BAN_XRDP_JAIL) or os.path.islink(_FAIL2BAN_XRDP_JAIL):
        return False
    try:
        with open(_FAIL2BAN_XRDP_JAIL, encoding="utf-8") as jail:
            content = jail.read()
        if content.startswith(_FAIL2BAN_MANAGED_MARKER) or content == _FAIL2BAN_LEGACY_XRDP_JAIL:
            os.unlink(_FAIL2BAN_XRDP_JAIL)
            return True
    except FileNotFoundError:
        pass
    return False


def configure_fail2ban(config: SetupConfig) -> None:
    if is_dry_run():
        print("  [DRY-RUN] Would configure fail2ban jails")
        return

    if is_container():
        print("  ✓ Skipping fail2ban configuration (limited functionality in containers)")
        return

    os.environ["DEBIAN_FRONTEND"] = "noninteractive"
    if missing_packages(("fail2ban",)):
        run(f"{_APT_GET} install -y -qq fail2ban")

    os.makedirs("/etc/fail2ban/filter.d", exist_ok=True)
    os.makedirs("/etc/fail2ban/jail.d", exist_ok=True)

    # SSH jail uses the upstream-shipped /etc/fail2ban/filter.d/sshd.conf which
    # is kept up to date by the Debian package.
    sshd_jail = """[sshd]
enabled = true
port = ssh
filter = sshd
backend = systemd
maxretry = 5
findtime = 600
bantime = 3600
"""

    changed = False
    if not _managed_text_matches(_FAIL2BAN_SSHD_JAIL, sshd_jail):
        with open(_FAIL2BAN_SSHD_JAIL, "w") as f:
            f.write(sshd_jail)
        changed = True

    if config.enable_rdp:
        # Filter modeled on upstream xrdp/instfiles/fail2ban/xrdp.conf and
        # adapted for xrdp 0.10 on Debian Trixie. AUTHFAIL is the canonical
        # failed-login marker emitted by xrdp-sesman.
        fail2ban_xrdp_filter = """# Fail2Ban filter for xrdp authentication failures
# Matches xrdp-sesman AUTHFAIL events emitted by xrdp >= 0.9.
[INCLUDES]
before = common.conf

[Definition]
_daemon = xrdp(-sesman)?

failregex = ^.*AUTHFAIL: user=\\S+ ip=<HOST>(?::\\d+)?\\s.*$
            ^.*\\[INFO \\]\\s+login failed for user \\S+ from <HOST>.*$
            ^.*\\[INFO \\]\\s+connection refused for user \\S+ from <HOST>.*$
ignoreregex =
"""
        xrdp_jail = _FAIL2BAN_MANAGED_MARKER + _FAIL2BAN_LEGACY_XRDP_JAIL
        if not _managed_text_matches(_FAIL2BAN_XRDP_FILTER, fail2ban_xrdp_filter):
            with open(_FAIL2BAN_XRDP_FILTER, "w") as f:
                f.write(fail2ban_xrdp_filter)
            changed = True
        if not _managed_text_matches(_FAIL2BAN_XRDP_JAIL, xrdp_jail):
            with open(_FAIL2BAN_XRDP_JAIL, "w") as f:
                f.write(xrdp_jail)
            changed = True
    else:
        changed = _remove_managed_xrdp_jail() or changed

    jails = ("sshd", "xrdp") if config.enable_rdp else ("sshd",)
    reconcile_fail2ban_jails(jails, config_changed=changed)

    if config.enable_rdp:
        print("  ✓ fail2ban configured (sshd + xrdp jails, 1 hour ban)")
    else:
        print("  ✓ fail2ban configured (sshd jail, 1 hour ban)")


def _verify_ssh_matches(path: Path, *, conditional: bool = False, depth: int = 0) -> None:
    """Check policy options in Match blocks, including conditional includes."""
    if depth > 16:
        raise RuntimeError("Too many nested SSH includes to verify Match policy")
    in_match = conditional
    for number, line in enumerate(path.read_text(encoding="utf-8").splitlines(), start=1):
        tokens = shlex.split(line, comments=True)
        if not tokens:
            continue
        keyword, separator, first_arg = tokens[0].partition("=")
        key = keyword.lower()
        args = ([first_arg] if separator and first_arg else []) + tokens[1:]
        if args and args[0].startswith("="):
            args[0] = args[0].removeprefix("=")
            if not args[0]:
                args.pop(0)
        if key == "match":
            in_match = conditional or [value.lower() for value in args] != ["all"]
        elif key == "include":
            for pattern in args:
                absolute_pattern = str(Path(_SSHD_CONFIG).parent / pattern)
                for include in sorted(glob.glob(absolute_pattern)):
                    _verify_ssh_matches(Path(include), conditional=in_match, depth=depth + 1)
        elif in_match and key in _SSH_MATCH_REQUIRED and " ".join(args).lower() not in _SSH_MATCH_REQUIRED[key]:
            raise RuntimeError(f"SSH Match policy at {path}:{number} conflicts with managed hardening ({keyword})")


def _verify_ssh_service_listeners(sshd_path: str = "/usr/sbin/sshd") -> None:
    """Refuse socket activation or an already running daemon on another port."""
    for unit in ("ssh.socket", "sshd.socket"):
        result = run(["systemctl", "show", unit, "--property=LoadState,ActiveState,UnitFileState,Listen,Triggers,Accept"],
                     check=False, capture_output=True, timeout=30)
        properties = dict(line.split("=", 1) for line in result.stdout.splitlines() if "=" in line)
        if properties.get("LoadState") == "not-found":
            continue
        if result.returncode != 0 or "LoadState" not in properties:
            raise RuntimeError(f"Could not verify SSH listener configuration for {unit}")
        if properties.get("ActiveState") == "active" or properties.get("UnitFileState") in {"enabled", "enabled-runtime"}:
            endpoints = re.findall(r"(\S+) \(Stream\)", properties.get("Listen", ""))
            if not endpoints or any(endpoint.rsplit(":", 1)[-1] != "22" for endpoint in endpoints):
                raise RuntimeError(f"Managed SSH firewall and ban rules require {unit} on TCP 22")
            if properties.get("Triggers") not in {"ssh.service", "sshd.service"} or properties.get("Accept") != "no":
                raise RuntimeError(f"Could not verify the SSH service activated by {unit}")

    for unit in ("ssh.service", "sshd.service"):
        result = run([
            "systemctl", "show", unit,
            "--property=LoadState,ExecStart,Environment,EnvironmentFiles,PassEnvironment",
        ], check=False, capture_output=True, timeout=30)
        properties = dict(line.split("=", 1) for line in result.stdout.splitlines() if "=" in line)
        if properties.get("LoadState") == "not-found":
            continue
        command = re.fullmatch(
            r"\{ path=(/\S*/sshd) ; argv\[\]=(.*?) ; .* \}", properties.get("ExecStart", ""),
        )
        if result.returncode != 0 or command is None:
            raise RuntimeError(f"Could not verify the daemon command for {unit}")
        arguments = shlex.split(command[2])
        if not arguments or arguments[0] != command[1] or os.path.realpath(command[1]) != os.path.realpath(sshd_path):
            raise RuntimeError(f"Could not verify the daemon executable for {unit}")
        options = arguments[1:]
        if "$SSHD_OPTS" in options:
            options.remove("$SSHD_OPTS")
            options.extend(_ssh_service_environment_options(unit, properties))
        if any(option not in {"-D", "-e", "-4", "-6"} for option in options):
            raise RuntimeError(f"SSH daemon options in {unit} can override the verified SSH configuration")

    result = run(["ss", "-Hltnp"], capture_output=True, timeout=30)
    for line in result.stdout.splitlines():
        fields = line.split()
        if len(fields) >= 5 and '"sshd",' in line and fields[3].rsplit(":", 1)[-1] != "22":
            raise RuntimeError("Managed SSH firewall and ban rules require the running sshd listener on TCP 22")


def _ssh_service_environment_options(unit: str, properties: dict[str, str]) -> list[str]:
    """Read the packaged SSHD_OPTS assignment without evaluating shell code."""
    if ("SSHD_OPTS" in properties.get("PassEnvironment", "").split()
            or re.search(r"\bSSHD_OPTS=", properties.get("Environment", ""))):
        raise RuntimeError(f"Could not verify overridden SSHD_OPTS for {unit}")
    files = properties.get("EnvironmentFiles", "")
    if not files:
        return []
    if files not in {f"{_SSHD_ENVIRONMENT_FILE} (ignore_errors=yes)", f"{_SSHD_ENVIRONMENT_FILE} (ignore_errors=no)"}:
        raise RuntimeError(f"Could not verify the SSH environment files for {unit}")
    try:
        content = _SSHD_ENVIRONMENT_FILE.read_text(encoding="utf-8")
    except FileNotFoundError:
        if files.endswith("ignore_errors=yes)"):
            return []
        raise
    options: list[str] = []
    for line in content.splitlines():
        if not line.strip() or line.lstrip().startswith(("#", ";")):
            continue
        key, separator, value = line.partition("=")
        if not separator or key.strip() != "SSHD_OPTS" or "\\" in value:
            raise RuntimeError(f"Could not verify SSHD_OPTS in {_SSHD_ENVIRONMENT_FILE}")
        options = shlex.split(" ".join(shlex.split(value)))
    return options


def _verify_ssh_policy(sshd_path: str, config: SetupConfig | None,
                       transport_groups: list[str] | None = None) -> None:
    """Check human and exact managed transport admission and authentication."""
    if transport_groups is None:
        transport_groups = managed_transport_groups()
    address = "127.0.0.1"
    local_address = "127.0.0.1"
    local_port = "22"
    connection = os.environ.get("SSH_CONNECTION", "").split()
    if connection:
        if len(connection) != 4 or not all(validate_ip_address(connection[index]) for index in (0, 2)):
            raise RuntimeError("Cannot determine the SSH setup peer")
        address, _, local_address, local_port = connection
        if local_port != "22":
            raise RuntimeError("Managed SSH firewall and ban rules require the target SSH listener on TCP 22")
    setup_user = config.username if config is not None else "root"
    for username in dict.fromkeys(("root", setup_user, *transport_groups)):
        if not validate_username(username):
            raise ValueError("Cannot verify SSH policy for an invalid username")
        context = f"user={username},host={address},addr={address},laddr={local_address},lport={local_port}"
        effective = run(
            f"{shlex.quote(sshd_path)} -T -C {shlex.quote(context)}",
            check=False,
            capture_output=True,
        )
        if effective.returncode != 0:
            raise RuntimeError("Could not inspect effective SSH configuration")
        settings = {}
        ports: set[str] = set()
        listen_ports: set[str] = set()
        allowed_groups: set[str] = set()
        for line in (effective.stdout or "").splitlines():
            key, separator, value = line.partition(" ")
            if separator:
                if key == "allowgroups":
                    # OpenSSH may emit one line per group rather than a single
                    # space-separated value. Every literal entry contributes.
                    allowed_groups.update(value.split())
                elif key == "port":
                    ports.add(value.strip())
                elif key == "listenaddress":
                    listen_ports.add(value.rsplit(":", 1)[-1].strip())
                else:
                    settings[key] = value.strip()
        required = {
            "passwordauthentication": {"no"},
            "kbdinteractiveauthentication": {"no"},
            "pubkeyauthentication": {"yes"},
            "permitrootlogin": {"prohibit-password", "without-password"},
            "authenticationmethods": {"publickey"},
            "permitemptypasswords": {"no"},
            "x11forwarding": {"no"},
        }
        if config is not None and config.harden_user and username == config.username:
            required.update({"disableforwarding": {"yes"}, "permituserrc": {"no"}})
        conflicts = [key for key, values in required.items() if settings.get(key) not in values]
        if allowed_groups != {"remoteusers", *transport_groups}:
            conflicts.append("allowgroups")
        if conflicts:
            raise RuntimeError(
                f"Effective SSH policy for {username} conflicts with hardening: "
                + ", ".join(conflicts)
            )
        if ports != {"22"} or listen_ports != {"22"}:
            raise RuntimeError("Managed SSH firewall and ban rules require every configured sshd listener on TCP 22")
        groups = run(f"id -nG {shlex.quote(username)}", check=False, capture_output=True)
        expected = username if username in transport_groups else "remoteusers"
        if groups.returncode != 0 or expected not in (groups.stdout or "").split():
            raise RuntimeError(f"SSH identity {username} is not a member of {expected}")
    _verify_ssh_matches(Path(_SSHD_CONFIG))
    if can_manage_system_services(config.machine_type if config is not None else None):
        _verify_ssh_service_listeners(sshd_path)


def refresh_transport_ssh_admission(role: str, usernames: list[str]) -> None:
    """Refresh only managed AllowGroups under the caller's role maintenance hold.

    Enrollment has already validated each same-named exclusive primary group.
    On an unhardened host record intent in the role inventory only; ordinary
    SSH semantics are left to the administrator until hardening is selected.
    """
    from lib.builds.target_maintenance import read_protected

    admission_content(role, usernames)
    if read_protected(_SSHD_DROPIN_FILE, mode=0o600, maximum=1024 * 1024) is None:
        return
    with ssh_admission_lock(_SSH_ADMISSION_LOCK_DIR):
        _refresh_transport_ssh_admission_locked(role, usernames)


def _refresh_transport_ssh_admission_locked(role: str, usernames: list[str]) -> None:
    from lib.builds.target_maintenance import read_protected
    from common.build_host_steps import _write_file

    existing = read_protected(_SSHD_DROPIN_FILE, mode=0o600, maximum=1024 * 1024)
    if existing is None:
        return
    content = existing.decode("utf-8")
    if not content.startswith("# Managed by basaltwater - SSH hardening drop-in.\n"):
        raise ValueError("Refusing unmanaged SSH hardening configuration")
    lines = content.splitlines(keepends=True)
    positions = [index for index, line in enumerate(lines) if line.startswith("AllowGroups ")]
    if len(positions) != 1:
        raise ValueError("Managed SSH hardening must contain one global AllowGroups directive")
    position = positions[0]
    if any(line.lstrip().lower().startswith("match ") for line in lines[:position]):
        raise ValueError("Managed SSH admission must be global")
    old_groups = lines[position].split()[1:]
    if not old_groups or old_groups[0] != "remoteusers":
        raise ValueError("Refusing modified human SSH admission")
    for name in old_groups[1:]:
        admission_content("build-host" if name.startswith("bw-build-") else "build-target", [name])
    groups = sorted(set(managed_transport_groups(exclude_role=role, require_admission=False)) | set(usernames))
    lines[position] = "AllowGroups " + " ".join(["remoteusers", *groups]) + "\n"
    updated = "".join(lines).encode("utf-8")
    sshd_path = shutil.which("sshd") or "/usr/sbin/sshd"
    changed = updated != existing
    attempted = False
    try:
        if changed:
            _write_file(_SSHD_DROPIN_FILE, updated, mode=0o600)
        _validate_ssh_config(sshd_path)
        _verify_ssh_policy(sshd_path, None, groups)
        attempted = True
        _activate_ssh_service(changed=changed)
    except Exception:
        if changed:
            _write_file(_SSHD_DROPIN_FILE, existing, mode=0o600)
        if attempted:
            try:
                _validate_ssh_config(sshd_path)
                _activate_ssh_service(changed=True)
            except Exception as recovery_error:
                print(f"  ⚠ SSH admission restored, but service recovery failed: {recovery_error}")
        raise


def _validate_ssh_config(sshd_path: str) -> None:
    """Validate SSH, preparing Debian's missing runtime directory if needed."""
    command = f"{shlex.quote(sshd_path)} -t"
    result = run(command, check=False, capture_output=True, timeout=30)
    detail = (getattr(result, "stderr", "") or "").strip()
    if result.returncode != 0 and detail == f"Missing privilege separation directory: {_SSHD_RUNTIME_DIR}":
        # systemd removes RuntimeDirectory when the service stops. Validation
        # must work before starting a daemon with the proposed configuration.
        validate_filesystem_path(_SSHD_RUNTIME_DIR)
        if os.geteuid() != 0:
            raise RuntimeError("Root privileges are required to prepare the SSH runtime directory")
        try:
            os.mkdir(_SSHD_RUNTIME_DIR, mode=0o755)
        except FileExistsError:
            pass
        directory = os.lstat(_SSHD_RUNTIME_DIR)
        if not stat.S_ISDIR(directory.st_mode) or directory.st_uid != 0 or directory.st_mode & 0o022:
            raise RuntimeError("SSH runtime directory must be a root-owned directory without group/world write access")
        result = run(command, check=False, capture_output=True, timeout=30)
        detail = (getattr(result, "stderr", "") or "").strip()
    if result.returncode != 0:
        raise RuntimeError(f"sshd -t failed after hardening: {detail or 'configuration validation failed'}")


def _activate_ssh_service(*, changed: bool) -> None:
    """Reload or start SSH and wait for its service state to settle."""
    for unit in ("ssh.service", "sshd.service"):
        loaded = run(
            f"systemctl show {unit} --property=LoadState --value",
            check=False, capture_output=True, timeout=30,
        )
        load_state = (loaded.stdout or "").strip()
        if load_state == "not-found":
            continue
        if loaded.returncode != 0 or load_state != "loaded":
            detail = command_error(loaded, "unknown state")
            raise RuntimeError(f"Cannot manage SSH unit {unit}: {detail}")
        break
    else:
        raise RuntimeError("OpenSSH is installed but neither ssh.service nor sshd.service is available")

    def state(*, timeout: float = 30) -> str:
        result = run(f"systemctl is-active {unit}", check=False, capture_output=True, timeout=timeout)
        value = (result.stdout or "").strip()
        if value not in {"active", "reloading", "activating", "inactive", "failed"}:
            raise RuntimeError(f"Cannot determine SSH service state: {value or result.stderr or 'unknown'}")
        return value

    def settled_state() -> str:
        # A successful reload command can return before sshd's asynchronous
        # SIGHUP/re-exec finishes. Do not mistake that transition for failure.
        deadline = time.monotonic() + 30
        current = state()
        while current in {"reloading", "activating"}:
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                break
            time.sleep(min(0.2, remaining))
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                break
            current = state(timeout=remaining)
        return current

    current = state()
    if current in {"active", "reloading"} and not changed:
        return
    if current == "inactive":
        socket = run(
            "systemctl is-active --quiet ssh.socket sshd.socket",
            check=False, capture_output=True, timeout=30,
        )
        if socket.returncode == 0:
            print("  ✓ SSH socket is active; new connections use the validated configuration")
            return
    action = "reload" if current in {"active", "reloading"} else "start"
    result = run(f"systemctl {action} {unit}", check=False, capture_output=True, timeout=60)
    current = settled_state()
    # A failed HUP can leave the listening daemon stopped while established
    # sessions survive. Recover that unit rather than retrying its alias.
    if action == "reload" and current in {"inactive", "failed"}:
        print(f"  ⚠ SSH reload left {unit} stopped; attempting a start")
        result = run(f"systemctl start {unit}", check=False, capture_output=True, timeout=60)
        current = settled_state()
    if result.returncode != 0 or current != "active":
        detail = command_error(result, f"service is {current}")
        try:
            journal = run(
                f"journalctl -u {unit} -n 20 --no-pager",
                check=False, capture_output=True, timeout=15,
            )
        except (OSError, TimeoutError) as exc:
            print(f"  ⚠ Could not read SSH service journal: {exc}")
        else:
            if journal.returncode == 0 and journal.stdout:
                print(journal.stdout.strip())
        raise RuntimeError(
            f"SSH service activation failed for {unit}: {detail}. "
            f"Inspect systemctl status {unit} and journalctl -u {unit}"
        )


def harden_ssh(config: SetupConfig) -> None:
    """Apply SSH hardening via a drop-in file under /etc/ssh/sshd_config.d/.

    Using a drop-in keeps the distro-shipped sshd_config untouched and makes
    the hardening idempotent across reruns and OpenSSH upgrades that move
    settings between files. An early filename takes precedence over normal
    distro drop-ins; effective-policy checks detect any earlier overrides.
    """
    hardening_content = """# Managed by basaltwater - SSH hardening drop-in.
# Drop-ins under /etc/ssh/sshd_config.d/*.conf are read before the main
# sshd_config; the first-match-wins rule means these directives override
# anything later in /etc/ssh/sshd_config.
PermitRootLogin prohibit-password
PubkeyAuthentication yes
AuthenticationMethods publickey
PasswordAuthentication no
PermitEmptyPasswords no
KbdInteractiveAuthentication no
ChallengeResponseAuthentication no
X11Forwarding no
MaxAuthTries 3
ClientAliveInterval 300
ClientAliveCountMax 2
LoginGraceTime 30
AllowGroups remoteusers
"""
    if config.harden_user:
        if not validate_username(config.username):
            raise ValueError(
                "Cannot apply hardened SSH user policy to an invalid username"
            )
        hardening_content += f"""
# Restrict the coding identity without disabling authorized-key shell access.
Match User {config.username}
    DisableForwarding yes
    PermitUserRC no
Match all
"""

    if is_dry_run():
        print("  [DRY-RUN] Would apply the managed SSH hardening drop-in")
        return

    sshd_path = shutil.which("sshd")
    if sshd_path is None:
        for candidate in ("/usr/sbin/sshd", "/usr/lib/openssh/sshd"):
            if os.path.isfile(candidate) and os.access(candidate, os.X_OK):
                sshd_path = candidate
                break
    if sshd_path is None:
        print("  ✓ Skipping SSH hardening (openssh-server is not installed)")
        return

    try:
        os.makedirs(_SSHD_DROPIN_DIR, exist_ok=True)
    except OSError as exc:
        print(
            "  ⚠ Skipping SSH hardening (cannot access "
            f"{_SSHD_DROPIN_DIR}: {exc})"
        )
        return

    with ssh_admission_lock(_SSH_ADMISSION_LOCK_DIR):
        _apply_ssh_hardening(config, sshd_path, hardening_content)


def _apply_ssh_hardening(config: SetupConfig, sshd_path: str, hardening_content: str) -> None:
    recovery_groups = build_host_recovery_groups(config)
    if recovery_groups is not None:
        from lib.builds.target_maintenance import read_protected

        existing_policy = read_protected(_SSHD_DROPIN_FILE, mode=0o600, maximum=1024 * 1024)
        if (existing_policy is None or not existing_policy.startswith(
                b"# Managed by basaltwater - SSH hardening drop-in.\n")):
            raise ValueError("Build-host recovery requires existing managed SSH hardening")
        _validate_ssh_config(sshd_path)
        _verify_ssh_policy(sshd_path, config, recovery_groups)
        print("  ✓ Existing SSH hardening verified; deferring changes to matching build-host reconciliation")
        return
    transport_groups = managed_transport_groups()
    hardening_content = hardening_content.replace(
        "AllowGroups remoteusers\n",
        "AllowGroups " + " ".join(["remoteusers", *transport_groups]) + "\n",
    )
    existing: str | None = None
    if os.path.exists(_SSHD_DROPIN_FILE):
        try:
            with open(_SSHD_DROPIN_FILE, "r") as f:
                existing = f.read()
        except OSError as exc:
            print(f"  ⚠ Could not read existing SSH hardening drop-in; leaving it unchanged: {exc}")
            return
    changed = existing != hardening_content

    try:
        if changed:
            write_text_atomic(_SSHD_DROPIN_FILE, hardening_content, mode=0o600)
    except OSError as exc:
        print(
            "  ⚠ Skipping SSH hardening (cannot write "
            f"{_SSHD_DROPIN_FILE}: {exc})"
        )
        return

    legacy_content = ""
    legacy_removed = False
    activation_attempted = False
    # Include activation in the transaction: failed reloads must not leave the
    # new drop-in behind and make the next rerun skip service reconciliation.
    try:
        _validate_ssh_config(sshd_path)

        # Remove only our former drop-in after the replacement is validated.
        try:
            with open(_LEGACY_SSHD_DROPIN_FILE, encoding="utf-8") as legacy:
                legacy_content = legacy.read()
        except FileNotFoundError:
            pass
        if legacy_content.startswith("# Managed by basaltwater - SSH hardening drop-in."):
            os.remove(_LEGACY_SSHD_DROPIN_FILE)
            legacy_removed = True
            _validate_ssh_config(sshd_path)
        cleanup_legacy_ssh_admission_lock(os.path.dirname(_SSHD_DROPIN_FILE))
        _verify_ssh_policy(sshd_path, config, transport_groups)
        if can_manage_system_services(config.machine_type):
            activation_attempted = True
            _activate_ssh_service(changed=changed or legacy_removed)
        else:
            print("  ℹ SSH configuration validated; service activation is managed outside this container")
    except Exception:
        try:
            if changed:
                if existing is None:
                    os.remove(_SSHD_DROPIN_FILE)
                else:
                    write_text_atomic(_SSHD_DROPIN_FILE, existing, mode=0o600)
            if legacy_removed:
                write_text_atomic(_LEGACY_SSHD_DROPIN_FILE, legacy_content, mode=0o600)
        except OSError as exc:
            raise RuntimeError("Failed to restore previous SSH configuration") from exc
        if activation_attempted:
            try:
                _validate_ssh_config(sshd_path)
                _activate_ssh_service(changed=True)
            except Exception as recovery_error:
                print(f"  ⚠ Previous SSH configuration restored, but service recovery failed: {recovery_error}")
        raise

    details = "key-only auth, timeouts, remoteusers and exact managed transport groups"
    if config.harden_user:
        details += ", coding-user forwarding disabled"
    print(f"  ✓ SSH hardening verified (drop-in: {details})")


def harden_kernel(config: SetupConfig) -> None:
    """Persist hardening and reconcile available live settings on every run."""
    if is_dry_run():
        print("  [DRY-RUN] Would apply kernel hardening parameters")
        return

    if not can_modify_kernel():
        print("  ✓ Skipping kernel hardening (host kernel manages these settings)")
        return

    rp_filter_hardening = """net.ipv4.conf.default.rp_filter=1
net.ipv4.conf.all.rp_filter=1
"""
    if config.system_type == "server_proxmox":
        # A Proxmox host may route, NAT, or bridge traffic for guests. Strict
        # reverse-path filtering drops valid asymmetric guest traffic, so keep
        # the kernel's permissive default for this control-plane role.
        rp_filter_hardening = """# Proxmox hosts may route, NAT, or bridge guest traffic.
# Keep reverse-path filtering disabled to allow asymmetric guest paths.
net.ipv4.conf.default.rp_filter=0
net.ipv4.conf.all.rp_filter=0
"""

    kernel_hardening = f"""# Managed by basaltwater - kernel security hardening.
# Network security
{rp_filter_hardening}net.ipv4.tcp_syncookies=1
net.ipv4.conf.all.accept_redirects=0
net.ipv4.conf.default.accept_redirects=0
net.ipv4.conf.all.secure_redirects=0
net.ipv4.conf.default.secure_redirects=0
net.ipv6.conf.all.accept_redirects=0
net.ipv6.conf.default.accept_redirects=0
net.ipv4.conf.all.send_redirects=0
net.ipv4.conf.default.send_redirects=0
net.ipv4.icmp_echo_ignore_broadcasts=1
net.ipv4.icmp_ignore_bogus_error_responses=1
net.ipv4.conf.all.log_martians=1
net.ipv4.conf.default.log_martians=1
net.ipv4.conf.all.accept_source_route=0
net.ipv4.conf.default.accept_source_route=0
net.ipv6.conf.all.accept_source_route=0
net.ipv6.conf.default.accept_source_route=0

# Kernel security
kernel.dmesg_restrict=1
kernel.kptr_restrict=2
kernel.yama.ptrace_scope=1
kernel.unprivileged_bpf_disabled=1
net.core.bpf_jit_harden=2
fs.suid_dumpable=0
fs.protected_hardlinks=1
fs.protected_symlinks=1
fs.protected_fifos=2
fs.protected_regular=2
kernel.core_uses_pid=1
"""

    existing = None
    if os.path.exists(_SYSCTL_HARDENING_FILE):
        try:
            with open(_SYSCTL_HARDENING_FILE, "r") as f:
                existing = f.read()
        except OSError:
            existing = None
    if existing != kernel_hardening:
        with open(_SYSCTL_HARDENING_FILE, "w") as f:
            f.write(kernel_hardening)

    # The file records intent, not successful activation. Reconcile even when it
    # matches, so partial failures and later live drift are repaired on retry.
    # Kernel builds may omit features such as IPv6, Yama, or BPF JIT. Skip only
    # absent controls; failures writing an available control must stop setup.
    for line in kernel_hardening.splitlines():
        if not line or line.startswith("#"):
            continue
        key, desired = line.split("=", 1)
        if not os.path.exists("/proc/sys/" + key.replace(".", "/")):
            print(f"  ℹ Skipping unavailable kernel parameter {key}")
            continue
        current = run(f"sysctl -n {shlex.quote(key)}", capture_output=True)
        # Some controls, notably unprivileged_bpf_disabled=1, are irreversible
        # until reboot and may reject even a repeated write of the same value.
        if (current.stdout or "").strip() != desired:
            run(f"sysctl -w {shlex.quote(line)}")

    print("  ✓ Kernel hardening reconciled (available network and security settings)")


def configure_login_banners(config: SetupConfig) -> None:
    if is_dry_run():
        print("  [DRY-RUN] Would configure login banners")
        return

    changed = False
    for path in ("/etc/issue", "/etc/issue.net"):
        try:
            with open(path) as f:
                existing = f.read()
        except OSError:
            existing = None
        if existing != _ISSUE_BANNER:
            with open(path, "w") as f:
                f.write(_ISSUE_BANNER)
            changed = True

    if changed:
        print("  ✓ Login banners configured (authorized-use notice)")
    else:
        print("  ✓ Login banners already configured")


def _apparmor_kernel_enabled() -> bool:
    """Distinguish an inactive kernel from unavailable or failed observation."""
    result = run("aa-enabled -q", check=False)
    if result.returncode not in (0, 1):
        raise RuntimeError(
            f"Could not determine AppArmor kernel status (aa-enabled exit {result.returncode}); "
            "check privileges and the kernel security filesystem before retrying"
        )
    return result.returncode == 0


def configure_apparmor(config: SetupConfig) -> None:
    """Enable the distro loader without overriding package profile modes."""
    if config.dry_run or is_dry_run():
        print("  [DRY-RUN] Would configure AppArmor policy")
        return
    if not (is_vm() or is_hardware()):
        print("  ✓ Skipping AppArmor setup (privileged containers inherit host AppArmor)")
        return

    os.environ["DEBIAN_FRONTEND"] = "noninteractive"
    packages_installed = bool(missing_packages(("apparmor", "apparmor-utils")))
    if packages_installed:
        run(f"{_APT_GET} install -y -qq apparmor apparmor-utils")
    boot_state = run("systemctl is-enabled apparmor", check=False, capture_output=True)
    if boot_state.returncode != 0 or (getattr(boot_state, "stdout", None) or "").strip() != "enabled":
        run("systemctl enable apparmor")
        boot_state = run("systemctl is-enabled apparmor", check=False, capture_output=True)
        if boot_state.returncode != 0 or (getattr(boot_state, "stdout", None) or "").strip() != "enabled":
            raise RuntimeError("AppArmor service is not persistently enabled; repair its boot configuration and retry")

    already_active = _service_is_active("apparmor")
    enabled = _apparmor_kernel_enabled()
    # Starting is safe and idempotent for the oneshot loader, including when the
    # kernel is enabled but the service has not loaded its profiles. Never use
    # restart: AppArmor deliberately does not support stop/start as a reload.
    if not already_active or not enabled:
        run("systemctl start apparmor")
        if not enabled:
            enabled = _apparmor_kernel_enabled()

    if not enabled:
        print(
            "  ℹ AppArmor service enabled for boot, but kernel policy is inactive; "
            "review kernel and boot configuration before relying on protection"
        )
        return

    # The distro service is the canonical loader. It preserves each source
    # profile's enforce, complain, or unconfined mode and does not rewrite
    # package profiles or child profiles.
    if packages_installed or not already_active:
        run("systemctl reload apparmor")

    if not _ensure_browser_automation_userns_profile(
        force_reload=packages_installed or not already_active
    ):
        raise RuntimeError(
            "AppArmor browser-sandbox compatibility profile failed to load"
        )

    print(
        "  ✓ AppArmor enabled (package modes preserved; browser sandbox "
        "support verified)"
    )


def _audit_rule_fields(line: str) -> frozenset[tuple[str, str]]:
    """Normalize managed rules as printed by auditctl -l."""
    parts = line.split()
    fields = set()
    for option, value in zip(parts[::2], parts[1::2]):
        if option == "-S":
            fields.update((option, syscall) for syscall in value.split(",") if syscall != "all")
            continue
        if option == "-k":
            option, value = "-F", f"key={value}"
        if option == "-F" and value.startswith("perm="):
            value = "perm=" + "".join(sorted(value.removeprefix("perm=")))
        elif option == "-F" and value.startswith("dir="):
            value = value.rstrip("/") if value != "dir=/" else value
        fields.add((option, value))
    return frozenset(fields)


def _audit_rules_match(managed_rules: str, current_rules: str) -> bool:
    active = {_audit_rule_fields(line) for line in current_rules.splitlines() if line.startswith("-a ")}
    for line in managed_rules.splitlines():
        if not line.startswith("-a "):
            continue
        fields = _audit_rule_fields(line)
        if fields in active:
            continue
        options = dict(
            value.split("=", 1) for option, value in fields
            if option == "-F" and value.startswith(("arch=", "perm="))
        )
        if "arch" not in options or "perm" not in options or any(option == "-S" for option, _ in fields):
            return False
        # For implicit permission filters, auditctl lists the architecture's
        # expanded mask. A narrower explicit mask does not cover the rule.
        syscalls = audit_permission_syscalls(options["arch"], options["perm"])
        expanded = fields | {("-S", name) for name in syscalls}
        if expanded not in active:
            return False
    return True


def _audit_tool_env() -> dict[str, str]:
    """Ensure packaged audit tools in sbin are reachable during setup."""
    env = os.environ.copy()
    entries = [part for part in env.get("PATH", "").split(os.pathsep) if part]
    for directory in ("/usr/sbin", "/sbin", "/usr/bin", "/bin"):
        if directory not in entries:
            entries.append(directory)
    env["PATH"] = os.pathsep.join(entries)
    env["LC_ALL"] = "C"
    return env


def configure_auditd(config: SetupConfig) -> None:
    if is_dry_run():
        print("  [DRY-RUN] Would configure auditd rules")
        return

    if not can_manage_auditd(system_type=config.system_type):
        print("  ✓ Skipping auditd (not applicable to this machine or profile)")
        return

    os.environ["DEBIAN_FRONTEND"] = "noninteractive"
    if missing_packages(("auditd", "audispd-plugins")):
        run(f"{_APT_GET} install -y -qq auditd audispd-plugins")
    audit_env = _audit_tool_env()
    ausearch_check = run("ausearch --version", capture_output=True, check=False, env=audit_env)
    if ausearch_check.returncode != 0:
        # Repair a damaged package installation where dpkg still lists auditd
        # installed even though ausearch is missing or unusable.
        run(f"{_APT_GET} install -y -qq --reinstall auditd")
        ausearch_check = run("ausearch --version", capture_output=True, check=False, env=audit_env)
        if ausearch_check.returncode != 0:
            raise RuntimeError("auditd is required on this host but ausearch is unavailable")

    audit_rules = """# Managed by basaltwater - audit rules.
# Identity and authentication files
-a always,exit -F arch=b64 -F path=/etc/passwd -F perm=wa -k identity
-a always,exit -F arch=b32 -F path=/etc/passwd -F perm=wa -k identity
-a always,exit -F arch=b64 -F path=/etc/shadow -F perm=wa -k identity
-a always,exit -F arch=b32 -F path=/etc/shadow -F perm=wa -k identity
-a always,exit -F arch=b64 -F path=/etc/group -F perm=wa -k identity
-a always,exit -F arch=b32 -F path=/etc/group -F perm=wa -k identity
-a always,exit -F arch=b64 -F path=/etc/gshadow -F perm=wa -k identity
-a always,exit -F arch=b32 -F path=/etc/gshadow -F perm=wa -k identity
-a always,exit -F arch=b64 -F path=/etc/sudoers -F perm=wa -k sudoers
-a always,exit -F arch=b32 -F path=/etc/sudoers -F perm=wa -k sudoers
-a always,exit -F arch=b64 -F dir=/etc/sudoers.d/ -F perm=wa -k sudoers
-a always,exit -F arch=b32 -F dir=/etc/sudoers.d/ -F perm=wa -k sudoers

# SSH configuration changes
-a always,exit -F arch=b64 -F path=/etc/ssh/sshd_config -F perm=wa -k sshd_config
-a always,exit -F arch=b32 -F path=/etc/ssh/sshd_config -F perm=wa -k sshd_config
-a always,exit -F arch=b64 -F dir=/etc/ssh/sshd_config.d/ -F perm=wa -k sshd_config
-a always,exit -F arch=b32 -F dir=/etc/ssh/sshd_config.d/ -F perm=wa -k sshd_config

# Privileged command execution (setuid/setgid by non-root sessions)
-a always,exit -F arch=b64 -S execve -F euid=0 -F auid>=1000 -F auid!=-1 -k privileged
-a always,exit -F arch=b32 -S execve -F euid=0 -F auid>=1000 -F auid!=-1 -k privileged

# Kernel module loading/unloading
-a always,exit -F arch=b64 -F path=/sbin/insmod -F perm=x -k modules
-a always,exit -F arch=b32 -F path=/sbin/insmod -F perm=x -k modules
-a always,exit -F arch=b64 -F path=/sbin/rmmod -F perm=x -k modules
-a always,exit -F arch=b32 -F path=/sbin/rmmod -F perm=x -k modules
-a always,exit -F arch=b64 -F path=/sbin/modprobe -F perm=x -k modules
-a always,exit -F arch=b32 -F path=/sbin/modprobe -F perm=x -k modules
-a always,exit -F arch=b64 -S init_module,finit_module,delete_module -k modules

# Login and session tracking
-a always,exit -F arch=b64 -F path=/var/run/utmp -F perm=wa -k session
-a always,exit -F arch=b32 -F path=/var/run/utmp -F perm=wa -k session
-a always,exit -F arch=b64 -F path=/var/log/wtmp -F perm=wa -k session
-a always,exit -F arch=b32 -F path=/var/log/wtmp -F perm=wa -k session
-a always,exit -F arch=b64 -F path=/var/log/btmp -F perm=wa -k session
-a always,exit -F arch=b32 -F path=/var/log/btmp -F perm=wa -k session
"""

    os.makedirs("/etc/audit/rules.d", exist_ok=True)

    existing = None
    if os.path.exists(_AUDIT_RULES_FILE):
        try:
            with open(_AUDIT_RULES_FILE) as f:
                existing = f.read()
        except OSError:
            pass

    rules_changed = existing != audit_rules
    if rules_changed:
        write_text_atomic(_AUDIT_RULES_FILE, audit_rules, mode=0o640)

    if not _service_is_enabled("auditd"):
        run("systemctl enable auditd")
    # Debian's auditd unit deliberately refuses manual stop/restart. Starting
    # reconciles an inactive service; augenrules performs the supported live
    # rule reload when rules changed, auditd was inactive, or live rules drift.
    started = False
    if not _service_is_active("auditd"):
        service_result = run("systemctl start auditd", check=False)
        if service_result.returncode != 0:
            raise RuntimeError("auditd is required on this host but its service did not start")
        started = True

    def inspect_kernel_audit() -> tuple[str, str | None]:
        status = run("auditctl -s", capture_output=True, check=False, env=audit_env)
        enabled_match = re.search(r"^enabled\s+([012])\s*$", status.stdout or "", re.MULTILINE)
        if status.returncode != 0 or enabled_match is None:
            raise RuntimeError("Could not verify the kernel audit enable mode")
        mode = enabled_match.group(1)
        if mode == "0":
            return mode, None
        listed = run("auditctl -l", capture_output=True, check=False, env=audit_env)
        if listed.returncode != 0:
            raise RuntimeError("Could not verify the kernel audit rules")
        return mode, listed.stdout or ""

    if not rules_changed and not started:
        mode, listed_rules = inspect_kernel_audit()
        if mode == "0":
            print("  ⚠ Kernel auditing is disabled by host policy. Managed rules are staged for auditd.")
            return
        if listed_rules is not None and _audit_rules_match(audit_rules, listed_rules):
            print("  ✓ auditd already configured; service and rules reconciled")
            return

    load_result = run("augenrules --load", check=False, env=audit_env)
    if load_result.returncode != 0:
        raise RuntimeError("auditd is required on this host but its rules did not load")
    mode, listed_rules = inspect_kernel_audit()
    if mode == "0":
        print("  ⚠ Kernel auditing is disabled by host policy. Managed rules are staged for auditd.")
        return
    if listed_rules is None or not _audit_rules_match(audit_rules, listed_rules):
        if mode == "2":
            print("  ⚠ Kernel audit policy is immutable. Reboot required to load staged Basaltwater rules.")
            return
        raise RuntimeError("Managed audit rules are missing from the active kernel ruleset")
    if rules_changed:
        print("  ✓ auditd configured and live rules verified (identity, sudoers, SSH config, modules)")
    else:
        print("  ✓ auditd already configured; service and rules reconciled")


def _managed_text_matches(path: str, expected: str) -> bool:
    try:
        with open(path, encoding="utf-8") as file_obj:
            return file_obj.read() == expected
    except OSError:
        return False


def _pam_lockout_active() -> bool:
    """Confirm Debian's generated authentication paths enforce and clear lockout."""

    try:
        with open(_PAM_COMMON_AUTH, encoding="utf-8") as file_obj:
            lines = [line.strip() for line in file_obj if line.strip() and not line.lstrip().startswith("#")]
    except OSError:
        return False
    stack = []
    for line in lines:
        entry = _PAM_AUTH_LINE.fullmatch(line)
        if not entry:
            return False
        control, module, options = entry.groups()
        stack.append((control, os.path.basename(module), options or ""))
    try:
        deny = stack.index(("requisite", "pam_deny.so", ""))
    except ValueError:
        return False
    if (
        deny < 3
        or stack[0] != ("required", "pam_faillock.so", "preauth")
        or stack[deny - 1] != ("[default=die]", "pam_faillock.so", "authfail")
        or stack[deny + 1:deny + 2] != [("required", "pam_permit.so", "")]
        or stack[-1] != ("required", "pam_faillock.so", "authsucc")
    ):
        return False
    # Credential providers must jump over authfail and the deny fallback to
    # pam_permit on success, and fall through to the next provider on failure.
    for index, (control, _module, _options) in enumerate(stack[1:deny - 1], start=1):
        if control.split() != [f"[success={deny - index}", "default=ignore]"]:
            return False
    # An additional module may end the stack before authsucc. Accept only
    # straight-line controls and reject an extra or duplicated faillock hook.
    return all(
        control in {"required", "optional", "requisite"} and module != "pam_faillock.so"
        for control, module, _options in stack[deny + 2:-1]
    )


def configure_pam_lockout(config: SetupConfig) -> None:
    if is_dry_run():
        print("  [DRY-RUN] Would configure PAM account lockout")
        return

    if not (is_vm() or is_hardware()):
        print("  ✓ Skipping PAM lockout (not applicable to containers)")
        return

    faillock_conf = """# Managed by basaltwater - account lockout settings.
deny = 5
fail_interval = 900
unlock_time = 600
silent
"""

    profiles = {
        _PAM_FAILLOCK_PROFILE + "-preauth": """Name: basaltwater account lockout check
Default: yes
Priority: 1000000
Auth-Type: Primary
Auth:
\trequired pam_faillock.so preauth
""",
        _PAM_FAILLOCK_PROFILE: """Name: basaltwater account lockout failure accounting
Default: yes
Priority: -1000000
Auth-Type: Primary
Auth:
\t[default=die] pam_faillock.so authfail
""",
        _PAM_FAILLOCK_PROFILE + "-authsucc": """Name: basaltwater account lockout success accounting
Default: yes
Priority: -1000000
Auth-Type: Additional
Auth:
\trequired pam_faillock.so authsucc
""",
    }

    changed_profiles = {
        path: content for path, content in profiles.items()
        if not _managed_text_matches(path, content)
    }
    settings_match = _managed_text_matches(_FAILLOCK_CONF, faillock_conf)
    if not changed_profiles and settings_match and _pam_lockout_active():
        print("  ✓ PAM lockout already configured")
        return

    os.makedirs(os.path.dirname(_PAM_FAILLOCK_PROFILE), exist_ok=True)
    for path, content in changed_profiles.items():
        write_text_atomic(path, content, mode=0o644)
    if not settings_match:
        write_text_atomic(_FAILLOCK_CONF, faillock_conf, mode=0o644)

    os.environ["DEBIAN_FRONTEND"] = "noninteractive"
    result = run(
        "pam-auth-update --enable faillock-basaltwater-preauth faillock-basaltwater faillock-basaltwater-authsucc",
        check=False,
    )
    if result.returncode != 0:
        raise RuntimeError("PAM lockout profile could not be enabled")
    if not _pam_lockout_active():
        raise RuntimeError("PAM lockout is absent from the active auth stack or its controls are out of order")

    print("  ✓ PAM account lockout configured (5 failures in 15 min → 10 min lockout)")


def configure_security_monitor(config: SetupConfig) -> None:
    """Set up a systemd timer that checks security logs every 15 minutes.

    Monitors fail2ban ban events, auditd key events (identity, sudoers, SSH
    config, kernel modules, privileged execs), and SSH auth failures, then
    sends notifications via the configured basaltwater targets.
    """
    if not (is_vm() or is_hardware()):
        print("  ✓ Skipping security monitor (not applicable to containers)")
        return

    # Without this marker a missing state file is reported as a coverage gap.
    if not (config.dry_run or is_dry_run() or os.path.lexists(_SECURITY_MONITOR_STATE)):
        os.makedirs(os.path.dirname(_SECURITY_MONITOR_STATE), exist_ok=True)
        write_json_atomic(_SECURITY_MONITOR_STATE, {"first_run": True}, mode=0o600)
    configured = configure_maintenance_timer(
        service_name="security-monitor",
        service_desc="Security event monitor",
        timer_desc="Security event monitor (every 15 minutes)",
        script_path=_SECURITY_MONITOR_SCRIPT,
        schedule="*:0/15",
        check_name="Security event monitor",
        randomized_delay="2min",
        timeout="10min",
        purpose="monitor",
        environment={
            "BASALTWATER_AUDIT_REQUIRED": (
                "1" if auditd_managed_system_type(config.system_type) else "0"
            ),
        },
    )
    if not configured:
        raise RuntimeError("Security event monitor timer failed verification")


def configure_auto_updates(config: SetupConfig) -> None:
    """Schedule independent Debian security and guarded distribution updates."""
    if config.dry_run or is_dry_run():
        print("  [DRY-RUN] Would configure automatic package updates")
        return
    if not can_manage_system_services(config.machine_type):
        print("  ✓ Skipping automatic update timer (machine cannot manage system services)")
        return

    configured = configure_maintenance_timer(
        service_name="auto-update-apt",
        service_desc="Auto-update APT packages",
        timer_desc="Auto-update APT packages daily",
        script_path="/opt/basaltwater/common/service_tools/auto_update_apt.py",
        schedule="*-*-* 06:00:00",
        check_name="APT packages",
        purpose="auto-update",
    )
    if not configured:
        raise RuntimeError("APT update timer failed verification")


def configure_firewall_web(config: SetupConfig) -> None:
    if not can_manage_firewall(config.machine_type):
        print("  ✓ Skipping firewall configuration (machine cannot enforce firewall policy)")
        return
    _verify_ssh_firewall_peer(config)
    result = run("ufw status 2>/dev/null | grep -q 'Status: active'", check=False)
    firewall_active = result.returncode == 0
    preflight_status_verified = False
    existing_entries: list[tuple[int, str, str, str, str]] = []
    numbered_stdout: str | None = None
    if firewall_active:
        preflight_status_verified = _preflight_source_restricted_firewall(
            config, include_rdp=False
        )
        existing_entries, numbered_stdout = _inspect_active_ufw_rules()
    if not firewall_active:
        if missing_packages(("ufw",)):
            os.environ["DEBIAN_FRONTEND"] = "noninteractive"
            run(f"{_APT_GET} install -y -qq ufw")
        for command in ("ufw default deny incoming", "ufw default allow outgoing"):
            policy_result = _run_ufw(command, check=True)
            if policy_result.returncode != 0:
                raise _ufw_failure("Failed to configure firewall defaults", policy_result)
    mutated = _configure_ssh_firewall(
        config,
        existing_entries=existing_entries,
        numbered_stdout=numbered_stdout,
        prune=firewall_active,
    )
    web_ports, web_mutated = _configure_managed_web_ports(
        config,
        existing_entries=existing_entries,
        numbered_stdout=None if mutated else numbered_stdout,
        prune=firewall_active,
    )
    mutated = mutated or web_mutated
    mutated = _configure_mdns_firewall(
        config,
        existing_entries=existing_entries,
        numbered_stdout=None if mutated else numbered_stdout,
        prune=firewall_active,
    ) or mutated

    if firewall_active:
        _verify_source_restricted_firewall(
            config,
            web_ports=web_ports,
            include_rdp=False,
            status_already_verified=preflight_status_verified and not mutated,
        )
        print(
            "  ✓ Firewall already active; web ports reconciled: "
            + ", ".join(str(port) for port in web_ports)
        )
        return

    result = _run_ufw("ufw --force enable")
    if result.returncode != 0:
        if is_container():
            print("  ⚠ Firewall could not be enabled (container may lack capabilities)")
        else:
            raise RuntimeError("Firewall could not be enabled (check command output)")
        return
    _verify_new_firewall(config, web_ports=web_ports, include_rdp=False)

    print(
        "  ✓ Firewall configured (SSH; web TCP ports: "
        + ", ".join(str(port) for port in web_ports)
        + ")"
    )


def configure_firewall_ssh_only(config: SetupConfig, *, active_only: bool = False) -> None:
    """Configure SSH and optional mDNS without adding web or RDP access.

    Minimal target enrollment uses ``active_only`` to reconcile an existing
    firewall before delivery without enabling a firewall on a fresh target.
    """
    if not can_manage_firewall(config.machine_type):
        print("  ✓ Skipping firewall configuration (machine cannot enforce firewall policy)")
        return
    _verify_ssh_firewall_peer(config)
    result = run("ufw status 2>/dev/null | grep -q 'Status: active'", check=False)
    firewall_active = result.returncode == 0
    if active_only and not firewall_active:
        return

    preflight_status_verified = False
    existing_entries: list[tuple[int, str, str, str, str]] = []
    numbered_stdout: str | None = None
    if firewall_active:
        preflight_status_verified = _preflight_source_restricted_firewall(
            config, include_rdp=False
        )
        existing_entries, numbered_stdout = _inspect_active_ufw_rules()
    if not firewall_active:
        if missing_packages(("ufw",)):
            os.environ["DEBIAN_FRONTEND"] = "noninteractive"
            run(f"{_APT_GET} install -y -qq ufw")
        for command in ("ufw default deny incoming", "ufw default allow outgoing"):
            policy_result = _run_ufw(command, check=True)
            if policy_result.returncode != 0:
                raise _ufw_failure("Failed to configure firewall defaults", policy_result)
    mutated = _configure_ssh_firewall(
        config,
        existing_entries=existing_entries,
        numbered_stdout=numbered_stdout,
        prune=firewall_active,
    )
    mutated = _configure_mdns_firewall(
        config,
        existing_entries=existing_entries,
        numbered_stdout=None if mutated else numbered_stdout,
        prune=firewall_active,
    ) or mutated

    if firewall_active:
        _verify_source_restricted_firewall(
            config,
            web_ports=[],
            include_rdp=False,
            status_already_verified=preflight_status_verified and not mutated,
        )
        print("  ✓ Firewall already configured")
        return
    
    result = _run_ufw("ufw --force enable")
    if result.returncode != 0:
        if is_container():
            print("  ⚠ Firewall could not be enabled (container may lack capabilities)")
        else:
            raise RuntimeError("Firewall could not be enabled (check command output)")
        return

    _verify_new_firewall(config, web_ports=None, include_rdp=False)
    ssh_policy = (
        "SSH source-restricted"
        if config.effective_ssh_sources()
        else "SSH rate-limited"
    )
    print(f"  ✓ Firewall configured ({ssh_policy})")


def _proxmox_management_entries() -> list[dict[str, object]] | None:
    result = run(
        "pvesh get /cluster/firewall/ipset/management --output-format json",
        check=False,
        capture_output=True,
    )
    stdout = getattr(result, "stdout", None)
    if result.returncode != 0 or not isinstance(stdout, str):
        return None
    try:
        payload = json.loads(stdout)
    except json.JSONDecodeError as exc:
        raise RuntimeError("Could not parse the Proxmox management IP set") from exc
    if not isinstance(payload, list) or not all(
        isinstance(entry, dict) for entry in payload
    ):
        raise RuntimeError("Proxmox returned an invalid management IP set")
    return payload


def _proxmox_firewall_options(endpoint: str) -> dict[str, object]:
    result = run(f"pvesh get {endpoint}/options --output-format json", check=False, capture_output=True)
    if result.returncode != 0:
        raise RuntimeError("Could not inspect Proxmox firewall options")
    try:
        options = json.loads(result.stdout or "")
    except (TypeError, json.JSONDecodeError) as exc:
        raise RuntimeError("Could not parse Proxmox firewall options") from exc
    if not isinstance(options, dict):
        raise RuntimeError("Proxmox returned invalid firewall options")
    return options


def _check_proxmox_firewall(*, require_enabled: bool) -> dict[str, object]:
    """Check native node policy and its chosen backend without changing either."""
    cluster = _proxmox_firewall_options("/cluster/firewall")
    node = _proxmox_firewall_options("/nodes/$(hostname -s)/firewall")
    if node.get("enable", 1) not in (1, True):
        raise RuntimeError("The node firewall is disabled; enable it before applying management sources")
    if cluster.get("policy_in", "DROP") not in ("DROP", "REJECT"):
        raise RuntimeError("Proxmox input policy must be DROP or REJECT to filter management access")
    if require_enabled and cluster.get("enable", 0) not in (1, True):
        raise RuntimeError("Proxmox cluster firewall enablement did not persist")
    nftables = node.get("nftables", 0) in (1, True)
    service = "proxmox-firewall" if nftables else "pve-firewall"
    active = run(f"systemctl is-active --quiet {service}", check=False, capture_output=True)
    if active.returncode != 0:
        raise RuntimeError(f"Selected Proxmox firewall backend {service} is not active")
    compiler = "/usr/libexec/proxmox/proxmox-firewall" if nftables else "pve-firewall"
    command = f"{compiler} compile"
    # Perl emits locale warnings before compiling when an SSH client forwards
    # a locale absent on this host. C is always available and overrides all
    # inherited locale categories without changing the setup environment.
    compiled = run(command, check=False, capture_output=True, env={**os.environ, "LC_ALL": "C"})
    detail = (getattr(compiled, "stderr", "") or "").strip()
    if compiled.returncode != 0:
        failure = "Proxmox firewall configuration could not be compiled"
    # The legacy compiler warns about invalid rules while still exiting zero.
    elif not nftables and detail:
        failure = "Proxmox firewall compilation warnings require operator review"
    else:
        return cluster
    detail = detail or (getattr(compiled, "stdout", "") or "").strip()
    if len(detail) > 2048:
        detail = detail[:2048] + "\n[truncated]"
    raise RuntimeError(
        f"{failure} ({command}, exit {compiled.returncode}). "
        f"Inspect full output with LC_ALL=C {command}."
        + (f"\nCompiler diagnostics:\n{detail}" if detail else "")
    )


def _verify_proxmox_single_node_activation() -> None:
    """Keep first activation on multi-node clusters in the operator's hands."""
    result = run("pvesh get /nodes --output-format json", check=False, capture_output=True)
    try:
        nodes = json.loads(result.stdout or "null") if result.returncode == 0 else None
    except (ValueError, TypeError) as exc:
        raise RuntimeError("Could not verify Proxmox cluster membership before firewall activation") from exc
    if not isinstance(nodes, list) or not nodes or not all(
        isinstance(node, dict) and isinstance(node.get("node"), str) and node["node"] for node in nodes
    ):
        raise RuntimeError("Could not verify Proxmox cluster membership before firewall activation")
    if len(nodes) != 1:
        raise RuntimeError(
            "Enable the firewall explicitly in Proxmox after checking management access on every cluster node, then rerun setup"
        )


def _proxmox_source_key(source: str) -> str:
    validated = validate_network_ip_or_cidr(source, "Proxmox management source")
    return str(ipaddress.ip_network(validated, strict=False))


def _verify_proxmox_sources(
    desired_sources: list[str], *, allow_stale: bool = False,
) -> list[dict[str, object]]:
    entries = _proxmox_management_entries()
    if entries is None:
        raise RuntimeError("Could not verify the Proxmox management IP set")
    desired = {_proxmox_source_key(source) for source in desired_sources}
    actual = set()
    stale = []
    for entry in entries:
        cidr = entry.get("cidr")
        if not isinstance(cidr, str):
            raise RuntimeError("Proxmox management entry has no CIDR")
        key = _proxmox_source_key(cidr)
        if not entry.get("nomatch", False):
            actual.add(key)
        if str(entry.get("comment", "")).startswith(_PROXMOX_MANAGEMENT_COMMENT_PREFIX) and key not in desired:
            stale.append(cidr)
    if not desired.issubset(actual) or (stale and not allow_stale):
        raise RuntimeError("Proxmox management source reconciliation did not persist")
    return entries


def configure_proxmox_management_firewall(config: SetupConfig) -> None:
    """Reconcile native Proxmox management sources and enable its firewall."""

    desired_sources = [
        validate_network_ip_or_cidr(source, "Proxmox management source")
        for source in config.effective_access_sources()
    ]
    if is_dry_run():
        print("  [DRY-RUN] Would verify native firewall policy and reconcile managed Proxmox sources")
        return
    cluster_options = _check_proxmox_firewall(require_enabled=False) if desired_sources else None
    activate = cluster_options is not None and cluster_options.get("enable", 0) not in (1, True)
    if activate:
        _verify_proxmox_single_node_activation()
    existing_entries = _proxmox_management_entries()
    if existing_entries is None and not desired_sources:
        print("  ✓ Proxmox management access filter not requested")
        return

    existing_by_cidr = {
        str(entry.get("cidr")): entry
        for entry in existing_entries or []
        if isinstance(entry.get("cidr"), str)
    }
    existing_by_key = {_proxmox_source_key(cidr): entry for cidr, entry in existing_by_cidr.items()}
    desired_set = {_proxmox_source_key(source) for source in desired_sources}
    for source in desired_sources:
        requested = ipaddress.ip_network(_proxmox_source_key(source))
        for cidr, entry in existing_by_cidr.items():
            if entry.get("nomatch", False):
                excluded = ipaddress.ip_network(_proxmox_source_key(cidr))
                if requested.version == excluded.version and requested.overlaps(excluded):
                    raise RuntimeError("An excluded management IP-set entry overlaps a requested source")

    connection = os.environ.get("SSH_CONNECTION", "").split()
    if desired_sources and connection:
        if len(connection) != 4 or not validate_ip_address(connection[0]):
            raise RuntimeError("Cannot verify the current SSH peer before enabling the firewall")
        peer = ipaddress.ip_address(connection[0])
        retained = [cidr for cidr, entry in existing_by_cidr.items()
                    if not str(entry.get("comment", "")).startswith(_PROXMOX_MANAGEMENT_COMMENT_PREFIX)
                    and not entry.get("nomatch", False)]
        allowed = [ipaddress.ip_network(_proxmox_source_key(cidr)) for cidr in desired_sources + retained]
        excluded = [ipaddress.ip_network(_proxmox_source_key(cidr)) for cidr, entry in existing_by_cidr.items()
                    if entry.get("nomatch", False)]
        if not any(peer in network for network in allowed) or any(peer in network for network in excluded):
            raise RuntimeError("Current SSH peer is outside the requested or retained management sources")

    if existing_entries is None:
        result = run(
            "pvesh create /cluster/firewall/ipset --name management "
            "--comment 'Proxmox standard management access set'",
            check=False,
        )
        if result.returncode != 0:
            raise RuntimeError("Could not create the Proxmox management IP set")

    for source in desired_sources:
        if _proxmox_source_key(source) in existing_by_key:
            continue
        comment = f"{_PROXMOX_MANAGEMENT_COMMENT_PREFIX} {source}"
        result = run(
            "pvesh create /cluster/firewall/ipset/management "
            f"--cidr {shlex.quote(source)} --comment {shlex.quote(comment)}",
            check=False,
        )
        if result.returncode != 0:
            raise RuntimeError(
                f"Could not add Proxmox management source {source}"
            )

    # Keep old access sources until new entries and native enablement are verified.
    if desired_sources:
        _verify_proxmox_sources(desired_sources, allow_stale=True)
        try:
            if activate:
                result = run("pvesh set /cluster/firewall/options --enable 1", check=False)
                if result.returncode != 0:
                    raise RuntimeError("Could not enable the Proxmox cluster firewall")
            _check_proxmox_firewall(require_enabled=True)
        except Exception:
            if activate:
                restored = run("pvesh set /cluster/firewall/options --enable 0", check=False)
                if restored.returncode != 0:
                    raise RuntimeError("Firewall activation failed and previous enablement could not be restored")
            raise

    for cidr, entry in existing_by_cidr.items():
        comment = entry.get("comment")
        if (
            not isinstance(comment, str)
            or not comment.startswith(_PROXMOX_MANAGEMENT_COMMENT_PREFIX)
            or _proxmox_source_key(cidr) in desired_set
        ):
            continue
        encoded_cidr = quote(cidr, safe="")
        result = run(
            f"pvesh delete /cluster/firewall/ipset/management/{encoded_cidr}",
            check=False,
        )
        if result.returncode != 0:
            raise RuntimeError(
                f"Could not remove stale Proxmox management source {cidr}"
            )

    verified_entries = _verify_proxmox_sources(desired_sources)
    if not desired_sources:
        print("  ✓ Proxmox managed access sources cleared; firewall state preserved")
        return

    print(
        "  ✓ Proxmox managed access sources verified: "
        + ", ".join(desired_sources)
    )
    retained_sources = [str(entry["cidr"]) for entry in verified_entries
                        if _proxmox_source_key(str(entry["cidr"])) not in desired_set]
    if retained_sources:
        print("  Retained operator management entries: " + ", ".join(retained_sources))
    print("  Proxmox's implicit cluster access and existing firewall rules remain in effect")


def configure_auto_restart(config: SetupConfig) -> None:
    """Configure automatic restart at 2 AM when updates require it."""
    if not can_restart_system():
        print("  ✓ Skipping automatic restart service (machine cannot restart itself)")
        return

    if not is_dry_run() and can_modify_kernel():
        install_kernel_restart_hook()

    configured = configure_maintenance_timer(
        service_name="auto-restart-if-needed",
        service_desc="Auto-restart system if needed",
        timer_desc="Auto-restart system if needed (daily at 2 AM)",
        script_path="/opt/basaltwater/common/service_tools/auto_restart_if_needed.py",
        schedule="*-*-* 02:00:00",
        on_boot_sec="30min",
        check_name="Automatic restart",
        randomized_delay="10min",
        timeout="10min",
        network_online=False,
        purpose="check",
    )
    if not configured:
        raise RuntimeError("Automatic restart timer failed verification")


def configure_cleanup_maintenance(config: SetupConfig) -> None:
    """Configure separate system and user-scoped recurring cleanup jobs."""
    if not validate_username(config.username):
        raise ValueError(f"Invalid user cache username: {config.username}")
    if is_dry_run():
        print("  [DRY-RUN] Would configure cleanup maintenance")
        return

    journal_conf = (
        f"[Journal]\n"
        f"SystemMaxUse={JOURNAL_MAX_USE}\n"
        f"RuntimeMaxUse={JOURNAL_MAX_USE}\n"
    )
    journal_changed = not _managed_text_matches(_JOURNAL_CONF_FILE, journal_conf)
    if journal_changed:
        os.makedirs(_JOURNAL_CONF_DIR, exist_ok=True)
        with open(_JOURNAL_CONF_FILE, "w") as f:
            f.write(journal_conf)

    if journal_changed or not _service_is_active("systemd-journald"):
        journal_result = run("systemctl restart systemd-journald", check=False)
        if journal_result.returncode != 0:
            print("  ⚠ Journal limits written but journald could not be restarted")

    with batch_maintenance_timers():
        configured = configure_maintenance_timer(
            service_name="cleanup-maintenance",
            service_desc="Cleanup temporary files and package caches",
            timer_desc="Cleanup temporary files and package caches (weekly)",
            script_path="/opt/basaltwater/common/service_tools/cleanup_maintenance.py",
            schedule="Sun *-*-* 03:30:00",
            check_name="Cleanup maintenance",
            randomized_delay="30min",
            timeout="1h",
            network_online=False,
            purpose="job",
        )
        if not configured:
            raise RuntimeError("Cleanup maintenance timer failed verification")

        if config.username == "root":
            print("  ℹ User cache maintenance skipped for the root account")
            return

        user_cache_configured = configure_maintenance_timer(
            service_name="user-cache-maintenance",
            service_desc="Prune configured user developer-tool caches",
            timer_desc="Prune configured user developer-tool caches (daily)",
            script_path="/opt/basaltwater/common/service_tools/user_cache_launcher.py",
            script_args=("--user", config.username),
            isolated_python=True,
            schedule="*-*-* 07:00:00",
            check_name="User cache maintenance",
            randomized_delay="30min",
            timeout="1h",
            network_online=False,
            purpose="job",
        )
        if not user_cache_configured:
            raise RuntimeError("User cache maintenance timer failed verification")
