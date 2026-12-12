#!/usr/bin/env python3
"""Serve the authenticated Basaltwater web panel behind Nginx."""

from __future__ import annotations

import argparse
import html
import hashlib
import http.client
import ipaddress
import json
import os
import pwd
import re
import secrets
import shutil
import socket
import struct
import socketserver
import subprocess
import sys
import threading
import time
import urllib.parse
from http import HTTPStatus
from http.server import BaseHTTPRequestHandler, HTTPServer
from typing import Any


SOURCE_ROOT = os.path.dirname(
    os.path.dirname(os.path.dirname(os.path.realpath(__file__)))
)
if SOURCE_ROOT not in sys.path:
    sys.path.insert(0, SOURCE_ROOT)

from common.service_tools.web_panel_diagnostics import (
    SYSTEM_UNITS,
    _bounded_command,
    parse_query as parse_diagnostic_query,
    render_diagnostics,
)
from common.service_tools.web_panel_jobs import parse_job_query, render_jobs
from lib.notification_trust import CA_SUFFIX
from common.service_tools.web_panel_storage_usage import parse_storage_query, parse_storage_scan, render_storage_usage
from common.service_tools import web_panel_storage_cleanup as storage_cleanup
from common.service_tools.web_panel_shares_data import parse_shares_data_query, render_shares_data
from common.service_tools.web_panel_data_actions import (
    PanelData, VERIFY_ACTION, findings_url, render_review as render_data_review, render_failed_review as render_data_inputs,
    render_saved_review as render_saved_data_review, unavailable_reason as data_unavailable,
)
from common.service_tools.web_panel_data_compare import render_comparison, serve_media
from common.service_tools.web_panel_samba import (PanelSamba, PASSWORD_ACTIONS, render_review as render_samba_review,
                                                render_saved_review as render_saved_samba_review, unavailable_reason as samba_unavailable)
from common.service_tools.web_panel_share_actions import (
    PanelShares, render_review as render_share_review, render_saved_review as render_saved_share_review,
    unavailable_reason as shares_unavailable,
)
from common.service_tools import web_panel_routine_actions as routine_actions
from common.service_tools import web_panel_headscale
from common.service_tools import web_panel_status as status_model
from common.service_tools import web_panel_refresh as refresh_ui
from common.service_tools.web_panel_notification_details import render_security_findings
from lib.data_client import RecoveryRequestUnconfirmed
from lib.data_preview import COMPARE_ACTION, MEDIA_PATH, valid_comparison_fields
from lib.storage_diagnostics import StorageDiagnostics
from common.service_tools.web_panel_github_runner import parse_runner_query, render_runner_page
from common.service_tools.web_panel_features import AGENT_TOOLS, PanelFeatures, discover_features, unit_installed
from common.service_tools.web_panel_ca_ui import PRESET_BUTTONS, SCRIPT_CSP as CA_SCRIPT_CSP, STYLE as CA_STYLE
from common.service_tools.web_panel_ca_install import _certificate_scripts, certificate_ip_url
from lib.github_runner_registration import (
    ENDPOINT as RUNNER_REGISTRATION_ENDPOINT, MAX_REQUEST_BYTES as RUNNER_REQUEST_LIMIT,
    registration_error_message, submit_registration,
)
from lib.validation import validate_network_ip, validate_runner_registration_token
from common.service_tools.web_panel_host import (
    FILESYSTEM_STYLE, collect_filesystems, collect_pressure, render_filesystems,
)
from common.service_tools.web_panel_proxmox import STYLE as PROXMOX_STYLE, SCRIPT_CSP as PROXMOX_SCRIPT_CSP, render_proxmox
from common.service_tools.web_panel_proxmox_views import ProxmoxQuery, parse_proxmox_query
from lib.proxmox_panel import load_snapshot as load_proxmox_snapshot
from common.service_tools.web_panel_agents import AgentDiagnostics, parse_agent_query, render_agent_activity, render_agents
from common.service_tools import web_panel_t3 as t3_panel
from common.service_tools.device_pairing_service import PairingError
from common.service_tools.web_panel_templates import (
    BRAND_NETWORK, INSPECTION_STYLE, NavigationItem, inspection_header, panel_navigation, render_document,
    render_favicon, render_heading, render_icon,
)
from common.service_tools.web_panel_admin import PanelAdmin, parse_admin_query, render_admin
from common.service_tools.web_panel_agent_tools import FORM_FIELDS, parse_tools_query, prepare_tool, render_tools, tool_link
from lib.agent_tasks import AgentTasks
from lib.agent_task_followups import ServiceApprovalPending, ServiceApprovalUnavailable
from lib.agent_task_api import worker_status
from lib.agent_git_settings import AgentGitSettings, GitSettingsError
from lib.agent_github import GitHubRepositoryLookupError
from common.service_tools.web_panel_credentials import (
    GITHUB_CANCEL_ACTION, GITHUB_CHECK_ACTION, GITHUB_LOGIN_ACTION, GITHUB_LOGIN_STATUS, GITHUB_REPOSITORIES,
    parse_credentials_query, render_credentials, render_github_login,
)
from common.service_tools.web_panel_publishing import (
    ACCOUNT_STATUS_PATH as PUBLISHING_ACCOUNT_STATUS_PATH,
    BUILD_STATUS_PATH as PUBLISHING_BUILD_STATUS_PATH,
    FIELDS as PUBLISHING_FIELDS,
    IMPORT_PATH as PUBLISHING_IMPORT_PATH,
    STEAM_API_ACTIONS,
    STEAM_LOOKUPS,
    WORKFLOW_STATUS_PATH as PUBLISHING_WORKFLOW_STATUS_PATH,
    publishing_save_feedback,
    publishing_action,
    render_build_jobs,
    render_publishing,
    render_publishing_account_status,
)
from common.service_tools import web_panel_publishing_import as publishing_import
from common.service_tools import web_panel_publishing_releases as publishing_releases
from common.service_tools import web_panel_publishing_rollouts as publishing_rollouts
from common.service_tools import web_panel_publishing_github as publishing_github
from common.service_tools import web_panel_publishing_workflow as publishing_workflow
from common.service_tools import web_panel_publishing_navigation as publishing_navigation
from lib.publishing import MAX_STEAM_DEPOTS, Publishing
from lib.publishing_rollouts import MAX_ITCH_CHANNELS, RolloutError, github_group, rollout_details
from lib.publishing_auth import PublishingAuth
from lib.publishing_build_status import PublishingBuildStatus
from lib.publishing_preparation import ReleaseTrackChanged
from lib.publishing_steam import BetaReviewExpired
from lib.publishing_store import PublishingBusy, identifier
from common.service_tools.web_panel_maintenance import (
    inbox_action, maintenance_action, render_inbox, render_maintenance,
)
from lib.agent_inbox import mailbox_name
from lib.local_http import read_loopback_json
from common.web_panel_events import (
    WEB_PANEL_AUDIT_SNAPSHOT,
    WEB_PANEL_INGEST_TOKEN,
    WEB_PANEL_NOTIFICATION_ENDPOINT,
    WEB_PANEL_NOTIFICATION_LOG,
    append_notification_event,
    load_audit_snapshot,
    load_ingest_token,
    load_notification_events,
    unresolved_notification_alerts,
    validate_notification_payload,
)


_MAX_CONFIG_BYTES = 256 * 1024
_MAX_REQUEST_BYTES = 16 * 1024
_MAX_INGEST_REQUEST_BYTES = 64 * 1024
_MAX_SERVICE_PROBE_BYTES = 8 * 1024
_SERVICE_PROBE_TIMEOUT_SECONDS = 1
_SYSTEM_OVERVIEW_CACHE_SECONDS = 30
_INTERNAL_WEB_URL_FILE = "/etc/basaltwater/internal-web/base-url"


def _reject_json_constant(value: str) -> None:
    raise ValueError(f"Invalid JSON number: {value}")


def _load_manifest(path: str) -> dict[str, Any]:
    if os.path.islink(path) or not os.path.isfile(path):
        raise RuntimeError(f"Web panel manifest must be a regular file: {path}")
    if os.path.getsize(path) > _MAX_CONFIG_BYTES:
        raise RuntimeError("Web panel manifest exceeds the size limit")
    with open(path, encoding="utf-8") as file_obj:
        value = json.load(file_obj)
    if not isinstance(value, dict) or value.get("version") != 1:
        raise RuntimeError("Invalid web panel manifest")
    for name in ("host", "system_type", "username"):
        if not isinstance(value.get(name), str) or not value[name]:
            raise RuntimeError(f"Web panel manifest has no valid {name}")
    for name in ("services", "access"):
        if not isinstance(value.get(name), list):
            raise RuntimeError(f"Web panel manifest has no valid {name}")
    if not isinstance(value.get("features"), dict):
        raise RuntimeError("Web panel manifest has no valid features")
    for name in (
        "notification_ingest",
        "git",
        "t3code",
        "t3_update",  # Saved manifests before the native-updater handoff.
    ):
        if not isinstance(value["features"].get(name, False), bool):
            raise RuntimeError("Web panel manifest has invalid feature settings")
    agent_tools = value["features"].get("agent_tools", [])
    if not isinstance(agent_tools, list) or any(
        not isinstance(tool, str) or tool not in AGENT_TOOLS for tool in agent_tools
    ):
        raise RuntimeError("Web panel manifest has invalid agent selection")
    panel_url = value.get("panel_url")
    if panel_url is not None:
        safe_panel_url = _safe_url(panel_url)
        if not safe_panel_url:
            raise RuntimeError("Web panel manifest has an invalid panel_url")
        parsed_panel_url = urllib.parse.urlsplit(safe_panel_url)
        if (
            parsed_panel_url.path != "/"
            or parsed_panel_url.query
            or parsed_panel_url.fragment
        ):
            raise RuntimeError("Web panel manifest has an invalid panel_url")
    return value


def _safe_url(value: object) -> str | None:
    if not isinstance(value, str) or len(value) > 2048:
        return None
    try:
        parsed = urllib.parse.urlsplit(value)
        port = parsed.port
    except ValueError:
        return None
    if (
        parsed.scheme not in {"http", "https"}
        or not parsed.hostname
        or parsed.username
        or parsed.password
        or (port is not None and not 1 <= port <= 65535)
    ):
        return None
    return value


def _run_json(command: list[str]) -> dict[str, Any]:
    output, issue = _bounded_command(command, timeout=10, max_bytes=_MAX_CONFIG_BYTES)
    if issue:
        return {}
    try:
        value = json.loads(output)
    except (TypeError, ValueError, RecursionError):
        return {}
    return value if isinstance(value, dict) else {}


class _DiscoveredServices(list[dict[str, str]]):
    incomplete = False


def _internal_web_landing_service(
    utility: str,
    *,
    url_file: str = _INTERNAL_WEB_URL_FILE,
) -> dict[str, str] | None:
    """Return the shared web-hosting landing page when it is installed."""

    if not utility or os.path.islink(url_file) or not os.path.isfile(url_file):
        return None
    try:
        if os.path.getsize(url_file) > 2048:
            return None
        with open(url_file, encoding="utf-8") as file_obj:
            value = file_obj.read().strip().rstrip("/") + "/"
    except OSError:
        return None
    url = _safe_url(value)
    if not url:
        return None
    parsed = urllib.parse.urlsplit(url)
    if (
        parsed.scheme != "https"
        or parsed.path != "/"
        or parsed.query
        or parsed.fragment
    ):
        return None
    return {
        "label": "Web hosting",
        "url": url,
        "description": "Published sites, previews, and certificate trust",
    }


def discover_basaltwater_web_services(*, forwards_only: bool = False) -> list[dict[str, str]]:
    """Return live routes owned by the web panel service user."""

    utility = shutil.which("basaltwater-web")
    if not utility:
        return []
    services = _DiscoveredServices()
    collections = (
        ([utility, "forward", "list", "--json"], "forwards", "name", "HTTPS service"),
        ([utility, "site", "list", "--json"], "sites", "site", "Published site"),
    )
    if forwards_only:
        collections = collections[:1]
    else:
        landing = _internal_web_landing_service(utility)
        if landing:
            services.append(landing)
    for command, collection, name_field, label_prefix in collections:
        payload = _run_json(command)
        records = payload.get(collection)
        if not isinstance(records, list):
            services.incomplete = True
            continue
        for record in records:
            if not isinstance(record, dict):
                continue
            url = _safe_url(record.get("url"))
            name = record.get(name_field, record.get("name"))
            if url and isinstance(name, str) and name:
                readiness = record.get("ready")
                if readiness is True:
                    description = "live"
                elif readiness is False:
                    description = "not responding"
                else:
                    description = "Readiness not reported"
                service = {"label": f"{label_prefix}: {name}", "url": url, "description": description}
                if collection == "forwards":
                    if name == "t3code":
                        service["application"] = "t3code"
                    if record.get("host_only") is True:
                        service["access_scope"] = "host"
                    host, port = record.get("target_host"), record.get("target_port")
                    try:
                        address = ipaddress.ip_address(validate_network_ip(host)) if isinstance(host, str) else None
                    except ValueError:
                        address = None
                    if address is not None and address.is_loopback and type(port) is int and 1 <= port <= 65535:
                        authority = f"[{address}]" if address.version == 6 else str(address)
                        service["upstream"] = f"http://{authority}:{port}"
                        project, unit = record.get("project_name"), record.get("unit")
                        if isinstance(project, str) and project and isinstance(unit, str) and unit:
                            service.update(project=project, unit=unit)
                else:
                    service["published_site"] = name
                services.append(service)
    return services


def discover_certificate_trust(
    manifest: dict[str, Any] | None = None,
) -> dict[str, str | bool] | None:
    """Verify live TLS and return safe trust metadata for this host."""

    host_command = "basaltwater-web ca"
    if manifest is not None and manifest.get("system_type") == "server_proxmox":
        from common.godot_web_steps import GODOT_WEB_CA_DOWNLOAD
        from lib.validation import validate_filesystem_path

        host_command = f"sha256sum {GODOT_WEB_CA_DOWNLOAD}"
        host_hint = {"host_command": host_command}
        metadata = manifest.get("certificate_trust")
        if not isinstance(metadata, dict):
            return None
        certificate = metadata.get("certificate")
        base_url = _safe_url(manifest.get("panel_url"))
        if (not isinstance(certificate, str) or not os.path.isabs(certificate)
                or type(metadata.get("local_ca")) is not bool
                or not base_url or urllib.parse.urlsplit(base_url).scheme != "https"):
            return {"status": "unknown", **host_hint}
        try:
            validate_filesystem_path(certificate)
        except ValueError:
            return {"status": "unknown", **host_hint}
        # The socket timeout alone cannot bound DNS resolution. Collect in a
        # separate process so _run_json's deadline covers the entire probe.
        policy = {
            "certificate": certificate,
            "ca_certificate": GODOT_WEB_CA_DOWNLOAD if metadata["local_ca"] else None,
            "base_url": base_url.rstrip("/"),
        }
        payload = _run_json([
            sys.executable,
            os.path.join(SOURCE_ROOT, "common", "service_tools", "web_panel_tls.py"),
            json.dumps(policy),
        ])
    else:
        utility = shutil.which("basaltwater-web")
        if not utility:
            return None
        payload = _run_json([utility, "ca", "--json"])
    host_hint = {"host_command": host_command} if host_command != "basaltwater-web ca" else {}
    if payload.get("publicly_trusted") is True:
        return {"publicly_trusted": True}
    if payload.get("status") == "unknown":
        trust: dict[str, str | bool] = {"status": "unknown", **host_hint}
        reason = payload.get("reason")
        if isinstance(reason, str) and reason.strip():
            trust["reason"] = " ".join(reason[:512].split())
        return trust
    url = _safe_url(payload.get("url"))
    fingerprint = payload.get("sha256")
    parsed = urllib.parse.urlsplit(url) if url else None
    if (
        not url
        or parsed is None
        or parsed.scheme != "https"
        or parsed.path != "/basaltwater-ca.crt"
        or parsed.query
        or parsed.fragment
        or not isinstance(fingerprint, str)
        or len(fingerprint) != 64
        or any(character not in "0123456789abcdefABCDEF" for character in fingerprint)
    ):
        return {"status": "unknown", **host_hint}
    return {
        "publicly_trusted": False,
        "url": url,
        "sha256": fingerprint.lower(),
        **host_hint,
    }


def _read_proc_values(path: str) -> dict[str, int]:
    values: dict[str, int] = {}
    try:
        with open(path, encoding="utf-8") as file_obj:
            for line in file_obj:
                name, separator, raw_value = line.partition(":")
                if not separator:
                    continue
                fields = raw_value.split()
                if fields and fields[0].isdigit():
                    values[name] = int(fields[0]) * 1024
    except OSError:
        return {}
    return values


def _format_bytes(value: int) -> str:
    size = float(max(0, value))
    for suffix in ("B", "KiB", "MiB", "GiB", "TiB"):
        if size < 1024 or suffix == "TiB":
            precision = 0 if suffix in {"B", "KiB", "MiB"} else 1
            return f"{size:.{precision}f} {suffix}"
        size /= 1024
    return "0 B"


