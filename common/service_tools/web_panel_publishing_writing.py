"""Release draft, translation and storefront handoff forms."""

from __future__ import annotations

from collections import Counter, defaultdict
from difflib import SequenceMatcher
import re

from common.service_tools.web_panel_publishing_components import (
    _disclose, _escape, _fact, _fieldset, _hidden, _input, _link, _record, _record_start, _select, _status, _time, draft_options,
)
from lib.publishing import editor_link


_DRAFT_STATES = {"needs-review": "Needs review", "changes-requested": "Changes requested", "approved": "Approved",
                 "withdrawn": "Withdrawn",
                 "awaiting-editor": "Editor handoff ready", "operator-confirmed": "Publication recorded",
                 "superseded": "Replaced", "stale": "Re-review required", "window-expired": "Handoff window expired"}


_LINK = re.compile(r"""https?://[^\s<>"']+""", re.IGNORECASE)
_PLACEHOLDER = re.compile(
    r"\{\{\s*[\w.-]+\s*\}\}|\$?\{[\w.-]+(?::[^{}\n]{1,40})?\}|"
    r"%\w+%|%(?:\d+\$|\([\w.-]+\))?[-+0-9.]*[sdifuxX]")
_OLD = {"stale", "superseded", "withdrawn"}


def _text(draft):
    return draft["title"] + "\n\n" + draft["body"]


def _translation_checks(source, translation):
    warnings = []
    for label, pattern in (("links", _LINK), ("placeholders", _PLACEHOLDER)):
        def tokens(draft):
            return Counter(value.rstrip(".,;:!?)]") for value in pattern.findall(_text(draft)))

        expected, actual = tokens(source), tokens(translation)
        for prefix, difference in (("Missing", expected - actual), ("Added", actual - expected)):
            if difference:
                sample = ", ".join(_escape(token) + (f" × {count}" if count > 1 else "")
                                   for token, count in list(difference.items())[:10])
                warnings.append(f"<li>{prefix} {label} · <code>{sample}</code></li>")
    if not warnings:
        return ""
    return ('<div class="status">' + _status("Check translation", "attention") +
            '<ul>' + "".join(warnings) + '</ul><p>Verify intentional changes before approving this language.</p></div>')


def _changes(previous, source):
    before, after = _text(previous), _text(source)
    if before == after:
        return '<p class="publishing-muted">Source title and body unchanged.</p>'
    # Keep the comparison bounded even for repetitive, maximum-length drafts.
    split = r"\s+|[\w]+|[^\w\s]+"
    left, right = re.findall(split, before), re.findall(split, after)
    if len(left) + len(right) > 2000:
        left, right = before.splitlines(keepends=True), after.splitlines(keepends=True)
    if len(left) + len(right) > 2000:
        left, right = [before], [after]
    removed, added = [], []
    for change, a, b, c, d in SequenceMatcher(None, left, right).get_opcodes():
        old = _escape("".join(left[a:b]))
        new = _escape("".join(right[c:d]))
        if old:
            removed.append(old if change == "equal" else "<del>" + old + "</del>")
        if new:
            added.append(new if change == "equal" else "<ins>" + new + "</ins>")
    return _disclose("Changes since previous source",
                     '<p>Removed text is struck through. Additions are underlined.</p>'
                     '<div class="publishing-comparison"><div><strong>Previous · ' + _escape(previous["id"][:8]) +
                     '</strong><pre>' + "".join(removed) + '</pre></div><div><strong>Revised · ' +
                     _escape(source["id"][:8]) + '</strong><pre>' + "".join(added) + '</pre></div></div>')


def _group(source, project, states, previous):
    destination = ("Steam" if source["provider"] == "steamcmd" else "itch.io") + " · " + source["destination"]
    identity = source["language"] + " · " + source["id"][:8]
    content = ('<div class="publishing-heading"><h2>' + _escape(destination) + '</h2>' +
               _status("Source " + identity) + '</div>')
    languages = (project.get("languages") or {}).get("supported", [])
    if not source.get("bundled_path") and source["state"] not in _OLD:
        links = []
        for language in languages:
            if language == source["language"]:
                continue
            matches = [(key, state) for key, lang, state in states if lang == language and state not in _OLD]
            if not matches:
                links.append(_status(language + " · Missing", "attention"))
            for key, state in matches:
                links.append(_link(language + " · " + _DRAFT_STATES.get(state, state), "writing",
                                   draft=key, anchor="draft-" + key))
        if links:
            content += '<div class="publishing-links">' + "".join(links) + '</div>'
    if previous:
        content += _changes(previous, source)
    return content


def render_writing(snapshot: dict, projects: dict, form, *, secure: bool, prompts: bool, submitted: dict | None = None,
                   draft_id: str = "") -> str:
    drafts = {item["id"]: item for item in snapshot["drafts"]}
    project_options = [(item["id"], item.get("title", item["id"]) + " → " + item["target"])
                       for item in snapshot["projects"] if not item.get("archived")]
    linked_reviews = {draft_id for artifact in snapshot["artifacts"] for draft_id in artifact.get("text_reviews", {}).values()}
    source_options = [(item["id"], " · ".join((item["title"], item["destination"], item["language"], item["id"][:8])))
                      for item in snapshot["drafts"] if not item["source"] and item["state"] not in _OLD]
    release_options = [(item["id"], item["build_id"] + " · " + item["branch"]) for item in snapshot["releases"]]
    release_ids = {key for key, _ in release_options}
    content = '<section id="writing" class="publishing-section"><p>Review the final text for each language and destination before opening the storefront editor.</p>'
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
    if draft_id and draft_id not in drafts:
        content += '<p role="alert">This revision is unavailable.</p>'
    by_source = defaultdict(list)
    for source_id, key, language, status in snapshot.get("translation_states", []):
        by_source[source_id].append((key, language, status))
    groups = {}
    for index, draft in enumerate(snapshot["drafts"]):
        if index >= 40 and draft["id"] not in linked_reviews and draft["id"] != draft_id:
            continue
        key = draft["source"] or draft["id"]
        group = groups.setdefault(key, [drafts[key]])
        if draft["source"]:
            group.append(draft)
    for key, group in groups.items():
        source = group[0]
        content += '<section class="publishing-section">'
        content += _group(source, projects[source["project"]], by_source[key], snapshot.get("previous_sources", {}).get(key))
        content += _reviews(group, drafts, projects, release_ids, form, draft_id)
        content += '</section>'
    return content + '</section>'


def _reviews(group, drafts, projects, release_ids, form, draft_id):
    content = ""
    for draft in group:
        fragment = "draft-" + draft["id"]
        status = draft["state"]
        tone = "success" if status in {"approved", "operator-confirmed"} else "active" if status == "awaiting-editor" else "attention"
        summary = _record(draft["title"], draft["project"] + " · " + draft["destination"] + " · " + draft["language"],
                          _DRAFT_STATES.get(status, status), tone)
        content += _record_start(fragment, summary, opened=draft["id"] == draft_id)
        if draft["source"] in drafts:
            content += _translation_checks(drafts[draft["source"]], draft)
        content += '<div class="publishing-comparison">'
        if draft["source"] in drafts:
            source = drafts[draft["source"]]
            content += '<div><h2>Source (' + _escape(source["language"]) + ')</h2><pre>' + _escape(source["title"] + "\n\n" + source["body"]) + '</pre></div>'
        content += '<div><h2>Final text (' + _escape(draft["language"]) + ')</h2><pre>' + _escape(draft["title"] + "\n\n" + draft["body"]) + '</pre></div></div>'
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
    return content
