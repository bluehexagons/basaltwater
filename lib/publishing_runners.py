"""Publisher-local registration and build dispatch to private Actions runners."""

from __future__ import annotations

from collections import Counter
from contextlib import closing
import http.client
import json

from lib.atomic_io import parse_json
from lib.publishing_github import API_HOST, _github_token, _metadata, workflow_filename
from lib.publishing_rollouts import _find
from lib.publishing_store import digest, file_lock, identifier, now, safe_text
from lib.release_management import validate_release_tag
from lib.validation import validate_git_ref_name, validate_github_runner_labels, validate_github_runner_repository


class RunnerError(ValueError):
    """Safe panel feedback. Never forward GitHub response bodies."""


ACTIVE = {"unknown", "queued", "running"}
MAX_REGISTERED = 20
FIELDS = {
    "runner-refresh": {"group", "revision"},
    "runner-register": {"group", "revision", "choice", "workflow"},
    "runner-remove": {"group", "revision", "route"},
    "runner-build": {"group", "revision", "workflow", "version"},
    "runner-check": {"group", "revision", "job"},
    "runner-release": {"group", "revision", "job", "confirmation"},
}


def pool_for(db, group_id: str) -> dict:
    return _find(db, "runner_pools", group_id) or {
        "id": group_id, "inventory": [], "routes": [], "jobs": [], "branch": "",
    }


def _positive(value) -> bool:
    return type(value) is int and 0 < value < 2**63


def _inventory(data: dict) -> list[dict]:
    if (not isinstance(data, dict) or not isinstance(data.get("runners"), list)
            or type(data.get("total_count")) is not int or data["total_count"] != len(data["runners"])
            or data["total_count"] > 100):
        raise RunnerError("GitHub must return the complete runner list. Up to 100 repository runners are supported.")
    seen = set()
    counts = Counter()
    items = []
    for row in data["runners"]:
        if (not isinstance(row, dict) or not _positive(row.get("id")) or row["id"] in seen
                or type(row.get("busy")) is not bool or row.get("status") not in ("online", "offline")
                or not isinstance(row.get("labels"), list)):
            raise RunnerError("GitHub returned incomplete runner details.")
        seen.add(row["id"])
        custom = []
        for label in row["labels"]:
            if not isinstance(label, dict) or not isinstance(label.get("name"), str):
                raise RunnerError("GitHub returned incomplete runner labels.")
            name = label["name"].lower()
            counts[name] += 1
            if label.get("type") == "custom":
                try:
                    validate_github_runner_labels([name])
                except ValueError:
                    continue
                custom.append(name)
        state = "offline" if row["status"] == "offline" else "busy" if row["busy"] else "idle"
        items.append({"id": row["id"], "name": safe_text(row["name"], limit=100),
                      "os": safe_text(row["os"], limit=32), "labels": custom, "state": state})
    for item in items:
        item["labels"] = [label for label in item["labels"] if counts[label] == 1][:10]
    return items


def _repository(group: dict, token: str) -> str:
    path = "/repos/" + validate_github_runner_repository(group["github_repository"])
    data = _metadata(path, token, timeout=6)
    if (not isinstance(data, dict) or data.get("private") is not True or not _positive(data.get("id"))
            or data["id"] != group["github_id"] or not isinstance(data.get("full_name"), str)
            or data["full_name"].lower() != group["github_repository"].lower()):
        raise RunnerError("Confirm that the linked repository is still private and has the same name and ID.")
    return validate_git_ref_name(data["default_branch"])


