"""Release draft, translation and storefront handoff forms."""

from __future__ import annotations

from common.service_tools.web_panel_publishing_components import (
    _disclose, _escape, _fact, _fieldset, _hidden, _input, _link, _record, _record_start, _select, _time, draft_options,
)
from lib.publishing import editor_link


_DRAFT_STATES = {"needs-review": "Needs review", "changes-requested": "Changes requested", "approved": "Approved",
                 "withdrawn": "Withdrawn",
                 "awaiting-editor": "Editor handoff ready", "operator-confirmed": "Publication recorded",
                 "superseded": "Replaced", "stale": "Re-review required", "window-expired": "Handoff window expired"}


def render_writing(snapshot: dict, projects: dict, form, *, secure: bool, prompts: bool, submitted: dict | None = None) -> str:
    drafts = {item["id"]: item for item in snapshot["drafts"]}
    project_options = [(item["id"], item.get("title", item["id"]) + " → " + item["target"])
                       for item in snapshot["projects"] if not item.get("archived")]
    linked_reviews = {draft_id for artifact in snapshot["artifacts"] for draft_id in artifact.get("text_reviews", {}).values()}
    source_options = [(item["id"], item["title"] + " · " + item["language"]) for item in snapshot["drafts"] if not item["source"]]
    release_options = [(item["id"], item["build_id"] + " · " + item["branch"]) for item in snapshot["releases"]]
    release_ids = {key for key, _ in release_options}
    content = '<section id="writing" class="publishing-section"><h2>Writing and translations</h2><p>Review the final text for each language and destination before opening the storefront editor.</p>'
    if secure and project_options:
        entry = submitted if submitted and submitted["action"] == "draft" else {}
        task = submitted if submitted and submitted["action"] == "writing-task" else {}
        revision = _select("source", "Source revision (required for translations)", source_options,
                           optional=True, selected=entry.get("source", ""))
        revision += _select("replaces", "Replaces revision", draft_options(snapshot["drafts"]),
                            optional=True, selected=entry.get("replaces", ""))
        handoff = _select("release", "Wait for release", release_options, optional=True, selected=entry.get("release", ""))
        handoff += _input("publish_at", "Scheduled handoff time", entry.get("publish_at", ""), required=False,
                          hint="Use ISO 8601 with Z or an offset. Leave blank for a manual handoff.")
        handoff += _input("late_minutes", "Allowed lateness (minutes)", entry.get("late_minutes", "60"),
                          kind="number", hint="Enter 1 to 1,440 minutes.")
        fields = _select("project", "Project", project_options, selected=entry.get("project", ""))
        fields += _input("language", "Language", entry.get("language", "en"))
        fields += _input("title", "Final title", entry.get("title", ""), hint="Up to 200 characters.")
        fields += ('<label class="publishing-wide">Final body<small>Up to 64 KiB of UTF-8 text.</small>'
                   '<textarea name="body" rows="10" required>\n' + _escape(entry.get("body", "")) + '</textarea></label>')
        fields += _fieldset("Revision links", revision) + _fieldset("Handoff options", handoff)
        content += '<div class="publishing-card">'
        content += _disclose("Import a draft or translation", form("draft", fields, "Save draft for review", style="primary"),
                             opened=bool(entry))
        if prompts:
            fields = _select("project", "Project", project_options, selected=task.get("project", ""))
            fields += _input("language", "Draft or translation language", task.get("language", "es"))
            fields += _select("source", "Source revision for translation", source_options, optional=True,
                              selected=task.get("source", ""))
            fields += _input("instructions", "Writing instructions and facts to use", task.get("instructions", ""))
            content += _disclose("Draft with an agent", form("writing-task", fields, "Prepare agent writing task"),
                                 opened=bool(task))
        content += '</div>'
    if not snapshot["drafts"]:
        content += '<p class="empty">No release drafts yet.</p>'
    recent_drafts = snapshot["drafts"][:40]
    referenced_drafts = [draft for draft in snapshot["drafts"][40:] if draft["id"] in linked_reviews]
    for draft in (*recent_drafts, *referenced_drafts):
        fragment = "draft-" + draft["id"]
        status = draft["state"]
        tone = "success" if status in {"approved", "operator-confirmed"} else "active" if status == "awaiting-editor" else "attention"
        summary = _record(draft["title"], draft["project"] + " · " + draft["destination"] + " · " + draft["language"],
                          _DRAFT_STATES.get(status, status), tone)
        content += _record_start(fragment, summary)
        content += '<div class="publishing-comparison">'
        if draft["source"] in drafts:
            source = drafts[draft["source"]]
            content += '<div><h3>Source (' + _escape(source["language"]) + ')</h3><pre>' + _escape(source["title"] + "\n\n" + source["body"]) + '</pre></div>'
        content += '<div><h3>Final text (' + _escape(draft["language"]) + ')</h3><pre>' + _escape(draft["title"] + "\n\n" + draft["body"]) + '</pre></div></div>'
        timing = _time(draft["publish_at"]) if draft["publish_at"] else "Manual handoff"
        content += '<dl class="publishing-facts">' + _fact("Revision ID", '<code>' + _escape(draft["id"]) + '</code>')
        if draft.get("bundled_path"):
            content += _fact("Bundled file", '<code>' + _escape(draft["bundled_path"]) + '</code>')
        else:
            content += _fact("Handoff", timing)
        if draft["publish_at"]:
            content += _fact("Allowed lateness", str(draft["late_minutes"]) + " minutes")
        if draft["release"] in release_ids:
            content += _fact("Required release", _link("View linked release", "releases", anchor="release-" + draft["release"]))
        elif draft["release"]:
            content += _fact("Required release", '<code>' + _escape(draft["release"]) + '</code>')
        if draft["review"]:
            content += _fact("Reviewed by", _escape(draft["review"]["principal"]))
        content += '</dl>'
        if draft["state"] not in {"superseded", "stale", "operator-confirmed", "withdrawn"}:
            review = form("review", _hidden("draft", draft["id"]) + _hidden("hash", draft["hash"]) +
                          _select("decision", "Human review decision", [("", "Choose a decision"),
                                  ("changes", "Request changes or revoke approval"), ("approve", "Approve this exact text and destination")]),
                          "Record human review", fragment=fragment, style="primary")
            content += _disclose("Change the review decision", review) if draft["review"] else review
        if draft["review"]:
            if draft["state"] == "approved" and not draft.get("bundled_path"):
                content += form("handoff", _hidden("draft", draft["id"]), "Begin storefront editor handoff", fragment=fragment, style="primary")
            content += form("export", _hidden("draft", draft["id"]), "Export reviewed text")
        if draft["state"] == "awaiting-editor":
            project = projects[draft["project"]]
            content += '<p><a href="' + _escape(editor_link(project)) + '">Open provider post editor</a>. Recheck any formatting or text you change before publishing.</p>'
            content += form("post-confirm", _hidden("draft", draft["id"]) + _input("url", "Published post address", kind="url") +
                            _input("confirmation", "Type reviewed to confirm the storefront text matches this revision"),
                            "Record published post", fragment=fragment, style="primary")
        content += '</div></details>'
    return content + '</section>'
