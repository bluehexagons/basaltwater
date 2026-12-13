"""Routes shared by publishing screens, workflow records and redirects."""

from __future__ import annotations

from urllib.parse import parse_qs, urlencode

from lib.publishing_store import identifier


MAIN = "/publishing"
SCREENS = {
    "storage": "Storage planner",
    "runners": "Runners",
    "projects": "Projects", "activity": "Activity", "builds": "Prepared builds", "history": "Publish history", "releases": "Steam releases",
    "accounts": "Accounts", "tools": "Tools", "new-project": "Create project", "git-import": "Import from Git", "project": "Project",
    "project-settings": "Project settings", "track-settings": "Track settings", "destination": "Destination",
    "destination-settings": "Destination settings", "new-destination": "Add a destination", "build-jobs": "Build jobs",
    "release-overview": "GitHub release activity", "jobs": "Preparation schedules", "writing": "Writing and translations",
}
TOOL_SCREENS = {
    "storage": "Estimate recoverable space and preview cleanup of unused builds.",
    "jobs": "Manage automatic build preparation and pause scheduled checks.",
    "writing": "Prepare release notes, review translations and open storefront editors.",
}
SCOPES = {
    "group": ("group_id", "project", "project-settings", "runners"),
    "track": ("track_id", "project", "track-settings"),
    "destination": ("destination_id", "destination", "destination-settings"),
    "run": ("run_id", "history"),
    "build": ("artifact_id", "builds"),
    "preparation": ("preparation_id", "builds"),
    "storefront": ("storefront", "new-destination"),
}
SCOPED_SCREENS = {"project", "project-settings", "track-settings", "destination", "destination-settings"}


def href(view: str = "projects", *, anchor: str = "", **selection: str) -> str:
    query = dict(selection)
    if view != "projects" and (not query or view != SCOPES[next(iter(query))][1]):
        query = {"view": view, **query}
    return MAIN + ("?" + urlencode(query) if query else "") + ("#" + anchor if anchor else "")


def parse_query(raw: str, *, workflow_only: bool = False) -> dict[str, str]:
    query = parse_qs(raw, strict_parsing=True, keep_blank_values=True, max_num_fields=2)
    if any(len(values) != 1 for values in query.values()):
        raise ValueError("Duplicate publishing filter")
    view = query.pop("view", [""])[0] if not workflow_only else ""
    if not query:
        if raw and (view not in SCREENS or view in SCOPED_SCREENS):
            raise ValueError("Invalid publishing screen")
        return {"view": view} if view else {}
    if len(query) != 1:
        raise ValueError("Choose one publishing filter")
    field, = query
    if field not in SCOPES or workflow_only and field not in {"run", "build", "preparation", "group"}:
        raise ValueError("Unknown publishing filter")
    name, default_view, *alternatives = SCOPES[field]
    view = view or default_view
    if view not in (default_view, *alternatives):
        raise ValueError("Invalid publishing filter")
    value = identifier(query[field][0])
    return {name: value} if workflow_only else {"view": view, name: value}


def record_href(fragment: str) -> str:
    """Find the screen that owns a persisted record or section anchor."""
    if fragment in SCREENS:
        return href(fragment)
    if fragment == "build-preparations":
        return href("builds", anchor=fragment)
    for prefix, view, field in (
        ("publishing-project-", "project", "group"), ("publishing-track-", "project", "track"),
        ("destination-settings-", "destination-settings", "destination"), ("project-", "destination", "destination"),
        ("run-", "history", "run"), ("preparation-", "builds", "preparation"), ("build-", "builds", "build"),
    ):
        if fragment.startswith(prefix):
            key = fragment.removeprefix(prefix)
            return href(view, anchor="" if field == "preparation" else fragment, **{field: key})
    if fragment.startswith("release-"):
        return href("releases", anchor=fragment)
    if fragment.startswith("account-") or fragment == "steamworks-api":
        return href("accounts", anchor=fragment)
    if fragment.startswith("job-"):
        return href("jobs", anchor=fragment)
    if fragment.startswith("draft-"):
        return href("writing", anchor=fragment)
    return href("tools") if fragment == "publishing-tools" else href()
