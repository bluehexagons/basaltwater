"""Development-only adapters for real panel handlers; never installed on targets."""

from __future__ import annotations

from contextlib import ExitStack
import copy
from pathlib import Path
import threading
import time
from unittest.mock import patch
import uuid

from common.service_tools import web_panel_admin as admin
from common.service_tools import web_panel_approval as approval
from common.service_tools import web_panel_data_actions as data_actions
from common.service_tools import web_panel_samba as samba
from common.service_tools import web_panel_share_actions as share_actions
from common.service_tools import web_panel_routine_actions as routine_actions
from lib.samba_shares import share_label, share_name
from common.service_tools import web_panel_agents as agents
from common.service_tools import web_panel_diagnostics as diagnostics
from common.service_tools import web_panel_github_runner as github_runner
from common.service_tools import web_panel_host as host
from common.service_tools import web_panel_jobs as jobs
from common.service_tools import web_panel_maintenance as maintenance
from common.service_tools import web_panel_service as panel
from common.service_tools import web_panel_publishing_requests as publishing_requests
from common.service_tools import web_panel_storage as storage
from common.service_tools import web_panel_storage_cleanup as cleanup
from common.service_tools import web_panel_shares_data as shares_data
from common.service_tools import web_panel_t3 as t3
from common.service_tools.web_panel_features import PanelFeatures
from lib.agent import tasks as agent_tasks
from lib.agent import task_followups as agent_task_followups
from lib.agent.inbox import AgentInbox
from lib.atomic_io import read_json_file, write_json_atomic
from lib.github_runner_config import MINIMUM_RUNNER_VERSION, validate_policy as validate_runner_policy
from lib.maintenance_agent_config import DEFAULTS, validate_policy
from lib.proxmox.panel import sanitize_cluster
from lib.validation import validate_git_author_email, validate_git_author_name, validate_github_token, validate_runner_registration_token
from scripts.panel_samples import finding_catalog_page, job_rows, shares_data_snapshot
from scripts.panel_approval_samples import admin_preview, admin_request, privilege_request, script_sample, simulate_script
from scripts.panel_secret_samples import SecretSamples
from scripts.panel_storage_samples import storage_snapshot

SCENARIOS = ("minimal", "full", "empty", "degraded", "proxmox")