def _format_uptime(seconds: float) -> str:
    total_minutes = max(0, int(seconds // 60))
    days, remaining_minutes = divmod(total_minutes, 24 * 60)
    hours, minutes = divmod(remaining_minutes, 60)
    if days:
        return f"{days}d {hours}h"
    if hours:
        return f"{hours}h {minutes}m"
    return f"{minutes}m"


def _timer_properties(unit: str) -> dict[str, str]:
    try:
        result = subprocess.run(
            [
                "systemctl",
                "show",
                unit,
                "--property=LoadState",
                "--property=ActiveState",
                "--property=NextElapseUSecRealtime",
            ],
            check=False,
            capture_output=True,
            text=True,
            timeout=5,
        )
    except (OSError, subprocess.TimeoutExpired):
        return {}
    if result.returncode != 0:
        return {}
    properties: dict[str, str] = {}
    for line in (result.stdout or "").splitlines():
        name, separator, value = line.partition("=")
        if separator:
            properties[name] = value
    return properties


def collect_system_overview() -> list[dict[str, str]]:
    """Collect a small, non-sensitive live host report for the dashboard."""

    try:
        with open("/proc/uptime", encoding="utf-8") as file_obj:
            uptime = _format_uptime(float(file_obj.read(128).split()[0]))
    except (OSError, ValueError, IndexError):
        uptime = "Unavailable"

    memory = _read_proc_values("/proc/meminfo")
    memory_total = memory.get("MemTotal", 0)
    memory_available = memory.get("MemAvailable", 0)
    if memory_total and "MemAvailable" in memory:
        memory_used = max(0, memory_total - memory_available)
        memory_percent = round(memory_used * 100 / memory_total)
        memory_value = f"{memory_percent}% used"
        memory_description = (
            f"{_format_bytes(memory_available)} available of "
            f"{_format_bytes(memory_total)}"
        )
    else:
        memory_value = "Unavailable"
        memory_description = "Memory information could not be read"

    swap_total = memory.get("SwapTotal")
    swap_free = memory.get("SwapFree")
    if swap_total is None or swap_free is None:
        swap_value = "Unavailable"
        swap_description = "Swap information could not be read"
    elif swap_total == 0:
        swap_value = "Not configured"
        swap_description = "No swap space on this host"
    else:
        swap_used = max(0, swap_total - swap_free)
        swap_value = f"{round(swap_used * 100 / swap_total)}% used"
        swap_description = f"{_format_bytes(swap_used)} of {_format_bytes(swap_total)}"

    cpu_count = os.cpu_count()
    try:
        load = os.getloadavg()
        load_value = f"{load[0]:.2f}"
        load_description = f"5m {load[1]:.2f} · 15m {load[2]:.2f}"
        load_status = "warning" if cpu_count and load[0] > cpu_count else ""
    except OSError:
        load_value = "Unavailable"
        load_description = "Load information could not be read"
        load_status = "unavailable"
    load_description += f" · {cpu_count} logical CPUs" if cpu_count else " · CPU count unavailable"

    try:
        disk = shutil.disk_usage("/")
        disk_percent = round(disk.used * 100 / disk.total) if disk.total else 0
        disk_value = f"{disk_percent}% used"
        disk_description = (
            f"{_format_bytes(disk.free)} free of {_format_bytes(disk.total)}"
        )
    except OSError:
        disk_value = "Unavailable"
        disk_description = "Root filesystem usage could not be read"

    try:
        filesystem = os.statvfs("/")
        if filesystem.f_files:
            inode_used = max(0, filesystem.f_files - filesystem.f_ffree)
            inode_value = f"{round(inode_used * 100 / filesystem.f_files)}% used"
            inode_description = f"{filesystem.f_ffree:,} free of {filesystem.f_files:,}"
        else:
            inode_value = "Not reported"
            inode_description = "This filesystem does not report a fixed inode count"
    except OSError:
        inode_value = "Unavailable"
        inode_description = "Root filesystem inode count could not be read"

    try:
        kernel = os.uname()
        kernel_value = kernel.release
        kernel_description = kernel.machine
    except OSError:
        kernel_value = "Unavailable"
        kernel_description = "Kernel information could not be read"

    timer = _timer_properties("auto-update-apt.timer")
    if timer.get("LoadState") == "loaded" and timer.get("ActiveState") == "active":
        next_run = timer.get("NextElapseUSecRealtime")
        update_description = (
            f"Automatic package updates; next run {next_run}"
            if next_run and next_run != "n/a"
            else "Automatic package updates are scheduled"
        )
    elif timer.get("LoadState") == "loaded":
        update_description = "Automatic package update timer needs attention"
    else:
        update_description = "Automatic package updates are not configured"
    reboot_required = os.path.exists("/var/run/reboot-required")

    return [
        {"label": "Uptime", "value": uptime, "description": "Since the last boot"},
        {
            "label": "Load average (1m)", "value": load_value,
            "description": load_description, "status": load_status,
        },
        {
            "label": "Memory",
            "value": memory_value,
            "description": memory_description,
        },
        {
            "label": "Swap", "value": swap_value, "description": swap_description,
        },
        {
            "label": "Root disk",
            "value": disk_value,
            "description": disk_description,
        },
        {"label": "Root inodes", "value": inode_value, "description": inode_description},
        {"label": "Kernel", "value": kernel_value, "description": kernel_description},
        {
            "label": "Maintenance",
            "value": "Reboot required" if reboot_required else "No reboot pending",
            "description": update_description,
        },
        *collect_pressure(),
        *collect_filesystems(),
    ]


def collect_service_health(*, user_services: bool) -> list[dict[str, str]]:
    """Read only fixed service properties; never expose commands or journals."""

    records: list[dict[str, str]] = []
    scopes = [([], SYSTEM_UNITS)]
    if user_services:
        scopes.append((["--user"], {"t3code.service": "T3 Code"}))
    for scope, units in scopes:
        unavailable = {
            "label": "User services" if scope else "System services",
            "value": "Unavailable",
            "description": "Service manager could not be read",
        }
        try:
            result = subprocess.run(
                [
                    "systemctl", *scope, "show", *units,
                    "--property=Id,LoadState,ActiveState,SubState", "--no-pager",
                ],
                check=False,
                capture_output=True,
                text=True,
                timeout=2,
            )
        except (OSError, subprocess.TimeoutExpired):
            result = None
        if (
            result is None or not result.stdout.strip()
            or len(result.stdout) > _MAX_CONFIG_BYTES
        ):
            records.append(unavailable)
            continue
        recognized = False
        for block in result.stdout.strip().split("\n\n"):
            properties = dict(
                line.split("=", 1) for line in block.splitlines() if "=" in line
            )
            unit = properties.get("Id", "")
            if unit not in units:
                continue
            recognized = True
            load_state = properties.get("LoadState")
            if load_state == "not-found":
                continue
            active = properties.get("ActiveState", "unknown") if load_state == "loaded" else "Unavailable"
            substate = properties.get("SubState", "unknown")
            records.append({
                "label": units[unit], "value": active,
                "description": f"{unit} · {substate}",
                "unit": unit,
            })
        if not recognized:
            records.append(unavailable)
    return records


def _parse_on_demand_query(raw: str) -> bool:
    """Accept the one explicit action shared by on-demand panel views."""

    if len(raw) > 64:
        raise ValueError("Invalid on-demand query")
    query = urllib.parse.parse_qs(raw, keep_blank_values=True, max_num_fields=1)
    if query not in ({}, {"load": ["1"]}):
        raise ValueError("Invalid on-demand query")
    return bool(query)


def _homebox_probe_port(record: dict[str, Any]) -> int | None:
    """Return a validated local HomeBox probe port from a service record."""

    probe = record.get("probe")
    if not isinstance(probe, dict) or probe.get("kind") != "homebox":
        return None
    port = probe.get("port")
    if isinstance(port, bool) or not isinstance(port, int):
        return None
    return port if 1024 <= port <= 65535 else None


def _probe_homebox(port: int) -> tuple[str, str]:
    """Read the bounded public HomeBox status endpoint over loopback."""

    status = read_loopback_json(
        "127.0.0.1", port, "/api/v1/status",
        timeout=_SERVICE_PROBE_TIMEOUT_SECONDS, max_bytes=_MAX_SERVICE_PROBE_BYTES,
    )
    if not isinstance(status, dict) or status.get("health") is not True:
        return "unavailable", "HomeBox is not responding"
    if status.get("allowRegistration") is True:
        return "attention", "Registration is open"
    if status.get("allowRegistration") is False:
        return "ready", "HomeBox is ready"
    return "unavailable", "HomeBox is not responding"


def _deduplicate_services(
    configured: list[object], dynamic: list[dict[str, str]]
) -> list[dict[str, Any]]:
    services: list[dict[str, Any]] = []
    seen: set[str] = set()
    for record in [*configured, *dynamic]:
        if not isinstance(record, dict):
            continue
        url = _safe_url(record.get("url"))
        label = record.get("label")
        if not url or not isinstance(label, str) or not label:
            continue
        if url in seen:
            existing = next(service for service in services if service["url"] == url)
            if record.get("application") == "t3code":
                existing["application"] = "t3code"
            if record.get("upstream"):
                existing.update({
                    key: record[key] for key in ("upstream", "project", "unit", "description", "access_scope")
                    if key in record
                })
            if record.get("published_site"):
                existing["published_site"] = record["published_site"]
            continue
        description = record.get("description")
        service: dict[str, Any] = {
            "label": label,
            "url": url,
            "description": description if isinstance(description, str) else "",
        }
        if record.get("application") == "t3code":
            service["application"] = "t3code"
        service.update({
            key: record[key] for key in ("upstream", "project", "unit", "published_site", "access_scope")
            if key in record
        })
        if (probe_port := _homebox_probe_port(record)) is not None:
            service["probe"] = {"kind": "homebox", "port": probe_port}
        services.append(service)
        seen.add(url)
    return services


class WebPanelState:
    """In-memory state for bounded maintenance actions."""

    def __init__(
        self,
        manifest: dict[str, Any],
        *,
        audit_snapshot_path: str = WEB_PANEL_AUDIT_SNAPSHOT,
        notification_log_path: str = WEB_PANEL_NOTIFICATION_LOG,
        ingest_token_path: str = WEB_PANEL_INGEST_TOKEN,
        agent_home: str | None = None,
    ) -> None:
        self.manifest = manifest
        self.csrf_token = secrets.token_urlsafe(32)
        self._lock = threading.Lock()
        self._audit_snapshot_path = audit_snapshot_path
        self._notification_log_path = notification_log_path
        self._ingest_token = (
            load_ingest_token(ingest_token_path)
            if self.notification_ingest_enabled()
            else None
        )
        self.status_cache = status_model.StatusCache()
        self.status = status_model.PanelStatus(self)
        # Publishing, its workers and GitHub sign-in must use the same account home.
        home = os.path.realpath(agent_home if agent_home is not None else pwd.getpwuid(os.geteuid()).pw_dir)
        self.publishing = Publishing(home)
        self.publishing_auth = PublishingAuth(self.publishing)
        self.publishing_build_status = PublishingBuildStatus(self.publishing.home)
        self.agent_tasks = AgentTasks(home, background_tick=self.publishing.tick)
        self.t3_pairing = t3_panel.panel_pairing_state(self.agent_tasks.home)
        self.git_settings = AgentGitSettings(self.agent_tasks.home, manifest.get("username", ""))
        self.admin = PanelAdmin(manifest)
        self.data = PanelData()
        self.samba = PanelSamba(self.admin)
        self.share_actions = PanelShares(self.admin)
        self.routines = routine_actions.PanelRoutines(self.admin)
        self.agent_diagnostics = AgentDiagnostics(self.agent_tasks.home, features=self.features)
        self.storage_diagnostics = StorageDiagnostics(self.agent_tasks.home)
        self.storage_cleanup = storage_cleanup.StorageCleanup(self.agent_tasks.home)

    def notification_ingest_enabled(self) -> bool:
        return self.manifest["features"].get("notification_ingest") is True

    def features(self) -> PanelFeatures:
        if self.manifest["system_type"] == "server_proxmox":
            return PanelFeatures(admin_page=False)
        return discover_features(self.agent_tasks.home, admin=bool(self.admin.approval_url),
                                 configured=self.manifest["features"])

    def start_background_workers(self) -> None:
        """Start only the prompt or publishing workers available to this panel."""
        features = self.features()
        if not features.prompts and not features.tools & {"butler", "steamcmd"}:
            return
        scheduler = False
        if features.prompts:
            task_worker = worker_status(self.agent_tasks)
            scheduler = not (task_worker["installed"] or task_worker["running"])
        self.agent_tasks.start(scheduler=scheduler)

    def navigation(self, current: str) -> tuple[NavigationItem, ...]:
        return panel_navigation(current=current, available=self.features().pages)

    def diagnostic_sources(self) -> dict[str, str]:
        from common.service_tools.web_panel_diagnostics import SOURCES

        return {unit: label for unit, label in SOURCES.items()
                if (unit != "t3code.service" or self.features().t3)
                and unit_installed(unit, self.agent_tasks.home, user=unit == "t3code.service")}

    def credential_transport_available(self) -> bool:
        url = _safe_url(self.manifest.get("panel_url"))
        return bool(url and urllib.parse.urlsplit(url).scheme == "https")

    def notification_ingest_url(self) -> str | None:
        """Return the complete administrator-only sender URL, when available."""

        if not self.notification_ingest_enabled() or not self._ingest_token:
            return None
        panel_url = _safe_url(self.manifest.get("panel_url"))
        if not panel_url:
            return None
        parsed = urllib.parse.urlsplit(panel_url)
        if (
            parsed.scheme != "https"
            or parsed.path != "/"
            or parsed.query
            or parsed.fragment
        ):
            return None
        return f"{panel_url.rstrip('/')}{WEB_PANEL_NOTIFICATION_ENDPOINT}#{self._ingest_token}"

    def audit_snapshot(self) -> dict[str, Any]:
        return load_audit_snapshot(self._audit_snapshot_path)

    def notification_events(self) -> list[dict[str, Any]]:
        return list(reversed(load_notification_events(self._notification_log_path)))

    def authorized_for_ingest(self, authorization: str) -> bool:
        prefix = "Bearer "
        if self._ingest_token is None or not authorization.startswith(prefix):
            return False
        supplied = authorization[len(prefix):]
        return bool(supplied) and secrets.compare_digest(supplied, self._ingest_token)

    def accept_notification(self, value: object, source_ip: str) -> bool:
        notification = validate_notification_payload(value)
        with self._lock:
            return append_notification_event(
                notification,
                source_ip,
                path=self._notification_log_path,
            )

    def system_overview(self) -> status_model.Reading:
        """Share host values and observation metadata atomically with clients."""
        return self.status_cache.read("host", _SYSTEM_OVERVIEW_CACHE_SECONDS, collect_system_overview)

    def service_health(self) -> status_model.Reading:
        """Cache process state and its observation metadata, including failures."""

        return self.status_cache.read("services", _SYSTEM_OVERVIEW_CACHE_SECONDS,
                    lambda: collect_service_health(user_services=self.features().t3))

    def proxmox_snapshot(self) -> dict[str, Any]:
        return load_proxmox_snapshot()

    def web_services(self) -> status_model.Reading:
        """Cache discovery and a bounded number of independently cached probes."""
        def collect() -> list[dict[str, Any]]:
            discovered = discover_basaltwater_web_services()
            services = _deduplicate_services(self.manifest.get("services", []), discovered)
            incomplete = bool(getattr(discovered, "incomplete", False))
            if not services and incomplete:
                raise RuntimeError("Service discovery unavailable")
            limited = len(services) > 64 or incomplete
            probes = 0
            for record in services[:64]:
                description = record["description"]
                record.update(id=hashlib.sha256(record["url"].encode()).hexdigest()[:24],
                              status="ready" if description == "live" else "unavailable" if description == "not responding" else "unchecked",
                              status_text="Responding" if description == "live" else "Not responding" if description == "not responding" else "Not checked")
                if (port := _homebox_probe_port(record)) is not None:
                    if probes < 4:
                        probe = self.status_cache.read("homebox-" + str(port), 60, lambda: _probe_homebox(port))
                        record["status"], record["status_text"] = probe.value or ("unavailable", "Probe unavailable")
                        record["probe_observed_at"] = probe.observed_at
                        limited = limited or probe.failed
                    else:
                        record.update(status="unchecked", status_text="Probe limit reached")
                        limited = True
                    probes += 1
                record["limited"] = limited
            return services[:64]
        return self.status_cache.read("web", 60, collect)

    def certificate_trust(self) -> dict[str, str | bool] | None:
        def collect() -> dict[str, str | bool] | None:
            return (discover_certificate_trust(self.manifest) if self.manifest.get("system_type") == "server_proxmox"
                    else discover_certificate_trust())
        return self.status_cache.read("trust", 60, collect).value

_PAGE_STYLE = """
* { box-sizing: border-box; }
body {
  margin: 0;
  background: var(--bg);
  color: var(--text);
  font: 15px/1.5 system-ui, sans-serif;
}
main { max-width: 1560px; margin: 0 auto 0 248px; padding: 24px 28px 48px; }
body { overflow-wrap: anywhere; }
.sidebar {
  position: fixed; inset: 0 auto 0 0; width: 248px; padding: 20px 14px;
  background: var(--panel); border-right: 1px solid var(--divider); overflow-y: auto;
}
.sidebar a { display: flex; align-items: center; gap: 11px; min-height: 44px; padding: 10px 12px;
  margin: 1px 0; color: var(--muted); text-decoration: none; border-radius: 8px; font-size: .86rem; }
.sidebar a svg { flex: none; }
.nav-group { margin: 16px 12px 6px; color: var(--muted); font-size: .69rem; font-weight: 750;
  letter-spacing: .12em; text-transform: uppercase; }
.nav-group:not(:first-child) { padding-top: 16px; border-top: 1px solid var(--divider); }
.sidebar a:hover { background: var(--accent-soft); color: var(--accent); }
a { color: var(--accent); text-underline-offset: .2em; }
a:hover { text-decoration-thickness: 2px; }
a:focus-visible { outline: 3px solid var(--accent); outline-offset: 2px; }
h2, h3, #trust, #dashboard-sections { scroll-margin-top: 18px; }
h2:target, h3:target, #trust:target h2 { color: var(--section-ink); }
.refresh-link { color: var(--accent); display: inline-block; padding: 10px 0; text-underline-offset: 4px; }
header .refresh-link { padding: 10px 14px; margin-top: 18px; min-height: 44px; border: 1px solid var(--accent);
  border-radius: 8px; text-decoration: none; font-size: .83rem; font-weight: 650; }
header .refresh-link:not(.agent-primary) { background: var(--panel); }
header .refresh-link:not(.agent-primary):hover { background: var(--accent-soft); }
.metric-value.active { color: var(--ok); }
.metric-value.failed, .metric-value.unavailable { color: var(--bad); }
.history > summary { margin: 10px 0; }
.diagnostic-filters {
  display: grid; grid-template-columns: repeat(auto-fit, minmax(min(100%, 180px), 1fr));
  gap: 14px; align-items: end; padding: 18px; margin-bottom: 18px;
  background: var(--panel); border: 1px solid var(--divider); border-radius: 12px;
}
.diagnostic-filters label { min-width: 0; font-weight: 650; }
.diagnostic-filters > div { min-width: 0; }
select, .diagnostic-filters input { display: block; width: 100%; min-height: 44px; margin-top: 6px; padding: 8px;
  background: var(--panel); color: var(--text); border: 1px solid var(--line); border-radius: 8px; font: inherit; }
select:focus-visible, input:focus-visible { outline: 3px solid var(--accent); outline-offset: 2px; }
.sidebar a[aria-current="page"] { background: var(--accent-soft); color: var(--accent);
  box-shadow: inset 3px 0 var(--accent); font-weight: 700; }
.metric a { display: inline-block; min-height: 44px; padding-top: 10px; color: var(--accent); font-size: .85rem; }
.job-facts { display: grid; grid-template-columns: repeat(auto-fit, minmax(min(100%, 220px), 1fr)); gap: 16px; }
.job-facts dt { color: var(--muted); font-size: .85rem; }
.job-facts dd { margin: 4px 0 0; }
.job-load { margin-bottom: 14px; }
.badge.success { color: var(--ok); }
header { margin-bottom: 18px; padding: 20px 22px; border: 1px solid var(--divider); border-radius: 12px; }
.dashboard-header { display: flex; align-items: center; justify-content: space-between; gap: 12px 20px; }
.dashboard-header > div { min-width: 0; }
.dashboard-header .meta { margin-top: 12px; }
.dashboard-header .meta div { padding: 0; border-radius: 0; background: none; }
.dashboard-header .meta div + div { border-left: 1px solid var(--line); padding-left: 12px; }
.dashboard-header .refresh-link { margin: 0; flex: none; max-width: 100%; }
.dashboard-header .data-header-links { justify-content: end; gap: 8px; }
.eyebrow {
  margin: 0 0 6px;
  color: var(--accent);
  font-size: .75rem;
  font-weight: 750;
  letter-spacing: .11em;
  text-transform: uppercase;
}
h1 {
  margin: 0;
  font-size: clamp(1.55rem, 3vw, 2rem);
  letter-spacing: -.035em;
  line-height: 1.16;
}
.lede { max-width: 65ch; margin: 6px 0 0; color: var(--muted); font-size: .9rem; }
.meta {
  display: flex;
  flex-wrap: wrap;
  gap: 8px;
  margin: 22px 0 0;
}
.meta div {
  display: flex;
  gap: 7px;
  padding: 7px 10px;
  border-radius: 6px;
  background: var(--bg);
  font-size: .8rem;
}
.meta dt { color: var(--muted); }
.meta dd { margin: 0; font-weight: 650; }
section { margin-top: 20px; }
.section-heading {
  display: flex;
  align-items: center;
  justify-content: space-between;
  gap: 16px;
  margin-bottom: 10px;
}
h2 { margin: 0; font-size: 1.2rem; letter-spacing: -.015em; }
.count { color: var(--muted); font-size: .8rem; }
.catalog-nav { display: flex; flex-wrap: wrap; align-items: center; gap: 4px 18px;
  margin: 14px 0 0; color: var(--muted); font-size: .85rem; }
.catalog-nav a { display: inline-flex; align-items: center; min-height: 44px; color: var(--accent); text-underline-offset: 4px; }
#dashboard-sections { margin: -6px 0 22px; border-bottom: 1px solid var(--divider); }
#dashboard-sections > span { font-size: .72rem; font-weight: 700; text-transform: uppercase; letter-spacing: .06em; }
#dashboard-links { display: flex; flex-wrap: wrap; gap: 0 18px; }
#dashboard-links a { text-decoration: none; font-weight: 600; font-size: .8rem; }
#dashboard-links a:hover { text-decoration: underline; }
#dashboard-sections button { display: none; }
@media (max-width: 700px) {
  #dashboard-sections:has(button[aria-expanded]) > span { display: none; }
  #dashboard-sections button[aria-expanded] { display: flex; justify-content: space-between; gap: 8px;
    width: 100%; background: transparent; color: var(--accent); padding: 10px 0; }
  #dashboard-sections button[aria-expanded]::after { content: "+"; }
  #dashboard-sections button[aria-expanded=true]::after { content: "−"; }
  #dashboard-sections button[aria-expanded=false] + #dashboard-links { display: none; }
  #dashboard-links { width: 100%; display: grid; grid-template-columns: repeat(auto-fit,minmax(min(100%,9rem),1fr)); }
}
.action-list { list-style: none; margin: 0; padding: 0; border: 1px solid var(--line);
  border-radius: 10px; background: var(--panel); }
.action-row { display: grid; grid-template-columns: 34px minmax(0, 1fr) auto;
  align-items: center; gap: 8px 14px; padding: 10px 14px; border-bottom: 1px solid var(--line); }
.action-row:first-child { border-top-left-radius: 9px; border-top-right-radius: 9px; }
.action-row:last-child { border-bottom: 0; border-bottom-left-radius: 9px; border-bottom-right-radius: 9px; }
.action-copy { min-width: 0; }
.action-copy h3 { margin: 0; font-size: .9rem; }
.action-copy p { margin: 3px 0 0; color: var(--muted); font-size: .82rem; }
.action-meta { display: grid; gap: 2px; color: var(--muted); font-size: .75rem; }
.action-meta strong { color: var(--section-ink); font-weight: 650; }
.tool-row { grid-template-columns: 34px minmax(0, 1fr) 200px auto; }
.row-action { display: inline-flex; align-items: center; gap: 6px; min-height: 44px; font-size: .85rem; white-space: nowrap; }
.action-unavailable { max-width: 220px; margin: 0; color: var(--warning); font-size: .82rem; }
@media (max-width: 1150px) {
  .tool-row { grid-template-columns: 34px minmax(0, 1fr) auto; }
  .tool-row .action-meta { grid-column: 2; display: flex; flex-wrap: wrap; gap: 2px 12px; }
  .tool-row .row-action { grid-column: 3; grid-row: 1 / 3; }
}
@media (max-width: 650px) {
  .action-row, .tool-row { grid-template-columns: 34px minmax(0, 1fr); gap: 6px 10px; padding: 10px 12px; }
  .action-icon { align-self: start; }
  .action-row .row-action, .action-row .action-unavailable { grid-column: 2; grid-row: auto; justify-self: start; }
  .action-unavailable { max-width: none; }
}
.grid {
  display: grid;
  grid-template-columns: repeat(auto-fit, minmax(min(100%, 230px), 1fr));
  gap: 10px;
}
.service-grid { grid-template-columns: repeat(auto-fit, minmax(min(100%, 360px), 1fr)); }
.card {
  display: flex;
  flex-direction: column;
  gap: 4px;
  padding: 10px 12px;
  border: 1px solid var(--accent-soft);
  border-radius: 12px;
  background: var(--panel);
  box-shadow: var(--shadow);
  color: var(--text);
  text-decoration: none;
}
a.card:hover { border-color: var(--accent); background: linear-gradient(var(--accent-soft), var(--panel)); }
.card strong { font-size: .9rem; letter-spacing: -.02em; }
.card-top { display: flex; align-items: center; justify-content: space-between; gap: 12px; }
.service-title { display: flex; flex: 1; min-width: 0; flex-direction: column; }
.service-kind { color: var(--muted); font-size: .72rem; }
.service-detail { display: flex; flex-wrap: wrap; align-items: baseline; gap: 4px 12px; }
.service-arrow { color: var(--accent); font-size: 1.2rem; }
.card:focus-visible, button:focus-visible, summary:focus-visible {
  outline: 3px solid var(--accent);
  outline-offset: 3px;
}
.card-description { color: var(--muted); font-size: .8rem; }
.card-status { display: flex; align-items: center; gap: 6px; font-size: .75rem; font-weight: 700; }
.card-status::before { content: ""; width: 6px; height: 6px; border-radius: 50%; background: currentColor; flex: none; }
.card-status.ready { color: var(--ok); }
.card-status.attention { color: var(--warning); }
.card-status.unavailable { color: var(--bad); }
.card-url {
  margin-top: auto;
  padding-top: 6px;
  border-top: 1px solid var(--accent-soft);
  color: var(--muted);
  font-size: .72rem;
  overflow-wrap: anywhere;
}
.overview-grid {
  display: grid;
  grid-template-columns: repeat(auto-fit, minmax(min(100%, 170px), 1fr));
  gap: 10px;
  margin: 0;
}
.metric {
  min-height: 92px;
  padding: 10px 12px;
  border: 1px solid var(--accent-soft);
  border-radius: 12px;
  background: var(--panel);
  box-shadow: var(--shadow);
}
.metric dt { color: var(--muted); font-size: .82rem; }
.metric dd { margin: 3px 0 0; }
.metric-value { display: block; font-size: 1.2rem; font-weight: 750; letter-spacing: -.025em; }
.metric-description { display: block; margin-top: 4px; color: var(--muted); font-size: .8rem; }
.host-overview, .agent-summary, section[aria-labelledby="agent-activity-heading"] .overview-grid {
  grid-template-columns: repeat(4, minmax(0, 1fr));
  gap: 1px; border: 1px solid var(--divider); border-radius: 12px; overflow: hidden;
  background: var(--divider); box-shadow: var(--shadow);
}
.host-overview .metric, .agent-summary .metric, section[aria-labelledby="agent-activity-heading"] .metric {
  border: 0; border-radius: 0; box-shadow: none; padding: 15px 18px; }
.host-overview .metric-value { font-size: 1.4rem; line-height: 1.3; }
.host-overview .metric-description { margin-top: 6px; }
.host-overview dt { font-weight: 650; }
meter { display: block; width: 100%; height: 6px; margin: 8px 0; border: 0; border-radius: 999px;
  background: var(--accent-soft); accent-color: var(--accent); }
meter::-webkit-meter-bar { height: 6px; border: 0; border-radius: 999px; background: var(--accent-soft); }
meter::-webkit-meter-optimum-value { background: var(--accent); }
meter::-webkit-meter-suboptimum-value { background: var(--warning); }
meter::-webkit-meter-even-less-good-value { background: var(--bad); }
meter::-moz-meter-bar { background: var(--accent); }
.metric-value.warning { color: var(--warning); }
.agent-activity-notes { display: flex; flex-wrap: wrap; gap: 4px 20px; align-items: center;
  margin-top: 8px; color: var(--muted); font-size: .8rem; }
.agent-activity-notes p { margin: 0; }
.trust-panel {
  padding: 17px 18px 18px;
}
.trust-disclosure {
  border: 1px solid var(--line);
  border-radius: 12px;
  background: var(--panel);
  box-shadow: var(--shadow);
  overflow: hidden;
}
.trust-disclosure > summary {
  display: flex;
  width: auto;
  align-items: center;
  justify-content: space-between;
  gap: 18px;
  padding: 16px 18px;
  color: var(--text);
  list-style: none;
}
.trust-disclosure > summary::-webkit-details-marker { display: none; }
.trust-disclosure > summary::after {
  content: "+";
  color: var(--accent);
  font-size: 1.25rem;
  line-height: 1;
}
.trust-disclosure[open] > summary { border-bottom: 1px solid var(--line); }
.trust-disclosure[open] > summary::after { content: "−"; }
.trust-summary-label { display: block; font-weight: 750; }
.trust-summary-note { display: block; color: var(--muted); font-size: .85rem; }
.trust-panel > strong { display: block; }
.trust-panel > p { margin: 5px 0 0; color: var(--muted); }
.trust-panel details { margin-top: 14px; }
.trust-panel details > summary { width: auto; font-weight: 700; }
.trust-panel details[open] > summary { margin-bottom: 10px; }
.trust-panel .trust-actions + .fingerprint { margin-top: 13px; }
.trust-gui { margin: 0; padding-left: 22px; }
.trust-gui li { margin-top: 8px; }
.trust-gui li:first-child { margin-top: 0; }
.trust-panel-public {
  padding: 18px;
  border: 1px solid var(--line);
  border-radius: 12px;
  background: var(--panel);
  box-shadow: var(--shadow);
}
.trust-panel-public > p { margin: 5px 0 0; color: var(--muted); }
.trust-actions { display: flex; flex-wrap: wrap; align-items: center; gap: 10px; margin-top: 15px; }
.trust-download {
  display: inline-block;
  padding: 9px 13px;
  border-radius: 9px;
  background: var(--accent);
  color: var(--panel);
  font-weight: 750;
  text-decoration: none;
}
.fingerprint { display: block; margin-top: 13px; overflow-wrap: anywhere; }
.trust-intro { margin: 10px 0; }
.platform-script { margin-top: 15px; }
.platform-script h3 { margin: 0 0 5px; font-size: .95rem; }
.platform-script pre { margin: 0; max-height: none; user-select: all; }
.access-list {
  list-style: none;
  padding: 0;
  margin: 0;
  overflow: hidden;
  border: 1px solid var(--line);
  border-radius: 12px;
  background: var(--panel);
  box-shadow: var(--shadow);
}
.access-list li {
  display: grid;
  grid-template-columns: minmax(0, 1fr) minmax(0, 2fr);
  gap: 4px 18px;
  padding: 14px 17px;
  border-bottom: 1px solid var(--line);
}
.access-list li:last-child { border: 0; }
.access-list span { grid-column: 2; color: var(--muted); font-size: .88rem; }
.event-list {
  display: grid;
  gap: 9px;
  margin: 0;
  padding: 0;
  list-style: none;
}
.event {
  padding: 15px 17px;
  border: 1px solid var(--line);
  border-radius: 12px;
  background: var(--panel);
  box-shadow: var(--shadow);
}
.event-head {
  display: flex;
  align-items: baseline;
  justify-content: space-between;
  gap: 12px;
}
.event-meta { margin: 3px 0 0; color: var(--muted); font-size: .82rem; }
.event-detail { margin: 8px 0 0; }
.event-values { margin: 8px 0 0; color: var(--muted); font-size: .85rem; }
.event-timing { display: flex; flex-wrap: wrap; gap: 2px 16px; }
.event-actions { margin: 8px 0 0; padding-left: 20px; }
.event > details { margin-top: 0; }
.event > details > pre { margin-top: 0; }
.event-findings { display: grid; gap: 8px; margin: 0; padding: 0; list-style: none; }
.event-findings > li { border: 1px solid var(--line); border-radius: 8px; padding: 8px 12px; }
.event-facts { display: grid; grid-template-columns: max-content minmax(0, 1fr); gap: 2px 12px;
  margin: 4px 0 0; font-size: .85rem; }
.event-facts dt { color: var(--muted); }
.event-facts dd { margin: 0; }
@media (max-width: 460px) {
  .event-facts { grid-template-columns: minmax(0, 1fr); }
  .event-facts dd { margin-bottom: 4px; }
}
.badge {
  display: inline-block;
  padding: 2px 7px;
  border-radius: 999px;
  background: var(--accent-soft);
  color: var(--accent);
  font-size: .72rem;
  font-weight: 750;
  text-transform: uppercase;
}
.badge.warning { color: var(--warning); }
.badge.error { color: var(--bad); }
.endpoint { margin: 0 0 12px; color: var(--muted); }
.audit-issues {
  margin: 0 0 12px;
  padding: 13px 16px;
  border: 1px solid var(--line);
  border-left: 4px solid var(--bad);
  border-radius: 8px;
  background: var(--panel);
}
.audit-issues strong { display: block; margin-bottom: 4px; }
.audit-issues ul { margin: 0; padding-left: 20px; color: var(--muted); }
code { overflow-wrap: anywhere; }
.empty {
  margin: 0;
  padding: 12px 14px;
  border: 1px dashed var(--line);
  border-radius: 12px;
  color: var(--muted);
}
main > .empty { margin-bottom: 18px; }
.inline-link { color: var(--accent); text-underline-offset: 4px; }
main > .catalog-nav { margin-bottom: 18px; }
.action {
  display: flex;
  align-items: center;
  justify-content: space-between;
  gap: 22px;
  padding: 18px;
  border: 1px solid var(--line);
  border-radius: 12px;
  background: var(--panel);
  box-shadow: var(--shadow);
}
.action p { max-width: 590px; margin: 4px 0 0; color: var(--muted); }
button {
  border: 0;
  border-radius: 9px;
  background: var(--accent);
  color: var(--panel);
  font: inherit;
  font-weight: 750;
  padding: 10px 14px;
  cursor: pointer;
  min-height: 44px;
  max-width: 100%;
  white-space: normal;
  overflow-wrap: anywhere;
}
button:disabled { opacity: .65; cursor: not-allowed; }
.status {
  margin: 0 0 30px;
  padding: 15px 17px;
  border: 1px solid var(--line);
  border-left: 4px solid var(--accent);
  border-radius: 8px;
  background: var(--panel);
}
.status.complete { border-left-color: var(--ok); }
.status.failed { border-left-color: var(--bad); }
.status p { margin: 2px 0 0; }
details { margin-top: 10px; }
summary { width: fit-content; max-width: 100%; min-height: 44px; padding: 10px 0; cursor: pointer; color: var(--accent); }
pre {
  max-height: 22rem;
  overflow: auto;
  padding: 12px;
  border-radius: 8px;
  background: var(--bg);
  white-space: pre-wrap;
  font-size: .8rem;
}
footer {
  display: flex;
  justify-content: space-between;
  gap: 12px;
  margin-top: 48px;
  padding-top: 18px;
  border-top: 1px solid var(--line);
  color: var(--muted);
  font-size: .85rem;
}
@media (max-width: 900px) {
  main { margin: 0; padding: 24px 20px 48px; }
  .sidebar { position: static; width: auto; padding: 8px 16px; border-right: 0; border-bottom: 1px solid var(--divider); }
}
@media (min-width: 901px) and (max-width: 1150px), (max-width: 700px) {
  .host-overview, .agent-summary, section[aria-labelledby="agent-activity-heading"] .overview-grid {
    grid-template-columns: repeat(2, minmax(0, 1fr)); }
}
@media (min-width: 1151px) {
  .host-overview:has(> .metric:nth-child(6):last-child) { grid-template-columns: repeat(3, minmax(0, 1fr)); }
}
@media (max-width: 560px) {
  main { padding: 14px 16px 40px; }
  header { padding: 16px; }
  .dashboard-header { align-items: start; flex-direction: column; gap: 12px; }
  .dashboard-header .data-header-links { justify-content: start; }
  .dashboard-header .meta { gap: 4px 12px; }
  .dashboard-header .meta div + div { border: 0; padding: 0; }
  .overview-grid { grid-template-columns: repeat(2, minmax(0, 1fr)); }
  .metric, .host-overview .metric, section[aria-labelledby="agent-activity-heading"] .metric { padding: 12px; }
  .metric-value, .host-overview .metric-value { font-size: 1.12rem; }
  .section-heading, .event-head { align-items: start; flex-direction: column; gap: 6px; }
  .meta div { flex-wrap: wrap; border-radius: 12px; }
  .access-list li { grid-template-columns: 1fr; }
  .access-list span { grid-column: 1; }
  .action { align-items: stretch; flex-direction: column; }
  button { width: 100%; }
  footer { flex-direction: column; }
}
@media (max-width: 21rem) {
  .overview-grid, section[aria-labelledby="agent-activity-heading"] .overview-grid { grid-template-columns: minmax(0,1fr); }
}
""".strip()

_ROUTE_ACCESS_STYLE = """
.route-access { display: flex; flex-wrap: wrap; align-items: center; gap: 8px; }
.route-access a { overflow-wrap: anywhere; }
.route-access button { min-height: 44px; }
.route-access button[hidden] { display: none; }
"""


def _system_type_label(value: str) -> str:
    if value == "server_proxmox":
        return "Proxmox"
    words = value.replace("_", " ").replace("-", " ").split()
    return " ".join("VM" if word.lower() == "vm" else word.capitalize() for word in words)


def _render_certificate_trust(
    trust: dict[str, str | bool],
    *,
    fallback_ip: object = None,
) -> str:
    host_command = str(trust.get("host_command", "basaltwater-web ca"))
    escaped_host_command = html.escape(host_command)
    if trust.get("publicly_trusted") is True:
        return f'''<section aria-labelledby="trust-heading">
<div class="section-heading"><div>
{render_heading("Certificate trust", "certificate", heading_id="trust-heading")}</div></div>
<div class="trust-panel-public"><strong>No certificate installation required</strong>
<p>The web certificate is issued by a publicly trusted authority.</p></div></section>'''
    if trust.get("status") == "unknown":
        reason = trust.get("reason")
        reason_html = (
            f'<p><strong>Gateway diagnostic:</strong> {html.escape(reason)}</p>'
            if isinstance(reason, str) and reason else ""
        )
        recovery = ""
        if reason == "configured CA certificate is missing" and host_command == "basaltwater-web ca":
            recovery = '''<p>The gateway's public CA file is missing or inaccessible. This is a VM configuration problem; installing a certificate on this device will not repair it.</p>
<details><summary>Repair an older VM</summary>
<p>Shared gateway setup in older versions could omit the public CA copy. On a Debian VM with a saved setup, review and run a refresh over SSH or the VM console:</p>
<pre><code>sudo /opt/basaltwater/basaltwater.py refresh --dry-run
sudo /opt/basaltwater/basaltwater.py refresh
basaltwater-web ca --json</code></pre>
<p>Refresh updates Basaltwater and repeats the saved setup, including package and service updates. Gateway setup republishes the existing public CA without replacing its private key. If the diagnostic persists, check the configured CA path and permissions on the VM.</p></details>'''
        return f'''<section aria-labelledby="trust-heading">
<div class="section-heading"><div>
{render_heading("Certificate trust", "certificate", heading_id="trust-heading")}</div></div>
<div class="trust-panel-public status failed"><strong>Certificate trust could not be verified</strong>
{reason_html}{recovery}
<p>Check the certificate and CA on the host with <code>{escaped_host_command}</code> and rerun setup if they need repair. Once verification succeeds, reload this page for certificate download and installation instructions.</p></div></section>'''

    download_url = str(trust["url"])
    trust_url = html.escape(download_url, quote=True)
    ip_url = certificate_ip_url(download_url, fallback_ip)
    ip_download = (
        f'<a class="trust-download" href="{html.escape(ip_url)}">Download via server IP</a>' if ip_url else ""
    )
    fingerprint = str(trust["sha256"])
    scripts = _certificate_scripts(fingerprint, download_url, fallback_ip=fallback_ip)
    escaped_fingerprint = html.escape(fingerprint)
    return f'''<section aria-labelledby="trust-heading">
<div class="section-heading"><div>
{render_heading("Certificate trust", "certificate", heading_id="trust-heading")}</div>{PRESET_BUTTONS}</div>
<details class="trust-disclosure"><summary><span><span class="trust-summary-label">Certificate trust</span>
<span class="trust-summary-note">One-time setup for browsers and other devices</span></span></summary>
<div class="trust-panel"><strong>Trust this machine on your device</strong>
<p>Choose the operating system and shell on the computer where you will run the script. Install the public CA once for the panel, hosted sites, and managed HTTPS services.</p>
<p>Confirm the independently obtained fingerprint with <code>{escaped_host_command}</code> over SSH or the host console. A fingerprint or script from a page opened past a certificate warning is not proof of authenticity.</p>
<code class="fingerprint">SHA-256 {escaped_fingerprint}</code>
<h3>Download, verify, and install with a script</h3>
<p class="trust-intro">For first enrollment, the script downloads the public certificate over HTTP and checks SHA-256 before installing. If the download fails, copy <code>/srv/basaltwater/web/basaltwater-ca.crt</code> through SSH and choose Local certificate file.</p>
{scripts}
<p class="trust-next"><strong>After installation:</strong> fully quit and reopen your browser or desktop client, then retry the server URL. If only one application still fails, check its separate certificate store.</p>
<div class="trust-actions"><a class="trust-download" href="{trust_url}">Download VM CA certificate</a>{ip_download}</div>
<details><summary>Manual / GUI installation</summary>
<ol class="trust-gui">
<li>Get <code>basaltwater-ca.crt</code> using the HTTPS link on a device that already trusts the server, or copy it over SSH.</li>
<li>Compare the file's SHA-256 with the fingerprint obtained over SSH or at the host console. For a phone or tablet, transfer the verified file from a trusted computer.</li>
<li>Install the verified file using the instructions for your device.</li>
</ol>
<ul class="trust-gui">
<li><strong>Windows.</strong> Open the file and choose <strong>Install Certificate → Current User</strong>. Choose <strong>Place all certificates in the following store</strong> and select <strong>Trusted Root Certification Authorities</strong>.</li>
<li><strong>macOS.</strong> Import the file into the <strong>System</strong> keychain in Keychain Access. Open the imported certificate, expand <strong>Trust</strong>, and set <strong>Secure Sockets Layer (SSL)</strong> to <strong>Always Trust</strong>.</li>
<li><strong>Linux.</strong> Select your distribution and <strong>Local certificate file</strong> above. Select Chrome / Chromium for the browser's NSS store or Firefox for its import steps.</li>
<li><strong>Firefox on Linux.</strong> Open <strong>Settings → Privacy &amp; Security → Certificates → View Certificates → Authorities → Import</strong>, select the verified file, and enable website trust.</li>
<li><strong>ChromeOS.</strong> Open <code>chrome://certificate-manager</code>, choose <strong>Authorities → Import</strong>, and enable website trust.</li>
<li><strong>Android.</strong> Open <strong>Security &amp; privacy → More security settings → Encryption &amp; credentials → Install a certificate → CA certificate</strong> and select the verified file.</li>
<li><strong>iPhone / iPad.</strong> Open the transferred certificate and install it under <strong>Profile Downloaded</strong> in Settings. Then enable full trust under <strong>General → About → Certificate Trust Settings</strong>.</li>
</ul></details>
<p class="trust-intro">Transfer only the public certificate. Keep the CA private key on the VM.</p>
</div></details></section>'''


def _render_event_history(rows: list[str]) -> str:
    content = f'<ol class="event-list">{"".join(rows[:5])}</ol>'
    if len(rows) > 5:
        content += (
            f'<details class="history"><summary>Show {len(rows) - 5} more events</summary>'
            f'<ol class="event-list" start="6">{"".join(rows[5:])}</ol></details>'
        )
    return content


_SERVICE_STYLE = """
.service-records {display:grid;grid-template-columns:repeat(auto-fit,minmax(min(100%,20rem),1fr));gap:14px;margin:0}
.service-records .metric {border-color:var(--divider);box-shadow:none;padding:14px 16px 6px;min-width:0}
.service-records dt {color:var(--text);font-weight:700;font-size:1rem}
.service-records .metric-value {font-size:.9rem;letter-spacing:0}
.service-records .metric-description {font-size:.875rem;margin:2px 0 10px}
.service-records .inspection-actions {border-top:1px solid var(--divider)}
.service-records .metric:has(.failed,.unavailable) {border-left:4px solid var(--bad)}
.service-records .metric:has(.metric-value:not(.active,.failed,.unavailable)) {border-left:4px solid var(--warning)}
.service-change {margin-bottom:12px}
"""


def render_service_status(state: WebPanelState, load: bool) -> str:
    """Render service state separately so the dashboard remains fast to open."""

    host = state.manifest["host"]
    features = state.features()
    prompts = features.prompts
    content = (
        f'<div class="empty-art">{BRAND_NETWORK}<p>Load status to see process states and open logs for individual services.</p></div>'
    )
    if load:
        reading = state.service_health()
        health = reading.value or []
        cards = "".join(
            '<div class="metric" data-panel-metric="{}"><dt>{}</dt><dd><span class="metric-value {}">{}</span>'
            '<span class="metric-description">{}</span>{}</dd></div>'.format(
                html.escape(record["label"]),
                html.escape(record["label"]),
                {"active": "active", "failed": "failed", "Unavailable": "unavailable"}.get(record["value"], ""),
                html.escape(record["value"]),
                html.escape(record["description"]),
                '<span class="inspection-actions"><a href="/logs?service={}">Inspect service</a>'.format(
                    urllib.parse.quote(record["unit"], safe=""),
                ) + (tool_link("logs", "Prepare agent review", service=record["unit"]) if prompts else "") + '</span>'
                if record.get("unit") else "",
            )
            for record in health
        )
        attention = sum(record["value"] != "active" for record in health)
        summary = f'{len(health)} {"record" if len(health) == 1 else "records"}'
        if attention:
            summary += f" · {attention} inactive or unavailable"
        content = (f'<div class="inspection-bar"><p data-service-summary>{summary} · cached up to 30 seconds</p>'
                   f'{tool_link("checkup", "Prepare a system checkup") if prompts else ""}</div>'
                   '<div class="audit-issues service-change" data-service-change role="status" hidden>'
                   'The list of services changed. <a href="/services?load=1">Reload the service list</a> to update the cards and links.</div>')
        empty = ("Service status could not be loaded. Try refreshing the list." if reading.value is None else
                 "No supported local services were found.")
        content += (
            f'<dl class="service-records">{cards}</dl>' if cards else
            f'<p class="empty" data-service-empty>{empty}</p>'
        )
        content = refresh_ui.region("services", "Local service status", content, status_model.service_snapshot(reading))
    header = inspection_header("Local service status", "Process state for supported services", host, "/services",
                               "Reload service list" if load else "Load local service status")
    scope = "fixed system services and the panel user's T3 Code service" if features.t3 else "fixed system services"
    body = f'''<p class="inspection-note">This checks {scope}. It does not prove public DNS, TLS, or application readiness.</p>
{content}{tool_link("checkup", "Prepare a system checkup") if prompts and not load else ""}'''
    footer = '<footer><a href="/">Back to dashboard</a><span>Fixed process state updates after loading</span></footer>' if load else '<footer><a href="/">Back to dashboard</a><span>Loaded on request · no automatic refresh</span></footer>'
    return render_document(
        title=f"Local service status · {host}",
        style=_PAGE_STYLE + INSPECTION_STYLE + _SERVICE_STYLE,
        header=header,
        content=body,
        navigation=state.navigation("services"),
        footer=footer,
    )


def _render_audit_section(state: WebPanelState) -> str:
    snapshot = state.status_cache.read("audit", 300, state.audit_snapshot).value or {}
    events = snapshot.get("events", [])
    status = str(snapshot.get("status", "unavailable"))
    generated_at = str(snapshot.get("generated_at", ""))
    issues = snapshot.get("issues", [])
    suppressed_setup_events = snapshot.get("suppressed_setup_events", 0)
    issue_html = ""
    if isinstance(issues, list) and issues:
        issue_rows = "".join(
            f"<li>{html.escape(str(issue))}</li>" for issue in issues
        )
        issue_html = (
            '<aside class="audit-issues" role="status">'
            "<strong>Audit coverage needs attention</strong>"
            f"<ul>{issue_rows}</ul></aside>"
        )
    suppression_html = ""
    if (
        isinstance(suppressed_setup_events, int)
        and not isinstance(suppressed_setup_events, bool)
        and suppressed_setup_events > 0
    ):
        event_label = "event" if suppressed_setup_events == 1 else "events"
        suppression_html = (
            '<p class="endpoint">'
            f"Omitted {suppressed_setup_events:,} routine audit {event_label} "
            "recorded during a managed Basaltwater setup.</p>"
        )
    if status == "not_applicable":
        content = '<p class="empty">Kernel audit collection is not applicable to this machine type. Basaltwater configures auditd only on VMs and hardware.</p>'
    elif events:
        rows = []
        for event in events:
            values: list[str] = []
            for label, name in (
                ("Path", "paths"),
                ("Operation", "operations"),
                ("Actor", "actors"),
                ("Executable", "executables"),
            ):
                entries = event.get(name)
                if isinstance(entries, list) and entries:
                    values.append(f"{label}: {', '.join(str(item) for item in entries)}")
            value_html = (
                f'<p class="event-values">{html.escape(" · ".join(values))}</p>'
                if values
                else ""
            )
            severity = str(event.get("severity", "info"))
            rows.append(
                '<li class="event"><div class="event-head"><strong>{}</strong>'
                '<span class="badge {}">{}</span></div>'
                '<p class="event-meta">{} · audit key <code>{}</code></p>{}</li>'.format(
                    html.escape(str(event.get("meaning", "Audit event"))),
                    html.escape(severity, quote=True),
                    html.escape(severity),
                    refresh_ui.render_log_time(str(event.get("timestamp", "Unknown time"))),
                    html.escape(str(event.get("key", "unknown"))),
                    value_html,
                )
            )
        content = _render_event_history(rows)
    elif status == "unavailable":
        content = (
            '<p class="empty">Audit data is unavailable. This is not a clean '
            'result; review the coverage warning and audit service status.</p>'
        )
    elif status == "degraded":
        content = (
            '<p class="empty">No matching audit events were returned, but '
            'collection is incomplete. This is not a clean result.</p>'
        )
    else:
        content = '<p class="empty">No matching audit events were recorded in the last 24 hours.</p>'
    if status == "not_applicable":
        status_label = "Not applicable"
    elif status == "unavailable":
        status_label = "Collection unavailable"
    elif status == "degraded":
        status_label = "Collection incomplete"
    else:
        status_label = f"Snapshot {refresh_ui.render_log_time(generated_at)}" if generated_at else "Latest 24 hours"
    count = len(events) if isinstance(events, list) else 0
    warning_count = sum(
        event.get("severity") in {"warning", "error"} for event in events
    ) if isinstance(events, list) else 0
    warning_label = f" · {warning_count} warning/error event" + ("s" if warning_count != 1 else "")
    return f'''<section aria-labelledby="audit-heading"><div class="section-heading"><div>
{render_heading("System audit log", "security", heading_id="audit-heading")}</div>
<span class="count">{count} event{"" if count == 1 else "s"}{warning_label} · {status_label}</span>
</div>{refresh_ui.state_region(state, "audit", "Audit snapshot", '<p class="panel-summary" data-panel-summary>Audit snapshot summary</p><p class="filesystem-note">Event history and header totals reflect the page-load snapshot. Reload the dashboard to inspect a newer export.</p>')}
{issue_html}{suppression_html}{content}</section>'''


def _render_notification_row(
    record: dict[str, Any], *, count: int | None = None, first_received: str = "",
) -> str:
    notification = record["notification"]
    event = notification["event"]
    operator = notification["operator"]
    severity = html.escape(event["status"])
    sender = html.escape(operator["system"])
    source = html.escape(record["source_ip"])
    received = refresh_ui.render_log_time(record["received_at"])
    timing = []
    if occurred_at := event.get("occurred_at"):
        timing.append(f"<span>Reported occurrence {refresh_ui.render_log_time(occurred_at)}</span>")
    if count is None:
        meta = f"{html.escape(operator['job'])} · {html.escape(event['state'])} · reported system {sender} · from {source}"
        timing.append(f"<span>Received {received}</span>")
    elif count == 1:
        meta = f"Reported system {sender} · from {source} · 1 report"
        timing.append(f"<span>Received {received}</span>")
    else:
        meta = f"Reported system {sender} · from {source} · {count} reports"
        timing.append(f"<span>First received {refresh_ui.render_log_time(first_received)}</span>")
        timing.append(f"<span>Latest received {received}</span>")
    action_html = ""
    if actions := operator.get("suggested_actions"):
        items = "".join(f"<li>{html.escape(action)}</li>" for action in actions)
        action_html = f'<ul class="event-actions" aria-label="Suggested actions">{items}</ul>'
    summary, findings = render_security_findings(notification)
    detail_html = findings
    if details := operator.get("details"):
        label = "Sender's full report" if findings else "Report details"
        detail_html += f"<details><summary>{label}</summary><pre>{html.escape(details)}</pre></details>"
    message = operator["what_happened"]
    if summary and message.startswith("Security monitor found activity or source coverage"):
        message = summary
    return (
        f'<li class="event"><div class="event-head"><strong>{html.escape(operator["subject"])}</strong>'
        f'<span class="badge {severity}">{severity}</span></div>'
        f'<p class="event-meta">{meta}</p>'
        f'<p class="event-meta event-timing">{"".join(timing)}</p>'
        f'<p class="event-detail">{html.escape(message)}</p>{action_html}{detail_html}</li>'
    )


def _render_notification_section(
    state: WebPanelState, trust: dict[str, str | bool] | None = None,
) -> str:
    if not state.notification_ingest_enabled():
        return ""
    events = state.notification_events()
    alerts = unresolved_notification_alerts(events)
    alert_rows = [
        _render_notification_row(
            alert["record"], count=alert["count"], first_received=alert["first_received_at"],
        )
        for alert in alerts
    ]
    alert_content = (
        _render_event_history(alert_rows) if alert_rows else
        '<p class="empty">No unresolved warning or error reports in retained history.</p>'
    )
    if not events:
        content = '<p class="empty">No remote notifications have been received.</p>'
    else:
        rows = [_render_notification_row(record) for record in events]
        content = '<details class="history"><summary>Notification history ({} received)</summary>{}</details>'.format(
            len(events), _render_event_history(rows),
        )
    count = len(events)
    full_link = state.notification_ingest_url()
    link_help = ""
    if full_link:
        enrollment = ""
        if trust and trust.get("publicly_trusted") is False:
            digest = trust.get("sha256")
            if isinstance(digest, str) and re.fullmatch("[0-9a-f]{64}", digest):
                full_link += CA_SUFFIX + digest
                enrollment = (
                    "<p>Confirm the CA SHA-256 below over SSH or at the host console. "
                    "The sender downloads the public CA on port 8442 once and checks that hash "
                    "before sending notifications. Use this link only from a trusted panel session.</p>"
                )
        link_help = f'''<details class="notification-link"><summary>Reveal full sender link</summary>
<p>This link includes the bearer token. Reveal it only on this administrator panel and treat it as a credential.</p>
{enrollment}<pre><code>{html.escape(full_link)}</code></pre>
<p>Paste this complete URL at the hidden <code>--notify webhook -</code> prompt. Keep it out of shell history.</p></details>'''
    return f'''<section aria-labelledby="notifications-heading"><div class="section-heading"><div>
{render_heading("Notifications", "notifications", heading_id="notifications-heading")}</div>
<span class="count">{len(alerts)} unresolved · {count} received</span></div>
<p class="endpoint">Latest warning and error reports, grouped by sender and alert key. Recovery reports clear matching alerts. This summary covers only the latest 100 receipts; it is not a live health check.</p>
{alert_content}
<p class="endpoint">Ingest endpoint: <code>{WEB_PANEL_NOTIFICATION_ENDPOINT}</code>. Sender names are self-reported; use the receipt address when investigating.</p>
{link_help}
<details class="notification-help"><summary>Configure a Basaltwater sender</summary>
<p>Choose a sender that can reach this panel on the local network or over HTTPS elsewhere. Adjust the profile, host and account for the sender, then paste the full sender link at the hidden prompt.</p>
<pre><code>basaltw setup server_lite SENDER_HOST SENDER_USER \\
  --notify webhook -</code></pre>
<p>For an existing Debian sender, use <code>basaltw patch SENDER_HOST SENDER_USER --notify webhook -</code>. Include every other notification target you want to keep. On CachyOS use <code>basaltw refresh --notify webhook -</code>.</p>
<p>Only the token becomes a bearer header. The fragment stays out of the request path. Keep the full URL private. A token-only link requires a trusted receiver certificate.</p></details>
{content}</section>'''


def render_page(state: WebPanelState, *, proxmox_query: ProxmoxQuery | None = None) -> str:
    """Render the dashboard with progressively enhanced certificate help."""

    manifest = state.manifest
    features = state.features()
    web_reading = state.web_services()
    t3_section = t3_panel.render_dashboard(
        state.status_cache, web_reading, pairing_available=state.credential_transport_available(),
    ) if features.t3 else ""
    services = web_reading.value or []
    service_cards = ""
    gateway_routes = False
    service_states = {"ready": 0, "attention": 0, "unavailable": 0, "unchecked": 0}
    for record in services:
        status_html = ""
        status_class = "unchecked"
        description = record["description"] or "Open this service"
        label = record["label"]
        kind = "Web service"
        for prefix, service_kind in (
            ("HTTPS service: ", "HTTPS service"),
            ("Published site: ", "Published site"),
        ):
            if label.startswith(prefix):
                label = label.removeprefix(prefix)
                kind = service_kind
                break
        upstream = record.get("upstream")
        if record.get("published_site"):
            kind = "Published site"
        if record.get("project"):
            kind = "Project preview"
        if description in {"live", "not responding"}:
            tone, text = (
                ("ready", "Responding") if description == "live"
                else ("unavailable", "Not responding")
            )
            status_html = f'<span class="card-status {tone}">{text}</span>'
            status_class = tone
            description = ""
        if (probe_port := _homebox_probe_port(record)) is not None:
            status_class, status_text = record["status"], record["status_text"]
            status_html = '<span class="card-status {}">{}</span>'.format(
                status_class, html.escape(status_text)
            )
        if not status_html:
            status_html = '<span class="card-status unchecked">{}</span>'.format(html.escape(record["status_text"]))
        service_states[status_class] += 1
        icon, category = {
            "Published site": ("web-services", "sea"),
            "HTTPS service": ("service-status", "workspace"),
            "Project preview": ("web-services", "workspace"),
        }.get(kind, ("web-services", "water"))
        if upstream or kind == "Published site":
            gateway_routes = True
            url = html.escape(record["url"], quote=True)
            hostname = urllib.parse.urlsplit(record["url"]).hostname
            host_only = record.get("access_scope") == "host" or hostname in {"localhost", "127.0.0.1", "::1"}
            url_label = "Host URL" if host_only else "LAN URL"
            project = f'<span class="card-description">Project <strong>{html.escape(record["project"])}</strong></span>' if record.get("project") else ""
            target = html.escape(upstream or "")
            if record.get("unit"):
                target += f' · {html.escape(record["unit"])}'
            target_line = f'<span class="card-description">Forwards to <code>{target}</code></span>' if upstream else ""
            origin = ""
            if upstream:
                check = "HTTP health check" if _homebox_probe_port(record) is not None else "TCP connection check"
                origin = f'<span class="card-description">{check} from this host · Client device untested</span>'
            service_cards += f'''<article class="card service-card tone-{category}" data-panel-service="{record["id"]}">
<div class="card-top"><span class="action-icon">{render_icon(icon)}</span>
<span class="service-title"><strong>{html.escape(label)}</strong><span class="service-kind">{kind}</span></span></div>
{project}{target_line}<div class="service-detail">{status_html}{origin}</div>
<div class="card-url route-access" data-route-access><span>{url_label}</span> <a data-route-url href="{url}">{url}</a>
<button type="button" data-route-copy hidden>Copy URL</button> <span data-route-copy-status role="status"></span>
<a href="#trust">Certificate trust instructions</a></div></article>'''
            continue
        service_cards += (
            '<a class="card service-card tone-{}" data-panel-service="{}" href="{}"><span class="card-top"><span class="action-icon">{}</span>'
            '<span class="service-title"><strong>{}</strong><span class="service-kind">{}</span></span>'
            '<span class="service-arrow" aria-hidden="true">&#8599;</span></span>'
            '<span class="service-detail">{}{}</span><span class="card-url">{}</span></a>'
        ).format(
            category,
            record["id"],
            html.escape(record["url"], quote=True),
            render_icon(icon),
            html.escape(label),
            kind,
            status_html,
            f'<span class="card-description">{html.escape(description)}</span>' if description else "",
            html.escape(record["url"]),
        )

    access_rows = "".join(
        "<li><strong>{}</strong><code>{}</code><span>{}</span></li>".format(
            html.escape(str(record.get("label", "Access"))),
            html.escape(str(record.get("value", ""))),
            html.escape(str(record.get("description", ""))),
        )
        for record in manifest["access"]
        if isinstance(record, dict) and record.get("value")
    )
    access_content = f'<ul class="access-list">{access_rows}</ul>' if access_rows else ""

    overview_reading = state.system_overview()
    overview = overview_reading.value or []
    overview_cards = ""
    pressure_cards = ""
    has_root_filesystem = any(
        record.get("kind") == "filesystem" and record["label"] == "/"
        and record["percent"] and (record["inode_percent"] or record["inode_status"] == "Not reported")
        for record in overview
    )
    for record in overview:
        if record.get("kind") in {"filesystem", "filesystem_issue"}:
            continue
        if has_root_filesystem and record["label"] in {"Root disk", "Root inodes"}:
            continue
        value = record["value"]
        tone = record.get("status", "") if record.get("status") in {"warning", "unavailable"} else ""
        meter = ""
        percent = value.removesuffix("% used")
        if (
            record["label"] in {"Memory", "Root disk", "Swap", "Root inodes"} and value.endswith("% used")
            and 1 <= len(percent) <= 3 and percent.isascii() and percent.isdigit()
            and 0 <= int(percent) <= 100
        ):
            tone = "warning" if int(percent) >= 80 else ""
            meter = (
                f'<meter min="0" max="100" low="80" high="95" optimum="0" value="{int(percent)}" '
                f'aria-label="{html.escape(record["label"], quote=True)} used">{int(percent)}%</meter>'
            )
        elif value == "Reboot required":
            tone = "warning"
        elif value == "Unavailable":
            tone = "unavailable"
        card = (
            '<div class="metric" data-panel-metric="{}"><dt>{}</dt><dd><span class="metric-value {}">{}</span>{}'
            '<span class="metric-description">{}</span></dd></div>'
        ).format(
            html.escape(record["label"], quote=True), html.escape(record["label"]), tone, html.escape(value), meter,
            html.escape(record["description"]),
        )
        if record.get("kind") == "pressure":
            pressure_cards += card
        else:
            overview_cards += card
    pressure_section = (
        '<h3>Resource pressure</h3><p class="filesystem-note">Share of time when tasks waited for CPU, memory, or I/O. '
        'These kernel averages measure stalls, not utilization.</p>'
        f'<dl class="overview-grid">{pressure_cards}</dl>'
        if pressure_cards else ""
    )
    filesystem_section = render_filesystems(overview, _format_bytes)
    proxmox_section = (
        render_proxmox(state.status_cache.read("proxmox", 60, state.proxmox_snapshot).value or {"available": False, "issues": []},
                       manifest, _format_bytes, _format_uptime, query=proxmox_query)
        if manifest["system_type"] == "server_proxmox" else ""
    )
    if proxmox_section:
        inventory = refresh_ui.state_region(state, "proxmox", "Proxmox snapshot",
            '<p class="panel-summary" data-panel-summary>Proxmox snapshot summary</p>'
            '<p class="filesystem-note">Only this summary updates automatically. Reload to see newer inventory details.</p>' + proxmox_section)
        proxmox_section = f'''<section aria-labelledby="proxmox-heading">
{render_heading("Proxmox overview", "dashboard", heading_id="proxmox-heading")}{inventory}</section>'''
    if filesystem_section:
        filesystem_section += '<p class="filesystem-note">Mounted storage reflects the page-load readings. Reload the dashboard for new filesystem details.</p><p><a class="refresh-link" href="/storage">Explore storage usage →</a></p>'
    trust = state.certificate_trust()
    if trust:
        trust_section = _render_certificate_trust(
            trust, fallback_ip=manifest.get("ca_fallback_ip", manifest.get("host")),
        )
    elif gateway_routes:
        trust_section = _render_certificate_trust({"status": "unknown"})
    else:
        trust_section = ""
    audit_section = _render_audit_section(state)
    notification_section = _render_notification_section(state, trust)

    action = f'''<section aria-labelledby="maintenance-heading"><div class="section-heading"><div>
{render_heading("Maintenance", "maintenance", heading_id="maintenance-heading")}</div></div>
<div class="action"><div><strong>Scheduled maintenance</strong><p>Review update timers, housekeeping jobs, and their last results.</p></div>
<a class="refresh-link" href="/jobs">View scheduled jobs <span aria-hidden="true">→</span></a></div></section>'''
    title = str(manifest.get("title") or "Managed machine")
    host = html.escape(manifest["host"])
    username = html.escape(manifest["username"])
    system_type = html.escape(_system_type_label(manifest["system_type"]))
    service_count = f"{len(services)} service" + ("" if len(services) == 1 else "s")
    if services:
        service_count += f" · {service_states['ready']} responding"
        attention_count = service_states["attention"] + service_states["unavailable"]
        if attention_count:
            service_count += f" · {attention_count} {'needs' if attention_count == 1 else 'need'} attention"
        if service_states["unchecked"]:
            service_count += f" · {service_states['unchecked']} not checked"
    access_count = sum(
        1
        for record in manifest["access"]
        if isinstance(record, dict) and record.get("value")
    )
    access_label = f"{access_count} method" + ("" if access_count == 1 else "s")
    refresh_url = "/"
    if proxmox_query:
        defaults = ProxmoxQuery()
        filters = {"pve_" + key: value for key, value in vars(proxmox_query).items()
                   if value != getattr(defaults, key)}
        if filters:
            refresh_url += "?" + urllib.parse.urlencode(filters)
    header = f'''<header class="dashboard-header"><div><p class="eyebrow">Basaltwater web panel</p><h1>{html.escape(title)}</h1>
<dl class="meta"><div><dt>Host</dt><dd><code>{host}</code></dd></div>
<div><dt>System</dt><dd>{system_type}</dd></div>
<div><dt>User</dt><dd>{username}</dd></div></dl></div>
<a class="refresh-link" href="{html.escape(refresh_url, quote=True)}">Refresh dashboard</a></header>'''
    dashboard_sections = [("overview-heading", "System overview")]
    if t3_section:
        dashboard_sections.append(("t3-health-heading", "T3 Code"))
    if proxmox_section:
        dashboard_sections.append(("proxmox-heading", "Proxmox"))
    if filesystem_section:
        dashboard_sections.append(("filesystems-heading", "Mounted storage"))
    if features.prompts:
        dashboard_sections.append(("agent-activity-heading", "Agent activity"))
    if services:
        dashboard_sections.append(("services-heading", "Web services"))
    dashboard_sections.append(("audit-heading", "Security activity"))
    if notification_section:
        dashboard_sections.append(("notifications-heading", "Notifications"))
    if access_rows:
        dashboard_sections.append(("access-heading", "Access"))
    if trust_section:
        dashboard_sections.append(("trust", "Certificate trust"))
    dashboard_sections.append(("maintenance-heading", "Maintenance"))
    section_nav = ('<nav class="catalog-nav" id="dashboard-sections" aria-label="Dashboard sections" tabindex="-1">'
                   '<span>On this page</span><button type="button" aria-controls="dashboard-links">On this page</button>'
                   '<div id="dashboard-links">') + "".join(
        f'<a href="#{anchor}">{label}</a>' for anchor, label in dashboard_sections
    ) + '</div></nav>'
    services_section = ""
    if services:
        cards = f'<p class="count" data-web-summary>{service_count}</p><div class="grid service-grid">{service_cards}</div>'
        services_section = f'''<section aria-labelledby="services-heading">
{render_heading("Web services", "web-services", heading_id="services-heading")}
{refresh_ui.region("web", "Web services", cards, status_model.web_snapshot(web_reading))}</section>'''
    access_section = f'''<section aria-labelledby="access-heading"><div class="section-heading"><div>
{render_heading("Access", "access", heading_id="access-heading")}</div>
<span class="count">{access_label}</span></div>{access_content}</section>''' if access_rows else ""
    body = f'''{section_nav}<section aria-labelledby="overview-heading"><div class="section-heading"><div>
{render_heading("System overview", "dashboard", heading_id="overview-heading")}</div>
<span class="count">Host readings · cached up to 30 seconds</span></div>
{refresh_ui.region("host", "System overview", '<dl class="overview-grid host-overview">' + overview_cards + '</dl>' + pressure_section, status_model.host_snapshot(overview_reading))}</section>
{t3_section}{proxmox_section}{filesystem_section}
{render_agent_activity(state, summary=refresh_ui.agent_summary(state)) if features.prompts else ""}
{services_section}
{audit_section}{notification_section}
{access_section}{'<div id="trust">' + trust_section + '</div>' if trust_section else ""}{action}
'''
    footer = f'<footer><a href="#dashboard-sections">↑ Back to sections</a><span>Authenticated as {username}</span></footer>'
    return render_document(
        title=f"Web panel · {title}",
        style=(_PAGE_STYLE + FILESYSTEM_STYLE + CA_STYLE + (PROXMOX_STYLE if proxmox_section else "")
               + (_ROUTE_ACCESS_STYLE if gateway_routes else "")),
        header=header,
        content=body,
        navigation=state.navigation("dashboard"),
        footer=footer,
    )


class WebPanelHandler(BaseHTTPRequestHandler):
    server_version = "basaltwater-web-panel/1"
    sys_version = ""
    state: WebPanelState

    def setup(self) -> None:
        super().setup()
        self.connection.settimeout(15)

    def _feature_available(self, path: str) -> bool:
        if path in {"/headscale", "/actions/headscale"}:
            return self.state.features().headscale
        if path in {t3_panel.PAIRING_PAGE, t3_panel.PAIRING_ACTION}:
            return self.state.features().t3
        pages = {
            "/github-runner": "github-runner",
            RUNNER_REGISTRATION_ENDPOINT: "github-runner",
            "/agents": "agents", "/agent-tools": "agent-tools", "/agent-inbox": "agent-inbox",
            "/maintenance-agent": "maintenance-agent", "/credentials": "credentials",
            "/publishing": "publishing", PUBLISHING_ACCOUNT_STATUS_PATH: "publishing", PUBLISHING_WORKFLOW_STATUS_PATH: "publishing",
            publishing_rollouts.PATH: "publishing", publishing_rollouts.STATUS_PATH: "publishing",
            publishing_rollouts.RELEASES_ACTION: "publishing",
            publishing_workflow.PATH: "publishing", publishing_workflow.STATUS_PATH: "publishing",
            publishing_workflow.ACTION: "publishing",
            publishing_github.PATH: "publishing", publishing_github.PLAN_PATH: "publishing", publishing_github.ACTION: "publishing",
            PUBLISHING_BUILD_STATUS_PATH: "publishing",
            PUBLISHING_IMPORT_PATH: "publishing", publishing_import.ACTION: "publishing", publishing_releases.ACTION: "publishing",
            publishing_releases.ITCH_CHANNELS_ACTION: "publishing", "/actions/publishing/steam-catalog": "publishing",
            "/admin": "admin", "/shares-data": "shares-data",
            "/actions/data/review": "shares-data", "/actions/data/submit": "shares-data",
            COMPARE_ACTION: "shares-data", VERIFY_ACTION: "shares-data", MEDIA_PATH: "shares-data",
            "/actions/samba/review": "shares-data", "/actions/samba/submit": "shares-data", "/actions/samba/cancel": "shares-data",
            "/actions/shares/review": "shares-data", "/actions/shares/submit": "shares-data", "/actions/shares/cancel": "shares-data",
            "/actions/routines/review": "shares-data", "/actions/routines/submit": "shares-data", "/actions/routines/cancel": "shares-data",
            "/actions/agent-task": "agent-tools", "/actions/agent-task/save": "agent-tools",
            "/actions/agent-tool/prepare": "agent-tools", "/actions/agent-diagnostics": "agents",
            "/actions/agent-inbox": "agent-inbox", "/actions/maintenance-agent": "maintenance-agent",
            "/actions/admin/cancel": "admin",
            "/actions/credentials/identity": "credentials",
            "/actions/credentials/github": "credentials", "/actions/credentials/github-remove": "credentials",
            GITHUB_LOGIN_ACTION: "credentials", GITHUB_CANCEL_ACTION: "credentials", GITHUB_CHECK_ACTION: "credentials",
            GITHUB_LOGIN_STATUS: "credentials",
            GITHUB_REPOSITORIES: "publishing",
            **{"/actions/publishing/" + action: "publishing" for action in PUBLISHING_FIELDS},
        }
        page = pages.get(path)
        if page is None:
            return True
        features = self.state.features()
        if path in {PUBLISHING_IMPORT_PATH, publishing_import.ACTION}:
            return page in features.pages and "butler" in features.tools
        if path == "/actions/admin/cancel":
            return features.admin
        if path in {"/actions/credentials/github", "/actions/credentials/github-remove",
                    GITHUB_LOGIN_ACTION, GITHUB_CANCEL_ACTION, GITHUB_CHECK_ACTION, GITHUB_LOGIN_STATUS,
                    GITHUB_REPOSITORIES} and "gh" not in features.tools:
            return False
        if path == "/actions/publishing/writing-task" and not features.prompts:
            return False
        if path.removeprefix("/actions/publishing/") in STEAM_API_ACTIONS and "steamcmd" not in features.tools:
            return False
        return page in features.pages

    def _send(
        self,
        status: HTTPStatus,
        body: str,
        content_type: str,
        *,
        headers: dict[str, str] | None = None,
    ) -> None:
        payload = body.encode("utf-8")
        self.send_response(status)
        self.send_header("Content-Type", f"{content_type}; charset=utf-8")
        if status != HTTPStatus.NOT_MODIFIED:
            self.send_header("Content-Length", str(len(payload)))
        if not headers or "Cache-Control" not in headers:
            self.send_header("Cache-Control", "no-store")
        script_policy = f"script-src {CA_SCRIPT_CSP} {refresh_ui.SCRIPT_CSP}; connect-src 'self'; " if content_type == "text/html" else ""
        if content_type == "text/html" and self.state.manifest.get("system_type") == "server_proxmox":
            script_policy = f"script-src {CA_SCRIPT_CSP} {PROXMOX_SCRIPT_CSP} {refresh_ui.SCRIPT_CSP}; connect-src 'self'; "
        media_policy = "media-src 'self'; " if content_type == "text/html" and self.path == COMPARE_ACTION else ""
        self.send_header("Content-Security-Policy", f"default-src 'none'; {script_policy}img-src 'self'; {media_policy}style-src 'unsafe-inline'; form-action 'self'; base-uri 'none'; frame-ancestors 'none'")
        self.send_header("Referrer-Policy", "no-referrer")
        self.send_header("X-Content-Type-Options", "nosniff")
        self.send_header("X-Frame-Options", "DENY")
        for name, value in (headers or {}).items():
            self.send_header(name, value)
        try:
            self.end_headers()
            if payload and getattr(self, "command", "") != "HEAD":
                self.wfile.write(payload)
        except (BrokenPipeError, ConnectionResetError):
            # Navigation and hidden-tab suspension cancel passive GETs. A
            # disconnected client needs no response or server traceback.
            self.close_connection = True

    def _trusted_panel_proxy(self) -> bool:
        try:
            if self.request.family != socket.AF_UNIX:
                return False
            _pid, uid, _gid = struct.unpack("3i", self.request.getsockopt(socket.SOL_SOCKET, socket.SO_PEERCRED, 12))
            return uid == pwd.getpwnam("www-data").pw_uid
        except (OSError, KeyError):
            return False

    def _https_operator(self) -> bool:
        return (self._trusted_panel_proxy()
                and self.headers.get_all("X-Basaltwater-User") == [self.state.manifest["username"]]
                and self.state.credential_transport_available()
                and self.headers.get_all("X-Forwarded-Proto") == ["https"])

    def _require_https_operator(self) -> bool:
        valid = self._https_operator()
        if not valid:
            self._send(HTTPStatus.FORBIDDEN, "Authenticated HTTPS panel proxy required\n", "text/plain")
        return valid

    def _local_pairing_browser(self, route: dict[str, Any] | None) -> bool:
        """Check the loopback address and client IP supplied by the admitted proxy."""
        hosts = self.headers.get_all("Host") or []
        addresses = self.headers.get_all("X-Real-IP") or []
        if route is None or len(hosts) != 1 or len(addresses) != 1:
            return False
        host = hosts[0].lower().rstrip(".")
        try:
            if not ipaddress.ip_address(addresses[0]).is_loopback:
                return False
            # With a public certificate, the operator may resolve the gateway's name to loopback.
            if host == "localhost" or host == urllib.parse.urlsplit(route["url"]).hostname:
                return True
            return ipaddress.ip_address(host.removeprefix("[").removesuffix("]")).is_loopback
        except ValueError:
            return False

    def _send_json(self, status: HTTPStatus, value: dict[str, object]) -> None:
        self._send(
            status,
            json.dumps(value, separators=(",", ":")) + "\n",
            "application/json",
        )

    def do_GET(self) -> None:
        try:
            self._get()
        except status_model.StatusBusy:
            self._send(HTTPStatus.SERVICE_UNAVAILABLE, "Status busy; retry shortly\n", "text/plain", headers={"Retry-After": "5"})

    def do_HEAD(self) -> None:
        parsed = urllib.parse.urlsplit(self.path)
        if parsed.path == MEDIA_PATH:
            if self._feature_available(MEDIA_PATH):
                serve_media(self, self.state.data.previews, parsed.query)
            else:
                self.send_error(HTTPStatus.NOT_FOUND)
            return
        self.send_error(HTTPStatus.NOT_IMPLEMENTED, "Unsupported method ('HEAD')")

    def _get(self) -> None:
        parsed = urllib.parse.urlsplit(self.path)
        path = parsed.path
        if path.startswith(status_model.API_PREFIX):
            status_model.serve(self, path.removeprefix(status_model.API_PREFIX), parsed.query)
            return
        # Static assets share the proxy's request budget with navigation and live reads.
        # Only the URL pinned to the current script bytes can be cached across upgrades.
        if self.path == refresh_ui.SCRIPT_URL:
            self._send(HTTPStatus.OK, refresh_ui.SCRIPT, "text/javascript",
                       headers={"Cache-Control": "private, max-age=31536000, immutable"})
            return
        if path == refresh_ui.SCRIPT_PATH and not parsed.query:
            self._send(HTTPStatus.OK, refresh_ui.SCRIPT, "text/javascript")
            return
        if path == "/favicon.svg" and not parsed.query:
            self._send(HTTPStatus.OK, render_favicon(), "image/svg+xml",
                       headers={"Cache-Control": "private, max-age=86400"})
            return
        if path == "/healthz":
            self._send(HTTPStatus.OK, "ok\n", "text/plain")
            return
        if not self._feature_available(path):
            self._send(HTTPStatus.NOT_FOUND, "Feature is not installed on this machine\n", "text/plain")
            return
        if path == MEDIA_PATH:
            serve_media(self, self.state.data.previews, parsed.query)
            return
        if path == "/headscale":
            if not self._require_https_operator():
                return
            if parsed.query:
                self._send(HTTPStatus.BAD_REQUEST, "Invalid Headscale query\n", "text/plain")
                return
            self._send(HTTPStatus.OK, web_panel_headscale.render(self.state, _PAGE_STYLE), "text/html")
            return
        if path == "/shares-data":
            try:
                query = parse_shares_data_query(parsed.query)
            except ValueError:
                self._send(HTTPStatus.BAD_REQUEST, "Invalid Shares & Data view\n", "text/plain")
                return
            self._send(HTTPStatus.OK, render_shares_data(self.state, _PAGE_STYLE, query), "text/html")
            return
        if path == "/storage":
            try:
                view = parse_storage_query(parsed.query)
            except ValueError:
                self._send(HTTPStatus.BAD_REQUEST, "Invalid storage view\n", "text/plain")
                return
            body = (storage_cleanup.render_storage_cleanup(self.state, _PAGE_STYLE) if view == "cleanup"
                    else render_storage_usage(self.state, _PAGE_STYLE, view))
            self._send(HTTPStatus.OK, body, "text/html")
            return
        if path == "/maintenance-agent":
            if parsed.query:
                self._send(HTTPStatus.BAD_REQUEST, "Invalid maintenance query\n", "text/plain")
                return
            self._send(HTTPStatus.OK, render_maintenance(self.state, _PAGE_STYLE), "text/html")
            return
        if path == "/agent-inbox":
            try:
                query = urllib.parse.parse_qs(parsed.query, keep_blank_values=True, max_num_fields=1)
                if set(query) - {"mailbox"} or len(parsed.query) > 256:
                    raise ValueError("Invalid mailbox query")
                recipient = mailbox_name(query.get("mailbox", ["operator"])[0])
            except ValueError:
                self._send(HTTPStatus.BAD_REQUEST, "Invalid mailbox query\n", "text/plain")
                return
            self._send(HTTPStatus.OK, render_inbox(self.state, _PAGE_STYLE, recipient), "text/html")
            return
        if path == "/agents":
            try:
                query = parse_agent_query(parsed.query)
            except ValueError:
                self._send(HTTPStatus.BAD_REQUEST, "Invalid agent view\n", "text/plain")
                return
            summary = "" if query.get("view") == "diagnostics" else refresh_ui.agent_summary(self.state)
            body = render_agents(self.state, _PAGE_STYLE, query, summary=summary)
            self._send(HTTPStatus.OK, body, "text/html")
            return
        if path == t3_panel.PAIRING_PAGE:
            if parsed.query:
                self._send(HTTPStatus.BAD_REQUEST, "Invalid pairing page\n", "text/plain")
            elif self._require_https_operator():
                route = t3_panel.pairing_route(discover_basaltwater_web_services(forwards_only=True))
                body = t3_panel.render_devices(self.state, _PAGE_STYLE, route,
                                              local_browser=self._local_pairing_browser(route))
                self._send(HTTPStatus.OK, body, "text/html")
            return
        if path == "/agent-tools":
            try:
                query = parse_tools_query(parsed.query)
            except ValueError:
                self._send(HTTPStatus.BAD_REQUEST, "Invalid agent tool view\n", "text/plain")
                return
            self._send(HTTPStatus.OK, render_tools(self.state, _PAGE_STYLE, query), "text/html")
            return
        if path == "/admin":
            try:
                query = parse_admin_query(parsed.query)
            except ValueError:
                self._send(HTTPStatus.BAD_REQUEST, "Invalid administration view\n", "text/plain")
                return
            notices = None
            if query.get("view", "actions") == "actions":
                from lib.setup_release_notice import release_notices
                notices = release_notices()
            self._send(HTTPStatus.OK, render_admin(self.state, _PAGE_STYLE, query, release_notices=notices), "text/html")
            return
        if path == "/credentials":
            try:
                query = parse_credentials_query(parsed.query)
            except ValueError:
                self._send(HTTPStatus.BAD_REQUEST, "Invalid account settings view\n", "text/plain")
                return
            page = render_credentials(self.state, _PAGE_STYLE, query, github_sign_in=self._https_operator())
            self._send(HTTPStatus.OK, page, "text/html")
            return
        if path in {GITHUB_LOGIN_STATUS, GITHUB_REPOSITORIES}:
            if not self._require_https_operator():
                return
            if parsed.query:
                self._send(HTTPStatus.BAD_REQUEST, "Invalid GitHub request\n", "text/plain")
                return
            if path == GITHUB_LOGIN_STATUS:
                if not self.state.git_settings.available():
                    self._send(HTTPStatus.FORBIDDEN, "GitHub sign-in requires the VM’s setup account\n", "text/plain")
                    return
                self._send(HTTPStatus.OK, render_github_login(self.state), "text/html")
                return
            if not self.state.status.requests.acquire(blocking=False):
                raise status_model.StatusBusy
            try:
                repositories = self.state.git_settings.github_repositories()
            except (GitSettingsError, GitHubRepositoryLookupError) as exc:
                self._send_json(HTTPStatus.UNPROCESSABLE_ENTITY, {"error": str(exc)})
            except (OSError, RuntimeError, ValueError):
                self._send_json(HTTPStatus.UNPROCESSABLE_ENTITY, {"error": "Could not list repositories. Try again or enter a repository URL."})
            else:
                self._send_json(HTTPStatus.OK, {"repositories": repositories})
            finally:
                self.state.status.requests.release()
            return
        selection = {}
        if path in {"/publishing", PUBLISHING_WORKFLOW_STATUS_PATH} and parsed.query:
            try:
                selection = publishing_navigation.parse_query(parsed.query, workflow_only=path == PUBLISHING_WORKFLOW_STATUS_PATH)
            except ValueError:
                self._send(HTTPStatus.BAD_REQUEST, "Invalid publishing query\n", "text/plain")
                return
        if path == "/publishing":
            https = self.headers.get_all("X-Forwarded-Proto") == ["https"]
            self._send(HTTPStatus.OK, render_publishing(self.state, _PAGE_STYLE, read_only=not https, **selection), "text/html")
            return
        if path in {publishing_workflow.PATH, publishing_workflow.STATUS_PATH}:
            if not self._require_https_operator() or not self._secure_publishing_discovery():
                return
            try:
                group, workspace, tag, scope = publishing_workflow.parse_query(parsed.query)
                if path == publishing_workflow.STATUS_PATH and not workspace:
                    raise ValueError("Choose a prepared release")
            except ValueError:
                self._send(HTTPStatus.BAD_REQUEST, "Invalid release request\n", "text/plain")
                return
            if not self.state.status.requests.acquire(blocking=False):
                raise status_model.StatusBusy
            try:
                body = publishing_workflow.render_request(self.state, _PAGE_STYLE, group, workspace, tag, scope,
                                                           fragment=path == publishing_workflow.STATUS_PATH)
            except (OSError, RuntimeError, ValueError):
                self._send(HTTPStatus.UNPROCESSABLE_ENTITY, "Open the release from its publishing project and try again.\n", "text/plain")
                return
            finally:
                self.state.status.requests.release()
            self._send(HTTPStatus.OK, body, "text/html")
            return
        if path in {publishing_rollouts.PATH, publishing_rollouts.STATUS_PATH}:
            if not self._secure_publishing_discovery():
                return
            try:
                query = urllib.parse.parse_qs(parsed.query, strict_parsing=True, max_num_fields=1)
                if set(query) != {"id"}:
                    raise ValueError("Invalid rollout ID")
                rollout_id = identifier(query["id"][0])
            except ValueError:
                self._send(HTTPStatus.BAD_REQUEST, "Invalid rollout request\n", "text/plain")
                return
            if not self.state.status.requests.acquire(blocking=False):
                raise status_model.StatusBusy
            try:
                details = rollout_details(self.state.publishing, rollout_id)
                if path == publishing_rollouts.PATH:
                    body = publishing_rollouts.render_rollout(self.state, _PAGE_STYLE, details, secure=True)
                else:
                    body = publishing_rollouts.render_status(self.state, details, secure=True)
            except RolloutError:
                self._send(HTTPStatus.NOT_FOUND, "Rollout not found\n", "text/plain")
                return
            except (OSError, RuntimeError, ValueError):
                self._send(HTTPStatus.SERVICE_UNAVAILABLE, "Rollout is temporarily unavailable\n", "text/plain")
                return
            finally:
                self.state.status.requests.release()
            self._send(HTTPStatus.OK, body, "text/html")
            return
        if path == PUBLISHING_IMPORT_PATH:
            if not self._secure_publishing_discovery():
                return
            if parsed.query:
                self._send(HTTPStatus.BAD_REQUEST, "Invalid publishing import query\n", "text/plain")
                return
            self._send(HTTPStatus.OK, publishing_import.render_import(self.state, _PAGE_STYLE), "text/html")
            return
        if path == publishing_github.PATH:
            if not self._require_https_operator():
                return
            try:
                group, service, track = publishing_github.parse_query(parsed.query)
            except ValueError:
                self._send(HTTPStatus.BAD_REQUEST, "Invalid GitHub publishing project query\n", "text/plain")
                return
            tool = service or "gh"
            if tool not in self.state.features().tools:
                self._send(HTTPStatus.NOT_FOUND, "Publishing tool is unavailable\n", "text/plain")
                return
            try:
                body = publishing_github.render_setup(self.state, _PAGE_STYLE, group, service, track)
            except (OSError, RuntimeError, ValueError):
                self._send(HTTPStatus.UNPROCESSABLE_ENTITY, "Open the project from Publishing and try again.\n", "text/plain")
                return
            self._send(HTTPStatus.OK, body, "text/html")
            return
        if path == publishing_github.PLAN_PATH:
            if not self._require_https_operator():
                return
            try:
                group, service, track = publishing_github.parse_query(parsed.query)
                if not group or service or track:
                    raise ValueError("Choose a GitHub project")
                body = publishing_github.render_plan(self.state, _PAGE_STYLE, github_group(self.state.publishing, group))
            except (OSError, RuntimeError, ValueError):
                self._send(HTTPStatus.UNPROCESSABLE_ENTITY, "Open the GitHub project from Publishing and try again.\n", "text/plain")
                return
            self._send(HTTPStatus.OK, body, "text/html")
            return
        if path in {PUBLISHING_ACCOUNT_STATUS_PATH, PUBLISHING_WORKFLOW_STATUS_PATH, PUBLISHING_BUILD_STATUS_PATH}:
            account = path == PUBLISHING_ACCOUNT_STATUS_PATH
            https = self.headers.get_all("X-Forwarded-Proto") == ["https"]
            if (self.headers.get_all("X-Basaltwater-User") != [self.state.manifest["username"]]
                    or account and (os.geteuid() == 0 or not self.state.credential_transport_available() or not https)):
                self._send(HTTPStatus.FORBIDDEN, "Authenticated panel proxy required\n", "text/plain")
            elif parsed.query and not selection:
                self._send(HTTPStatus.BAD_REQUEST, "Invalid publishing status query\n", "text/plain")
            else:
                if not self.state.status.requests.acquire(blocking=False):
                    raise status_model.StatusBusy
                try:
                    if account:
                        body = render_publishing_account_status(self.state)
                    elif path == PUBLISHING_BUILD_STATUS_PATH:
                        body = render_build_jobs(self.state, refresh=True)
                    else:
                        body = render_publishing(self.state, _PAGE_STYLE, workflow_only=True, read_only=not https, **selection)
                except (OSError, RuntimeError, ValueError):
                    raise status_model.StatusBusy from None
                finally:
                    self.state.status.requests.release()
                self._send(HTTPStatus.OK, body, "text/html")
            return
        if path == "/logs":
            try:
                query = parse_diagnostic_query(parsed.query)
            except ValueError:
                self._send(HTTPStatus.BAD_REQUEST, "Invalid diagnostic filters\n", "text/plain")
                return
            if query.service == "t3code.service" and not self.state.features().t3:
                self._send(HTTPStatus.NOT_FOUND, "Feature is not configured on this machine\n", "text/plain")
                return
            self._send(
                HTTPStatus.OK,
                render_diagnostics(
                    query,
                    _PAGE_STYLE,
                    self.state.manifest["host"],
                    navigation=self.state.navigation("logs"),
                    agent_tools=self.state.features().prompts,
                    sources=self.state.diagnostic_sources(),
                ),
                "text/html",
            )
            return
        if path == "/jobs":
            try:
                load = parse_job_query(parsed.query)
            except ValueError:
                self._send(HTTPStatus.BAD_REQUEST, "Invalid scheduled job query\n", "text/plain")
                return
            self._send(
                HTTPStatus.OK,
                render_jobs(
                    load,
                    _PAGE_STYLE,
                    self.state.manifest["host"],
                    navigation=self.state.navigation("jobs"),
                    agent_tools=self.state.features().prompts,
                ),
                "text/html",
            )
            return
        if path == "/github-runner":
            try:
                load = parse_runner_query(parsed.query)
            except ValueError:
                self._send(HTTPStatus.BAD_REQUEST, "Invalid runner query\n", "text/plain")
                return
            self._send(HTTPStatus.OK, render_runner_page(
                load, _PAGE_STYLE, self.state.manifest["host"],
                navigation=self.state.navigation("github-runner"),
                csrf=self.state.csrf_token,
                secure=self.state.credential_transport_available() and self.headers.get("X-Forwarded-Proto", "").lower() == "https",
            ), "text/html")
            return
        if path == "/services":
            try:
                load = _parse_on_demand_query(parsed.query)
            except ValueError:
                self._send(HTTPStatus.BAD_REQUEST, "Invalid local service query\n", "text/plain")
                return
            self._send(HTTPStatus.OK, render_service_status(self.state, load), "text/html")
            return
        if path != "/":
            self._send(HTTPStatus.NOT_FOUND, "Not found\n", "text/plain")
            return
        if self.state.manifest["system_type"] == "server_proxmox":
            try:
                proxmox_query = parse_proxmox_query(parsed.query)
            except (UnicodeError, ValueError):
                self._send(HTTPStatus.BAD_REQUEST, "Invalid Proxmox filters\n", "text/plain")
                return
            body = render_page(self.state, proxmox_query=proxmox_query)
        else:
            body = render_page(self.state)
        self._send(HTTPStatus.OK, body, "text/html")

    def do_POST(self) -> None:
        parsed = urllib.parse.urlsplit(self.path)
        path = parsed.path
        if path == RUNNER_REGISTRATION_ENDPOINT:
            self._handle_runner_registration(parsed.query)
            return
        if path == WEB_PANEL_NOTIFICATION_ENDPOINT:
            self._handle_notification_ingest()
            return
        agent_paths = {"/actions/agent-task/save", "/actions/agent-task", "/actions/agent-diagnostics", "/actions/agent-tool/prepare"}
        admin_paths = {"/actions/admin/cancel", "/actions/headscale"}
        data_paths = {"/actions/data/review", "/actions/data/submit", COMPARE_ACTION, VERIFY_ACTION}
        samba_paths = {"/actions/samba/review", "/actions/samba/submit", "/actions/samba/cancel"}
        share_paths = {"/actions/shares/review", "/actions/shares/submit", "/actions/shares/cancel"}
        routine_paths = {"/actions/routines/review", "/actions/routines/submit", "/actions/routines/cancel"}
        credential_paths = {"/actions/credentials/identity", "/actions/credentials/github", "/actions/credentials/github-remove",
                            GITHUB_LOGIN_ACTION, GITHUB_CANCEL_ACTION, GITHUB_CHECK_ACTION}
        publishing_paths = {"/actions/publishing/" + action for action in PUBLISHING_FIELDS}
        maintenance_paths = {"/actions/maintenance-agent", "/actions/agent-inbox"}
        storage_paths = {"/actions/storage-scan", storage_cleanup.ACTION}
        publishing_read_paths = {publishing_releases.ACTION, publishing_releases.ITCH_CHANNELS_ACTION, publishing_rollouts.RELEASES_ACTION,
                                 "/actions/publishing/steam-catalog"}
        github_publishing_paths = {publishing_github.ACTION, publishing_workflow.ACTION}
        if path not in storage_paths | agent_paths | admin_paths | data_paths | samba_paths | share_paths | routine_paths | credential_paths | publishing_paths | maintenance_paths | github_publishing_paths | {publishing_import.ACTION, t3_panel.PAIRING_ACTION} | publishing_read_paths:
            self._send(HTTPStatus.NOT_FOUND, "Not found\n", "text/plain")
            return
        if parsed.query:
            self._send(HTTPStatus.BAD_REQUEST, "Invalid action query\n", "text/plain")
            return
        if not self._feature_available(path):
            self._send(HTTPStatus.NOT_FOUND, "Feature is not installed on this machine\n", "text/plain")
            return
        if path in github_publishing_paths and not self._require_https_operator():
            return
        if path == publishing_workflow.ACTION and not self._secure_publishing_discovery():
            return
        if path in {"/actions/headscale", t3_panel.PAIRING_ACTION}:
            if not self._require_https_operator():
                return
            if (self.headers.get_all("Content-Type") != ["application/x-www-form-urlencoded"]
                    or self.headers.get_all("Transfer-Encoding") is not None
                    or len(self.headers.get_all("Content-Length") or []) != 1):
                self._send(HTTPStatus.BAD_REQUEST, "Invalid request form\n", "text/plain")
                return
        try:
            length = int(self.headers.get("Content-Length", "0"))
        except ValueError:
            length = -1
        request_limit = _MAX_REQUEST_BYTES
        if path == t3_panel.PAIRING_ACTION:
            request_limit = t3_panel.PAIRING_MAX_BYTES
        elif path in publishing_paths:
            # Percent encoding can triple a 64 KiB draft before transport.
            request_limit = 256 * 1024
        elif path in {"/actions/agent-task/save", "/actions/agent-inbox", "/actions/data/review", VERIFY_ACTION, COMPARE_ACTION}:
            # Allow encoded paths, batches and textarea line breaks (%0D%0A) up to the proxy limit.
            request_limit = 32 * 1024
        if not 0 <= length <= request_limit:
            self._send(HTTPStatus.REQUEST_ENTITY_TOO_LARGE, "Invalid request\n", "text/plain")
            return
        field_limit = {"/actions/shares/review": 72, "/actions/agent-task/save": 48,
                       "/actions/publishing/project": len(PUBLISHING_FIELDS["project"]) + 1,
                       "/actions/publishing/rollout-start": len(PUBLISHING_FIELDS["rollout-start"]) + 1 + MAX_ITCH_CHANNELS + MAX_STEAM_DEPOTS,
                       publishing_import.ACTION: len(publishing_import.FIELDS) + 1,
                       publishing_github.ACTION: len(publishing_github.FIELDS) + 1,
                       publishing_workflow.ACTION: len(publishing_workflow.FIELDS) + 1,
                       t3_panel.PAIRING_ACTION: 3}.get(path, 18)
        try:
            values = urllib.parse.parse_qs(
                self.rfile.read(length).decode("utf-8", errors="strict"),
                keep_blank_values=True,
                max_num_fields=field_limit,
            )
        except (UnicodeDecodeError, ValueError):
            self._send(HTTPStatus.BAD_REQUEST, "Invalid request\n", "text/plain")
            return
        if len(values.get("csrf", [])) != 1 or not secrets.compare_digest(
            values["csrf"][0].encode("utf-8"), self.state.csrf_token.encode("utf-8"),
        ):
            self._send(HTTPStatus.FORBIDDEN, "Invalid request\n", "text/plain")
            return
        if path == t3_panel.PAIRING_ACTION:
            self._handle_t3_pairing(values)
            return
        if path == "/actions/headscale":
            if any(len(entries) != 1 for entries in values.values()):
                self._send(HTTPStatus.BAD_REQUEST, "Invalid Headscale form\n", "text/plain")
                return
            try:
                web_panel_headscale.submit({key: entries[0] for key, entries in values.items() if key != "csrf"})
            except (OSError, ValueError, RuntimeError):
                self._send(HTTPStatus.CONFLICT, "Request was not confirmed. Inspect requests and enrolled nodes before starting a fresh verified registration.\n", "text/plain")
                return
            self._send(HTTPStatus.SEE_OTHER, "", "text/plain", headers={"Location": "/admin?view=requests"})
            return
        if path == publishing_import.ACTION:
            self._handle_publishing_import(values)
            return
        if path == publishing_github.ACTION:
            self._handle_github_project(values)
            return
        if path == publishing_workflow.ACTION:
            self._handle_github_project(values, release=True)
            return
        if path in publishing_read_paths:
            self._handle_publishing_lookup(path, values)
            return
        if path == "/actions/storage-scan":
            try:
                mode, view = parse_storage_scan(values)
            except ValueError:
                self._send(HTTPStatus.BAD_REQUEST, "Invalid storage request\n", "text/plain")
                return
            self.state.storage_diagnostics.start(mode=mode)
            target = "/storage" if view == "areas" else f"/storage?view={view}"
            self._send(HTTPStatus.SEE_OTHER, "", "text/plain", headers={"Location": target})
            return
        if path == storage_cleanup.ACTION:
            try:
                fields = storage_cleanup.parse_cleanup_action(values)
            except ValueError as exc:
                body = storage_cleanup.render_storage_cleanup(self.state, _PAGE_STYLE, error=str(exc))
                self._send(HTTPStatus.BAD_REQUEST, body, "text/html")
                return
            try:
                self.state.storage_cleanup.start(fields, diagnostics=self.state.storage_diagnostics,
                    managed=fields["command"] == "managed" and self.state.features().maintenance)
            except (ValueError, RuntimeError) as exc:
                message = str(exc) if isinstance(exc, ValueError) else "Could not start cleanup. Refresh status and try again."
                body = storage_cleanup.render_storage_cleanup(self.state, _PAGE_STYLE, error=message)
                self._send(HTTPStatus.CONFLICT, body, "text/html")
                return
            self._send(HTTPStatus.SEE_OTHER, "", "text/plain", headers={"Location": storage_cleanup.URL})
            return
        if path in agent_paths:
            self._handle_agent_action(path, values)
            return
        if path in maintenance_paths:
            if any(len(entries) != 1 for entries in values.values()):
                self._send(HTTPStatus.BAD_REQUEST, "Invalid agent settings request\n", "text/plain")
                return
            submitted = {key: entries[0] for key, entries in values.items() if key != "csrf"}
            try:
                if path.endswith("maintenance-agent"):
                    maintenance_action(submitted)
                else:
                    inbox_action(self.state, submitted)
            except (OSError, RuntimeError, ValueError) as exc:
                body = render_maintenance(self.state, _PAGE_STYLE, error=str(exc), submitted=submitted) if path.endswith("maintenance-agent") else render_inbox(self.state, _PAGE_STYLE, error=str(exc), submitted=submitted)
                self._send(HTTPStatus.UNPROCESSABLE_ENTITY, body, "text/html")
                return
            self.send_response(HTTPStatus.SEE_OTHER)
            if path.endswith("maintenance-agent"):
                location = "/maintenance-agent"
                if submitted.get("submit") in {"hold", "release"}:
                    location += "#restart-hold-heading"
            else:
                location = "/agent-inbox?mailbox=" + urllib.parse.quote(submitted.get("recipient", "operator"), safe="")
            self.send_header("Location", location)
            self.send_header("Cache-Control", "no-store")
            self.end_headers()
            return
        if path in admin_paths:
            self._handle_admin_cancel(values)
            return
        if path in data_paths:
            if path == COMPARE_ACTION:
                self._handle_data_comparison(values)
            else:
                self._handle_data_action(path, values)
            return
        if path in samba_paths:
            self._handle_samba_action(path, values)
            return
        if path in share_paths:
            self._handle_share_action(path, values)
            return
        if path in routine_paths:
            self._handle_routine_action(path, values)
            return
        if path in credential_paths:
            self._handle_credential_action(path, values)
            return
        if path in publishing_paths:
            self._handle_publishing_action(path, values)
            return

    def _handle_t3_pairing(self, values: dict[str, list[str]]) -> None:
        if (set(values) != {"csrf", "nonce", "device"} or any(len(items) != 1 for items in values.values())
                or values["device"][0] not in {"browser", "other"}):
            self._send(HTTPStatus.BAD_REQUEST, "Invalid T3 device pairing request\n", "text/plain")
            return
        pairing = self.state.t3_pairing
        if not pairing.consume_nonce(values["nonce"][0]):
            self._send(HTTPStatus.FORBIDDEN, "Pairing form expired. Return to T3 Code devices to try again.\n", "text/plain")
            return
        route = t3_panel.pairing_route(discover_basaltwater_web_services(forwards_only=True))
        if route is None:
            self._send(HTTPStatus.SERVICE_UNAVAILABLE, t3_panel.render_devices(self.state, _PAGE_STYLE, None), "text/html")
            return
        device = values["device"][0]
        local_browser = self._local_pairing_browser(route)
        if route.get("access_scope") == "host" and (device != "browser" or not local_browser):
            body = t3_panel.render_devices(self.state, _PAGE_STYLE, route, local_browser=local_browser,
                                          error="This request needs a T3 HTTPS route that the device can reach.")
            self._send(HTTPStatus.FORBIDDEN, body, "text/html")
            return
        if not pairing.allow_request("panel"):
            body = t3_panel.render_devices(self.state, _PAGE_STYLE, route, local_browser=local_browser,
                                          error="Too many pairing requests. Try again in a minute.")
            self._send(HTTPStatus.TOO_MANY_REQUESTS, body, "text/html", headers={"Retry-After": "60"})
            return
        try:
            result = pairing.issue("t3code", route["url"], upstream=route["upstream"])
        except (PairingError, ValueError, RecursionError):
            body = t3_panel.render_devices(self.state, _PAGE_STYLE, route, local_browser=local_browser,
                                          error="Could not create a pairing link. Check T3 service diagnostics and try again.")
            self._send(HTTPStatus.BAD_GATEWAY, body, "text/html")
            return
        body = t3_panel.render_devices(self.state, _PAGE_STYLE, route, local_browser=local_browser,
                                      pairing=result, device=device)
        self._send(HTTPStatus.OK, body, "text/html")

    def _handle_runner_registration(self, query: str) -> None:
        if not self._feature_available(RUNNER_REGISTRATION_ENDPOINT):
            self._send(HTTPStatus.NOT_FOUND, "Feature is not installed on this machine\n", "text/plain")
            return
        if (os.geteuid() == 0 or not self.state.credential_transport_available()
                or self.headers.get("X-Forwarded-Proto", "").lower() != "https"
                or self.headers.get("X-Basaltwater-User") != self.state.manifest["username"]):
            self._send(HTTPStatus.FORBIDDEN, "Authenticated HTTPS required for runner registration\n", "text/plain")
            return
        if query or self.headers.get("Transfer-Encoding"):
            self._send(HTTPStatus.BAD_REQUEST, "Invalid registration request\n", "text/plain")
            return
        content_type = self.headers.get("Content-Type", "").partition(";")[0].strip().lower()
        if content_type != "application/x-www-form-urlencoded":
            self._send(HTTPStatus.UNSUPPORTED_MEDIA_TYPE, "Expected a registration form\n", "text/plain")
            return
        lengths = self.headers.get_all("Content-Length", [])
        if (len(lengths) != 1 or len(lengths[0]) > 5 or not lengths[0].isascii()
                or not lengths[0].isdigit() or not 0 < int(lengths[0]) <= RUNNER_REQUEST_LIMIT):
            self._send(HTTPStatus.REQUEST_ENTITY_TOO_LARGE, "Invalid registration request\n", "text/plain")
            return
        try:
            self.connection.settimeout(10)
            length = int(lengths[0])
            body = self.rfile.read(length)
            if len(body) != length:
                raise ValueError("Incomplete registration form")
            values = urllib.parse.parse_qs(body.decode("utf-8", errors="strict"), keep_blank_values=True,
                                          strict_parsing=True, max_num_fields=2, errors="strict")
            if set(values) != {"csrf", "token"} or any(len(entries) != 1 for entries in values.values()):
                raise ValueError("Invalid registration fields")
        except (OSError, UnicodeError, ValueError):
            self._send(HTTPStatus.BAD_REQUEST, "Invalid registration request\n", "text/plain")
            return
        if not secrets.compare_digest(values["csrf"][0].encode("utf-8"), self.state.csrf_token.encode("utf-8")):
            self._send(HTTPStatus.FORBIDDEN, "Invalid request\n", "text/plain")
            return
        try:
            token = validate_runner_registration_token(values["token"][0].encode("utf-8"))
            submit_registration(token)
        except (OSError, RuntimeError, ValueError) as exc:
            self._send(HTTPStatus.UNPROCESSABLE_ENTITY, render_runner_page(
                True, _PAGE_STYLE, self.state.manifest["host"], navigation=self.state.navigation("github-runner"),
                csrf=self.state.csrf_token, secure=True,
                error=registration_error_message(exc),
            ), "text/html")
            return
        self._send(HTTPStatus.SEE_OTHER, "", "text/plain", headers={"Location": "/github-runner?load=1"})

    def _secure_publishing_discovery(self) -> bool:
        if (os.geteuid() == 0 or not self.state.credential_transport_available()
                or self.headers.get_all("X-Forwarded-Proto") != ["https"]
                or self.headers.get_all("X-Basaltwater-User") != [self.state.manifest["username"]]):
            self._send(HTTPStatus.FORBIDDEN, "Authenticated HTTPS panel required for publishing discovery\n", "text/plain")
            return False
        return True

    def _handle_publishing_import(self, values: dict[str, list[str]]) -> None:
        if not self._secure_publishing_discovery():
            return
        if set(values) - {"csrf", *publishing_import.FIELDS} or any(len(entries) != 1 for entries in values.values()):
            self._send(HTTPStatus.BAD_REQUEST, "Invalid publishing import form\n", "text/plain")
            return
        if not self.state.status.requests.acquire(blocking=False):
            self._send(HTTPStatus.SERVICE_UNAVAILABLE, "The panel is busy. Try this request again.\n", "text/plain")
            return
        try:
            content, saved = publishing_import.import_action(
                self.state, {key: entries[0] for key, entries in values.items() if key != "csrf"},
            )
        except ValueError:
            self._send(HTTPStatus.BAD_REQUEST, "Invalid publishing import settings\n", "text/plain")
            return
        finally:
            self.state.status.requests.release()
        if saved:
            self._send(HTTPStatus.SEE_OTHER, "", "text/plain", headers={"Location": publishing_navigation.record_href("project-" + saved)})
            return
        self._send(HTTPStatus.OK, publishing_import.render_import(self.state, _PAGE_STYLE, content), "text/html")

    def _handle_github_project(self, values: dict[str, list[str]], *, release: bool = False) -> None:
        page = publishing_workflow if release else publishing_github
        if set(values) - {"csrf", *page.FIELDS} or any(len(entries) != 1 for entries in values.values()):
            self._send(HTTPStatus.BAD_REQUEST, "Invalid GitHub publishing project form\n", "text/plain")
            return
        if not self.state.status.requests.acquire(blocking=False):
            self._send(HTTPStatus.SERVICE_UNAVAILABLE, "The panel is busy. Try this request again.\n", "text/plain")
            return
        try:
            body, location = page.action(self.state, _PAGE_STYLE,
                                         {key: entries[0] for key, entries in values.items() if key != "csrf"})
        except (KeyError, OSError, RuntimeError, ValueError):
            self._send(HTTPStatus.UNPROCESSABLE_ENTITY, "Open the project from Publishing and try again.\n", "text/plain")
            return
        finally:
            self.state.status.requests.release()
        if location:
            self._send(HTTPStatus.SEE_OTHER, "", "text/plain", headers={"Location": location})
        else:
            self._send(HTTPStatus.OK, body, "text/html")

    def _handle_publishing_action(self, path: str, values: dict[str, list[str]]) -> None:
        if (os.geteuid() == 0 or not self.state.credential_transport_available()
                or self.headers.get_all("X-Forwarded-Proto") != ["https"]
                or self.headers.get_all("X-Basaltwater-User") != [self.state.manifest["username"]]):
            self._send(HTTPStatus.FORBIDDEN, "Authenticated HTTPS panel required for publishing changes\n", "text/plain")
            return
        action = path.rsplit("/", 1)[-1]
        if action == "track-save" and "itch" in values:
            channels = values["itch"]
            try:
                if len(channels) > MAX_ITCH_CHANNELS:
                    raise ValueError("Too many channels")
                itch = " ".join(identifier(channel) for channel in channels)
            except ValueError:
                self._send(HTTPStatus.BAD_REQUEST, "Choose valid itch.io channels\n", "text/plain")
                return
            values = {**values, "itch": [itch]}
        dynamic_prefix = {"prepare-depots": "depot_", "rollout-start": "archive."}.get(action)
        fields = {key for key in values if not dynamic_prefix or not key.startswith(dynamic_prefix)}
        if fields - {"csrf", *PUBLISHING_FIELDS[action]} or any(len(entries) != 1 for entries in values.values()):
            self._send(HTTPStatus.BAD_REQUEST, "Invalid publishing action\n", "text/plain")
            return
        steam_lookup = action in STEAM_LOOKUPS
        picked_release = action == "prepare-depots" or action == "prepare" and "archive" in values
        remember_lookup = action == "rollout-start" and values.get("remember") == ["yes"]
        if (steam_lookup or remember_lookup) and not self.state.status.requests.acquire(blocking=False):
            self._send(HTTPStatus.SERVICE_UNAVAILABLE, "The panel is busy. Try this request again.\n", "text/plain")
            return
        submitted_run = submitted_release = ""
        try:
            if steam_lookup and "run" in values:
                submitted_run = identifier(values["run"][0])
            if action == "steam-beta-check" and "release" in values:
                submitted_release = identifier(values["release"][0])
            result = publishing_action(self.state, action, {key: entries[0] for key, entries in values.items() if key != "csrf"})
        except (KeyError, OSError, RuntimeError, ValueError, http.client.HTTPException, subprocess.SubprocessError) as exc:
            if action == "rollout-start" and "track" in values:
                version = values.get("version", [""])[0]
                picker = "source_revision" in values
                message = str(exc) if isinstance(exc, RolloutError) else "Could not start preparation. Check the saved destinations and try again."
                archives = {key: entry[0] for key, entry in values.items() if key.startswith("archive.")}
                retry_lookup = bool(archives) and not remember_lookup and self.state.status.requests.acquire(blocking=False)
                try:
                    body = publishing_rollouts.render_track_releases(
                        self.state, _PAGE_STYLE, values["track"][0], error=message,
                        tag=version if picker else "", retry_version=None if picker else version,
                        submitted=archives if remember_lookup or retry_lookup else None, remember=remember_lookup,
                    )
                except (OSError, RuntimeError, ValueError):
                    pass
                else:
                    self._send(HTTPStatus.UNPROCESSABLE_ENTITY, body, "text/html")
                    return
                finally:
                    if retry_lookup:
                        self.state.status.requests.release()
            if action.startswith("rollout-") and "rollout" in values:
                try:
                    details = rollout_details(self.state.publishing, values["rollout"][0])
                except (OSError, RuntimeError, ValueError):
                    pass
                else:
                    message = str(exc) if isinstance(exc, RolloutError) else "Could not complete the rollout action. Review the destinations and try again."
                    body = publishing_rollouts.render_rollout(self.state, _PAGE_STYLE, details, secure=True, error=message)
                    self._send(HTTPStatus.UNPROCESSABLE_ENTITY, body, "text/html")
                    return
            if action in {"group-save", "track-save"} or (action == "project" and values.get("provider", [""])[0] in {"steamcmd", "butler"}):
                fields = {key: entry[0] for key, entry in values.items() if key != "csrf"}
                feedback = publishing_save_feedback(action, fields, exc)
            elif action == "itch-key":
                feedback = {"account_error": "Could not verify and save the itch.io key. Check the key and VM connection to itch.io, and wait for any active Butler operation to finish before retrying."}
            elif action == "steam-api":
                feedback = {"account_error": "Could not save the Steamworks key. Check the key format and wait for any active Steam operation to finish."}
            elif action == "login-input":
                feedback = {"account_error": "Could not submit the sign-in response. Check the active prompt and try again."}
            elif steam_lookup:
                feedback = {"error": "Could not check Steamworks. Verify the publisher key has access to this AppID, check the destination and wait for any active Steam operation to finish. Steamworks Builds & Betas is available from Publish history.",
                            "run_id": submitted_run, "open_release_id": submitted_release}
            elif isinstance(exc, ReleaseTrackChanged):
                feedback = {"error": str(exc)}
            elif picked_release:
                feedback = {"error": "Could not queue the selected GitHub archive. Check whether a preparation is already in progress or the destination changed, then browse releases again."}
                if values.get("remember", [""])[0]:
                    feedback["error"] = ("Could not save the archive selection and queue preparation. Check for an active preparation, "
                                         "then browse releases again. Use a distinct filename per depot or prepare the selection once.")
                try:
                    body = publishing_releases.render_releases(self.state, _PAGE_STYLE, values["project"][0],
                        tag=values.get("tag", [""])[0], track_id=values.get("track", [""])[0], error=feedback["error"])
                except (KeyError, OSError, RuntimeError, ValueError):
                    pass
                else:
                    self._send(HTTPStatus.UNPROCESSABLE_ENTITY, body, "text/html")
                    return
            elif action == "prepare-retry":
                feedback = {"error": "Could not retry the selected archive. Wait for any active preparation to finish. If the destination changed, browse its releases again."}
            elif isinstance(exc, BetaReviewExpired):
                feedback = {"beta_review_error": values["release"][0]}
            elif isinstance(exc, RolloutError):
                feedback = {"error": str(exc)}
            elif isinstance(exc, PublishingBusy) and action in {"reconcile", "release-confirm", "itch-allow-retry"}:
                body = render_publishing(self.state, _PAGE_STYLE,
                    error="Wait for the active storefront operation to finish. Check the storefront again before recording the outcome.",
                    run_id=values.get("run", [""])[0], view="releases" if action == "release-confirm" else "history")
                self._send(HTTPStatus.CONFLICT, body, "text/html")
                return
            else:
                feedback = {"error": "The publishing action could not complete. Check the selected project's configuration, review status, time window and saved operation history. Authentication inputs are never echoed; re-enter them to retry."}
            if set(feedback) == {"error"}:
                for field, screen in (("artifact", "build"), ("run", "run"), ("release", "release"), ("track", "publishing-track"),
                                      ("group", "publishing-project"), ("id", "destination-settings"),
                                      ("job", "job"), ("draft", "draft")):
                    if action not in {"login-input", "login-cancel"} and field in values and values[field][0]:
                        try:
                            key = identifier(values[field][0])
                            where = publishing_navigation.record_href(screen + "-" + key)
                            feedback.update(publishing_navigation.parse_query(urllib.parse.urlsplit(where).query))
                            if field == "release":
                                feedback["open_release_id"] = key
                        except ValueError:
                            pass
                        break
                else:
                    if action in {"login", "logout", "login-cancel"}:
                        feedback["view"] = "accounts"
            self._send(HTTPStatus.UNPROCESSABLE_ENTITY, render_publishing(self.state, _PAGE_STYLE, **feedback), "text/html")
            return
        finally:
            if steam_lookup or remember_lookup:
                self.state.status.requests.release()
        if action in {"writing-task", "export"}:
            if action == "writing-task":
                self._send(HTTPStatus.OK, render_agents(self.state, _PAGE_STYLE, {}, submitted=result, prepared=True), "text/html")
            else:
                self._send_json(HTTPStatus.OK, result)
            return
        self.send_response(HTTPStatus.SEE_OTHER)
        if result is not None and "rollout" in result:
            location = publishing_rollouts.rollout_href(result["rollout"])
        elif result is not None and "fragment" in result:
            location = publishing_navigation.record_href(result["fragment"])
        elif result is not None:
            run_id = result["run"]
            location = publishing_navigation.record_href("run-" + run_id)
        elif action in {"itch-key", "steam-api", "login", "login-input", "login-cancel", "logout"}:
            location = publishing_navigation.href("accounts")
        elif action in {"itch-preview", "steam-preview"}:
            location = publishing_navigation.record_href("build-" + values["artifact"][0])
        else:
            location = "/publishing"
        self.send_header("Location", location)
        self.send_header("Cache-Control", "no-store")
        self.end_headers()

    def _handle_publishing_lookup(self, path: str, values: dict[str, list[str]]) -> None:
        if not self._secure_publishing_discovery():
            return
        catalog = path == "/actions/publishing/steam-catalog"
        browse = path == publishing_releases.ACTION
        track_browse = path == publishing_rollouts.RELEASES_ACTION
        fields = {"csrf"} if catalog else {"csrf", "track" if track_browse else "project"}
        allowed = fields | ({"tag", "track"} if browse else {"tag", "recheck"} if track_browse else set())
        if (not fields <= set(values) <= allowed or any(len(entries) != 1 for entries in values.values())
                or ("recheck" in values and (values["recheck"] != ["yes"] or not values.get("tag", [""])[0].strip()))):
            self._send(HTTPStatus.BAD_REQUEST, "Choose a release track\n" if track_browse else "Choose a publishing destination\n", "text/plain")
            return
        if not self.state.status.requests.acquire(blocking=False):
            self._send(HTTPStatus.SERVICE_UNAVAILABLE, "The panel is busy. Try this request again.\n", "text/plain")
            return
        try:
            if catalog:
                from lib.publishing_steam import partner_apps

                if "steamcmd" not in self.state.features().tools:
                    raise ValueError("SteamCMD is not installed.")
                apps = partner_apps(self.state.publishing)
                error = "" if apps else "Steamworks returned no apps for this publisher key."
                page = render_publishing(self.state, _PAGE_STYLE, view="new-destination", storefront="steamcmd", steam_catalog=apps, error=error)
            elif browse:
                page = publishing_releases.render_releases(self.state, _PAGE_STYLE, values["project"][0],
                                                           tag=values.get("tag", [""])[0],
                                                           track_id=identifier(values["track"][0]) if "track" in values else "")
            elif track_browse:
                page = publishing_rollouts.render_track_releases(self.state, _PAGE_STYLE, values["track"][0],
                                                                 tag=values.get("tag", [""])[0].strip(), recheck="recheck" in values)
            else:
                page = publishing_releases.render_itch_channels(self.state, _PAGE_STYLE, values["project"][0])
        except (KeyError, OSError, RuntimeError, ValueError, http.client.HTTPException) as exc:
            message = ("Could not list Steam apps. Check the saved Steamworks publisher key in Accounts." if catalog
                       else str(exc) if isinstance(exc, (ReleaseTrackChanged, RolloutError))
                       else "Could not load the release track. Return to Projects and try again." if track_browse
                       else "Could not load the publishing destination. Return to Projects and try again.")
            self._send(HTTPStatus.UNPROCESSABLE_ENTITY, render_publishing(self.state, _PAGE_STYLE, error=message), "text/html")
            return
        finally:
            self.state.status.requests.release()
        self._send(HTTPStatus.OK, page, "text/html")

    def _handle_credential_action(self, path: str, values: dict[str, list[str]]) -> None:
        if path in {GITHUB_LOGIN_ACTION, GITHUB_CANCEL_ACTION, GITHUB_CHECK_ACTION}:
            if not self._require_https_operator():
                return
            if set(values) != {"csrf"} or len(values["csrf"]) != 1:
                self._send(HTTPStatus.BAD_REQUEST, "Invalid GitHub sign-in action\n", "text/plain")
                return
            try:
                if path == GITHUB_LOGIN_ACTION:
                    self.state.git_settings.start_github_login()
                elif path == GITHUB_CHECK_ACTION:
                    self.state.git_settings.check_github_login()
                elif self.state.git_settings.available():
                    self.state.git_settings.github_login.cancel()
            except GitSettingsError as exc:
                error = str(exc)
            except (OSError, RuntimeError, ValueError):
                error = "Check that GitHub CLI (gh) is installed and runnable by the setup account."
            else:
                self._send(HTTPStatus.SEE_OTHER, "", "text/plain", headers={"Location": "/credentials#github-token"})
                return
            heading = {
                GITHUB_LOGIN_ACTION: "Could not start GitHub sign-in",
                GITHUB_CANCEL_ACTION: "Could not cancel GitHub sign-in",
                GITHUB_CHECK_ACTION: "Could not check GitHub access",
            }[path]
            page = render_credentials(self.state, _PAGE_STYLE, {}, github_sign_in=True, error=error, error_heading=heading)
            self._send(HTTPStatus.UNPROCESSABLE_ENTITY, page, "text/html")
            return
        action = path.rsplit("/", 1)[-1]
        fields = {"identity": {"csrf", "name", "email"}, "github": {"csrf", "token"}, "github-remove": {"csrf", "confirmation"}}
        if set(values) != fields[action] or any(len(entries) != 1 for entries in values.values()):
            self._send(HTTPStatus.BAD_REQUEST, "Invalid account settings action\n", "text/plain")
            return
        if action != "identity" and (
            not self.state.credential_transport_available() or self.headers.get("X-Forwarded-Proto", "").lower() != "https"
        ):
            self._send(HTTPStatus.FORBIDDEN, "Secure transport required for credential changes\n", "text/plain")
            return
        try:
            if action == "identity":
                self.state.git_settings.set_identity(values["name"][0], values["email"][0])
            elif action == "github":
                if len(values["token"][0]) > 8192:
                    raise ValueError("GitHub token exceeds the size limit")
                self.state.git_settings.set_github_token(values["token"][0])
            else:
                if values["confirmation"] != ["remove"]:
                    raise ValueError("Confirm removal of the stored entry")
                self.state.git_settings.remove_github_token()
        except (OSError, RuntimeError, ValueError, subprocess.SubprocessError):
            # Submitted secrets and command output must never reach a response.
            errors = {
                "identity": "Check the name for angle brackets or extra spaces and enter a valid email address. If both look right, check Git and account file permissions, then retry.",
                "github": "Use a non-empty single-line token. Check Git/GitHub CLI installation and account file permissions. Existing tokens are never shown; re-enter a token to retry.",
                "github-remove": "Confirm removal and check credential file ownership, mode 0600, and symlinks, then retry.",
            }
            self._send(HTTPStatus.UNPROCESSABLE_ENTITY, render_credentials(
                self.state, _PAGE_STYLE, {}, error=errors[action], github_sign_in=self._https_operator(),
                identity_draft=(values["name"][0], values["email"][0]) if action == "identity" else None,
                failed_token_action=action if action != "identity" else "",
                error_heading="Could not save commit identity" if action == "identity" else "Settings could not be saved"), "text/html")
            return
        self.send_response(HTTPStatus.SEE_OTHER)
        self.send_header("Location", "/credentials?saved=" + {"identity": "identity", "github": "github", "github-remove": "removed"}[action])
        self.send_header("Cache-Control", "no-store")
        self.end_headers()

    def _handle_data_comparison(self, values: dict[str, list[str]]) -> None:
        if "csrf" not in values or any(len(entries) != 1 for entries in values.values()):
            self._send(HTTPStatus.BAD_REQUEST, "Invalid comparison request\n", "text/plain")
            return
        fields = {key: entries[0] for key, entries in values.items() if key != "csrf"}
        if not valid_comparison_fields(fields):
            self._send(HTTPStatus.BAD_REQUEST, "Invalid comparison request\n", "text/plain")
            return
        try:
            result = self.state.data.previews.prepare(fields)
        except (ValueError, OSError, RuntimeError) as exc:
            message = (str(exc) if isinstance(exc, RecoveryRequestUnconfirmed) else
                       "The versions could not be loaded. Reload the findings and check the task’s mounts. File recovery is still available.")
            body = render_shares_data(self.state, _PAGE_STYLE, {"view": "scrubs"}, error=message)
            self._send(HTTPStatus.UNPROCESSABLE_ENTITY, body, "text/html")
            return
        body = render_shares_data(self.state, _PAGE_STYLE, {"view": "scrubs"},
                                  review=render_comparison(fields, result, self.state.csrf_token))
        self._send(HTTPStatus.OK, body, "text/html", headers={"X-Accel-Buffering": "no"})

    def _handle_data_action(self, path: str, values: dict[str, list[str]]) -> None:
        reviewing = path.endswith("/review")
        verifying = path == VERIFY_ACTION
        batch = (reviewing or verifying) and "items" in values
        expected = ({"action", "directory", "database", "file", "backup", "finding"} if reviewing or verifying
                    else {"ticket", "confirmation"})
        if batch:
            expected = {"action", "directory", "database", "items"}
        if (set(values) != expected | {"csrf"}
                or any(len(entries) != 1 for key, entries in values.items() if not (batch and key == "items"))):
            self._send(HTTPStatus.BAD_REQUEST, "Invalid recovery action\n", "text/plain")
            return
        csrf = f'<input type="hidden" name="csrf" value="{html.escape(self.state.csrf_token, quote=True)}">'
        try:
            fields = {key: entries if batch and key == "items" else entries[0]
                      for key, entries in values.items() if key != "csrf"}
            if reviewing:
                if reason := data_unavailable(self.state.data.snapshot()):
                    raise ValueError(reason)
                review = render_data_review(self.state.data, fields, csrf)
                self._send(HTTPStatus.OK, render_shares_data(self.state, _PAGE_STYLE, {"view": "scrubs"}, review=review), "text/html")
                return
            if verifying:
                if fields["action"] != "verify":
                    raise ValueError("This action requires a separate recovery review")
                ticket, parameters = self.state.data.prepare(fields)
                self.state.data.submit(ticket, "")
            else:
                parameters = self.state.data.reviewed(fields["ticket"])
                self.state.data.submit(fields["ticket"], fields["confirmation"])
        except (OSError, ValueError, RuntimeError) as exc:
            review = ""
            message = "The recovery request could not be confirmed. Check Recovery activity before trying again. Reviews expire after five minutes. A lost response is never replayed."
            if reviewing:
                message = "Recovery review could not be prepared: " + str(exc) if isinstance(exc, ValueError) else "Recovery review is unavailable. Check the snapshot and local recovery service."
                try:
                    review = render_data_inputs(fields, csrf)
                except ValueError:
                    pass
            elif isinstance(exc, RecoveryRequestUnconfirmed) or verifying and isinstance(exc, ValueError):
                message = str(exc)
            elif not verifying:
                try:
                    value = self.state.data.reviewed(fields["ticket"])
                    review = render_saved_data_review(fields["ticket"], value, csrf)
                    if isinstance(exc, ValueError):
                        message = "The recovery request could not be confirmed: " + str(exc) + "."
                except ValueError:
                    pass
            self._send(HTTPStatus.UNPROCESSABLE_ENTITY if reviewing else HTTPStatus.CONFLICT,
                       render_shares_data(self.state, _PAGE_STYLE, {"view": "scrubs"}, review=review, error=message), "text/html")
            return
        self._send(HTTPStatus.SEE_OTHER, "", "text/plain", headers={"Location": findings_url(parameters, "recovery-status")})

    def _handle_routine_action(self, path: str, values: dict[str, list[str]]) -> None:
        action = path.rsplit("/", 1)[-1]
        try:
            fields = routine_actions.parse_fields(values, action)
        except ValueError:
            self._send(HTTPStatus.BAD_REQUEST, "Invalid routine action\n", "text/plain")
            return
        query = {"view": routine_actions.view_for(fields["kind"])} if action == "review" else {"view": fields["view"]}
        csrf = f'<input type="hidden" name="csrf" value="{html.escape(self.state.csrf_token, quote=True)}">'
        try:
            if action == "review":
                if reason := routine_actions.unavailable_reason(self.state.routines.snapshot()):
                    raise ValueError(reason)
                review = routine_actions.render_review(self.state.routines, fields, csrf)
                self._send(HTTPStatus.OK, render_shares_data(self.state, _PAGE_STYLE, query, review=review), "text/html")
                return
            if action == "submit":
                self.state.routines.submit(fields["ticket"], fields["confirmation"])
            else:
                self.state.admin.cancel(fields["id"])
        except (OSError, ValueError, RuntimeError) as exc:
            review, submitted = "", None
            message = "The routine request could not be confirmed. Check routine activity and approval requests before trying again; a lost response does not establish whether the request was accepted."
            if action == "review":
                message = str(exc) if isinstance(exc, ValueError) else "Routine review is unavailable. Check the snapshot and privilege approval service."
                if fields["op"] == "save":
                    query.update({"routine": fields["original"]} if fields["original"] else {"form": fields["kind"]})
                    submitted = fields
            elif action == "submit":
                try:
                    value = self.state.routines.reviewed(fields["ticket"])
                    review = routine_actions.render_saved_review(fields["ticket"], value, csrf)
                    query = {"view": routine_actions.view_for((value["after"] or value["before"])["kind"])}
                    message = str(exc) if isinstance(exc, ValueError) else message
                except ValueError:
                    pass
            self._send(HTTPStatus.UNPROCESSABLE_ENTITY if action == "review" else HTTPStatus.CONFLICT,
                       render_shares_data(self.state, _PAGE_STYLE, query, review=review, error=message, routine_fields=submitted), "text/html")
            return
        self._send(HTTPStatus.SEE_OTHER, "", "text/plain", headers={"Location": "/shares-data?view=" + query["view"]})

    def _handle_share_action(self, path: str, values: dict[str, list[str]]) -> None:
        if path.endswith("/review"):
            kind = values.get("kind", [""])
            expected = ({"kind", "name", "revision", "original", "path", "access", "users"}
                        if kind == ["save"] else {"kind", "name", "revision"} if kind == ["remove"] else set())
            valid = (bool(expected) and set(values) in (expected | {"csrf"}, expected - {"users"} | {"csrf"})
                     and all(len(entries) == 1 for key, entries in values.items() if key != "users")
                     and len(values.get("users", [])) <= 64)
        else:
            expected = {"ticket", "confirmation"} if path.endswith("/submit") else {"id"}
            valid = set(values) == expected | {"csrf"} and all(len(entries) == 1 for entries in values.values())
        if not valid:
            self._send(HTTPStatus.BAD_REQUEST, "Invalid share action\n", "text/plain")
            return
        csrf = f'<input type="hidden" name="csrf" value="{html.escape(self.state.csrf_token, quote=True)}">'
        try:
            fields = {key: entries if key == "users" else entries[0] for key, entries in values.items() if key != "csrf"}
            if path.endswith("/review") and fields["kind"] == "save":
                fields.setdefault("users", [])
            if path.endswith("/review"):
                if reason := shares_unavailable(self.state.share_actions.snapshot()):
                    raise ValueError(reason)
                review = render_share_review(self.state.share_actions, fields, csrf)
                self._send(HTTPStatus.OK, render_shares_data(self.state, _PAGE_STYLE, {"view": "shares"}, review=review), "text/html")
                return
            if path.endswith("/submit"):
                self.state.share_actions.submit(fields["ticket"], fields["confirmation"])
            else:
                self.state.admin.cancel(fields["id"])
        except (OSError, ValueError, RuntimeError) as exc:
            query, submitted, review = {"view": "shares"}, None, ""
            message = (str(exc) if path.endswith("/review") and isinstance(exc, ValueError) else
                       "The share request could not be confirmed. Check share activity and approval requests before trying again. Reviews expire after five minutes and require the exact share name.")
            if path.endswith("/review") and fields["kind"] == "save":
                query.update({"edit": fields["original"]} if fields["original"] else {"form": "add"})
                submitted = fields
            elif path.endswith("/submit"):
                try:
                    value = self.state.share_actions.reviewed(fields["ticket"])
                    review = render_saved_share_review(fields["ticket"], value, csrf)
                    if isinstance(exc, ValueError):
                        message = "The share request could not be confirmed: " + str(exc) + "."
                except ValueError:
                    pass
            self._send(HTTPStatus.CONFLICT, render_shares_data(self.state, _PAGE_STYLE, query, review=review,
                                                            error=message, share_fields=submitted), "text/html")
            return
        self._send(HTTPStatus.SEE_OTHER, "", "text/plain", headers={"Location": "/shares-data?view=shares"})

    def _handle_samba_action(self, path: str, values: dict[str, list[str]]) -> None:
        expected = ({"action", "username", "revision"} if path.endswith("/review")
                    else {"ticket", "confirmation"} if path.endswith("/submit") else {"id"})
        password_fields = {"password", "password_repeat"}
        allowed = (expected | {"csrf"}, expected | {"csrf"} | password_fields) if path.endswith("/submit") else (expected | {"csrf"},)
        if set(values) not in allowed or any(len(entries) != 1 for entries in values.values()):
            self._send(HTTPStatus.BAD_REQUEST, "Invalid Samba action\n", "text/plain")
            return
        if (password_fields & set(values) or values.get("action", [""])[0] in PASSWORD_ACTIONS) and (
            os.geteuid() == 0 or not self.state.credential_transport_available()
            or self.headers.get("X-Forwarded-Proto", "").lower() != "https"
        ):
            self._send(HTTPStatus.FORBIDDEN, "Samba password entry requires the configured HTTPS panel\n", "text/plain")
            return
        try:
            fields = {key: entries[0] for key, entries in values.items() if key != "csrf"}
            if path.endswith("/review"):
                if reason := samba_unavailable(self.state.samba.snapshot()):
                    raise ValueError(reason)
                csrf = f'<input type="hidden" name="csrf" value="{html.escape(self.state.csrf_token, quote=True)}">'
                review = render_samba_review(self.state.samba, fields, csrf)
                self._send(HTTPStatus.OK, render_shares_data(self.state, _PAGE_STYLE, {"view": "shares"}, review=review), "text/html")
                return
            if path.endswith("/submit"):
                self.state.samba.submit(fields["ticket"], fields["confirmation"],
                                        **({key: fields[key] for key in password_fields} if password_fields <= fields.keys() else {}))
            else:
                self.state.admin.cancel(fields["id"])
        except (OSError, ValueError, RuntimeError) as exc:
            review = ""
            message = "The Samba request could not be confirmed. Check Samba activity and approval requests before trying again. Reviews expire after five minutes. Password fields are cleared; unconfirmed submissions are never replayed."
            if path.endswith("/review") and isinstance(exc, ValueError):
                message = str(exc)
            elif path.endswith("/submit"):
                try:
                    value = self.state.samba.reviewed(fields["ticket"])
                    csrf = f'<input type="hidden" name="csrf" value="{html.escape(self.state.csrf_token, quote=True)}">'
                    review = render_saved_samba_review(fields["ticket"], value, csrf)
                    if isinstance(exc, ValueError):
                        message = "The Samba request could not be confirmed: " + str(exc) + ". Password fields are cleared."
                except ValueError:
                    pass
            self._send(HTTPStatus.CONFLICT, render_shares_data(self.state, _PAGE_STYLE, {"view": "shares"}, review=review, error=message), "text/html")
            return
        self._send(HTTPStatus.SEE_OTHER, "", "text/plain", headers={"Location": "/shares-data?view=shares"})

    def _handle_admin_cancel(self, values: dict[str, list[str]]) -> None:
        if set(values) != {"csrf", "id"} or any(len(entries) != 1 for entries in values.values()):
            self._send(HTTPStatus.BAD_REQUEST, "Invalid administration action\n", "text/plain")
            return
        try:
            self.state.admin.cancel(values["id"][0])
        except (OSError, ValueError, RuntimeError):
            self._send(HTTPStatus.CONFLICT, render_admin(self.state, _PAGE_STYLE, {"view": "requests"}, error=
                "Cancellation was not confirmed. Check request status before trying again."), "text/html")
            return
        self.send_response(HTTPStatus.SEE_OTHER)
        self.send_header("Location", "/admin?view=requests")
        self.send_header("Cache-Control", "no-store")
        self.end_headers()

    def _handle_agent_action(self, path: str, values: dict[str, list[str]]) -> None:
        allowed = {
            "/actions/agent-tool/prepare": {"csrf", *FORM_FIELDS},
            "/actions/agent-diagnostics": {"csrf"},
            "/actions/agent-task": {"csrf", "id", "action", "run_id"},
            "/actions/agent-task/save": {
                "csrf", "id", "title", "prompt", "directory", "mode", "interval", "model",
                "custom_model", "network", "submit", "effort", "timeout_minutes",
                "web_search", "session_history", "temporary_files", "storage_operation",
                "failure_limit", "repeat_minutes",
                "persistence", "workspace", "continue_until_done", "completion_criteria",
                "continuation_minutes", "max_runs", "deadline_at", "token_budget", "daily_limit",
                "backoff_minutes", "history_limit", "start_at",
                "writable_directories", "operator_requirements", "service_restarts",
                "source_task_id", "source_run_id", "keep",
            },
        }[path]
        if set(values) - allowed or any(len(entries) != 1 for entries in values.values()):
            self._send(HTTPStatus.BAD_REQUEST, "Invalid agent action\n", "text/plain")
            return
        if path == "/actions/agent-tool/prepare":
            inputs = {key: entries[0] for key, entries in values.items() if key != "csrf"}
            try:
                submitted = prepare_tool(inputs, self.state.agent_tasks.home)
            except (OSError, ValueError, RuntimeError) as exc:
                self._send(HTTPStatus.UNPROCESSABLE_ENTITY, render_tools(
                    self.state, _PAGE_STYLE, {}, error=str(exc), submitted=inputs,
                ), "text/html")
                return
            self._send(HTTPStatus.OK, render_agents(self.state, _PAGE_STYLE, {}, submitted=submitted, prepared=True), "text/html")
            return
        redirect = "/agents?view=tasks"
        if path == "/actions/agent-diagnostics":
            if not self.state.agent_diagnostics.trigger():
                self._send(HTTPStatus.CONFLICT, "Agent diagnostics are already running\n", "text/plain")
                return
            redirect = "/agents?view=diagnostics"
        else:
            manager = self.state.agent_tasks
            if manager.error or not manager.available():
                self._send(HTTPStatus.SERVICE_UNAVAILABLE, "Prompt task execution is unavailable\n", "text/plain")
                return
            submitted = {key: entries[0] for key, entries in values.items() if key != "csrf"}
            submitted["network"] = values.get("network") == ["1"]
            submitted["session_history"] = values.get("session_history") == ["1"]
            submitted["temporary_files"] = values.get("temporary_files") == ["1"]
            submitted["continue_until_done"] = values.get("continue_until_done") == ["1"]
            submitted["keep"] = values.get("keep") == ["1"]
            for field in ("writable_directories", "operator_requirements", "service_restarts"):
                if field in values:
                    submitted[field] = [line.strip() for line in values[field][0].splitlines() if line.strip()]
            try:
                if path == "/actions/agent-task":
                    identifier = values.get("id", [""])[0]
                    action = values.get("action", [""])[0]
                    if action in {"follow-up-approve", "follow-up-block", "follow-up-privilege"}:
                        from lib.agent_task_followups import decide_follow_up
                        decision = {
                            "follow-up-approve": "approve",
                            "follow-up-block": "block",
                            "follow-up-privilege": "request-privilege",
                        }[action]
                        decide_follow_up(manager, identifier, values.get("run_id", [""])[0], decision)
                        if decision == "request-privilege":
                            self._send(HTTPStatus.OK, render_agents(self.state, _PAGE_STYLE, {
                                "follow-up": identifier + "." + values.get("run_id", [""])[0],
                            }), "text/html")
                            return
                        redirect = "/agents?" + urllib.parse.urlencode({
                            "receipt": identifier + "." + values.get("run_id", [""])[0],
                        })
                    else:
                        manager.action(identifier, action)
                else:
                    if submitted.get("workspace") == "worktree" and "git" not in self.state.features().tools:
                        raise ValueError("Git must be selected and installed to use a task worktree")
                    for option in ("network", "session_history", "temporary_files", "continue_until_done", "keep"):
                        if option in values and values[option] != ["1"]:
                            raise ValueError("Invalid checkbox option")
                    if submitted.get("custom_model"):
                        submitted["model"] = submitted["custom_model"]
                    identifier = values.get("id", [""])[0]
                    choice = values.get("submit", [""])[0]
                    source_task_id = submitted.get("source_task_id", "").strip()
                    source_run_id = submitted.get("source_run_id", "").strip()
                    if bool(source_task_id) != bool(source_run_id):
                        raise ValueError("Follow-up source task and run are both required")
                    if source_task_id:
                        if identifier or choice not in {"run", "draft", "privilege"}:
                            raise ValueError("Select Approve once, Request service approval, or Save draft for a follow-up")
                        from lib.agent_task_followups import decide_follow_up
                        decide_follow_up(
                            manager, source_task_id, source_run_id, "request-privilege" if choice == "privilege" else "approve",
                            settings=submitted, run_now=choice == "run", draft=choice == "draft",
                        )
                        if choice == "privilege":
                            self._send(HTTPStatus.OK, render_agents(self.state, _PAGE_STYLE, {}, submitted=submitted), "text/html")
                            return
                        redirect = "/agents?" + urllib.parse.urlencode({
                            "receipt": source_task_id + "." + source_run_id,
                        })
                    elif submitted.get("service_restarts"):
                        raise ValueError("Service restart prerequisites are only available for follow-up tasks")
                    elif identifier:
                        if choice != "save":
                            raise ValueError("Select Save changes for an existing task")
                        submitted.pop("service_restarts", None)
                        manager.update(identifier, submitted)
                    else:
                        if choice not in {"run", "schedule", "draft"}:
                            raise ValueError("Select Start task, Create schedule, or Save draft")
                        submitted.pop("service_restarts", None)
                        manager.create(submitted, run_now=choice == "run", draft=choice == "draft")
            except (ServiceApprovalPending, ServiceApprovalUnavailable) as exc:
                query = {} if path.endswith("/save") else {
                    "follow-up": submitted.get("id", "") + "." + submitted.get("run_id", ""),
                }
                unavailable = isinstance(exc, ServiceApprovalUnavailable)
                self._send(HTTPStatus.SERVICE_UNAVAILABLE if unavailable else HTTPStatus.OK, render_agents(
                    self.state, _PAGE_STYLE, query, **{"error" if unavailable else "notice": str(exc)},
                    submitted=submitted if path.endswith("/save") else None,
                ), "text/html")
                return
            except ValueError as exc:
                self._send(HTTPStatus.UNPROCESSABLE_ENTITY, render_agents(
                    self.state, _PAGE_STYLE, {}, error=str(exc),
                    submitted=submitted if path.endswith("/save") else None,
                ), "text/html")
                return
            except (OSError, RuntimeError):
                self._send(HTTPStatus.SERVICE_UNAVAILABLE, "Prompt task storage is unavailable\n", "text/plain")
                return
        self.send_response(HTTPStatus.SEE_OTHER)
        self.send_header("Location", redirect)
        self.send_header("Cache-Control", "no-store")
        self.end_headers()

    def _handle_notification_ingest(self) -> None:
        if not self.state.notification_ingest_enabled():
            self._send(HTTPStatus.NOT_FOUND, "Not found\n", "text/plain")
            return
        if self.headers.get("X-Forwarded-Proto", "").lower() != "https":
            self._send(HTTPStatus.FORBIDDEN, "Secure transport required\n", "text/plain")
            return
        if not self.state.authorized_for_ingest(
            self.headers.get("Authorization", "")
        ):
            self._send(
                HTTPStatus.UNAUTHORIZED,
                "Unauthorized\n",
                "text/plain",
                headers={"WWW-Authenticate": 'Bearer realm="basaltwater"'},
            )
            return
        content_type = self.headers.get("Content-Type", "").partition(";")[0].strip()
        if content_type.lower() != "application/json":
            self._send(
                HTTPStatus.UNSUPPORTED_MEDIA_TYPE,
                "Expected application/json\n",
                "text/plain",
            )
            return
        try:
            length = int(self.headers.get("Content-Length", "0"))
        except ValueError:
            length = -1
        if not 0 < length <= _MAX_INGEST_REQUEST_BYTES:
            self._send(
                HTTPStatus.REQUEST_ENTITY_TOO_LARGE,
                "Invalid request\n",
                "text/plain",
            )
            return
        try:
            payload = json.loads(
                self.rfile.read(length).decode("utf-8", errors="strict"),
                parse_constant=_reject_json_constant,
            )
            source_ip = self.headers.get("X-Real-IP", "")
            try:
                source_ip = str(ipaddress.ip_address(source_ip))
            except ValueError:
                source_ip = "unknown"
            stored = self.state.accept_notification(payload, source_ip)
        except (RecursionError, UnicodeDecodeError, ValueError):
            self._send_json(HTTPStatus.BAD_REQUEST, {"accepted": False})
            return
        except (OSError, RuntimeError):
            self._send_json(
                HTTPStatus.SERVICE_UNAVAILABLE,
                {"accepted": False},
            )
            return
        self._send_json(
            HTTPStatus.ACCEPTED if stored else HTTPStatus.OK,
            {"accepted": True, "duplicate": not stored},
        )

    def log_message(self, format_string: str, *args: object) -> None:
        return


class _BoundedThreadingMixIn(socketserver.ThreadingMixIn):
    """Admit at most 32 request threads, including slow request headers."""
    daemon_threads = True

    def __init__(self, *args: Any, **kwargs: Any) -> None:
        self._request_slots = threading.BoundedSemaphore(32)
        super().__init__(*args, **kwargs)

    def process_request(self, request: socket.socket, client_address: Any) -> None:
        if not self._request_slots.acquire(blocking=False):
            try:
                request.settimeout(0.2)
                request.sendall(b"HTTP/1.1 503 Service Unavailable\r\nContent-Length: 0\r\n"
                                b"Cache-Control: no-store\r\nRetry-After: 5\r\nConnection: close\r\n\r\n")
            except OSError:
                pass
            finally:
                self.shutdown_request(request)
            return
        try:
            super().process_request(request, client_address)
        except Exception:
            self._request_slots.release()
            raise

    def process_request_thread(self, request: socket.socket, client_address: Any) -> None:
        try:
            super().process_request_thread(request, client_address)
        finally:
            self._request_slots.release()


class _ThreadingUnixHTTPServer(_BoundedThreadingMixIn, socketserver.UnixStreamServer):
    pass


class _ThreadingTCPHTTPServer(_BoundedThreadingMixIn, HTTPServer):
    pass


def _parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description="Serve the Basaltwater web panel")
    parser.add_argument("--config", required=True)
    listener = parser.add_mutually_exclusive_group(required=True)
    listener.add_argument("--socket")
    listener.add_argument("--listen", choices=("127.0.0.1", "::1"))
    parser.add_argument("--port", type=int, default=0)
    parser.add_argument("--socket-group", type=int)
    return parser


def main() -> int:
    args = _parser().parse_args()
    state = WebPanelState(_load_manifest(args.config))
    WebPanelHandler.state = state
    if args.socket:
        if args.socket_group is not None and args.socket_group < 0:
            raise ValueError("--socket-group must be a non-negative group ID")
        if os.path.lexists(args.socket):
            if os.path.islink(args.socket) or not os.path.exists(args.socket):
                raise RuntimeError(f"Refusing unsafe web panel socket: {args.socket}")
            os.unlink(args.socket)
        previous_umask = os.umask(0o177)
        try:
            server: socketserver.BaseServer = _ThreadingUnixHTTPServer(
                args.socket, WebPanelHandler
            )
        finally:
            os.umask(previous_umask)
        try:
            if args.socket_group is not None:
                os.chown(args.socket, -1, args.socket_group)
            os.chmod(args.socket, 0o660)
        except OSError:
            server.server_close()
            try:
                os.unlink(args.socket)
            except FileNotFoundError:
                pass
            raise
    else:
        if args.socket_group is not None:
            raise ValueError("--socket-group requires --socket")
        if not 1 <= args.port <= 65535:
            raise ValueError("--port must be between 1 and 65535")
        server = _ThreadingTCPHTTPServer((args.listen, args.port), WebPanelHandler)
    try:
        state.start_background_workers()
        server.serve_forever(poll_interval=0.5)
    finally:
        state.agent_tasks.close()
        state.publishing_auth.close()
        server.server_close()
        if args.socket:
            try:
                os.unlink(args.socket)
            except FileNotFoundError:
                pass
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
