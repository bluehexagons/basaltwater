"""Interpret Proxmox HA maintenance state using native manager observations."""

from __future__ import annotations

import json
import re
from dataclasses import dataclass

from lib.validators import validate_host


_QUEUE_END = "--end-ha-queue--"
HA_STATUS_COMMAND = (
    "date +%s && (if [ -e /etc/pve/ha/crm_commands ]; then cat /etc/pve/ha/crm_commands; fi)"
    f" && printf '\\n{_QUEUE_END}\\n' && pvesh get /cluster/ha/status/manager_status --output-format json"
)


@dataclass(frozen=True)
class HAMaintenanceState:
    node: str
    requested: bool
    node_state: str
    lrm_mode: str
    lrm_state: str
    local_services: frozenset[str]
    queued: bool = False

    @property
    def drained(self) -> bool:
        return (self.requested and not self.queued and self.node_state == "maintenance"
                and self.lrm_mode == "maintenance" and self.lrm_state in {"maintenance", "wait_for_agent_lock"}
                and not self.local_services)

    @property
    def available(self) -> bool:
        return (not self.requested and not self.queued and self.node_state == "online"
                and self.lrm_mode == "active" and self.lrm_state in {"active", "wait_for_agent_lock"})


def parse_ha_maintenance(stdout: str, expected_node: str) -> HAMaintenanceState:
    """Read current quorum, CRM/LRM heartbeats, and active services on one node."""
    try:
        clock, _, rest = stdout.partition("\n")
        queue, _, payload = rest.partition(f"\n{_QUEUE_END}\n")
        now = int(clock)
        data = json.loads(payload)
        quorum = data["quorum"]
        manager = data["manager_status"]
        nodes = manager["node_status"]
        agent = data["lrm_status"][expected_node]
        if (quorum["node"] != expected_node or quorum["quorate"] != 1
                or not validate_host(expected_node) or "." in expected_node
                or manager["master_node"] not in nodes
                or manager.get("disarm") or not any(
                    node != expected_node and state == "online" for node, state in nodes.items()
                )):
            raise ValueError
        for stamp in (manager["timestamp"], agent["timestamp"]):
            if type(stamp) is not int or not -2 <= now - stamp <= 30:
                raise ValueError
        node_state = nodes[expected_node]
        mode = agent.get("mode") or "active"
        agent_state = agent.get("state")
        if (node_state not in {"online", "maintenance"} or mode not in {"active", "maintenance"}
                or agent_state not in {"active", "maintenance", "wait_for_agent_lock"}):
            raise ValueError
        request = manager.get("node_request", {}).get(expected_node, {}).get("maintenance", 0)
        if request not in (0, 1):
            raise ValueError
        local = set()
        for sid, service in manager["service_status"].items():
            destination = service.get("target")
            if (not re.fullmatch(r"(?:vm|ct):[1-9][0-9]*", sid)
                    or service["node"] not in nodes
                    or (destination is not None and destination not in nodes)
                    or not isinstance(service["state"], str)
                    or service["state"] in {"error", "fence", "freeze", "unknown"}):
                raise ValueError
            if expected_node in (service["node"], destination) and service["state"] != "stopped":
                local.add(sid)
        queued = any(
            command in (["enable-node-maintenance", expected_node], ["disable-node-maintenance", expected_node])
            or command[:1] == ["disarm-ha"]
            for command in map(str.split, queue.splitlines())
        )
        return HAMaintenanceState(expected_node, bool(request), node_state, mode, agent_state, frozenset(local), queued)
    except (AttributeError, KeyError, TypeError, ValueError) as exc:
        raise RuntimeError("Cannot verify a healthy Proxmox HA manager and local maintenance state") from exc
