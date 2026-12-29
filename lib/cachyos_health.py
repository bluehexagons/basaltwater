"""Bounded, read-only host observations shared by setup and the desktop doctor."""

from __future__ import annotations

import ipaddress
import json
from pathlib import Path
import pwd
import re
import shlex
import shutil
import stat
import time

from lib.atomic_io import read_regular_file
from lib.validation import validate_filesystem_path, validate_network_ip, validate_network_port
from lib.validators import validate_username


UFW_RULE_FILES = (Path("/etc/ufw/user.rules"), Path("/etc/ufw/user6.rules"))
SYNC_DATABASES = Path("/var/lib/pacman/sync")
SYSTEM_UNITS = Path("/etc/systemd/system")
WEEKLY_CLEANUP = Path("/usr/local/lib/basaltwater-cachyos-cleanup")
WEEKLY_CLEANUP_SOURCE = Path("scripts/cachyos-cleanup")
# systemd names units created by systemd-run without --unit this way.
_TRANSIENT_UNIT = re.compile(r"run-(?:p[0-9]+-i[0-9]+|r[0-9a-f]+|u[0-9]+)\.(?:scope|service)")


def _unit_properties(probe, uid: int, unit: str, names: tuple[str, ...]) -> dict[str, str] | None:
    """Return exactly the requested system unit properties, or None."""
    status, output = probe([
        "/usr/bin/systemctl", "show", unit, *["--property=" + name for name in names],
    ], uid)
    values = dict(line.split("=", 1) for line in output.splitlines() if "=" in line)
    return values if (status == "ok" and len(output.splitlines()) == len(names)
                      and set(values) == set(names)) else None


def collect_ssh_health(probe, uid: int, *, enabled: bool) -> list[tuple[str, str, str]]:
    """Observe owned SSH units without privilege, activation, or reading keys."""
    from common.cachyos_ssh import SERVICE, BOOTSTRAP_SERVICE

    main = _unit_properties(probe, uid, SERVICE, ("LoadState", "ActiveState", "UnitFileState"))
    known = bool(main and main["LoadState"] in {"loaded", "not-found", "masked"}
                 and main["ActiveState"] in {"active", "inactive", "failed"}
                 and main["UnitFileState"] in {"", "enabled", "disabled", "masked", "static"})
    expected = False
    if known:
        expected = (main["LoadState"] == "loaded" and main["ActiveState"] == "active"
                    and main["UnitFileState"] == "enabled") if enabled else (
                        main["ActiveState"] == "inactive" and main["UnitFileState"] in {"", "disabled", "masked"})
    results = [("service.ssh", "available" if expected else "failed" if known else "deferred",
                "Managed SSH unit active and enabled at boot; authentication and client connectivity are not verified."
                if expected and enabled else "Managed SSH unit is inactive and not enabled."
                if expected else "Managed SSH unit differs from the selected policy; inspect its system service locally."
                if known else "Managed SSH unit state unavailable or unrecognized; inspect systemctl locally.")]
    window = _unit_properties(probe, uid, BOOTSTRAP_SERVICE, (
        "LoadState", "ActiveState", "RuntimeMaxUSec", "Transient", "KillMode", "Restart",
    ))
    state, reason = "deferred", "Temporary SSH bootstrap state unavailable or unrecognized."
    if window and window["LoadState"] == "not-found" and window["ActiveState"] == "inactive":
        state, reason = "available", "No temporary SSH password bootstrap unit loaded."
    elif window and window["LoadState"] == "loaded":
        if window["ActiveState"] in {"inactive", "failed"}:
            state, reason = "available", "Temporary SSH password bootstrap is closed."
        elif window["ActiveState"] == "active":
            limit = re.fullmatch(r"([1-9][0-9]{0,9})(us|ms|s|min|h)", window["RuntimeMaxUSec"])
            seconds = int(limit[1]) * {"us": 0.000001, "ms": 0.001, "s": 1, "min": 60, "h": 3600}[limit[2]] if limit else 0
            bounded = (enabled and 0 < seconds <= 3600 and window["Transient"] == "yes"
                       and window["KillMode"] == "control-group" and window["Restart"] == "no")
            state = "deferred" if bounded else "failed"
            reason = ("Temporary password access is active on port 2222 with a bounded lifetime; copy a key and test port 22."
                      if bounded else "Active SSH bootstrap is not safely bounded or SSH is deselected; close it and inspect its unit.")
    results.append(("security.ssh-bootstrap", state, reason))
    return results


