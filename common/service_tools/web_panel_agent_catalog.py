"""Prompt templates, storage operation descriptions and inspection access guidance."""

from __future__ import annotations

from typing import Any

from common.service_tools.web_panel_agent_display import _escape
from lib.agent_task_templates import (
    ACTIONABLE_RESULT_PROMPT, HOST_REVIEW_PROMPT, HOST_REVIEW_SETTINGS, NETWORK_REVIEW_PROMPT,
    STORAGE_REVIEW_PROMPT, UPDATE_REVIEW_PROMPT,
)
from lib.agent_tasks import DEFAULT_TIMEOUT_MINUTES
from lib.maintenance_defaults import (
    PODMAN_IMAGE_PRESSURE_RETENTION_DAYS, PODMAN_IMAGE_RETENTION_DAYS, PODMAN_KEEP_LABEL,
    USER_CACHE_FREE_MAX_BYTES, USER_CACHE_FREE_MIN_BYTES,
)


PROMPT_TEMPLATES = {
    "maintenance": {
        "scope": "host", "description": "Inspect resources, services, update timers, and agent readiness.",
        "title": "Host maintenance review", **HOST_REVIEW_SETTINGS, "interval": "once",
        "prompt": HOST_REVIEW_PROMPT + "Inspect this host's resource usage, failed services, update timers, reboot state, and agent readiness using available Basaltwater diagnostics. Check T3 Code only if installed. Summarize issues, evidence, and recommended repairs. Do not change the host or expose credentials.",
    },
    "updates": {
        "scope": "host", "title": "Check Debian update health",
        "description": "Check package consistency, held updates, index age, and reboot evidence.",
        **HOST_REVIEW_SETTINGS, "interval": "once", "timeout_minutes": 15,
        "prompt": HOST_REVIEW_PROMPT + UPDATE_REVIEW_PROMPT,
    },
    "network": {
        "scope": "host", "title": "Check network and clock readiness",
        "description": "Inspect routes, resolver and clock state, and configured endpoint reachability.",
        **HOST_REVIEW_SETTINGS, "interval": "once", "timeout_minutes": 15,
        "prompt": HOST_REVIEW_PROMPT + NETWORK_REVIEW_PROMPT,
    },
    "backups": {
        "scope": "host", "title": "Check backup health",
        "description": "Check backup freshness, job results, and existing verification evidence.",
        **HOST_REVIEW_SETTINGS, "interval": "once", "timeout_minutes": 15,
        "prompt": HOST_REVIEW_PROMPT + "Identify this host's configured backup jobs using available Basaltwater diagnostics, timer state, and readable job metadata or logs. Check the last successful backup, recent failures, next scheduled run, destination capacity when available, retention metadata, and any existing integrity-check or restore-test evidence. If a backup is running, report its state. Distinguish successful job completion from verified recoverability; report missing configuration or inaccessible evidence explicitly. Summarize issues and recommended follow-up. Do not start backups, restore data, change retention, delete files, or expose backup contents or credentials.",
    },
    "storage": {
        "scope": "host", "title": "Review storage cleanup",
        "description": "Select a safe cleanup, request approval to apply it, and verify reclaimed space.",
        "mode": "inspect", "interval": "once", "network": False, "timeout_minutes": 15,
        "storage_operation": "review",
        "prompt": STORAGE_REVIEW_PROMPT,
    },
    "incident": {
        "scope": "host", "title": "Triage a service incident",
        "description": "Correlate failed units, recent errors, and resource pressure.",
        **HOST_REVIEW_SETTINGS, "interval": "once", "timeout_minutes": 20,
        "prompt": HOST_REVIEW_PROMPT + "Use available Basaltwater diagnostics and readable service-manager state or recent logs to identify unhealthy services on this host. Check resource pressure, unit state, recent failures, dependency failures, and relevant configuration evidence. Check T3 Code only if installed. Correlate timestamps and distinguish symptoms from likely causes. If no failure is evident, report that and the checks performed. Summarize affected services, evidence, likely causes, and recommended next diagnostic or repair steps. Do not restart services, change configuration, install packages, or expose credentials.",
    },
    "certificates": {
        "scope": "host", "title": "Check certificate expiry",
        "description": "Inspect certificate lifetimes, renewal jobs, and configuration gaps.",
        **HOST_REVIEW_SETTINGS, "interval": "once", "timeout_minutes": 10,
        "prompt": HOST_REVIEW_PROMPT + "Inspect public certificates served by explicitly configured HTTPS endpoints with bounded TLS probes, readable public certificate metadata, and renewal timer or job state. Do not assume access to root-owned certificate directories. Report expiry dates and remaining lifetimes, highlighting certificates expired or expiring within 30 days. Check recent renewal failures where evidence is readable. Distinguish local certificate metadata from a verified live endpoint; report inaccessible or missing evidence. Recommend follow-up for renewal or configuration gaps. Do not read private keys, issue or replace certificates, change trust stores, reload services, or expose credentials.",
    },
    "t3-readiness": {
        "requires": "t3", "scope": "host", "title": "Check T3 Code readiness",
        "description": "Check the user service, runtime, agent tools, and saved readiness evidence.",
        **HOST_REVIEW_SETTINGS, "interval": "once", "timeout_minutes": 15,
        "prompt": HOST_REVIEW_PROMPT + "Inspect the configured or installed T3 Code runtime using available Basaltwater agent diagnostics without repair options. Check user-service state, runtime and installed version evidence, terminal agent availability, local credential metadata, Git identity readiness, and maintenance holds. Distinguish file presence from verified authentication. Report failures and missing evidence with suggested next steps. Do not update tools, restart services, rotate credentials, read or reveal pairing passwords or credential contents, or change the host.",
    },
    "containers": {
        "requires": "containers", "scope": "host", "title": "Review container health",
        "description": "Inspect Docker or Podman health, resource use, and storage pressure.",
        **HOST_REVIEW_SETTINGS, "interval": "once", "timeout_minutes": 15,
        "prompt": HOST_REVIEW_PROMPT + "Use the installed Docker or Podman CLI for bounded read-only inspection of local containers, health status, restart counts, resource usage, and image or volume storage metadata. Check available recent error evidence without dumping environment variables or secrets. Command presence does not prove daemon access; report unavailable sockets, permissions, or health checks explicitly. Identify failing containers and cleanup candidates with evidence. Do not start, stop, restart, exec into, pull, build, prune, remove, or change containers, images, volumes, or networks.",
    },
    "web-hosting": {
        "requires": "web_hosting", "scope": "host", "title": "Review web hosting",
        "description": "Check gateway registrations, Nginx state, and local upstream evidence.",
        **HOST_REVIEW_SETTINGS, "interval": "once", "timeout_minutes": 15,
        "prompt": HOST_REVIEW_PROMPT + "Inspect basaltwater-web forward list --json and preview list --json, readable Nginx metadata, service state and bounded error evidence. Cover ordinary forwards as well as managed previews; old preview names may be ordinary forwards. Identify missing roots, failed upstreams and certificate/route gaps. Check ownership and active use before proposing exact repairs or retirement; age or one failed probe does not prove abandonment. Use the appropriate preview stop or forward remove command in an approved follow-up, with readiness rechecks and verification. Route removal alone frees no project storage; handle retained project files separately. Distinguish saved configuration, TCP readiness and verified HTTP/public health. Report denied evidence. Do not publish, modify routes/configuration, reload services, renew certificates or expose private data in this review.",
    },
    "shared-storage": {
        "requires": "shared_storage", "scope": "host", "title": "Check shared storage",
        "description": "Check configured SMB shares and existing CIFS or SSHFS mounts.",
        **HOST_REVIEW_SETTINGS, "interval": "once", "timeout_minutes": 15,
        "prompt": HOST_REVIEW_PROMPT + "Inspect configured Samba shares and existing CIFS or SSHFS mount metadata using available Basaltwater diagnostics and readable local configuration. Check local service state, mount presence, ownership, relevant errors, and existing backup coverage. Keep checks bounded: avoid traversing unavailable network mounts, reading shared file contents, or printing credentials and mount passwords. An installed client does not prove a share is configured or reachable; report missing evidence. Do not mount, unmount, reconnect, chmod, change share configuration, delete files, or copy data.",
    },
    "remote-desktop": {
        "requires": "remote_desktop", "scope": "host", "title": "Check remote desktop readiness",
        "description": "Inspect xrdp, session-manager state, and recent connection failures.",
        **HOST_REVIEW_SETTINGS, "interval": "once", "timeout_minutes": 10,
        "prompt": HOST_REVIEW_PROMPT + "Inspect configured remote desktop access, xrdp and session-manager service state, readable session configuration, and bounded recent connection or startup errors. Report missing desktop components, service failures, and relevant permission or certificate evidence. Local readiness does not prove a remote client can connect; distinguish those checks. Do not open or capture another user's desktop, terminate sessions, restart services, modify accounts or configuration, or expose credentials.",
    },
    "homebox-health": {
        "requires": "homebox", "scope": "host", "title": "Check HomeBox data protection",
        "description": "Review service health and backup coverage for inventory and attachments.",
        **HOST_REVIEW_SETTINGS, "interval": "once", "timeout_minutes": 15,
        "prompt": HOST_REVIEW_PROMPT + "Inspect the configured HomeBox service using available Basaltwater diagnostics, readable service metadata, and bounded recent error logs. Identify inventory database and attachment storage paths from configuration without reading their contents. Check available capacity and existing backup-job evidence covering both database and attachments; distinguish job completion from restore verification. Report missing coverage, service failures, and inaccessible evidence. Do not change inventory, query private records, start backups, restore data, copy database files, restart services, or expose credentials.",
    },
    "gogs-health": {
        "requires": "gogs", "scope": "host", "title": "Check Gogs repository hosting",
        "description": "Review service errors, repository storage, and existing backup evidence.",
        **HOST_REVIEW_SETTINGS, "interval": "once", "timeout_minutes": 15,
        "prompt": HOST_REVIEW_PROMPT + "Inspect the configured or installed Gogs service using readable local service and configuration metadata and bounded recent error logs. Identify repository, database, and attachment storage locations without reading private repository or database contents. Check capacity, relevant ownership evidence, and existing backup coverage. Distinguish configured locations from verified availability and report inaccessible evidence. Recommend follow-up for failures or protection gaps. Do not change users or repositories, run repository hooks, migrate data, restart services, start backups, or expose credentials.",
    },
    "antistatic-health": {
        "requires": "antistatic", "scope": "host", "title": "Check Antistatic services",
        "description": "Review configured lobby and database service state and recent errors.",
        **HOST_REVIEW_SETTINGS, "interval": "once", "timeout_minutes": 15,
        "prompt": HOST_REVIEW_PROMPT + "Inspect the configured Antistatic lobby and database services using available Basaltwater diagnostics, readable service metadata, and bounded recent error logs. Check service state, dependency failures, resource pressure, database storage capacity, and existing backup-job evidence where available. Distinguish configuration from verified application readiness and report unavailable checks. Do not query player records, send game requests, modify databases, restart services, start backups, or expose credentials.",
    },
    "notifications-health": {
        "requires": "notifications", "scope": "host", "title": "Check notification delivery",
        "description": "Inspect receiver configuration and existing delivery evidence.",
        **HOST_REVIEW_SETTINGS, "interval": "once", "timeout_minutes": 10,
        "prompt": HOST_REVIEW_PROMPT + "Inspect the configured Basaltwater panel notification receiver using available diagnostics and readable non-secret configuration or existing delivery logs. Check panel and proxy service state, accepted-event timestamps, sender failure or retry evidence, and relevant throttling or authentication errors. No recent events alone does not prove delivery is broken; report expected cadence only when configured evidence supports it. Redact sender links and bearer tokens. Do not reveal or rotate tokens, send test notifications or messages, change sender configuration, or restart services.",
    },
    "privilege-health": {
        "requires": "privilege", "scope": "host", "title": "Check privilege approval readiness",
        "description": "Review broker service, policy metadata, and available audit evidence.",
        **HOST_REVIEW_SETTINGS, "interval": "once", "timeout_minutes": 15,
        "prompt": HOST_REVIEW_PROMPT + "Inspect the configured Basaltwater privilege approval broker using available diagnostics, readable service and policy metadata, and sanitized audit evidence. Check broker service state, socket or endpoint configuration, policy coverage, and recent denial or execution errors. Report inaccessible evidence and distinguish configured permissions from verified readiness. Do not read approval credentials, submit or approve requests, execute privileged commands, change policies or allowlists, restart services, or expose secrets.",
    },
}

