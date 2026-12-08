"""Choose a published GitHub archive for a saved publishing destination."""

from __future__ import annotations

from urllib.parse import quote

from common.service_tools.web_panel_publishing import _STYLE, _escape, _hidden, _publishing_form, _select
from common.service_tools.web_panel_templates import render_document
from lib.publishing import project_revision
from lib.publishing_github import release_archive_choices
from lib.publishing_store import identifier

ACTION = "/actions/publishing/browse-releases"


def render_releases(state, page_style: str, project_id: str) -> str:
    project_id = identifier(project_id)
    publishing = state.publishing
    with publishing.store.transaction() as db:
        project = publishing.store.get(db, "projects", project_id)
        revision = project_revision(project)
    repository = project.get("github_repository")
    if not repository or project["provider"] not in state.features().tools:
        raise ValueError("Choose an installed publishing destination with a GitHub repository")
    title = project.get("title", project_id)
    context = project["target"]
    if project["provider"] == "steamcmd":
        context = "Steam AppID " + context + " · Depot " + project["depot"]
    form = _publishing_form(state, True)
    refresh = form("browse-releases", _hidden("project", project_id), "Reload releases")
    content = ('<p><strong>' + _escape(title) + '</strong> · ' + _escape(context) + '</p>'
               '<p>Choose an archive from <a href="https://github.com/' + _escape(repository) + '/releases">' +
               _escape(repository) + '</a>. Preparation queues the build for review.</p>')
    try:
        releases = release_archive_choices(publishing.home, repository, private=project.get("github_private", False),
                                           preferred=project.get("github_asset", ""))
    except (OSError, RuntimeError, ValueError):
        content += ('<p class="status failed" role="alert">Could not list GitHub releases. Check the repository URL, '
                    'the VM’s connection, and saved GitHub access for private repositories.</p>' + refresh)
    else:
        if not releases:
            content += '<p>No recent published releases contain a supported ZIP or tar.gz with a SHA-256 digest.</p>' + refresh
        for release in releases:
            tag = release["tag"]
            url = "https://github.com/" + repository + "/releases/tag/" + quote(tag, safe="")
            track = 'Prerelease' if release["prerelease"] else 'Stable release'
            options = [("", "Choose an archive")]
            for archive in release["archives"]:
                source = archive["source"]
                name = source["asset"]
                size = source["size"]
                label = name + ' · ' + (f'{size / (1024 * 1024):,.1f} MiB' if size >= 1024 * 1024 else f'{size:,} bytes')
                if archive["preferred"]:
                    label += ' · Matches destination'
                options.append((archive["pin"] + "|" + name, label))
            fields = (_hidden("project", project_id) + _hidden("tag", tag) + _hidden("revision", revision) +
                      _select("archive", "Archive for " + tag, options))
            content += ('<section class="publishing-card"><h2><a href="' + _escape(url) + '">' +
                        _escape(tag) + '</a></h2><p>' + track + '</p>' +
                        form("prepare", fields, "Prepare selected archive", fragment="build-preparations", style="primary"))
            if release["more_archives"]:
                content += '<p>Use the specific-tag form in Projects to enter an archive further down the list.</p>'
            content += '</section>'
    return render_document(title="Browse GitHub releases", style=page_style + _STYLE,
                           navigation=state.navigation("publishing"),
                           header='<header class="dashboard-header"><h1>Browse GitHub releases</h1>'
                                  '<a class="refresh-link" href="/publishing#project-' + _escape(project_id) + '">Back to destination</a></header>',
                           content='<div class="publishing">' + content + '</div>', footer="")