def collect_sunshine_health(probe, uid: int, *, bus_ready: bool) -> list[tuple[str, str, str]]:
    """Observe service state and optional VA-API profiles without starting capture."""
    unit = "app-dev.lizardbyte.app.Sunshine.service"
    status, output = probe([
        "/usr/bin/systemctl", "--user", "show", unit,
        "--property=ActiveState", "--property=Result",
    ], uid) if bus_ready else ("error", "")
    values = dict(line.split("=", 1) for line in output.splitlines() if "=" in line)
    known = status == "ok" and len(output.splitlines()) == 2 and set(values) == {"ActiveState", "Result"}
    failed = known and (values["ActiveState"] == "failed" or values["Result"] in {
        "core-dump", "signal", "exit-code", "timeout", "start-limit-hit", "watchdog", "resources",
    })
    active = known and values["ActiveState"] == "active" and values["Result"] == "success"
    results = [("service.sunshine", "failed" if failed else "available" if active else "deferred",
                "Sunshine user service failed; inspect its journal and encoder/capture settings locally."
                if failed else "Sunshine user service active; capture, input, encoding, and client streaming are not verified."
                if active else "Sunshine user service inactive or unverified; it may have been quit for this session. "
                "Setup enables it at KDE login; inspect its service locally if streaming was expected.")]
    status, output = probe([
        "/usr/bin/systemctl", "--user", "show", unit, "--property=UnitFileState",
    ], uid) if bus_ready else ("error", "")
    match = re.fullmatch(r"UnitFileState=([a-z-]+)\s*", output) if status == "ok" else None
    enabled = bool(match and match[1] == "enabled")
    disabled = bool(match and match[1] in {
        "disabled", "masked", "masked-runtime", "enabled-runtime", "linked", "linked-runtime",
        "static", "indirect", "generated", "transient",
    })
    results.append(("startup.sunshine", "available" if enabled else "failed" if disabled else "deferred",
                    "Sunshine user service enabled at KDE login; streaming behavior is not verified."
                    if enabled else "Sunshine login startup disabled, temporary, or overridden; inspect its user unit "
                    "and rerun setup with --sunshine if login startup is wanted."
                    if disabled else "Sunshine login startup unverified; inspect its user unit in the KDE session."))
    if not shutil.which("vainfo", path="/usr/bin:/bin"):
        results.append(("graphics.sunshine-vaapi", "deferred",
                        "VA-API profiles unverified; libva-utils supplies vainfo for Intel/AMD diagnostics. "
                        "NVIDIA uses a separate encoder; no GPU drivers were changed."))
        return results
    for node in sorted(Path("/dev/dri").glob("renderD[0-9]*"))[:4]:
        try:
            if not re.fullmatch(r"renderD[0-9]{1,6}", node.name) or not stat.S_ISCHR(node.lstat().st_mode):
                continue
        except OSError:
            continue
        status, output = probe(["/usr/bin/vainfo", "--display", "drm", "--device", str(node)], uid)
        if status == "ok" and re.search(
            r"^\s*VAProfileH264High\s*:\s*VAEntrypointEncSlice(?:LP)?\s*$", output, re.M,
        ):
            results.append(("graphics.sunshine-vaapi", "available",
                            "VA-API reports an H.264 High encoding profile; live encoding and streaming are not verified."))
            return results
    results.append(("graphics.sunshine-vaapi", "deferred",
                    "No usable H.264 High VA-API encoding profile observed; inspect GPU drivers and render-node access. "
                    "This does not rule out NVIDIA or other encoders."))
    return results


