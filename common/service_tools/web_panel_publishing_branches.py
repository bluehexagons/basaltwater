"""Configure and inspect Steam rollback branches without switching live builds."""

from __future__ import annotations

from common.service_tools.web_panel_publishing_components import _disclose, _escape, _input, _panel, _select
from common.service_tools.web_panel_publishing_layout import destination_row, rows
from lib.publishing_branches import VERSION_BRANCHES, version_lines, version_target
from lib.publishing_steam import STEAM_ERRORS, app_branches


def version_fields(values: dict, suffix: str = "") -> str:
    name = "version_branch" + suffix
    stable = "stable_line" + suffix
    choices = [(pattern, pattern.format(major=1, minor=2)) for pattern in VERSION_BRANCHES]
    content = ('<p>Keep one playable branch per major and minor version. Before Default, '
               'record the same BuildID on that line. Older lines stay untouched.</p>' +
               _select(name, "Rollback branch for v1.2.3", choices, optional=True, selected=values.get(name, ""),
                       empty_label="Off") +
               _input(stable, "Limit Default to one version line", values.get(stable, ""), required=False,
                      hint="Optional. Enter 1.2 to allow only 1.2.x on Default. Clear this field when turning off rollback branches."))
    return _disclose("Steam version branches · Default only", content, opened=bool(values.get(name) or values.get(stable)))


def policy_label(config: dict, tag: str = "") -> str:
    stable = config.get("stable_line", "")
    if tag:
        try:
            return version_target(config, tag)
        except ValueError as exc:
            return "Testing only · " + str(exc)
    if stable:
        major, minor = stable.split(".")
        return config["version_branch"].format(major=major, minor=minor) + " · Default limited to " + stable + ".x"
    return config["version_branch"]


def branch_inventory(manager, proposal: dict) -> str:
    tracks = {track["id"]: track for track in proposal["tracks"]}
    apps = {}
    for stage, entries in proposal["entries"].items():
        for entry in entries:
            for row in entry["rows"]:
                project = row["project"]
                if project["provider"] == "steamcmd":
                    apps.setdefault(project["target"], {})[stage] = tracks[entry["track"]]
    content = "<p>Live Steamworks snapshot. Verify who can access Testing before switching builds. Older lines are shown for reference.</p>"
    for app, stages in apps.items():
        live = stages.get("live", {})
        names = {"public": "Default"}
        if "testing" in stages:
            names[stages["testing"]["branch"]] = "Testing"
        if live.get("version_branch") and not proposal["default_error"]:
            names[version_target(live, proposal["tag"])] = "Rollback for " + proposal["tag"]
        link = ('<a href="https://partner.steamgames.com/apps/builds/' + _escape(app) +
                '" target="_blank" rel="noopener noreferrer">Manage branches in Steamworks</a>')
        try:
            observed = app_branches(manager, app)
        except STEAM_ERRORS:
            content += _panel("Steam App " + app, "<p>Could not read branches. Check the publisher key and app access.</p>" + link)
            continue
        for name in version_lines(live, observed):
            names.setdefault(name, "Other version line")
        items = ""
        for name, purpose in names.items():
            value = observed.get(name)
            title = purpose + " · " + name
            if not value:
                items += destination_row(title, "", status="Missing", tone="attention", note="Create this branch in Steamworks first.")
            elif value["default"] != (name == "public"):
                items += destination_row(title, "", status="Check branch identity in Steamworks", tone="attention")
            else:
                build = "BuildID " + value["build_id"] if value["build_id"] != "0" else "No build"
                access = "Password required" if value["password_required"] else "No password reported"
                items += destination_row(title, build, status=access if name != "public" else "Public",
                                         tone="attention" if purpose == "Testing" and not value["password_required"] else "neutral")
        content += _panel("Steam App " + app, rows(items) + link)
    return content
