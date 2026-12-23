"""Read-only preflight of the local conditions that affect release preparation."""

from __future__ import annotations

import shutil

from common.service_tools.web_panel_publishing_components import _escape, _link, _status
from lib.publishing.release_storage import archive_mount_directory


def readiness(manager, proposal, *, passed: bool = True):
    """List what needs attention. `passed` confirms an empty list, which suits a release that can start."""
    rows = [row for entries in proposal["entries"].values() for entry in entries for row in entry["rows"]]
    projects = {row["project"]["id"]: row["project"] for row in rows}
    providers = {item["provider"] for item in projects.values()}
    checks = []
    snapshot = manager.account_status()
    accounts = {account["id"]: account for account in snapshot["accounts"]}
    for tool in snapshot["tools"]:
        provider = tool["provider"]
        if provider not in providers:
            continue
        if tool["local_session"] != "present-unverified" or accounts.get(provider, {}).get("state") == "needs-login":
            name = "Steam" if provider == "steamcmd" else "itch.io"
            checks.append(_link("Check " + name + " sign-in", "accounts", anchor="account-" + provider) + " before uploading.")
    with manager.store.transaction() as db:
        for project in projects.values():
            if run := manager.unresolved_upload_id(db, project):
                checks.append(_link("Reconcile the previous upload for " + project["target"], "history", run=run))
                continue
            busy = db.execute("""
                SELECT id FROM records WHERE kind='runs' AND json_extract(document,'$.operation')='upload'
                AND json_extract(document,'$.state') IN ('queued','running')
                AND json_extract(document,'$.project_config.provider')=? AND json_extract(document,'$.project_config.target')=?
                LIMIT 1
                """, (project["provider"], project["target"])).fetchone()
            if busy:
                checks.append(_link("Follow the upload in progress for " + project["target"], "history", run=busy[0]))
    sizes = {}
    for row in rows:
        project = row["project"]
        mount = project.get("github_storage", "")
        sizes[mount] = sizes.get(mount, 0) + row.get("size", 0)
    storage = ""
    for mount, amount in sizes.items():
        try:
            if mount:
                with archive_mount_directory(mount) as (descriptor, _):
                    free = shutil.disk_usage(descriptor).free
            else:
                free = shutil.disk_usage(manager.home).free
            if amount > free:
                checks.append("Free space for the selected archives on " + _escape(mount or "this VM") + " before preparing.")
            storage += f' · {free / 2**30:.1f} GiB free on ' + _escape(mount or "VM")
        except (OSError, ValueError):
            checks.append("Check the storage mount and permissions for " + _escape(mount or "this VM") + ".")
    if checks:
        return ('<div class="release-checks">' + _status("Before publishing", "attention") +
                '<ul>' + ''.join('<li>' + text + '</li>' for text in dict.fromkeys(checks)) + '</ul></div>')
    if not passed:
        return ""
    return '<p class="publishing-muted">Local checks passed' + storage + '. Accounts are verified at upload.</p>'
