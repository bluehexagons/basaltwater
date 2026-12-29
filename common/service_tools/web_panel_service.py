#!/usr/bin/env python3
"""Serve the authenticated Basaltwater web panel behind Nginx."""

from __future__ import annotations

import argparse
import hashlib
import ipaddress
import json
import os
import pwd
import secrets
import shutil
import socket
import struct
import socketserver
import subprocess
import sys
import threading
import urllib.parse
from collections.abc import Iterator, Sequence
from contextlib import contextmanager, nullcontext
from dataclasses import replace
from http import HTTPStatus
from http.server import BaseHTTPRequestHandler, HTTPServer
from typing import Any


SOURCE_ROOT = os.path.dirname(
    os.path.dirname(os.path.dirname(os.path.realpath(__file__)))
)
if SOURCE_ROOT not in sys.path:
    sys.path.insert(0, SOURCE_ROOT)

from common.service_tools import web_panel_publishing_requests as publishing_requests
from common.service_tools import web_panel_data_requests as data_requests
from common.service_tools import web_panel_agent_requests as agent_requests
from common.service_tools.web_panel_dashboard import (
    render_page, render_public_trust, render_service_status, _render_audit_section, _render_certificate_trust,
    _render_notification_section,
)
from common.service_tools.web_panel_styles import PAGE_STYLE as _PAGE_STYLE
from common.service_tools.web_panel_host import _format_bytes, _format_uptime, _homebox_probe_port
from common.service_tools.web_panel_diagnostics import (
    SYSTEM_UNITS,
    _bounded_command,
    parse_query as parse_diagnostic_query,
    render_diagnostics,
)
from common.service_tools.web_panel_jobs import parse_job_query, render_jobs
from common.service_tools.web_panel_storage_usage import parse_storage_query, parse_storage_scan, render_storage_usage
from common.service_tools import web_panel_storage_cleanup as storage_cleanup
from common.service_tools.web_panel_shares_data import parse_shares_data_query, render_shares_data
from common.service_tools.web_panel_data_actions import PanelData, VERIFY_ACTION
from common.service_tools.web_panel_data_compare import serve_media
from common.service_tools.web_panel_samba import PanelSamba
from common.service_tools.web_panel_share_actions import PanelShares
from common.service_tools import web_panel_routine_actions as routine_actions
from common.service_tools import web_panel_headscale
from common.service_tools.web_panel_address import VISITED_HOST, on_host, reachable_services
from common.service_tools import web_panel_status as status_model
from common.service_tools import web_panel_refresh as refresh_ui
from lib.data_preview import COMPARE_ACTION, MEDIA_PATH
from lib.disk_utils import filesystem_usage_percent
from lib.storage_diagnostics import StorageDiagnostics
from common.service_tools.web_panel_github_runner import parse_runner_query, render_runner_page
from common.service_tools.web_panel_features import AGENT_TOOLS, PanelFeatures, discover_features, unit_installed
from common.service_tools.web_panel_ca_install import PUBLIC_TRUST_PATH
from common.service_tools.web_panel_ca_ui import SCRIPT_CSP as CA_SCRIPT_CSP
from lib.github_runner_registration import (
    ENDPOINT as RUNNER_REGISTRATION_ENDPOINT, MAX_REQUEST_BYTES as RUNNER_REQUEST_LIMIT,
    registration_error_message, submit_registration,
)
from lib.validation import validate_network_ip, validate_runner_registration_token
from common.service_tools.web_panel_host import collect_filesystems, collect_pressure
from common.service_tools.web_panel_proxmox import SCRIPT_CSP as PROXMOX_SCRIPT_CSP
from common.service_tools.web_panel_proxmox_views import parse_proxmox_query
from lib.proxmox.panel import load_snapshot as load_proxmox_snapshot
from common.service_tools.web_panel_agents import AgentDiagnostics, parse_agent_query, render_agents
from common.service_tools import web_panel_t3 as t3_panel
from common.service_tools.device_pairing_service import PairingError
from common.service_tools.web_panel_templates import NavigationItem, panel_navigation, render_favicon
from common.service_tools.web_panel_admin import PanelAdmin, parse_admin_query, render_admin
from common.service_tools.web_panel_reports import render_web_reports
from common.service_tools.web_panel_agent_tools import parse_tools_query, render_tools
from lib.agent.tasks import AgentTasks
from lib.agent.task_api import worker_status
from lib.agent.git_settings import AgentGitSettings, GitSettingsError
from lib.agent.github import GitHubRepositoryLookupError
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
    WORKFLOW_STATUS_PATH as PUBLISHING_WORKFLOW_STATUS_PATH,
    render_build_jobs,
    render_publishing,
    render_publishing_account_status,
)
from common.service_tools import web_panel_publishing_import as publishing_import
from common.service_tools import web_panel_publishing_releases as publishing_releases
from common.service_tools import web_panel_publishing_rollouts as publishing_rollouts
from common.service_tools import web_panel_publishing_git as publishing_git
from common.service_tools import web_panel_publishing_github as publishing_github
from common.service_tools import web_panel_publishing_workflow as publishing_workflow
from common.service_tools import web_panel_publishing_navigation as publishing_navigation
from lib.publishing.workflow import MAX_STEAM_DEPOTS, Publishing
from lib.publishing.rollouts import MAX_ITCH_CHANNELS, RolloutError, github_group, rollout_details
from lib.publishing.auth import PublishingAuth
from lib.publishing.build_status import PublishingBuildStatus
from lib.publishing.store import identifier
from common.service_tools.web_panel_maintenance import (
    inbox_action, maintenance_action, render_inbox, render_maintenance,
)
from lib.agent.inbox import mailbox_name
from lib.local_http import read_loopback_json
from common.web_panel_events import (
    NOTIFICATION_ACK_ACTION,
    WEB_PANEL_AUDIT_SNAPSHOT,
    WEB_PANEL_INGEST_TOKEN,
    WEB_PANEL_NOTIFICATION_ENDPOINT,
    WEB_PANEL_NOTIFICATION_LOG,
    acknowledge_notification_alerts,
    append_notification_event,
    load_audit_snapshot,
    load_ingest_token,
    load_notification_acknowledgments,
    load_notification_events,
    notification_acknowledgments_path,
    parse_notification_ack_targets,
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
        "audit",
    ):
        if name in value["features"] and not isinstance(value["features"][name], bool):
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
                    if name in {"t3code", "t3code-pairing"}:
                        service["application"] = name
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
                        if isinstance(project, str) and project:
                            service["project"] = project
                        if isinstance(unit, str) and unit:
                            service["unit"] = unit
                else:
                    service["published_site"] = name
                    project = record.get("project_name")
                    if isinstance(project, str) and project:
                        service["project"] = project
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
        available = max(0, disk.free)
        percent = filesystem_usage_percent(disk.used, available)
        if percent is None or disk.total <= 0:
            raise ValueError("Root capacity unavailable")
        disk_value = f"{percent}% used"
        disk_description = f"{_format_bytes(available)} available of {_format_bytes(disk.total)}"
    except (OSError, ValueError):
        disk_value = "Unavailable"
        disk_description = "Root filesystem usage could not be read"

    try:
        filesystem = os.statvfs("/")
        if filesystem.f_files:
            inode_used = max(0, filesystem.f_files - filesystem.f_ffree)
            inode_value = f"{filesystem_usage_percent(inode_used, filesystem.f_ffree)}% used"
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
    timer_issue = False
    if timer.get("LoadState") == "loaded" and timer.get("ActiveState") == "active":
        next_run = timer.get("NextElapseUSecRealtime")
        update_description = (
            f"Automatic package updates; next run {next_run}"
            if next_run and next_run != "n/a"
            else "Automatic package updates are scheduled"
        )
    elif timer.get("LoadState") == "loaded":
        timer_issue = True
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
            "description": update_description, "status": "warning" if timer_issue else "",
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
    seen: dict[str, dict[str, Any]] = {}
    for record in [*configured, *dynamic]:
        if not isinstance(record, dict):
            continue
        url = _safe_url(record.get("url"))
        label = record.get("label")
        if not url or not isinstance(label, str) or not label:
            continue
        existing = seen.get(url)
        if existing is not None:
            if record.get("application") in ("t3code", "t3code-pairing"):
                existing["application"] = record["application"]
            if record.get("upstream"):
                existing.update({
                    key: record[key] for key in ("upstream", "project", "unit", "description", "access_scope")
                    if key in record
                })
            if record.get("published_site"):
                existing["published_site"] = record["published_site"]
                if record.get("project"):
                    existing["project"] = record["project"]
            continue
        description = record.get("description")
        service: dict[str, Any] = {
            "label": label,
            "url": url,
            "description": description if isinstance(description, str) else "",
        }
        if record.get("application") in ("t3code", "t3code-pairing"):
            service["application"] = record["application"]
        service.update({
            key: record[key] for key in ("upstream", "project", "unit", "published_site", "access_scope")
            if key in record
        })
        if (probe_port := _homebox_probe_port(record)) is not None:
            service["probe"] = {"kind": "homebox", "port": probe_port}
        services.append(service)
        seen[url] = service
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
        self._request_local = threading.local()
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

    @contextmanager
    def _request_features_scope(self) -> Iterator[None]:
        """Cache feature discovery for the duration of one read-only HTTP request."""
        previous_active = getattr(self._request_local, "in_request", False)
        previous_features = getattr(self._request_local, "features", None)
        self._request_local.in_request = True
        self._request_local.features = None
        try:
            yield
        finally:
            self._request_local.in_request = previous_active
            self._request_local.features = previous_features

    def features(self) -> PanelFeatures:
        request_local = getattr(self, "_request_local", None)
        if request_local is not None:
            cached = getattr(request_local, "features", None)
            if cached is not None:
                return cached
        if self.manifest["system_type"] == "server_proxmox":
            result = PanelFeatures(admin_page=False)
        else:
            result = discover_features(
                self.agent_tasks.home,
                admin=bool(self.admin.approval_url),
                configured=self.manifest["features"],
            )
        if request_local is not None and getattr(request_local, "in_request", False):
            request_local.features = result
        return result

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
        features = self.manifest.get("features")
        applicable = (
            features.get("audit")
            if isinstance(features, dict) and isinstance(features.get("audit"), bool)
            else None
        )
        return load_audit_snapshot(
            self._audit_snapshot_path,
            system_type=self.manifest.get("system_type"),
            audit_applicable=applicable,
        )

    def notification_events(self) -> list[dict[str, Any]]:
        return list(reversed(load_notification_events(self._notification_log_path)))

    def notification_acknowledgments(self) -> dict[str, dict[str, Any]]:
        return load_notification_acknowledgments(
            notification_acknowledgments_path(self._notification_log_path)
        )

    def acknowledge_notifications(
        self,
        *,
        episode_token: str | None = None,
        receipt_marker: str | None = None,
        targets: Sequence[tuple[str, str]] | None = None,
        before_received_at: str | None = None,
    ) -> int:
        with self._lock:
            return acknowledge_notification_alerts(
                self._notification_log_path,
                episode_token=episode_token,
                receipt_marker=receipt_marker,
                targets=targets,
                before_received_at=before_received_at,
            )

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
        reading = self.status_cache.read("web", 60, collect)
        return replace(reading, value=reachable_services(reading.value, self.manifest)) if reading.value else reading

    def t3_route(self) -> dict[str, Any] | None:
        """Read the T3 route again, on the address this visitor opened."""
        routes = discover_basaltwater_web_services(forwards_only=True)
        return t3_panel.pairing_route(reachable_services(routes, self.manifest))

    def certificate_trust(self) -> dict[str, str | bool] | None:
        def collect() -> dict[str, str | bool] | None:
            return (discover_certificate_trust(self.manifest) if self.manifest.get("system_type") == "server_proxmox"
                    else discover_certificate_trust())
        return self.status_cache.read("trust", 60, collect).value