PROMPT_TEMPLATES["daily-maintenance"] = {
    **PROMPT_TEMPLATES["maintenance"], "title": "Daily maintenance checks", "interval": "daily",
    "description": "Schedule a read-only host review every day; no automatic repairs.",
}
for _template in PROMPT_TEMPLATES.values():
    _template["prompt"] += " " + ACTIONABLE_RESULT_PROMPT
del _template

_STORAGE_OPERATIONS = {
    "none": ("None (default)", "No fixed host storage operation."),
    "review": ("Review host storage", "Collect bounded host storage metadata and native Go, Podman and npm cleanup previews as evidence for sandboxed Codex. No cleanup."),
    "npm-content-cache": ("Delete npm downloaded content cache", "Delete only ~/.npm/_cacache in the worker account's home after ownership and activity checks. Preserve npx tools, custom caches and configuration. Future installs may download packages again."),
    "go-build-cache": ("Clean Go build cache", "Run native go clean -cache against the account's validated GOCACHE after ownership and activity checks. Preserve the module cache and source; future builds may recompile."),
    "podman-images": ("Clean rootless Podman images", (
        f"Apply the existing rootless Podman age/reference-aware policy: images older than {PODMAN_IMAGE_RETENTION_DAYS} days, "
        f"or {PODMAN_IMAGE_PRESSURE_RETENTION_DAYS} day under pressure (free bytes below 20% of filesystem capacity, "
        f"clamped to {USER_CACHE_FREE_MIN_BYTES}–{USER_CACHE_FREE_MAX_BYTES} bytes). Age uses creation time. "
        f"Retain container-referenced images, {PODMAN_KEEP_LABEL}-labelled images and their required parents. "
        "Remove eligible old, unmounted, unpinned abandoned Buildah builders, then eligible images by exact ID without forced removal or parent pruning. "
        "Preserve ordinary containers, volumes and persistent build caches; defer for active workloads."
    )),
}


