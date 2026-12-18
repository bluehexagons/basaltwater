"""Show the steps of a release as a menu. The order is a suggestion, and each step runs on its own."""

from __future__ import annotations

from common.service_tools.web_panel_publishing_components import _escape, _link
from common.service_tools.web_panel_storage_usage import _size
from lib.publishing_release_workflow import STAGES
from lib.publishing_rollouts import EDITIONS, SUCCESS, pending_steam_branches, steam_ready

STYLE = """
.release-route { list-style:none; margin:0; padding:0; counter-reset:route; }
.release-route > li { counter-increment:route; position:relative; padding:0 0 20px 46px; min-width:0; }
.release-route > li:last-child { padding-bottom:0; }
.release-route > li::before { content:counter(route); position:absolute; inset:0 auto auto 0; width:30px; height:30px;
  display:grid; place-items:center; border-radius:50%; background:var(--accent-soft); color:var(--accent); font-weight:700; }
.release-route > li:not(:last-child)::after { content:""; position:absolute; inset:34px auto 4px 14px; width:2px;
  background:var(--divider); }
.release-route h3 { display:flex; flex-wrap:wrap; align-items:center; gap:4px 10px; margin:0; min-height:30px; font-size:1.05rem; }
.release-route p { margin:2px 0 0; max-width:68ch; }
.release-route-who { color:var(--muted); font-size:.875rem; font-weight:400; }
.release-route [data-state=done]::before { content:"✓"; background:transparent; color:var(--ok); border:2px solid currentColor; box-sizing:border-box; }
.release-route > [aria-current]::before { background:var(--accent); color:var(--panel); border-color:var(--accent); }
.release-route .publishing-form { margin:8px 0 0; }
.release-route .release-step-actions { display:flex; flex-wrap:wrap; align-items:center; gap:4px 14px; margin-top:8px; }
.release-route .release-step-actions .publishing-form { margin:0; }
.release-route-status > li { display:flex; flex-wrap:wrap; align-items:center; justify-content:space-between; gap:4px 18px; padding-bottom:14px; }
.release-route-status > li > p { flex-basis:100%; }
.release-route-status .release-step-actions { margin-top:0; }
.release-files { list-style:none; margin:8px 0 0; padding:0; font-size:.9rem; }
.release-files li { display:grid; grid-template-columns:minmax(0,1fr) minmax(0,1.4fr); gap:2px 18px; padding:6px 0;
  border-top:1px solid var(--divider); overflow-wrap:anywhere; }
.release-files li > :last-child { color:var(--muted); }
.release-files .status { grid-column:1/-1; margin:2px 0; }
@media(max-width:38rem) {
  .release-route > li { padding-inline-start:40px; }
  .release-files li { grid-template-columns:minmax(0,1fr); }
}
"""
_WHO = {"itch": "Public on itch.io", "testing": "Testers only", "live": "Public"}


def _who(route: dict, stage: str) -> str:
    """Name the people who can get a build at this step."""
    lines = dict.fromkeys(stop["version_branch"] for stop in route.get(stage, ()) if stop["version_branch"])
    if stage == "testing" and lines:
        return "Testers and players on " + " and ".join(lines)
    return _WHO[stage]


def _names(values) -> str:
    items = ["<strong>" + _escape(value) + "</strong>" for value in dict.fromkeys(values) if value]
    return ", ".join(items[:-1]) + " and " + items[-1] if len(items) > 1 else "".join(items)


def effect(route: dict, stage: str) -> str:
    """Describe what one step does, from the saved storefront settings."""
    stops = route[stage]
    steam = [stop for stop in stops if stop["app"]]
    itch = any(stop["channels"] for stop in stops)
    text = []
    if stage == "itch":
        return "Players on itch.io get this build as soon as you approve the upload."
    if steam:
        text.append("Puts the build on Steam. A build that is already there is used again.")
    if stage == "testing":
        if steam:
            branches = _names(name for stop in steam for name in (stop["branch"], stop["version_branch"]))
            text.append("You set it live on " + branches + " in Steamworks. Players on Default see no change.")
        if itch:
            text.append("Uploads to your testing page on itch.io. Keep that page restricted.")
        return " ".join(text)
    if steam:
        text.append("You set it live on <strong>default</strong> in Steamworks, for everyone on Steam.")
        if lines := _names(stop["version_branch"] for stop in steam):
            text.append("It can go on " + lines + " too.")
        if kept := _names(stop["previous"] for stop in steam):
            text.append("The release it replaces can stay on " + kept + ", so players can go back to it.")
    if itch:
        text.append("Players on itch.io get it as soon as you approve the upload.")
    return " ".join(text)