def collect_t3_service_health(probe, uid: int, *, bus_ready: bool, web: bool, desktop: bool) -> list[tuple[str, str, str]]:
    """Observe T3 activity and login policy without starting either user unit."""
    from common.cachyos_steps import T3_SERVICE

    def properties(unit: str) -> dict[str, str] | None:
        if not bus_ready:
            return None
        status, output = probe([
            "/usr/bin/systemctl", "--user", "--no-pager", "show",
            "--property=LoadState", "--property=ActiveState", "--property=UnitFileState", unit,
        ], uid)
        lines = output.splitlines()
        values = dict(line.split("=", 1) for line in lines if "=" in line)
        if status != "ok" or len(lines) != 3 or set(values) != {"LoadState", "ActiveState", "UnitFileState"}:
            return None
        if values["LoadState"] == "not-found":
            return values if values["ActiveState"] == "inactive" and not values["UnitFileState"] else None
        return values if values["LoadState"] in {"loaded", "masked", "error", "bad-setting"} else None

    unknown = ("deferred", "T3 unit state unverified. Inspect systemctl --user in the desktop session.")
    service = startup = unknown
    managed = properties(T3_SERVICE)
    if managed:
        if managed["ActiveState"] == "active":
            if desktop:
                service = ("failed", "Managed web service active while desktop mode is selected. Check T3 completion.")
            else:
                service = ("available", "Managed web service active. Functional readiness is unverified.")
        elif managed["ActiveState"] in {"inactive", "failed"}:
            if web:
                service = ("failed", "Selected web service inactive or failed. Inspect systemctl --user status basaltwater-cachyos-t3.")
            elif desktop and managed["ActiveState"] == "inactive":
                service = ("deferred", "Managed web service stopped as expected for desktop mode.")
            else:
                service = ("deferred", "Managed web service not active. Selection may be unknown.")

        policy = managed["UnitFileState"]
        if managed["LoadState"] == "not-found" or policy in {
            "enabled", "enabled-runtime", "disabled", "masked", "masked-runtime", "static",
            "indirect", "linked", "linked-runtime", "generated", "transient",
        }:
            if web and policy == "enabled" and managed["LoadState"] == "loaded":
                startup = ("available", "Managed web service enabled at login.")
            elif web:
                startup = ("failed", "Selected web service missing or not persistently enabled. Check T3 completion and the user unit.")
            elif desktop and policy in {"enabled", "enabled-runtime"}:
                startup = ("failed", "Managed web service enabled in desktop mode. Check T3 completion before the next login.")
            elif desktop and (managed["LoadState"] == "not-found" or policy == "disabled"):
                startup = ("available", "Managed web service not enabled in desktop mode.")

    upstream = properties("t3code.service")
    other = unknown
    if upstream:
        if (web or desktop) and upstream["LoadState"] != "not-found":
            other = ("failed", "An upstream T3 user unit blocks managed setup even when stopped. Manage it with its original installer.")
        elif upstream["ActiveState"] == "active":
            other = ("available", "Upstream T3 user service active. Functional readiness is unverified.")
        else:
            other = ("deferred", "Upstream T3 user service not observed active.")
    results = [("service.t3code", *service), ("service.t3code-upstream", *other)]
    if web or desktop:
        results.append(("startup.t3code-web", *startup))
    return results


def collect_t3_storage_health(home: Path, uid: int) -> list[tuple[str, str, str]]:
    """Inspect only default desktop state metadata, never token or DB contents."""
    paths = (home / ".t3", home / ".t3/userdata", home / ".t3/userdata/clerk-tokens.json")
    for index, path in enumerate(paths):
        try:
            info = path.lstat()
        except FileNotFoundError:
            if index == 2:
                break  # Login may not have created this optional file yet.
            return [("security.t3-storage", "deferred", "Default T3 desktop state not created yet.")]
        except OSError:
            return [("security.t3-storage", "deferred", "Default T3 desktop state permissions unavailable.")]
        correct_type = stat.S_ISREG(info.st_mode) if index == 2 else stat.S_ISDIR(info.st_mode)
        if info.st_uid != uid or not correct_type or (index < 2 and info.st_mode & 0o077):
            return [("security.t3-storage", "failed",
                     "Default T3 desktop state has unsafe ownership, type, or permissions; "
                     "inspect ~/.t3 locally and rerun desktop setup after resolving unsafe paths.")]
        if index == 2 and info.st_mode & 0o077:
            return [("security.t3-storage", "deferred",
                     "The Clerk token file has permissive mode bits, but private parent directories block "
                     "other users. Desktop setup restricts it; the app may recreate it with permissive settings.")]
    return [("security.t3-storage", "available",
             "Default T3 desktop state directories and any Clerk token file are private; contents were not read.")]