def _render_storage_operation(operation: str, *, approval: bool = False) -> str:
    """Show the fixed host scope independently of model-written prompt text."""
    if operation == "none":
        return ""
    description = _STORAGE_OPERATIONS.get(operation, ("Unsupported operation", "Cannot run an unsupported operation."))[1]
    execution = ("A non-root host worker collects evidence; Codex reviews it in its sandbox."
                 if operation == "review" else
                 "A non-root host worker runs this fixed operation deterministically, without model commands. "
                 "The prompt cannot choose paths or argv. Cleanup requires Workspace changes, selected directory, "
                 "command network off, temporary writes off, no additional writable directories, fresh persistence, "
                 "Once, no goal continuation and one run attempt. Deletion is irreversible.")
    pending = " This proposal is inert until approved; approval authorizes only the selected fixed operation and policy." if approval else ""
    return (f'<p class="agent-help"><strong>Host storage operation: <code>{_escape(operation)}</code></strong> '
            f'{_escape(description)} {_escape(execution + pending)}</p>')


def _render_inspection_access(task: dict[str, Any], *, blocked: bool = False) -> str:
    if task.get("mode") != "inspect":
        return ""
    from common.service_tools.web_panel_agent_tools import TOOLS

    template = next((key for key, value in PROMPT_TEMPLATES.items()
                     if value["scope"] == "host" and value.get("workspace") == "run-directory"
                     and value["title"] == task.get("title")), None)
    tool = next((key for key, (title, _, group, mode, _, _) in TOOLS.items()
                 if group == "System" and mode == "workspace" and title == task.get("title")), None)
    if template is None and tool is None and not blocked:
        return ""
    target, label = "/agents?view=templates", "Review task templates"
    if template:
        target, label = "/agents?template=" + template, "Review current host-check template"
    elif tool:
        target, label = "/agent-tools?tool=" + tool, "Review current guided task"
    return f'''<aside class="agent-panel"><strong>Inspection access is restricted</strong>
<p class="agent-help">Inspect only can block local service sockets and endpoint probes. Saved tasks and Reuse run settings keep their original access.</p>
<a class="refresh-link" href="{target}">{label}</a>
<p class="agent-help">Live host-check templates use command network access and a private run directory, with prompts that prohibit host changes. Review and submit a new task, then pause the old schedule if replacing it. Opening a template does not change or queue saved work.</p></aside>'''