_PROJECT_FORMS = {page.ACTION: page for page in (publishing_github, publishing_git, publishing_workflow)}
_PUBLISHING_ACTIONS = tuple("/actions/publishing/" + action for action in PUBLISHING_FIELDS)
# What reading a project, release or rollout can raise.
_READ_ERRORS = (OSError, RuntimeError, ValueError)
_FEATURE_PAGES: dict[str, str] = {
    "/github-runner": "github-runner",
    RUNNER_REGISTRATION_ENDPOINT: "github-runner",
    "/agents": "agents", "/agent-tools": "agent-tools", "/agent-inbox": "agent-inbox",
    "/maintenance-agent": "maintenance-agent", "/credentials": "credentials",
    "/publishing": "publishing", PUBLISHING_ACCOUNT_STATUS_PATH: "publishing", PUBLISHING_WORKFLOW_STATUS_PATH: "publishing",
    publishing_rollouts.PATH: "publishing", publishing_rollouts.STATUS_PATH: "publishing",
    publishing_rollouts.RELEASES_ACTION: "publishing",
    publishing_workflow.PATH: "publishing", publishing_workflow.STATUS_PATH: "publishing",
    "/publishing/itch-editor": "publishing",
    publishing_workflow.ACTION: "publishing", publishing_git.ACTION: "publishing",
    publishing_github.PATH: "publishing", publishing_github.PLAN_PATH: "publishing", publishing_github.ACTION: "publishing",
    PUBLISHING_BUILD_STATUS_PATH: "publishing",
    PUBLISHING_IMPORT_PATH: "publishing", publishing_import.ACTION: "publishing", publishing_releases.ACTION: "publishing",
    publishing_releases.ITCH_CHANNELS_ACTION: "publishing", "/actions/publishing/steam-catalog": "publishing",
    "/admin": "admin", "/web-reports": "admin", "/shares-data": "shares-data",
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
_GITHUB_FEATURE_PATHS = frozenset({
    "/actions/credentials/github", "/actions/credentials/github-remove",
    GITHUB_LOGIN_ACTION, GITHUB_CANCEL_ACTION, GITHUB_CHECK_ACTION, GITHUB_LOGIN_STATUS,
    GITHUB_REPOSITORIES,
})


class _Refusal(Exception):
    """A plain-text error response for the current request."""

    def __init__(self, message: str, status: HTTPStatus = HTTPStatus.BAD_REQUEST) -> None:
        super().__init__(message)
        self.message = message
        self.status = status


@contextmanager
def _refuse(
    message: str,
    status: HTTPStatus = HTTPStatus.BAD_REQUEST,
    errors: type[Exception] | tuple[type[Exception], ...] = ValueError,
) -> Iterator[None]:
    """Answer the listed errors with ``message`` instead of their own text."""
    try:
        yield
    except errors:
        raise _Refusal(message, status) from None


def _review_steps(area: str) -> tuple[str, ...]:
    return tuple(f"/actions/{area}/{step}" for step in ("review", "submit", "cancel"))


def _refuse_query(query: str, message: str) -> None:
    if query:
        raise _Refusal(message)


class WebPanelHandler(BaseHTTPRequestHandler):
    server_version = "basaltwater-web-panel/1"
    sys_version = ""
    state: WebPanelState

    def setup(self) -> None:
        super().setup()
        self.connection.settimeout(15)

    def _feature_available(self, path: str) -> bool:
        if path == NOTIFICATION_ACK_ACTION:
            return self.state.notification_ingest_enabled()
        if path in {"/headscale", "/actions/headscale"}:
            return self.state.features().headscale
        if path in {t3_panel.PAIRING_PAGE, t3_panel.PAIRING_ACTION}:
            return self.state.features().t3
        page = _FEATURE_PAGES.get(path)
        if page is None:
            return True
        features = self.state.features()
        if path in {PUBLISHING_IMPORT_PATH, publishing_import.ACTION}:
            return page in features.pages and "butler" in features.tools
        if path == "/actions/admin/cancel":
            return features.admin
        if path in _GITHUB_FEATURE_PATHS and "gh" not in features.tools:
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

    def parse_request(self) -> bool:
        parsed = super().parse_request()
        VISITED_HOST.set(self._visited_host() if parsed else None)
        return parsed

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
        if parsed.path == PUBLIC_TRUST_PATH:
            # Headers only: _send omits the body for HEAD.
            self._send(HTTPStatus.OK, render_public_trust(self.state, self._visited_host()), "text/html")
            return
        self.send_error(HTTPStatus.NOT_IMPLEMENTED, "Unsupported method ('HEAD')")

    def _visited_host(self) -> str | None:
        """Return the host name the visitor opened; callers must check it."""
        hosts = self.headers.get_all("Host") or []
        try:
            return urllib.parse.urlsplit("//" + hosts[0]).hostname if len(hosts) == 1 else None
        except ValueError:
            return None

    def _get(self) -> None:
        parsed = urllib.parse.urlsplit(self.path)
        path, query = parsed.path, parsed.query
        if path.startswith(status_model.API_PREFIX):
            status_model.serve(self, path.removeprefix(status_model.API_PREFIX), query)
            return
        if self._get_asset(path, query):
            return
        scope = getattr(getattr(self, "state", None), "_request_features_scope", nullcontext)
        with scope():
            if not self._feature_available(path):
                self._send(HTTPStatus.NOT_FOUND, "Feature is not installed on this machine\n", "text/plain")
                return
            page = self._PAGES.get(path)
            if page is None:
                self._send(HTTPStatus.NOT_FOUND, "Not found\n", "text/plain")
                return
            try:
                page(self, path, query)
            except _Refusal as refusal:
                self._send(refusal.status, refusal.message + "\n", "text/plain")

    def _get_asset(self, path: str, query: str) -> bool:
        """Send a file or public page that needs no feature, and return whether the path was one."""
        # Static assets share the proxy's request budget with navigation and live reads.
        # Only the URL pinned to the current script bytes can be cached across upgrades.
        if self.path in refresh_ui.VERSIONED_SCRIPTS:
            self._send(HTTPStatus.OK, refresh_ui.VERSIONED_SCRIPTS[self.path], "text/javascript",
                       headers={"Cache-Control": "private, max-age=31536000, immutable"})
        elif path == refresh_ui.SCRIPT_PATH and not query:
            self._send(HTTPStatus.OK, refresh_ui.SCRIPT, "text/javascript")
        elif path == "/favicon.svg" and not query:
            self._send(HTTPStatus.OK, render_favicon(), "image/svg+xml",
                       headers={"Cache-Control": "private, max-age=86400"})
        elif path == "/healthz":
            self._send(HTTPStatus.OK, "ok\n", "text/plain")
        elif path == PUBLIC_TRUST_PATH:
            # Public: Nginx also returns this page as the body of each 401 response.
            self._send_page(render_public_trust(self.state, self._visited_host()))
        else:
            return False
        return True

    def _send_page(self, body: str) -> None:
        self._send(HTTPStatus.OK, body, "text/html")

    @contextmanager
    def _status_request(self) -> Iterator[None]:
        """Hold one of the slots shared by slow reads, or report that the panel is busy."""
        if not self.state.status.requests.acquire(blocking=False):
            raise status_model.StatusBusy
        try:
            yield
        finally:
            self.state.status.requests.release()

    def _get_media(self, _path: str, query: str) -> None:
        serve_media(self, self.state.data.previews, query)

    def _get_headscale(self, _path: str, query: str) -> None:
        if not self._require_https_operator():
            return
        _refuse_query(query, "Invalid Headscale query")
        self._send_page(web_panel_headscale.render(self.state, _PAGE_STYLE))

    def _get_shares_data(self, _path: str, query: str) -> None:
        with _refuse("Invalid Shares & Data view"):
            view = parse_shares_data_query(query)
        self._send_page(render_shares_data(self.state, _PAGE_STYLE, view))

    def _get_storage(self, _path: str, query: str) -> None:
        with _refuse("Invalid storage view"):
            view = parse_storage_query(query)
        self._send_page(storage_cleanup.render_storage_cleanup(self.state, _PAGE_STYLE) if view == "cleanup"
                        else render_storage_usage(self.state, _PAGE_STYLE, view))

    def _get_maintenance_agent(self, _path: str, query: str) -> None:
        _refuse_query(query, "Invalid maintenance query")
        self._send_page(render_maintenance(self.state, _PAGE_STYLE))

    def _get_agent_inbox(self, _path: str, query: str) -> None:
        with _refuse("Invalid mailbox query"):
            fields = urllib.parse.parse_qs(query, keep_blank_values=True, max_num_fields=1)
            if set(fields) - {"mailbox"} or len(query) > 256:
                raise ValueError("Invalid mailbox query")
            recipient = mailbox_name(fields.get("mailbox", ["operator"])[0])
        self._send_page(render_inbox(self.state, _PAGE_STYLE, recipient))

    def _get_agents(self, _path: str, query: str) -> None:
        with _refuse("Invalid agent view"):
            view = parse_agent_query(query)
        summary = "" if view.get("view") == "diagnostics" else refresh_ui.agent_summary(self.state)
        self._send_page(render_agents(self.state, _PAGE_STYLE, view, summary=summary))

    def _get_t3_devices(self, _path: str, query: str) -> None:
        _refuse_query(query, "Invalid pairing page")
        if self._require_https_operator():
            route = self.state.t3_route()
            self._send_page(t3_panel.render_devices(self.state, _PAGE_STYLE, route,
                                                    local_browser=self._local_pairing_browser(route)))

    def _get_agent_tools(self, _path: str, query: str) -> None:
        with _refuse("Invalid agent tool view"):
            view = parse_tools_query(query)
        self._send_page(render_tools(self.state, _PAGE_STYLE, view))

    def _get_web_reports(self, _path: str, query: str) -> None:
        _refuse_query(query, "Web reports are opened locally")
        self._send_page(render_web_reports(self.state, _PAGE_STYLE))

    def _get_admin(self, _path: str, query: str) -> None:
        with _refuse("Invalid administration view"):
            view = parse_admin_query(query)
        notices = None
        if view.get("view", "actions") == "actions":
            from lib.setup_release_notice import release_notices
            notices = release_notices()
        self._send_page(render_admin(self.state, _PAGE_STYLE, view, release_notices=notices))

    def _get_credentials(self, _path: str, query: str) -> None:
        with _refuse("Invalid account settings view"):
            view = parse_credentials_query(query)
        self._send_page(render_credentials(self.state, _PAGE_STYLE, view, github_sign_in=self._https_operator()))

    def _get_github_login(self, _path: str, query: str) -> None:
        if not self._require_https_operator():
            return
        _refuse_query(query, "Invalid GitHub request")
        if not self.state.git_settings.available():
            raise _Refusal("GitHub sign-in requires the VM’s setup account", HTTPStatus.FORBIDDEN)
        self._send_page(render_github_login(self.state))

    def _get_github_repositories(self, _path: str, query: str) -> None:
        if not self._require_https_operator():
            return
        _refuse_query(query, "Invalid GitHub request")
        with self._status_request():
            try:
                repositories = self.state.git_settings.github_repositories()
            except (GitSettingsError, GitHubRepositoryLookupError) as exc:
                self._send_json(HTTPStatus.UNPROCESSABLE_ENTITY, {"error": str(exc)})
            except (OSError, RuntimeError, ValueError):
                self._send_json(HTTPStatus.UNPROCESSABLE_ENTITY, {"error": "Could not list repositories. Try again or enter a repository URL."})
            else:
                self._send_json(HTTPStatus.OK, {"repositories": repositories})

    def _publishing_selection(self, path: str, query: str) -> dict[str, Any]:
        if not query:
            return {}
        with _refuse("Invalid publishing query"):
            return publishing_navigation.parse_query(query, workflow_only=path == PUBLISHING_WORKFLOW_STATUS_PATH)

    def _get_publishing(self, path: str, query: str) -> None:
        selection = self._publishing_selection(path, query)
        https = self.headers.get_all("X-Forwarded-Proto") == ["https"]
        self._send_page(render_publishing(self.state, _PAGE_STYLE, read_only=not https, **selection))

    def _get_itch_editor(self, _path: str, query: str) -> None:
        publishing_requests.open_itch_editor(self, query)

    def _get_publishing_workflow(self, path: str, query: str) -> None:
        if not self._require_https_operator() or not self._secure_publishing_discovery():
            return
        fragment = path == publishing_workflow.STATUS_PATH
        with _refuse("Invalid release request"):
            group, workspace, tag, scope, stage = publishing_workflow.parse_query(query)
            if fragment and not workspace:
                raise ValueError("Choose a prepared release")
        with self._status_request(), _refuse(
            "Open the release from its publishing project and try again.",
            HTTPStatus.UNPROCESSABLE_ENTITY, _READ_ERRORS,
        ):
            body = publishing_workflow.render_request(self.state, _PAGE_STYLE, group, workspace, tag, scope, stage,
                                                      fragment=fragment)
        self._send_page(body)

    def _get_rollout(self, path: str, query: str) -> None:
        if not self._secure_publishing_discovery():
            return
        with _refuse("Invalid rollout request"):
            fields = urllib.parse.parse_qs(query, strict_parsing=True, max_num_fields=1)
            if set(fields) != {"id"}:
                raise ValueError("Invalid rollout ID")
            rollout_id = identifier(fields["id"][0])
        with (
            self._status_request(),
            _refuse("Rollout is temporarily unavailable", HTTPStatus.SERVICE_UNAVAILABLE, _READ_ERRORS),
            _refuse("Rollout not found", HTTPStatus.NOT_FOUND, RolloutError),
        ):
            details = rollout_details(self.state.publishing, rollout_id)
            if path == publishing_rollouts.PATH:
                body = publishing_rollouts.render_rollout(self.state, _PAGE_STYLE, details, secure=True)
            else:
                body = publishing_rollouts.render_status(self.state, details, secure=True)
        self._send_page(body)

    def _get_publishing_import(self, _path: str, query: str) -> None:
        if not self._secure_publishing_discovery():
            return
        _refuse_query(query, "Invalid publishing import query")
        self._send_page(publishing_import.render_import(self.state, _PAGE_STYLE))

    def _get_github_project(self, _path: str, query: str) -> None:
        if not self._require_https_operator():
            return
        with _refuse("Invalid GitHub publishing project query"):
            group, service, track = publishing_github.parse_query(query)
        tool = service if service and service != "setup" else "gh"
        if tool not in self.state.features().tools:
            raise _Refusal("Publishing tool is unavailable", HTTPStatus.NOT_FOUND)
        with self._status_request() if service == "setup" else nullcontext(), _refuse(
            "Open the project from Publishing and try again.", HTTPStatus.UNPROCESSABLE_ENTITY, _READ_ERRORS,
        ):
            body = publishing_github.render_setup(self.state, _PAGE_STYLE, group, service, track)
        self._send_page(body)

    def _get_github_plan(self, _path: str, query: str) -> None:
        if not self._require_https_operator():
            return
        with _refuse("Open the GitHub project from Publishing and try again.",
                     HTTPStatus.UNPROCESSABLE_ENTITY, _READ_ERRORS):
            group, service, track = publishing_github.parse_query(query)
            if not group or service or track:
                raise ValueError("Choose a GitHub project")
            body = publishing_github.render_plan(self.state, _PAGE_STYLE, github_group(self.state.publishing, group))
        self._send_page(body)

    def _get_publishing_status(self, path: str, query: str) -> None:
        account = path == PUBLISHING_ACCOUNT_STATUS_PATH
        selection = self._publishing_selection(path, query) if path == PUBLISHING_WORKFLOW_STATUS_PATH else {}
        https = self.headers.get_all("X-Forwarded-Proto") == ["https"]
        if (self.headers.get_all("X-Basaltwater-User") != [self.state.manifest["username"]]
                or account and (os.geteuid() == 0 or not self.state.credential_transport_available() or not https)):
            raise _Refusal("Authenticated panel proxy required", HTTPStatus.FORBIDDEN)
        if query and not selection:
            raise _Refusal("Invalid publishing status query")
        with self._status_request():
            try:
                if account:
                    body = render_publishing_account_status(self.state)
                elif path == PUBLISHING_BUILD_STATUS_PATH:
                    body = render_build_jobs(self.state, refresh=True)
                else:
                    body = render_publishing(self.state, _PAGE_STYLE, workflow_only=True, read_only=not https, **selection)
            except _READ_ERRORS:
                raise status_model.StatusBusy from None
        self._send_page(body)

    def _get_logs(self, _path: str, query: str) -> None:
        with _refuse("Invalid diagnostic filters"):
            filters = parse_diagnostic_query(query)
        if filters.service == "t3code.service" and not self.state.features().t3:
            raise _Refusal("Feature is not configured on this machine", HTTPStatus.NOT_FOUND)
        self._send_page(render_diagnostics(
            filters,
            _PAGE_STYLE,
            self.state.manifest["host"],
            navigation=self.state.navigation("logs"),
            agent_tools=self.state.features().prompts,
            sources=self.state.diagnostic_sources(),
        ))

    def _get_jobs(self, _path: str, query: str) -> None:
        with _refuse("Invalid scheduled job query"):
            load = parse_job_query(query)
        self._send_page(render_jobs(
            load,
            _PAGE_STYLE,
            self.state.manifest["host"],
            navigation=self.state.navigation("jobs"),
            agent_tools=self.state.features().prompts,
        ))

    def _get_github_runner(self, _path: str, query: str) -> None:
        with _refuse("Invalid runner query"):
            load = parse_runner_query(query)
        self._send_page(render_runner_page(
            load, _PAGE_STYLE, self.state.manifest["host"],
            navigation=self.state.navigation("github-runner"),
            csrf=self.state.csrf_token,
            secure=self.state.credential_transport_available() and self.headers.get("X-Forwarded-Proto", "").lower() == "https",
        ))

    def _get_services(self, _path: str, query: str) -> None:
        with _refuse("Invalid local service query"):
            load = _parse_on_demand_query(query)
        self._send_page(render_service_status(self.state, load))

    def _get_overview(self, _path: str, query: str) -> None:
        # Alternate a fixed marker so a section reload cannot become a
        # same-document fragment jump, including with applied Proxmox filters.
        marker = query == "reload=1" or query.startswith("reload=1&")
        filters = query.partition("&")[2] if marker else query
        proxmox_query = None
        if self.state.manifest["system_type"] == "server_proxmox":
            with _refuse("Invalid Proxmox filters"):
                proxmox_query = parse_proxmox_query(filters)
        self._send_page(render_page(self.state, proxmox_query=proxmox_query, reload_marker=marker))

    _PAGES = {
        "/": _get_overview,
        "/admin": _get_admin,
        "/web-reports": _get_web_reports,
        "/agent-inbox": _get_agent_inbox,
        "/agent-tools": _get_agent_tools,
        "/agents": _get_agents,
        "/credentials": _get_credentials,
        "/github-runner": _get_github_runner,
        "/headscale": _get_headscale,
        "/jobs": _get_jobs,
        "/logs": _get_logs,
        "/maintenance-agent": _get_maintenance_agent,
        "/publishing": _get_publishing,
        "/publishing/itch-editor": _get_itch_editor,
        "/services": _get_services,
        "/shares-data": _get_shares_data,
        "/storage": _get_storage,
        GITHUB_LOGIN_STATUS: _get_github_login,
        GITHUB_REPOSITORIES: _get_github_repositories,
        MEDIA_PATH: _get_media,
        PUBLISHING_ACCOUNT_STATUS_PATH: _get_publishing_status,
        PUBLISHING_BUILD_STATUS_PATH: _get_publishing_status,
        PUBLISHING_IMPORT_PATH: _get_publishing_import,
        PUBLISHING_WORKFLOW_STATUS_PATH: _get_publishing_status,
        publishing_github.PATH: _get_github_project,
        publishing_github.PLAN_PATH: _get_github_plan,
        publishing_rollouts.PATH: _get_rollout,
        publishing_rollouts.STATUS_PATH: _get_rollout,
        publishing_workflow.PATH: _get_publishing_workflow,
        publishing_workflow.STATUS_PATH: _get_publishing_workflow,
        t3_panel.PAIRING_PAGE: _get_t3_devices,
    }

    def do_POST(self) -> None:
        parsed = urllib.parse.urlsplit(self.path)
        path = parsed.path
        if path == RUNNER_REGISTRATION_ENDPOINT:
            self._handle_runner_registration(parsed.query)
            return
        if path == WEB_PANEL_NOTIFICATION_ENDPOINT:
            self._handle_notification_ingest()
            return
        action = self._ACTIONS.get(path)
        if action is None:
            self._send(HTTPStatus.NOT_FOUND, "Not found\n", "text/plain")
            return
        if parsed.query:
            self._send(HTTPStatus.BAD_REQUEST, "Invalid action query\n", "text/plain")
            return
        if not self._feature_available(path):
            self._send(HTTPStatus.NOT_FOUND, "Feature is not installed on this machine\n", "text/plain")
            return
        if path in _PROJECT_FORMS and not self._require_https_operator():
            return
        if path in {publishing_git.ACTION, publishing_workflow.ACTION} and not self._secure_publishing_discovery():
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
        elif path in _PUBLISHING_ACTIONS:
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
                       **{route: len(page.FIELDS) + 1 for route, page in _PROJECT_FORMS.items()},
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
        action(self, path, values)

    def _post_headscale(self, _path: str, values: dict[str, list[str]]) -> None:
        if any(len(entries) != 1 for entries in values.values()):
            self._send(HTTPStatus.BAD_REQUEST, "Invalid Headscale form\n", "text/plain")
            return
        try:
            request = web_panel_headscale.submit({key: entries[0] for key, entries in values.items() if key != "csrf"})
        except (OSError, ValueError, RuntimeError) as exc:
            self._send(HTTPStatus.CONFLICT, web_panel_headscale.render(
                self.state, _PAGE_STYLE, error=web_panel_headscale.failure_message(exc)), "text/html")
            return
        self._redirect(web_panel_headscale.review_location(request, integrated=self.state.features().approvals))

    def _post_notification_acknowledge(
        self, _path: str, values: dict[str, list[str]]
    ) -> None:
        if any(len(entries) != 1 for entries in values.values()):
            self._send(HTTPStatus.BAD_REQUEST, "Invalid notification review request\n", "text/plain")
            return
        fields = {key: entries[0] for key, entries in values.items() if key != "csrf"}
        scope = fields.get("scope", "single")
        if scope == "all":
            if set(fields) == {"scope", "items"}:
                try:
                    targets = parse_notification_ack_targets(fields["items"])
                    self.state.acknowledge_notifications(targets=targets)
                except (OSError, RuntimeError, ValueError):
                    self._send(HTTPStatus.BAD_REQUEST, "Could not record notification review\n", "text/plain")
                    return
            elif set(fields) == {"scope", "before"} and fields["before"]:
                try:
                    self.state.acknowledge_notifications(
                        before_received_at=fields["before"],
                    )
                except (OSError, RuntimeError, ValueError):
                    self._send(HTTPStatus.BAD_REQUEST, "Could not record notification review\n", "text/plain")
                    return
            else:
                self._send(HTTPStatus.BAD_REQUEST, "Invalid notification review request\n", "text/plain")
                return
        elif scope == "single":
            if set(fields) - {"scope", "episode", "receipt"} or "episode" not in fields or "receipt" not in fields:
                self._send(HTTPStatus.BAD_REQUEST, "Invalid notification review request\n", "text/plain")
                return
            try:
                self.state.acknowledge_notifications(
                    episode_token=fields["episode"],
                    receipt_marker=fields["receipt"],
                )
            except (OSError, RuntimeError, ValueError):
                self._send(HTTPStatus.BAD_REQUEST, "Could not record notification review\n", "text/plain")
                return
        else:
            self._send(HTTPStatus.BAD_REQUEST, "Invalid notification review request\n", "text/plain")
            return
        self._redirect("/#notifications-heading")

    def _post_storage_scan(self, _path: str, values: dict[str, list[str]]) -> None:
        try:
            mode, view = parse_storage_scan(values)
        except ValueError:
            self._send(HTTPStatus.BAD_REQUEST, "Invalid storage request\n", "text/plain")
            return
        self.state.storage_diagnostics.start(mode=mode)
        self._redirect("/storage" if view == "areas" else f"/storage?view={view}")

    def _post_storage_cleanup(self, _path: str, values: dict[str, list[str]]) -> None:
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
        self._redirect(storage_cleanup.URL)

    def _agent_settings(self, values: dict[str, list[str]]) -> dict[str, str] | None:
        """Return a settings form with one value per field, or refuse the request."""
        if any(len(entries) != 1 for entries in values.values()):
            self._send(HTTPStatus.BAD_REQUEST, "Invalid agent settings request\n", "text/plain")
            return None
        return {key: entries[0] for key, entries in values.items() if key != "csrf"}

    def _post_maintenance_agent(self, _path: str, values: dict[str, list[str]]) -> None:
        submitted = self._agent_settings(values)
        if submitted is None:
            return
        try:
            maintenance_action(submitted)
        except _READ_ERRORS as exc:
            body = render_maintenance(self.state, _PAGE_STYLE, error=str(exc), submitted=submitted)
            self._send(HTTPStatus.UNPROCESSABLE_ENTITY, body, "text/html")
            return
        held = submitted.get("submit") in {"hold", "release"}
        self._redirect("/maintenance-agent" + ("#restart-hold-heading" if held else ""))

    def _post_agent_inbox(self, _path: str, values: dict[str, list[str]]) -> None:
        submitted = self._agent_settings(values)
        if submitted is None:
            return
        try:
            inbox_action(self.state, submitted)
        except _READ_ERRORS as exc:
            body = render_inbox(self.state, _PAGE_STYLE, error=str(exc), submitted=submitted)
            self._send(HTTPStatus.UNPROCESSABLE_ENTITY, body, "text/html")
            return
        self._redirect("/agent-inbox?mailbox=" + urllib.parse.quote(submitted.get("recipient", "operator"), safe=""))

    def _redirect(self, location: str) -> None:
        """Send the browser to a page after an accepted form."""
        self._send(HTTPStatus.SEE_OTHER, "", "text/plain", headers={"Location": location})

    def _post_t3_pairing(self, _path: str, values: dict[str, list[str]]) -> None:
        if (set(values) != {"csrf", "nonce", "device"} or any(len(items) != 1 for items in values.values())
                or values["device"][0] not in {"browser", "other", "remote"}):
            self._send(HTTPStatus.BAD_REQUEST, "Invalid T3 device pairing request\n", "text/plain")
            return
        pairing = self.state.t3_pairing
        if not pairing.consume_nonce(values["nonce"][0]):
            self._send(HTTPStatus.FORBIDDEN, "Pairing form expired. Return to T3 Code devices to try again.\n", "text/plain")
            return
        route = self.state.t3_route()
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
        if device == "remote":
            remote = self.state.manifest.get("remote_host")
            route = {**route, "url": on_host(route["url"], remote, self.state.manifest)}
            if urllib.parse.urlsplit(route["url"]).hostname != remote:
                self._send(HTTPStatus.BAD_REQUEST, "This machine has no Tailscale address\n", "text/plain")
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
        self._redirect("/github-runner?load=1")

    def _secure_publishing_discovery(self) -> bool:
        if (os.geteuid() == 0 or not self.state.credential_transport_available()
                or self.headers.get_all("X-Forwarded-Proto") != ["https"]
                or self.headers.get_all("X-Basaltwater-User") != [self.state.manifest["username"]]):
            self._send(HTTPStatus.FORBIDDEN, "Authenticated HTTPS panel required for publishing discovery\n", "text/plain")
            return False
        return True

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

    # Every form, after do_POST has checked its size, fields and CSRF token.
    _ACTIONS = {
        "/actions/admin/cancel": lambda self, _path, values: agent_requests.handle_admin_cancel(self, values),
        "/actions/agent-inbox": _post_agent_inbox,
        "/actions/headscale": _post_headscale,
        "/actions/maintenance-agent": _post_maintenance_agent,
        NOTIFICATION_ACK_ACTION: _post_notification_acknowledge,
        "/actions/storage-scan": _post_storage_scan,
        storage_cleanup.ACTION: _post_storage_cleanup,
        t3_panel.PAIRING_ACTION: _post_t3_pairing,
        COMPARE_ACTION: lambda self, _path, values: data_requests.handle_data_comparison(self, values),
        publishing_import.ACTION: lambda self, _path, values: publishing_requests.handle_publishing_import(self, values),
        **dict.fromkeys(
            ("/actions/agent-task", "/actions/agent-task/save", "/actions/agent-diagnostics", "/actions/agent-tool/prepare"),
            agent_requests.handle_agent_action,
        ),
        **dict.fromkeys(("/actions/data/review", "/actions/data/submit", VERIFY_ACTION), data_requests.handle_data_action),
        **dict.fromkeys(_review_steps("samba"), data_requests.handle_samba_action),
        **dict.fromkeys(_review_steps("shares"), data_requests.handle_share_action),
        **dict.fromkeys(_review_steps("routines"), data_requests.handle_routine_action),
        **dict.fromkeys(
            ("/actions/credentials/identity", "/actions/credentials/github", "/actions/credentials/github-remove",
             GITHUB_LOGIN_ACTION, GITHUB_CANCEL_ACTION, GITHUB_CHECK_ACTION),
            publishing_requests.handle_credential_action,
        ),
        **dict.fromkeys(_PUBLISHING_ACTIONS, publishing_requests.handle_publishing_action),
        **dict.fromkeys(_PROJECT_FORMS, lambda self, path, values: publishing_requests.handle_project_form(self, values, _PROJECT_FORMS[path])),
        **dict.fromkeys(
            (publishing_releases.ACTION, publishing_releases.ITCH_CHANNELS_ACTION, publishing_rollouts.RELEASES_ACTION,
             "/actions/publishing/steam-catalog"),
            publishing_requests.handle_publishing_lookup,
        ),
    }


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