def _send(repository: str, job: dict, token: str) -> tuple[str, int | None]:
    """One attempt, no redirects or retries. Keep ambiguous outcomes reserved."""
    body = json.dumps({"ref": job["branch"], "inputs": {"runner_label": job["label"], "version": job["version"]}})
    headers = {"User-Agent": "Basaltwater-Publishing", "Accept": "application/vnd.github+json",
               "Content-Type": "application/json", "X-GitHub-Api-Version": "2026-03-10", "Authorization": "Bearer " + token}
    path = f"/repos/{repository}/actions/workflows/{job['workflow']}/dispatches"
    try:
        with closing(http.client.HTTPSConnection(API_HOST, timeout=8)) as connection:
            connection.request("POST", path, body=body, headers=headers)
            response = connection.getresponse()
            if response.status in {400, 401, 403, 404, 422, 429}:
                return "rejected", None
            if response.status == 200:
                data = parse_json(response.read(16385))
                if isinstance(data, dict) and _positive(data.get("workflow_run_id")):
                    return "queued", data["workflow_run_id"]
    except (OSError, http.client.HTTPException, ValueError):
        pass
    return "unknown", None


def route_state(pool: dict, route: dict) -> str:
    if any(job["runner"] == route["runner"] and job["state"] in ACTIVE for job in pool["jobs"]):
        return "reserved"
    for item in pool["inventory"]:
        if item["id"] == route["runner"] and route["label"] in item["labels"]:
            return item["state"]
    return "unavailable"


def _register(pool: dict, fields: dict, key: str) -> None:
    if len(pool["routes"]) >= MAX_REGISTERED:
        raise RunnerError("Remove a registration before adding another. Each project supports 20 registrations.")
    try:
        workflow = workflow_filename(fields["workflow"].strip())
    except ValueError:
        raise RunnerError("Enter the workflow filename, such as build.yml.") from None
    for item in pool["inventory"]:
        for label in item["labels"]:
            if fields["choice"] == f"{item['id']}:{label}":
                if any(r["runner"] == item["id"] and r["workflow"] == workflow for r in pool["routes"]):
                    raise RunnerError("This runner is already registered for that workflow.")
                pool["routes"].append({"id": key, "runner": item["id"], "name": item["name"],
                                       "label": label, "workflow": workflow, "last": 0})
                return
    raise RunnerError("Refresh runners and choose a unique custom label.")


def _reserve(pool: dict, fields: dict, key: str, principal: str) -> dict:
    try:
        version = validate_release_tag(fields["version"].strip())
    except ValueError:
        raise RunnerError("Enter a version such as v1.2.3 using letters, numbers, dots, plus signs, underscores or hyphens.") from None
    workflow = workflow_filename(fields["workflow"])
    if any(job["workflow"] == workflow and job["version"] == version and job["state"] in ACTIVE for job in pool["jobs"]):
        raise RunnerError("This version already has an open request for that workflow. Check its run first.")
    eligible = [r for r in pool["routes"] if r["workflow"] == workflow and route_state(pool, r) == "idle"]
    if not eligible:
        raise RunnerError("No registered runner is free for this workflow. Check open runs or refresh runner availability.")
    route = min(eligible, key=lambda item: item["last"])
    route["last"] = now()
    job = {"id": key, "runner": route["runner"], "name": route["name"], "label": route["label"],
           "workflow": workflow, "version": version, "branch": pool["branch"], "created": route["last"],
           "principal": principal, "state": "unknown", "run": None}
    # A busy project must never evict an unresolved reservation.
    pool["jobs"] = [job] + [j for i, j in enumerate(pool["jobs"]) if i < 29 or j["state"] in ACTIVE]
    return job


def _observe(job: dict, run: dict) -> None:
    if not isinstance(run, dict) or not _positive(run.get("id")) or run["id"] != job["run"]:
        raise RunnerError("GitHub did not return the requested run.")
    if run.get("status") == "completed" and isinstance(run.get("conclusion"), str) and run["conclusion"]:
        job["state"] = {"success": "passed", "cancelled": "cancelled"}.get(run["conclusion"], "failed")
    elif run.get("status") == "in_progress":
        job["state"] = "running"
    job["checked"] = now()