def _render_templates(selected: str, templates: dict[str, dict[str, Any]]) -> str:
    links = []
    for key, template in templates.items():
        mode = "Inspect only" if template["mode"] == "inspect" else "Workspace changes"
        interval = {"once": "Once", "daily": "Daily", "weekly": "Weekly"}[template["interval"]]
        runtime = template.get("timeout_minutes", DEFAULT_TIMEOUT_MINUTES)
        current = ' aria-current="true"' if key == selected else ""
        permissions = []
        if template["network"]:
            permissions.append("command network")
        if template.get("temporary_files"):
            permissions.append("temporary writes")
        if template.get("workspace") == "run-directory":
            permissions.append("private run directory")
        if template.get("web_search") == "live":
            permissions.append("live web search")
        settings = " · ".join([mode, interval, f"{runtime} min cap", *permissions])
        availability = f'<small>{_escape(template["availability"])}</small>' if template.get("availability") else ""
        links.append(f'<a class="agent-template" href="/agents?template={_escape(key)}"{current}><strong>{_escape(template["title"])}</strong><span>{_escape(template["description"])}</span>{availability}<small>{_escape(settings)}</small></a>')
    if not links:
        return ""
    return ('<details class="agent-template-group" open><summary>Host checks and maintenance · '
            f'{len(links)} templates</summary>{"".join(links)}</details>')