def proxmox_snapshot() -> dict:
    """Use public snapshot literals so the fixture never probes a Proxmox host."""
    gib = 1024**3
    guests = [
        {"node": node, "type": kind, "vmid": vmid, "name": name, "status": status, "template": template,
         "tags": tags, "cpu": cpu, "maxcpu": cores, "mem": used * gib if used is not None else None,
         "maxmem": ram * gib if ram is not None else None, "disk": None,
         "maxdisk": 64 * gib, "uptime": 86400 if status == "running" else None}
        for node, kind, vmid, name, status, template, tags, cpu, cores, used, ram in (
            ("pve1", "qemu", 100, "build-agent", "running", False, ["ci", "production"], .64, 12, 20, 32),
            ("pve1", "lxc", 101, "web-services", "running", False, ["production", "web"], .14, 4, 3, 8),
            ("pve1", "qemu", 102, "test-workstation", "stopped", False, ["lab"], None, 8, None, 32),
            ("pve1", "qemu", 9000, "debian-template", "stopped", True, ["template"], None, 2, None, 2),
            ("pve2", "qemu", 200, "database-primary", "running", False, ["production", "database"], .36, 8, 18, 32),
            ("pve2", "lxc", 201, "metrics", "running", False, ["monitoring"], None, 2, 1, 4),
            ("pve3", "qemu", 300, "archive-worker", "unknown", False, ["lab"], None, None, None, None),
        )
    ]
    pools = [{"node": node, "type": "storage", "storage": name, "status": status,
              "plugintype": kind, "shared": shared, "disk": used * gib, "maxdisk": total * gib}
             for node, name, status, kind, shared, used, total in (
                 ("pve1", "local-lvm", "available", "lvmthin", False, 85, 100),
                 ("pve1", "shared-ceph", "available", "rbd", True, 620, 1000),
                 ("pve2", "shared-ceph", "available", "rbd", True, 620, 1000),
                 ("pve3", "local-zfs", "unknown", "zfspool", False, 200, 500))]
    nodes = [{"type": "node", "node": node, "status": status, "cpu": cpu, "maxcpu": cores,
              "mem": used * gib if used is not None else None, "maxmem": ram * gib,
              "disk": None, "maxdisk": None, "uptime": 172800 if status == "online" else None}
             for node, status, cpu, cores, used, ram in (
                 ("pve1", "online", .72, 16, 40, 64), ("pve2", "online", .38, 16, 28, 64),
                 ("pve3", "offline", None, 8, None, 32))]
    now = int(time.time())
    return {
        "available": True, "scope": "cluster", "inventory": True, "inventory_complete": True,
        "generated_at": now, "node": "pve1", "version": "9.1.0", "guests": guests, "storage": pools,
        "nodes": nodes, "issues": [],
        "cluster": sanitize_cluster([{"type": "cluster", "name": "development-lab", "quorate": 1},
                                    *[{"type": "node", "name": row["node"], "local": int(row["node"] == "pve1"),
                                       "online": int(row["status"] == "online")} for row in nodes]]),
        "tasks": {"available": True, "items": [
            {"upid": "synthetic-" + str(index), "node": node, "type": kind, "vmid": vmid,
             "starttime": now - age, "endtime": None if status == "running" else now - age + 30, "status": status}
            for index, (node, kind, vmid, age, status) in enumerate((
                ("pve1", "qmigrate", 100, 120, "running"), ("pve2", "qmstart", 200, 600, "failed"),
                ("pve1", "vzstart", 101, 900, "success"), ("pve2", "cephcreateosd", None, 1800, "warning")))]},
        "guest_details": [
            {"node": "pve1", "type": "qemu", "vmid": 100, "address_status": "available",
             "addresses": ["192.0.2.100", "2001:db8::100"],
             "links": [{"label": "Build dashboard", "url": "https://build.example.test/"}]},
            {"node": "pve1", "type": "lxc", "vmid": 101, "address_status": "available",
             "addresses": ["192.0.2.101"], "links": [{"label": "Application", "url": "https://app.example.test/"}]},
            {"node": "pve1", "type": "qemu", "vmid": 102, "address_status": "not_running", "addresses": [], "links": []},
        ],
        "health": {
            "zfs": {"status": "available", "node": "pve1", "pools": [
                {"name": "rpool", "state": "DEGRADED", "scan": "scrub repaired 0B; one device needs attention",
                 "read": 2, "write": 0, "cksum": 1}]},
            "ceph": {"status": "available", "state": "HEALTH_WARN", "checks": ["1 host is down", "Reduced data availability"]},
        },
    }


def _request_target(row: dict) -> str:
    """Name the subject of a request as the broker's listings do."""
    plan = row.get("plan", {"operation": "admin.run", "parameters": {"action": row["action"]}})
    key = {"admin.run": "action", "script.run": "interpreter", "service.restart": "unit",
           "software.install": "name", "secret.grant": "name"}.get(plan["operation"], "")
    return plan["parameters"].get(key, "")