def _refresh(pool: dict, path: str, token: str) -> None:
    pending = {j["run"]: j for j in pool["jobs"] if j["state"] in ACTIVE and j["run"]}
    if pending:
        recent = _metadata(path + "/runs?event=workflow_dispatch&per_page=100", token, timeout=6)
        if not isinstance(recent, dict) or not isinstance(recent.get("workflow_runs"), list):
            raise RunnerError("Could not check active builds. Refresh runners and try again.")
        for run in recent["workflow_runs"]:
            if isinstance(run, dict) and _positive(run.get("id")) and run["id"] in pending:
                _observe(pending[run["id"]], run)
    pool.update(inventory=_inventory(_metadata(path + "/runners?per_page=100", token, timeout=6)), checked=now())


def _reviewed(manager, db, fields: dict) -> tuple[dict, dict]:
    group = manager.store.get(db, "publishing_groups", fields["group"])
    pool = pool_for(db, group["id"])
    if group.get("archived") or not group.get("github_private") or not group.get("github_id"):
        raise RunnerError("Choose an active private GitHub project.")
    if digest([group, pool]) != fields["revision"]:
        raise RunnerError("The project or runner list changed. Review the latest status before continuing.")
    return group, pool


def operate(manager, action: str, fields: dict, principal: str) -> None:
    if set(fields) != FIELDS[action]:
        raise RunnerError("Complete the runner form and try again.")
    key = identifier(fields["group"])
    with manager.store.transaction() as db:
        group, pool = _reviewed(manager, db, fields)
    # Serialize dispatch and manual recovery across panel processes. Never
    # hold the ledger transaction across provider calls.
    with file_lock(manager.store.root / f"runners-{key}.lock"):
        repository = validate_github_runner_repository(group["github_repository"])
        path = f"/repos/{repository}/actions"
        if action in {"runner-refresh", "runner-build", "runner-check", "runner-register"}:
            token = _github_token(manager.home)
            branch = _repository(group, token)
            if action in {"runner-register", "runner-build"} and branch != pool["branch"]:
                raise RunnerError("The default branch changed. Refresh runners and review the branch before building.")
        if action in {"runner-refresh", "runner-build"}:
            _refresh(pool, path, token)
            pool["branch"] = branch
        if action == "runner-register":
            _register(pool, fields, manager.store.new_id())
            filename = pool["routes"][-1]["workflow"]
            workflow = _metadata(f"{path}/workflows/{filename}", token, timeout=6)
            if (not isinstance(workflow, dict) or workflow.get("state") != "active"
                    or workflow.get("path") != ".github/workflows/" + filename):
                raise RunnerError("Choose an active workflow on the default branch.")
        elif action == "runner-remove":
            route = next((r for r in pool["routes"] if r["id"] == fields["route"]), None)
            if not route or route_state(pool, route) == "reserved":
                raise RunnerError("Check the outstanding build before removing this runner.")
            pool["routes"].remove(route)
        elif action in {"runner-check", "runner-release"}:
            job = next((j for j in pool["jobs"] if j["id"] == fields["job"] and j["state"] in ACTIVE), None)
            if not job:
                raise RunnerError("Choose an open build request.")
            if action == "runner-check" and job["run"]:
                _observe(job, _metadata(f"{path}/runs/{job['run']}", token, timeout=6))
            elif action == "runner-release" and fields.get("confirmation") == "yes":
                job.update(state="released", released_by=principal, checked=now())
            else:
                raise RunnerError("Check GitHub Actions before releasing this reservation.")
        failure = None
        if action == "runner-build":
            try:
                job = _reserve(pool, fields, manager.store.new_id(), principal)
            except RunnerError as exc:
                failure = exc
        with manager.store.transaction() as db:
            _reviewed(manager, db, fields)
            manager.store.put(db, "runner_pools", pool)
        if failure:
            raise failure
        if action == "runner-build":
            job["state"], job["run"] = _send(repository, job, token)
            with manager.store.transaction() as db:
                manager.store.put(db, "runner_pools", pool)
