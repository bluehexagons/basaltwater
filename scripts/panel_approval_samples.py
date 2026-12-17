"""Synthetic approval plans shared by development surfaces; no executor."""

from __future__ import annotations

import time
import uuid

from lib.privilege_policy import digest, operation_plan

POLICY = {"version": 1, "machine": "c" * 32, "origin": "http://127.0.0.1:8765",
          "requester_uid": 1000, "ttl_seconds": 3600, "services": {}, "reboot": "approve", "commands": "approve"}


def admin_preview(action: str) -> dict:
    plan = operation_plan(POLICY, 1000, "admin.run", {"action": action})
    return {"plan": plan, "digest": digest(plan)}


def admin_request(action: str, state: str) -> dict:
    plan = admin_preview(action)["plan"]
    now = time.time()
    return {"id": uuid.uuid4().hex, "digest": digest(plan), "state": state, "action": action,
            "created": now, "expires": now + 3600, "plan": plan,
            "reason": "Synthetic administrator request; no host action runs.", "execution": None}


def privilege_request(operation: str, parameters: dict, state: str) -> dict:
    plan = {"machine": "c" * 32, "uid": 1000, "operation": operation, "parameters": parameters,
            "argv": parameters.get("argv", []) if operation == "command.run" else [],
            "effect": "Simulated privilege request. No host commands or background jobs run.",
            "mode": "approve", "policy_digest": "d" * 64}
    if operation in {"command.run", "data.run", "script.run"}:
        plan = operation_plan(POLICY, 1000, operation, parameters)
    now = time.time()
    return {"id": uuid.uuid4().hex, "digest": digest(plan), "state": state, "action": operation,
            "created": now, "expires": now + 3600, "plan": plan,
            "reason": "Synthetic development request.", "execution": None}


def script_sample() -> dict:
    return privilege_request("script.run", {
        "interpreter": "/bin/sh", "runtime_seconds": 1800,
        "script": 'printf "Checking the sample archive\\n" > "$BASALTWATER_STATUS_FILE"\nprintf "Reading archive metadata\\n"\n',
    }, "pending")


def simulate_script(request: dict, message: dict) -> dict:
    """Apply synthetic script decisions and return sample output without a process."""
    action = message["action"]
    state = request["state"]
    output = "Reading archive metadata\n"
    summary = "Checking the sample archive"
    if action == "decide":
        if state != "pending" or request["digest"] != message["digest"]:
            raise ValueError("Synthetic request already decided or changed")
        request["state"] = "running" if message["approve"] else "denied"
        if message["approve"]:
            request["execution"] = {"state": "running", "exit_code": None, "failure": None,
                                    "job": {"started": time.time(), "summary": summary}}
    elif action == "stop":
        if state != "running":
            raise ValueError("Synthetic job is not running")
        request["state"] = "failed"
        request["execution"].update(state="failed", exit_code=143, failure="stopped")
        request["execution"]["job"].update(finished=time.time(), log_bytes=len(output))
    elif action == "log":
        available = request["execution"] is not None
        output = output if available else ""
        offset = message["offset"] or 0
        end = min(len(output), message.get("end", len(output)))
        return {"id": request["id"], "state": state, "data": output[offset:end], "available": available,
                "truncated": False, "incomplete": False, "offset": offset, "size": len(output),
                "next_offset": max(offset, end), "complete": state != "running" and end == len(output),
                "summary": summary if available else None}
    return request