class Scenario:
    """Replace host boundaries while keeping form parsing and local stores real."""

    def __init__(self, state: panel.WebPanelState, name: str, stack: ExitStack) -> None:
        if name not in SCENARIOS:
            raise ValueError("Unknown panel scenario")
        self.state, self.name, self.stack = state, name, stack
        self.home = Path(state.agent_tasks.home)
        self.path = self.home / "scenario.json"
        self.lock = threading.RLock()
        self.secrets = SecretSamples(self.home, name)
        self.data = read_json_file(str(self.path)) if self.path.exists() else {
            "name": "Development Operator", "email": "operator@example.test", "github_present": False,
            "requests": [script_sample()] if name == "full" else [],
            "secret_requests": self.secrets.requests() if name == "full" else [],
            "policy": {**DEFAULTS, "enabled": True}, "hold": False, "checked": False,
        }
        self.features = PanelFeatures(admin_page=name != "proxmox") if name in {"minimal", "proxmox"} else PanelFeatures(
            tools=frozenset({"codex", "git", "gh", "butler", "steamcmd"}), t3=True, maintenance=True, admin=True,
            github_runner=True,
        )
        self.install()

    def replace(self, target, attribute: str, **kwargs) -> None:
        self.stack.enter_context(patch.object(target, attribute, **kwargs))

    def save(self) -> None:
        write_json_atomic(str(self.path), self.data)

    def install(self) -> None:
        state = self.state
        self.replace(state, "features", return_value=self.features)
        self.replace(approval, "configured_panel_features", return_value=self.features)
        mounts = []
        if self.name in {"full", "proxmox", "degraded"}:
            for target, device, used, inodes in (
                ("/", "/dev/vda1", 96 if self.name == "degraded" else 52, 12),
                ("/srv/project archive", "/dev/vdb1", 83, 97 if self.name == "degraded" else 35),
                ("/boot/efi", "/dev/vda2", 18, 0),
            ):
                mounts.append(host._filesystem({
                    "target": target, "source": device, "fstype": "ext4" if inodes else "vfat", "options": "rw",
                    "size": 100 * 1024**3, "used": used * 1024**3, "avail": (100 - used) * 1024**3,
                    "ino.total": 1000000 if inodes else 0, "ino.used": inodes * 10000, "ino.avail": (100 - inodes) * 10000,
                }))
        self.replace(panel, "collect_system_overview", return_value=[
            {"label": label, "value": value, "description": "Synthetic development data"}
            for label, value in (("Uptime", "2d 6h"), ("Memory", "94% used" if self.name == "degraded" else "24% used"),
                                 ("Swap", "8% used"), ("Root disk", "96% used" if self.name == "degraded" else "52% used"),
                                 ("CPU load", "0.32"), ("Root inodes", "12% used"))
        ] + mounts)
        self.replace(state, "audit_snapshot", return_value={
            "status": "unavailable" if self.name == "degraded" else "ok", "events": [],
            "generated_at": None if self.name == "degraded" else time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
            "issues": ["Synthetic audit collector unavailable"] if self.name == "degraded" else [],
        })
        self.replace(state, "notification_events", return_value=[])
        self.replace(panel, "collect_service_health", return_value=[] if self.name == "empty" else [
            {"label": "Synthetic web service", "value": "failed" if self.name == "degraded" else "active",
             "description": "nginx.service · simulated", "unit": "nginx.service"},
            {"label": "Synthetic SSH service", "value": "active", "description": "ssh.service · simulated", "unit": "ssh.service"},
        ])
        timers = [] if self.name == "empty" else job_rows()
        sources = {"nginx.service": "Synthetic web service", "ssh.service": "Synthetic SSH service",
                   **{job["service"]: job["label"] for job in timers}}
        if self.features.t3:
            sources["t3code.service"] = "T3 Code"
        self.replace(state, "diagnostic_sources", return_value=sources)
        t3_state = "failed" if self.name == "degraded" else "active"
        self.replace(t3, "_collect_health", side_effect=lambda upstream: (
            t3_state, "0.1.14" if t3_state == "active" else None, upstream,
        ))
        self.replace(panel, "discover_basaltwater_web_services", return_value=[{
            "label": "HTTPS service: t3code", "url": "https://coding.example.test:8445/",
            "description": "not responding" if self.name == "degraded" else "live",
            "application": "t3code", "upstream": "http://127.0.0.1:3773",
        }] if self.features.t3 else [])
        self.replace(panel, "discover_certificate_trust", return_value=None)
        if self.name == "proxmox":
            state.manifest.update(system_type="server_proxmox", title="Proxmox development cluster")
            self.replace(panel, "load_proxmox_snapshot", return_value=proxmox_snapshot())
        self.replace(jobs, "collect_jobs", return_value=jobs.JobSnapshot(
            timers,
            ["Synthetic timer collection incomplete"] if self.name == "degraded" else [], absent=9,
        ))
        self.replace(github_runner, "collect_runner_status", side_effect=self.runner_status)
        self.replace(panel, "submit_registration", side_effect=self.register_runner)
        self.replace(storage, "load_storage_snapshot", side_effect=lambda: shares_data_snapshot(self.name))
        self.replace(shares_data, "load_findings", side_effect=finding_catalog_page)
        self.replace(diagnostics, "collect_diagnostics", side_effect=self.diagnostics)
        self.replace(agents, "_tool_path", side_effect=lambda tool, home: "/fixture/" + tool if tool in self.features.tools else None)
        self.replace(agent_tasks, "_tool_path", side_effect=lambda tool, home: "/fixture/" + tool if tool in self.features.tools else None)
        self.replace(agents, "codex_models", return_value=[])
        self.replace(agents, "_available_templates", return_value={
            key: value for key, value in agents.PROMPT_TEMPLATES.items() if "requires" not in value
        })
        self.replace(agents, "worker_status", return_value={"installed": False, "running": False})
        self.replace(state.agent_diagnostics, "snapshot", side_effect=self.agent_diagnostics)
        self.replace(state.agent_diagnostics, "trigger", side_effect=self.collect_agent_diagnostics)
        self.replace(state.storage_diagnostics, "snapshot", side_effect=lambda: storage_snapshot(
            loaded=bool(self.data.get("storage_loaded")), degraded=self.name == "degraded",
            mode=self.data.get("storage_mode", "quick")))
        self.replace(state.storage_diagnostics, "status_summary", side_effect=lambda: {
            key: value for key, value in state.storage_diagnostics.snapshot().items()
            if key in {"state", "scan_mode", "started_at", "finished_at"}
        })
        self.replace(state.storage_diagnostics, "start", side_effect=self.collect_storage)
        self.replace(cleanup, "inspect_cleanup", side_effect=self.inspect_cleanup)
        self.replace(cleanup, "generated_cleanup", side_effect=self.generated_cleanup)
        self.replace(state.git_settings, "snapshot", side_effect=self.identity)
        self.replace(state.git_settings, "set_identity", side_effect=self.set_identity)
        self.replace(state.git_settings, "set_github_token", side_effect=self.set_token)
        self.replace(state.git_settings, "remove_github_token", side_effect=lambda: self.set_token(None))
        state.admin.integrated = True
        state.admin.approval_url = "/approvals"
        self.replace(admin, "exchange", side_effect=self.exchange)
        self.replace(data_actions, "exchange", side_effect=self.exchange)
        self.replace(state.data.previews, "prepare", side_effect=self.compare_sample)
        self.replace(samba, "exchange", side_effect=self.exchange)
        self.replace(share_actions, "exchange", side_effect=self.exchange)
        self.replace(routine_actions, "exchange", side_effect=self.exchange)
        self.replace(agent_task_followups, "exchange", side_effect=self.exchange)
        self.replace(agent_task_followups, "load_policy", return_value={"services": {"example.service": "approve"}})
        self.replace(maintenance, "load_policy", side_effect=lambda: copy.deepcopy(self.data["policy"]))
        self.replace(maintenance, "load_reports", side_effect=self.reports)
        self.replace(maintenance, "configure_policy", side_effect=self.policy)
        self.replace(maintenance, "request_check", side_effect=self.check)
        self.replace(maintenance, "inspect_agent_maintenance", side_effect=lambda: {
            "active": self.data["hold"], "status": "active" if self.data["hold"] else "inactive", "expires_at": "synthetic expiry",
        })
        self.replace(maintenance, "hold_agent_maintenance", side_effect=self.hold_for_hours)
        self.replace(maintenance, "release_agent_maintenance", side_effect=lambda: self.hold(False))
        # Publishing provider/file operations deliberately stop at this boundary.
        self.replace(state.publishing, "status", return_value={
            key: [] for key in ("projects", "tools", "accounts", "artifacts", "runs", "jobs", "drafts", "releases")
        })
        self.replace(state.publishing_auth, "views", return_value=[])
        self.replace(publishing_requests, "publishing_action", side_effect=ValueError("Publishing provider operations are unavailable in the development fixture"))
        # Exercise the real scheduler and task store with an entirely synthetic executor.
        self.replace(agent_tasks, "execute_prompt", side_effect=self.execute)
        self.replace(state.agent_tasks.contexts, "prepare", side_effect=lambda task, run: {
            "directory": str(self.home), "context_directory": str(self.home), "log_path": "",
        })
        state.agent_tasks._background_tick = None
        marker = self.home / "seeded"
        if not marker.exists():
            if self.name in {"full", "degraded"}:
                AgentInbox(str(self.home)).send("worker-build", "operator", "Synthetic build completed. Review the artifact before publishing.")
                state.agent_tasks.create({"title": "Example inspection", "prompt": "Inspect the synthetic host.",
                                          "directory": str(self.home), "mode": "inspect", "interval": "once"}, run_now=False, draft=True)
            marker.touch(mode=0o600)

    def identity(self) -> dict:
        return {"available": True, "git_error": "", "github_error": "", **{
            key: self.data[key] for key in ("name", "email", "github_present")
        }}

    def compare_sample(self, fields: dict) -> dict:
        source = fields["file"]
        if source != "/srv/archive/documents/notes.txt":
            return {"versions": [{"label": "Current file", "path": source, "note": "No preview in this fixture."},
                                 {"label": "Alternate version", "note": "No mirror copy in this fixture."}], "observation": ""}
        choices = [{"key": key, "label": "Mirror copy", "path": path} for key, path in (
            ("a" * 64, "/mnt/replica/archive/documents/notes.txt"), ("b" * 64, "/srv/backups/archive/documents/notes.txt"))]
        alternate = next((choice for choice in choices if choice["key"] == fields.get("alternate")), choices[0])
        excerpt = "Meeting notes · November" if alternate == choices[0] else "Meeting notes · October"
        now = time.time_ns()
        return {"versions": [{"label": label, "path": path, "text": text, "size": len(text.encode()), "mtime_ns": now,
                              "can_restore": label == "Mirror copy"}
                             for label, path, text in (("Current file", source, "Meeting notes · December"),
                                                       (alternate["label"], alternate["path"], excerpt))],
                "observation": "The versions differ in the bytes sampled.", "alternates": choices, "selected_alternate": alternate["key"]}

    def set_identity(self, name: str, email: str) -> None:
        with self.lock:
            self.data.update(name=validate_git_author_name(name), email=validate_git_author_email(email))
            self.save()

    def set_token(self, token: str | None) -> None:
        if token is not None:
            validate_github_token(token)
        with self.lock:
            self.data["github_present"] = token is not None  # Never retain even a sample token.
            self.save()

    def runner_status(self) -> github_runner.RunnerSnapshot:
        with self.lock:
            registered = self.data.get("runner_registered", self.name != "empty")
            policy = validate_runner_policy({
                "schema": 1, "registration": "registered" if registered else "pending",
                "repository": "" if self.name == "empty" else "example/private-project",
                **({"organization": "example-org", "runner_group": "Private CI"} if self.name == "empty" else {}),
                "runner_version": MINIMUM_RUNNER_VERSION, "allowed_users": ["operator", "maintainer"], "labels": ["debian-ci"],
            })
            result = github_runner.RunnerSnapshot(
                policy=policy,
                service={"ActiveState": "failed" if self.name == "degraded" else "active" if registered else "inactive",
                         "SubState": "failed" if self.name == "degraded" else "running" if registered else "dead",
                         "UnitFileState": "enabled" if registered else "disabled",
                         "Result": "exit-code" if self.name == "degraded" else "success"},
                outcomes=[] if self.name == "empty" else [
                    {"time": "2026-01-01T09:00:00Z", "allowed": allowed, "reason": reason,
                     "identity": identity, "event": "workflow_dispatch", "run_id": run_id}
                    for allowed, reason, identity, run_id in ((False, "actor-denied", "visitor", "102"),
                                                            (True, "allowed", "operator", "101"))
                ],
                issues=["Synthetic runner inspection incomplete"] if self.name == "degraded" else [],
            )
            if self.name == "full":
                for repository in ("example/second-project", "example/third-project"):
                    ready = repository in self.data.get("runner_registered_repos", [])
                    result.instances.append(github_runner.RunnerSnapshot(
                        policy={**policy, "repository": repository, "registration": "registered" if ready else "pending"},
                        service={"ActiveState": "active" if ready else "inactive",
                                 "UnitFileState": "enabled" if ready else "disabled"},
                    ))
            return result

    def register_runner(self, token: bytes) -> None:
        validate_runner_registration_token(token)
        with self.lock:
            status = self.runner_status()
            pending = next((item for item in [status, *status.instances] if item.policy["registration"] == "pending"), None)
            if pending is None:
                raise ValueError("Synthetic runner is already registered")
            if token == b"reject-sample-runner-token":
                raise RuntimeError("Synthetic registration rejected")
            if pending is status:
                self.data["runner_registered"] = True
            else:
                self.data.setdefault("runner_registered_repos", []).append(pending.policy["repository"])
            self.save()

    def exchange(self, message: dict) -> dict:
        with self.lock:
            if message["action"] == "secrets":
                return self.secrets.exchange(message)
            if message["action"] == "admin-catalog":
                if self.name == "degraded":
                    raise OSError("Synthetic broker unavailable")
                return {"blocked": {}}
            if message["action"] in {"admin-preview", "admin-approve"}:
                if self.name == "degraded":
                    raise OSError("Synthetic broker unavailable")
                preview = admin_preview(message["admin_action"])
                if message["action"] == "admin-preview":
                    return preview
                if message["digest"] != preview["digest"]:
                    raise ValueError("Synthetic plan changed")
                request = admin_request(message["admin_action"], "dispatched")
                self.data["requests"].insert(0, request)
                self.data["requests"] = self.data["requests"][:20]
                self.save()
                return copy.deepcopy(request)
            if message["action"] == "list":
                return {"requests": [{"id": row["id"], "uid": 1000, "operation": row.get("plan", {}).get("operation", "admin.run"),
                                       "target": _request_target(row),
                                       "state": row["state"]} for row in (*self.data["secret_requests"], *self.data["requests"][:20])]}
            if message["action"] == "samba-stage-password":
                # Never retain even a fixture password in scenario state.
                return {"job_id": message["parameters"]["job_id"], "expires": time.time() + 3600}
            if message["action"] == "samba-discard-password":
                return {"discarded": True}
            if message["action"] == "share-status":
                records = [row for row in self.data["requests"] if row.get("plan", {}).get("operation") == "samba.shares"]
                outstanding = any(row.get("state") in {"pending", "approved", "executing"} and row.get("plan", {}).get("operation", "").startswith("samba.") for row in self.data["requests"])
                return {"available": self.name != "degraded", "unit_state": "inactive", "latest": {}, "blocked": False,
                        "outstanding": outstanding, "requests": [{**copy.deepcopy(row), "name": share_name(row["plan"]["parameters"]),
                            "label": share_label(row["plan"]["parameters"]), "job_id": row["plan"]["parameters"]["job_id"]} for row in records[:10]]}
            if message["action"] == "samba-status":
                records = [row for row in self.data["requests"] if row.get("plan", {}).get("operation") == "samba.account"]
                return {"available": self.name != "degraded", "outstanding": any(row.get("state") in {"pending", "approved", "executing"} and row.get("plan", {}).get("operation", "").startswith("samba.") for row in self.data["requests"]),
                        "requests": [{**copy.deepcopy(row), "parameters": row["plan"]["parameters"]} for row in records[:10]]}
            if message["action"] == "data-status":
                return {"available": self.name != "degraded", "unit_state": "inactive", "blocked": False,
                        "other_active": False, "latest": copy.deepcopy(self.data.get("recovery_latest", {}))}
            if message["action"] == "data-submit":
                parameters = message["parameters"]
                now = time.time()
                latest = {"parameters": parameters, "status": "succeeded", "started": now, "finished": now}
                if "items" in parameters:
                    category = "healthy" if parameters["action"] == "verify" else parameters["action"]
                    latest["items"] = [{"index": index, "status": "completed", "category": category}
                                       for index in range(len(parameters["items"]))]
                else:
                    latest["category"] = "healthy"
                self.data["recovery_latest"] = latest
                self.save()
                return {"job_id": parameters["job_id"]}
            if message["action"] == "routine-status":
                operation = "data.routine"
                records = [row for row in self.data["requests"] if row.get("plan", {}).get("operation") == operation]
                outstanding = any(row.get("state") in {"pending", "approved", "executing"} and row.get("plan", {}).get("operation", "").startswith("data.") for row in self.data["requests"])
                return {"available": self.name != "degraded", "unit_state": "inactive", "latest": {}, "blocked": False,
                        "outstanding": outstanding, "other_active": False,
                        "requests": [{**copy.deepcopy(row), "parameters": row["plan"]["parameters"]} for row in records[:10]]}
            if message["action"] == "admin-status":
                records = copy.deepcopy(self.data["requests"])
                privilege = [{"id": row["id"], "created": row["created"], "expires": row["created"] + 3600,
                    "state": row["state"], "operation": row.get("plan", {}).get("operation", "admin.run"),
                    "target": _request_target(row),
                    "execution": row.get("execution"), "review_url": row.get("review_url", "/requests/" + row["id"])}
                    for row in records]
                return {"blocked": {}, "requests": [row for row in records if row.get("plan", {}).get("operation", "admin.run") == "admin.run"],
                        "privilege_requests": privilege, "restartable_services": ["example.service"], "unit_state": "inactive"}
            if message["action"] == "request":
                operation = message["operation"]
                if operation in {"service.restart", "command.run", "data.run", "data.routine", "samba.account", "samba.shares"}:
                    state = "pending" if operation in {"data.run", "data.routine", "samba.account", "samba.shares"} else "succeeded"
                    request = privilege_request(operation, message["parameters"], state)
                    if self.name == "degraded":
                        request["state"] = "failed"
                    elif operation == "data.run" and request["plan"]["mode"] == "allow":
                        request["state"] = "dispatched"
                    request["review_url"] = "/requests/" + request["id"]
                    self.data["requests"].insert(0, request)
                    self.save()
                    return copy.deepcopy(request)
                request = admin_request(message["parameters"]["action"], "failed" if self.name == "degraded" else "succeeded")
                self.data["requests"].insert(0, request)
                self.data["requests"] = self.data["requests"][:20]
                self.save()
                return copy.deepcopy(request)
            if message["action"] in {"status", "cancel", "decide", "log", "stop"}:
                request = next((item for item in (*self.data["requests"], *self.data["secret_requests"]) if item["id"] == message["id"]), None)
                if request is None:
                    raise ValueError("Synthetic request was not found")
                if request["plan"]["operation"] == "script.run" and message["action"] in {"status", "decide", "log", "stop"}:
                    result = simulate_script(request, message)
                    self.save()
                    return copy.deepcopy(result)
                if message["action"] == "cancel" and request["state"] == "pending":
                    request["state"] = "cancelled"
                    self.save()
                if message["action"] == "decide":
                    if request["state"] != "pending" or message["digest"] != request["digest"]:
                        raise ValueError("Synthetic request already decided or changed")
                    request["state"] = "approved" if message["approve"] else "denied"
                    if message["approve"] and request["plan"]["operation"] == "secret.grant":
                        self.secrets.approve(request, actor=message["actor"])
                        request["state"] = "succeeded"
                    self.save()
                return copy.deepcopy(request)
            raise ValueError("Unsupported synthetic broker operation")

    def diagnostics(self, query) -> dict:
        return {"issues": ["Synthetic journal access restricted"] if self.name == "degraded" else [],
                "properties": {} if self.name == "empty" else {"LoadState": "loaded", "ActiveState": "active"},
                "events": [] if self.name == "empty" else [{"timestamp": "2026-01-01T09:00:00+00:00", "priority": "3",
                    "message": "Synthetic upstream connection refused"}]}

    def policy(self, values: dict) -> None:
        with self.lock:
            self.data["policy"] = validate_policy(values)
            self.save()

    def collect_agent_diagnostics(self) -> bool:
        with self.lock:
            self.data["diagnostics"] = True
            self.save()
        return True

    def collect_storage(self, *, mode: str = "quick") -> bool:
        with self.lock:
            self.data["storage_loaded"] = True
            self.data["storage_mode"] = mode
            self.save()
        return True

    def inspect_cleanup(self, home: str, report: dict | None) -> dict:
        project = report["projects"][1] if report and self.name != "empty" else None
        rule = {"name": "test-exports", "paths": ["out"], "instructions": "Recreate with the project build.",
                "id": cleanup._selection(project["path"], "test-exports")} if project else None
        return {
            "projects": [{"path": project["path"], "label": project["label"], "bytes": project["allocated_bytes"],
                          "complete": True, "rules": [rule]}] if project else [],
            "report_at": report["generated_at"] if report else None,
            "inspected_at": "2026-01-01T09:05:00+00:00",
            "sessions": {"state_bytes": 3 * 1024 ** 3, "partial": self.name == "degraded", "transcripts": [
                {"label": "Saved Codex sessions", "status": "measured", "issues": [], "allocated_bytes": 5 * 1024 ** 3,
                 "age_bytes": {7: 4 * 1024 ** 3, 14: 3 * 1024 ** 3, 30: 2 * 1024 ** 3}},
                {"label": "Archived Codex sessions", "status": "absent", "issues": [], "allocated_bytes": 0,
                 "age_bytes": dict.fromkeys((7, 14, 30), 0)},
            ]},
        }

    def generated_cleanup(self, project: str, rule: str, *, apply: bool, expected_revision: str | None) -> dict:
        with self.lock:
            path = project + "/out"
            absent = bool(self.data.get("output_removed"))
            result = {"ok": True, "items": [{"path": path, "status": "absent" if absent else "measured",
                                             "allocated_bytes": 0 if absent else 256 * 1024 ** 2}]}
            if apply:
                if expected_revision != "fixture":
                    raise ValueError("Review the synthetic target again")
                self.data["output_removed"] = True
                self.save()
                return {**result, "removed": [] if absent else [path]}
            return {**result, "revision": "fixture"}

    def agent_diagnostics(self) -> dict:
        return {"status": "loaded" if self.data.get("diagnostics") else "not_loaded", "checked_at": 1767258000,
                "tools": [{"tool": tool, "installed": True, "version": "synthetic development runtime",
                           "credential": False} for tool in ("codex", "gh") if tool in self.features.tools],
                "t3": None, "maintenance": {"active": self.data["hold"], "status": "synthetic",
                                             "expires_at": "synthetic expiry"},
                "record": None, "record_error": "Synthetic diagnostics only; no host tools were inspected"}

    def check(self, *, cleanup: bool = False) -> str:
        with self.lock:
            self.data["checked"] = True
            if cleanup:
                self.data["cleanup_requested"] = True
            self.save()
        return "synthetic-maintenance-request"

    def hold(self, active: bool) -> None:
        with self.lock:
            self.data["hold"] = active
            self.save()

    def hold_for_hours(self, hours: int) -> None:
        if not 1 <= hours <= maintenance.MAX_HOLD_HOURS:
            raise ValueError("Choose a whole number of hours from 1 to 72")
        self.hold(True)

    def reports(self) -> dict:
        return {"username": "operator", "context": {"system_type": "server_dev"}, "reports": [{
            "checked_at": "2026-01-01T09:00:00+00:00", "check_status": "completed", "security_audit": False,
            "issues": [], "routines": [], "review": {"status": "skipped", "reason": "Synthetic development check"},
        }] if self.data["checked"] else []}


    def execute(self, task, home, cancel) -> dict:
        failed = self.name == "degraded"
        return {"status": "failed" if failed else "completed", "outcome": "blocked" if failed else "complete",
                "message": "Synthetic execution; no provider was contacted", "output": "Development fixture result",
                "summary": "Synthetic host review completed. An example follow-up is ready for review." if task["title"] == "Example inspection" else "Synthetic verification completed; evidence retained.",
                "follow_up": {"title": "Verify synthetic service", "reason": "Demonstrate a reviewed follow-up with exact prerequisites.",
                              "prompt": "Verify the synthetic service's results and report the evidence.", "directory": home,
                              "mode": "workspace", "workspace": "run-directory", "network": True, "temporary_files": False,
                              "writable_directories": [], "operator_requirements": [], "service_restarts": ["example.service"]}
                              if task["title"] == "Example inspection" else None,
                "environment_feedback": "Synthetic environment feedback for inbox review." if task["title"] == "Example inspection" else "",
                "exit_code": 1 if failed else 0, "tokens": 0}
