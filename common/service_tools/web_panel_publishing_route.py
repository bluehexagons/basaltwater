"""Show a release as ordered steps that name who gets the build and what changes."""

from __future__ import annotations

from common.service_tools.web_panel_publishing_components import _escape, _link
from common.service_tools.web_panel_storage_usage import _size
from lib.publishing_release_workflow import STAGES
from lib.publishing_rollouts import EDITIONS, SUCCESS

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
.release-route [data-state=later]::before { background:transparent; color:var(--muted); border:2px solid var(--divider); box-sizing:border-box; }
.release-route [data-state=now]::before { background:var(--accent); color:var(--panel); }
.release-route-status > li { padding-bottom:12px; }
.release-route-status [data-state=later] h3 { color:var(--muted); }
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
_WHO = {"itch": "Public on itch.io", "testing": "Testers only", "playtest": "Nothing is published", "live": "Public"}


def _who(route: dict, step: str) -> str:
    """Name the people who can get a build at this step."""
    lines = dict.fromkeys(stop["version_branch"] for stop in route.get(step, ()) if stop["version_branch"])
    if step == "testing" and lines:
        return "Testers and players on " + " and ".join(lines)
    return _WHO[step]


def _names(values) -> str:
    items = ["<strong>" + _escape(value) + "</strong>" for value in dict.fromkeys(values) if value]
    return ", ".join(items[:-1]) + " and " + items[-1] if len(items) > 1 else "".join(items)


def reuses_steam_build(route: dict, stage: str) -> bool:
    """Steam keeps a BuildID, so a depot setup uploaded for an earlier stage is only switched later."""
    before = {stop["steam"] for key in list(STAGES)[:list(STAGES).index(stage)] for stop in route[key] if stop["steam"]}
    steam = {stop["steam"] for stop in route[stage] if stop["steam"]}
    return bool(steam) and steam <= before


def effect(route: dict, stage: str) -> str:
    """Describe a stage from the saved storefront settings."""
    if stage == "playtest":
        return "You play the Testing build and confirm that it works before anything reaches Default."
    stops = route[stage]
    steam = [stop for stop in stops if stop["app"]]
    itch = any(stop["channels"] for stop in stops)
    text = []
    if stage == "itch":
        check = " Check it there before the release moves on." if route["testing"] or route["live"] else ""
        return "Players on itch.io get this build as soon as you approve the upload." + check
    branches = _names(name for stop in steam for name in (stop["branch"], stop["version_branch"]))
    if stage == "testing":
        if steam:
            text.append("Uploads a new Steam build. You then set it live on " + branches + " in Steamworks. Players on Default see no change.")
        if itch:
            text.append("Uploads to your testing page on itch.io. Keep that page restricted.")
        return " ".join(text)
    if steam:
        if not reuses_steam_build(route, stage):
            text.append("Uploads a new Steam build.")
        if kept := _names(stop["previous"] for stop in steam):
            text.append("First you put the current Default release on " + kept + ", so players can go back to it.")
        if lines := _names(stop["version_branch"] for stop in steam):
            text.append("You set the new build live on " + lines + ".")
        text.append("Then you set " + ("the tested build" if reuses_steam_build(route, stage) else "it") +
                    " live on <strong>default</strong> in Steamworks, for everyone on Steam.")
        if reuses_steam_build(route, stage):
            text.append("No new Steam build is uploaded.")
    if itch:
        text.append("Players on itch.io get it as soon as you approve the upload.")
    return " ".join(text)


def _progress(view: dict) -> str:
    """Say what is left in the current stage. Before approval that is everything the stage does."""
    route, stage = view["route"], view["stage"]
    if not any(details["rollout"].get("approved_by") for details in view["current"]):
        return effect(route, stage)
    if any((item["run"] or {}).get("state") not in SUCCESS for details in view["current"] for item in details["members"]):
        return "The approved uploads are not finished yet. Their status is below."
    steam = [stop for stop in route[stage] if stop["app"]]
    if stage == "itch":
        return "Uploaded. " + ("Check it on itch.io, then continue." if view["next"] else "Check it on itch.io.")
    if not steam or view["complete"]:
        return "Uploaded."
    if stage == "testing":
        return ("Uploaded. Set the build live on " + _names(name for stop in steam for name in (stop["branch"], stop["version_branch"])) +
                " in Steamworks, then record each switch below.")
    first = [name for stop in steam for name in (stop["previous"], stop["version_branch"])]
    return ("The build is on Steam. Set the branches below in order: " +
            ", then ".join("<strong>" + _escape(name) + "</strong>" for name in dict.fromkeys([*first, "default"]) if name) + ".")


def stage_steps(route: dict, *, default: bool = True) -> list[str]:
    steps = []
    for stage in STAGES:
        if route[stage] and (stage != "live" or default):
            steps.append(stage)
            if stage == "testing":
                steps.append("playtest")
    return steps


def _title(stage: str) -> str:
    return "Your playtest" if stage == "playtest" else STAGES[stage]


def _targets(stops: list[dict]) -> str:
    items = []
    for stop in stops:
        if stop["app"]:
            branches = " + ".join(filter(None, (stop["branch"], stop["version_branch"])))
            items.append("Steam " + branches)
        if stop["channels"]:
            items.append("itch.io " + ", ".join(dict.fromkeys(target.partition(":")[2] or target for target in stop["channels"])))
    return " · ".join(dict.fromkeys(items))


def _files(entries: list[dict], *, compact: bool) -> str:
    """List each file beside its destination. A reused Steam build only needs rows that have a problem."""
    items = ""
    editions = len({entry["edition"] for entry in entries}) > 1
    for entry in entries:
        for row in sorted(entry["rows"], key=lambda item: (item["name"], item["label"])):
            project = row["project"]
            if compact and project["provider"] == "steamcmd" and not row["error"]:
                continue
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


def planned_route(proposal: dict) -> str:
    """Every step of a release that has not started, with the files each one publishes."""
    route = proposal["route"]
    content = ""
    for step in stage_steps(route):
        files = ""
        if step in STAGES:
            files = _files(proposal["entries"][step], compact=step == "live" and reuses_steam_build(route, "live"))
        content += ("<li><h3>" + _title(step) + '<span class="release-route-who">' + _escape(_who(route, step)) + "</span></h3><p>" +
                    effect(route, step) + "</p>" + files + "</li>")
    return '<ol class="release-route">' + content + "</ol>"


def current_route(view: dict) -> str:
    """The same steps during a release, with the one that needs attention spelled out."""
    route, stage = view["route"], view["stage"]
    steps = stage_steps(route, default=not view["default_error"] or stage == "live")
    current = "playtest" if stage == "testing" and view["complete"] else stage
    position = steps.index(current) if current in steps else 0
    content = ""
    for number, step in enumerate(steps):
        finished = view["finished"] or number < position
        state = "done" if finished else "now" if number == position else "later"
        detail = "<p>" + (effect(route, step) if step == "playtest" else _progress(view)) + "</p>" if state == "now" else ""
        who = _targets(route[step]) if step in STAGES else ""
        label = {"done": "Done", "now": "Now", "later": "Next" if number == position + 1 else "Later"}[state]
        content += (f'<li data-state="{state}"' + (' aria-current="step"' if state == "now" else "") + "><h3>" + _title(step) +
                    '<span class="release-route-who">' + " · ".join(filter(None, (label, _escape(who)))) + "</span></h3>" + detail + "</li>")
    return '<ol class="release-route release-route-status" aria-label="Release steps">' + content + "</ol>"