def _failed_units(output: str, scope: str) -> tuple[str, str]:
    """Count failed units without publishing their names."""
    # The first column can be a status marker before the unit name.
    names = [next((field for field in line.split() if "." in field), "") for line in output.splitlines() if line.strip()]
    transient = sum(bool(_TRANSIENT_UNIT.fullmatch(name)) for name in names)
    failed = len(names) - transient
    manager = "systemctl --user" if scope == "user" else "systemctl"
    leftover = (f"{transient} one-off systemd-run commands also failed." if failed else
                f"No installed unit failed. {transient} one-off systemd-run commands did; inspect {manager} --failed, "
                f"then clear them with {'sudo ' if scope == 'system' else ''}{manager} reset-failed.")
    if failed:
        return "failed", f"{failed} failed units; inspect {manager} --failed locally." + (
            " " + leftover if transient else "")
    return ("deferred", leftover) if transient else ("available", "No failed units.")


def _sync_age() -> str:
    """Describe when pacman last received changed repository metadata."""
    try:
        # Pacman copies the server's modification time, so only ctime is local.
        changed = max(path.lstat().st_ctime for path in SYNC_DATABASES.glob("*.db"))
    except (OSError, ValueError):
        return ""
    days = int((time.time() - changed) // 86400)
    return "" if days < 0 else ", last changed today" if days == 0 else f", last changed {days} days ago"


def collect_package_config_health(probe, uid: int) -> list[tuple[str, str, str]]:
    """Count pending pacman configuration backups without publishing paths."""
    from common.cachyos_cleanup import PACMAN_CONF_BACKUP, split_package_configs

    status, output = probe(["/usr/bin/pacdiff", "--output", "--pacmandb", "--nocolor"], uid)
    if status == "missing":
        return [("health.package-configs", "deferred",
                 "Pending package configuration not checked; install pacman-contrib for pacdiff.")]
    # The probe merges diagnostics, so any other line makes the scan incomplete.
    if status != "ok" or any(line and not line.startswith("/") for line in output.splitlines()):
        return [("health.package-configs", "deferred",
                 "Pending package configuration not checked; inspect with sudo pacdiff --output.")]
    review, mirrorlists = split_package_configs(output)
    if review:
        return [("health.package-configs", "deferred",
                 f"{len(review)} package configuration files need review; inspect with sudo pacdiff --output."
                 + (" Merge pacman.conf changes by hand to keep your CachyOS repositories."
                    if PACMAN_CONF_BACKUP in review else ""))]
    return [("health.package-configs", "available", "No package configuration files need review."
             + (f" {mirrorlists} mirror list copies need no merge." if mirrorlists else ""))]


def _weekly_cleanup_unit(uid: int) -> str | None:
    try:
        account = pwd.getpwuid(uid).pw_name
    except KeyError:
        return None
    return f"basaltwater-cachyos-cleanup@{account}" if validate_username(account) else None


def weekly_cleanup_enabled(probe, uid: int) -> bool:
    """Return whether this account opted in to the root-owned weekly cleanup."""
    unit = _weekly_cleanup_unit(uid)
    if unit is None or not (WEEKLY_CLEANUP / ".managed").is_file():
        return False
    timer = _unit_properties(probe, uid, unit + ".timer", ("UnitFileState",))
    return timer == {"UnitFileState": "enabled"}


def weekly_cleanup_installer(source: Path) -> list[str] | None:
    """Return the command that updates the installed copy, or None if it matches."""
    pairs = [(path, source / path.relative_to(WEEKLY_CLEANUP)) for path in WEEKLY_CLEANUP.glob("**/*.py")]
    pairs += [(SYSTEM_UNITS / name, source / WEEKLY_CLEANUP_SOURCE / name) for name in (
        "basaltwater-cachyos-cleanup@.service", "basaltwater-cachyos-cleanup@.timer")]
    try:
        if all(read_regular_file(str(installed), max_bytes=1024 * 1024)
               == read_regular_file(str(current), max_bytes=1024 * 1024) for installed, current in pairs):
            return None
    except (OSError, ValueError):
        pass  # A removed or unreadable file also needs a new copy.
    command = ["sudo", "/usr/bin/bash", str(source / WEEKLY_CLEANUP_SOURCE / "install.sh")]
    # Keep the retention policy chosen when this copy was installed.
    return [*command, "--compact-packages"] if (WEEKLY_CLEANUP / ".compact-packages").is_file() else command


def collect_weekly_cleanup_health(probe, uid: int) -> list[tuple[str, str, str]]:
    """Observe the optional root-owned weekly cleanup when it is installed."""
    name = "maintenance.weekly-cleanup"
    if not (WEEKLY_CLEANUP / ".managed").is_file():
        return []
    unit = _weekly_cleanup_unit(uid)
    if unit is None:
        return [(name, "deferred", "Weekly cleanup timer could not be matched to this account.")]
    service = _unit_properties(probe, uid, unit + ".service", ("ActiveState", "Result"))
    timer = _unit_properties(probe, uid, unit + ".timer", ("ActiveState", "UnitFileState"))
    if service is None or timer is None:
        return [(name, "deferred", "Weekly cleanup is installed, but its timer could not be inspected.")]
    if service["ActiveState"] == "failed" or service["Result"] != "success":
        return [(name, "failed", "The last weekly cleanup failed; inspect the basaltwater-cachyos-cleanup "
                 "service with sudo journalctl.")]
    if timer["ActiveState"] != "active" or timer["UnitFileState"] != "enabled":
        return [(name, "deferred", "Weekly cleanup is installed, but its timer is not active and enabled for this account.")]
    command = weekly_cleanup_installer(Path(__file__).resolve().parent.parent)
    if command is not None:
        # Name the installer relative to the source so reports stay free of paths.
        arguments = " ".join([str(WEEKLY_CLEANUP_SOURCE / "install.sh"), *command[3:]])
        return [(name, "deferred", "Weekly cleanup differs from this Basaltwater source. Setup and refresh update it; "
                 f"or from the source directory, run sudo /usr/bin/bash {arguments}")]
    return [(name, "available", "Weekly cleanup timer is active and matches this Basaltwater source.")]


def collect_host_health(probe, uid: int, *, home: Path | None = None) -> list[tuple[str, str, str]]:
    from common.cachyos_reboot import collect_reboot_notice

    observations = []

    def add(name, state, reason):
        observations.append((name, state, reason))

    for scope, options in (("system", []), ("user", ["--user"])):
        status, output = probe(["/usr/bin/systemctl", *options, "--failed", "--no-legend", "--no-pager"], uid)
        state, reason = _failed_units(output, scope) if status == "ok" else (
            "deferred", "Could not inspect failed units.")
        add(f"health.{scope}-units", state, reason)
    status, output = probe([
        "/usr/bin/systemctl", "show", "cachyos-rate-mirrors.service",
        "--property=LoadState", "--property=ActiveState", "--property=Result",
    ], uid)
    values = dict(line.split("=", 1) for line in output.splitlines() if "=" in line)
    known = (status == "ok" and len(output.splitlines()) == 3
             and set(values) == {"LoadState", "ActiveState", "Result"}
             and values["LoadState"] == "loaded")
    failed = known and (values["ActiveState"] == "failed" or values["Result"] in {
        "core-dump", "signal", "exit-code", "timeout", "start-limit-hit", "watchdog", "resources",
    })
    idle = known and values["ActiveState"] == "inactive" and values["Result"] == "success"
    add("health.mirrors", "failed" if failed else "available" if idle else "deferred",
        "CachyOS mirror refresh failed; inspect journalctl -u cachyos-rate-mirrors.service locally. "
        "Check DNS/connectivity, then retry through CachyOS maintenance; setup does not repair mirrors."
        if failed else "Mirror refresh service has no recorded failure; mirror freshness and connectivity are not verified."
        if idle else "Mirror refresh service absent, running, overridden, or unverified; inspect systemctl locally.")
    # -Qu uses existing sync metadata. Never synchronize pacman's real database
    # or invoke checkupdates (which creates a temporary database) in a doctor.
    status, output = probe(["/usr/bin/pacman", "-Qu"], uid)
    count = len(output.strip().splitlines()) if output.strip() else 0
    add("health.updates", "deferred",
        (f"{count} repository updates in local sync metadata{_sync_age()}. Use the normal full CachyOS update "
        "workflow. Metadata may be stale; AUR updates are not checked."
        if status == "ok" else "Update freshness unknown; check through the normal CachyOS update workflow.")
        + " For Shelly AUR updates, run shelly list-updates aur; cachy-update may skip these checks.")
    capacity_paths = [("health.capacity", "/", "Root")]
    if home is not None:
        capacity_paths.append(("health.home-capacity", str(home), "Home"))
    for name, path, label in capacity_paths:
        try:
            validate_filesystem_path(path)
            capacity = shutil.disk_usage(path)
            free = capacity.free // (1024 ** 3)
            add(name, "failed" if capacity.free < 5 * 1024 ** 3 else "available",
                f"{label} filesystem has {free} GiB free.")
        except (OSError, ValueError):
            add(name, "deferred", f"{label} filesystem capacity unavailable.")
    add("health.firmware", "available" if Path("/sys/firmware/efi").is_dir() else "deferred",
        "Booted in UEFI mode; Secure Boot state is not verified." if Path("/sys/firmware/efi").is_dir()
        else "Legacy BIOS boot; Secure Boot is unavailable. This is not a boot failure.")
    notice = collect_reboot_notice()
    add("health.kernel", "available" if notice.modules_present else "deferred",
        "Running kernel module tree present." if notice.modules_present
        else "Running kernel module tree absent or unverified. Check for a kernel update.")
    add("health.restart", "deferred" if notice.reasons or notice.unknown else "available", notice.summary())
    status, output = probe(["/usr/bin/findmnt", "-n", "-o", "SOURCE", "/"], uid)
    # Never publish device or mount paths. Only a direct block-device root can
    # establish the absence of a dm-crypt layer; other layouts remain unknown.
    direct = status == "ok" and re.fullmatch(r"/dev/(?:nvme\d+n\d+p\d+|sd[a-z]+\d+)\s*", output)
    add("health.encryption", "deferred", "Root is on a direct block partition without a dm-crypt layer."
        if direct else "Root encryption not established by this observation.")
    return observations


def _saved_remote_allows(content: str, chain: str, port: int) -> tuple[bool, bool]:
    """Classify saved broad input allows; only unconditional denies cover them."""
    targets = {(protocol, number) for protocol, numbers in (
        ("tcp", {22, 2222, 3773, port, 3389, 47984, 47989, 47990, 48010}),
        ("udp", {3773, 3389, 47998, 47999, 48000}),
    ) for number in numbers}
    denied = set()
    broad = guarded = False
    for line in content.splitlines():
        if not line.startswith("-A " + chain + " "):
            continue
        try:
            tokens = shlex.split(line)
        except ValueError:
            broad = True  # Cannot establish coverage of malformed input rules.
            continue
        if len(tokens) % 2 or "!" in tokens:
            broad = True  # Negation/unsupported syntax needs local review.
            continue
        pairs = list(zip(tokens[::2], tokens[1::2]))
        values = dict(pairs)
        if values.get("-s", "") not in ("", "0.0.0.0/0", "::/0"):
            continue
        protocol = values.get("-p", "all")
        matching = {item for item in targets if protocol in (item[0], "all")}
        ports = values.get("--dport", values.get("--dports"))
        if ports is not None:
            ranges = []
            for part in ports.split(","):
                if not re.fullmatch(r"[0-9]{1,5}(?::[0-9]{1,5})?", part):
                    break
                low, _, high = part.partition(":")
                bounds = (int(low), int(high or low))
                if not 1 <= bounds[0] <= bounds[1] <= 65535:
                    break
                ranges.append(bounds)
            else:
                matching = {item for item in matching if any(low <= item[1] <= high for low, high in ranges)}
            if len(ranges) != len(ports.split(",")):
                broad = True
                continue
        action = values.get("-j")
        if action == "ACCEPT" and matching:
            broad |= bool(matching - denied)
            guarded |= bool(matching & denied)
        elif action in {"DROP", "REJECT"} and all(
            key in {"-A", "-p", "--dport", "--dports", "-s", "-j", "-m", "--comment"}
            and (key != "-m" or value in {"multiport", "comment"}) for key, value in pairs
        ):
            # Destination, interface, state, or other conditions cannot prove
            # that a deny covers every packet matched by a later broad allow.
            denied.update(matching)
    return broad, guarded


def _listener_ports(output: str) -> tuple[set[int], bool]:
    """Keep positive observations even if other ss rows are incomplete."""
    ports = set()
    complete = True
    for line in output.splitlines():
        fields = line.split()
        if not fields:
            continue
        if len(fields) < 5 or fields[0] != "LISTEN":
            complete = False
            continue
        host, _, number = fields[3].rpartition(":")
        if not re.fullmatch(r"[0-9]{1,5}", number):
            complete = False
            continue
        try:
            port = validate_network_port(int(number))
            if host.startswith("[") and host.endswith("]"):
                host = host[1:-1]
            host = host.partition("%")[0]
            if host != "*":
                address = ipaddress.ip_address(validate_network_ip(host))
                if isinstance(address, ipaddress.IPv6Address) and address.ipv4_mapped:
                    address = address.ipv4_mapped
                if address.is_loopback:
                    continue
            ports.add(port)
        except ValueError:
            complete = False
    return ports, complete


def collect_network_health(probe, uid: int, port: int = 3773) -> list[tuple[str, str, str]]:
    status, output = probe(["/usr/bin/ss", "-H", "-lnt"], uid)
    listeners, complete = _listener_ports(output) if status == "ok" else (set(), False)
    results = []
    for name, ports in (("t3", {port}), ("sunshine", {47984, 47989, 47990, 48010}),
                        ("ssh", {22}), ("ssh-bootstrap", {2222})):
        exposed = bool(ports & listeners)
        results.append((f"network.{name}", "deferred" if not complete or exposed else "available",
                        "Non-loopback TCP listener observed; review trusted sources with sudo ufw status verbose. "
                        "Binding does not establish remote reachability or authentication."
                        if exposed else "No non-loopback listener observed on the checked ports."
                        if complete else "Listener state unavailable or incomplete."))
    broad = guarded = False
    readable = True
    for path in UFW_RULE_FILES:
        try:
            content = read_regular_file(str(path), max_bytes=1024 * 1024).decode("utf-8")
        except (OSError, ValueError):
            readable = False
            continue
        # Bound individual tokens before passing saved rules to shlex.
        if any(len(line) > 8192 for line in content.splitlines()):
            readable = False
            continue
        unguarded, covered = _saved_remote_allows(
            content, "ufw6-user-input" if path.name == "user6.rules" else "ufw-user-input", port,
        )
        broad |= unguarded
        guarded |= covered
    results.append(("network.firewall", "deferred",
                    "Unrestricted or unparsed saved UFW input rules may permit remote-access ports without covering earlier denies. "
                    "Verify effective rules with sudo ufw status verbose."
                    if broad else "Broad saved remote-access allows follow covering deny rules in the user input chains; "
                    "effective firewall policy still requires privileged verification."
                    if guarded and readable else "Saved UFW rules inspected; effective firewall policy requires privileged verification."
                    if readable else "Saved firewall rules unreadable; effective firewall policy is unknown."))
    return results


def source_metadata(probe, uid: int) -> dict[str, str | None]:
    root = Path(__file__).resolve().parent.parent
    status, value = probe(["/usr/bin/git", "-C", str(root), "rev-parse", "HEAD"], uid)
    commit = value.strip() if status == "ok" and re.fullmatch(r"[0-9a-f]{40,64}\s*", value) else None
    channel = None
    try:
        value = json.loads((root / ".basaltwater/channel.json").read_text()).get("channel")
        if isinstance(value, str) and re.fullmatch(r"[A-Za-z0-9._/+\-]{1,128}", value):
            channel = value
    except (OSError, ValueError, AttributeError):
        pass
    return {"commit": commit, "channel": channel}