def step_status(step: dict) -> str:
    """Name the state of one started step from its own builds."""
    members = [item for details in step["current"] for item in details["members"]]
    if step["complete"]:
        return "Done"
    if step["changed"]:
        return "Settings changed"
    if step["blocked"]:
        return "Needs a new review"
    if any(details["active"] for details in step["current"]):
        uploading = any((item["run"] or {}).get("state") in {"queued", "running"} for item in members)
        return "Uploading" if uploading else "In progress"
    if step["ready"]:
        return "Ready to approve"
    if any(steam_ready(details) and pending_steam_branches(details) for details in step["current"]):
        return "Switch Steam branches"
    return "Needs attention"


def _progress(view: dict) -> str:
    """Say what is left in the open step. Before approval that is everything the step does."""
    members = [item for details in view["current"] for item in details["members"]]
    if not any(details["rollout"].get("approved_by") for details in view["current"]):
        return effect(view["route"], view["stage"])
    branches = [name for details in view["current"] if steam_ready(details) for name in pending_steam_branches(details)]
    if branches:
        record = ", in any order, and record each switch below." if len(set(branches)) > 1 else ". Then confirm it below."
        return "The build is on Steam. Set it live on " + _names(branches) + " in Steamworks" + record
    if any((item["run"] or {}).get("state") not in SUCCESS for item in members):
        return "Some uploads are not finished yet. Their status is below."
    return "Uploaded. The status of each destination is below."


def _targets(stops: list[dict]) -> str:
    items = []
    for stop in stops:
        if stop["app"]:
            branches = " + ".join(filter(None, (stop["branch"], stop["version_branch"])))
            items.append("Steam " + branches)
        if stop["channels"]:
            items.append("itch.io " + ", ".join(dict.fromkeys(target.partition(":")[2] or target for target in stop["channels"])))
    return " · ".join(dict.fromkeys(items))


def _files(entries: list[dict]) -> str:
    """List each file beside its destination."""
    items = ""
    editions = len({entry["edition"] for entry in entries}) > 1
    for entry in entries:
        for row in sorted(entry["rows"], key=lambda item: (item["name"], item["label"])):
            project = row["project"]
            label = row["label"]
            if project["provider"] == "steamcmd":
                label = "Steam App " + project["target"] + " · Depot " + str(row["depot"] or project["depot"])
            if editions:
                label = EDITIONS[entry["edition"]] + " · " + label
            size = " · " + _size(row["size"]) if row.get("size") else ""
            problem = ('<div class="status failed">' + _escape(row["error"]) + ". " +
                       _link("Fix archive mapping", "destination-settings", destination=project["id"]) + "</div>") if row["error"] else ""
            items += "<li><span>" + _escape(label) + "</span><span>" + _escape((row["name"] or "No file") + size) + "</span>" + problem + "</li>"
    return '<ul class="release-files">' + items + "</ul>" if items else ""


def planned_route(proposal: dict, steps: dict, actions: dict[str, str]) -> str:
    """Every step this version can take, with its files, its state and its own action."""
    route = proposal["route"]
    content = ""
    for stage in STAGES:
        if not route[stage]:
            continue
        state = " · " + step_status(steps[stage]) if stage in steps else ""
        done = ' data-state="done"' if stage in steps and steps[stage]["complete"] else ""
        content += (f"<li{done}><h3>" + STAGES[stage] + '<span class="release-route-who">' + _escape(_who(route, stage) + state) +
                    "</span></h3><p>" + effect(route, stage) + "</p>" + _files(proposal["entries"][stage]) + actions[stage] + "</li>")
    return '<ol class="release-route">' + content + "</ol>"


def current_route(view: dict, actions: dict[str, str]) -> str:
    """The same menu during a release. The open step is marked, and the others stay one click away."""
    route, steps = view["route"], view["steps"]
    content = ""
    for stage in STAGES:
        if not route[stage]:
            continue
        opened = stage == view["stage"]
        status = step_status(steps[stage]) if stage in steps else "Not started"
        done = ' data-state="done"' if stage in steps and steps[stage]["complete"] else ""
        content += (f"<li{done}" + (' aria-current="step"' if opened else "") + "><h3>" + STAGES[stage] +
                    '<span class="release-route-who">' + " · ".join(filter(None, (status, _escape(_targets(route[stage]))))) + "</span></h3>" +
                    ("<p>" + _progress(view) + "</p>" if opened else actions.get(stage, "")) + "</li>")
    return '<ol class="release-route release-route-status" aria-label="Release steps">' + content + "</ol>"
