"""Interpret Proxmox HA maintenance state using native manager observations."""

from __future__ import annotations

import json
import re
from dataclasses import dataclass

from lib.validators import validate_host


HA_STATUS_COMMAND = "date +%s && pvesh get /cluster/ha/status/manager_status --output-format json"
_PASSIVE = {"stopped"}


@dataclass(frozen=True)
class HAMaintenanceState:
    node: str
    requested: bool
    node_state: str
    lrm_mode: str
    local_services: frozenset[str]

    @property
    def drained(self) -> bool:
        return (self.requested and self.node_state == "maintenance"
                and self.lrm_mode == "maintenance" and not self.local_services)

    @property
    def available(self) -> bool:
        return not self.requested and self.node_state == "online" and self.lrm_mode == "active"


def parse_ha_maintenance(stdout: str, expected_node: str) -> HAMaintenanceState:
    """Read current quorum, CRM/LRM heartbeats, and active services on one node."""
    try:
        clock, _, payload = stdout.partition("\n")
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
        if (node_state not in {"online", "maintenance"} or mode not in {"active", "maintenance"}
                or agent.get("state") not in {"active", "maintenance", "wait_for_agent_lock"}):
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
            if expected_node in (service["node"], destination) and service["state"] not in _PASSIVE:
                local.add(sid)
        return HAMaintenanceState(expected_node, bool(request), node_state, mode, frozenset(local))
    except (AttributeError, KeyError, TypeError, ValueError) as exc:
        raise RuntimeError("Cannot verify a healthy Proxmox HA manager and local maintenance state") from exc
