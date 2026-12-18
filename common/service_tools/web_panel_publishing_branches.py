"""Configure and inspect Steam version and previous-release branches without switching live builds."""

from __future__ import annotations

from common.service_tools.web_panel_publishing_components import _disclose, _escape, _input, _panel, _select
from common.service_tools.web_panel_publishing_layout import destination_row, rows
from lib.publishing_branches import VERSION_BRANCHES, previous_branch, version_lines, version_target
from lib.publishing_steam import STEAM_ERRORS, app_branches


def version_fields(values: dict, suffix: str = "") -> str:
    name = "version_branch" + suffix
    stable = "stable_line" + suffix
    choices = [(pattern, pattern.format(major=1, minor=2)) for pattern in VERSION_BRANCHES]
    content = ('<p>Keep one playable branch per major and minor version. With Testing set up, this branch is '
               'listed beside Testing. Without Testing, it is listed beside Default. Older lines stay untouched.</p>' +
               _select(name, "Version branch for v1.2.3", choices, optional=True, selected=values.get(name, ""),
                       empty_label="Off") +
               _input(stable, "Limit Default to one version line", values.get(stable, ""), required=False,
                      hint="Optional. Enter 1.2 to allow only 1.2.x on Default. Clear this field when turning off version branches."))
    return _disclose("Steam version branches", content, opened=bool(values.get(name) or values.get(stable)))


def previous_field(track: dict) -> str:
    return _input("previous_branch", "Branch for the previous release", previous_branch({"branch": "default", **track}),
                  required=False, hint="Keeps the build that a new Default release replaces, so players can go back. "
                                       "Create the branch in Steamworks once. Clear this field to turn it off.")


def previous_instructions(details: dict, branch: str) -> str:
    """Say which build to keep. Only builds recorded by this panel have a known version."""
    steam = next(item for item in details["members"] if item["member"]["project"] == details["rollout"]["track"]["steam"])
    link = ('<a target="_blank" rel="noopener noreferrer" href="https://partner.steamgames.com/apps/builds/' +
            _escape(steam["member"]["target"]) + '">Steamworks</a>')
    current = details.get("on_default")
    switched = bool(details["release"])
    if current and current.receipt:
        which = "BuildID <strong><code>" + _escape(current.receipt) + "</code></strong>" + (
            " (" + _escape(current.version) + ")" if current.version else "")
        which += ", which this release replaced on Default," if switched else ", the last recorded Default build,"
    else:
        which = "the BuildID that was on Default before this release" if switched else "the BuildID that is on Default now"
    return ("<p>In " + link + ", set " + which + " live on <strong>" + _escape(branch) +
            "</strong>. Players can return to it if the new release has a problem." +
            ("" if switched else " Default doesn’t change.") + "</p>")


def previous_recorded(details: dict) -> str:
    saved = details["rollout"].get("previous")
    if not saved:
        return ""
    if not saved["build_id"]:
        return "<p>No earlier Default build to keep on " + _escape(saved["branch"]) + ".</p>"
    verified = "verified" if saved.get("verified_with") else "recorded"
    return ("<p>Previous release " + verified + " · " + _escape(saved["branch"]) + " · BuildID <code>" +
            _escape(saved["build_id"]) + "</code></p>")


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
        if live.get("version_branch"):
            try:
                names[version_target(live, proposal["tag"])] = "Version line for " + proposal["tag"]
            except ValueError:
                pass  # The project keeps this version off Default, so it has no line of its own here.
        if kept := previous_branch(live):
            names[kept] = "Previous release"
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
